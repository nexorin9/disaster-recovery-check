# -*- coding: utf-8 -*-
"""只读连接池与凭据隔离（task 8 · M2 受限只读执行层的连接侧底座）。

硬规则：
* **凭据只存在于池内**：连接串与口令只从环境变量读（DR_DB_DSN / HIS_DB_DSN），
  模型上下文、步骤账、异常信息与日志中都不出现凭据明文；凡需展示 DSN 的文本
  一律先经 step_ledger.mask_secret 掩码（``://user:pass@`` → ``://user:***@``，
  产品内唯一掩码口径，不在别处另起同义说法）。
* **按环境隔离**：dr / prod 各自持有连接工厂与连接缓存；某一环境的建连或查询
  出错只失效该环境的连接，不污染其他环境。
* **只读强制**：真实驱动工厂在建连时即对会话置只读事务（psycopg：
  ``SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY``；pymysql：
  ``SET SESSION TRANSACTION READ ONLY``），只读设置失败即关闭连接并显式报错。
* **显式失败**：缺 DSN 报 E_PERMISSION_MISSING 并列出全部缺失变量名；缺驱动报
  E_PERMISSION_MISSING 并列出驱动名；一律不静默改连本地替身。

连接工厂为注入接口（与 schema_probe 的 ConnFactory 约定一致）：测试注入替身
工厂；真实工厂只经 make_psycopg_factory / make_pymysql_factory 构造。驱动一律
**懒导入**（函数内 import），模块顶层不得出现 psycopg / pymysql 的 import。
"""

from __future__ import annotations

import os
import time
from typing import Any, Callable
from urllib.parse import urlparse

from ..adapters.dialects import DialectAdapter, SelfcheckResult, map_db_error
from ..core.errors import DrcheckError
from ..core.logging_setup import get_logger
from .step_ledger import LedgerStep, StepLedger, mask_secret

ENV_DR = "dr"
ENV_PROD = "prod"
SUPPORTED_ENVS: tuple[str, ...] = (ENV_DR, ENV_PROD)
"""连接池支持的环境标识：灾备侧 dr 与生产侧 prod，各自独立建连。"""

DSN_VAR_BY_ENV: dict[str, str] = {ENV_DR: "DR_DB_DSN", ENV_PROD: "HIS_DB_DSN"}
ALL_DSN_VARS: tuple[str, ...] = ("DR_DB_DSN", "HIS_DB_DSN")
"""凭据环境变量名清单：缺项时报错必须同时列出这些名字（不静默降级）。"""

DRIVER_PSYCOPG = "psycopg"
DRIVER_PYMYSQL = "pymysql"

# DSN scheme → 驱动名（auto 推断用）
_SCHEME_DRIVER: dict[str, str] = {
    "postgresql": DRIVER_PSYCOPG,
    "postgres": DRIVER_PSYCOPG,
    "mysql": DRIVER_PYMYSQL,
    "mariadb": DRIVER_PYMYSQL,
}

ConnFactory = Callable[[], Any]
"""连接工厂：零参调用，返回一个只读连接（真实或替身）。"""


def mask_dsn(dsn: str) -> str:
    """DSN 掩码：口令段掩码为 ***，保留 scheme/用户名/主机便于排障。

    口径与 step_ledger.mask_secret 完全一致（复用同一实现，不另写正则）。
    """
    return mask_secret(dsn or "")


def _readonly_statement(driver: str) -> str:
    """各驱动建连时执行的只读强制语句。

    取舍说明：psycopg2 / psycopg3 的只读属性名不一致（``read_only`` / ``readonly``），
    属性赋值失败时会**静默失效**（连接照常可写）；显式 SQL 语句可审计（步骤账可留痕）、
    跨驱动行为一致、失败即报错。故两个驱动都走显式 SQL，不用属性赋值。
    """
    if driver == DRIVER_PSYCOPG:
        # PG 会话级只读默认：之后该会话的每个事务默认只读，无需超级用户权限
        return "SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY"
    # MySQL 会话级只读：之后该会话的每个事务默认只读
    return "SET SESSION TRANSACTION READ ONLY"


