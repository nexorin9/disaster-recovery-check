# -*- coding: utf-8 -*-
"""写回失败恢复：重试分类 / 指数退避 / 失败清单导出（task id 34 · M6 写回层）。

契约（spec §5 幂等与重试、§7 正式接口写失败路径）：

* 超时 / 连接失败 / 5xx → 指数退避**重试 3 次**（共 4 次尝试）后**显式**标
  「失败（已重试 3 次）」——错误码用已登记的 ``E_WRITEBACK_NON_2XX``，
  消息里写明「失败（已重试 3 次）」，不静默改数据；
* HTTP 4xx → **不重试**，标配置错误并列出缺失项：
  - 401/403 → ``E_PERMISSION_MISSING``（已登记），消息列出凭据环境变量名；
  - 其他 4xx → ``E_WRITEBACK_NON_2XX``（已登记），附响应的缺失项说明；
* 非 2xx 处置：**不推进批次状态**（本模块从不调用 BatchStateMachine，调用方
  据抛出的 DrcheckError / 失败条目自行保持状态不动）、**保留幂等键可重投**
  （两阶段登记：失败不 confirm，键停在 ``pending``，重投经
  :class:`drcheck.state.idempotency.IdempotencyRegistry` 的探活回调决定补登记
  还是重发）、失败原因写进步骤账（LedgerStep，由 itsm_client 落账）与
  UI 提示数据结构（:meth:`WritebackFailure.to_ui_status`）；
* 失败项清单可导出（csv / 文本：核查项 id + 失败原因 + 重试次数 + 幂等键），
  供演练负责人带着失败原因去找人。

adapt 取舍（github_ref/smolagents/src/smolagents/utils.py:``Retrying``）：
确认了源实现「max_attempts 循环 + retry_predicate 门控 + 指数退避 + 重试前
sleep + 耗尽后原样上抛」的重试语义；复用其尝试计数形态与指数延迟序列
（base × 2^n）以及可注入等待函数（测试断言退避序列不真睡）。改写为：

* 按 HTTP 状态码 / 异常类型分类（源只有通用异常谓词，不分 4xx/5xx/超时）；
* 耗尽后抛带已登记错误码的 DrcheckError，消息显式带「失败（已重试 3 次）」；
* 4xx 短路不重试（源会按谓词一律重试）；
* **不启用 jitter**：延迟序列确定可测（源的 jitter 针对限流场景，本端点
  为院内 ITSM，确定性退避便于审计与测试断言）；
* 新增 on_attempt 钩子供步骤账逐次留痕。
"""

from __future__ import annotations

import csv
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable

import httpx

from ..core.errors import describe
from ..exec.step_ledger import mask_secret

# ---------------------------------------------------------------------------
# 重试参数与错误码（均为 core/errors.py 已登记码）
# ---------------------------------------------------------------------------

#: 超时 / 5xx 的重试次数（共 attempts = max_retries + 1 次尝试）。
MAX_RETRIES = 3
#: 指数退避基数（秒）：0.5、1.0、2.0。
DEFAULT_BACKOFF_BASE_S = 0.5
#: 重试耗尽后的显式标记文案（spec §5：「失败（已重试 3 次）」）。
RETRY_EXHAUSTED_MARKER = "失败（已重试 {n} 次）"

E_WRITEBACK_NON_2XX = "E_WRITEBACK_NON_2XX"        # 已登记：写回非 2xx
E_PERMISSION_MISSING = "E_PERMISSION_MISSING"      # 已登记：缺凭据/配置错误

# ---------------------------------------------------------------------------
# 结果分类常量
# ---------------------------------------------------------------------------

KIND_SUCCESS = "success"            # 2xx/3xx 受理
KIND_TIMEOUT = "timeout"            # httpx.TimeoutException
KIND_NETWORK = "network"            # httpx.ConnectError / NetworkError
KIND_SERVER_ERROR = "server_error"  # 5xx（可重试）
KIND_AUTH_ERROR = "auth_error"      # 401/403（不重试，配置错误）
KIND_CLIENT_ERROR = "client_error"  # 其他 4xx（不重试，配置错误 + 缺失项）


@dataclass(frozen=True)
class RetryPolicy:
    """写回重试策略：次数 + 指数退避基数 + 可注入等待函数。

    :param sleeper: 退避等待函数（缺省 :func:`time.sleep`；测试注入以断言
        延迟序列而不真睡）。
    """

    max_retries: int = MAX_RETRIES
    backoff_base_s: float = DEFAULT_BACKOFF_BASE_S
    sleeper: Callable[[float], None] = time.sleep

    def delay_for(self, retry_index: int) -> float:
        """第 ``retry_index``（0-based）次重试前的等待：base × 2^retry_index。"""
        return self.backoff_base_s * (2 ** retry_index)


@dataclass
class PostExecution:
    """一次（组）POST 的执行结果：分类 + 尝试次数 + 退避序列 + 失败说明。

    本对象**不抛业务异常**：由调用方（itsm_client）据 ``kind`` / ``error_code``
    决定抛 DrcheckError 还是落失败清单——失败原因在此已完整成形。
    """

    kind: str
    response: httpx.Response | None
    attempts: int
    retries: int
    error_code: str
    message: str
    detail: str
    delays: list[float] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.kind == KIND_SUCCESS


