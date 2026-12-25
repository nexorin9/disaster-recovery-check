# -*- coding: utf-8 -*-
"""模型不可达降级测试（id 29）：模板只给方向不给结论（断言无达标/不达标字样）、
批次状态保护（真实状态机，降级后仍「核验中」）、写回门禁（计数替身断言出站
POST 次数为 0）、降级原因分类与重试提示、结构化日志、完整模板字段。

替身只在测试层；写回经注入回调，真实 ITSM 客户端属 task 12。
"""

from __future__ import annotations

import json
import logging

import pytest

from drcheck.core.errors import DrcheckError
from drcheck.exec.degrade import (
    E_DEGRADE_WRITEBACK_REFUSED,
    REASON_CONFIG_INVALID,
    REASON_PROTOCOL_VIOLATION,
    REASON_UNREACHABLE,
    DegradationReport,
    DegradeController,
)
from drcheck.exec.output_contract import (
    E_CONCLUSION_LEAK,
    Violation,
    build_manual_checklist_ticket,
    enforce_with_retry,
)
from drcheck.ingest.checklist_reader import CheckItem
from drcheck.ingest.manual_reader import ManualItem
from drcheck.state.batch_state import BatchStateMachine, STATE_SWITCHING, STATE_VERIFYING
from drcheck.state.store import Store
from drcheck.verify.verdict import Thresholds
from datetime import datetime


# ---- 替身（只在测试层） ----


class CountingWriteBack:
    """计数替身写回：记录出站调用次数；被调用即说明门禁失守。"""

    def __init__(self):
        self.calls = 0
        self.payloads: list[dict] = []

    def __call__(self, payload: dict) -> dict:
        self.calls += 1
        self.payloads.append(payload)
        return {"accepted": True, "ticket_id": f"ITSM-{self.calls}"}


class LogCapture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.records: list[logging.LogRecord] = []

    def emit(self, record):
        self.records.append(record)


@pytest.fixture
def verifying_batch(tmp_path):
    """真实 Store + 真实状态机：批次经合法跃迁停在「核验中」。"""
    store = Store(tmp_path / "state.db")
    machine = BatchStateMachine(store)
    store.create_batch("B-DEG", owner="演练负责人")
    machine.transition("B-DEG", STATE_SWITCHING, "import", "演练负责人")
    machine.transition("B-DEG", STATE_VERIFYING, "switch_complete", "演练负责人")
    return store, machine


def _check_item(**overrides) -> CheckItem:
    base = dict(
        check_item_id="CK-01", manual_item_no="HM-01", system_code="HIS", env="dr",
        table_name="his_orders", biz_ts_column="biz_ts", metric="max_ts",
        threshold_value="5", threshold_source="院内演练方案 §4", row_no=2,
    )
    base.update(overrides)
    return CheckItem(**base)


def _manual_item(**overrides) -> ManualItem:
    base = dict(
        item_no="HM-01", item_text="确认备用库订单表数据已切换", metric="max_ts",
        threshold_source="院内演练方案 §4", applicable="是", row_no=2,
    )
    base.update(overrides)
    return ManualItem(**base)


def _thresholds() -> Thresholds:
    return Thresholds(
        business_cutoff_at=datetime(2026, 11, 24, 18, 0, 0),
        source="院内演练方案", batch_no="B-DEG",
    )


# ---- 模板：只给方向不给结论，全文无达标/不达标字样 ----

def test_template_has_direction_fields_and_no_conclusion(verifying_batch):
    store, machine = verifying_batch
    write_back = CountingWriteBack()
    controller = DegradeController(batch_no="B-DEG", machine=machine, write_back=write_back)
    violations = [Violation(E_CONCLUSION_LEAK, "verdict", "输出含结论字段名，模型越权下结论")]
    report = controller.handle_unreachable(
        error_code="E_MODEL_UNREACHABLE",
        message="连接失败，重试 2 次后降级",
        attempts=3,
        check_items=[_check_item()],
        manual_items_by_no={"HM-01": _manual_item()},
        thresholds=_thresholds(),
        violations=violations,
    )
    assert isinstance(report, DegradationReport)
    assert report.verdicts == []  # 降级不出结论：结论列表为空
    assert len(report.tickets) == 1
    ticket = report.tickets[0]
    assert ticket["check_item_id"] == "CK-01"
    assert ticket["conclusion"] is None
    assert ticket["suggested_direction"]  # 建议查询方向
    assert "his_orders" in ticket["suggested_direction"] and "biz_ts" in ticket["suggested_direction"]
    assert ticket["suggested_metric"] == "max_ts"          # 建议指标
    assert "HIS.dr.his_orders.biz_ts" in ticket["suggested_table_columns"]  # 建议表列
    assert "院内演练方案" in ticket["threshold_source"]     # 阈值来源
    assert "2026-11-24 18:00:00" in ticket["threshold_source"]  # max_ts 附业务截止时间
    assert ticket["reasons"] and E_CONCLUSION_LEAK in ticket["reasons"][0]  # 违规摘要
    # 硬断言：模板全文不含任何「达标 / 不达标」字样
    dumped = json.dumps(ticket, ensure_ascii=False)
    assert "达标" not in dumped
    assert "不达标" not in dumped


