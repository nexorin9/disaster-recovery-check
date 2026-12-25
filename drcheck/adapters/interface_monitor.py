# -*- coding: utf-8 -*-
"""接口监测只读适配（task 32 · 取数形态三「正式接口读」之二）。

回答的问题：「医保前置机最近一次回执是什么状态」——回执时间、错误码与报文条数。
协议：GET {INTERFACE_MONITOR_BASE_URL}/api/v1/receipts/{front_machine_code}，
头 Authorization: Bearer $INTERFACE_MONITOR_TOKEN；凭据只从环境变量读。

失败语义（spec §7）：
* 回执错误码非成功 → 判**失败**而非未知；
* 超时 → 统一退避重试后显式失败；
* 部分成功 → 标「部分成功」并列出缺失部分，不得当作完整成功；
* 鉴权失败（401/403）→ 不重试，报配置错误并列出缺失或错误的环境变量名。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import httpx

from ..core.errors import DrcheckError
from .http_base import SUCCESS_ERROR_CODES, request_with_retry, require_env

# 报文条数必须覆盖的部分（缺任一部分即「部分成功」）
REQUIRED_PARTS: tuple[str, ...] = ("settle_list", "audit_list", "front_confirm")


@dataclass
class ReceiptStatus:
    """一次回执读取的完整结果。"""

    front_machine: str
    receipt_time: str
    error_code: str
    message_count: int
    status: str
    """成功 | 失败 | 部分成功 | 未知（仅在监测平台无记录时）"""

    missing_parts: list[str] = field(default_factory=list)
    attempts: int = 0
    raw: dict[str, Any] = field(default_factory=dict)


class InterfaceMonitorAdapter:
    """接口监测只读客户端（真实协议边界：httpx + Bearer；替身仅在测试注入 transport）。"""

    def __init__(
        self,
        base_url: str | None = None,
        token: str | None = None,
        *,
        retry: int = 3,
        backoff_base_s: float = 0.25,
        timeout_s: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = (base_url if base_url is not None else "").strip()
        self.token = (token if token is not None else "").strip()
        require_env(
            [
                ("INTERFACE_MONITOR_BASE_URL", self.base_url),
                ("INTERFACE_MONITOR_TOKEN", self.token),
            ]
        )
        self.retry = retry
        self.backoff_base_s = backoff_base_s
        self._client = httpx.Client(
            base_url=self.base_url,
            headers={"Authorization": f"Bearer {self.token}"},
            timeout=timeout_s,
            transport=transport,
        )

    def fetch_receipt(self, front_machine_code: str) -> ReceiptStatus:
        """读取前置机最近一次回执状态。"""
        outcome = request_with_retry(
            self._client,
            "GET",
            f"/api/v1/receipts/{front_machine_code}",
            retry=self.retry,
            backoff_base_s=self.backoff_base_s,
            env_names_for_auth=("INTERFACE_MONITOR_BASE_URL", "INTERFACE_MONITOR_TOKEN"),
        )
        payload = outcome.payload
        if not isinstance(payload, dict) or not payload:
            # 监测平台无该前置机记录：显式「未知」，不猜成功
            return ReceiptStatus(
                front_machine=front_machine_code,
                receipt_time="",
                error_code="",
                message_count=0,
                status="未知",
                attempts=outcome.attempts,
            )

        error_code = str(payload.get("error_code", ""))
        message_count = int(payload.get("message_count") or 0)
        parts = payload.get("parts") or {}
        missing_parts = [name for name in REQUIRED_PARTS if not parts.get(name)]

        if error_code not in SUCCESS_ERROR_CODES:
            status = "失败"  # 错误码非成功一律判失败而非未知
        elif missing_parts:
            status = "部分成功"  # 部分成功必须显式标出，不得当作完整成功
        else:
            status = "成功"

        return ReceiptStatus(
            front_machine=front_machine_code,
            receipt_time=str(payload.get("receipt_time", "")),
            error_code=error_code,
            message_count=message_count,
            status=status,
            missing_parts=missing_parts,
            attempts=outcome.attempts,
            raw=payload,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "InterfaceMonitorAdapter":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()
