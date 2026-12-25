# -*- coding: utf-8 -*-
"""模型取数主循环测试（id 9）：四条路径——正常写码（替身网关产出合法 SQL →
替身连接真跑 → 步骤账含六项 + Measurement 产出）/ 违规结论字段（重写用尽转降级）/
schema 不过（待补证据 + 权限失败可导出）/ 模型不可达（降级且批次状态未推进、
ITSM 出站调用次数为 0）。另覆盖入参门禁（模型调用计数 0）、完成标记终止、
多轮回喂与绑定核对。

替身只在测试层；真实执行连接经注入的 ConnFactory（集成阶段由主 Agent 接
readonly_pool），写回经注入回调（真实 ITSM 客户端属 task 12）。
"""

from __future__ import annotations

import json
from datetime import datetime

import pytest

from drcheck.exec.agent_loop import (
    STATUS_AWAITING_EVIDENCE,
    STATUS_DEGRADED,
    STATUS_INPUT_REJECTED,
    STATUS_MEASURED,
    AgentLoop,
    export_permission_requests,
)
from drcheck.exec.degrade import DegradeController
from drcheck.exec.step_ledger import StepLedger
from drcheck.exec.tool_catalog import ToolCatalog
from drcheck.ingest.checklist_reader import CheckItem
from drcheck.ingest.manual_reader import ManualItem
from drcheck.model_gateway import AuditRecord, GatewayResult
from drcheck.state.batch_state import BatchStateMachine, STATE_VERIFYING
from drcheck.state.store import Store
from drcheck.verify.verdict import VERDICT_MISSING, Thresholds


# ---- 替身（只在测试层） ----


class StubCursor:
    def __init__(self, rows, columns):
        self._rows = [tuple(row) for row in rows]
        self.description = [(col,) for col in columns]

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class LoopStubConn:
    """替身只读连接：元数据 / LIMIT 1 试跑 / 全量取数三路应答，并计数。"""

    def __init__(self, tables=None, full_rows=(), meta_error=None, trial_error=None):
        self.tables = tables if tables is not None else {"his_orders": {"biz_ts": "timestamp"}}
        self.full_rows = [tuple(row) for row in full_rows]
        self.meta_error = meta_error
        self.trial_error = trial_error
        self.calls: list[str] = []

    def execute(self, sql, params=None):
        self.calls.append(sql)
        if "information_schema" in sql:
            if self.meta_error is not None:
                raise self.meta_error
            table = str(params[0]).lower() if params else ""
            cols = self.tables.get(table)
            if cols is None:
                return StubCursor([], ["column_name", "data_type"])
            return StubCursor([(c, t) for c, t in cols.items()], ["column_name", "data_type"])
        if "LIMIT 1" in sql:
            if self.trial_error is not None:
                raise self.trial_error
            return StubCursor(self.full_rows[:1] or [("x",)], ["biz_ts"])
        return StubCursor(self.full_rows, ["biz_ts"])


class ScriptedGateway:
    """替身网关：按脚本应答 GatewayResult，计数 complete() 调用并留存消息。"""

    def __init__(self, script):
        self.script = list(script)
        self.calls = 0
        self.messages_seen: list[list[dict]] = []

    def complete(self, messages, *, check_item_id=""):
        self.calls += 1
        self.messages_seen.append(messages)
        if not self.script:
            raise AssertionError("网关不应被调用：脚本已耗尽")
        return self.script[min(self.calls - 1, len(self.script) - 1)]


class CountingWriteBack:
    """计数替身写回：记录 ITSM 出站调用次数。"""

    def __init__(self):
        self.calls = 0

    def __call__(self, payload: dict) -> dict:
        self.calls += 1
        return {"accepted": True}


# ---- 构造 helper ----


def _manual_item() -> ManualItem:
    return ManualItem(
        item_no="HM-01", item_text="确认备用库订单表数据已切换且足够新",
        metric="max_ts", threshold_source="院内演练方案 §4", applicable="是", row_no=2,
    )


