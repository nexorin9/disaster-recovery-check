# -*- coding: utf-8 -*-
"""输出契约测试（id 23）：五组用例——字段缺失 / 类型错 / 含结论词 /
表列与 SQL 不符 / 连续违规降级；另覆盖围栏 JSON 解析与重写成功路径。"""

from __future__ import annotations

import json

import pytest

from drcheck.exec.output_contract import (
    E_CONCLUSION_LEAK,
    E_FIELD_MISSING,
    E_FIELD_TYPE,
    E_TABLE_COLUMN_MISMATCH,
    E_UNPARSEABLE,
    build_manual_checklist_ticket,
    enforce_with_retry,
    parse_model_json,
    validate_payload,
)


def _payload(**overrides) -> dict:
    """合规六字段基线：tables/columns 与 sql 文本交叉一致，且无结论语义词。"""
    base = {
        "thought": "核对备用库订单表数据新鲜度",
        "sql": "SELECT biz_ts FROM his_orders",
        "tables": ["his_orders"],
        "columns": ["biz_ts"],
        "expected_metric": "max_ts",
        "notes": "仅取数写码，判定交由算子",
    }
    base.update(overrides)
    return base


def _codes(report) -> set[str]:
    return {v.code for v in report.violations}


# ---- 组一：字段缺失 ----

def test_field_missing():
    payload = _payload()
    del payload["tables"]
    report = validate_payload(payload)
    assert report.ok is False
    assert E_FIELD_MISSING in _codes(report)
    missing_fields = {v.field for v in report.violations if v.code == E_FIELD_MISSING}
    assert "tables" in missing_fields


def test_not_a_dict_is_unparseable():
    report = validate_payload("这不是对象")
    assert report.ok is False
    assert E_UNPARSEABLE in _codes(report)


# ---- 组二：类型错 ----

def test_field_type_wrong():
    report = validate_payload(_payload(tables="his_orders"))  # 应为数组
    assert report.ok is False
    assert E_FIELD_TYPE in _codes(report)
    type_fields = {v.field for v in report.violations if v.code == E_FIELD_TYPE}
    assert "tables" in type_fields


def test_array_element_type_wrong():
    report = validate_payload(_payload(columns=[1, 2]))  # 元素应为字符串
    assert report.ok is False
    assert E_FIELD_TYPE in _codes(report)


def test_empty_sql_is_type_violation():
    report = validate_payload(_payload(sql="   "))
    assert report.ok is False
    assert any(v.code == E_FIELD_TYPE and v.field == "sql" for v in report.violations)


# ---- 组三：含结论词（全文扫描，含 notes 自由文本与字段名） ----

def test_conclusion_word_in_notes():
    report = validate_payload(_payload(notes="该项数据已达标"))
    assert report.ok is False
    assert E_CONCLUSION_LEAK in _codes(report)
    # 违规片段不复述结论词原文（防回灌审计/工单）
    for violation in report.violations:
        assert "达标" not in violation.snippet


def test_conclusion_field_name_and_pass_value():
    payload = _payload()
    payload["verdict"] = "pass"  # 越权结论字段 + pass 值
    report = validate_payload(payload)
    assert report.ok is False
    assert E_CONCLUSION_LEAK in _codes(report)


def test_conclusion_word_fail_english():
    report = validate_payload(_payload(notes="the check would fail here"))
    assert report.ok is False
    assert E_CONCLUSION_LEAK in _codes(report)


def test_clean_payload_passes():
    report = validate_payload(_payload())
    assert report.ok is True
    assert report.payload is not None
    assert set(report.payload) == {"thought", "sql", "tables", "columns", "expected_metric", "notes"}


# ---- 组四：表列与 SQL 不符 ----

def test_declared_table_not_in_sql():
    report = validate_payload(_payload(tables=["dr_patients"]))
    assert report.ok is False
    assert E_TABLE_COLUMN_MISMATCH in _codes(report)
    mismatch = [v for v in report.violations if v.code == E_TABLE_COLUMN_MISMATCH and v.field == "tables"]
    assert mismatch and "dr_patients" in mismatch[0].reason


def test_sql_table_not_declared():
    payload = _payload(
        sql="SELECT a FROM t1 UNION ALL SELECT a FROM t2",
        tables=["t1"],
        columns=["a"],
    )
    report = validate_payload(payload)
    assert report.ok is False
    mismatch = [v for v in report.violations if v.code == E_TABLE_COLUMN_MISMATCH and v.field == "tables"]
    assert mismatch and "t2" in mismatch[0].reason


def test_declared_column_not_in_sql():
    report = validate_payload(_payload(columns=["wrong_col"]))
    assert report.ok is False
    assert E_TABLE_COLUMN_MISMATCH in _codes(report)


def test_cte_alias_not_required_in_tables():
    """CTE 名允许出现在 SQL 而不必登记为物理表；CTE 内列别名不算列引用。"""
    report = validate_payload(
        _payload(
            sql="WITH latest AS (SELECT max_ts FROM his_orders) SELECT latest.max_ts FROM latest",
            tables=["his_orders"],
            columns=["max_ts"],
        )
    )
    assert report.ok is True


# ---- 组五：连续违规降级 ----

def test_consecutive_violations_degrade():
    bad = _payload()
    bad["verdict"] = "达标"
    bad_text = json.dumps(bad, ensure_ascii=False)
    rewrite_calls: list[list[str]] = []

    def rewrite(violations, attempt):
        rewrite_calls.append([v.code for v in violations])
        return bad_text  # 重写后仍违规

    outcome = enforce_with_retry(bad_text, rewrite_fn=rewrite, max_rewrites=2, check_item_id="CI-9")
    assert outcome.status == "degraded"
    assert outcome.degraded is True
    assert outcome.payload is None  # 绝不放行结论字段
    assert outcome.attempts == 3  # 初始 1 轮 + 重写 ≤2 轮
    assert len(outcome.violation_history) == 3
    assert len(rewrite_calls) == 2  # 每次重写都携带了违规原因
    assert all(E_CONCLUSION_LEAK in codes for codes in rewrite_calls)
    assert outcome.ticket is not None
    assert outcome.ticket["check_item_id"] == "CI-9"
    assert outcome.ticket["conclusion"] is None  # 降级工单不含结论


def test_rewrite_success_path():
    bad = _payload()
    del bad["notes"]
    bad_text = json.dumps(bad, ensure_ascii=False)
    good_text = json.dumps(_payload(), ensure_ascii=False)
    seen_attempts: list[int] = []

    def rewrite(violations, attempt):
        seen_attempts.append(attempt)
        return good_text

    outcome = enforce_with_retry(bad_text, rewrite_fn=rewrite, max_rewrites=2)
    assert outcome.status == "ok"
    assert outcome.payload is not None
    assert outcome.attempts == 2
    assert seen_attempts == [0]


def test_no_rewrite_fn_degrades_directly():
    bad_text = json.dumps({"thought": "x"}, ensure_ascii=False)
    outcome = enforce_with_retry(bad_text, rewrite_fn=None)
    assert outcome.status == "degraded"
    assert outcome.attempts == 1
    assert outcome.ticket == build_manual_checklist_ticket(outcome.violations, "")


# ---- 围栏 JSON 解析 ----

def test_parse_fenced_json():
    text = "```json\n" + json.dumps(_payload(), ensure_ascii=False) + "\n```"
    parsed = parse_model_json(text)
    assert isinstance(parsed, dict)
    assert parsed["sql"] == "SELECT biz_ts FROM his_orders"


def test_parse_bad_json_returns_none():
    assert parse_model_json("不是 JSON") is None
