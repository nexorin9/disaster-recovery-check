# -*- coding: utf-8 -*-
"""SQLite 存储层：批次 / 条目 / 核查项 / 实测值 / 证据 / 步骤账 / 回执。

职责（任务 id 11）：

* 七张核心表 + v2 支撑表全部落 SQLite，默认路径 ``~/.dr-check/state.db``，
  环境变量 ``DRCHECK_HOME`` 可覆盖（测试里用 ``tmp_path`` 注入）；
* schema 由 :mod:`drcheck.state.migrations` 的显式迁移脚本管理版本
  （``PRAGMA user_version`` 跟踪），**导入本模块不会改任何表结构**，
  只有 :meth:`Store.migrate` 被调用时才落 DDL；
* 按核查项 id 一次取全（结论 + 实测值 + 证据 + 步骤账），UI 层不拼多次查询；
* 并发保护：多进程同时开同一批次时用「SQLite 事务 + 文件锁」双保险，
  第二个打开者报「批次被占用」（``E_BATCH_OCCUPIED``）而非互相覆盖；
* 批次可导出为可搬运 bundle（zip 内 JSONL/JSON），导入后核查项与证据完整。

凭据 / DSN 不落盘：本模块只存业务数据；``sql_text`` / ``params`` 等字段
由调用方保证不含口令（步骤账脱敏是执行层的约束，见 task 28）。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass, field, fields
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from ..core.errors import DrcheckError
from .migrations import SCHEMA_VERSION, migrate, read_version

# ---------------------------------------------------------------------------
# 内部小工具
# ---------------------------------------------------------------------------


def _now() -> str:
    """统一的时间戳格式（与结论表 / 步骤账一致）。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _pid_alive(pid: int) -> bool:
    """判断进程是否存活，用于清理崩溃遗留的死锁文件。

    选型说明（Windows 兼容）：

    * Windows 上 ``os.kill(pid, 0)`` 会直接终止进程，不能用；改用
      ``kernel32.OpenProcess`` + ``GetExitCodeProcess`` 只查句柄不发信号。
      打不开句柄（进程不存在）按「已死」处理——单岗桌面工具语境下，
      查不到句柄的锁几乎必然是崩溃遗留；
    * POSIX 上用 ``os.kill(pid, 0)`` 做存活探测，``PermissionError``
      表示进程存在但不归当前用户，按「存活」保守处理。
    """
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


# ---------------------------------------------------------------------------
# 记录结构（字段名与列名一一对应，便于通用装载）
# ---------------------------------------------------------------------------


@dataclass
class BatchRecord:
    """批次行：批次号与状态等。"""

    batch_no: str
    status: str
    owner: str
    drill_date: str
    notes: str
    created_at: str
    updated_at: str


@dataclass
class ManualItemRecord:
    """手册条目行（item_no 是权威锚）。"""

    id: int
    batch_no: str
    item_no: str
    item_text: str
    metric: str
    threshold_source: str
    applicable: str
    row_no: int
    source: str
    created_at: str


@dataclass
class CheckItemRecord:
    """核查项行：四元组 + 指标 + 阈值 + 结论 + 人工确认位。"""

    id: int
    batch_no: str
    check_item_id: str
    manual_item_no: str
    system_code: str
    env: str
    table_name: str
    biz_ts_column: str
    metric: str
    threshold_value: str
    threshold_source: str
    row_no: int
    verdict: str
    issues: str
    confirmed: bool
    confirmed_by: str
    confirmed_at: str
    created_at: str
    updated_at: str


@dataclass
class MeasurementRecord:
    """实测值行（对齐 spec §2 的 Measurement 结构）。"""

    id: int
    batch_no: str
    check_item_id: str
    item_no: str
    observed_value: str
    measured_at: str
    source: str
    sql_text: str
    latency_ms: int
    tool_name: str


@dataclass
class EvidenceRecord:
    """证据行（``system.env.table.column@行号`` 回指）。"""

    id: int
    batch_no: str
    check_item_id: str
    evidence_line: str
    source_file: str
    row_no: int


@dataclass
class StepLedgerRecord:
    """步骤账行：六项留痕（SQL 原文 / 入参 / 结果首行 / 耗时 / 操作者 / 证据行）。"""

    id: int
    batch_no: str
    check_item_id: str
    seq: int
    sql_text: str
    params: str
    result_first_row: str
    latency_ms: int
    operator: str
    evidence_line: str
    at: str