def _check_item(**overrides) -> CheckItem:
    base = dict(
        check_item_id="CK-01", manual_item_no="HM-01", system_code="HIS", env="dr",
        table_name="his_orders", biz_ts_column="biz_ts", metric="max_ts",
        threshold_value="5", threshold_source="院内演练方案 §4", row_no=2,
    )
    base.update(overrides)
    return CheckItem(**base)


def _thresholds() -> Thresholds:
    return Thresholds(
        business_cutoff_at=datetime(2026, 11, 24, 18, 0, 0),
        source="院内演练方案", batch_no="B-LOOP",
    )


def _payload(sql="SELECT max(biz_ts) AS biz_ts FROM his_orders", tables=("his_orders",),
             columns=("biz_ts",), notes=""):
    return {
        "thought": "查询备用库订单表的最新业务时间戳",
        "sql": sql,
        "tables": list(tables),
        "columns": list(columns),
        "expected_metric": "max_ts",
        "notes": notes,
    }


def _ok_result(payload) -> GatewayResult:
    audit = AuditRecord(
        request_id="r-ok", model="stub", base_url_host="stub.local",
        prompt_tokens=1, completion_tokens=2, latency_ms=1.0,
        schema_valid=True, attempts=1, degraded=False, error_code="",
        check_item_id="", prompt_sha256="h", prompt_summary="s",
        sql_text=payload.get("sql", ""),
    )
    return GatewayResult(ok=True, degraded=False, payload=payload, error_code="",
                         message="", audit=audit, raw_content="")


def _degraded_result(error_code: str, message: str, attempts: int = 3) -> GatewayResult:
    audit = AuditRecord(
        request_id="r-bad", model="stub", base_url_host="stub.local",
        prompt_tokens=0, completion_tokens=0, latency_ms=1.0,
        schema_valid=False, attempts=attempts, degraded=True, error_code=error_code,
        check_item_id="", prompt_sha256="h", prompt_summary="s", sql_text="",
    )
    return GatewayResult(ok=False, degraded=True, payload=None, error_code=error_code,
                         message=message, audit=audit, raw_content="")


@pytest.fixture
def verifying_batch(tmp_path):
    """真实 Store + 真实状态机：批次经合法跃迁停在「核验中」。"""
    store = Store(tmp_path / "state.db")
    machine = BatchStateMachine(store)
    store.create_batch("B-LOOP", owner="演练负责人")
    machine.transition("B-LOOP", "切换中", "import", "演练负责人")
    machine.transition("B-LOOP", STATE_VERIFYING, "switch_complete", "演练负责人")
    return store, machine


# ---- 路径一：正常写码 ----

def test_normal_path_measured_with_ledger_and_measurement(tmp_path):
    conn = LoopStubConn(full_rows=[("2026-11-24 10:00:00",), ("2026-11-24 09:00:00",)])
    payload = _payload(notes="取数完毕 data_fetch_complete")
    gateway = ScriptedGateway([_ok_result(payload)])
    ledger = StepLedger(batch_no="B-LOOP", env="dr")
    loop = AgentLoop(gateway=gateway, conn_factory=lambda: conn, ledger=ledger,
                     operator="演练负责人")
    result = loop.run_check_item(_manual_item(), _check_item(), _thresholds())

    assert result.status == STATUS_MEASURED
    assert result.verdict == ""  # 主循环不出结论：判定归确定性算子
    assert gateway.calls == 1
    # Measurement 产出（九字段契约的核心位）
    assert result.measurement is not None
    assert result.measurement.observed_value == "2026-11-24 10:00:00"
    assert result.measurement.sql_text.startswith("SELECT")
    assert result.measurement.source == "HIS.dr.his_orders.biz_ts"
    assert result.measurement.evidence_lines  # 证据行可回指
    assert result.measurement.tool_name
    assert result.measurement.latency_ms >= 0
    # 步骤账含六项：SQL 原文 / 入参 / 结果首行 / 耗时 / 操作者 / 证据行
    steps = ledger.steps_for("CK-01")
    assert len(steps) == 1
    step = steps[0]
    assert step.sql_text.startswith("SELECT")
    assert step.params.get("table_name") == "his_orders"
    assert step.first_row is not None
    assert step.elapsed_ms >= 0
    assert step.operator == "演练负责人"
    assert step.evidence_lines
    # 提示词只存哈希与摘要，全文不落账
    assert step.prompt_sha256 and step.prompt_summary
    assert "确认备用库订单表数据已切换且足够新" not in step.prompt_summary
    # 真跑发生在替身只读连接上（全量取数 SQL 即模型 SQL）
    assert any("max(biz_ts)" in sql for sql in conn.calls)


