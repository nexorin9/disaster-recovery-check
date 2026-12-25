# -*- coding: utf-8 -*-
"""步骤账测试（id 28）：断言步骤账全文不含凭据明文（塞入含口令的入参后
导出/序列化检查）；重放结果与原批次逐项一致（一致率 100% 逐步比对）。"""

from __future__ import annotations

import csv
import json

import pytest

from drcheck.exec.step_ledger import (
    STEP_FIELDS,
    LedgerStep,
    StepLedger,
    mask_param_value,
    mask_secret,
    scrub_prompt_summary,
)

SECRETS = ("P@ssw0rd-LEAK", "s3cr3t", "TopSecretPromptToken", "abc123XYZ")


# ---- 字段契约：六项留痕 + 步骤序号 + 核查项 id + 时刻 ----

def test_step_fields_cover_six_traces():
    for name in (
        "sql_text",       # SQL 原文
        "params",         # 入参（脱敏）
        "first_row",      # 结果首行
        "elapsed_ms",     # 耗时
        "operator",       # 操作者
        "evidence_lines", # 证据行
        "step_no",        # 步骤序号
        "check_item_id",  # 关联核查项 id
        "recorded_at",    # 时刻
    ):
        assert name in STEP_FIELDS


# ---- 凭据不入账：mask_secret 工具 ----

def test_mask_secret_covers_password_dsn_token():
    raw = "password=Sup3rSecret! dsn=postgresql://usr:s3cr3t@dbhost:5432/dr token=abc123XYZ"
    masked = mask_secret(raw)
    for secret in ("Sup3rSecret", "s3cr3t", "abc123XYZ"):
        assert secret not in masked
    assert "***" in masked


def test_mask_secret_keeps_plain_text():
    assert mask_secret("SELECT biz_ts FROM his_orders") == "SELECT biz_ts FROM his_orders"


def test_mask_param_value():
    assert mask_param_value("password", "whatever") == "***"
    assert mask_param_value("connection_dsn", "postgresql://a:b@h/db") == "***"
    assert mask_param_value("table", "his_orders") == "his_orders"
    # 非凭据参数名但值里嵌着 DSN 口令 → 值内掩码
    masked = mask_param_value("note", "connect postgresql://usr:s3cr3t@h/db")
    assert "s3cr3t" not in masked
    assert "***" in masked


def test_scrub_prompt_summary_removes_opaque_tokens():
    summary = scrub_prompt_summary("请使用口令 TopSecretPromptToken 连接备库查询")
    assert "TopSecretPromptToken" not in summary
    assert "***" in summary


# ---- 步骤账全文不含凭据明文：入参/提示词塞口令后序列化与导出检查 ----

def _fill_ledger() -> StepLedger:
    ledger = StepLedger(batch_no="BATCH-DEMO", env="dr")
    ledger.record(
        check_item_id="CI-001",
        sql_text="SELECT biz_ts FROM his_orders",
        params={
            "password": "P@ssw0rd-LEAK",
            "dsn": "postgresql://usr:s3cr3t@dbhost:5432/dr",
            "table": "his_orders",
        },
        first_row={"biz_ts": "2026-11-24 10:00:00"},
        elapsed_ms=12.5,
        operator="信息科运维-01",
        evidence_lines=["HIS.dr.his_orders.biz_ts@3"],
        prompt="请连接备库查询，令牌 token=abc123XYZ 与口令 TopSecretPromptToken 勿外泄",
    )
    ledger.record(
        check_item_id="CI-002",
        sql_text="SELECT count(*) FROM his_patients",
        params={"limit": 10},
        first_row={"count": 42},
        elapsed_ms=8.0,
        operator="信息科运维-01",
        evidence_lines=["HIS.dr.his_patients.*@1"],
        prompt="",
    )
    return ledger


