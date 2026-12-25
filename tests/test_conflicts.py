# -*- coding: utf-8 -*-
"""口径冲突检测与挂起验证（task 21）。

用例矩阵：
* 数值冲突：两份手册对同一核查项 Δ 取值不同 → 检出并挂起；
* 单位冲突：分钟 vs 小时、比例 vs 百分数 → 检出（归一化相等也须裁定口径）；
* 冲突消解：人工裁定回写冲突表，记裁定人与时刻；
* 裁定后不再复发：同批次再解析不重复报冲突；
* 两份手册阈值不一致时，该核查项的判定结论不为「达标」；
* 冲突清单导出：csv 含核查项 id、两方取值、各自来源文件与行号。
"""

from __future__ import annotations

import csv

import pytest

from drcheck.core.errors import DrcheckError
from drcheck.verify.conflicts import (
    CONFLICT_UNIT,
    CONFLICT_VALUE,
    STATUS_RESOLVED,
    BatchHoldMarker,
    ConflictRegistry,
    ThresholdClaim,
    apply_conflict_gate,
    detect_and_hold,
    detect_conflicts,
    normalize_unit,
)
from drcheck.verify.verdict import VERDICT_PASS

CI = "CI-CONF-01"


def _claim(value: float, unit: str, file: str, line: int, field_name: str = "delta_minutes", kind: str = "manual") -> ThresholdClaim:
    return ThresholdClaim(
        check_item_id=CI,
        field=field_name,
        value=value,
        unit=unit,
        source_file=file,
        source_line=line,
        source_kind=kind,
    )


# ---------- 数值冲突 ----------


def test_value_conflict_between_two_manuals():
    claims = [_claim(30, "分钟", "切换手册A.csv", 12), _claim(60, "分钟", "切换手册B.csv", 20)]
    findings = detect_conflicts(claims)
    value_findings = [f for f in findings if f.kind == CONFLICT_VALUE]
    assert len(value_findings) == 1
    f = value_findings[0]
    assert f.check_item_id == CI and f.field == "delta_minutes"
    assert f.value_a == 30 and f.value_b == 60
    assert f.source_a_file == "切换手册A.csv" and f.source_a_line == 12
    assert f.source_b_file == "切换手册B.csv" and f.source_b_line == 20
    assert f.status == "open"
    # 不取平均、不任选其一：只挂起，不出合成值
    assert "30" in f.detail and "60" in f.detail


def test_consistent_claims_produce_no_conflict():
    claims = [_claim(30, "分钟", "切换手册A.csv", 12), _claim(30, "分钟", "清单内联", 3, kind="checklist_inline")]
    assert detect_conflicts(claims) == []


# ---------- 单位冲突 ----------


def test_unit_conflict_minute_vs_hour_even_when_normalized_equal():
    claims = [_claim(30, "分钟", "切换手册A.csv", 12), _claim(0.5, "小时", "切换手册B.csv", 20)]
    findings = detect_conflicts(claims)
    unit_findings = [f for f in findings if f.kind == CONFLICT_UNIT]
    assert len(unit_findings) == 1
    assert unit_findings[0].value_a == 30 and unit_findings[0].unit_a == "分钟"
    assert unit_findings[0].value_b == 0.5 and unit_findings[0].unit_b == "小时"
    # 归一化后相等（30 分钟 = 0.5 小时），但单位口径不一致仍须人工裁定
    assert normalize_unit("delta_minutes", 30, "分钟") == normalize_unit("delta_minutes", 0.5, "小时")


def test_unit_conflict_ratio_vs_percent():
    claims = [
        _claim(0.95, "比例", "切换手册A.csv", 5, field_name="min_row_ratio"),
        _claim(95, "百分数", "切换手册B.csv", 9, field_name="min_row_ratio"),
    ]
    findings = detect_conflicts(claims)
    assert any(f.kind == CONFLICT_UNIT for f in findings)
    # 数值归一化一致（0.95 = 95%），不另报数值冲突
    assert not any(f.kind == CONFLICT_VALUE for f in findings)


def test_unknown_unit_raises_reported_code():
    with pytest.raises(DrcheckError) as exc_info:
        normalize_unit("delta_minutes", 30, "世纪")
    assert exc_info.value.code == "E_THRESHOLD_UNIT_UNKNOWN"  # 新错误码（字符串码，待主 Agent 补登）


