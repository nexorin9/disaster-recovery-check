# -*- coding: utf-8 -*-
"""schema 预检与 LIMIT 1 试跑（M2 正确性闸门）。

模型查错库或查错列会把不达标误判成达标（假阴性，最危险）。因此执行前必须：
先表列存在性与类型预检，再 LIMIT 1 试跑，校验返回列与 expected_metric 是否匹配。
**预检不过只落结构化错误码，判定装配由 verdict 层做**——一律指向「待补证据」，
绝不判达标。

预检失败分类五类，处置路径不同（错误码为新增字符串码，交主 Agent 登记）：
E_SCHEMA_TABLE_MISSING（表不存在）/ E_SCHEMA_COLUMN_MISSING（列不存在）/
E_SCHEMA_TYPE_MISMATCH（类型不符或返回列与 expected_metric 不匹配）/
E_SCHEMA_VIEW_TIMEOUT（视图超时）/ E_SCHEMA_NO_PERMISSION（无权限）。

串联顺序固定：先 sql_guard（便宜、无副作用）→ 再 schema 预检 → 再 LIMIT 1 →
最后全量取数（全量取数由后续任务的只读连接池执行，本模块经注入的连接工厂接口
访问数据库，不依赖任何驱动；测试用替身连接）。

预检结果缓存到批次内（同一表列只探一次），缓存键含环境标识，跨库不复用。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Protocol, runtime_checkable

from ..verify.verdict import VERDICT_MISSING
from .sql_guard import GuardResult, SqlGuardConfig, inspect_sql

# ---- 新增错误码（字符串码，交主 Agent 登记进 ERROR_CODES） ----
E_TABLE_MISSING = "E_SCHEMA_TABLE_MISSING"
E_COLUMN_MISSING = "E_SCHEMA_COLUMN_MISSING"
E_TYPE_MISMATCH = "E_SCHEMA_TYPE_MISMATCH"
E_VIEW_TIMEOUT = "E_SCHEMA_VIEW_TIMEOUT"
E_NO_PERMISSION = "E_SCHEMA_NO_PERMISSION"
E_PROBE_FAILED = "E_SCHEMA_PROBE_FAILED"

# 列元数据查询：标准 information_schema 口径；方言差异（Oracle/达梦等）由后续
# 方言适配层改写，本模块保持注入式边界，不硬编码任何驱动。
METADATA_SQL = (
    "SELECT column_name, data_type FROM information_schema.columns "
    "WHERE lower(table_name) = lower(%s)"
)

# 类型族：expected_type 与实际类型的兼容判定（子串互含或同族即兼容）
_TYPE_FAMILIES: dict[str, frozenset[str]] = {
    "timestamp": frozenset({"timestamp", "timestamptz", "datetime", "date", "time"}),
    "int": frozenset({"int", "integer", "bigint", "smallint", "int4", "int8", "serial", "number"}),
    "numeric": frozenset({"numeric", "decimal", "number", "float", "double", "real", "money"}),
    "text": frozenset({"text", "varchar", "char", "nvarchar", "clob", "string"}),
}


@runtime_checkable
class ReadOnlyCursor(Protocol):
    """只读游标的最小协议（真实连接由只读连接池提供，测试用替身）。"""

    @property
    def description(self):  # noqa: D102 —— list[tuple] 或 None
        ...

    def fetchone(self):  # noqa: D102
        ...


@runtime_checkable
class ReadOnlyConnection(Protocol):
    """只读连接的最小协议。"""

    def execute(self, sql: str, params: tuple | None = None) -> ReadOnlyCursor:  # noqa: D102
        ...


# 连接工厂：调用方注入；本模块绝不自行建连
ConnFactory = Callable[[], ReadOnlyConnection]


@dataclass
class ProbeRequest:
    """一次预检请求：环境标识 + 表 + 列 + 期望指标/类型。"""

    env: str
    table: str
    columns: tuple[str, ...] = ()
    expected_metric: str = ""
    expected_type: str = ""


class _ProbeFailure(Exception):
    """预检内部失败信号：携带分类错误码。"""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


@dataclass
class ProbeResult:
    """结构化预检结果。ok=False 时 verdict_hint 一律指向「待补证据」，
    最终判定由 verdict 层装配，本模块不出达标/不达标结论。"""

    ok: bool
    code: str
    message: str
    env: str
    table: str
    columns: list[str] = field(default_factory=list)
    column_types: dict[str, str] = field(default_factory=dict)
    trial_columns: list[str] = field(default_factory=list)
    first_row: dict | None = None
    cached: bool = False

    @property
    def verdict_hint(self) -> str:
        return "" if self.ok else VERDICT_MISSING


def _classify_error(exc: Exception) -> tuple[str, str]:
    """把连接层异常归类到五类预检错误码（处置路径不同）。"""
    msg = str(exc).lower()
    if any(k in msg for k in ("no such table", "does not exist", "ora-00942", "table not found", "表不存在", "对象不存在")):
        return E_TABLE_MISSING, f"表不存在或不可见：{exc}"
    if any(k in msg for k in ("no such column", "unknown column", "ora-00904", "invalid identifier", "column not found", "列不存在")):
        return E_COLUMN_MISSING, f"列不存在：{exc}"
    if any(k in msg for k in ("permission", "denied", "privilege", "unauthorized", "ora-01031", "权限", "授权")):
        return E_NO_PERMISSION, f"只读账号无权限：{exc}"
    if any(k in msg for k in ("timeout", "timed out", "超时")):
        return E_VIEW_TIMEOUT, f"视图/查询超时：{exc}"
    return E_PROBE_FAILED, f"预检失败：{exc}"


def _type_compatible(expected: str, actual: str) -> bool:
    """类型兼容判定：精确/子串互含/同族之一成立即兼容。"""
    e = expected.lower().replace(" ", "").replace("_", "")
    a = actual.lower().replace(" ", "").replace("_", "")
    if not e or not a:
        return True  # 未给定期望类型则跳过
    if e == a or e in a or a in e:
        return True
    base = a.split("(")[0]
    family = _TYPE_FAMILIES.get(e) or _TYPE_FAMILIES.get(base)
    if family and base in family:
        return True
    # 反向：期望值本身是某族成员，实际类型也落在同族
    for key, members in _TYPE_FAMILIES.items():
        if e in members and base in members:
            return True
    return False


class SchemaProber:
    """批次内复用的预检器：同一表列只探一次（缓存键含环境标识，跨库不复用）。"""

    def __init__(self, conn_factory: ConnFactory) -> None:
        self._conn_factory = conn_factory
        # 缓存键：("meta", env, table) / ("trial", env, table, columns, metric)
        self._cache: dict[tuple, dict] = {}

    def probe(self, request: ProbeRequest) -> ProbeResult:
        """执行预检：表列元数据 → 类型 → LIMIT 1 试跑 → expected_metric 匹配。"""
        # ---- 1) 表列元数据（批次内缓存） ----
        meta_key = ("meta", request.env, request.table.lower())
        meta_entry = self._cache.get(meta_key)
        meta_cached = meta_entry is not None
        if meta_cached:
            column_types: dict[str, str] = meta_entry["types"]
        else:
            try:
                column_types = self._fetch_column_types(request.table)
            except _ProbeFailure as exc:
                return self._fail(request, exc.code, exc.message, cached=False)
            except Exception as exc:  # 连接层异常统一归类
                code, message = _classify_error(exc)
                return self._fail(request, code, message, cached=False)
            self._cache[meta_key] = {"types": column_types}

        if not column_types:
            return self._fail(request, E_TABLE_MISSING, f"表 {request.table} 不存在或无可见列（预检不过，判待补证据）", cached=meta_cached)

        lower_types = {name.lower(): dtype for name, dtype in column_types.items()}
        missing = [col for col in request.columns if col.lower() not in lower_types]
        if missing:
            return self._fail(
                request,
                E_COLUMN_MISSING,
                f"列不存在：{', '.join(missing)}（表 {request.table}；预检不过，判待补证据）",
                column_types=column_types,
                cached=meta_cached,
            )

        if request.expected_type:
            actual = lower_types.get(request.columns[0].lower(), "") if request.columns else ""
            if request.columns and not _type_compatible(request.expected_type, actual):
                return self._fail(
                    request,
                    E_TYPE_MISMATCH,
                    f"类型不符：期望 {request.expected_type}，实际 {actual}（列 {request.columns[0]}）",
                    column_types=column_types,
                    cached=meta_cached,
                )

        # ---- 2) LIMIT 1 试跑（批次内缓存，键含环境标识） ----
        trial_key = (
            "trial",
            request.env,
            request.table.lower(),
            tuple(col.lower() for col in request.columns),
            request.expected_metric.lower(),
        )
        trial_entry = self._cache.get(trial_key)
        if trial_entry is not None:
            return ProbeResult(
                ok=True,
                code="",
                message="预检通过（缓存命中）",
                env=request.env,
                table=request.table,
                columns=list(request.columns),
                column_types=column_types,
                trial_columns=trial_entry["labels"],
                first_row=trial_entry["first_row"],
                cached=True,
            )

        try:
            labels, first_row = self._run_trial(request)
        except _ProbeFailure as exc:
            return self._fail(request, exc.code, exc.message, column_types=column_types, cached=meta_cached)
        except Exception as exc:
            code, message = _classify_error(exc)
            return self._fail(request, code, message, column_types=column_types, cached=meta_cached)

        # 返回列与 expected_metric 匹配校验
        if request.expected_metric:
            label_set = {label.lower() for label in labels}
            if request.expected_metric.lower() not in label_set:
                return self._fail(
                    request,
                    E_TYPE_MISMATCH,
                    f"返回列与 expected_metric 不匹配：期望 {request.expected_metric}，实际返回 {labels or '（无列）'}",
                    column_types=column_types,
                    trial_columns=labels,
                    cached=meta_cached,
                )

        self._cache[trial_key] = {"labels": labels, "first_row": first_row}
        return ProbeResult(
            ok=True,
            code="",
            message="预检通过",
            env=request.env,
            table=request.table,
            columns=list(request.columns),
            column_types=column_types,
            trial_columns=labels,
            first_row=first_row,
            cached=False,
        )

    # ---- 内部步骤 ----

    def _fetch_column_types(self, table: str) -> dict[str, str]:
        conn = self._conn_factory()
        cursor = conn.execute(METADATA_SQL, (table,))
        rows = cursor.fetchall() or []
        return {str(row[0]): str(row[1]) for row in rows}

    def _run_trial(self, request: ProbeRequest) -> tuple[list[str], dict | None]:
        if not request.columns:
            return [], None
        select_list = ", ".join(request.columns)
        trial_sql = f"SELECT {select_list} FROM {request.table} LIMIT 1"
        conn = self._conn_factory()
        cursor = conn.execute(trial_sql)
        description = cursor.description or []
        labels = [str(item[0]) for item in description]
        row = cursor.fetchone()
        first_row = dict(zip(labels, row)) if row is not None else None
        return labels, first_row

    def _fail(
        self,
        request: ProbeRequest,
        code: str,
        message: str,
        column_types: dict[str, str] | None = None,
        trial_columns: list[str] | None = None,
        cached: bool = False,
    ) -> ProbeResult:
        return ProbeResult(
            ok=False,
            code=code,
            message=message,
            env=request.env,
            table=request.table,
            columns=list(request.columns),
            column_types=column_types or {},
            trial_columns=trial_columns or [],
            first_row=None,
            cached=cached,
        )


@dataclass
class OrchestrationResult:
    """guard_then_probe 的编排结果。

    stage 取值：
    * ``blocked_by_guard`` —— 白名单拦截，**未打库**（便宜、无副作用优先）；
    * ``probe_failed``     —— 预检/试跑不过，携分类错误码，verdict 层判「待补证据」；
    * ``ready``            —— 预检与 LIMIT 1 试跑通过，full_fetch_sql 交只读连接池全量取数。
    """

    stage: str
    guard: GuardResult
    probe: ProbeResult | None = None
    full_fetch_sql: str = ""


def guard_then_probe(
    sql: str,
    request: ProbeRequest,
    conn_factory: ConnFactory,
    guard_config: SqlGuardConfig | None = None,
    prober: SchemaProber | None = None,
) -> OrchestrationResult:
    """固定串联编排：sql_guard → schema 预检 → LIMIT 1 试跑 →（就绪后）全量取数。

    全量取数不在本函数内执行：真实执行连接由只读连接池（后续任务）提供，
    这里只把通过预检的 SQL 原文与预检结果交还编排层。
    """
    guard = inspect_sql(sql, guard_config)
    if not guard.allowed:
        return OrchestrationResult("blocked_by_guard", guard, None, sql)

    active_prober = prober or SchemaProber(conn_factory)
    probe = active_prober.probe(request)
    if not probe.ok:
        return OrchestrationResult("probe_failed", guard, probe, sql)
    return OrchestrationResult("ready", guard, probe, sql)
