# -*- coding: utf-8 -*-
"""R4 步骤账完整性判定器验证（task 20 · 国卫医发〔2018〕8 号十八、（二）7）。

用例矩阵：
* 六项字段逐项删去其一各一例 → 六例均判「步骤账缺项」并列出缺失字段名；
* 步骤账齐全 → 不降档（gate=完整）；
* 无任何步骤记录 → 六项全缺；
* 判定联动：缺项核查项的「达标 / 不达标」结论一律降为「待补证据（步骤账缺项）」；
* 人工补录：缺操作者的历史批次不补写原步骤，登记留痕（补录人 + 时刻），
  JSONL 持久化可回读；
* 依据出处标为国卫医发〔2018〕8 号十八、（二）7。
"""

from __future__ import annotations

import pytest

from drcheck.exec.step_ledger import StepLedger
from drcheck.verify.rules.r4_traceability import (
    R4_BASIS,
    SIX_AUDIT_FIELDS,
    ManualBackfillLog,
    apply_r4_gate,
    check_step_completeness,
    record_manual_backfill,
)
from drcheck.verify.verdict import VERDICT_FAIL, VERDICT_MISSING, VERDICT_PASS

CHECK_ITEM = "CI-R4-01"


def _ledger_with_complete_step() -> StepLedger:
    ledger = StepLedger(batch_no="B-DEMO")
    ledger.record(
        check_item_id=CHECK_ITEM,
        sql_text="SELECT MAX(biz_ts) FROM his_order_dtl",
        params={"table": "his_order_dtl"},
        first_row={"max_ts": "2026-03-18 09:52:41"},
        elapsed_ms=12.5,
        operator="张运维",
        evidence_lines=["HIS.dr.his_order_dtl.biz_ts@3"],
    )
    return ledger


# ---------- 基线：六项齐全 → 不降档 ----------


def test_complete_ledger_passes_gate():
    result = check_step_completeness(_ledger_with_complete_step(), CHECK_ITEM)
    assert result.complete is True
    assert result.gate == "完整"
    assert result.missing_fields == []
    assert result.verdict == ""
    assert result.basis == R4_BASIS
    assert "国卫医发〔2018〕8 号" in R4_BASIS and "（二）7" in R4_BASIS


# ---------- 逐项删去六字段之一：六例均判「步骤账缺项」 ----------


@pytest.mark.parametrize(
    "field_name,blank_value,chinese_label",
    [
        ("sql_text", "", "SQL 原文"),
        ("params", {}, "入参"),
        ("first_row", None, "结果首行"),
        ("elapsed_ms", -1, "耗时"),
        ("operator", "", "操作者"),
        ("evidence_lines", [], "证据行"),
    ],
)
def test_missing_one_of_six_fields_is_flagged(field_name, blank_value, chinese_label):
    ledger = _ledger_with_complete_step()
    step = ledger.steps[0]
    setattr(step, field_name, blank_value)  # 删去六项字段之一
    result = check_step_completeness(ledger, CHECK_ITEM)
    assert result.complete is False
    assert result.gate == "步骤账缺项"
    assert field_name in result.missing_fields
    assert result.verdict == VERDICT_MISSING
    assert "步骤账缺项" in result.detail
    assert chinese_label in result.detail  # 缺失字段名（中文标签）可见
    assert len(result.gaps) == 1
    assert result.gaps[0].step_no == step.step_no


def test_ledger_without_any_step_flags_all_six_missing():
    ledger = StepLedger(batch_no="B-DEMO")
    result = check_step_completeness(ledger, CHECK_ITEM)
    assert result.complete is False
    assert result.missing_fields == list(SIX_AUDIT_FIELDS)
    assert result.steps_checked == 0


# ---------- 判定联动：缺项核查项不得判「达标 / 不达标」 ----------


def test_apply_r4_gate_demotes_pass_and_fail_to_missing():
    ledger = _ledger_with_complete_step()
    ledger.steps[0].operator = ""
    result = check_step_completeness(ledger, CHECK_ITEM)

    gated_pass, detail_pass = apply_r4_gate(VERDICT_PASS, result)
    assert gated_pass == VERDICT_MISSING
    assert "待补证据（步骤账缺项）" in detail_pass
    assert "操作者" in detail_pass

    gated_fail, _ = apply_r4_gate(VERDICT_FAIL, result)
    assert gated_fail == VERDICT_MISSING


def test_apply_r4_gate_keeps_verdict_when_complete():
    result = check_step_completeness(_ledger_with_complete_step(), CHECK_ITEM)
    gated, detail = apply_r4_gate(VERDICT_PASS, result)
    assert gated == VERDICT_PASS
    assert detail == ""


# ---------- 人工补录：不补写原步骤，留痕含补录人与时刻 ----------


def test_manual_backfill_records_trace_without_rewriting_step(tmp_path):
    ledger = _ledger_with_complete_step()
    ledger.steps[0].operator = ""  # 历史批次缺操作者
    log = ManualBackfillLog()
    record = record_manual_backfill(
        log,
        check_item_id=CHECK_ITEM,
        step_no=1,
        field_name="operator",
        operator="王主任",
        reason="历史批次漏记操作者，人工补录",
        recorded_at="2026-03-18 11:00:00",
    )
    assert record.backfill_id
    assert record.operator == "王主任"
    assert record.recorded_at == "2026-03-18 11:00:00"

    result = check_step_completeness(ledger, CHECK_ITEM, backfill_log=log)
    # 仍按缺项处理（不得补写后直接放行），但留痕可见
    assert result.complete is False
    assert result.verdict == VERDICT_MISSING
    assert "人工补录" in result.detail
    assert "王主任@2026-03-18 11:00:00" in result.detail
    # 原步骤未被改写
    assert ledger.steps[0].operator == ""

    # JSONL 持久化回读
    path = tmp_path / "batch" / "backfills.jsonl"
    log.save_jsonl(path)
    reloaded = ManualBackfillLog.load_jsonl(path)
    assert len(reloaded.records_for(CHECK_ITEM, 1)) == 1
    assert reloaded.records_for(CHECK_ITEM, 1)[0].operator == "王主任"


def test_manual_backfill_requires_operator_and_valid_field():
    log = ManualBackfillLog()
    with pytest.raises(ValueError):
        record_manual_backfill(log, check_item_id=CHECK_ITEM, step_no=1, field_name="operator", operator="")
    with pytest.raises(ValueError):
        record_manual_backfill(log, check_item_id=CHECK_ITEM, step_no=1, field_name="not_a_field", operator="王主任")
    assert log.records == []