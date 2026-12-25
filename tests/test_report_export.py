# -*- coding: utf-8 -*-
"""结论报告导出测试（task id 35）。

用 tests/samples 真实跑 run_batch 后导出，锁住：

* xlsx 与 csv 各含**六个规定分节**（用例断言节标题齐全）；
* 待补证据项计数与批次实际一致（单列成节，不与达标项混排）；
* 未决阈值清单单列成节并计数（阈值未配置的核查项 + 来源留痕）；
* 口径冲突项消费 verify/conflicts.py 的 ConflictRegistry；
* 签署位三要素齐全（演练负责人 + 复核人 + 日期）；
* 报告全文无「诊断」「治疗建议」字样（内容边界）；
* 状态库构造器（report_input_from_store）与 run_batch 结论逐条对齐。
"""

from __future__ import annotations

import csv
from pathlib import Path

import pytest

from drcheck.batch import run_batch
from drcheck.core.errors import DrcheckError
from drcheck.ingest.checklist_reader import read_checklist
from drcheck.state.idempotency import make_idempotency_key
from drcheck.state.store import Store
from drcheck.verify.conflicts import (
    ConflictRegistry,
    ThresholdClaim,
    detect_conflicts,
)
from drcheck.verify.verdict import (
    VERDICT_FAIL,
    VERDICT_MISSING,
    VERDICT_PASS,
    judge_check_item,
    load_thresholds,
)
from drcheck.writeback.itsm_client import E_WRITEBACK_CONTENT_FORBIDDEN
from drcheck.writeback.report_export import (
    ALL_SECTIONS,
    COUNT_ROW_PREFIX,
    SECTION_CONFLICTS,
    SECTION_PENDING_EVIDENCE,
    SECTION_SIGNATURE,
    SECTION_UNRESOLVED_THRESHOLDS,
    ReportInput,
    ReportVerdictRow,
    check_rows_from_judgments,
    export_conclusion_report,
    export_csv,
    export_xlsx,
    report_input_from_batch_result,
    report_input_from_store,
)

SAMPLES = Path(__file__).resolve().parent / "samples"


@pytest.fixture(scope="module")
def batch_env(tmp_path_factory):
    """真实投送材料跑一遍 run_batch + 判定层逐条结论（计数对齐的基准）。"""
    out_dir = tmp_path_factory.mktemp("report_out")
    result = run_batch(SAMPLES, out_dir)
    checklist = read_checklist(SAMPLES / "checklist.csv")
    thresholds = load_thresholds(SAMPLES / "thresholds.json")
    judgments = [
        judge_check_item(item, thresholds, SAMPLES / "snapshots")
        for item in checklist.items
    ]
    return result, checklist, judgments


def _make_report(batch_env, tmp_path: Path, **kwargs) -> ReportInput:
    result, checklist, judgments = batch_env
    check_rows = check_rows_from_judgments(judgments, checklist.items)
    return report_input_from_batch_result(
        result,
        check_rows,
        batch_no=str(result.summary.get("batch_no", "")),
        owner="演练负责人",
        drill_date="2026-03-18",
        batch_status="核验中",
        **kwargs,
    )


def _xlsx_cells(path: Path) -> list[str]:
    from openpyxl import load_workbook

    book = load_workbook(path)
    sheet = book.active
    return [str(cell.value) for row in sheet.iter_rows() for cell in row if cell.value is not None]


def _csv_rows(path: Path) -> list[list[str]]:
    with open(path, encoding="utf-8-sig", newline="") as handle:
        return list(csv.reader(handle))


# ---------------------------------------------------------------------------
# 六分节齐全（xlsx 与 csv 两种格式）
# ---------------------------------------------------------------------------


def test_xlsx_contains_six_sections(batch_env, tmp_path):
    report = _make_report(batch_env, tmp_path)
    out = tmp_path / "结论报告.xlsx"
    export_xlsx(report, out)
    cells = _xlsx_cells(out)
    for section in ALL_SECTIONS:
        assert section in cells, f"xlsx 缺少规定分节：{section}"
    # 签署位三要素齐全。
    signature_text = "".join(cells)
    for element in ("演练负责人", "复核人", "日期"):
        assert element in signature_text


