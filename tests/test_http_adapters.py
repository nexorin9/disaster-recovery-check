# -*- coding: utf-8 -*-
"""正式接口读适配守门（task 32）。

四类失败路径（回执错误码 / 超时 / 部分成功 / 鉴权失败）+ 正常路径 + 缺凭据路径。
替身只在测试数据层：产品代码走真实 httpx 协议边界，测试用 MockTransport 注入。
"""

from __future__ import annotations

import httpx
import pytest

from drcheck.adapters.asset_ledger import AssetLedgerAdapter
from drcheck.adapters.interface_monitor import InterfaceMonitorAdapter
from drcheck.core.errors import DrcheckError

BASE_KW = dict(retry=3, backoff_base_s=0.0, timeout_s=1.0)


def _mock(handler):
    return httpx.MockTransport(handler)


# ---------------------------------------------------------------- 正常路径
def test_asset_ledger_happy_path():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer ledger-token-x"
        return httpx.Response(
            200,
            json={
                "systems": [
                    {"system_code": "HIS", "env": "dr", "db_name": "drdb", "owner_dept": "信息科", "dr_bundle": "DR-A"},
                    {"system_code": "LIS", "env": "dr", "db_name": "lisdr", "owner_dept": "信息科", "dr_bundle": "DR-A"},
                ]
            },
        )

    with AssetLedgerAdapter("http://ledger.test", "ledger-token-x", transport=_mock(handler), **BASE_KW) as adapter:
        result = adapter.list_systems()
    assert result.status == "成功"
    assert [r.system_code for r in result.records] == ["HIS", "LIS"]
    assert result.records[0].owner_dept == "信息科"


def test_interface_monitor_receipt_success():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/receipts/FM-01"
        return httpx.Response(
            200,
            json={
                "receipt_time": "2026-03-18 09:55:00",
                "error_code": "0",
                "message_count": 1280,
                "parts": {"settle_list": True, "audit_list": True, "front_confirm": True},
            },
        )

    with InterfaceMonitorAdapter("http://monitor.test", "monitor-token-x", transport=_mock(handler), **BASE_KW) as adapter:
        receipt = adapter.fetch_receipt("FM-01")
    assert receipt.status == "成功"
    assert receipt.message_count == 1280
    assert receipt.receipt_time == "2026-03-18 09:55:00"


# ---------------------------------------------------------------- 鉴权失败：不重试
def test_auth_failure_no_retry_and_lists_env_names(monkeypatch):
    for name in ("ASSET_LEDGER_BASE_URL", "ASSET_LEDGER_TOKEN", "INTERFACE_MONITOR_BASE_URL", "INTERFACE_MONITOR_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(401, json={"detail": "unauthorized"})

    with pytest.raises(DrcheckError) as exc_info:
        with InterfaceMonitorAdapter("http://monitor.test", "bad-token", transport=_mock(handler), **BASE_KW) as adapter:
            adapter.fetch_receipt("FM-01")
    assert exc_info.value.code == "E_PERMISSION_MISSING"
    assert "INTERFACE_MONITOR_BASE_URL" in str(exc_info.value) or "INTERFACE_MONITOR_TOKEN" in str(exc_info.value)
    assert len(calls) == 1, "401 鉴权失败不得重试"


# ---------------------------------------------------------------- 超时：退避重试后显式失败
def test_timeout_retries_then_explicit_failure():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        raise httpx.ConnectTimeout("simulated timeout")

    with pytest.raises(DrcheckError) as exc_info:
        with AssetLedgerAdapter("http://ledger.test", "ledger-token-x", transport=_mock(handler), **BASE_KW) as adapter:
            adapter.list_systems()
    assert exc_info.value.code == "E_DB_TIMEOUT"
    assert len(calls) == 4, "超时须重试 3 次（共 4 次请求）后显式失败"


# ---------------------------------------------------------------- 5xx：重试后显式失败
def test_5xx_retries_then_failure():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(503, json={"detail": "service unavailable"})

    with pytest.raises(DrcheckError) as exc_info:
        with InterfaceMonitorAdapter("http://monitor.test", "monitor-token-x", transport=_mock(handler), **BASE_KW) as adapter:
            adapter.fetch_receipt("FM-01")
    assert exc_info.value.code == "E_DB_UNREACHABLE"
    assert len(calls) == 4


# ---------------------------------------------------------------- 回执错误码非成功 → 判失败而非未知
def test_receipt_error_code_means_failure_not_unknown():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "receipt_time": "2026-03-18 09:40:00",
                "error_code": "E1027",
                "message_count": 0,
                "parts": {"settle_list": True, "audit_list": True, "front_confirm": True},
            },
        )

    with InterfaceMonitorAdapter("http://monitor.test", "monitor-token-x", transport=_mock(handler), **BASE_KW) as adapter:
        receipt = adapter.fetch_receipt("FM-02")
    assert receipt.status == "失败", "错误码非成功一律判失败而非未知"
    assert receipt.error_code == "E1027"


# ---------------------------------------------------------------- 部分成功：不得当作完整成功
def test_partial_success_marked_and_never_pass():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "receipt_time": "2026-03-18 09:50:00",
                "error_code": "0",
                "message_count": 640,
                "parts": {"settle_list": True, "audit_list": False, "front_confirm": True},
            },
        )

    with InterfaceMonitorAdapter("http://monitor.test", "monitor-token-x", transport=_mock(handler), **BASE_KW) as adapter:
        receipt = adapter.fetch_receipt("FM-03")
    assert receipt.status == "部分成功"
    assert receipt.missing_parts == ["audit_list"]
    assert receipt.status != "成功"


def test_asset_ledger_partial_marks_missing_parts():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"systems": [{"system_code": "HIS", "env": "dr", "db_name": "drdb", "owner_dept": "信息科"}], "missing": ["LIS.dr"]},
        )

    with AssetLedgerAdapter("http://ledger.test", "ledger-token-x", transport=_mock(handler), **BASE_KW) as adapter:
        result = adapter.list_systems()
    assert result.status == "部分成功"
    assert result.missing_parts == ["LIS.dr"]


# ---------------------------------------------------------------- 缺凭据：报变量名，不连本地替身
def test_missing_credentials_report_env_names(monkeypatch):
    monkeypatch.delenv("ASSET_LEDGER_BASE_URL", raising=False)
    monkeypatch.delenv("ASSET_LEDGER_TOKEN", raising=False)
    with pytest.raises(DrcheckError) as exc_info:
        AssetLedgerAdapter(**BASE_KW)
    assert exc_info.value.code == "E_PERMISSION_MISSING"
    assert "ASSET_LEDGER_BASE_URL" in str(exc_info.value)
    assert "ASSET_LEDGER_TOKEN" in str(exc_info.value)