def test_template_scrubs_conclusion_words_from_free_text(verifying_batch):
    """来源自由文本不可控：含结论语义词入模板前一律清洗。"""
    store, machine = verifying_batch
    controller = DegradeController(batch_no="B-DEG", machine=machine)
    item = _check_item(threshold_source="方案甲（达标线 5 分钟）与方案乙（不达标线另算）")
    report = controller.handle_unreachable(
        error_code="E_MODEL_UNREACHABLE", attempts=3, check_items=[item],
    )
    dumped = json.dumps(report.tickets[0], ensure_ascii=False)
    assert "达标" not in dumped
    assert "不达标" not in dumped
    assert "***" in report.tickets[0]["threshold_source"]


# ---- 状态保护：降级期间批次停在「核验中」（真实状态机） ----

def test_batch_state_stays_verifying_after_degrade(verifying_batch):
    store, machine = verifying_batch
    controller = DegradeController(batch_no="B-DEG", machine=machine, write_back=CountingWriteBack())
    controller.handle_unreachable(error_code="E_MODEL_UNREACHABLE", attempts=3, check_items=[_check_item()])
    assert controller.degraded is True
    assert machine.get_state("B-DEG") == STATE_VERIFYING  # 状态未被推进
    assert machine.effective_state("B-DEG") == STATE_VERIFYING


# ---- 写回门禁：降级期间拒绝调用，出站 POST 次数为 0 ----

def test_writeback_refused_during_degrade(verifying_batch):
    store, machine = verifying_batch
    write_back = CountingWriteBack()
    controller = DegradeController(batch_no="B-DEG", machine=machine, write_back=write_back)
    controller.handle_unreachable(error_code="E_MODEL_UNREACHABLE", attempts=3, check_items=[_check_item()])
    refusal = controller.gate.submit({"check_item_id": "CK-01", "verdict": "达标"})
    assert refusal["accepted"] is False
    assert refusal["error_code"] == E_DEGRADE_WRITEBACK_REFUSED
    assert write_back.calls == 0  # ITSM 出站 POST 次数为 0
    assert controller.gate.outbound_count == 0


def test_writeback_allowed_when_not_degraded_and_verifying(verifying_batch):
    """对照用例：非降级且批次「核验中」时写回门禁放行一次（确认回写路径可用）。"""
    store, machine = verifying_batch
    write_back = CountingWriteBack()
    controller = DegradeController(batch_no="B-DEG", machine=machine, write_back=write_back)
    result = controller.gate.submit({"check_item_id": "CK-01"})
    assert result["accepted"] is True
    assert write_back.calls == 1
    assert controller.gate.outbound_count == 1


def test_writeback_refused_when_state_not_verifying(tmp_path):
    """批次停在「切换中」：写回同样被拒（状态保护不依赖降级标记）。"""
    store = Store(tmp_path / "state.db")
    machine = BatchStateMachine(store)
    store.create_batch("B-SW", owner="演练负责人")
    machine.transition("B-SW", STATE_SWITCHING, "import", "演练负责人")
    write_back = CountingWriteBack()
    controller = DegradeController(batch_no="B-SW", machine=machine, write_back=write_back)
    refusal = controller.gate.submit({"check_item_id": "CK-01"})
    assert refusal["accepted"] is False
    assert refusal["error_code"] == E_DEGRADE_WRITEBACK_REFUSED
    assert write_back.calls == 0


def test_writeback_refused_when_callback_not_injected(verifying_batch):
    store, machine = verifying_batch
    controller = DegradeController(batch_no="B-DEG", machine=machine, write_back=None)
    refusal = controller.gate.submit({"check_item_id": "CK-01"})
    assert refusal["accepted"] is False
    assert refusal["error_code"] == E_DEGRADE_WRITEBACK_REFUSED


# ---- 降级原因分类与重试提示 ----

