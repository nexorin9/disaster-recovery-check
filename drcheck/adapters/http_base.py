# -*- coding: utf-8 -*-
"""只读 HTTP 适配的公共重试与错误语义（task 32 读侧）。

统一口径（与 spec §7 一致）：
* 超时 / 连接失败 / 5xx → 指数退避重试（默认 probe_retry=3 次）后**显式失败**；
* 401 / 403 → **不重试**，报「缺凭据/配置错误」并列出缺失或错误的环境变量名；
* 其他非 2xx → E_HTTP_BAD_RESPONSE 显式失败；
* 部分成功 → 标「部分成功」并列出缺失部分，不得当作完整成功。
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Any

import httpx

from ..core.errors import DrcheckError

SUCCESS_ERROR_CODES = frozenset({"0", "SUCCESS", "success", "Ok", "OK"})


@dataclass
class HttpOutcome:
    """一次（组）HTTP 调用的结果：状态码 + 解析后载荷 + 实际尝试次数。"""

    status_code: int
    payload: Any
    attempts: int


def require_env(names_and_values: list[tuple[str, str]]) -> None:
    """缺环境变量即报「缺凭据」并列出变量名，不静默降级为本地替身。"""
    missing = [name for name, value in names_and_values if not (value or "").strip()]
    if missing:
        raise DrcheckError(
            "E_PERMISSION_MISSING",
            f"缺少环境变量：{'、'.join(missing)}",
            detail="凭据一律从环境变量读；缺项时请先补齐再跑批（见 .env.example 与 doctor 自检）。",
        )


def request_with_retry(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    retry: int = 3,
    backoff_base_s: float = 0.25,
    env_names_for_auth: tuple[str, ...] = (),
) -> HttpOutcome:
    """带退避重试的只读请求；错误语义按本模块口径抛 DrcheckError。"""
    attempts = 0
    last_error: DrcheckError | None = None
    while attempts <= retry:
        attempts += 1
        try:
            response = client.request(method, url)
        except (httpx.TimeoutException, httpx.ConnectError, httpx.NetworkError) as exc:
            last_error = DrcheckError(
                "E_DB_TIMEOUT" if isinstance(exc, httpx.TimeoutException) else "E_DB_UNREACHABLE",
                f"接口调用失败（第 {attempts} 次）：{type(exc).__name__}",
            )
            if attempts <= retry:
                time.sleep(backoff_base_s * (2 ** (attempts - 1)))
                continue
            raise last_error from exc
        if response.status_code in (401, 403):
            # 鉴权失败不重试：直接报配置错误并列出凭据环境变量名
            raise DrcheckError(
                "E_PERMISSION_MISSING",
                f"鉴权失败（HTTP {response.status_code}），请检查环境变量：{'、'.join(env_names_for_auth) or '（未登记）'}",
            )
        if response.status_code >= 500:
            last_error = DrcheckError(
                "E_DB_UNREACHABLE",
                f"接口服务端错误（HTTP {response.status_code}，第 {attempts} 次）",
            )
            if attempts <= retry:
                time.sleep(backoff_base_s * (2 ** (attempts - 1)))
                continue
            raise last_error
        if response.status_code >= 400:
            raise DrcheckError(
                "E_HTTP_BAD_RESPONSE",
                f"接口返回非 2xx：HTTP {response.status_code}",
            )
        try:
            payload = response.json()
        except ValueError:
            raise DrcheckError("E_FILE_UNPARSABLE", "接口响应不是合法 JSON") from None
        return HttpOutcome(status_code=response.status_code, payload=payload, attempts=attempts)
    # 理论上不会到这里（循环内已显式 raise）
    raise last_error or DrcheckError("E_DB_UNREACHABLE", "接口调用失败")


def secret_env_snapshot() -> list[str]:
    """当前进程中凭据类环境变量的名字清单（ doctor 自检与测试断言用，不返回值）。"""
    return [
        name
        for name in (
            "DR_DB_DSN", "HIS_DB_DSN", "ASSET_LEDGER_BASE_URL", "ASSET_LEDGER_TOKEN",
            "INTERFACE_MONITOR_BASE_URL", "INTERFACE_MONITOR_TOKEN", "ITSM_BASE_URL",
            "ITSM_API_TOKEN", "LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL",
        )
        if os.environ.get(name)
    ]