@dataclass
class WritebackFailure:
    """一条写回失败：核查项 id + 失败原因 + 重试次数 + 幂等键（+ 留痕字段）。

    :meth:`to_ui_status` 是 UI 提示数据结构：状态条 / 失败清单面板直接渲染，
    不含任何凭据字段。
    """

    batch_no: str
    check_item_id: str
    idempotency_key: str
    error_code: str
    message: str
    retry_count: int = 0
    attempts: int = 0
    http_status: int = 0
    detail: str = ""
    failed_at: str = ""

    def to_ui_status(self) -> dict:
        """UI 提示数据结构（错误码带处置建议，凭据不入内）。"""
        return {
            "batch_no": self.batch_no,
            "check_item_id": self.check_item_id,
            "error_code": self.error_code,
            "title": describe(self.error_code),
            "message": self.message,
            "retry_count": self.retry_count,
            "attempts": self.attempts,
            "http_status": self.http_status,
            "idempotency_key": self.idempotency_key,
            "detail": self.detail,
            "failed_at": self.failed_at,
        }


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _response_detail(response: httpx.Response | None, limit: int = 200) -> str:
    """从响应体提取可公开的失败说明（detail/message/error 字段或截断文本）。

    一律经 :func:`mask_secret` 清洗：对端回显的凭据形态内容不入账、不入日志。
    """
    if response is None:
        return ""
    text = ""
    try:
        payload: Any = response.json()
        if isinstance(payload, dict):
            for key in ("detail", "message", "error_message", "error"):
                value = payload.get(key)
                if isinstance(value, str) and value.strip():
                    text = value.strip()
                    break
                if isinstance(value, dict):
                    inner = value.get("message") or value.get("detail")
                    if isinstance(inner, str) and inner.strip():
                        text = inner.strip()
                        break
        elif isinstance(payload, str):
            text = payload.strip()
    except ValueError:
        text = (response.text or "").strip()
    return mask_secret(text[:limit])


def _missing_items_text(response: httpx.Response | None) -> str:
    """4xx 的「缺失项」说明：优先响应的 missing_fields/missing 清单，否则 detail。"""
    if response is None:
        return "响应未列出缺失项"
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        for key in ("missing_fields", "missing", "required"):
            value = payload.get(key)
            if isinstance(value, list) and value:
                names = "、".join(str(item) for item in value)
                return f"缺失项：{names}"
        detail = _response_detail(response)
        if detail:
            return f"对端说明：{detail}"
    return "响应未列出缺失项"


def execute_post(
    client: httpx.Client,
    url: str,
    *,
    headers: dict,
    json_body: dict,
    policy: RetryPolicy,
    auth_env_names: tuple[str, ...] = (),
    on_attempt: Callable[[int, str, str], None] | None = None,
) -> PostExecution:
    """按重试分类执行一次 POST（本模块不抛业务异常，结果见 :class:`PostExecution`）。

    :param policy: 重试策略（次数 / 退避基数 / 等待函数）。
    :param auth_env_names: 401/403 时要列出的凭据环境变量名（配置错误清单）。
    :param on_attempt: 每次尝试后的钩子 ``(attempt, kind, detail)``，
        供步骤账 / 日志逐次留痕。

    分类规则（与 spec §7 写侧失败路径一致）：

    * 2xx/3xx → ``KIND_SUCCESS``（零重试）；
    * 401/403 → ``KIND_AUTH_ERROR``，不重试，``E_PERMISSION_MISSING`` + 变量名；
    * 其他 4xx → ``KIND_CLIENT_ERROR``，不重试，``E_WRITEBACK_NON_2XX`` + 缺失项；
    * 超时 / 连接失败 / 5xx → 可重试；退避 ``base × 2^n`` 秒，重试
      ``policy.max_retries`` 次后耗尽，显式标「失败（已重试 N 次）」。
    """
    delays: list[float] = []
    attempts = 0
    last_kind = KIND_NETWORK
    last_detail = ""
    last_response: httpx.Response | None = None

    while True:
        attempts += 1
        retryable = False
        try:
            response = client.post(url, json=json_body, headers=headers)
        except httpx.TimeoutException as exc:
            last_kind = KIND_TIMEOUT
            last_detail = f"请求超时（{type(exc).__name__}）"
            last_response = None
            retryable = True
        except (httpx.ConnectError, httpx.NetworkError) as exc:
            last_kind = KIND_NETWORK
            last_detail = f"网络连接失败（{type(exc).__name__}）"
            last_response = None
            retryable = True
        else:
            last_response = response
            status = response.status_code
            if 200 <= status < 400:
                return PostExecution(
                    kind=KIND_SUCCESS, response=response, attempts=attempts,
                    retries=attempts - 1, error_code="", message="", detail="",
                    delays=delays,
                )
            if status in (401, 403):
                names = "、".join(auth_env_names) or "（未登记）"
                return PostExecution(
                    kind=KIND_AUTH_ERROR, response=response, attempts=attempts, retries=0,
                    error_code=E_PERMISSION_MISSING,
                    message=f"ITSM 鉴权失败（HTTP {status}）：请检查环境变量 {names}；不重试",
                    detail=_response_detail(response),
                    delays=delays,
                )
            if 400 <= status < 500:
                return PostExecution(
                    kind=KIND_CLIENT_ERROR, response=response, attempts=attempts, retries=0,
                    error_code=E_WRITEBACK_NON_2XX,
                    message=f"写回未受理（HTTP {status}，配置错误，不重试）",
                    detail=_missing_items_text(response),
                    delays=delays,
                )
            last_kind = KIND_SERVER_ERROR
            peer_detail = _response_detail(response)
            last_detail = f"ITSM 服务端错误（HTTP {status}）" + (f"：{peer_detail}" if peer_detail else "")
            retryable = True

        if on_attempt is not None:
            on_attempt(attempts, last_kind, last_detail)
        if not retryable or attempts > policy.max_retries:
            break
        delay = policy.delay_for(attempts - 1)
        delays.append(delay)
        policy.sleeper(delay)

    exhausted = RETRY_EXHAUSTED_MARKER.format(n=policy.max_retries)
    return PostExecution(
        kind=last_kind, response=last_response, attempts=attempts,
        retries=attempts - 1, error_code=E_WRITEBACK_NON_2XX,
        message=f"{last_detail}；{exhausted}",
        detail=mask_secret(last_detail),
        delays=delays,
    )


