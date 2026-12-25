# -*- coding: utf-8 -*-
"""基线对比与误判清单测试（id 22）：五态各一例 + 基线缺失 + 退步项只报警
不改其他项结论（报警清单只含退步项、注入回调只被退步项调用）+ 误判清单
（当前金标准夹具 0 条误判如实落盘、跨轮追加比较、聚合结构可还原）。

Store 只读引用：本测试断言对比前后核查项结论不变（compare 不写库）。
"""

from __future__ import annotations

import pytest

from drcheck.state.store import Store
from drcheck.verify.baseline import (
    TREND_FLAT,
    TREND_GONE,
    TREND_IMPROVED,
    TREND_NEW,
    TREND_NO_BASELINE,
    TREND_REGRESSED,
    FalseJudgmentLog,
    FalseJudgmentRound,
    compare_values,
    compare_with_previous,
)
from drcheck.verify.kernel import evaluate_gold_matrix, load_gold_cases
from drcheck.verify.verdict import VERDICT_PASS

PREV = "B-PREV"
CURR = "B-CURR"


def _seed(store: Store, batch_no: str, items: dict[str, dict], measurements: dict[str, str]) -> None:
    """灌入批次：items = {cid: {metric, verdict?}}；measurements = {cid: observed_value}。"""
    store.create_batch(batch_no, owner="演练负责人")
    for cid, spec in items.items():
        store.add_check_item(
            batch_no, cid,
            manual_item_no=spec.get("manual_item_no", "HM-01"),
            system_code="HIS", env="dr", table_name=f"t_{cid}",
            biz_ts_column="biz_ts", metric=spec.get("metric", "row_count"),
            threshold_value="100", row_no=2,
            verdict=spec.get("verdict", ""),
        )
        value = measurements.get(cid)
        if value is not None:
            store.add_measurement(batch_no, cid, observed_value=value, source=f"HIS.dr.t_{cid}.biz_ts")


@pytest.fixture
def two_batches(tmp_path):
    """上一批次 + 本批次：五态各覆盖一个核查项。"""
    store = Store(tmp_path / "state.db")
    # 上一批次：CK-01/02/03 有实测值，CK-05 有实测值但本批次消失，CK-06 无实测值
    _seed(
        store, PREV,
        {
            "CK-01": {"metric": "row_count", "verdict": VERDICT_PASS},
            "CK-02": {"metric": "row_count", "verdict": VERDICT_PASS},
            "CK-03": {"metric": "row_count", "verdict": VERDICT_PASS},
            "CK-05": {"metric": "row_count", "verdict": VERDICT_PASS},
            "CK-06": {"metric": "row_count", "verdict": VERDICT_PASS},
        },
        {
            "CK-01": "100",
            "CK-02": "100",
            "CK-03": "100",
            "CK-05": "80",
            # CK-06 故意不给实测值（上一轮未取到数 → 基线缺失）
        },
    )
    # 本批次：CK-04 新增；CK-05 消失；CK-06 有实测值但上一轮无基线
    _seed(
        store, CURR,
        {
            "CK-01": {"metric": "row_count", "verdict": VERDICT_PASS},
            "CK-02": {"metric": "row_count", "verdict": VERDICT_PASS},
            "CK-03": {"metric": "row_count", "verdict": VERDICT_PASS},
            "CK-04": {"metric": "row_count", "verdict": VERDICT_PASS},
            "CK-06": {"metric": "row_count", "verdict": VERDICT_PASS},
        },
        {
            "CK-01": "100",   # 持平
            "CK-02": "120",   # 改善（行数上升）
            "CK-03": "80",    # 退步（行数下降）→ 唯一报警项
            "CK-04": "50",    # 新增（基线缺失）
            "CK-06": "90",    # 基线缺失（上一轮无实测值）
        },
    )
    return store


# ---- 五态各一例 ----

def test_flat(two_batches):
    report = compare_with_previous(two_batches, CURR, PREV)
    row = next(r for r in report.rows if r.check_item_id == "CK-01")
    assert row.trend == TREND_FLAT
    assert row.alarm is None  # 持平不产生工单


def test_improved(two_batches):
    report = compare_with_previous(two_batches, CURR, PREV)
    row = next(r for r in report.rows if r.check_item_id == "CK-02")
    assert row.trend == TREND_IMPROVED
    assert row.alarm is None  # 改善不产生工单


def test_regressed_and_alarm(two_batches):
    report = compare_with_previous(two_batches, CURR, PREV)
    row = next(r for r in report.rows if r.check_item_id == "CK-03")
    assert row.trend == TREND_REGRESSED
    assert row.alarm is not None
    assert row.alarm.prev_value == "100" and row.alarm.curr_value == "80"
    # 幂等键口径：sha256(batch_no:check_item_id)
    import hashlib
    assert row.alarm.idempotency_key == hashlib.sha256(f"{CURR}:CK-03".encode()).hexdigest()


def test_new(two_batches):
    report = compare_with_previous(two_batches, CURR, PREV)
    row = next(r for r in report.rows if r.check_item_id == "CK-04")
    assert row.trend == TREND_NEW  # 新增核查项：基线缺失，不与退步混淆
    assert row.alarm is None


def test_gone(two_batches):
    report = compare_with_previous(two_batches, CURR, PREV)
    row = next(r for r in report.rows if r.check_item_id == "CK-05")
    assert row.trend == TREND_GONE
    assert row.alarm is None


# ---- 基线缺失：首次演练 / 上一轮无实测值 ----

def test_baseline_missing_when_no_measurement(two_batches):
    report = compare_with_previous(two_batches, CURR, PREV)
    row = next(r for r in report.rows if r.check_item_id == "CK-06")
    assert row.trend == TREND_NO_BASELINE
    assert row.alarm is None  # 基线缺失不报警


