# -*- coding: utf-8 -*-
"""R3 双口径判定器验证（task 19 · 国卫医发〔2018〕8 号十八、（二）4）。

用例矩阵（四组口径组合 + 分母为零 + 单侧不可取数，共 6 类）：
* 时间戳成立 ∧ 行数比成立 → 达标；
* 时间戳成立但行数比 0.3 < ρ → 不达标（数据未完整同步），**不得判达标**；
* 行数比成立但时间戳落后 → 不达标（同步滞后）；
* 两项均不成立 → 不达标；
* 生产侧空表（分母为零）→ 待补证据，不除零、不判达标；
* 任一侧不可取数 → 待补证据；
* 另加：阈值未配置 → 「阈值未配置」，不以缺省数值参与判定。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from drcheck.core.errors import DrcheckError
from drcheck.exec.step_ledger import StepLedger
from drcheck.ingest.snapshot_reader import SnapshotTable
from drcheck.verify.evidence import EntityRef
from drcheck.verify.rules.r3_freshness import (
    CRITERION_RATIO,
    CRITERION_TS,
    MARK_LAGGING,
    MARK_NOT_SYNCED,
    R3_BASIS,
    SIDE_DR,
    SIDE_PROD,
    SideEvidence,
    judge_r3,
    side_from_snapshot,
)
from drcheck.verify.thresholds import (
    ResolvedThresholds,
    ThresholdField,
    ThresholdSource,
    resolve_thresholds,
)
from drcheck.verify.verdict import VERDICT_FAIL, VERDICT_MISSING, VERDICT_NO_THRESHOLD, VERDICT_PASS

REF = EntityRef("HIS", "dr", "his_order_dtl", "biz_ts")


def _table(name: str, ts_values: list[str]) -> SnapshotTable:
    header = ["order_id", "biz_ts"]
    rows = [
        (idx + 2, {"order_id": f"SAMPLE-ORDER-{idx + 1:04d}", "biz_ts": ts})
        for idx, ts in enumerate(ts_values)
    ]
    return SnapshotTable(
        table_name=name,
        path=Path("snapshots") / f"{name}.csv",
        encoding="utf-8",
        header=header,
        rows=rows,
    )


def _thresholds(delta=30, rho=0.8):
    runtime = {"global": {}}
    if delta is not None:
        runtime["global"]["delta_minutes"] = delta
    if rho is not None:
        runtime["global"]["min_row_ratio"] = rho
    return resolve_thresholds("CI-R3-01", runtime)


def _sides(prod_rows: int, dr_rows: int, prod_ts: str = "2026-03-18 09:50:00", dr_ts: str = "2026-03-18 09:52:00"):
    prod_table = _table("his_order_dtl_prod", [prod_ts] * prod_rows)
    dr_table = _table("his_order_dtl_dr", [dr_ts] * dr_rows)
    prod = side_from_snapshot(side=SIDE_PROD, table=prod_table, column="biz_ts", ref=REF)
    dr = side_from_snapshot(side=SIDE_DR, table=dr_table, column="biz_ts", ref=REF)
    return prod, dr


# ---------- 四组口径组合 ----------


def test_r3_both_criteria_hold_passes():
    prod, dr = _sides(prod_rows=100, dr_rows=95)  # 行数比 0.95 ≥ 0.8；备用比生产新 2 分钟 ≤ Δ30
    result = judge_r3(check_item_id="CI-R3-01", prod=prod, dr=dr, thresholds=_thresholds(), entity_ref=REF)
    assert result.verdict == VERDICT_PASS
    assert result.marks == []
    by_criterion = {sub.criterion: sub for sub in result.sub_verdicts}
    assert by_criterion[CRITERION_TS].ok is True
    assert by_criterion[CRITERION_RATIO].ok is True
    assert result.basis == R3_BASIS
    assert "国卫医发〔2018〕8 号" in result.basis


def test_r3_ts_ok_but_ratio_short_fails_as_not_synced():
    prod, dr = _sides(prod_rows=100, dr_rows=30)  # 行数比 0.3 < ρ0.8
    result = judge_r3(check_item_id="CI-R3-01", prod=prod, dr=dr, thresholds=_thresholds(), entity_ref=REF)
    # 时间戳达标但行数比不足 → 不达标（数据未完整同步），而非达标
    assert result.verdict == VERDICT_FAIL
    assert result.verdict != VERDICT_PASS
    assert MARK_NOT_SYNCED in result.marks
    assert "数据未完整同步" in result.detail
    by_criterion = {sub.criterion: sub for sub in result.sub_verdicts}
    assert by_criterion[CRITERION_TS].ok is True
    assert by_criterion[CRITERION_RATIO].ok is False
    assert result.observed["row_ratio"] == pytest.approx(0.3)


def test_r3_ratio_ok_but_ts_lagging_fails_as_lagging():
    prod, dr = _sides(prod_rows=100, dr_rows=100, dr_ts="2026-03-18 08:00:00")  # 备用落后 110 分钟 > Δ30
    result = judge_r3(check_item_id="CI-R3-01", prod=prod, dr=dr, thresholds=_thresholds(), entity_ref=REF)
    assert result.verdict == VERDICT_FAIL
    assert MARK_LAGGING in result.marks
    assert "同步滞后" in result.detail
    by_criterion = {sub.criterion: sub for sub in result.sub_verdicts}
    assert by_criterion[CRITERION_RATIO].ok is True
    assert by_criterion[CRITERION_TS].ok is False


def test_r3_both_criteria_fail():
    prod, dr = _sides(prod_rows=100, dr_rows=10, dr_ts="2026-03-18 07:00:00")
    result = judge_r3(check_item_id="CI-R3-01", prod=prod, dr=dr, thresholds=_thresholds(), entity_ref=REF)
    assert result.verdict == VERDICT_FAIL
    assert set(result.marks) == {MARK_LAGGING, MARK_NOT_SYNCED}
    assert "均不成立" in result.detail


# ---------- 分母为零（生产侧空表） ----------


def test_r3_zero_denominator_is_missing_not_division_error():
    prod, dr = _sides(prod_rows=0, dr_rows=0)
    result = judge_r3(check_item_id="CI-R3-01", prod=prod, dr=dr, thresholds=_thresholds(), entity_ref=REF)
    assert result.verdict == VERDICT_MISSING
    assert result.verdict not in (VERDICT_PASS, VERDICT_FAIL)
    assert "分母为零" in result.detail and "空表" in result.detail


# ---------- 单侧不可取数 ----------


def test_r3_one_side_unretrieved_is_missing():
    prod, _ = _sides(prod_rows=100, dr_rows=100)
    dr_bad = SideEvidence(side=SIDE_DR, table_name="his_order_dtl_dr", unretrieved=True, detail="只读账号无权限")
    result = judge_r3(check_item_id="CI-R3-01", prod=prod, dr=dr_bad, thresholds=_thresholds(), entity_ref=REF)
    assert result.verdict == VERDICT_MISSING
    assert "不可取数" in result.detail


def test_r3_missing_side_object_is_missing():
    prod, _ = _sides(prod_rows=100, dr_rows=100)
    result = judge_r3(check_item_id="CI-R3-01", prod=prod, dr=None, thresholds=_thresholds(), entity_ref=REF)
    assert result.verdict == VERDICT_MISSING


# ---------- 阈值未配置：不以缺省数值参与判定 ----------


def test_r3_threshold_missing_is_no_threshold():
    prod, dr = _sides(prod_rows=100, dr_rows=100)
    result = judge_r3(check_item_id="CI-R3-01", prod=prod, dr=dr, thresholds=_thresholds(delta=None, rho=None), entity_ref=REF)
    assert result.verdict == VERDICT_NO_THRESHOLD
    assert result.error_code == "E_THRESHOLD_MISSING"
    assert result.observed == {}  # 未取数：实测值不参与判定


def test_r3_threshold_out_of_range_rejected():
    prod, dr = _sides(prod_rows=100, dr_rows=100)
    # resolve 路径：越界阈值在解析时即被拦截
    with pytest.raises(DrcheckError) as exc_info:
        resolve_thresholds("CI-R3-02", {"global": {"delta_minutes": -5, "min_row_ratio": 0.8}})
    assert exc_info.value.code == "E_THRESHOLD_OUT_OF_RANGE"
    # 手工构造越界阈值对象直接进判定器：防御性拒绝，不静默改写
    manual = ResolvedThresholds(
        check_item_id="CI-R3-01",
        fields={
            "delta_minutes": ThresholdField("delta_minutes", -5.0, ThresholdSource(kind="global")),
            "min_row_ratio": ThresholdField("min_row_ratio", 0.8, ThresholdSource(kind="global")),
        },
    )
    with pytest.raises(DrcheckError) as exc_info:
        judge_r3(check_item_id="CI-R3-01", prod=prod, dr=dr, thresholds=manual, entity_ref=REF)
    assert exc_info.value.code == "E_THRESHOLD_OUT_OF_RANGE"


# ---------- 结论报告数据结构：分项结论与实测值一并落结构 ----------


def test_r3_result_carries_measured_values_for_manual_review():
    prod, dr = _sides(prod_rows=100, dr_rows=30)
    result = judge_r3(check_item_id="CI-R3-01", prod=prod, dr=dr, thresholds=_thresholds(), entity_ref=REF)
    observed = result.observed
    assert observed["prod_max_ts"] == "2026-03-18 09:50:00"
    assert observed["dr_max_ts"] == "2026-03-18 09:52:00"
    assert observed["prod_rows"] == 100
    assert observed["dr_rows"] == 30
    assert result.evidence_lines  # 证据行可回指原始行
    assert result.measured_at


def test_r3_records_one_ledger_step_per_side():
    ledger = StepLedger(batch_no="B-DEMO")
    prod, dr = _sides(prod_rows=100, dr_rows=95)
    judge_r3(
        check_item_id="CI-R3-01", prod=prod, dr=dr,
        thresholds=_thresholds(), entity_ref=REF, ledger=ledger, operator="张运维",
    )
    steps = ledger.steps_for("CI-R3-01")
    assert len(steps) == 2
    assert all(s.operator == "张运维" for s in steps)
    assert all(s.sql_text.startswith("<R3取数>") for s in steps)