# ---------- 冲突挂起：结论不为「达标」 ----------


def test_conflicted_check_item_never_passes(tmp_path):
    claims = [_claim(30, "分钟", "切换手册A.csv", 12), _claim(60, "分钟", "切换手册B.csv", 20)]
    findings, marker = detect_and_hold(tmp_path / "batch", claims, batch_no="B-DEMO")
    assert isinstance(marker, BatchHoldMarker)
    assert CI in marker.held_check_items
    assert "核验中" in marker.reason
    # 两份手册阈值不一致时该核查项结论不为「达标」
    gated_verdict, detail, error_code = apply_conflict_gate(VERDICT_PASS, findings, CI)
    assert gated_verdict != VERDICT_PASS
    assert gated_verdict == "待补证据"
    assert error_code == "E_THRESHOLD_CONFLICT"
    assert "挂起" in detail
    # 冲突表落在批次目录（模块自管 JSONL）
    assert (tmp_path / "batch" / "conflicts.jsonl").exists()


# ---------- 冲突消解：裁定回写 ----------


def test_adjudication_writes_back_with_operator_and_time(tmp_path):
    claims = [_claim(30, "分钟", "切换手册A.csv", 12), _claim(60, "分钟", "切换手册B.csv", 20)]
    findings, _ = detect_and_hold(tmp_path / "batch", claims, batch_no="B-DEMO")
    finding = findings[0]
    registry = ConflictRegistry(tmp_path / "batch" / "conflicts.jsonl")
    resolved = registry.adjudicate(
        finding.finding_id,
        adjudicator="演练负责人",
        decision="采手册A：Δ=30 分钟",
        note="手册A为现行版本",
        adjudicated_at="2026-03-18 15:00:00",
    )
    assert resolved.status == STATUS_RESOLVED
    assert resolved.adjudicator == "演练负责人"
    assert resolved.adjudicated_at == "2026-03-18 15:00:00"
    assert resolved.decision == "采手册A：Δ=30 分钟"
    # 回写持久化：重读冲突表状态已更新
    reloaded = ConflictRegistry(tmp_path / "batch" / "conflicts.jsonl")
    assert reloaded.findings[0].status == STATUS_RESOLVED


def test_no_recurrence_after_adjudication(tmp_path):
    claims = [_claim(30, "分钟", "切换手册A.csv", 12), _claim(60, "分钟", "切换手册B.csv", 20)]
    findings, _ = detect_and_hold(tmp_path / "batch", claims, batch_no="B-DEMO")
    registry = ConflictRegistry(tmp_path / "batch" / "conflicts.jsonl")
    registry.adjudicate(findings[0].finding_id, adjudicator="演练负责人", decision="采手册A")
    # 同批次再解析：不再重复报冲突，挂起清单为空
    again, marker = detect_and_hold(tmp_path / "batch", claims, batch_no="B-DEMO")
    assert again == []
    assert marker.held_check_items == []
    # 裁定后结论不再被冲突挂起
    gated, detail, error_code = apply_conflict_gate(VERDICT_PASS, again, CI)
    assert gated == VERDICT_PASS and error_code is None


# ---------- 冲突清单导出 ----------


def test_export_csv_lists_ids_values_and_sources(tmp_path):
    claims = [_claim(30, "分钟", "切换手册A.csv", 12), _claim(60, "分钟", "切换手册B.csv", 20)]
    detect_and_hold(tmp_path / "batch", claims, batch_no="B-DEMO")
    registry = ConflictRegistry(tmp_path / "batch" / "conflicts.jsonl")
    out = registry.export_csv(tmp_path / "conflicts.csv")
    with open(out, encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.reader(fh))
    assert rows[0][:4] == ["finding_id", "check_item_id", "field", "kind"]
    body = rows[1]
    header = rows[0]
    record = dict(zip(header, body))
    assert record["check_item_id"] == CI
    assert record["value_a"] == "30" and record["value_b"] == "60"
    assert record["source_a_file"] == "切换手册A.csv" and record["source_a_line"] == "12"
    assert record["source_b_file"] == "切换手册B.csv" and record["source_b_line"] == "20"
    assert record["status"] == "open"