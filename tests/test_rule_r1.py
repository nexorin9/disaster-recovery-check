# -*- coding: utf-8 -*-
"""R1 三合取判定器验证（task 18 · 国家医疗保障局令第 2 号第二十四条）。

用例矩阵：
* 三合取全真 → 达标；
* 三项缺一（无凭据 / 无回执 / 未发生传送）→ 待补证据并写明缺哪一项，不降级；
* 两项成立一项不真 → 不达标；
* 回执错误码四组：成功码且字段一致 / 非成功码（判失败而非未知）/ 部分成功 /
  监测平台无记录（未知 → 不可取数）；
* 每条结论附三路分项状态与依据出处；三路子项各落一次步骤账取数动作。
"""

from __future__ import annotations

from drcheck.exec.step_ledger import StepLedger
from drcheck.verify.evidence import EntityRef
from drcheck.verify.rules.r1_insurance_link import (
    R1_BASIS,
    R1_LEDGER_PREFIX,
    STATE_FALSE,
    STATE_TRUE,
    STATE_UNAVAILABLE,
    SUB_CHANNEL,
    SUB_RECEIPT,
    SUB_SETTLE,
    ChannelEvidence,
    ReceiptEvidence,
    SettleEvidence,
    judge_r1,
)
from drcheck.verify.verdict import VERDICT_FAIL, VERDICT_MISSING, VERDICT_PASS

REF = EntityRef("INSURANCE", "dr", "med_ins_settle_dtl", "*")

RECEIPT_SPEC = {
    "error_code": "0",
    "message_no": "MSG-EXAMPLE-0001",
    "timestamp": "2026-03-18 10:05:00",
    "row_count": 120,
}


def _receipt_ok() -> ReceiptEvidence:
    return ReceiptEvidence(
        error_code="0",
        message_no="MSG-EXAMPLE-0001",
        timestamp="2026-03-18 10:05:00",
        row_count=120,
        status="成功",
    )


def _judge(**overrides):
    kwargs = dict(
        check_item_id="CI-R1-01",
        entity_ref=REF,
        channel=ChannelEvidence(reachable=True, probe_target="医保前置机"),
        receipt=_receipt_ok(),
        receipt_spec=RECEIPT_SPEC,
        settle=SettleEvidence(sent=True, rows=120),
    )
    kwargs.update(overrides)
    return judge_r1(**kwargs)


# ---------- 三合取全真 ----------


def test_r1_all_three_conjuncts_true_passes():
    result = _judge()
    assert result.verdict == VERDICT_PASS
    assert result.sub_state(SUB_CHANNEL) == STATE_TRUE
    assert result.sub_state(SUB_RECEIPT) == STATE_TRUE
    assert result.sub_state(SUB_SETTLE) == STATE_TRUE
    assert result.missing_items == []
    # 依据出处必须随结论给出
    assert result.basis == R1_BASIS
    assert "国家医疗保障局令第 2 号第二十四条" in result.basis
    assert "全真" in result.detail


# ---------- 三项缺一：待补证据，不得降级为部分达标 ----------


def test_r1_channel_unavailable_is_missing_and_names_the_item():
    result = _judge(channel=None)  # 无凭据
    assert result.verdict == VERDICT_MISSING
    assert result.sub_state(SUB_CHANNEL) == STATE_UNAVAILABLE
    assert result.missing_items == ["①对接通道可达"]
    assert result.verdict not in (VERDICT_PASS, VERDICT_FAIL)


def test_r1_receipt_unavailable_is_missing():
    result = _judge(receipt=None)  # 无回执
    assert result.verdict == VERDICT_MISSING
    assert result.missing_items == ["②回执报文校验通过"]


def test_r1_settle_not_occurred_is_missing():
    result = _judge(settle=SettleEvidence(sent=None))  # 未发生传送
    assert result.verdict == VERDICT_MISSING
    assert result.missing_items == ["③切换后首次结算清单传送成功"]
    assert "不可取数" in result.detail


# ---------- 两项成立一项不真 → 不达标 ----------


def test_r1_two_true_one_false_fails():
    result = _judge(channel=ChannelEvidence(reachable=False, detail="探针超时"))
    assert result.verdict == VERDICT_FAIL
    assert result.sub_state(SUB_CHANNEL) == STATE_FALSE
    assert result.sub_state(SUB_RECEIPT) == STATE_TRUE
    assert result.sub_state(SUB_SETTLE) == STATE_TRUE
    assert result.missing_items == []
    assert "①对接通道可达" in result.detail


# ---------- 回执错误码四组 ----------


def test_r1_receipt_success_code_with_spec_match():
    result = _judge()
    assert result.sub_state(SUB_RECEIPT) == STATE_TRUE
    assert result.verdict == VERDICT_PASS


def test_r1_receipt_error_code_non_success_judged_fail_not_unknown():
    receipt = ReceiptEvidence(
        error_code="E9001",
        message_no="MSG-EXAMPLE-0002",
        timestamp="2026-03-18 10:06:00",
        row_count=118,
        status="失败",
    )
    result = _judge(receipt=receipt, receipt_spec={"error_code": "0"})
    # 错误码非成功一律判失败而非未知
    assert result.sub_state(SUB_RECEIPT) == STATE_FALSE
    assert result.verdict == VERDICT_FAIL
    assert "E9001" in result.detail


def test_r1_receipt_partial_success_not_treated_as_complete():
    receipt = ReceiptEvidence(
        error_code="0",
        message_no="MSG-EXAMPLE-0003",
        timestamp="2026-03-18 10:07:00",
        row_count=60,
        status="部分成功",
        missing_parts=["audit_list"],
    )
    result = _judge(receipt=receipt, receipt_spec={"error_code": "0"})
    assert result.sub_state(SUB_RECEIPT) == STATE_FALSE
    assert "audit_list" in result.detail
    assert result.verdict == VERDICT_FAIL


def test_r1_receipt_unknown_means_unavailable():
    receipt = ReceiptEvidence(
        error_code="",
        message_no="",
        timestamp="",
        row_count=0,
        status="未知",
    )
    result = _judge(receipt=receipt)
    assert result.sub_state(SUB_RECEIPT) == STATE_UNAVAILABLE
    assert result.verdict == VERDICT_MISSING


def test_r1_receipt_field_mismatch_against_spec():
    receipt = ReceiptEvidence(
        error_code="0",
        message_no="MSG-EXAMPLE-0001",
        timestamp="2026-03-18 10:05:00",
        row_count=99,  # 与规范 120 条不一致
        status="成功",
    )
    result = _judge(receipt=receipt, receipt_spec=RECEIPT_SPEC)
    assert result.sub_state(SUB_RECEIPT) == STATE_FALSE
    assert "row_count" in result.detail


# ---------- 步骤账：三路子项各记一次取数动作与耗时 ----------


def test_r1_records_one_ledger_step_per_subitem():
    ledger = StepLedger(batch_no="B-DEMO")
    result = _judge(ledger=ledger, operator="张运维")
    assert result.verdict == VERDICT_PASS
    steps = ledger.steps_for("CI-R1-01")
    assert len(steps) == 3
    prefixes = [s.sql_text for s in steps]
    assert all(p.startswith(R1_LEDGER_PREFIX) for p in prefixes)
    for step in steps:
        assert step.elapsed_ms >= 0.0
        assert step.operator == "张运维"
        assert step.evidence_lines == [REF.evidence(0)]
        assert step.params.get("state") in (STATE_TRUE, STATE_FALSE, STATE_UNAVAILABLE)
        assert step.recorded_at == result.measured_at