@pytest.mark.parametrize("error_code,expected", [
    ("E_MODEL_UNREACHABLE", REASON_UNREACHABLE),
    ("E_MODEL_PROTOCOL_VIOLATION", REASON_PROTOCOL_VIOLATION),
    ("E_MODEL_RESPONSE_MALFORMED", REASON_PROTOCOL_VIOLATION),
    ("E_LLM_CONFIG_INVALID", REASON_CONFIG_INVALID),
    ("E_SOMETHING_NEW", REASON_UNREACHABLE),  # 未知错误码兜底归不可达
])
def test_reason_mapping(verifying_batch, error_code, expected):
    store, machine = verifying_batch
    controller = DegradeController(batch_no="B-DEG", machine=machine)
    report = controller.handle_unreachable(error_code=error_code, attempts=3)
    assert report.reason == expected
    assert report.retry_hint  # 操作者知道什么时候能重试
    assert "核验中" in report.retry_hint or "重试" in report.retry_hint


def test_ui_status_structure(verifying_batch):
    store, machine = verifying_batch
    controller = DegradeController(batch_no="B-DEG", machine=machine)
    report = controller.handle_unreachable(
        error_code="E_MODEL_PROTOCOL_VIOLATION", attempts=5, check_items=[_check_item()],
    )
    ui = report.to_ui_status()
    assert ui["state"] == "degraded"
    assert ui["reason"] == REASON_PROTOCOL_VIOLATION
    assert ui["attempts"] == 5
    assert ui["retry_hint"]
    assert ui["ticket_count"] == 1
    assert ui["verdict_count"] == 0  # UI 状态条也不出结论
    assert "api_key" not in json.dumps(ui)  # 无凭据


# ---- 结构化日志：降级原因与重试次数落日志 ----

def test_degrade_reason_logged_structured(verifying_batch):
    store, machine = verifying_batch
    capture = LogCapture()
    logger = logging.getLogger("drcheck.degrade")
    logger.addHandler(capture)
    try:
        controller = DegradeController(batch_no="B-DEG", machine=machine, operator="演练负责人")
        controller.handle_unreachable(error_code="E_MODEL_UNREACHABLE", attempts=3)
    finally:
        logger.removeHandler(capture)
    assert capture.records, "降级必须落结构化日志"
    text = capture.records[0].getMessage()
    assert "model_unreachable" in text
    assert "attempts=3" in text


# ---- build_manual_checklist_ticket 完整版（id 29 补全） ----

def test_ticket_full_version_with_context():
    ticket = build_manual_checklist_ticket(
        [Violation(E_CONCLUSION_LEAK, "notes", "输出全文含结论语义词")],
        "CK-02",
        manual_item=_manual_item(),
        check_item=_check_item(check_item_id="CK-02"),
        thresholds=_thresholds(),
        reason=REASON_PROTOCOL_VIOLATION,
        attempts=3,
    )
    assert ticket["status"] == "degraded_manual_checklist"
    assert ticket["check_item_id"] == "CK-02"
    assert ticket["manual_item_no"] == "HM-01"
    assert ticket["suggested_metric"] == "max_ts"
    assert ticket["degrade_reason"] == REASON_PROTOCOL_VIOLATION
    assert ticket["attempts"] == 3
    assert ticket["conclusion"] is None
    dumped = json.dumps(ticket, ensure_ascii=False)
    assert "达标" not in dumped


def test_ticket_legacy_call_still_compatible():
    """既有调用方（enforce_with_retry 缺省降级）按位置参调用仍兼容。"""
    ticket = build_manual_checklist_ticket([], "CI-9")
    assert ticket["check_item_id"] == "CI-9"
    assert ticket["conclusion"] is None
    assert "人工取证" in ticket["suggested_direction"]  # 无上下文不猜测
    assert ticket["suggested_metric"] == "（未登记）"


def test_enforce_with_retry_ticket_is_full_template():
    """降级编排产出的工单即完整模板：方向/指标/表列/阈值来源齐备。"""
    bad = {
        "thought": "x", "sql": "SELECT biz_ts FROM his_orders", "tables": ["his_orders"],
        "columns": ["biz_ts"], "expected_metric": "max_ts", "notes": "该项已达标",
    }
    outcome = enforce_with_retry(
        json.dumps(bad, ensure_ascii=False),
        rewrite_fn=None,
        check_item_id="CK-03",
    )
    assert outcome.status == "degraded"
    ticket = outcome.ticket
    assert ticket["conclusion"] is None
    # enforce_with_retry 缺省降级不带清单上下文：模板字段齐备但不猜测指标
    for key in ("suggested_direction", "suggested_metric", "suggested_table_columns", "threshold_source", "reasons"):
        assert key in ticket
    assert "达标" not in json.dumps(ticket, ensure_ascii=False)