def test_baseline_missing_first_drill(tmp_path):
    """首次演练（无上一批次）：全部判基线缺失，不与退步混淆。"""
    store = Store(tmp_path / "state.db")
    _seed(store, CURR, {"CK-01": {"metric": "row_count"}}, {"CK-01": "100"})
    report = compare_with_previous(store, CURR, "")  # 上一批次号为空
    assert all(row.trend == TREND_NO_BASELINE for row in report.rows)
    assert report.alarms == []
    # 上一批次号指向不存在的批次同样判基线缺失
    report2 = compare_with_previous(store, CURR, "B-GHOST")
    assert all(row.trend == TREND_NO_BASELINE for row in report2.rows)


# ---- 退步项只报警，不改其他项结论 ----

def test_regressed_only_alarms_and_others_untouched(two_batches):
    report = compare_with_previous(two_batches, CURR, PREV)
    # 报警清单只含退步项
    assert [alarm.check_item_id for alarm in report.alarms] == ["CK-03"]
    # 持平与改善项不产生工单
    assert report.rows_for(TREND_FLAT)[0].alarm is None
    assert report.rows_for(TREND_IMPROVED)[0].alarm is None
    # 对比是只读的：核查项结论一律不变（Store 未被写）
    for cid in ("CK-01", "CK-02", "CK-03", "CK-04", "CK-06"):
        item = two_batches.get_check_item(CURR, cid)
        assert item.verdict == VERDICT_PASS
    # 一键写回：注入回调只被退步项调用
    sent: list[dict] = []
    count = report.write_back_alarms(lambda payload: sent.append(payload))
    assert count == 1
    assert len(sent) == 1 and sent[0]["check_item_id"] == "CK-03"
    # 报警清单导出（csv）只含退步项
    csv_path = report.export_alarms_csv(two_batches.db_path.parent / "alarms.csv")
    text = csv_path.read_text(encoding="utf-8-sig")
    assert "CK-03" in text
    assert "CK-01" not in text and "CK-02" not in text


# ---- compare_values 方向口径 ----

def test_compare_values_max_ts_direction():
    assert compare_values("2026-11-24 10:00:00", "2026-11-24 11:00:00", "max_ts")[0] == TREND_IMPROVED
    assert compare_values("2026-11-24 11:00:00", "2026-11-24 10:00:00", "max_ts")[0] == TREND_REGRESSED
    assert compare_values("2026-11-24 10:00:00", "2026-11-24 10:00:00", "max_ts")[0] == TREND_FLAT


def test_compare_values_checksum_exact():
    assert compare_values("abc123", "abc123", "checksum")[0] == TREND_FLAT
    assert compare_values("abc123", "def456", "checksum")[0] == TREND_REGRESSED


# ---- 误判清单：当前夹具 0 条如实落盘 + 跨轮追加 ----

def test_gold_matrix_current_zero_mismatches(tmp_path):
    """当前金标准夹具误判为 0：报告如实写「本轮误判 0 条」并保留聚合结构。"""
    cases = load_gold_cases()
    matrix = evaluate_gold_matrix(cases)
    assert matrix.mismatches == []  # 夹具现状（主 Agent 若扩充夹具须同步关注本断言）
    log = FalseJudgmentLog.from_mismatches("B-GOLD-0", matrix)
    path = log.save(tmp_path / "reports" / "false-judgment-log.md")
    text = path.read_text(encoding="utf-8")
    assert "本轮误判 0 条" in text
    assert "## 跨轮比较" in text
    assert "B-GOLD-0" in text


def test_false_judgment_append_across_rounds(tmp_path):
    """跨轮追加比较：同轮幂等覆盖、异轮追加；聚合结构可还原。"""
    path = tmp_path / "false-judgment-log.md"
    round_a = FalseJudgmentRound(
        round_id="B-R1",
        generated_at="2026-12-01 10:00:00",
        entries=[],
    )
    log = FalseJudgmentLog()
    log.append_to_file(path, round_a)
    # 第二轮：1 假阳性（归因：模型幻觉）+ 1 假阴性（归因：字段缺失）
    round_b = FalseJudgmentLog.from_mismatches("B-R2", [
        {"case_id": "G-01", "expected": "不达标", "actual": "达标",
         "negative_class": "模型幻觉", "kind": "假阳性", "detail": "幻觉列名未被拦截"},
        {"case_id": "G-02", "expected": "达标", "actual": "待补证据",
         "negative_class": "字段缺失", "kind": "假阴性", "detail": "阈值列缺失"},
    ])
    round_b.append_to_file(path, round_b.rounds[0])
    text = path.read_text(encoding="utf-8")
    assert "B-R1" in text and "B-R2" in text
    assert "本轮误判 2 条" in text
    assert "模型幻觉" in text and "字段缺失" in text
    # 还原：load 解析内嵌 JSON 段，跨轮比较结构完整
    restored = FalseJudgmentLog.load(path)
    assert [r.round_id for r in restored.rounds] == ["B-R1", "B-R2"]
    counts = restored.rounds[1].kind_counts()
    assert counts["假阳性"] == 1 and counts["假阴性"] == 1
    attribution = restored.rounds[1].attribution_counts()
    assert attribution["模型幻觉"]["假阳性"] == 1
    # 同轮幂等覆盖：重复追加 B-R2 不产生第三段
    round_b2 = FalseJudgmentLog.from_mismatches("B-R2", [])
    round_b2.append_to_file(path, round_b2.rounds[0])
    restored2 = FalseJudgmentLog.load(path)
    assert [r.round_id for r in restored2.rounds] == ["B-R1", "B-R2"]
    assert restored2.rounds[1].entries == []  # 覆盖后以最新一轮为准