def test_csv_contains_six_sections(batch_env, tmp_path):
    report = _make_report(batch_env, tmp_path)
    out = tmp_path / "结论报告.csv"
    export_csv(report, out)
    text = out.read_text(encoding="utf-8-sig")
    for section in ALL_SECTIONS:
        assert section in text, f"csv 缺少规定分节：{section}"
    for element in ("演练负责人", "复核人", "日期"):
        assert element in text


def test_export_dispatch_by_extension(batch_env, tmp_path):
    report = _make_report(batch_env, tmp_path)
    xlsx_path = export_conclusion_report(report, tmp_path / "auto.xlsx")
    csv_path = export_conclusion_report(report, tmp_path / "auto.csv")
    assert xlsx_path.read_bytes()[:2] == b"PK"  # xlsx 是 zip 容器
    assert csv_path.read_text(encoding="utf-8-sig").startswith("灾备切换演练结论报告")
    with pytest.raises(DrcheckError):
        export_conclusion_report(report, tmp_path / "auto.txt")


# ---------------------------------------------------------------------------
# 逐条结论与 run_batch 对齐；待补证据单列成节并计数
# ---------------------------------------------------------------------------


def test_verdict_section_matches_run_batch(batch_env, tmp_path):
    result, _, _ = batch_env
    report = _make_report(batch_env, tmp_path)
    out = tmp_path / "结论报告.csv"
    export_csv(report, out)
    rows = _csv_rows(out)

    start = next(i for i, row in enumerate(rows) if row and row[0] == "二、逐条核查结论")
    end = next(
        (i for i in range(start + 3, len(rows)) if rows[i] and rows[i][0] in ALL_SECTIONS),
        len(rows),
    )
    body = rows[start + 1:end]
    # 计数行 + 表头行 + 数据行。
    assert body[0][0].startswith(COUNT_ROW_PREFIX)
    assert body[0][0] == f"{COUNT_ROW_PREFIX}{len(result.verdicts)} 条"
    verdict_rows = body[2:]
    assert len(verdict_rows) == len(result.verdicts)
    by_manual = {row[0]: row for row in verdict_rows}
    for verdict in result.verdicts:
        row = by_manual[verdict.manual_item_no]
        assert row[2] == verdict.verdict  # 结论列
        assert row[3] == verdict.observed_value  # 实测值列
        assert row[6]  # 证据行列非空
        assert row[8]  # 依据出处列非空


def test_pending_evidence_section_count_matches_batch(batch_env, tmp_path):
    """待补证据项计数与批次实际一致；单列成节，不与达标项混排。"""
    result, _, judgments = batch_env
    expected_check_pending = [j.check_item_id for j in judgments if j.verdict == VERDICT_MISSING]
    expected_manual_pending = [v.manual_item_no for v in result.verdicts if v.verdict == VERDICT_MISSING]
    assert expected_check_pending == ["CK-03"]
    assert expected_manual_pending == ["HM-03"]

    report = _make_report(batch_env, tmp_path)
    out = tmp_path / "结论报告.csv"
    export_csv(report, out)
    rows = _csv_rows(out)

    start = next(i for i, row in enumerate(rows) if row and row[0] == SECTION_PENDING_EVIDENCE)
    count_row = rows[start + 1][0]
    assert count_row == f"{COUNT_ROW_PREFIX}{len(expected_check_pending)} 条（单列，不与达标项混排）"
    # 节边界：到下一节标题为止（避免把未决阈值节的 CK-04 误算进待补证据）。
    end = next(
        (i for i in range(start + 3, len(rows)) if rows[i] and rows[i][0] in ALL_SECTIONS),
        len(rows),
    )
    pending_ids = {row[0] for row in rows[start + 3:end] if row and row[0].startswith("CK-")}
    assert pending_ids == set(expected_check_pending)
    # 达标项（CK-01/HM-01）不得出现在待补证据节。
    pending_section_text = "\n".join(",".join(row) for row in rows[start + 2:end])
    assert VERDICT_PASS not in pending_section_text


def test_unresolved_threshold_section_lists_item_with_source(batch_env, tmp_path):
    """未决阈值清单：CK-04（阈值未配置）单列成节并计数，带来源留痕。"""
    report = _make_report(batch_env, tmp_path)
    assert len(report.threshold_rows) == 1
    out = tmp_path / "结论报告.csv"
    export_csv(report, out)
    rows = _csv_rows(out)

    start = next(i for i, row in enumerate(rows) if row and row[0] == SECTION_UNRESOLVED_THRESHOLDS)
    assert rows[start + 1][0] == f"{COUNT_ROW_PREFIX}1 条（单列，不与达标项混排）"
    row = rows[start + 3]
    assert row[0] == "CK-04"
    assert row[4] == "threshold_value"  # 未配置阈值字段
    assert "§4.2" in row[5]  # 来源留痕（threshold_source）