def test_completion_marker_terminates_after_first_round(tmp_path):
    conn = LoopStubConn(full_rows=[("2026-11-24 10:00:00",)])
    gateway = ScriptedGateway([_ok_result(_payload(notes="data_fetch_complete"))])
    loop = AgentLoop(gateway=gateway, conn_factory=lambda: conn)
    result = loop.run_check_item(_manual_item(), _check_item(), _thresholds())
    assert result.status == STATUS_MEASURED
    assert gateway.calls == 1  # 完成标记 → 不再多轮


def test_results_fed_back_until_completion(tmp_path):
    """多轮回喂：第 1 轮无完成标记 → 结果回喂 → 第 2 轮完成终止。"""
    conn = LoopStubConn(full_rows=[("2026-11-24 10:00:00",)])
    first = _ok_result(_payload(notes="还需复核行数"))
    second = _ok_result(_payload(notes="取数完毕 data_fetch_complete"))
    gateway = ScriptedGateway([first, second])
    loop = AgentLoop(gateway=gateway, conn_factory=lambda: conn)
    result = loop.run_check_item(_manual_item(), _check_item(), _thresholds())
    assert result.status == STATUS_MEASURED
    assert gateway.calls == 2
    assert [obs.stage for obs in result.observations] == ["executed", "executed"]
    # 第 2 轮消息里带着第 1 轮的取数结果（回喂）
    second_round_text = json.dumps(gateway.messages_seen[1], ensure_ascii=False)
    assert "第 1 轮取数结果" in second_round_text
    assert "2026-11-24 10:00:00" in second_round_text


# ---- 路径二：违规结论字段 → 重写（≤2）→ 仍违规转降级 ----

def test_protocol_violation_rewrites_then_degrades(verifying_batch, tmp_path):
    store, machine = verifying_batch
    write_back = CountingWriteBack()
    degrade = DegradeController(batch_no="B-LOOP", machine=machine, write_back=write_back)
    bad = _degraded_result(
        "E_MODEL_PROTOCOL_VIOLATION",
        "输出协议违规：[E_OUTPUT_CONCLUSION_LEAK] verdict：输出含结论字段名，模型越权下结论",
    )
    gateway = ScriptedGateway([bad])  # 重写后仍违规
    loop = AgentLoop(gateway=gateway, conn_factory=lambda: LoopStubConn(),
                     degrade=degrade, store=store, batch_no="B-LOOP")
    result = loop.run_check_item(_manual_item(), _check_item(), _thresholds())

    assert result.status == STATUS_DEGRADED
    assert result.verdict == ""  # 不出结论
    assert gateway.calls == 3    # 初始 1 轮 + 重写 ≤2 次
    assert result.degradation is not None
    assert result.degradation.reason == "protocol_violation"
    assert result.degradation.verdicts == []
    assert result.tickets and result.tickets[0]["conclusion"] is None
    assert "达标" not in json.dumps(result.tickets, ensure_ascii=False)
    # 批次状态未推进（真实状态机）且 ITSM 出站调用次数为 0
    assert machine.get_state("B-LOOP") == STATE_VERIFYING
    assert write_back.calls == 0