@dataclass
class ReceiptRecord:
    """写回回执行：ITSM 受理后的回执号，可反查「哪条结论对应哪张工单」。"""

    id: int
    batch_no: str
    check_item_id: str
    idempotency_key: str
    ticket_id: str
    status: str
    http_status: int
    detail: str
    operator: str
    created_at: str


@dataclass
class TransitionRuleRecord:
    """状态迁移规则行（表名 + 允许的源态 + 目标态 + 触发者）。"""

    id: int
    from_state: str
    to_state: str
    trigger: str
    actor: str
    description: str


@dataclass
class TransitionEventRecord:
    """状态迁移事件账行：成功与拒绝都落账，拒绝带错误码。"""

    id: int
    batch_no: str
    from_state: str
    to_state: str
    trigger: str
    actor: str
    result: str
    error_code: str
    at: str


@dataclass
class EntityBindingRecord:
    """实体人工指定落库行：记操作者与时刻。"""

    id: int
    batch_no: str
    check_item_id: str
    system_code: str
    env: str
    database_name: str
    schema_name: str
    table_name: str
    column_name: str
    operator: str
    designated_at: str
    note: str


@dataclass
class IdempotencyKeyRecord:
    """幂等键登记行：两阶段（pending → done）。"""

    id: int
    idempotency_key: str
    batch_no: str
    check_item_id: str
    fingerprint: str
    status: str
    receipt_id: int
    created_at: str
    updated_at: str


@dataclass
class CheckDetail:
    """按核查项 id 一次取全的聚合结果（结论 + 实测值 + 证据 + 步骤账）。"""

    check_item: CheckItemRecord
    manual_item: ManualItemRecord | None
    measurements: list[MeasurementRecord] = field(default_factory=list)
    evidence: list[EvidenceRecord] = field(default_factory=list)
    steps: list[StepLedgerRecord] = field(default_factory=list)


def _load(cls: type, row: sqlite3.Row) -> Any:
    """把一行查询结果装载成 dataclass（字段名与列名对齐）。"""
    names = {f.name for f in fields(cls)}
    kwargs = {key: row[key] for key in row.keys() if key in names}
    obj = cls(**kwargs)
    if hasattr(obj, "confirmed"):
        obj.confirmed = bool(obj.confirmed)
    return obj


# ---------------------------------------------------------------------------
# bundle 导出/导入用的「表 → 列」清单（batch 作用域的表才进 bundle）
# ---------------------------------------------------------------------------

#: 批次作用域的表（导出时按 batch_no 过滤）；state_transitions 是全局规则表，不进 bundle。
BUNDLE_TABLES: tuple[str, ...] = (
    "batches",
    "manual_items",
    "check_items",
    "measurements",
    "evidence",
    "step_ledger",
    "receipts",
    "batch_transitions",
    "entity_bindings",
    "idempotency_keys",
)

_BUNDLE_COLUMNS: dict[str, tuple[str, ...]] = {
    "batches": ("batch_no", "status", "owner", "drill_date", "notes", "created_at", "updated_at"),
    "manual_items": ("batch_no", "item_no", "item_text", "metric", "threshold_source", "applicable", "row_no", "source", "created_at"),
    "check_items": ("batch_no", "check_item_id", "manual_item_no", "system_code", "env", "table_name", "biz_ts_column", "metric", "threshold_value", "threshold_source", "row_no", "verdict", "issues", "confirmed", "confirmed_by", "confirmed_at", "created_at", "updated_at"),
    "measurements": ("batch_no", "check_item_id", "item_no", "observed_value", "measured_at", "source", "sql_text", "latency_ms", "tool_name"),
    "evidence": ("batch_no", "check_item_id", "evidence_line", "source_file", "row_no"),
    "step_ledger": ("batch_no", "check_item_id", "seq", "sql_text", "params", "result_first_row", "latency_ms", "operator", "evidence_line", "at"),
    # receipts 带 id 导出：导入时重建 id 并用它重映射 idempotency_keys.receipt_id。
    "receipts": ("id", "batch_no", "check_item_id", "idempotency_key", "ticket_id", "status", "http_status", "detail", "operator", "created_at"),
    "batch_transitions": ("batch_no", "from_state", "to_state", "trigger", "actor", "result", "error_code", "at"),
    "entity_bindings": ("batch_no", "check_item_id", "system_code", "env", "database_name", "schema_name", "table_name", "column_name", "operator", "designated_at", "note"),
    "idempotency_keys": ("batch_no", "check_item_id", "idempotency_key", "fingerprint", "status", "receipt_id", "created_at", "updated_at"),
}