def _apply_readonly(conn: Any, driver: str) -> None:
    """在连接上执行只读强制语句；失败即关闭连接并向上抛（由池映射统一错误码）。"""
    try:
        cursor = conn.cursor()
        cursor.execute(_readonly_statement(driver))
        close = getattr(cursor, "close", None)
        if callable(close):
            close()
    except Exception:
        _close_quietly(conn)
        raise


def _close_quietly(conn: Any) -> None:
    """尽力关闭连接：关闭异常不向上抛（清理路径不产生二次错误）。"""
    close = getattr(conn, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def _dsn_to_pymysql_kwargs(dsn: str) -> dict[str, Any]:
    """把 DSN URL 转成 pymysql.connect 关键字参数（pymysql 不自解析 URL）。

    口令只作为参数传给驱动，绝不进日志、步骤账与异常文本。
    """
    parsed = urlparse(dsn)
    kwargs: dict[str, Any] = {
        "host": parsed.hostname or "localhost",
        "user": parsed.username or "",
        "password": parsed.password or "",
        "database": (parsed.path or "").lstrip("/") or None,
    }
    if parsed.port:
        kwargs["port"] = parsed.port
    return kwargs


def make_psycopg_factory(dsn: str) -> ConnFactory:
    """psycopg 真实连接工厂（懒导入：函数内 import psycopg）。

    建连后立即执行 ``SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY``
    置会话只读；缺驱动显式报 E_PERMISSION_MISSING 并给出已掩码的连接目标，
    不静默改连本地替身。
    """
    masked = mask_dsn(dsn)
    try:
        import psycopg  # 懒导入，见模块 docstring 硬规则
    except ImportError as exc:
        raise DrcheckError(
            "E_PERMISSION_MISSING",
            f"缺少数据库驱动 psycopg（连接目标：{masked}）",
            detail="安装 psycopg 后重跑；凭据一律从环境变量读（DR_DB_DSN / HIS_DB_DSN），缺项时报错列出变量名。",
        ) from exc

    def factory() -> Any:
        # 建连异常不在此包装：由 ReadOnlyPool.connection 统一经 map_db_error 映射
        conn = psycopg.connect(dsn)
        _apply_readonly(conn, DRIVER_PSYCOPG)
        return conn

    return factory


def make_pymysql_factory(dsn: str) -> ConnFactory:
    """pymysql 真实连接工厂（懒导入：函数内 import pymysql）。

    建连后立即执行 ``SET SESSION TRANSACTION READ ONLY`` 置会话只读；
    缺驱动显式报 E_PERMISSION_MISSING 并给出已掩码的连接目标。
    """
    masked = mask_dsn(dsn)
    try:
        import pymysql  # 懒导入，见模块 docstring 硬规则
    except ImportError as exc:
        raise DrcheckError(
            "E_PERMISSION_MISSING",
            f"缺少数据库驱动 pymysql（连接目标：{masked}）",
            detail="安装 pymysql 后重跑；凭据一律从环境变量读（DR_DB_DSN / HIS_DB_DSN），缺项时报错列出变量名。",
        ) from exc

    kwargs = _dsn_to_pymysql_kwargs(dsn)

    def factory() -> Any:
        conn = pymysql.connect(**kwargs)
        _apply_readonly(conn, DRIVER_PYMYSQL)
        return conn

    return factory


def _driver_for_dsn(dsn: str) -> str:
    """按 DSN scheme 推断驱动；无法识别显式报错，不静默用默认驱动。"""
    scheme = (urlparse(dsn).scheme or "").lower()
    driver = _SCHEME_DRIVER.get(scheme)
    if driver is None:
        raise DrcheckError(
            "E_DIALECT_UNKNOWN",
            f"无法从 DSN scheme 识别驱动：{scheme or '(空)'}",
            detail="仅支持 postgresql://（psycopg）与 mysql://（pymysql）；请核对 DR_DB_DSN / HIS_DB_DSN 配置。",
        )
    return driver


class ReadOnlyPool:
    """只读连接池：按环境隔离 + 凭据掩码 + 探活自检。

    模型侧只见 SQL 文本与结果：池不向外返回连接串或口令；日志、异常与步骤账
    中出现的 DSN 一律已掩码。连接工厂由调用方注入（测试用替身工厂；生产路径
    经 ``from_environ`` 构造真实驱动工厂）。
    """

    def __init__(
        self,
        factories: dict[str, ConnFactory],
        *,
        probe_timeout_s: float = 30.0,
        masked_dsns: dict[str, str] | None = None,
    ) -> None:
        """
        :param factories: 环境标识（dr / prod）→ 连接工厂。
        :param probe_timeout_s: 探活超时（秒），取阈值解析结果的 probe_timeout_s，
            接口参数默认 30；非正值拒绝（E_THRESHOLD_OUT_OF_RANGE），不静默改写。
        :param masked_dsns: 各环境 DSN 的已掩码形态（仅供展示与排障，from_environ 填入）。
        """
        unknown = [env for env in factories if env not in SUPPORTED_ENVS]
        if unknown:
            raise DrcheckError(
                "E_ENTITY_UNBOUND",
                f"连接池不支持的环境标识：{'、'.join(sorted(unknown))}（仅支持 dr / prod）",
            )
        if probe_timeout_s <= 0:
            raise DrcheckError("E_THRESHOLD_OUT_OF_RANGE", f"探活超时必须为正数：{probe_timeout_s}")
        self._factories: dict[str, ConnFactory] = dict(factories)
        self._probe_timeout_s = float(probe_timeout_s)
        self._masked_dsns: dict[str, str] = dict(masked_dsns or {})
        self._conns: dict[str, Any] = {}
        self._logger = get_logger("readonly_pool")

    # ---- 构造 ----

    @classmethod
    def from_environ(
        cls,
        *,
        probe_timeout_s: float = 30.0,
        environ: dict[str, str] | None = None,
    ) -> "ReadOnlyPool":
        """从环境变量构建：分别读 dr / prod 的 DSN 并按 scheme 构造真实驱动工厂。

        任一 DSN 缺失即报 E_PERMISSION_MISSING 并**一次列出全部缺失变量名**
        （DR_DB_DSN / HIS_DB_DSN）；不静默改连本地替身。
        """
        store = os.environ if environ is None else environ
        missing = [var for var in ALL_DSN_VARS if not (store.get(var) or "").strip()]
        if missing:
            raise DrcheckError(
                "E_PERMISSION_MISSING",
                f"缺少环境变量：{'、'.join(missing)}",
                detail="凭据一律从环境变量读（DR_DB_DSN / HIS_DB_DSN）；缺项时先补齐再跑批，不静默改连本地替身。",
            )
        factories: dict[str, ConnFactory] = {}
        masked: dict[str, str] = {}
        for env, var in DSN_VAR_BY_ENV.items():
            dsn = store[var].strip()
            driver = _driver_for_dsn(dsn)
            factories[env] = (
                make_psycopg_factory(dsn) if driver == DRIVER_PSYCOPG else make_pymysql_factory(dsn)
            )
            masked[env] = mask_dsn(dsn)
        return cls(factories, probe_timeout_s=probe_timeout_s, masked_dsns=masked)

    # ---- 属性与展示 ----

    @property
    def probe_timeout_s(self) -> float:
        """探活超时（秒）：来自阈值解析结果的 probe_timeout_s，默认 30。"""
        return self._probe_timeout_s

    def masked_dsn(self, env: str) -> str:
        """该环境 DSN 的已掩码形态（口令段为 ***）；未登记时返回空串。"""
        return self._masked_dsns.get(env, "")

    def describe(self) -> dict[str, str]:
        """连接配置概览（全部已掩码）：凭据明文永不离开池。"""
        return {
            env: self._masked_dsns.get(env) or "（注入的连接工厂）"
            for env in sorted(self._factories)
        }

    # ---- 连接（按环境隔离） ----

    def connection(self, env: str) -> Any:
        """取 env 的只读连接（懒建并缓存）。

        建连出错只影响该环境：异常文本经掩码后按 dialects.map_db_error 映射为
        统一错误码抛出，其他环境的连接不受污染。
        """
        factory = self._factories.get(env)
        if factory is None:
            raise DrcheckError("E_ENTITY_UNBOUND", f"连接池未配置环境 {env!r} 的连接工厂（仅支持 dr / prod）")
        conn = self._conns.get(env)
        if conn is not None:
            return conn
        started = time.perf_counter()
        try:
            conn = factory()
        except DrcheckError:
            raise
        except Exception as exc:
            code = map_db_error(exc)
            message = mask_secret(f"{type(exc).__name__}: {exc}")
            self._logger.error("环境 %s 只读连接建立失败 [%s]：%s", env, code, message)
            raise DrcheckError(code, f"环境 {env} 只读连接建立失败：{message}") from exc
        self._conns[env] = conn
        elapsed_ms = max(1, int(round((time.perf_counter() - started) * 1000)))
        self._logger.info(
            "环境 %s 只读连接已建立（探活超时 %.1fs，耗时 %d ms）",
            env,
            self._probe_timeout_s,
            elapsed_ms,
        )
        return conn

    def invalidate(self, env: str) -> None:
        """作废 env 的连接（查询/探活出错时调用）：后续重新建连，其他环境不受影响。"""
        conn = self._conns.pop(env, None)
        _close_quietly(conn)

    def health_check(self, env: str, table: str, column: str, timeout_s: float | None = None) -> SelfcheckResult:
        """探活：在该环境的连接上跑 dialects 的统一自检（当前时间/行数/最大时间戳/标识符）。

        探活超时取构造参数 probe_timeout_s（默认 30s），可按次覆盖；若连接支持
        ``set_probe_timeout_s`` 钩子则把超时传给连接（真实驱动的超时在 DSN/建连
        时设置，钩子用于替身连接与显式留痕）。探活失败只作废该环境的连接并向上抛，
        不污染其他环境。
        """
        probe_timeout = self._probe_timeout_s if timeout_s is None else float(timeout_s)
        if probe_timeout <= 0:
            raise DrcheckError("E_THRESHOLD_OUT_OF_RANGE", f"探活超时必须为正数：{probe_timeout}")
        conn = self.connection(env)
        hook = getattr(conn, "set_probe_timeout_s", None)
        if callable(hook):
            hook(probe_timeout)
        try:
            adapter = DialectAdapter.connect_and_detect(conn)
            return adapter.selfcheck(conn, table, column)
        except DrcheckError as exc:
            self._logger.error("环境 %s 探活失败 [%s]：%s", env, exc.code, mask_secret(str(exc)))
            self.invalidate(env)
            raise
        except Exception as exc:
            self.invalidate(env)
            raise DrcheckError(map_db_error(exc), f"环境 {env} 探活失败：{mask_secret(str(exc))}") from exc

    # ---- 步骤账（凭据不入账） ----

    def record_step(
        self,
        ledger: StepLedger,
        *,
        check_item_id: str,
        sql_text: str,
        env: str,
        elapsed_ms: float,
        operator: str = "readonly_pool",
        first_row: object = None,
        evidence_lines: list[str] | None = None,
    ) -> LedgerStep:
        """把一次取数步骤记入步骤账：入参只含环境与已掩码 DSN，凭据明文不入账。

        双保险：池侧只传掩码后的 DSN；step_ledger 对凭据类参数名（dsn/conn/token
        等）再整值掩码为 ***。
        """
        return ledger.record(
            check_item_id=check_item_id,
            sql_text=sql_text,
            params={"env": env, "dsn": self.masked_dsn(env)},
            first_row=first_row,
            elapsed_ms=elapsed_ms,
            operator=operator,
            evidence_lines=evidence_lines,
        )

    def close(self) -> None:
        """关闭全部环境连接（尽力而为）：某一环境关闭出错不影响其他环境。"""
        for env in list(self._conns):
            self.invalidate(env)