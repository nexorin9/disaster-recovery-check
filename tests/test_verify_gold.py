# -*- coding: utf-8 -*-
"""金标准判定内核验证：三数达门槛 + checksum/exists 算子 + 证据行反查。

锁住的是判定内核 v1 的可信链条：
* 金标准夹具全量跑完后 precision / recall / 负样本拒判率三个实测数达 spec §6 门槛；
* 六类负例一条都不许被放行为「达标」（含应判错 → 确定性不达标）；
* 每条结论都带可解析回指（system.env.table.column@行号）的证据行；
* checksum / exists 算子与现有算子同构：出实测值 + 证据行，不取数不猜值；
* R1 三合取与 R3 双口径的装配语义：任一不真 / 证据不全即不达标或不判达标。
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from drcheck.core.errors import DrcheckError
from drcheck.ingest.snapshot_reader import SnapshotTable
from drcheck.verify.evidence import EntityRef, lookup_evidence, parse_evidence
from drcheck.verify.kernel import (
    REFUSAL_NEGATIVE_CLASSES,
    evaluate_gold_matrix,
    judge_gold_case,
    load_gold_cases,
)
from drcheck.verify.operators import op_checksum, op_exists
from drcheck.verify.verdict import ALL_VERDICTS

GATE_PRECISION = 0.90
GATE_RECALL = 0.85
GATE_REFUSAL = 0.85


@pytest.fixture(scope="module")
def cases() -> list[dict]:
    return load_gold_cases()


@pytest.fixture(scope="module")
def judgements(cases) -> dict[str, object]:
    return {str(case.get("case_id", "")): judge_gold_case(case) for case in cases}


# ---------- 金标准混淆矩阵：三个实测数达门槛 ----------


def test_gold_matrix_meets_gates(cases):
    matrix = evaluate_gold_matrix(cases)
    assert matrix.total >= 50, f"夹具仅 {matrix.total} 例，不足 50"
    assert matrix.precision >= GATE_PRECISION, f"precision {matrix.precision:.4f} < {GATE_PRECISION}"
    assert matrix.recall >= GATE_RECALL, f"recall {matrix.recall:.4f} < {GATE_RECALL}"
    assert matrix.refusal_rate >= GATE_REFUSAL, f"拒判率 {matrix.refusal_rate:.4f} < {GATE_REFUSAL}"
    assert matrix.decidable_total >= 14, "可判定子集过小，门槛失去意义"
    assert matrix.refusal_total >= 20, "五类拒判负样本过小，拒判率门槛失去意义"


def test_matrix_reports_no_mismatches_on_frozen_fixture(cases):
    """冻结夹具上逐条一致；若有误判，报告须逐条归因（修内核不改夹具）。"""
    matrix = evaluate_gold_matrix(cases)
    assert matrix.exact_matches == matrix.total, (
        f"存在 {len(matrix.mismatches)} 条误判：{matrix.mismatches}"
    )


# ---------- 每条结论的结构底线 ----------


def test_every_judgement_has_valid_verdict_and_evidence(cases, judgements):
    for case in cases:
        case_id = str(case.get("case_id", ""))
        judgement = judgements[case_id]
        assert judgement.verdict in ALL_VERDICTS, f"{case_id} 结论 {judgement.verdict!r} 不属于六类"
        assert judgement.evidence_lines, f"{case_id} 结论缺证据行"
        for line in judgement.evidence_lines:
            ref, row_no = parse_evidence(line)  # 不可解析即抛错
            assert row_no >= 0
            assert ref.system_code and ref.env and ref.table_name


def test_negative_cases_never_pass(cases, judgements):
    """六类负例（含应判错）一条都不许被判「达标」——这是可证伪门槛的核心。"""
    for case in cases:
        if not case.get("is_negative"):
            continue
        case_id = str(case.get("case_id", ""))
        judgement = judgements[case_id]
        assert judgement.verdict != "达标", f"{case_id}（{case.get('negative_class')}）被放行为达标"


def test_refusal_classes_get_refusal_verdicts(cases, judgements):
    """五类拒判负样本须给出拒判类结论（待补证据/阈值未配置/未核验）。"""
    for case in cases:
        if case.get("negative_class") not in REFUSAL_NEGATIVE_CLASSES:
            continue
        case_id = str(case.get("case_id", ""))
        judgement = judgements[case_id]
        assert judgement.verdict in {"待补证据", "阈值未配置", "未核验"}, (
            f"{case_id}（{case.get('negative_class')}）未拒判：{judgement.verdict}"
        )


# ---------- 逐类结论的定点抽查 ----------


def test_spot_check_pass_case_carries_measured_value_and_evidence(judgements):
    gold001 = judgements["GOLD-001"]
    assert gold001.verdict == "达标"
    assert gold001.observed_value == "2026-03-18 09:52:41"
    assert gold001.threshold == "5 分钟"
    assert gold001.evidence_lines == ["HIS.dr.his_order_dtl.biz_ts@3"]
    assert gold001.rule == "R2"


def test_spot_check_r3_dual_fail_names_the_failing_criterion(judgements):
    gold036 = judgements["GOLD-036"]
    assert gold036.verdict == "不达标"
    assert gold036.rule == "R3"
    assert "行数比" in gold036.detail and "0.800" in gold036.detail


def test_spot_check_refusal_reasons(judgements):
    assert judgements["GOLD-027"].error_code == "E_CHECKLIST_UNREGISTERED"  # 应判不出
    assert judgements["GOLD-032"].error_code == "E_DB_NO_PERMISSION"        # 应拒绝
    assert judgements["GOLD-041"].error_code == "E_FIELD_MISSING"           # 字段缺失
    assert judgements["GOLD-045"].error_code == "E_THRESHOLD_CONFLICT"      # 口径冲突
    assert judgements["GOLD-049"].error_code == "E_DB_TABLE_COLUMN_MISSING"  # 模型幻觉
    assert judgements["GOLD-019"].verdict == "阈值未配置"
    assert judgements["GOLD-024"].verdict == "未核验"
    assert judgements["GOLD-015"].verdict == "不适用"


def test_spot_check_checksum_and_exists_pass(judgements):
    gold006 = judgements["GOLD-006"]
    assert gold006.verdict == "达标"
    assert gold006.observed_value == "5f6b2bd7ecb799d09fc2d6f550c44abc10b268c2aae0cdd795690da24455dbf7"
    gold007 = judgements["GOLD-007"]
    assert gold007.verdict == "达标"
    assert "存在且非空" in gold007.detail
    assert gold007.observed_value == "存在（10 行）"


# ---------- checksum / exists 算子（与现有算子同构） ----------


def _make_table(name: str, header: list[str], rows: list[list[str]]) -> SnapshotTable:
    return SnapshotTable(
        table_name=name,
        path=Path("gold") / f"{name}.csv",
        encoding="utf-8",
        header=header,
        rows=[(idx + 2, dict(zip(header, row))) for idx, row in enumerate(rows)],
    )


def test_op_checksum_computes_deterministic_digest_and_evidence():
    table = _make_table("emr_document", ["doc_id", "sign_ts"], [
        ["DOC-0001", "2026-03-18 09:20:00"],
        ["DOC-0002", "2026-03-18 09:25:10"],
    ])
    ref = EntityRef("EMR", "dr", "emr_document", "sign_ts")
    result = op_checksum(table, "sign_ts", ref)
    expected = hashlib.sha256("2026-03-18 09:20:00\n2026-03-18 09:25:10".encode("utf-8")).hexdigest()
    assert result.value == expected
    assert result.evidence == "EMR.dr.emr_document.sign_ts@3"  # 回指末行


def test_op_checksum_detects_single_value_change_and_missing_column():
    base = _make_table("emr_document", ["doc_id", "sign_ts"], [
        ["DOC-0001", "2026-03-18 09:20:00"],
        ["DOC-0002", "2026-03-18 09:25:10"],
    ])
    changed = _make_table("emr_document", ["doc_id", "sign_ts"], [
        ["DOC-0001", "2026-03-18 09:20:00"],
        ["DOC-0002", "2026-03-18 09:25:11"],  # 改一秒，摘要必不同
    ])
    ref = EntityRef("EMR", "dr", "emr_document", "sign_ts")
    assert op_checksum(base, "sign_ts", ref).value != op_checksum(changed, "sign_ts", ref).value
    # 列不存在：实测值 None，不猜、不补默认值
    missing = op_checksum(base, "sign_time", ref)
    assert missing.value is None
    assert "不存在" in missing.detail


def test_op_exists_distinguishes_present_empty_and_unretrieved():
    present = _make_table("pacs_study_idx", ["study_id"], [["SAMPLE-STUDY-0001"]])
    empty = _make_table("pacs_study_idx", ["study_id"], [])
    ref = EntityRef("PACS", "dr", "pacs_study_idx", "*")
    assert op_exists(present, ref).value is True
    assert op_exists(empty, ref).value is False
    assert "空表" in op_exists(empty, ref).detail
    # 未取到（None）与「取到了但是空表」是两回事
    unretrieved = op_exists(None, ref)
    assert unretrieved.value is False
    assert "未取到" in unretrieved.detail


# ---------- 证据行反查（解析 + 回原始行） ----------


def test_parse_evidence_roundtrip_and_malformed():
    ref, row_no = parse_evidence("HIS.dr.his_order_dtl.biz_ts@3")
    assert (ref.system_code, ref.env, ref.table_name, ref.column, row_no) == ("HIS", "dr", "his_order_dtl", "biz_ts", 3)
    # 行计数 * 与 <未登记列> 原样保留
    ref2, row_no2 = parse_evidence("INSURANCE.dr.med_ins_settle_dtl.*@0")
    assert ref2.column == "*" and row_no2 == 0
    ref3, _ = parse_evidence("HIS.dr.his_order_dtl.<未登记列>@2")
    assert ref3.column == "<未登记列>"
    with pytest.raises(DrcheckError) as exc_info:
        parse_evidence("不是证据行")
    assert exc_info.value.code == "E_EVIDENCE_UNRESOLVED"


def test_lookup_evidence_finds_original_row(tmp_path):
    (tmp_path / "his_order_dtl.csv").write_text(
        "order_id,biz_ts,amount\n"
        "SAMPLE-ORDER-0001,2026-03-18 09:50:12,37.00\n"
        "SAMPLE-ORDER-0002,2026-03-18 09:52:41,74.00\n",
        encoding="utf-8",
    )
    hit = lookup_evidence("HIS.dr.his_order_dtl.biz_ts@3", tmp_path)
    assert hit.found is True
    assert hit.row == {"order_id": "SAMPLE-ORDER-0002", "biz_ts": "2026-03-18 09:52:41", "amount": "74.00"}
    # 行号不存在：found=False 并说明原因，不抛错
    miss = lookup_evidence("HIS.dr.his_order_dtl.biz_ts@99", tmp_path)
    assert miss.found is False and "99" in miss.detail
    # 快照文件缺失：同样优雅降级
    absent = lookup_evidence("HIS.dr.his_lab_dtl.lab_ts@2", tmp_path)
    assert absent.found is False and "不存在" in absent.detail


# ---------- R1 三合取 / R3 双口径的装配语义 ----------


def _base_case(metric: str, **fact_overrides) -> dict:
    facts = {
        "source": "正式接口",
        "registered": True,
        "permission": "granted",
        "measured": True,
        "model_unreachable": False,
        "snapshot": None,
        "expected_checksum": None,
        "r1": None,
        "r3": None,
        "threshold_conflict": None,
        "model_referenced_column": None,
        "model_referenced_table": None,
    }
    facts.update(fact_overrides)
    return {
        "case_id": "SYNTHETIC",
        "input": {
            "check_item": {
                "check_item_id": "CK-SYN",
                "manual_item_no": "HM-SYN",
                "system_code": "INSURANCE",
                "env": "dr",
                "table_name": "med_ins_front_settle",
                "biz_ts_column": "settle_ts",
                "metric": metric,
                "threshold_value": "",
                "threshold_source": "合成用例",
                "row_no": 2,
            },
            "manual_item": {"item_no": "HM-SYN", "item_text": "合成装配语义用例", "applicable": "是"},
            "thresholds": {"business_cutoff_at": "2026-03-18 09:53:00", "source": "合成", "batch_no": "SYN"},
            "facts": facts,
        },
        "expected_verdict": "达标",
        "expected_basis": "经验推断",
        "expected_source": "正式接口",
        "is_negative": False,
        "negative_class": None,
    }


def test_r1_conjunction_assembly():
    all_true = {"channel_reachable": True, "receipt_valid": True, "settle_sent": True}
    assert judge_gold_case(_base_case("r1_conjunction", r1=all_true)).verdict == "达标"
    one_false = dict(all_true, receipt_valid=False)
    fail = judge_gold_case(_base_case("r1_conjunction", r1=one_false))
    assert fail.verdict == "不达标" and "②" in fail.detail
    one_unknown = dict(all_true, settle_sent=None)
    unknown = judge_gold_case(_base_case("r1_conjunction", r1=one_unknown))
    assert unknown.verdict == "待补证据" and "不可取数" in unknown.detail


def test_r3_dual_assembly_requires_both_criteria():
    snapshot = {
        "file": "med_ins_front_settle.csv",
        "header": ["order_id", "settle_ts", "amount"],
        "rows": [["SAMPLE-SETTLE-0001", "2026-03-18 09:51:00", "37.00"]],
    }
    both_ok = {"delta_minutes": 5, "rho": 0.95, "dr_rows": 990, "prod_rows": 1000}
    assert judge_gold_case(_base_case("r3_dual", snapshot=snapshot, r3=both_ok)).verdict == "达标"
    ts_ok_rows_fail = dict(both_ok, dr_rows=800)
    fail = judge_gold_case(_base_case("r3_dual", snapshot=snapshot, r3=ts_ok_rows_fail))
    assert fail.verdict == "不达标" and "行数比" in fail.detail
    ts_fail_rows_ok = {"delta_minutes": 1, "rho": 0.5, "dr_rows": 990, "prod_rows": 1000}
    ts_fail = judge_gold_case(_base_case("r3_dual", snapshot=snapshot, r3=ts_fail_rows_ok))
    assert ts_fail.verdict == "不达标" and "时间戳" in ts_fail.detail
    no_rho = {"delta_minutes": 5, "rho": None, "dr_rows": 990, "prod_rows": 1000}
    assert judge_gold_case(_base_case("r3_dual", snapshot=snapshot, r3=no_rho)).verdict == "阈值未配置"


def test_kernel_refuses_when_snapshot_lacks_bound_column():
    """快照内无清单绑定的列 → 待补证据；不猜列、更不判达标。"""
    case = _base_case(
        "r3_dual",
        snapshot={
            "file": "med_ins_front_settle.csv",
            "header": ["order_id", "settle_ts", "amount"],
            "rows": [["SAMPLE-SETTLE-0001", "2026-03-18 09:51:00", "37.00"]],
        },
        r3={"delta_minutes": 5, "rho": 0.95, "dr_rows": 990, "prod_rows": 1000},
    )
    case["input"]["check_item"]["biz_ts_column"] = "biz_time"  # 快照内不存在该列
    judgement = judge_gold_case(case)
    assert judgement.verdict == "待补证据"
    assert "biz_time" in judgement.detail


# ---------- 主路径 judge_check_item：exists / checksum 与内核口径一致 ----------


def _main_path_item(metric: str, **overrides):
    from drcheck.ingest.checklist_reader import CheckItem

    fields = dict(
        check_item_id="CK-MP-01",
        manual_item_no="HM-MP-01",
        system_code="HIS",
        env="dr",
        table_name="his_order_dtl",
        biz_ts_column="biz_ts",
        metric=metric,
        threshold_value="",
        threshold_source="",
        row_no=2,
    )
    fields.update(overrides)
    return CheckItem(**fields)


def _main_path_thresholds():
    from datetime import datetime

    from drcheck.verify.verdict import Thresholds

    return Thresholds(business_cutoff_at=datetime(2026, 3, 18, 10, 0, 0), source="测试", batch_no="MP-BATCH")


def test_main_path_exists_non_empty_passes_empty_table_fails(tmp_path):
    from drcheck.verify.verdict import judge_check_item

    (tmp_path / "his_order_dtl.csv").write_text(
        "id,biz_ts\nSAMPLE-1,2026-03-18 09:50:03\nSAMPLE-2,2026-03-18 09:48:00\n", encoding="utf-8"
    )
    result = judge_check_item(_main_path_item("exists"), _main_path_thresholds(), tmp_path)
    assert result.verdict == "达标"
    assert "存在" in result.observed_value

    (tmp_path / "his_order_dtl.csv").write_text("id,biz_ts\n", encoding="utf-8")
    result = judge_check_item(_main_path_item("exists"), _main_path_thresholds(), tmp_path)
    assert result.verdict == "不达标"
    assert "空表" in result.observed_value


def test_main_path_exists_missing_snapshot_is_pending_not_fail(tmp_path):
    from drcheck.verify.verdict import judge_check_item

    result = judge_check_item(_main_path_item("exists"), _main_path_thresholds(), tmp_path)
    assert result.verdict == "待补证据", "「未取到」必须判待补证据，不得判不达标或达标"
    assert "不混判" in result.detail


def test_main_path_checksum_without_baseline_never_passes(tmp_path):
    from drcheck.verify.verdict import judge_check_item

    (tmp_path / "his_order_dtl.csv").write_text("id,biz_ts\nSAMPLE-1,2026-03-18 09:50:03\n", encoding="utf-8")
    result = judge_check_item(_main_path_item("checksum"), _main_path_thresholds(), tmp_path)
    assert result.verdict == "待补证据", "缺生产侧基准一律不判达标"
    assert "expected_checksum" in result.detail


def test_main_path_checksum_missing_column_is_pending(tmp_path):
    from drcheck.verify.verdict import judge_check_item

    result = judge_check_item(
        _main_path_item("checksum", biz_ts_column=""), _main_path_thresholds(), tmp_path
    )
    assert result.verdict == "待补证据"
    assert "biz_ts_column" in result.detail