# 导入顺序：先父表后子表；receipts 要先于 idempotency_keys（后者引用前者 id）。
_BUNDLE_INSERT_ORDER: tuple[str, ...] = (
    "batches",
    "manual_items",
    "check_items",
    "measurements",
    "evidence",
    "step_ledger",
    "batch_transitions",
    "entity_bindings",
    "receipts",
    "idempotency_keys",
)

_BUNDLE_FORMAT = "drcheck-batch-bundle"
_BUNDLE_FORMAT_VERSION = 1


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------


class Store:
    """批次状态库的门面：迁移、CRUD、聚合查询、文件锁、bundle。

    一个实例持有一条 SQLite 连接；多实例指向同一文件时，靠 WAL +
    ``busy_timeout`` 保证库级串行，靠批次级文件锁保证「同一批次同时只被
    一个进程打开」。
    """

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path: Path = self._resolve_path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=30000")
        self._held_locks: set[str] = set()
        # 显式迁移：只有这里（或调用方主动 migrate()）才落 DDL，导入模块不会。
        self.migrate()

    # -- 路径与生命周期 -----------------------------------------------------

    @staticmethod
    def _resolve_path(db_path: str | Path | None) -> Path:
        """解析库文件路径：显式路径 > ``DRCHECK_HOME/state.db`` > ``~/.dr-check/state.db``。"""
        if db_path is not None:
            return Path(db_path)
        home = os.environ.get("DRCHECK_HOME", "").strip()
        if home:
            return Path(home) / "state.db"
        return Path.home() / ".dr-check" / "state.db"

    def close(self) -> None:
        """关闭连接；未释放的批次锁文件留给存活探测清理（崩溃恢复路径）。"""
        self._conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def migrate(self) -> int:
        """显式执行 schema 迁移，返回迁移后的版本号。"""
        return migrate(self._conn)

    def schema_version(self) -> int:
        """查询当前库的 schema 版本（不触发迁移）。"""
        return read_version(self._conn)

    # -- 事务 ---------------------------------------------------------------

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        """写事务：``BEGIN IMMEDIATE`` 立即拿写锁，失败回滚。"""
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
            self._conn.execute("COMMIT")
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise

    def _query(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        return list(self._conn.execute(sql, params).fetchall())

    def _query_one(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        return self._conn.execute(sql, params).fetchone()

    # -- 批次 ---------------------------------------------------------------

    def create_batch(
        self,
        batch_no: str,
        status: str = "未导入",
        owner: str = "",
        drill_date: str = "",
        notes: str = "",
    ) -> BatchRecord:
        """登记一个批次；批次号已存在即报 ``E_BATCH_EXISTS``（不覆盖）。"""
        batch_no = (batch_no or "").strip()
        if not batch_no:
            raise DrcheckError("E_FIELD_MISSING", "批次号不能为空")
        stamp = _now()
        with self._tx() as conn:
            exists = conn.execute(
                "SELECT 1 FROM batches WHERE batch_no = ?", (batch_no,)
            ).fetchone()
            if exists:
                raise DrcheckError("E_BATCH_EXISTS", f"批次已存在：{batch_no}")
            conn.execute(
                "INSERT INTO batches (batch_no, status, owner, drill_date, notes, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (batch_no, status, owner, drill_date, notes, stamp, stamp),
            )
        record = self.get_batch(batch_no)
        assert record is not None
        return record

    def get_batch(self, batch_no: str) -> BatchRecord | None:
        row = self._query_one("SELECT * FROM batches WHERE batch_no = ?", (batch_no,))
        return _load(BatchRecord, row) if row else None

    def list_batches(self) -> list[BatchRecord]:
        return [_load(BatchRecord, r) for r in self._query("SELECT * FROM batches ORDER BY created_at, batch_no")]

    def set_batch_status(self, batch_no: str, status: str) -> None:
        """直接写批次状态（状态机校验通过后调用；不走状态机的调用方自担校验责任）。"""
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE batches SET status = ?, updated_at = ? WHERE batch_no = ?",
                (status, _now(), batch_no),
            )
            if cur.rowcount == 0:
                raise DrcheckError("E_BATCH_NOT_FOUND", f"批次不存在：{batch_no}")

    def require_batch(self, batch_no: str) -> BatchRecord:
        record = self.get_batch(batch_no)
        if record is None:
            raise DrcheckError("E_BATCH_NOT_FOUND", f"批次不存在：{batch_no}")
        return record

    # -- 手册条目 -----------------------------------------------------------

    def add_manual_item(
        self,
        batch_no: str,
        item_no: str,
        item_text: str = "",
        metric: str = "",
        threshold_source: str = "",
        applicable: str = "",
        row_no: int = 0,
        source: str = "",
    ) -> bool:
        """登记手册条目；同批次同条目号幂等（重复导入零新增），返回是否新建。"""
        with self._tx() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO manual_items"
                " (batch_no, item_no, item_text, metric, threshold_source, applicable, row_no, source, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (batch_no, item_no, item_text, metric, threshold_source, applicable, row_no, source, _now()),
            )
            return cur.rowcount > 0

    def list_manual_items(self, batch_no: str) -> list[ManualItemRecord]:
        return [
            _load(ManualItemRecord, r)
            for r in self._query(
                "SELECT * FROM manual_items WHERE batch_no = ? ORDER BY row_no, id", (batch_no,)
            )
        ]

    # -- 核查项 -------------------------------------------------------------

    def add_check_item(
        self,
        batch_no: str,
        check_item_id: str,
        manual_item_no: str = "",
        system_code: str = "",
        env: str = "",
        table_name: str = "",
        biz_ts_column: str = "",
        metric: str = "",
        threshold_value: str = "",
        threshold_source: str = "",
        row_no: int = 0,
        verdict: str = "",
        issues: str = "",
    ) -> bool:
        """登记核查项（含四元组与结论位）；同批次同核查项号幂等，返回是否新建。"""
        with self._tx() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO check_items"
                " (batch_no, check_item_id, manual_item_no, system_code, env, table_name, biz_ts_column,"
                "  metric, threshold_value, threshold_source, row_no, verdict, issues, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    batch_no, check_item_id, manual_item_no, system_code, env, table_name, biz_ts_column,
                    metric, threshold_value, threshold_source, row_no, verdict, issues, _now(), _now(),
                ),
            )
            return cur.rowcount > 0

    def get_check_item(self, batch_no: str, check_item_id: str) -> CheckItemRecord | None:
        row = self._query_one(
            "SELECT * FROM check_items WHERE batch_no = ? AND check_item_id = ?",
            (batch_no, check_item_id),
        )
        return _load(CheckItemRecord, row) if row else None

    def require_check_item(self, batch_no: str, check_item_id: str) -> CheckItemRecord:
        record = self.get_check_item(batch_no, check_item_id)
        if record is None:
            raise DrcheckError(
                "E_CHECK_ITEM_NOT_FOUND", f"核查项不存在：批次 {batch_no} / {check_item_id}"
            )
        return record

    def list_check_items(self, batch_no: str) -> list[CheckItemRecord]:
        return [
            _load(CheckItemRecord, r)
            for r in self._query(
                "SELECT * FROM check_items WHERE batch_no = ? ORDER BY row_no, id", (batch_no,)
            )
        ]

    def set_check_verdict(
        self,
        batch_no: str,
        check_item_id: str,
        verdict: str,
        issues: str | None = None,
    ) -> None:
        """回写单条核查项的结论（六类之一；由判定层校验后调用）。"""
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE check_items SET verdict = ?, issues = COALESCE(?, issues), updated_at = ?"
                " WHERE batch_no = ? AND check_item_id = ?",
                (verdict, issues, _now(), batch_no, check_item_id),
            )
            if cur.rowcount == 0:
                raise DrcheckError(
                    "E_CHECK_ITEM_NOT_FOUND", f"核查项不存在：批次 {batch_no} / {check_item_id}"
                )

    def set_check_confirmed(
        self,
        batch_no: str,
        check_item_id: str,
        confirmed: bool,
        operator: str = "",
    ) -> None:
        """人工逐条确认位（确认回写的前置：未确认项一律不外发）。"""
        stamp = _now() if confirmed else ""
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE check_items SET confirmed = ?, confirmed_by = ?, confirmed_at = ?, updated_at = ?"
                " WHERE batch_no = ? AND check_item_id = ?",
                (1 if confirmed else 0, operator if confirmed else "", stamp, _now(), batch_no, check_item_id),
            )
            if cur.rowcount == 0:
                raise DrcheckError(
                    "E_CHECK_ITEM_NOT_FOUND", f"核查项不存在：批次 {batch_no} / {check_item_id}"
                )

    # -- 实测值 / 证据 / 步骤账 ----------------------------------------------

    def add_measurement(
        self,
        batch_no: str,
        check_item_id: str,
        observed_value: str = "",
        measured_at: str = "",
        source: str = "",
        sql_text: str = "",
        latency_ms: int = 0,
        tool_name: str = "",
        item_no: str = "",
    ) -> int:
        """追加一条实测值（对齐 spec §2 Measurement 九字段），返回行 id。"""
        with self._tx() as conn:
            cur = conn.execute(
                "INSERT INTO measurements"
                " (batch_no, check_item_id, item_no, observed_value, measured_at, source, sql_text, latency_ms, tool_name)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    batch_no, check_item_id, item_no, observed_value,
                    measured_at or _now(), source, sql_text, latency_ms, tool_name,
                ),
            )
            return int(cur.lastrowid)

    def list_measurements(self, batch_no: str, check_item_id: str) -> list[MeasurementRecord]:
        return [
            _load(MeasurementRecord, r)
            for r in self._query(
                "SELECT * FROM measurements WHERE batch_no = ? AND check_item_id = ? ORDER BY id",
                (batch_no, check_item_id),
            )
        ]

    def add_evidence(
        self,
        batch_no: str,
        check_item_id: str,
        evidence_line: str,
        source_file: str = "",
        row_no: int = 0,
    ) -> bool:
        """登记证据行；同核查项同证据行幂等，返回是否新建。"""
        with self._tx() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO evidence (batch_no, check_item_id, evidence_line, source_file, row_no)"
                " VALUES (?, ?, ?, ?, ?)",
                (batch_no, check_item_id, evidence_line, source_file, row_no),
            )
            return cur.rowcount > 0

    def list_evidence(self, batch_no: str, check_item_id: str) -> list[EvidenceRecord]:
        return [
            _load(EvidenceRecord, r)
            for r in self._query(
                "SELECT * FROM evidence WHERE batch_no = ? AND check_item_id = ? ORDER BY id",
                (batch_no, check_item_id),
            )
        ]

    def add_step(
        self,
        batch_no: str,
        check_item_id: str,
        seq: int,
        sql_text: str = "",
        params: str = "",
        result_first_row: str = "",
        latency_ms: int = 0,
        operator: str = "",
        evidence_line: str = "",
        at: str = "",
    ) -> int:
        """追加步骤账（六项留痕），返回行 id。"""
        with self._tx() as conn:
            cur = conn.execute(
                "INSERT INTO step_ledger"
                " (batch_no, check_item_id, seq, sql_text, params, result_first_row, latency_ms, operator, evidence_line, at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    batch_no, check_item_id, seq, sql_text, params, result_first_row,
                    latency_ms, operator, evidence_line, at or _now(),
                ),
            )
            return int(cur.lastrowid)

    def list_steps(self, batch_no: str, check_item_id: str) -> list[StepLedgerRecord]:
        return [
            _load(StepLedgerRecord, r)
            for r in self._query(
                "SELECT * FROM step_ledger WHERE batch_no = ? AND check_item_id = ? ORDER BY seq, id",
                (batch_no, check_item_id),
            )
        ]

    # -- 聚合查询：按核查项 id 一次取全 --------------------------------------

    def get_check_detail(self, check_item_id: str, batch_no: str = "") -> CheckDetail | None:
        """按核查项 id 一次取全：结论 + 实测值 + 证据 + 步骤账（+ 所属手册条目）。

        ``batch_no`` 缺省时全库查找；同一编号落在多个批次时拒绝猜测，
        报 ``E_ENTITY_AMBIGUOUS`` 并要求指明批次。
        """
        if batch_no:
            row = self._query_one(
                "SELECT * FROM check_items WHERE batch_no = ? AND check_item_id = ?",
                (batch_no, check_item_id),
            )
            if row is None:
                return None
            item_batch = batch_no
        else:
            rows = self._query(
                "SELECT * FROM check_items WHERE check_item_id = ? ORDER BY batch_no",
                (check_item_id,),
            )
            if not rows:
                return None
            if len(rows) > 1:
                batches = ", ".join(r["batch_no"] for r in rows)
                raise DrcheckError(
                    "E_ENTITY_AMBIGUOUS",
                    f"核查项编号 {check_item_id} 在多个批次中存在：{batches}",
                    detail="请指定 batch_no 后重查，不任选其一。",
                )
            row = rows[0]
            item_batch = row["batch_no"]

        item = _load(CheckItemRecord, row)
        manual_row = self._query_one(
            "SELECT * FROM manual_items WHERE batch_no = ? AND item_no = ?",
            (item_batch, item.manual_item_no),
        )
        return CheckDetail(
            check_item=item,
            manual_item=_load(ManualItemRecord, manual_row) if manual_row else None,
            measurements=self.list_measurements(item_batch, check_item_id),
            evidence=self.list_evidence(item_batch, check_item_id),
            steps=self.list_steps(item_batch, check_item_id),
        )

    # -- 写回回执 ------------------------------------------------------------

    def add_receipt(
        self,
        batch_no: str,
        check_item_id: str,
        idempotency_key: str = "",
        ticket_id: str = "",
        status: str = "done",
        http_status: int = 200,
        detail: str = "",
        operator: str = "",
    ) -> int:
        """登记写回回执（ITSM 回执号），返回行 id。"""
        with self._tx() as conn:
            cur = conn.execute(
                "INSERT INTO receipts"
                " (batch_no, check_item_id, idempotency_key, ticket_id, status, http_status, detail, operator, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (batch_no, check_item_id, idempotency_key, ticket_id, status, http_status, detail, operator, _now()),
            )
            return int(cur.lastrowid)

    def list_receipts(self, batch_no: str) -> list[ReceiptRecord]:
        return [
            _load(ReceiptRecord, r)
            for r in self._query(
                "SELECT * FROM receipts WHERE batch_no = ? ORDER BY id", (batch_no,)
            )
        ]

    def find_receipt_by_key(self, idempotency_key: str) -> ReceiptRecord | None:
        row = self._query_one(
            "SELECT * FROM receipts WHERE idempotency_key = ? ORDER BY id DESC LIMIT 1",
            (idempotency_key,),
        )
        return _load(ReceiptRecord, row) if row else None

    def find_receipt_by_check(self, batch_no: str, check_item_id: str) -> ReceiptRecord | None:
        row = self._query_one(
            "SELECT * FROM receipts WHERE batch_no = ? AND check_item_id = ? ORDER BY id DESC LIMIT 1",
            (batch_no, check_item_id),
        )
        return _load(ReceiptRecord, row) if row else None

    # -- 状态迁移规则 / 事件账 -------------------------------------------------

    def seed_transition_rules(self, rules: list[tuple[str, str, str, str, str]]) -> int:
        """灌入状态迁移规则表（幂等：已存在的规则零新增），返回新建条数。"""
        created = 0
        with self._tx() as conn:
            for from_state, to_state, trigger, actor, description in rules:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO state_transitions (from_state, to_state, trigger, actor, description)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (from_state, to_state, trigger, actor, description),
                )
                created += cur.rowcount
        return created

    def list_transition_rules(self) -> list[TransitionRuleRecord]:
        return [
            _load(TransitionRuleRecord, r)
            for r in self._query("SELECT * FROM state_transitions ORDER BY id")
        ]

    def add_transition_event(
        self,
        batch_no: str,
        from_state: str,
        to_state: str,
        trigger: str = "",
        actor: str = "",
        result: str = "ok",
        error_code: str = "",
    ) -> int:
        """落一条迁移事件（成功 / 拒绝都记；拒绝带错误码），返回行 id。"""
        with self._tx() as conn:
            cur = conn.execute(
                "INSERT INTO batch_transitions (batch_no, from_state, to_state, trigger, actor, result, error_code, at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (batch_no, from_state, to_state, trigger, actor, result, error_code, _now()),
            )
            return int(cur.lastrowid)

    def list_transition_events(self, batch_no: str) -> list[TransitionEventRecord]:
        return [
            _load(TransitionEventRecord, r)
            for r in self._query(
                "SELECT * FROM batch_transitions WHERE batch_no = ? ORDER BY id", (batch_no,)
            )
        ]

    # -- 实体绑定（人工指定落库） ------------------------------------------------

    def add_binding(
        self,
        batch_no: str,
        check_item_id: str,
        system_code: str,
        env: str,
        database_name: str,
        schema_name: str,
        table_name: str,
        column_name: str,
        operator: str,
        note: str = "",
    ) -> None:
        """登记人工指定的实体绑定；同批次同核查项重复指定时覆盖（记新操作者与时刻）。"""
        with self._tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO entity_bindings"
                " (batch_no, check_item_id, system_code, env, database_name, schema_name, table_name,"
                "  column_name, operator, designated_at, note)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    batch_no, check_item_id, system_code, env, database_name, schema_name,
                    table_name, column_name, operator, _now(), note,
                ),
            )

    def find_binding(self, batch_no: str, check_item_id: str) -> EntityBindingRecord | None:
        row = self._query_one(
            "SELECT * FROM entity_bindings WHERE batch_no = ? AND check_item_id = ?",
            (batch_no, check_item_id),
        )
        return _load(EntityBindingRecord, row) if row else None

    def list_bindings(self, batch_no: str) -> list[EntityBindingRecord]:
        return [
            _load(EntityBindingRecord, r)
            for r in self._query(
                "SELECT * FROM entity_bindings WHERE batch_no = ? ORDER BY id", (batch_no,)
            )
        ]

    # -- 幂等键登记 ---------------------------------------------------------------

    def add_idempotency_key(
        self,
        idempotency_key: str,
        batch_no: str,
        check_item_id: str,
        fingerprint: str,
        status: str = "pending",
    ) -> None:
        """占位登记幂等键（pending）；键已存在时不覆盖（冲突由调用方判定）。"""
        with self._tx() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO idempotency_keys"
                " (idempotency_key, batch_no, check_item_id, fingerprint, status, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (idempotency_key, batch_no, check_item_id, fingerprint, status, _now(), _now()),
            )

    def get_idempotency_key(self, idempotency_key: str) -> IdempotencyKeyRecord | None:
        row = self._query_one(
            "SELECT * FROM idempotency_keys WHERE idempotency_key = ?", (idempotency_key,)
        )
        return _load(IdempotencyKeyRecord, row) if row else None

    def set_idempotency_status(
        self, idempotency_key: str, status: str, receipt_id: int = 0
    ) -> None:
        """两阶段登记的第二相：pending → done（或回退），并挂回执 id。"""
        with self._tx() as conn:
            conn.execute(
                "UPDATE idempotency_keys SET status = ?, receipt_id = ?, updated_at = ?"
                " WHERE idempotency_key = ?",
                (status, receipt_id, _now(), idempotency_key),
            )

    def list_idempotency_keys(self, batch_no: str) -> list[IdempotencyKeyRecord]:
        return [
            _load(IdempotencyKeyRecord, r)
            for r in self._query(
                "SELECT * FROM idempotency_keys WHERE batch_no = ? ORDER BY id", (batch_no,)
            )
        ]

    # -- 批次占用锁 ----------------------------------------------------------------

    def _lock_path(self, batch_no: str) -> Path:
        digest = hashlib.sha256(batch_no.encode("utf-8")).hexdigest()[:16]
        return self.db_path.parent / "locks" / f"batch-{digest}.lock"

    def _read_lock(self, lock_path: Path) -> dict[str, Any] | None:
        try:
            return json.loads(lock_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def acquire_batch(self, batch_no: str, timeout: float = 10.0, poll_interval: float = 0.1) -> None:
        """打开批次前拿文件锁；超时未拿到报 ``E_BATCH_OCCUPIED``。

        锁文件用「独占创建」（``O_CREAT | O_EXCL``，平台无关且崩溃后可按
        pid 存活探测恢复）；不采用 msvcrt.locking 是因为它依赖持有句柄的
        进程生命周期，跨进程语义在文件被异常关闭时不够直观。
        本锁不要求可重入：同一进程重复打开同一批次同样报占用
        （对应错误码处置建议「关闭重复打开的窗口」）。
        """
        lock_path = self._lock_path(batch_no)
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + timeout
        while True:
            try:
                fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                holder = self._read_lock(lock_path)
                if holder is None or not _pid_alive(int(holder.get("pid", -1))):
                    # 死锁（持有进程已不在）：清掉后重试一次。
                    try:
                        lock_path.unlink()
                    except FileNotFoundError:
                        pass
                    continue
                if time.monotonic() >= deadline:
                    raise DrcheckError(
                        "E_BATCH_OCCUPIED",
                        f"批次 {batch_no} 正被另一进程使用（pid={holder.get('pid')}，"
                        f"自 {holder.get('acquired_at', '?')} 起）",
                        detail="等待其结束或关闭重复打开的窗口，不互相覆盖。",
                    )
                time.sleep(poll_interval)
                continue
            else:
                payload = json.dumps(
                    {"pid": os.getpid(), "host": os.environ.get("COMPUTERNAME", ""), "acquired_at": _now()},
                    ensure_ascii=False,
                )
                try:
                    os.write(fd, payload.encode("utf-8"))
                finally:
                    os.close(fd)
                self._held_locks.add(batch_no)
                return

    def release_batch(self, batch_no: str) -> None:
        """释放批次锁（仅当本实例确实持有；重复释放为 no-op）。"""
        if batch_no not in self._held_locks:
            return
        self._held_locks.discard(batch_no)
        try:
            self._lock_path(batch_no).unlink()
        except FileNotFoundError:
            pass

    @contextmanager
    def batch_session(self, batch_no: str, timeout: float = 10.0) -> Iterator["Store"]:
        """以「占用保护」方式打开批次的作用域：``with store.batch_session(no): ...``。"""
        self.acquire_batch(batch_no, timeout=timeout)
        try:
            yield self
        finally:
            self.release_batch(batch_no)

    # -- bundle 导出 / 导入 ----------------------------------------------------------

    def export_batch(self, batch_no: str) -> Path:
        """把批次导出为可搬运 bundle（zip：manifest.json + 各表 JSONL）。"""
        self.require_batch(batch_no)
        out_path = self.db_path.parent / f"bundle-{batch_no}.zip"
        counts: dict[str, int] = {}
        with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as zf:
            payload: dict[str, list[dict[str, Any]]] = {}
            for table in BUNDLE_TABLES:
                columns = _BUNDLE_COLUMNS[table]
                select_cols = ", ".join(columns)
                rows = self._query(
                    f"SELECT {select_cols} FROM {table} WHERE batch_no = ?", (batch_no,)
                )
                payload[table] = [dict(zip(columns, tuple(r))) for r in rows]
                counts[table] = len(rows)
            manifest = {
                "format": _BUNDLE_FORMAT,
                "format_version": _BUNDLE_FORMAT_VERSION,
                "batch_no": batch_no,
                "schema_version": self.schema_version(),
                "exported_at": _now(),
                "counts": counts,
            }
            zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
            for table, rows in payload.items():
                lines = "\n".join(json.dumps(row, ensure_ascii=False) for row in rows)
                zf.writestr(f"{table}.jsonl", lines)
        return out_path

    def import_bundle(self, bundle_path: str | Path) -> dict[str, Any]:
        """把 bundle 导入本库；批次已存在即报 ``E_BATCH_EXISTS``（不覆盖）。

        导入在单个事务里完成；receipts 重建 id 并把 idempotency_keys 的
        ``receipt_id`` 重映射到新 id，保证跨库引用不断链。
        """
        path = Path(bundle_path)
        if not path.exists():
            raise DrcheckError("E_FILE_MISSING", f"bundle 不存在：{path}")
        try:
            with zipfile.ZipFile(path) as zf:
                manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
                if manifest.get("format") != _BUNDLE_FORMAT:
                    raise DrcheckError(
                        "E_FILE_UNPARSABLE",
                        f"bundle 格式不符：{manifest.get('format')}",
                        detail=f"期望 {_BUNDLE_FORMAT}",
                    )
                if int(manifest.get("format_version", 0)) > _BUNDLE_FORMAT_VERSION:
                    raise DrcheckError(
                        "E_STORE_MIGRATION_FAILED",
                        f"bundle 来自更高格式版本（{manifest.get('format_version')}）",
                    )
                if int(manifest.get("schema_version", 0)) > SCHEMA_VERSION:
                    raise DrcheckError(
                        "E_STORE_MIGRATION_FAILED",
                        f"bundle 来自更高 schema 版本（{manifest.get('schema_version')}），本库为 {SCHEMA_VERSION}",
                    )
                batch_no = str(manifest["batch_no"])
                tables_payload = {
                    table: [
                        json.loads(line)
                        for line in zf.read(f"{table}.jsonl").decode("utf-8").splitlines()
                        if line.strip()
                    ]
                    for table in _BUNDLE_INSERT_ORDER
                }
        except zipfile.BadZipFile as exc:
            raise DrcheckError("E_FILE_UNPARSABLE", f"bundle 不是合法 zip：{path.name}", detail=str(exc)) from exc

        if self.get_batch(batch_no) is not None:
            raise DrcheckError("E_BATCH_EXISTS", f"批次已存在，拒绝导入覆盖：{batch_no}")

        receipt_id_map: dict[int, int] = {}
        with self._tx() as conn:
            for table in _BUNDLE_INSERT_ORDER:
                columns = _BUNDLE_COLUMNS[table]
                # receipts 的 id 由目标库自增重建（避免与目标库既有 id 撞主键）。
                insert_cols = tuple(c for c in columns if c != "id")
                placeholders = ", ".join("?" for _ in insert_cols)
                col_list = ", ".join(insert_cols)
                for row in tables_payload[table]:
                    values: list[Any] = [row.get(col) for col in insert_cols]
                    if table == "idempotency_keys":
                        # receipt_id 重映射：旧库回执 id → 新库回执 id。
                        idx = insert_cols.index("receipt_id")
                        old_receipt_id = int(row.get("receipt_id") or 0)
                        values[idx] = receipt_id_map.get(old_receipt_id, 0)
                    cur = conn.execute(
                        f"INSERT INTO {table} ({col_list}) VALUES ({placeholders})", tuple(values)
                    )
                    if table == "receipts":
                        old_id = int(row.get("id") or 0)
                        if old_id:
                            receipt_id_map[old_id] = int(cur.lastrowid)
        return {"batch_no": batch_no, "counts": {t: len(tables_payload[t]) for t in tables_payload}}