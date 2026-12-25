# -*- coding: utf-8 -*-
"""模型网关协议兼容测试（id 7）。

替身只在测试层：用 httpx.MockTransport 起本地协议替身，覆盖六种情形——
200 正常 / 401 不重试 / 429 不重试 / 500 重试 2 次后降级 / 超时重试 2 次后降级 /
结构不合规判违规；并断言审计元数据含 request_id/latency_ms/attempts/schema_valid
且不含 api_key 明文。产品代码保留真实协议边界（httpx 真实请求构造、Bearer 鉴权头）。
"""

from __future__ import annotations

import json

import httpx
import pytest

from drcheck.core.errors import DrcheckError
from drcheck.model_gateway import (
    ENV_API_KEY,
    ENV_BASE_URL,
    ENV_MODEL,
    ENV_TIMEOUT,
    ModelGateway,
    load_config_from_env,
)

API_KEY_PLAINTEXT = "sk-TEST-DO-NOT-LOG-9f3a"
BASE_URL = "http://llm.internal.test/v1"


def _six_fields_payload() -> dict:
    """合规六字段输出：只取数写码，不含任何结论语义词。"""
    return {
        "thought": "查询备用库订单表的最新业务时间戳，用于核对数据新鲜度",
        "sql": "SELECT max(biz_ts) AS biz_ts FROM his_orders",
        "tables": ["his_orders"],
        "columns": ["biz_ts"],
        "expected_metric": "max_ts",
        "notes": "仅负责取数与写码，判定由确定性算子完成",
    }