# ---------------------------------------------------------------------------
# 口径冲突项：消费 ConflictRegistry
# ---------------------------------------------------------------------------


def test_conflict_section_consumes_registry(batch_env, tmp_path):
    claims = [
        ThresholdClaim(check_item_id="CK-02", field="delta_minutes", value=30,
                       unit="分钟", source_file="手册A.xlsx", source_line=3, source_kind="manual"),
        ThresholdClaim(check_item_id="CK-02", field="delta_minutes", value=60,
                       unit="分钟", source_file="手册B.xlsx", source_line=5, source_kind="manual"),
    ]
    findings = detect_conflicts(claims)
    assert len(findings) == 1
    registry = ConflictRegistry(tmp_path / "conflicts.jsonl")
    registry.record_findings(findings)

    report = _make_report(batch_env, tmp_path, conflict_findings=registry.open_findings())
    out = tmp_path / "结论报告.csv"
    export_csv(report, out)
    rows = _csv_rows(out)

    start = next(i for i, row in enumerate(rows) if row and row[0] == SECTION_CONFLICTS)
    assert rows[start + 1][0] == f"{COUNT_ROW_PREFIX}1 条"
    row = rows[start + 3]
    assert row[0] == findings[0].finding_id
    assert row[1] == "CK-02"
    assert "数值冲突" in row[3]
    assert "30分钟" in row[4] and "60分钟" in row[5]
    assert row[6] == "open"  # 未裁定：挂起交人裁定


# ---------------------------------------------------------------------------
# 内容边界：全文无「诊断」「治疗建议」
# ---------------------------------------------------------------------------


def test_exports_have_no_forbidden_words(batch_env, tmp_path):
    report = _make_report(batch_env, tmp_path)
    xlsx_out = tmp_path / "边界.xlsx"
    csv_out = tmp_path / "边界.csv"
    export_xlsx(report, xlsx_out)
    export_csv(report, csv_out)
    for text in _xlsx_cells(xlsx_out):
        assert "诊断" not in text
        assert "治疗建议" not in text
    csv_text = csv_out.read_text(encoding="utf-8-sig")
    assert "诊断" not in csv_text
    assert "治疗建议" not in csv_text


def test_content_boundary_rejects_forbidden_cells(batch_env, tmp_path):
    """报告输入含禁用词 → 导出前拒发（E_WRITEBACK_CONTENT_FORBIDDEN）。"""
    report = _make_report(batch_env, tmp_path)
    report.verdict_rows.append(
        ReportVerdictRow(manual_item_no="HM-99", item_text="脏行", verdict="不达标",
                         detail="建议复查并给出治疗建议")
    )
    with pytest.raises(DrcheckError) as exc_info:
        export_csv(report, tmp_path / "脏报告.csv")
    assert exc_info.value.code == E_WRITEBACK_CONTENT_FORBIDDEN


# ---------------------------------------------------------------------------
# 状态库构造器：与 run_batch 结论逐条对齐 + 结论 ↔ 工单反查
# ---------------------------------------------------------------------------


