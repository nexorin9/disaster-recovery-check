# -*- coding: utf-8 -*-
"""结构化日志与运行摘要守门（task 45）。

锁住三件事：
* 日志是 JSON 行且带批次上下文（时刻/级别/模块/批次号/核查项/错误码/耗时）；
* 日志全文不含凭据明文（DSN 口令段、password=xxx、环境变量里的真实凭据值）；
* 运行摘要的各结论计数与批次实际一致，十二类错误码均有处置建议文本。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from drcheck.batch import run_batch
from drcheck.core.errors import ERROR_CODES, describe
from drcheck.core.logging_setup import batch_context, get_logger, mask_secret, setup_logging

SAMPLES = Path(__file__).resolve().parent / "samples"

# task 45 点名的十二类统一错误码
TWELVE_CODES = (
    "E_DB_UNREACHABLE",
    "E_DB_NO_PERMISSION",
    "E_DB_TABLE_COLUMN_MISSING",
    "E_DB_TIMEOUT",
    "E_DB_SYNTAX_ERROR",
    "E_FILE_UNDECODABLE",
    "E_FIELD_MISSING",
    "E_THRESHOLD_MISSING",
    "E_THRESHOLD_CONFLICT",
    "E_ENTITY_AMBIGUOUS",
    "E_MODEL_UNREACHABLE",
    "E_WRITEBACK_NON_2XX",
)


@pytest.fixture()
def log_file(tmp_path, monkeypatch):
    """把 drcheck 日志指到临时目录，并注入假凭据环境变量。"""
    monkeypatch.setenv("DR_DB_DSN", "postgresql://dr_reader:Sup3rs3cret@10.0.1.20:5432/drdb")
    monkeypatch.setenv("ITSM_API_TOKEN", "itsm-token-DoNotLog-9f8e7d")
    setup_logging(tmp_path)
    yield tmp_path / "drcheck.log"


def test_json_line_carries_context_and_fields(log_file):
    logger = get_logger("testmod")
    with batch_context(batch_no="DR-2026Q4-01", check_item_id="CK-01", error_code="E_DB_TIMEOUT", elapsed_ms=123):
        logger.warning("视图查询超时")
    line = log_file.read_text(encoding="utf-8").strip().splitlines()[-1]
    payload = json.loads(line)
    assert payload["level"] == "WARNING"
    assert payload["module"] == "drcheck.testmod"
    assert payload["msg"] == "视图查询超时"
    assert payload["batch_no"] == "DR-2026Q4-01"
    assert payload["check_item_id"] == "CK-01"
    assert payload["error_code"] == "E_DB_TIMEOUT"
    assert payload["elapsed_ms"] == 123
    assert "ts" in payload


def test_log_never_contains_credential_plaintext(log_file):
    logger = get_logger("secrets")
    with batch_context(batch_no="DR-2026Q4-01"):
        logger.info(
            "连接 %s 失败，password=PlainTextPwd 与 token: abc123 都不许落盘",
            "postgresql://dr_reader:Sup3rs3cret@10.0.1.20:5432/drdb",
        )
        logger.info("ITSM 令牌 itsm-token-DoNotLog-9f8e7d 不应出现")
    text = log_file.read_text(encoding="utf-8")
    assert "Sup3rs3cret" not in text
    assert "PlainTextPwd" not in text
    assert "itsm-token-DoNotLog-9f8e7d" not in text
    assert "abc123" not in text
    assert "***" in text


def test_mask_secret_covers_dsn_and_patterns():
    assert "Sup3rs3cret" not in mask_secret("postgresql://u:Sup3rs3cret@h/db")
    assert mask_secret("password=hunter2") == "password=***"
    assert mask_secret("token: xyz") == "token: ***"


def test_run_summary_counts_match_batch(tmp_path):
    result = run_batch(SAMPLES, tmp_path)
    summary = result.summary_obj
    assert summary is not None
    assert summary.total_check_items == 4  # 清单 4 行（含 1 行缺阈值）
    assert summary.verdict_counts == {"达标": 1, "不达标": 1, "待补证据": 1, "不适用": 0, "阈值未配置": 0, "未核验": 0}
    assert summary.pending_evidence_count == 1
    assert summary.elapsed_ms >= 0
    assert summary.batch_no
    summary_file = tmp_path / "summary.json"
    assert summary_file.exists()
    payload = json.loads(summary_file.read_text(encoding="utf-8"))
    assert payload["verdict_counts"]["达标"] == 1
    assert payload["pending_evidence_count"] == 1
    # 摘要可打印：render_text 含关键数值
    rendered = summary.render_text()
    assert "达标 1" in rendered and "挂起（待补证据）：1 项" in rendered


def test_twelve_error_codes_all_have_hint():
    for code in TWELVE_CODES:
        assert code in ERROR_CODES, f"缺少统一错误码 {code}"
        hint = describe(code)
        assert hint and hint != "补登该错误码的处置建议。", f"{code} 缺处置建议"
    # 全表守门：登记在案的错误码都必须有处置建议
    for code, spec in ERROR_CODES.items():
        assert spec.hint.strip(), f"{code} 的处置建议为空"
        assert spec.title.strip(), f"{code} 的标题为空"
