# -*- coding: utf-8 -*-
"""阈值解析与「阈值未配置」判定验证（task 17）。

锁住四条路径：
* 缺失：未配置的字段值为 None，结论落「阈值未配置」，实测值不参与判定、不判达标；
* 越界：Δ < 0、ρ > 1、ρ ≤ 0、超时 ≤ 0 四种越界各一例，一律记
  E_THRESHOLD_OUT_OF_RANGE，不静默改写为缺省值；
* 逐项覆盖全局默认：per_item / 院内文件行号来源标记优先于 global；
* 来源留痕：每个阈值（取值 / 来源 / 解析时刻）写入步骤账，复用 LedgerStep 结构。
"""

from __future__ import annotations

import pytest

from drcheck.core.errors import DrcheckError
from drcheck.exec.step_ledger import StepLedger
from drcheck.ingest.checklist_reader import CheckItem
from drcheck.verify.thresholds import (
    SOURCE_FILE_ROW,
    SOURCE_GLOBAL,
    SOURCE_PER_ITEM,
    THRESHOLD_FIELDS,
    load_runtime_thresholds,
    no_threshold_verdict,
    record_thresholds_to_ledger,
    resolve_thresholds,
    threshold_ledger_steps,
    trace_thresholds,
)
from drcheck.verify.verdict import VERDICT_NO_THRESHOLD, VERDICT_PASS


def _runtime(overrides: dict | None = None) -> dict:
    base = {
        "source_file": "院内演练方案.csv",
        "global": {"delta_minutes": 30, "min_row_ratio": 0.95, "probe_timeout_s": 30, "probe_retry": 3},
        "items": {},
        "item_rows": {},
    }
    base.update(overrides or {})
    return base


def _check_item(check_item_id: str = "CI-001", threshold_value: str = "") -> CheckItem:
    return CheckItem(
        check_item_id=check_item_id,
        manual_item_no="M-01",
        system_code="HIS",
        env="dr",
        table_name="his_order_dtl",
        biz_ts_column="biz_ts",
        metric="max_ts",
        threshold_value=threshold_value,
        threshold_source="院内演练方案",
        row_no=5,
    )


# ---------- 路径一：缺失 → 「阈值未配置」，实测值不参与判定 ----------


def test_missing_threshold_fields_are_none_and_never_defaulted():
    resolved = resolve_thresholds("CI-999", _runtime({"global": {}}))
    for name in THRESHOLD_FIELDS:
        assert resolved.get(name) is None, f"{name} 未配置时不得补默认值"
    assert resolved.missing_fields == list(THRESHOLD_FIELDS)
    assert not resolved.is_fully_configured


def test_missing_threshold_check_item_verdict_is_no_threshold_and_observed_unused():
    item = _check_item()
    resolved = resolve_thresholds(item.check_item_id, _runtime({"global": {}}))
    verdict = no_threshold_verdict(item, resolved)
    assert verdict.verdict == VERDICT_NO_THRESHOLD
    # 实测值不参与判定：observed_value 必为空，detail 写明未取数、不判达标
    assert verdict.observed_value == ""
    assert "未取数" in verdict.detail and "不判达标" in verdict.detail
    for name in ("delta_minutes", "min_row_ratio"):
        assert name in verdict.detail
    assert verdict.verdict != VERDICT_PASS


def test_partial_configuration_lists_only_missing_fields():
    resolved = resolve_thresholds("CI-001", _runtime({"global": {"delta_minutes": 30}}))
    assert resolved.get("delta_minutes") == 30.0
    assert resolved.missing_fields == ["min_row_ratio", "probe_timeout_s", "probe_retry"]
    assert not resolved.is_fully_configured


# ---------- 路径二：越界四种各一例 → E_THRESHOLD_OUT_OF_RANGE，不改写缺省 ----------


@pytest.mark.parametrize(
    "field_name,bad_value",
    [
        ("delta_minutes", -1),        # Δ < 0
        ("min_row_ratio", 1.5),       # ρ > 1
        ("min_row_ratio", 0),         # ρ ≤ 0
        ("probe_timeout_s", 0),       # 超时 ≤ 0
    ],
)
def test_out_of_range_threshold_rejected(field_name, bad_value):
    runtime = _runtime({"global": {field_name: bad_value}})
    with pytest.raises(DrcheckError) as exc_info:
        resolve_thresholds("CI-001", runtime)
    assert exc_info.value.code == "E_THRESHOLD_OUT_OF_RANGE"


def test_out_of_range_per_item_override_also_rejected():
    runtime = _runtime({"items": {"CI-002": {"delta_minutes": -0.5}}, "item_rows": {"CI-002": 8}})
    with pytest.raises(DrcheckError) as exc_info:
        resolve_thresholds("CI-002", runtime)
    assert exc_info.value.code == "E_THRESHOLD_OUT_OF_RANGE"


