# -*- coding: utf-8 -*-
"""跨库只读 SQL 取数适配（task 31 · 取数形态二「只读 SQL」）。

对一条 CheckItem（四元组 + 指标）取数，产出统一 Measurement（九字段齐全）。
连接经「环境 → 只读连接」工厂注入（生产路径来自 exec/readonly_pool.ReadOnlyPool，
测试注入替身连接）：本模块绝不自行建连、不持有任何凭据——模型侧只见 SQL 文本
与结果，连接串与口令只存在于连接池内部。

两条取数路径：
1. **清单驱动**：未给 sql_text 时按四元组 + 指标生成确定性只读 SQL
   （max_ts → ``SELECT MAX(col) FROM table``；row_count → ``SELECT COUNT(*)``；
   checksum → 取列值后算摘要；exists → ``SELECT 1 ... LIMIT 1``），
   标识符引用一律走 dialects 的 quote（方言差异封在方言层）。
2. **模型写码驱动**：给了 sql_text 则先过 sql_guard 白名单 → schema_probe 预检
   （复用 guard_then_probe 的固定串联），通过后才执行；拦截或预检不过一律携带
   对应错误码抛出（判定装配归 verdict 层，指向「待补证据」），绝不打到库上。

失败路径（dialects.map_db_error 统一映射 + 适配层解码检查）：
连不上 E_DB_UNREACHABLE / 只读账号无权限 E_DB_NO_PERMISSION /
字段改名 E_DB_TABLE_COLUMN_MISSING / 方言差异 E_DB_SYNTAX_ERROR /
非 UTF-8 结果集 E_FILE_UNDECODABLE / 视图超时 E_DB_TIMEOUT。

取数顺序稳定：批量接口按 check_item_id 排序取数，配合注入的时刻/耗时口径，
同批次结果逐项可复现。
"""

from __future__ import annotations

import hashlib
import time
from datetime import datetime
from typing import Any, Callable

from ..core.errors import DrcheckError
from ..core.logging_setup import get_logger
from ..core.measurement import Measurement
from ..exec.schema_probe import (
    ProbeRequest,
    SchemaProber,
    SqlGuardConfig,
    guard_then_probe,
)
from ..exec.step_ledger import StepLedger, mask_secret
from ..ingest.checklist_reader import CheckItem
from ..verify.evidence import EntityRef
from .dialects import DialectAdapter, map_db_error, normalize_timestamp

TOOL_NAME = "sql_readonly"
"""只读 SQL 路径的 tool_name（三形态一致性比对中唯一允许不同的字段）。"""

METRIC_MAX_TS = "max_ts"
METRIC_ROW_COUNT = "row_count"
METRIC_CHECKSUM = "checksum"
METRIC_EXISTS = "exists"
SUPPORTED_METRICS: tuple[str, ...] = (
    METRIC_MAX_TS,
    METRIC_ROW_COUNT,
    METRIC_CHECKSUM,
    METRIC_EXISTS,
)

# 新增错误码（字符串码，交主 Agent 登记进 ERROR_CODES）：指标未登记
E_METRIC_UNKNOWN = "E_METRIC_UNKNOWN"

# 必须绑定具体列的指标：缺列即判「待补证据（字段缺失）」（与 verdict 层口径一致）
_COLUMN_REQUIRED_METRICS = frozenset({METRIC_MAX_TS, METRIC_CHECKSUM})


def generate_readonly_sql(item: CheckItem, quote: Callable[[str], str]) -> str:
    """按四元组 + 指标生成确定性只读 SQL；标识符引用经方言 quote。

    :param quote: 方言标识符引用函数（DialectAdapter.quote）。
    :raises DrcheckError: 指标未登记 → E_METRIC_UNKNOWN；
        max_ts / checksum 缺 biz_ts_column → E_FIELD_MISSING（不猜列）。
    """
    metric = (item.metric or "").strip().lower()
    if metric not in SUPPORTED_METRICS:
        raise DrcheckError(
            E_METRIC_UNKNOWN,
            f"核查项 {item.check_item_id} 的取数指标未登记：{item.metric!r}",
            detail="仅支持 max_ts / row_count / checksum / exists；在关键业务清单补齐指标后重跑。",
        )
    table = quote(item.table_name)
    if metric == METRIC_ROW_COUNT:
        # 行数针对整张表，不绑定具体列
        return f"SELECT COUNT(*) FROM {table}"
    if metric == METRIC_EXISTS:
        return f"SELECT 1 FROM {table} LIMIT 1"
    column = (item.biz_ts_column or "").strip()
    if not column:
        raise DrcheckError(
            "E_FIELD_MISSING",
            f"清单第 {item.row_no} 行缺 biz_ts_column，指标 {metric} 无法绑定取数列",
            detail="在关键业务清单补齐业务时间戳列后重跑；补齐前该项只判「待补证据」，不得判达标。",
        )
    quoted = quote(column)
    if metric == METRIC_MAX_TS:
        return f"SELECT MAX({quoted}) FROM {table}"
    # checksum：取该列全部值，由适配层算 SHA-256 摘要（与 op_checksum 口径一致）
    return f"SELECT {quoted} FROM {table}"