def _chat_response(content: str, prompt_tokens: int = 11, completion_tokens: int = 23) -> dict:
    return {
        "choices": [{"message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens},
    }


class _StubLLM:
    """本地协议替身：按脚本应答，记录每次收到的请求。"""

    def __init__(self, script: list) -> None:
        self.script = list(script)
        self.calls: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        item = self.script[min(len(self.calls) - 1, len(self.script) - 1)]
        if isinstance(item, Exception):
            raise item
        status, body = item
        return httpx.Response(status, json=body)


@pytest.fixture
def gateway_env(monkeypatch):
    monkeypatch.setenv(ENV_BASE_URL, BASE_URL)
    monkeypatch.setenv(ENV_API_KEY, API_KEY_PLAINTEXT)
    monkeypatch.setenv(ENV_MODEL, "dr-check-qwen")
    monkeypatch.setenv(ENV_TIMEOUT, "5")


def _make_gateway(stub: _StubLLM, **kwargs) -> tuple[ModelGateway, list[float]]:
    client = httpx.Client(transport=httpx.MockTransport(stub.handler))
    delays: list[float] = []
    gateway = ModelGateway(client=client, sleeper=delays.append, backoff_base_s=0.5, **kwargs)
    return gateway, delays


def _audit_dump(gateway: ModelGateway) -> str:
    return json.dumps([record.to_dict() for record in gateway.audit_log], ensure_ascii=False)


# ---- 情形一：200 正常 ----

def test_200_normal(gateway_env):
    stub = _StubLLM([(200, _chat_response(json.dumps(_six_fields_payload(), ensure_ascii=False)))])
    gateway, delays = _make_gateway(stub)
    result = gateway.complete([{"role": "user", "content": "请生成取数 SQL"}], check_item_id="CI-001")

    assert result.ok is True
    assert result.degraded is False
    assert result.payload is not None
    assert result.payload["sql"].startswith("SELECT")
    assert result.error_code == ""

    audit = result.audit
    assert audit.request_id  # 含 request_id
    assert audit.attempts == 1
    assert audit.schema_valid is True
    assert audit.latency_ms >= 0  # 含 latency_ms
    assert audit.degraded is False
    assert audit.prompt_tokens == 11
    assert audit.completion_tokens == 23
    assert audit.model == "dr-check-qwen"
    assert audit.base_url_host == "llm.internal.test"  # 只落 host，不落 /v1 路径
    assert audit.sql_text.startswith("SELECT")  # SQL 原文落盘
    assert audit.prompt_sha256  # 提示词只落哈希与摘要
    assert len(stub.calls) == 1
    assert delays == []  # 正常路径不触发退避

    # 真实协议边界：POST /chat/completions + Bearer 鉴权头
    request = stub.calls[0]
    assert request.url.path == "/v1/chat/completions"
    assert request.headers["Authorization"] == f"Bearer {API_KEY_PLAINTEXT}"
    sent_body = json.loads(request.content)
    assert sent_body["model"] == "dr-check-qwen"
    assert sent_body["messages"][0]["role"] == "user"


# ---- 情形二：401 不重试 ----

def test_401_no_retry(gateway_env):
    stub = _StubLLM([(401, {"error": {"message": "invalid api key"}})])
    gateway, delays = _make_gateway(stub)
    result = gateway.complete([{"role": "user", "content": "x"}])

    assert result.ok is False
    assert result.degraded is True
    assert result.error_code == "E_LLM_CONFIG_INVALID"
    assert ENV_API_KEY in result.message  # 标配置错误并列出待核对项
    assert len(stub.calls) == 1  # 4xx 不重试
    assert result.audit.attempts == 1
    assert delays == []


# ---- 情形三：429 不重试 ----

def test_429_no_retry(gateway_env):
    stub = _StubLLM([(429, {"error": {"message": "rate limit"}})])
    gateway, delays = _make_gateway(stub)
    result = gateway.complete([{"role": "user", "content": "x"}])

    assert result.ok is False
    assert result.degraded is True
    assert result.error_code == "E_LLM_CONFIG_INVALID"
    assert "限流" in result.message
    assert len(stub.calls) == 1  # 429 同样不重试
    assert result.audit.attempts == 1


# ---- 情形四：500 重试 2 次后降级 ----

def test_500_retry_twice_then_degrade(gateway_env):
    stub = _StubLLM([(500, {"error": "boom"})])
    gateway, delays = _make_gateway(stub)
    result = gateway.complete([{"role": "user", "content": "x"}])

    assert result.ok is False
    assert result.degraded is True
    assert result.error_code == "E_MODEL_UNREACHABLE"
    assert result.payload is None
    assert len(stub.calls) == 3  # 1 次初始 + 2 次重试
    assert result.audit.attempts == 3
    assert result.audit.schema_valid is False
    assert delays == [0.5, 1.0]  # 指数退避


# ---- 情形五：超时重试 2 次后降级 ----

def test_timeout_retry_twice_then_degrade(gateway_env):
    stub = _StubLLM([httpx.ConnectTimeout("stub timeout")])
    gateway, delays = _make_gateway(stub)
    result = gateway.complete([{"role": "user", "content": "x"}])

    assert result.ok is False
    assert result.degraded is True
    assert result.error_code == "E_MODEL_UNREACHABLE"
    assert "超时" in result.message
    assert len(stub.calls) == 3
    assert result.audit.attempts == 3
    assert delays == [0.5, 1.0]


# ---- 情形六：结构不合规（含结论字段）判违规 ----

def test_conclusion_field_is_protocol_violation(gateway_env):
    bad = _six_fields_payload()
    bad["verdict"] = "达标"  # 越权下结论 → 协议违规
    stub = _StubLLM([(200, _chat_response(json.dumps(bad, ensure_ascii=False)))])
    gateway, delays = _make_gateway(stub)
    result = gateway.complete([{"role": "user", "content": "x"}])

    assert result.ok is False
    assert result.degraded is True
    assert result.error_code == "E_MODEL_PROTOCOL_VIOLATION"
    assert result.payload is None  # 绝不放行结论字段
    assert len(stub.calls) == 3  # 违规重试 ≤2 次
    assert result.audit.attempts == 3
    assert result.audit.schema_valid is False
    assert delays == [0.5, 1.0]


def test_violation_then_rewrite_ok(gateway_env):
    """第一轮含结论字段判违规，重写后合规 → 正常返回。"""
    bad = _six_fields_payload()
    bad["conclusion"] = "不达标"
    good_text = json.dumps(_six_fields_payload(), ensure_ascii=False)
    bad_text = json.dumps(bad, ensure_ascii=False)
    stub = _StubLLM([(200, _chat_response(bad_text)), (200, _chat_response(good_text))])
    gateway, delays = _make_gateway(stub)
    result = gateway.complete([{"role": "user", "content": "x"}])

    assert result.ok is True
    assert result.degraded is False
    assert result.audit.attempts == 2
    assert len(stub.calls) == 2
    assert delays == [0.5]


# ---- 缺配置：报「缺凭据」并列出变量名，不静默降级 ----

def test_missing_config_raises_lists_env_names(monkeypatch):
    monkeypatch.setenv(ENV_BASE_URL, BASE_URL)
    monkeypatch.setenv(ENV_MODEL, "dr-check-qwen")
    monkeypatch.delenv(ENV_API_KEY, raising=False)
    with pytest.raises(DrcheckError) as excinfo:
        load_config_from_env()
    assert excinfo.value.code == "E_PERMISSION_MISSING"
    assert ENV_API_KEY in str(excinfo.value)


def test_default_timeout_is_60s(gateway_env, monkeypatch):
    monkeypatch.delenv(ENV_TIMEOUT, raising=False)
    config = load_config_from_env()
    assert config.timeout_s == 60.0


def test_invalid_timeout_raises_config_error(gateway_env, monkeypatch):
    monkeypatch.setenv(ENV_TIMEOUT, "abc")
    with pytest.raises(DrcheckError) as excinfo:
        load_config_from_env()
    assert excinfo.value.code == "E_LLM_CONFIG_INVALID"


# ---- 审计元数据不含凭据明文 ----

def test_audit_never_contains_api_key(gateway_env):
    """降级路径的审计同样不得泄漏 api_key 明文与 base_url 路径/凭据。"""
    stub = _StubLLM([(500, {"error": "boom"})])
    gateway, _ = _make_gateway(stub)
    gateway.complete([{"role": "user", "content": "含口令 password=TopSecret 的提示词"}])

    dumped = _audit_dump(gateway)
    assert API_KEY_PLAINTEXT not in dumped
    assert "TopSecret" not in dumped  # 提示词摘要经掩码
    assert "password=***" in dumped or "***" in dumped
    assert "/v1" not in dumped  # base_url 只落 host
    assert "api_key" not in dumped.replace("prompt_summary", "")  # 无凭据字段
