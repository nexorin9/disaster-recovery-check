# -*- coding: utf-8 -*-
"""只读连接池与凭据隔离守门（task 8）。

核心断言：
* 异常信息 / 日志 / 步骤账三处均不含口令明文（替身 DSN 含假口令，捕获全文检查）；
* 缺 DSN 报 E_PERMISSION_MISSING 并列出变量名 DR_DB_DSN / HIS_DB_DSN，不静默改连本地替身；
* 跨环境连接隔离：dr 连接出错不影响 prod；
* 探活超时参数生效（替身连接记录超时值与工厂调用次数）；
* 只读属性在真实工厂路径上被设置（monkeypatch 假驱动模块验证只读 SQL 被执行）；
* 驱动懒导入：模块顶层不得 import psycopg / pymysql，缺驱动显式报错。

替身连接与假驱动模块只在测试数据层；产品代码不依赖任何驱动。
"""

from __future__ import annotations

import logging
import re
import sys
from pathlib import Path
from types import ModuleType

import pytest

from drcheck.core.errors import DrcheckError
from drcheck.exec.readonly_pool import (
    ReadOnlyPool,
    make_psycopg_factory,
    make_pymysql_factory,
    mask_dsn,
)
from drcheck.exec.step_ledger import StepLedger

FAKE_PASSWORD_DR = "dr-s3cr3t-pass"
FAKE_PASSWORD_PROD = "his-9pass"
FAKE_DSN_DR = f"postgresql://dr_user:{FAKE_PASSWORD_DR}@dr-host:5432/drdb"
FAKE_DSN_PROD = f"mysql://his_user:{FAKE_PASSWORD_PROD}@his-host:3306/hisdb"


# ---------------------------------------------------------------- 替身连接
class StubCursor:
    def __init__(self, conn: "StubConnection") -> None:
        self.conn = conn
        self._sql = ""

    def execute(self, sql: str, params=None) -> None:
        self.conn.executed.append(sql)
        self._sql = sql
        if self.conn.error is not None:
            raise self.conn.error

    def fetchone(self):
        return (self.conn.respond(self._sql),)

    def fetchall(self):
        return [(self.conn.respond(self._sql),)]

    def close(self) -> None:
        pass


class StubConnection:
    """替身只读连接：按自检 SQL 形态应答，并记录探活超时与已执行 SQL。"""

    def __init__(self, marker: str = "PostgreSQL 14.9", now_value: str = "2026-03-18 09:50:03", error=None) -> None:
        self.marker = marker
        self.now_value = now_value
        self.error = error
        self.executed: list[str] = []
        self.timeouts: list[float] = []

    def server_version(self) -> str:
        return self.marker

    def set_probe_timeout_s(self, seconds: float) -> None:
        self.timeouts.append(float(seconds))

    def respond(self, sql: str):
        if "COUNT(*)" in sql:
            return 850
        if "MAX(" in sql:
            return self.now_value
        if "CURRENT_TIMESTAMP" in sql or "NOW()" in sql:
            return self.now_value
        return "biz_ts"

    def cursor(self) -> StubCursor:
        return StubCursor(self)

    def close(self) -> None:
        pass


class _PgError(Exception):
    pgcode = "57014"  # 查询被取消/超时 → E_DB_TIMEOUT