def test_non_numeric_threshold_rejected_as_missing():
    runtime = _runtime({"global": {"delta_minutes": "三十"}})
    with pytest.raises(DrcheckError) as exc_info:
        resolve_thresholds("CI-001", runtime)
    assert exc_info.value.code == "E_THRESHOLD_MISSING"


# ---------- 路径三：逐项覆盖全局默认 + 来源标记 ----------


def test_per_item_overrides_global_with_source_marks():
    runtime = _runtime({
        "items": {"CI-001": {"delta_minutes": 15, "min_row_ratio": 0.9}},
        "item_rows": {"CI-001": 12},
    })
    resolved = resolve_thresholds("CI-001", runtime)
    # 逐项覆盖的字段：来源标 per_item / 院内文件行号
    assert resolved.get("delta_minutes") == 15.0
    assert resolved.source_of("delta_minutes").kind == SOURCE_FILE_ROW
    assert resolved.source_of("delta_minutes").row_no == 12
    assert resolved.source_of("delta_minutes").file == "院内演练方案.csv"
    # 未覆盖的字段落全局默认：来源标 global
    assert resolved.get("probe_timeout_s") == 30.0
    assert resolved.source_of("probe_timeout_s").kind == SOURCE_GLOBAL
    assert resolved.is_fully_configured


def test_per_item_without_row_no_marked_per_item():
    runtime = _runtime({"items": {"CI-003": {"delta_minutes": 5}}})
    resolved = resolve_thresholds("CI-003", runtime)
    assert resolved.source_of("delta_minutes").kind == SOURCE_PER_ITEM
    assert resolved.get("min_row_ratio") == 0.95  # 其余字段仍取全局默认


def test_load_runtime_thresholds_from_file(tmp_path):
    path = tmp_path / "runtime.json"
    path.write_text('{"source_file": "院内演练方案.csv", "global": {"delta_minutes": 20}}', encoding="utf-8")
    runtime = load_runtime_thresholds(path)
    resolved = resolve_thresholds("CI-001", runtime)
    assert resolved.get("delta_minutes") == 20.0
    assert resolved.get("min_row_ratio") is None
    # 文件缺失：报错而非缺省兜底
    with pytest.raises(DrcheckError) as exc_info:
        load_runtime_thresholds(tmp_path / "不存在.json")
    assert exc_info.value.code == "E_FILE_MISSING"


# ---------- 路径四：来源留痕（取值 / 来源 / 解析时刻）写进步骤账 ----------


def test_threshold_trace_entries_carry_value_source_and_time():
    runtime = _runtime({
        "global": {},
        "items": {"CI-001": {"delta_minutes": 15}},
        "item_rows": {"CI-001": 12},
    })
    resolved = resolve_thresholds("CI-001", runtime)
    entries = trace_thresholds(resolved)
    assert len(entries) == len(THRESHOLD_FIELDS)
    by_field = {entry.field: entry for entry in entries}
    assert by_field["delta_minutes"].value == 15.0
    assert by_field["delta_minutes"].source.kind == SOURCE_FILE_ROW
    assert by_field["delta_minutes"].recorded_at  # 解析时刻非空
    assert by_field["min_row_ratio"].value is None  # 未配置也留痕（值 None）
    assert by_field["min_row_ratio"].source.note == "未配置"


def test_record_thresholds_to_ledger_writes_step_per_field():
    ledger = StepLedger(batch_no="B2026Q1-DEMO")
    runtime = _runtime({"items": {"CI-001": {"delta_minutes": 15}}, "item_rows": {"CI-001": 12}})
    resolved = resolve_thresholds("CI-001", runtime)
    steps = record_thresholds_to_ledger(ledger, resolved, operator="张运维")
    assert len(steps) == len(THRESHOLD_FIELDS)
    # 复用 step_ledger 的 LedgerStep 结构：六项留痕字段齐全
    for step in steps:
        assert step.check_item_id == "CI-001"
        assert step.operator == "张运维"
        assert step.recorded_at
        assert step.sql_text.startswith("<阈值解析>")
        assert step.params.get("source_kind")
    back = threshold_ledger_steps(ledger, "CI-001")
    assert len(back) == len(THRESHOLD_FIELDS)
    delta_step = next(s for s in back if s.sql_text.endswith("delta_minutes"))
    assert delta_step.params["value"] == "15"
    assert delta_step.params["source_row"] == "12"
    # 留痕步骤本身六项齐全 → R4 完整性检查不会因阈值步骤缺项
    assert delta_step.first_row["configured"] is True


def test_ledger_trace_does_not_leak_credentials():
    ledger = StepLedger()
    runtime = _runtime({"global": {"delta_minutes": 30, "probe_timeout_s": 30}})
    resolved = resolve_thresholds("CI-001", runtime)
    record_thresholds_to_ledger(ledger, resolved, operator="李信息")
    text = ledger.to_jsonl_text()
    assert "password" not in text.lower() or "***" in text  # 入参经既有脱敏通道
