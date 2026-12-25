# -*- coding: utf-8 -*-
"""金标准夹具 schema 与防篡改校验。

锁住夹具的可评测性底线：
* 每条用例七字段齐全（六字段 + negative_class），case_id 唯一；
* expected_verdict 属于六类结论；is_negative 为布尔且与 negative_class 一致；
* 总例数 ≥ 50、负样本占比 ≥ 50%、六类负例各 ≥ 3 条；
* expected_basis / expected_source 只取规定取值；
* cases.jsonl 的 sha256 与 README 冻结记录一致（防夹具被事后篡改）。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from pathlib import Path

import pytest

from drcheck.verify.verdict import ALL_VERDICTS

GOLD_DIR = Path(__file__).resolve().parent
CASES_PATH = GOLD_DIR / "cases.jsonl"
README_PATH = GOLD_DIR / "README.md"

REQUIRED_FIELDS = (
    "case_id",
    "input",
    "expected_verdict",
    "expected_basis",
    "expected_source",
    "is_negative",
    "negative_class",
)

SIX_NEGATIVE_CLASSES = ("应判不出", "应拒绝", "应判错", "字段缺失", "口径冲突", "模型幻觉")

ALLOWED_BASIS = (
    "国家医疗保障局令第 2 号第二十四条（医保系统有效对接）",
    "国务院令第 735 号第十六条（数据传送及时）",
    "国卫医发〔2018〕8 号十八项信息安全管理制度十八、（二）4 与 （二）7",
    "经验推断",
)

ALLOWED_SOURCES = ("文件投递快照", "只读 SQL", "正式接口")

FACT_KEYS = (
    "source",
    "registered",
    "permission",
    "measured",
    "model_unreachable",
    "snapshot",
    "expected_checksum",
    "r1",
    "r3",
    "threshold_conflict",
    "model_referenced_column",
    "model_referenced_table",
)


@pytest.fixture(scope="module")
def cases() -> list[dict]:
    """逐行读入金标准夹具（JSON Lines，UTF-8）。"""
    lines = CASES_PATH.read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def test_every_case_has_required_fields(cases):
    for case in cases:
        for field_name in REQUIRED_FIELDS:
            assert field_name in case, f"{case.get('case_id', '?')} 缺字段 {field_name}"


def test_case_ids_unique_and_nonempty(cases):
    ids = [case["case_id"] for case in cases]
    assert all(isinstance(i, str) and i.strip() for i in ids), "case_id 不得为空"
    assert len(set(ids)) == len(ids), "case_id 不得重复"


def test_expected_verdict_in_six_classes(cases):
    for case in cases:
        assert case["expected_verdict"] in ALL_VERDICTS, (
            f"{case['case_id']} 的 expected_verdict {case['expected_verdict']!r} 不属于六类结论"
        )


def test_is_negative_boolean_and_class_consistent(cases):
    for case in cases:
        assert isinstance(case["is_negative"], bool), f"{case['case_id']} 的 is_negative 必须为布尔"
        if case["is_negative"]:
            assert case["negative_class"] in SIX_NEGATIVE_CLASSES, (
                f"{case['case_id']} 负样本的 negative_class {case['negative_class']!r} 不在六类之内"
            )
        else:
            assert case["negative_class"] is None, f"{case['case_id']} 正样本的 negative_class 应为 null"


def test_total_at_least_50(cases):
    assert len(cases) >= 50, f"夹具总例数 {len(cases)} < 50"


def test_negative_ratio_at_least_half(cases):
    negatives = [case for case in cases if case["is_negative"]]
    ratio = len(negatives) / len(cases)
    assert len(negatives) >= 26, f"负样本 {len(negatives)} 条 < 26"
    assert ratio >= 0.50, f"负样本占比 {ratio:.2%} < 50%"


def test_each_negative_class_at_least_3(cases):
    counter = Counter(case["negative_class"] for case in cases if case["is_negative"])
    for class_name in SIX_NEGATIVE_CLASSES:
        assert counter.get(class_name, 0) >= 3, f"负例「{class_name}」仅 {counter.get(class_name, 0)} 条 < 3"


def test_basis_and_source_take_allowed_values(cases):
    for case in cases:
        assert case["expected_basis"] in ALLOWED_BASIS, (
            f"{case['case_id']} 的 expected_basis {case['expected_basis']!r} 不在允许取值内"
        )
        assert case["expected_source"] in ALLOWED_SOURCES, (
            f"{case['case_id']} 的 expected_source {case['expected_source']!r} 不在允许取值内"
        )


def test_input_structural_keys(cases):
    """input 须带手册条目 / 阈值 / 事实三块；facts 键齐全（判定内核金标准入口依赖此结构）。"""
    for case in cases:
        payload = case["input"]
        assert isinstance(payload, dict), f"{case['case_id']} 的 input 必须为对象"
        assert isinstance(payload.get("manual_item"), dict), f"{case['case_id']} 缺 manual_item"
        assert isinstance(payload.get("thresholds"), dict), f"{case['case_id']} 缺 thresholds"
        facts = payload.get("facts")
        assert isinstance(facts, dict), f"{case['case_id']} 缺 facts"
        for key in FACT_KEYS:
            assert key in facts, f"{case['case_id']} 的 facts 缺键 {key}"
        check_item = payload.get("check_item")
        assert check_item is None or isinstance(check_item, dict), (
            f"{case['case_id']} 的 check_item 须为对象或 null"
        )


def test_snapshot_rows_consistent_with_header(cases):
    """快照事实若给出，rows 每行长度不得超过 header（防手写夹具笔误）。"""
    for case in cases:
        snapshot = case["input"]["facts"].get("snapshot")
        if not snapshot:
            continue
        header = snapshot["header"]
        assert header, f"{case['case_id']} 快照缺表头"
        for row in snapshot["rows"]:
            assert len(row) <= len(header), f"{case['case_id']} 快照行宽超过表头：{row}"


def test_sha256_matches_readme_record(cases):
    """cases.jsonl 的 sha256 必须与 README 冻结记录一致（防事后篡改）。"""
    digest = hashlib.sha256(CASES_PATH.read_bytes()).hexdigest()
    readme = README_PATH.read_text(encoding="utf-8")
    match = re.search(r"SHA256\(tests/gold/cases\.jsonl\)\s*=\s*`?([0-9a-f]{64})`?", readme)
    assert match, "README 未记录 SHA256(tests/gold/cases.jsonl) 校验值"
    assert match.group(1) == digest, (
        f"夹具 sha256 与 README 记录不一致：文件 {digest} vs README {match.group(1)}（若经第三人裁定修正夹具，须同步更新 README 并留痕）"
    )