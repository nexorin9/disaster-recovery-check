# -*- coding: utf-8 -*-
"""模型网关：单一 OpenAI-compatible 协议（M2）。

业务层只经本网关调用模型，**不耦合任何厂商 SDK 语义**：

* 协议唯一：OpenAI-compatible ``POST {LLM_BASE_URL}/chat/completions``（Bearer
  鉴权），用 httpx 直连（环境无 openai SDK，也不引入）；
* 配置面：``LLM_BASE_URL`` / ``LLM_API_KEY`` / ``LLM_MODEL`` / ``LLM_TIMEOUT``
  （默认 60s）全从环境变量读；缺配置报「缺凭据」并列出变量名，不静默降级；
* 错误语义：超时 / 5xx / 连接失败 → 指数退避重试 2 次后降级（返回带 degraded
  标记的结果，不抛未捕获异常）；HTTP 4xx（鉴权/参数/限流）→ **不重试**，标配置
  错误并列出待核对项；
* 结构化输出：模型回复必须解析为固定六字段
  ``thought / sql / tables[] / columns[] / expected_metric / notes``；出现
  verdict / 结论 / pass / fail 任一结论字段即判**协议违规**并重试（≤2 次），
  仍违规则降级（校验复用 exec/output_contract，绝不放行结论字段）；
* 审计元数据：每次调用落 request_id / model / base_url 的 host（不落路径与凭据）
  / prompt_tokens / completion_tokens / latency_ms / schema_valid / attempts /
  是否降级；**提示词全文默认不落盘**，只落哈希与摘要，SQL 原文可落盘。

改造点说明（对照参考实现的 OpenAIModel）：参考实现经厂商 SDK 客户端 + 通用
Retrying 包装；本网关改为 httpx 直连 + 按状态码分类的重试/降级编排，并把
「结论字段禁用」升级为输出契约校验（详见 exec/output_contract.py）。
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from dataclasses import dataclass
from typing import Callable
from urllib.parse import urlsplit

import httpx

from .core.errors import DrcheckError
from .exec.output_contract import parse_model_json, validate_payload
from .exec.step_ledger import mask_secret

# ---- 配置环境变量名（业务层只认这四个，不出现厂商 SDK 变量） ----
ENV_BASE_URL = "LLM_BASE_URL"
ENV_API_KEY = "LLM_API_KEY"
ENV_MODEL = "LLM_MODEL"
ENV_TIMEOUT = "LLM_TIMEOUT"
REQUIRED_ENV_VARS = (ENV_BASE_URL, ENV_API_KEY, ENV_MODEL)
DEFAULT_TIMEOUT_S = 60.0

# ---- 重试/降级参数 ----
DEFAULT_MAX_RETRIES = 2          # 超时/5xx/协议违规 重试 2 次（共 3 次尝试）
DEFAULT_BACKOFF_BASE_S = 0.5     # 指数退避基数：0.5s、1.0s、...

# ---- 错误码 ----
E_CONFIG_INVALID = "E_LLM_CONFIG_INVALID"      # 新增：4xx/配置错误（交主 Agent 登记）
E_RESPONSE_MALFORMED = "E_MODEL_RESPONSE_MALFORMED"  # 新增：2xx 但响应体不可解析
E_MODEL_UNREACHABLE = "E_MODEL_UNREACHABLE"    # 已登记：超时/连接失败/5xx 重试耗尽
E_MODEL_PROTOCOL_VIOLATION = "E_MODEL_PROTOCOL_VIOLATION"  # 已登记：六字段/结论词违规

# 固定六字段（与输出契约一致）
SIX_FIELDS = ("thought", "sql", "tables", "columns", "expected_metric", "notes")


@dataclass(frozen=True)
class GatewayConfig:
    """网关配置：四项全来自环境变量；api_key 仅存于内存，不入审计。"""

    base_url: str
    api_key: str
    model: str
    timeout_s: float = DEFAULT_TIMEOUT_S

    @property
    def base_url_host(self) -> str:
        """审计只落 host：不落路径、不落凭据（userinfo 被丢弃）。"""
        return urlsplit(self.base_url).hostname or ""

    @property
    def endpoint(self) -> str:
        return self.base_url.rstrip("/") + "/chat/completions"


def load_config_from_env() -> GatewayConfig:
    """从环境变量读配置。缺配置报「缺凭据」并列出变量名，不静默降级。"""
    missing = [name for name in REQUIRED_ENV_VARS if not os.environ.get(name, "").strip()]
    if missing:
        raise DrcheckError(
            "E_PERMISSION_MISSING",
            f"模型网关缺凭据/配置：{', '.join(missing)}",
            detail=(
                "请通过环境变量设置 " + "、".join(REQUIRED_ENV_VARS + (ENV_TIMEOUT,))
                + " 后重跑；缺凭据时不静默改连本地替身。"
            ),
        )
    raw_timeout = os.environ.get(ENV_TIMEOUT, "").strip()
    timeout_s = DEFAULT_TIMEOUT_S
    if raw_timeout:
        try:
            timeout_s = float(raw_timeout)
        except ValueError:
            raise DrcheckError(
                E_CONFIG_INVALID,
                f"{ENV_TIMEOUT} 不是合法数字：{raw_timeout!r}",
                detail="请给出秒数（如 60）；缺省时为 60 秒。",
            ) from None
        if timeout_s <= 0:
            raise DrcheckError(E_CONFIG_INVALID, f"{ENV_TIMEOUT} 必须大于 0：{timeout_s}")
    return GatewayConfig(
        base_url=os.environ[ENV_BASE_URL].strip(),
        api_key=os.environ[ENV_API_KEY].strip(),
        model=os.environ[ENV_MODEL].strip(),
        timeout_s=timeout_s,
    )


@dataclass
class AuditRecord:
    """一次调用的审计元数据。

    硬规则：**不含 api_key、不含请求凭据、base_url 只落 host**；提示词全文不落盘，
    只落 sha256 哈希与掩码摘要；SQL 原文（六字段中的 sql）允许落盘。
    """

    request_id: str
    model: str
    base_url_host: str
    prompt_tokens: int
    completion_tokens: int
    latency_ms: float
    schema_valid: bool
    attempts: int
    degraded: bool
    error_code: str = ""
    check_item_id: str = ""
    prompt_sha256: str = ""
    prompt_summary: str = ""
    sql_text: str = ""

    def to_dict(self) -> dict:
        """审计序列化（供落盘/上报）：字段表即审计契约，永不加入凭据字段。"""
        return {
            "request_id": self.request_id,
            "model": self.model,
            "base_url_host": self.base_url_host,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "latency_ms": self.latency_ms,
            "schema_valid": self.schema_valid,
            "attempts": self.attempts,
            "degraded": self.degraded,
            "error_code": self.error_code,
            "check_item_id": self.check_item_id,
            "prompt_sha256": self.prompt_sha256,
            "prompt_summary": self.prompt_summary,
            "sql_text": self.sql_text,
        }


@dataclass
class GatewayResult:
    """一次模型调用的结果。

    ok=True  —— 拿到合规六字段输出（payload），可交 sql_guard/schema_probe；
    ok=False —— 降级：degraded=True，error_code 给出分类（配置错误/不可达/协议违规），
    payload 恒为 None——**不抛未捕获异常，也绝不放行含结论字段的输出**。
    """

    ok: bool
    degraded: bool
    payload: dict | None
    error_code: str
    message: str
    audit: AuditRecord
    raw_content: str = ""


class ModelGateway:
    """单一模型网关。

    :param config: 网关配置；缺省从环境变量读取（缺配置即报「缺凭据」）。
    :param client: 可注入 httpx.Client（产品缺省自建；**测试替身只进测试层**）。
    :param sleeper: 退避等待函数（缺省 time.sleep；测试可注入以断言退避序列）。
    :param backoff_base_s: 指数退避基数秒。
    :param max_retries: 重试次数（缺省 2，即总共最多 3 次尝试）。
    """

    def __init__(
        self,
        config: GatewayConfig | None = None,
        *,
        client: httpx.Client | None = None,
        sleeper: Callable[[float], None] = time.sleep,
        backoff_base_s: float = DEFAULT_BACKOFF_BASE_S,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ) -> None:
        self.config = config or load_config_from_env()
        self._client = client or httpx.Client(timeout=self.config.timeout_s)
        self._sleeper = sleeper
        self._backoff_base_s = backoff_base_s
        self._max_retries = max_retries
        self.audit_log: list[AuditRecord] = []

    def close(self) -> None:
        self._client.close()

    # ---- 对外主入口 ----

    def complete(self, messages: list[dict], *, check_item_id: str = "") -> GatewayResult:
        """发起一次受控模型调用：重试/降级/审计全部在网关内编排。

        :param messages: OpenAI-compatible 消息列表（[{"role": ..., "content": ...}]）。
        :param check_item_id: 关联核查项 id（落审计元数据）。
        """
        prompt_text = "\n".join(
            str(m.get("content", "")) for m in messages if isinstance(m, dict)
        )
        body = {"model": self.config.model, "messages": messages, "stream": False}
        headers = {
            "Authorization": f"Bearer {self.config.api_key}",
            "Content-Type": "application/json",
        }

        request_id = uuid.uuid4().hex
        started = time.monotonic()
        attempts = 0
        payload: dict | None = None
        raw_content = ""
        prompt_tokens = 0
        completion_tokens = 0
        error_code = ""
        message = ""
        schema_valid = False

        for attempt in range(self._max_retries + 1):
            attempts += 1
            retryable = False
            try:
                response = self._client.post(self.config.endpoint, json=body, headers=headers)
            except httpx.TimeoutException as exc:
                retryable = True
                error_code = E_MODEL_UNREACHABLE
                message = f"模型请求超时（{type(exc).__name__}）：重试 {self._max_retries} 次后降级"
            except httpx.HTTPError as exc:
                retryable = True
                error_code = E_MODEL_UNREACHABLE
                message = f"模型连接失败（{type(exc).__name__}: {exc}）：重试 {self._max_retries} 次后降级"
            else:
                status = response.status_code
                if status >= 500:
                    retryable = True
                    error_code = E_MODEL_UNREACHABLE
                    message = f"模型服务端错误 HTTP {status}：重试 {self._max_retries} 次后降级"
                elif status >= 400:
                    # HTTP 4xx（鉴权/参数/限流）：不重试，标配置错误并列出待核对项
                    hint = "（触发限流）" if status == 429 else "（鉴权或参数错误）"
                    error_code = E_CONFIG_INVALID
                    message = (
                        f"模型网关配置错误 HTTP {status}{hint}："
                        f"请核对 {ENV_API_KEY}、{ENV_BASE_URL}、{ENV_MODEL}；不重试、不降级为猜测"
                    )
                    break
                else:
                    try:
                        data = response.json()
                    except ValueError:
                        retryable = True
                        error_code = E_RESPONSE_MALFORMED
                        message = "2xx 响应体不是合法 JSON"
                    else:
                        usage = data.get("usage") or {}
                        prompt_tokens = int(usage.get("prompt_tokens") or 0)
                        completion_tokens = int(usage.get("completion_tokens") or 0)
                        raw_content = _extract_content(data)
                        report = validate_payload(parse_model_json(raw_content))
                        if report.ok and report.payload is not None:
                            payload = report.payload
                            schema_valid = True
                            error_code = ""
                            message = ""
                            break
                        # 结构不合规 / 含结论字段 → 协议违规，重试（≤2 次）
                        retryable = True
                        error_code = E_MODEL_PROTOCOL_VIOLATION
                        message = "输出协议违规：" + "；".join(
                            f"[{v.code}] {v.field} {v.reason}" for v in report.violations
                        )

            if not retryable:
                break
            if attempt < self._max_retries:
                self._sleeper(self._backoff_base_s * (2 ** attempt))

        latency_ms = round((time.monotonic() - started) * 1000, 3)
        degraded = not schema_valid
        audit = AuditRecord(
            request_id=request_id,
            model=self.config.model,
            base_url_host=self.config.base_url_host,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            latency_ms=latency_ms,
            schema_valid=schema_valid,
            attempts=attempts,
            degraded=degraded,
            error_code="" if schema_valid else error_code,
            check_item_id=check_item_id,
            prompt_sha256=hashlib.sha256(prompt_text.encode("utf-8")).hexdigest(),
            prompt_summary=mask_secret(prompt_text)[:120],
            sql_text=str((payload or {}).get("sql", "")) if payload else "",
        )
        self.audit_log.append(audit)
        return GatewayResult(
            ok=schema_valid,
            degraded=degraded,
            payload=payload,
            error_code="" if schema_valid else error_code,
            message="" if schema_valid else message,
            audit=audit,
            raw_content=raw_content,
        )


def _extract_content(data: dict) -> str:
    """从 OpenAI-compatible 响应体取 choices[0].message.content；结构异常返回空串。"""
    try:
        choices = data.get("choices") or []
        if not choices:
            return ""
        content = (choices[0].get("message") or {}).get("content")
        return content if isinstance(content, str) else ""
    except (AttributeError, IndexError, TypeError):
        return ""