# ---------------------------------------------------------------- 三处不含口令明文
def test_no_plaintext_password_in_exception_log_and_ledger():
    collected: list[str] = []

    class Collector(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            collected.append(record.getMessage())

    logger = logging.getLogger("drcheck.readonly_pool")
    handler = Collector()
    logger.addHandler(handler)
    try:
        def broken_factory():
            # 替身工厂抛出的原生异常里带完整 DSN（含假口令）：池必须掩码后再抛出与记录
            raise ConnectionError(f"could not connect to {FAKE_DSN_DR}")

        pool = ReadOnlyPool(
            {"dr": broken_factory, "prod": lambda: StubConnection()},
            masked_dsns={"dr": mask_dsn(FAKE_DSN_DR)},
        )

        # 1) 异常信息：无口令明文，掩码形态保留用户名/主机便于排障
        with pytest.raises(DrcheckError) as exc_info:
            pool.connection("dr")
        exc_text = str(exc_info.value)
        assert exc_info.value.code == "E_DB_UNREACHABLE"
        assert FAKE_PASSWORD_DR not in exc_text
        assert "dr_user:***@" in exc_text

        # 2) 日志：捕获全文检查，无口令明文
        log_text = "\n".join(collected)
        assert log_text, "建连失败必须留日志"
        assert FAKE_PASSWORD_DR not in log_text
        assert "dr_user:***@" in log_text

        # 3) 步骤账：池的 record_step 从不传明文 DSN
        ledger = StepLedger(batch_no="B-01", env="dr")
        pool.record_step(
            ledger,
            check_item_id="CK-01",
            sql_text='SELECT MAX("biz_ts") FROM "his_order_dtl"',
            env="dr",
            elapsed_ms=3.0,
            first_row=("2026-03-18 09:50:03",),
            evidence_lines=["HIS.dr.his_order_dtl.biz_ts@3"],
        )
        assert FAKE_PASSWORD_DR not in ledger.to_jsonl_text()

        # 双保险：即使调用方把原始 DSN 塞进入参，step_ledger 对凭据类参数名整值掩码
        ledger.record(check_item_id="CK-02", sql_text="SELECT 1", params={"dsn": FAKE_DSN_DR}, elapsed_ms=1.0, operator="test")
        assert FAKE_PASSWORD_DR not in ledger.to_jsonl_text()

        # describe() 概览也全部掩码
        assert FAKE_PASSWORD_DR not in str(pool.describe())
    finally:
        logger.removeHandler(handler)


def test_mask_dsn_keeps_host_masks_password():
    masked = mask_dsn(FAKE_DSN_DR)
    assert FAKE_PASSWORD_DR not in masked
    assert masked == f"postgresql://dr_user:***@dr-host:5432/drdb"


# ---------------------------------------------------------------- 缺 DSN：列出变量名，不降级
def test_missing_dsn_lists_both_env_names():
    with pytest.raises(DrcheckError) as exc_info:
        ReadOnlyPool.from_environ(environ={})
    assert exc_info.value.code == "E_PERMISSION_MISSING"
    text = str(exc_info.value)
    assert "DR_DB_DSN" in text
    assert "HIS_DB_DSN" in text
    assert "不静默改连本地替身" in (exc_info.value.detail or "")  # 缺凭据不降级为本地替身


def test_partial_dsn_lists_missing_variable_only():
    with pytest.raises(DrcheckError) as exc_info:
        ReadOnlyPool.from_environ(environ={"DR_DB_DSN": FAKE_DSN_DR})
    assert exc_info.value.code == "E_PERMISSION_MISSING"
    assert "HIS_DB_DSN" in str(exc_info.value)


def test_unknown_dsn_scheme_is_explicit():
    with pytest.raises(DrcheckError) as exc_info:
        ReadOnlyPool.from_environ(environ={"DR_DB_DSN": "oracle://u:p@h/orcl", "HIS_DB_DSN": FAKE_DSN_PROD})
    assert exc_info.value.code == "E_DIALECT_UNKNOWN"


# ---------------------------------------------------------------- 跨环境隔离
def test_env_isolation_dr_failure_does_not_pollute_prod():
    dr_attempts = {"n": 0}
    prod_conn = StubConnection()

    def dr_factory():
        dr_attempts["n"] += 1
        raise ConnectionError(f"could not connect to {FAKE_DSN_DR}")

    pool = ReadOnlyPool({"dr": dr_factory, "prod": lambda: prod_conn}, probe_timeout_s=5.0)

    with pytest.raises(DrcheckError) as exc_info:
        pool.connection("dr")
    assert exc_info.value.code == "E_DB_UNREACHABLE"
    assert FAKE_PASSWORD_DR not in str(exc_info.value)

    # dr 出错不影响 prod：取连接 + 探活自检都正常
    assert pool.connection("prod") is prod_conn
    result = pool.health_check("prod", "his_order_dtl", "biz_ts")
    assert result.row_count == 850
    assert result.dialect == "postgresql"
    assert result.max_ts.value == "2026-03-18 09:50:03"

    # prod 连接已缓存（工厂不再被调用）；dr 可重试且仍失败
    assert pool.connection("prod") is prod_conn
    with pytest.raises(DrcheckError):
        pool.connection("dr")
    assert dr_attempts["n"] == 2


def test_health_check_failure_invalidates_only_that_env():
    calls = {"dr": 0, "prod": 0}
    prod_conn = StubConnection()

    def dr_factory():
        calls["dr"] += 1
        return StubConnection(error=_PgError("canceling statement due to statement timeout"))

    def prod_factory():
        calls["prod"] += 1
        return prod_conn

    pool = ReadOnlyPool({"dr": dr_factory, "prod": prod_factory})

    with pytest.raises(DrcheckError) as exc_info:
        pool.health_check("dr", "his_order_dtl", "biz_ts")
    assert exc_info.value.code == "E_DB_TIMEOUT"

    # 探活失败的连接被作废：下次取连接重新建（工厂再次被调用）
    pool.connection("dr")
    assert calls["dr"] == 2
    # prod 不受影响：首次使用时才建连，且连接正常
    assert pool.connection("prod") is prod_conn
    assert calls["prod"] == 1


# ---------------------------------------------------------------- 探活超时参数生效
def test_probe_timeout_param_effective():
    conn = StubConnection()
    pool = ReadOnlyPool({"dr": lambda: conn}, probe_timeout_s=7.5)
    pool.health_check("dr", "his_order_dtl", "biz_ts")
    assert conn.timeouts == [7.5]  # 阈值解析结果的 probe_timeout_s 传到连接

    default_pool = ReadOnlyPool({"dr": lambda: conn})
    assert default_pool.probe_timeout_s == 30.0  # 接口参数默认 30s
    default_pool.health_check("dr", "his_order_dtl", "biz_ts")
    assert conn.timeouts[-1] == 30.0

    default_pool.health_check("dr", "his_order_dtl", "biz_ts", timeout_s=2.0)
    assert conn.timeouts[-1] == 2.0  # 可按次覆盖

    with pytest.raises(DrcheckError) as exc_info:
        ReadOnlyPool({"dr": lambda: conn}, probe_timeout_s=0)
    assert exc_info.value.code == "E_THRESHOLD_OUT_OF_RANGE"


# ---------------------------------------------------------------- 真实工厂：只读属性被设置（假驱动）
class _FakeDriverCursor:
    def __init__(self, sink: list[str]) -> None:
        self._sink = sink

    def execute(self, sql: str, params=None) -> None:
        self._sink.append(sql)

    def close(self) -> None:
        pass


class _FakeDriverConnection:
    def __init__(self, sink: list[str]) -> None:
        self._sink = sink

    def cursor(self) -> _FakeDriverCursor:
        return _FakeDriverCursor(self._sink)

    def close(self) -> None:
        pass


def test_pymysql_factory_sets_readonly_on_fake_driver(monkeypatch):
    executed: list[str] = []
    connect_calls: list[dict] = []

    module = ModuleType("pymysql")

    def fake_connect(**kwargs):
        connect_calls.append(kwargs)
        return _FakeDriverConnection(executed)

    module.connect = fake_connect
    monkeypatch.setitem(sys.modules, "pymysql", module)

    conn = make_pymysql_factory(FAKE_DSN_PROD)()
    assert "SET SESSION TRANSACTION READ ONLY" in executed, "pymysql 建连必须置会话只读"
    # 口令只作为参数传给驱动，不进池可见文本
    assert connect_calls[0]["password"] == FAKE_PASSWORD_PROD
    assert connect_calls[0]["host"] == "his-host"


def test_psycopg_factory_sets_readonly_on_fake_driver(monkeypatch):
    executed: list[str] = []
    connect_calls: list[str] = []

    module = ModuleType("psycopg")

    def fake_connect(dsn):
        connect_calls.append(dsn)
        return _FakeDriverConnection(executed)

    module.connect = fake_connect
    monkeypatch.setitem(sys.modules, "psycopg", module)

    conn = make_psycopg_factory(FAKE_DSN_DR)()
    assert "TRANSACTION READ ONLY" in executed[0], "psycopg 建连必须置会话只读"
    assert executed[0] == "SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY"
    assert connect_calls[0] == FAKE_DSN_DR  # DSN 只到驱动边界


def test_from_environ_builds_isolated_factories(monkeypatch):
    psycopg_executed: list[str] = []
    pymysql_executed: list[str] = []

    psycopg_module = ModuleType("psycopg")
    psycopg_module.connect = lambda dsn: _FakeDriverConnection(psycopg_executed)
    pymysql_module = ModuleType("pymysql")
    pymysql_module.connect = lambda **kwargs: _FakeDriverConnection(pymysql_executed)
    monkeypatch.setitem(sys.modules, "psycopg", psycopg_module)
    monkeypatch.setitem(sys.modules, "pymysql", pymysql_module)

    pool = ReadOnlyPool.from_environ(
        environ={"DR_DB_DSN": FAKE_DSN_DR, "HIS_DB_DSN": FAKE_DSN_PROD},
        probe_timeout_s=11.0,
    )
    assert pool.probe_timeout_s == 11.0
    # dr → psycopg 工厂，prod → pymysql 工厂（按 DSN scheme 推断）
    pool.connection("dr")
    pool.connection("prod")
    assert "TRANSACTION READ ONLY" in psycopg_executed[0]
    assert "SET SESSION TRANSACTION READ ONLY" in pymysql_executed[0]
    # 展示面全部掩码
    described = str(pool.describe())
    assert FAKE_PASSWORD_DR not in described and FAKE_PASSWORD_PROD not in described
    assert "dr_user:***@" in described and "his_user:***@" in described


# ---------------------------------------------------------------- 缺驱动：显式报错 + 懒导入
def test_missing_driver_reports_permission_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "pymysql", None)  # 强制 import pymysql 抛 ImportError
    with pytest.raises(DrcheckError) as exc_info:
        make_pymysql_factory(FAKE_DSN_PROD)
    assert exc_info.value.code == "E_PERMISSION_MISSING"
    text = str(exc_info.value)
    assert "pymysql" in text
    assert FAKE_PASSWORD_PROD not in text  # 报错里的连接目标也是掩码形态


def test_drivers_are_lazily_imported_at_module_top():
    """驱动 import 一律在函数内（懒导入）：源码扫描顶层不得出现 psycopg/pymysql。"""
    source = (Path(__file__).resolve().parents[1] / "drcheck" / "exec" / "readonly_pool.py").read_text(encoding="utf-8")
    offenders = [
        line
        for line in source.splitlines()
        if re.match(r"(import|from)\s+(psycopg|pymysql)\b", line.strip()) and not line[:1].isspace()
    ]
    assert offenders == [], f"模块顶层不得 import 驱动：{offenders}"