def test_binding_mismatch_rewritten_then_awaiting_evidence(tmp_path):
    """SQL 查错库（未引用清单登记表）：重写用尽 → 待补证据，不打库取数。"""
    conn = LoopStubConn(full_rows=[("x",)])
    payload = _payload(sql="SELECT max(ts) AS ts FROM other_db_table",
                       tables=("other_db_table",), columns=("ts",))
    gateway = ScriptedGateway([_ok_result(payload)])
    loop = AgentLoop(gateway=gateway, conn_factory=lambda: conn)
    result = loop.run_check_item(_manual_item(), _check_item(), _thresholds())
    assert result.status == STATUS_AWAITING_EVIDENCE
    assert result.verdict == VERDICT_MISSING
    assert "绑定核对重写用尽" in result.detail
    assert result.measurement is None  # 未取到数，无实测值


# ---- 路径三：schema 预检不过 → 待补证据（字段/权限） ----

def test_schema_probe_failure_awaiting_evidence(tmp_path):
    conn = LoopStubConn(tables={})  # 表不存在
    gateway = ScriptedGateway([_ok_result(_payload())])
    loop = AgentLoop(gateway=gateway, conn_factory=lambda: conn)
    result = loop.run_check_item(_manual_item(), _check_item(), _thresholds())
    assert result.status == STATUS_AWAITING_EVIDENCE
    assert result.verdict == VERDICT_MISSING  # 一律指向待补证据，绝不判达标
    assert gateway.calls == 3  # 预检不过让模型重写（≤2 次）
    assert "E_SCHEMA_TABLE_MISSING" in result.detail
    assert result.measurement is None


def test_permission_failure_collected_and_exportable(tmp_path):
    conn = LoopStubConn(meta_error=PermissionError("permission denied for table his_orders"))
    gateway = ScriptedGateway([_ok_result(_payload())])
    loop = AgentLoop(gateway=gateway, conn_factory=lambda: conn)
    result = loop.run_check_item(_manual_item(), _check_item(), _thresholds())
    assert result.status == STATUS_AWAITING_EVIDENCE
    assert result.verdict == VERDICT_MISSING
    assert result.permission_failures, "无权限失败必须收集（供申请清单导出）"
    assert result.permission_failures[0].error_code == "E_DB_NO_PERMISSION"
    # 导出权限申请清单（adapters/permission_export，task 30 已完成）
    paths = export_permission_requests(result.permission_failures, tmp_path / "perm")
    assert paths is not None
    csv_path, txt_path = paths
    assert csv_path.exists() and txt_path.exists()
    assert "his_orders" in csv_path.read_text(encoding="utf-8-sig")
    # 无失败时导出返回 None（不产出空清单）
    assert export_permission_requests([], tmp_path / "perm2") is None


# ---- 路径四：模型不可达 → 降级（三不原则） ----

def test_model_unreachable_degrades_without_state_advance(verifying_batch, tmp_path):
    store, machine = verifying_batch
    write_back = CountingWriteBack()
    degrade = DegradeController(batch_no="B-LOOP", machine=machine, write_back=write_back)
    gateway = ScriptedGateway([
        _degraded_result("E_MODEL_UNREACHABLE", "模型请求超时（ConnectTimeout）：重试 2 次后降级"),
    ])
    loop = AgentLoop(gateway=gateway, conn_factory=lambda: LoopStubConn(),
                     degrade=degrade, store=store, batch_no="B-LOOP")
    result = loop.run_check_item(_manual_item(), _check_item(), _thresholds())

    assert result.status == STATUS_DEGRADED
    assert result.verdict == ""            # 不出结论
    assert result.model_calls == 1         # 不可达不做循环级重写（网关已退避重试）
    assert result.degradation.reason == "model_unreachable"
    assert result.degradation.verdicts == []
    assert result.tickets and result.tickets[0]["conclusion"] is None
    assert result.measurement is None
    # 不推进批次状态（真实状态机）
    assert machine.get_state("B-LOOP") == STATE_VERIFYING
    assert machine.effective_state("B-LOOP") == STATE_VERIFYING
    # 不写回 ITSM：出站调用次数为 0
    assert write_back.calls == 0
    assert degrade.gate.outbound_count == 0
    # 模板全文无达标/不达标字样
    assert "达标" not in json.dumps(result.tickets, ensure_ascii=False)