def _decode_value(value: Any) -> str:
    """结果集取值归一为文本；bytes 必须可 UTF-8 解码。

    非 UTF-8 结果集是六类失败路径之一：显式报 E_FILE_UNDECODABLE，
    不猜编码、不替换字符、不静默跳过。
    """
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise DrcheckError(
                "E_FILE_UNDECODABLE",
                f"结果集不是 UTF-8 编码，无法解码：{exc}",
                detail="核对库端字符集与客户端编码约定（utf-8-sig → utf-8 → gbk → gb18030 探测不适用于 SQL 通道）。",
            ) from exc
    if value is None:
        return ""
    return str(value)


class _ExecOnlyView:
    """把 DB-API 连接适配成 schema_probe 的 ``execute(sql, params)`` 注入协议。

    schema_probe 经 conn.execute 访问数据库（其 ConnFactory 协议），而真实
    psycopg/pymysql 连接走 cursor().execute；本视图只做协议转接，不改变语义。
    """

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def execute(self, sql: str, params: tuple | None = None) -> Any:
        cursor = self._conn.cursor()
        if params is None:
            cursor.execute(sql)
        else:
            cursor.execute(sql, params)
        return cursor


class ReadOnlySqlAdapter:
    """跨库只读 SQL 取数适配（连接按环境注入；本模块不持有凭据）。"""

    def __init__(
        self,
        conn_for_env: Callable[[str], Any],
        *,
        measured_at: str | None = None,
        latency_ms: int | None = None,
        ledger: StepLedger | None = None,
    ) -> None:
        """
        :param conn_for_env: 环境标识（dr / prod）→ 只读连接；生产路径传
            ``ReadOnlyPool.connection`` 绑定方法，测试传替身路由。
        :param measured_at: 注入的实测时刻（口径见三形态一致性测试）；缺省取当前时刻。
        :param latency_ms: 注入的耗时（毫秒）；缺省实测（不足 1ms 记 1ms，
            保证「已实测且为正」，避免 0 与「未实测」歧义）。
        :param ledger: 可选步骤账：每步落 SQL 原文 / 入参（无凭据）/ 首行 / 耗时 / 证据行。
        """
        self._conn_for_env = conn_for_env
        self._measured_at = measured_at
        self._latency_ms = latency_ms
        self._ledger = ledger
        self._logger = get_logger("sql_adapter")

    # ---- 单条取数 ----

    def measure(
        self,
        item: CheckItem,
        *,
        sql_text: str = "",
        measured_at: str | None = None,
        latency_ms: int | None = None,
        evidence_row_no: int = 0,
        guard_config: SqlGuardConfig | None = None,
        prober: SchemaProber | None = None,
    ) -> Measurement:
        """对一条 CheckItem 取数并产出统一 Measurement（九字段齐全）。

        :param sql_text: 给定的 SQL 原文（模型写码路径）：先过 guard_then_probe
            （白名单 → schema 预检 → LIMIT 1 试跑），通过后才执行；未给则按
            四元组 + 指标生成确定性只读 SQL。
        :param evidence_row_no: 证据行行号。默认 0 = 聚合取数不回指具体行
            （与 evidence.py 的「0 表示未指向具体行」口径一致）；调用方掌握
            行定位（如与快照交叉核对）时可显式传入。
        :raises DrcheckError: 六类失败路径各对应统一错误码（见模块 docstring）。
        """
        conn = self._conn_for_env(item.env)
        # 方言从连接自检识别（识别失败显式报 E_DIALECT_UNKNOWN，不静默用默认方言）
        dialect = DialectAdapter.connect_and_detect(conn)

        given_sql = (sql_text or "").strip()
        if given_sql:
            # ---- 模型写码路径：白名单 → 预检（固定串联），通过后才执行 ----
            request = ProbeRequest(
                env=item.env,
                table=item.table_name,
                columns=tuple(c for c in ((item.biz_ts_column or "").strip(),) if c),
                expected_metric=(item.biz_ts_column or "").strip(),
            )
            orch = guard_then_probe(
                given_sql,
                request,
                lambda: _ExecOnlyView(conn),
                guard_config=guard_config,
                prober=prober,
            )
            if orch.stage == "blocked_by_guard":
                violation = orch.guard.violations[0]
                raise DrcheckError(
                    violation.code,
                    f"模型 SQL 被白名单拦截：{violation.snippet}",
                    detail=violation.suggestion,
                )
            if orch.stage == "probe_failed":
                assert orch.probe is not None
                raise DrcheckError(
                    orch.probe.code,
                    f"schema 预检不过（判「待补证据」，归 verdict 层装配）：{orch.probe.message}",
                )
            final_sql = orch.full_fetch_sql
        else:
            # ---- 清单驱动路径：确定性只读 SQL（标识符引用走方言 quote） ----
            final_sql = generate_readonly_sql(item, dialect.quote)

        started = time.perf_counter()
        rows = self._execute(conn, final_sql)
        elapsed_ms = (time.perf_counter() - started) * 1000.0

        observed = self._observed_value(item, rows)
        metric = (item.metric or "").strip().lower()
        # row_count / exists 针对整张表：证据行与来源的列位记 *（与 verdict.py / 文件投递路径口径一致）
        column = (item.biz_ts_column or "").strip()
        evidence_column = column if metric in (METRIC_MAX_TS, METRIC_CHECKSUM) else "*"
        ref = EntityRef(item.system_code, item.env, item.table_name, evidence_column)
        stamp = measured_at or self._measured_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if latency_ms is not None:
            resolved_latency = int(latency_ms)
        elif self._latency_ms is not None:
            resolved_latency = int(self._latency_ms)
        else:
            resolved_latency = max(1, int(round(elapsed_ms)))

        measurement = Measurement(
            item_no=item.manual_item_no,
            check_item_id=item.check_item_id,
            observed_value=observed,
            measured_at=stamp,
            source=f"{item.system_code}.{item.env}.{item.table_name}.{evidence_column}",
            evidence_lines=[ref.evidence(evidence_row_no)],
            sql_text=final_sql,
            latency_ms=resolved_latency,
            tool_name=TOOL_NAME,
            env=item.env,
        )
        self._record(item, measurement, rows, resolved_latency)
        return measurement

    # ---- 批量取数（顺序稳定、结果可复现） ----

    def measure_batch(
        self,
        items: list[CheckItem],
        **kwargs: Any,
    ) -> list[Measurement]:
        """批量取数：按 check_item_id 排序后逐条取数。

        排序保证同批次结果可复现；配合注入的 measured_at / latency_ms 口径，
        两次运行产出的 Measurement 列表逐项相等。
        """
        ordered = sorted(items, key=lambda it: it.check_item_id)
        return [self.measure(it, **kwargs) for it in ordered]

    # ---- 内部步骤 ----

    def _execute(self, conn: Any, sql: str) -> list[tuple]:
        """执行只读 SQL 取全部行；原生异常经 dialects.map_db_error 映射统一错误码。"""
        try:
            cursor = conn.cursor()
            cursor.execute(sql)
            rows = [tuple(row) for row in (cursor.fetchall() or [])]
            close = getattr(cursor, "close", None)
            if callable(close):
                close()
        except DrcheckError:
            raise
        except Exception as exc:
            code = map_db_error(exc)
            message = mask_secret(f"{type(exc).__name__}: {exc}")
            self._logger.error("取数失败 [%s]：%s（SQL：%s）", code, message, mask_secret(sql))
            raise DrcheckError(code, message, detail=sql) from exc
        return rows

    @staticmethod
    def _observed_value(item: CheckItem, rows: list[tuple]) -> str:
        """按指标把结果行归一为实测值文本（与文件投递路径的算子口径一致）。"""
        metric = (item.metric or "").strip().lower()
        if metric == METRIC_MAX_TS:
            raw = rows[0][0] if rows else None
            text = _decode_value(raw)
            if not text.strip():
                # 空表 / 无时间戳：记空值，判定归 verdict 层（待补证据），不猜值
                return ""
            return normalize_timestamp(text).value  # 统一为 naive 本地时间秒
        if metric == METRIC_ROW_COUNT:
            return str(int(_decode_value(rows[0][0]) if rows else 0))
        if metric == METRIC_CHECKSUM:
            values = [_decode_value(row[0]) for row in rows]
            if not values:
                return ""
            # 与 verify/operators.op_checksum 同口径：按行序换行拼接后 SHA-256
            return hashlib.sha256("\n".join(values).encode("utf-8")).hexdigest()
        if metric == METRIC_EXISTS:
            return "存在" if rows else "空表"
        raise DrcheckError(E_METRIC_UNKNOWN, f"核查项 {item.check_item_id} 的取数指标未登记：{item.metric!r}")

    def _record(self, item: CheckItem, measurement: Measurement, rows: list[tuple], latency_ms: int) -> None:
        """步骤账留痕（R4 可追溯）：只落 SQL 原文与结果元数据，凭据不入账。"""
        if self._ledger is None:
            return
        self._ledger.record(
            check_item_id=item.check_item_id,
            sql_text=measurement.sql_text,
            params={"env": measurement.env, "metric": item.metric, "table": item.table_name},
            first_row=rows[0] if rows else None,
            elapsed_ms=float(latency_ms),
            operator=TOOL_NAME,
            evidence_lines=measurement.evidence_lines,
        )