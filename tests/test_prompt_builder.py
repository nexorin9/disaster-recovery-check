# -*- coding: utf-8 -*-
"""提示词装配测试（id 27）：四部分装配完整性、落盘只含摘要与哈希（断言无全文）、
凭据掩码、阈值摘要渲染、可见范围注入、消息列表形态。"""

from __future__ import annotations

import json
from datetime import datetime

from drcheck.exec.prompt_builder import (
    COMPLETION_MARKER,
    DEFAULT_FETCH_CONSTRAINTS,
    ChecklistEntryView,
    PromptBundle,
    build_prompt,
    render_threshold_summary,
)
from drcheck.ingest.checklist_reader import CheckItem
from drcheck.ingest.manual_reader import ManualItem
from drcheck.verify.verdict import Thresholds


def _manual_item(**overrides) -> ManualItem:
    base = dict(
        item_no="HM-01",
        item_text="确认备用库订单表数据已切换且足够新",
        metric="max_ts",
        threshold_source="院内演练方案 §4",
        applicable="是",
        row_no=2,
    )
    base.update(overrides)
    return ManualItem(**base)


def _check_item(**overrides) -> CheckItem:
    base = dict(
        check_item_id="CK-01",
        manual_item_no="HM-01",
        system_code="HIS",
        env="dr",
        table_name="his_orders",
        biz_ts_column="biz_ts",
        metric="max_ts",
        threshold_value="5",
        threshold_source="院内演练方案 §4",
        row_no=2,
    )
    base.update(overrides)
    return CheckItem(**base)


def _thresholds() -> Thresholds:
    return Thresholds(
        business_cutoff_at=datetime(2026, 11, 24, 18, 0, 0),
        source="院内演练方案",
        batch_no="B-2026Q4",
        probe_timeout_s=30.0,
        probe_retry=3,
        global_defaults={"row_count": 100.0},
    )


# ---- 装配完整性：手册条目 + 清单条目 + 阈值摘要 + 取数方向约束 ----

def test_bundle_contains_all_four_parts():
    bundle = build_prompt(
        _manual_item(),
        [_check_item()],
        thresholds=_thresholds(),
        visible_scope=("his_orders",),
    )
    full = bundle.full_text
    assert "HM-01" in full                      # 手册条目号
    assert "确认备用库订单表数据已切换且足够新" in full  # 手册条目文本
    assert "CK-01" in full and "his_orders" in full  # 清单条目
    assert "业务截止时间：2026-11-24 18:00:00" in full  # 阈值摘要
    assert "取数方向约束" in full and DEFAULT_FETCH_CONSTRAINTS[0] in full  # 约束
    assert "his_orders" in bundle.system_text   # 可见范围
    assert isinstance(bundle, PromptBundle)     # 单一提示词对象（dataclass）


def test_messages_shape_for_gateway():
    bundle = build_prompt(_manual_item(), [_check_item()], thresholds=_thresholds())
    messages = bundle.messages()
    assert [m["role"] for m in messages] == ["system", "user"]
    assert messages[0]["content"] == bundle.system_text
    assert messages[1]["content"] == bundle.user_text


def test_empty_checklist_is_marked_not_dropped():
    """清单未登记时不静默丢弃：提示词明示判待补证据。"""
    bundle = build_prompt(_manual_item(), [], thresholds=_thresholds())
    assert "待补证据" in bundle.user_text
    assert bundle.checklist_entries == []


def test_completion_marker_in_constraints_text():
    assert COMPLETION_MARKER == "data_fetch_complete"


# ---- 落盘接口：只落摘要与哈希，断言无全文 ----

def test_summary_and_hash_has_no_full_text():
    bundle = build_prompt(
        _manual_item(),
        [_check_item()],
        thresholds=_thresholds(),
        visible_scope=("his_orders",),
    )
    digest = bundle.summary_and_hash()
    payload = json.dumps(digest.to_dict(), ensure_ascii=False)
    # 全文特征串一律不得出现在落盘载荷里
    assert "确认备用库订单表数据已切换且足够新" not in payload
    assert bundle.system_text not in payload
    assert bundle.user_text not in payload
    assert digest.prompt_sha256  # 有哈希
    assert digest.prompt_summary  # 有摘要
    import hashlib
    assert digest.prompt_sha256 == hashlib.sha256(bundle.full_text.encode("utf-8")).hexdigest()


def test_summary_is_scrubbed_of_opaque_tokens():
    """摘要经 scrub_prompt_summary 清洗：不透明长串（疑似凭据）掩码为 ***。"""
    bundle = build_prompt(
        _manual_item(item_text="含口令 password=TopSecret 的条目"),
        [_check_item()],
        thresholds=_thresholds(),
    )
    digest = bundle.summary_and_hash()
    assert "TopSecret" not in digest.prompt_summary


# ---- 凭据不入提示词 ----

def test_dsn_credential_masked_in_full_text():
    bundle = build_prompt(
        _manual_item(threshold_source="postgresql://user:s3cret@db.internal/dr 方案"),
        [_check_item(threshold_source="见 postgresql://user:s3cret@db.internal/dr")],
        thresholds=_thresholds(),
    )
    assert "s3cret" not in bundle.full_text  # DSN 口令段被掩码
    assert "user:***@db.internal/dr" in bundle.full_text


# ---- 阈值摘要渲染 ----

def test_render_threshold_summary_none_is_empty():
    assert render_threshold_summary(None) == ""


def test_render_threshold_summary_includes_defaults():
    text = render_threshold_summary(_thresholds())
    assert "row_count=100" in text
    assert "预检重试：3 次" in text


# ---- 可见范围 ----

def test_visible_scope_normalized_lowercase():
    bundle = build_prompt(_manual_item(), [], visible_scope=("HIS_Orders", " dr_patients "))
    assert bundle.visible_scope == ("his_orders", "dr_patients")


def test_no_visible_scope_says_so():
    bundle = build_prompt(_manual_item(), [_check_item()])
    assert "未注入可见范围" in bundle.system_text


def test_checklist_entry_view_conversion():
    """CheckItem 鸭子类型自动转视图；字段对齐。"""
    bundle = build_prompt(_manual_item(), [_check_item()])
    entry = bundle.checklist_entries[0]
    assert isinstance(entry, ChecklistEntryView)
    assert entry.check_item_id == "CK-01"
    assert entry.row_no == 2