def test_degrade_without_controller_still_produces_template(tmp_path):
    """未注入降级控制器：循环内联产出裸报告（模板与原因齐备，仍不出结论）。"""
    gateway = ScriptedGateway([_degraded_result("E_MODEL_UNREACHABLE", "连接失败", attempts=3)])
    loop = AgentLoop(gateway=gateway, conn_factory=lambda: LoopStubConn(), batch_no="B-X")
    result = loop.run_check_item(_manual_item(), _check_item(), _thresholds())
    assert result.status == STATUS_DEGRADED
    assert result.verdict == ""
    assert result.degradation is not None
    assert result.tickets[0]["check_item_id"] == "CK-01"


# ---- 入参门禁：非法入参在进模型前被拒（模型调用计数 0） ----

def test_invalid_input_rejected_before_model_call(tmp_path):
    catalog = ToolCatalog(visible_tables=["his_orders"])
    catalog.register_defaults(conn_factory=lambda: LoopStubConn())
    gateway = ScriptedGateway([])  # 一旦调用即抛 AssertionError
    loop = AgentLoop(gateway=gateway, conn_factory=lambda: LoopStubConn(), catalog=catalog)
    item = _check_item(biz_ts_column="")  # max_ts 缺绑定列 → 非法入参
    result = loop.run_check_item(_manual_item(), item, _thresholds())
    assert result.status == STATUS_INPUT_REJECTED
    assert result.verdict == VERDICT_MISSING
    assert result.model_calls == 0
    assert gateway.calls == 0  # 不浪费一次模型调用


def test_table_outside_visible_scope_rejected_before_model(tmp_path):
    catalog = ToolCatalog(visible_tables=["his_orders"])
    catalog.register_defaults(conn_factory=lambda: LoopStubConn())
    gateway = ScriptedGateway([])
    loop = AgentLoop(gateway=gateway, conn_factory=lambda: LoopStubConn(), catalog=catalog)
    item = _check_item(table_name="dr_patients")  # 无权限表
    result = loop.run_check_item(_manual_item(), item, _thresholds())
    assert result.status == STATUS_INPUT_REJECTED
    assert gateway.calls == 0


# ---- 可选持久化：Measurement 与步骤账落状态库 ----

def test_persist_to_store_when_wired(verifying_batch):
    store, machine = verifying_batch
    store.add_check_item("B-LOOP", "CK-01", manual_item_no="HM-01", system_code="HIS",
                         env="dr", table_name="his_orders", biz_ts_column="biz_ts",
                         metric="max_ts", threshold_value="5")
    conn = LoopStubConn(full_rows=[("2026-11-24 10:00:00",)])
    gateway = ScriptedGateway([_ok_result(_payload(notes="data_fetch_complete"))])
    loop = AgentLoop(gateway=gateway, conn_factory=lambda: conn,
                     store=store, batch_no="B-LOOP", operator="演练负责人")
    result = loop.run_check_item(_manual_item(), _check_item(), _thresholds())
    assert result.status == STATUS_MEASURED
    measurements = store.list_measurements("B-LOOP", "CK-01")
    assert len(measurements) == 1
    assert measurements[0].observed_value == "2026-11-24 10:00:00"
    assert measurements[0].tool_name
    steps = store.list_steps("B-LOOP", "CK-01")
    assert len(steps) == 1
    assert steps[0].operator == "演练负责人"
    assert steps[0].sql_text.startswith("SELECT")