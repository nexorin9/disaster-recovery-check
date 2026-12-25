# -*- coding: utf-8 -*-
"""资产台账只读适配（task 32 · 取数形态三「正式接口读」之一）。

回答的问题：「这个系统属于哪套灾备、落在哪个环境、责任科室是谁」。
协议：GET {ASSET_LEDGER_BASE_URL}/api/v1/assets[/{system_code}]，
头 Authorization: Bearer $ASSET_LEDGER_TOKEN；凭据只从环境变量读。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import httpx

from ..core.errors import DrcheckError
from .http_base import request_with_retry, require_env


@dataclass
class AssetRecord:
    """资产台账里的一条系统记录。"""

    system_code: str
    env: str
    db_name: str
    owner_dept: str
    dr_bundle: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "AssetRecord":
        return cls(
            system_code=str(payload.get("system_code", "")),
            env=str(payload.get("env", "")),
            db_name=str(payload.get("db_name", "")),
            owner_dept=str(payload.get("owner_dept", "")),
            dr_bundle=str(payload.get("dr_bundle", "")),
            raw=payload,
        )


@dataclass
class LedgerResult:
    """一次台账读取的完整结果：记录 + 状态（成功 / 部分成功）+ 缺失部分。"""

    records: list[AssetRecord]
    status: str = "成功"
    missing_parts: list[str] = field(default_factory=list)
    attempts: int = 0


class AssetLedgerAdapter:
    """资产台账只读客户端（真实协议边界：httpx + Bearer；替身仅在测试注入 transport）。"""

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
                ("ASSET_LEDGER_BASE_URL", self.base_url),
                ("ASSET_LEDGER_TOKEN", self.token),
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

    def list_systems(self) -> LedgerResult:
        """读取系统清单（全量）。"""
        return self._read("/api/v1/assets")

    def fetch_system(self, system_code: str) -> AssetRecord:
        """读取单个系统的资产记录；台账查无此系统即报「表列不存在」类错误码。"""
        result = self._read(f"/api/v1/assets/{system_code}")
        if not result.records:
            raise DrcheckError(
                "E_DB_TABLE_COLUMN_MISSING",
                f"资产台账查无系统 {system_code}",
            )
        return result.records[0]

    def _read(self, path: str) -> LedgerResult:
        outcome = request_with_retry(
            self._client,
            "GET",
            path,
            retry=self.retry,
            backoff_base_s=self.backoff_base_s,
            env_names_for_auth=("ASSET_LEDGER_BASE_URL", "ASSET_LEDGER_TOKEN"),
        )
        payload = outcome.payload
        if isinstance(payload, dict) and "systems" in payload:
            records = [AssetRecord.from_payload(item) for item in payload["systems"]]
            missing = [str(item) for item in (payload.get("missing") or [])]
            partial = bool(payload.get("partial")) or bool(missing)
            return LedgerResult(
                records=records,
                status="部分成功" if partial else "成功",
                missing_parts=missing,
                attempts=outcome.attempts,
            )
        if isinstance(payload, dict):
            return LedgerResult(records=[AssetRecord.from_payload(payload)], attempts=outcome.attempts)
        raise DrcheckError("E_FILE_UNPARSABLE", "资产台账响应结构不可识别", detail=str(type(payload)))

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "AssetLedgerAdapter":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()