class WritebackFailureList:
    """写回失败清单：累积失败条目，导出 csv / 文本供演练负责人带着原因去找人。

    导出列（任务契约四项 + 留痕附加项）：核查项 id / 失败原因 / 重试次数 /
    幂等键 / 批次号 / 错误码 / HTTP 状态 / 失败时刻。
    """

    FAILURE_CSV_COLUMNS: tuple[str, ...] = (
        "核查项id", "失败原因", "重试次数", "幂等键",
        "批次号", "错误码", "HTTP状态", "失败时刻", "对端说明",
    )

    def __init__(self) -> None:
        self._failures: list[WritebackFailure] = []

    def add(self, failure: WritebackFailure) -> None:
        self._failures.append(failure)

    def extend(self, failures: Iterable[WritebackFailure]) -> None:
        for failure in failures:
            self.add(failure)

    @property
    def failures(self) -> list[WritebackFailure]:
        return list(self._failures)

    def clear(self) -> None:
        self._failures.clear()

    def _rows(self) -> list[list[str]]:
        # 脱敏纪律：message / detail 中的对端回显已在 execute_post 边界
        # （_response_detail）掩码一次；导出时不再二次掩码——mask_secret 的
        # 贪婪匹配会把已掩码 token 之后的失败标记文案吃掉。
        rows: list[list[str]] = []
        for failure in self._failures:
            rows.append(
                [
                    failure.check_item_id,
                    failure.message,
                    str(failure.retry_count),
                    failure.idempotency_key,
                    failure.batch_no,
                    failure.error_code,
                    str(failure.http_status),
                    failure.failed_at or _now(),
                    failure.detail,
                ]
            )
        return rows

    def export_csv(self, out_path: str | Path) -> Path:
        """导出失败清单 csv（utf-8-sig，Excel 可直接打开）。"""
        path = Path(out_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(list(self.FAILURE_CSV_COLUMNS))
            for row in self._rows():
                writer.writerow(row)
        return path

    def export_text(self, out_path: str | Path) -> Path:
        """导出失败清单文本（逐条块状，供打印 / 粘贴进工作群）。"""
        path = Path(out_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            "# 灾备切换核查 写回失败清单",
            f"# 导出时刻：{_now()}",
            f"# 失败条数：{len(self._failures)}",
            "",
        ]
        for failure in self._failures:
            lines.append(f"- 核查项id：{failure.check_item_id}（批次 {failure.batch_no}）")
            lines.append(f"  失败原因：{failure.message}")
            lines.append(f"  重试次数：{failure.retry_count}")
            lines.append(f"  幂等键：{failure.idempotency_key}")
            lines.append(f"  错误码：{failure.error_code}（{describe(failure.error_code)}）")
            if failure.detail:
                lines.append(f"  对端说明：{failure.detail}")
            lines.append("")
        path.write_text("\n".join(lines), encoding="utf-8")
        return path


__all__ = [
    "MAX_RETRIES",
    "DEFAULT_BACKOFF_BASE_S",
    "RETRY_EXHAUSTED_MARKER",
    "E_WRITEBACK_NON_2XX",
    "E_PERMISSION_MISSING",
    "KIND_SUCCESS",
    "KIND_TIMEOUT",
    "KIND_NETWORK",
    "KIND_SERVER_ERROR",
    "KIND_AUTH_ERROR",
    "KIND_CLIENT_ERROR",
    "RetryPolicy",
    "PostExecution",
    "WritebackFailure",
    "WritebackFailureList",
    "execute_post",
]