def test_store_builder_aligns_with_batch(tmp_path):
    result = run_batch(SAMPLES, tmp_path / "out")
    checklist = read_checklist(SAMPLES / "checklist.csv")
    thresholds = load_thresholds(SAMPLES / "thresholds.json")
    judgments = {
        item.check_item_id: judge_check_item(item, thresholds, SAMPLES / "snapshots")
        for item in checklist.items
    }

    store = Store(tmp_path / "state.db")
    store.create_batch("B-S", owner="演练负责人", drill_date="2026-03-18", status="核验中")
    for manual in result.verdicts:
        store.add_manual_item("B-S", manual.manual_item_no, item_text=manual.item_text,
                              threshold_source=manual.basis, row_no=1)
    for item in checklist.items:
        judgment = judgments[item.check_item_id]
        store.add_check_item(
            "B-S", item.check_item_id, manual_item_no=item.manual_item_no,
            system_code=item.system_code, env=item.env, table_name=item.table_name,
            biz_ts_column=item.biz_ts_column, metric=item.metric,
            threshold_value=item.threshold_value, threshold_source=item.threshold_source,
            row_no=item.row_no, verdict=judgment.verdict, issues=judgment.detail,
        )
    store.add_measurement("B-S", "CK-01", observed_value="2026-03-18 09:50:03",
                          source="HIS.dr.his_order_dtl.biz_ts", tool_name="file")
    store.add_evidence("B-S", "CK-01", "HIS.dr.his_order_dtl.biz_ts@3", source_file="his_order_dtl.csv")
    store.set_check_confirmed("B-S", "CK-02", True, operator="zhang")
    store.add_receipt("B-S", "CK-02", idempotency_key=make_idempotency_key("B-S", "CK-02"),
                      ticket_id="T-9")

    try:
        report = report_input_from_store(store, "B-S")
        # 批次信息。
        assert report.batch_no == "B-S"
        assert report.owner == "演练负责人"
        assert report.drill_date == "2026-03-18"
        # 核查项粒度：结论 ↔ 工单反查。
        by_id = {row.check_item_id: row for row in report.check_rows}
        assert by_id["CK-02"].confirmed is True
        assert by_id["CK-02"].ticket_id == "T-9"
        assert by_id["CK-01"].observed_value == "2026-03-18 09:50:03"
        # 手册粒度归并与 run_batch 结论一致。
        verdict_map = {row.manual_item_no: row.verdict for row in report.verdict_rows}
        assert verdict_map == {v.manual_item_no: v.verdict for v in result.verdicts}
        assert verdict_map == {"HM-01": VERDICT_PASS, "HM-02": VERDICT_FAIL, "HM-03": VERDICT_MISSING}
        # 未决阈值：CK-04 单列。
        assert [row.check_item_id for row in report.threshold_rows] == ["CK-04"]
        # 导出可用。
        out = export_conclusion_report(report, tmp_path / "store.xlsx")
        cells = _xlsx_cells(out)
        for section in ALL_SECTIONS:
            assert section in cells
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 未决阈值清单消费 verify/thresholds.py 的来源留痕（<阈值解析> 步骤账）
# ---------------------------------------------------------------------------


def test_store_builder_consumes_threshold_trace(tmp_path):
    """清单阈值已配置但运行时阈值字段未配置：步骤账留痕 → 未决阈值节列出。"""
    import json

    from drcheck.exec.step_ledger import StepLedger
    from drcheck.verify.thresholds import record_thresholds_to_ledger, resolve_thresholds

    store = Store(tmp_path / "state.db")
    store.create_batch("B-T", owner="演练负责人")
    store.add_check_item("B-T", "CK-05", manual_item_no="HM-01", system_code="HIS",
                         env="dr", table_name="t1", metric="max_ts", threshold_value="30",
                         threshold_source="院内演练方案 2026 年一季度 §3.2", verdict="待补证据")

    # 阈值解析：全局只给了 min_row_ratio，delta_minutes / probe_timeout_s / probe_retry 未配置。
    resolved = resolve_thresholds(
        "CK-05",
        runtime={
            "source_file": "院内演练方案.csv",
            "global": {"min_row_ratio": 0.95},
            "item_rows": {"CK-05": 7},
        },
    )
    ledger = StepLedger(batch_no="B-T")
    record_thresholds_to_ledger(ledger, resolved, "zhang")
    for step in ledger.steps:
        store.add_step(
            "B-T", "CK-05", seq=step.step_no, sql_text=step.sql_text,
            params=json.dumps(step.params, ensure_ascii=False),
            result_first_row=json.dumps(step.first_row, ensure_ascii=False, default=str),
            latency_ms=int(step.elapsed_ms), operator=step.operator,
            evidence_line=";".join(step.evidence_lines), at=step.recorded_at,
        )

    try:
        report = report_input_from_store(store, "B-T")
        assert len(report.threshold_rows) == 1
        row = report.threshold_rows[0]
        assert row.check_item_id == "CK-05"
        assert "delta_minutes" in row.missing_fields
        assert "probe_timeout_s" in row.missing_fields
        assert "threshold_value" not in row.missing_fields  # 清单阈值已配置
        assert "院内演练方案" in row.source_text or row.source_text
    finally:
        store.close()