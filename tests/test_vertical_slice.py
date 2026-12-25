# -*- coding: utf-8 -*-
"""竖切回归：真实形态投送材料 → 逐条带依据的结论 → 落盘结论表。

锁住的是「判得对」的最小可信链条：
* 三条结论各占一类：达标 / 不达标 / 待补证据；
* 每条结论都带实测值、证据行与手册条目号；
* GB18030 生僻字表名原样保留；
* 阈值未配置与缺字段的行不得被静默判成达标。
"""

from __future__ import annotations

import csv
from pathlib import Path

import pytest

from drcheck.batch import run_batch
from drcheck.ingest.checklist_reader import read_checklist
from drcheck.ingest.encoding import detect_encoding
from drcheck.ingest.manual_reader import read_manual

SAMPLES = Path(__file__).resolve().parent / "samples"


@pytest.fixture(scope="module")
def batch_result(tmp_path_factory):
    out_dir = tmp_path_factory.mktemp("out")
    return run_batch(SAMPLES, out_dir)


def test_verdicts_cover_three_kinds(batch_result):
    verdicts = {v.manual_item_no: v.verdict for v in batch_result.verdicts}
    assert verdicts == {"HM-01": "达标", "HM-02": "不达标", "HM-03": "待补证据"}
    assert len(batch_result.verdicts) == 3


def test_each_verdict_carries_evidence_and_anchor(batch_result):
    for verdict in batch_result.verdicts:
        assert verdict.manual_item_no.startswith("HM-")
        assert verdict.evidence_lines, "每条结论必须带证据行"
        for line in verdict.evidence_lines:
            assert "@" in line and "." in line.split("@")[0]
        assert verdict.basis


def test_pass_case_measured_value_and_threshold(batch_result):
    verdict = next(v for v in batch_result.verdicts if v.manual_item_no == "HM-01")
    assert verdict.observed_value == "2026-03-18 09:50:03"
    assert verdict.threshold == "5 分钟"
    assert verdict.evidence_lines == ["HIS.dr.his_order_dtl.biz_ts@3"]


def test_fail_case_reports_gap(batch_result):
    verdict = next(v for v in batch_result.verdicts if v.manual_item_no == "HM-02")
    assert verdict.observed_value == "850"
    assert verdict.threshold == "1000 行"
    assert "缺口 150 行" in verdict.detail


def test_missing_threshold_never_passes():
    checklist = read_checklist(SAMPLES / "checklist.csv")
    row = next(item for item in checklist.items if item.check_item_id == "CK-04")
    assert not row.has_threshold
    assert "阈值未配置" in row.issues[0]


def test_gb18030_rare_char_table_name_preserved():
    raw = (SAMPLES / "checklist.csv").read_bytes()
    assert detect_encoding(raw) == "gb18030"
    checklist = read_checklist(SAMPLES / "checklist.csv")
    table_names = [item.table_name for item in checklist.items]
    assert any("𬭸" in name for name in table_names), "GB18030 生僻字表名不得被替换成 ?"


def test_manual_reader_handles_merged_and_dirty_rows():
    result = read_manual(SAMPLES / "manual_drill.xlsx")
    numbers = [item.item_no for item in result.items]
    assert numbers == ["HM-01", "HM-02", "HM-03", "", "HM-04"]
    assert result.skipped_empty_rows == 1
    hm03 = next(item for item in result.items if item.item_no == "HM-03")
    assert "（续）回执报文须逐字段校验通过" in hm03.item_text


def test_out_csv_has_header_and_three_rows(tmp_path):
    result = run_batch(SAMPLES, tmp_path)
    out_file = Path(str(result.summary["out_file"]))
    with out_file.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.reader(handle))
    assert len(rows) == 4
    assert rows[0][:3] == ["手册条目号", "条目内容", "结论"]
    assert [row[0] for row in rows[1:]] == ["HM-01", "HM-02", "HM-03"]
    assert [row[2] for row in rows[1:]] == ["达标", "不达标", "待补证据"]