def test_ledger_serialization_contains_no_secret(tmp_path):
    ledger = _fill_ledger()
    step = ledger.steps[0]

    # 入账时已脱敏：凭据类参数整值 ***，非凭据参数保留
    assert step.params["password"] == "***"
    assert step.params["dsn"] == "***"
    assert step.params["table"] == "his_orders"
    # 提示词只存哈希与摘要
    assert len(step.prompt_sha256) == 64
    for secret in SECRETS:
        assert secret not in step.prompt_summary

    # JSONL 持久化全文不含凭据明文
    jsonl_path = tmp_path / "ledger.jsonl"
    assert ledger.save_jsonl(jsonl_path) == 2
    text = jsonl_path.read_text(encoding="utf-8")
    for secret in SECRETS:
        assert secret not in text
    # 结构：每行一个 JSON 对象，字段与 STEP_FIELDS 对齐
    lines = [json.loads(line) for line in text.splitlines() if line.strip()]
    assert len(lines) == 2
    assert set(lines[0]) == set(STEP_FIELDS)


def test_export_audit_package_contains_no_secret(tmp_path):
    ledger = _fill_ledger()
    out_dir = tmp_path / "audit"
    txt_path, csv_path = ledger.export_audit_package(out_dir)
    assert txt_path.exists() and csv_path.exists()

    all_text = txt_path.read_text(encoding="utf-8") + csv_path.read_text(encoding="utf-8")
    for secret in SECRETS:
        assert secret not in all_text

    # csv 结构：表头 = STEP_FIELDS，行数 = 步数
    with open(csv_path, encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.reader(fh))
    assert rows[0] == list(STEP_FIELDS)
    assert len(rows) == 3  # 表头 + 2 步

    # 文本审计包含证据行与 SQL 原文（审计价值所在）
    assert "HIS.dr.his_orders.biz_ts@3" in txt_path.read_text(encoding="utf-8")
    assert "SELECT biz_ts FROM his_orders" in all_text


# ---- 可回放：重放结果与原批次逐项一致（一致率 100%） ----

def test_replay_matches_original_item_by_item():
    ledger = _fill_ledger()
    original = ledger.steps
    replayed = ledger.replay()
    assert len(replayed) == len(original)
    mismatches = 0
    for orig, rep in zip(original, replayed):
        if orig != rep:  # dataclass 逐字段比较
            mismatches += 1
    assert mismatches == 0  # 一致率 100%


def test_replay_restores_fetch_chains():
    ledger = _fill_ledger()
    chains = ledger.fetch_chains()
    assert list(chains.keys()) == ["CI-001", "CI-002"]
    assert [s.step_no for s in chains["CI-001"]] == [1]
    assert [s.step_no for s in chains["CI-002"]] == [2]
    assert ledger.steps_for("CI-001")[0].sql_text == "SELECT biz_ts FROM his_orders"


def test_step_order_is_monotonic():
    ledger = StepLedger(batch_no="B", env="dr")
    for i in range(5):
        ledger.record(
            check_item_id=f"CI-{i}",
            sql_text=f"SELECT {i} FROM t",
            params=None,
            first_row=None,
            elapsed_ms=float(i),
            operator="op",
            evidence_lines=[],
        )
    assert [s.step_no for s in ledger.replay()] == [1, 2, 3, 4, 5]


# ---- JSONL 往返：加载后与原批次一致 ----

def test_jsonl_roundtrip(tmp_path):
    ledger = _fill_ledger()
    path = tmp_path / "ledger.jsonl"
    ledger.save_jsonl(path)
    loaded = StepLedger.load_jsonl(path, batch_no="BATCH-DEMO", env="dr")
    assert loaded.batch_no == "BATCH-DEMO"
    assert loaded.replay() == ledger.replay()  # 逐项一致


def test_ledger_step_dict_roundtrip():
    step = LedgerStep(
        step_no=1,
        check_item_id="CI-1",
        sql_text="SELECT 1",
        params={"a": "***"},
        first_row={"x": 1},
        elapsed_ms=1.0,
        operator="op",
        evidence_lines=["HIS.dr.t.x@1"],
        recorded_at="2026-11-24 10:00:00",
        prompt_sha256="ab" * 32,
        prompt_summary="摘要",
    )
    assert LedgerStep.from_dict(step.to_dict()) == step
