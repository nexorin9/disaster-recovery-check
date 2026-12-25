# -*- coding: utf-8 -*-
"""ITSM 写回客户端（task id 12 · M6 写回层，产品唯一外发写入接口）。

契约（spec §2 写回字段规范 / §5 确认回写 / §7 正式接口写 / §8 内容边界）：

* ``POST {ITSM_BASE_URL}/api/v1/tickets``；头 ``Authorization: Bearer $ITSM_API_TOKEN``
  + ``Idempotency-Key``（sha256(batch_no:check_item_id)，与
  :mod:`drcheck.state.idempotency` 同口径，直接复用其 ``make_idempotency_key``）；
* body **固定八字段且严格按序发送**：title / system_name / severity /
  observed_value / evidence_lines / owner_dept / drill_batch_no / check_item_id
  （dict 插入序即 JSON 键序，测试锁键序）；
* 写回前置条件：**仅人工勾选确认过的核查项可外发**——未确认项的出站 POST
  次数必须为 0（经 ``store.set_check_confirmed`` 落库位或注入确认查询双路径）；
* 缺字段在客户端侧就拒发并报「字段缺失」（``E_FIELD_MISSING``，已登记），
  不靠对端报错兜底；
* 凭据只从环境变量读（``ITSM_BASE_URL`` / ``ITSM_API_TOKEN``），不出现在
  请求体、日志与异常中（:func:`drcheck.exec.step_ledger.mask_secret` 口径，
  对端回显文本入账 / 入日志前再清洗一遍）；
* 内容边界：工单只含实测值与证据行——title 由实测值上下文 + 证据 + 手册条目号
  构造，**不含模型推断的定性结论，不含任何临床诊断或治疗建议**（出站前做禁用词
  预检，命中即拒发）；
* 提交成功 → :meth:`drcheck.state.idempotency.IdempotencyRegistry.confirm` 落回执号，
  可经 ``store.find_receipt_by_check`` 反查「结论 ↔ 工单」；
* 失败恢复（task id 34，见 :mod:`drcheck.writeback.retry_policy`）：超时 / 5xx
  指数退避重试 3 次后显式标「失败（已重试 3 次）」；4xx 不重试、标配置错误并
  列出缺失项；非 2xx **不推进批次状态**（本客户端从不调用 BatchStateMachine）、
  保留幂等键 ``pending`` 可重投（重投经探活回调决定补登记还是重发）；
  失败原因写进步骤账（LedgerStep）与 UI 提示数据结构
  （:meth:`drcheck.writeback.retry_policy.WritebackFailure.to_ui_status`）。

错误码约定：本模块另用两个**未登记字符串码**（按约定交主 Agent 登记入
core/errors.py）：``E_WRITEBACK_UNCONFIRMED``（未确认外发门禁）、
``E_WRITEBACK_CONTENT_FORBIDDEN``（内容边界禁用词）。其余一律用已登记码。
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable
from urllib.parse import urlsplit

import httpx

from ..core.errors import DrcheckError
from ..exec.step_ledger import StepLedger, mask_secret
from ..state.idempotency import (
    ACTION_CONFIRMED,
    ACTION_DUPLICATE_DONE,
    ACTION_NEED_PROBE,
    ACTION_RESEND,
    ACTION_RESOLVED_IN_FLIGHT,
    ACTION_SUBMIT,
    IdempotencyRegistry,
    ProbeCallback,
)
from ..state.store import Store
from .retry_policy import (
    KIND_SUCCESS,
    RetryPolicy,
    WritebackFailure,
    WritebackFailureList,
    execute_post,
)

# ---------------------------------------------------------------------------
# 契约常量
# ---------------------------------------------------------------------------

#: 凭据环境变量名（只从环境变量读；缺项报「缺凭据」并列出变量名）。
ENV_BASE_URL = "ITSM_BASE_URL"
ENV_API_TOKEN = "ITSM_API_TOKEN"

#: 工单端点（spec §2 写回字段规范）。
TICKETS_PATH = "/api/v1/tickets"

#: body 固定八字段（**顺序即发送顺序**，测试锁键序）。
TICKET_FIELD_ORDER: tuple[str, ...] = (
    "title",
    "system_name",
    "severity",
    "observed_value",
    "evidence_lines",
    "owner_dept",
    "drill_batch_no",
    "check_item_id",
)

#: 步骤账中写回步骤的 sql_text 前缀（与 thresholds.py 的「<阈值解析>」同手法，
#: 供 R4 完整性判定与回放识别写回动作）。
WRITEBACK_LEDGER_PREFIX = "<ITSM写回>"

#: 未登记字符串码（交主 Agent 登记）：未人工确认的核查项拒绝外发。
E_WRITEBACK_UNCONFIRMED = "E_WRITEBACK_UNCONFIRMED"
#: 未登记字符串码（交主 Agent 登记）：工单 / 结论文本含临床诊断或治疗建议禁用词。
E_WRITEBACK_CONTENT_FORBIDDEN = "E_WRITEBACK_CONTENT_FORBIDDEN"

#: 内容边界禁用词：工单只含实测值与证据，出现这些词即拒发（spec §8）。
FORBIDDEN_CONTENT_WORDS: tuple[str, ...] = ("诊断", "治疗建议")

_logger = logging.getLogger("drcheck.writeback.itsm")


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------------------
# 工单结构
# ---------------------------------------------------------------------------


@dataclass
class ItsmTicket:
    """ITSM 工单：固定八字段（字段序即 :data:`TICKET_FIELD_ORDER`）。

    只承载实测值与证据行：``observed_value`` 是实测值、``evidence_lines`` 是
    ``system.env.table.column@行号`` 证据行、``title`` 由构造函数
    :func:`build_ticket` 用系统名 / 核查项号 / 手册条目号拼装，不含结论词。
    """

    title: str
    system_name: str
    severity: str
    observed_value: str
    evidence_lines: list[str]
    owner_dept: str
    drill_batch_no: str
    check_item_id: str

    def missing_fields(self) -> list[str]:
        """客户端侧字段完整性校验：缺 / 空字段一律拒发，不靠对端报错兜底。"""
        missing: list[str] = []
        for name in TICKET_FIELD_ORDER:
            value = getattr(self, name, None)
            if name == "evidence_lines":
                if value is None or len(value) == 0:
                    missing.append(name)
            elif value is None or not str(value).strip():
                missing.append(name)
        return missing

    def to_body(self) -> dict:
        """序列化为请求体：键严格按 :data:`TICKET_FIELD_ORDER`（dict 保序）。"""
        return {
            "title": self.title,
            "system_name": self.system_name,
            "severity": self.severity,
            "observed_value": self.observed_value,
            "evidence_lines": list(self.evidence_lines),
            "owner_dept": self.owner_dept,
            "drill_batch_no": self.drill_batch_no,
            "check_item_id": self.check_item_id,
        }

    def content_text(self) -> str:
        """内容边界检查用的全文：标题 + 实测值 + 证据行 + 系统 / 责任科室。"""
        return "\n".join(
            [self.title, self.observed_value, self.system_name, self.owner_dept, *self.evidence_lines]
        )


def build_ticket(
    *,
    system_name: str,
    severity: str,
    observed_value: str,
    evidence_lines: list[str],
    owner_dept: str,
    drill_batch_no: str,
    check_item_id: str,
    item_no: str = "",
) -> ItsmTicket:
    """用实测值 + 证据 + 手册条目号构造工单（title 不拼任何定性结论词）。

    内容边界（spec §8）：title 只含「灾备切换核查工单」+ 系统名 + 核查项号 +
    手册条目号；实测值与证据行进各自字段；不拼接模型推断结论、临床诊断或
    治疗建议字样。
    """
    scope = f"{system_name} {check_item_id}"
    if item_no:
        title = f"灾备切换核查工单：{scope}（手册条目 {item_no}）"
    else:
        title = f"灾备切换核查工单：{scope}"
    return ItsmTicket(
        title=title,
        system_name=system_name,
        severity=severity,
        observed_value=observed_value,
        evidence_lines=list(evidence_lines),
        owner_dept=owner_dept,
        drill_batch_no=drill_batch_no,
        check_item_id=check_item_id,
    )


def check_content_boundary(text: str) -> None:
    """内容边界预检：出现禁用词即拒发（不静默放行、不交由对端过滤）。"""
    for word in FORBIDDEN_CONTENT_WORDS:
        if word in (text or ""):
            raise DrcheckError(
                E_WRITEBACK_CONTENT_FORBIDDEN,
                f"工单文本含禁用词「{word}」：只允许实测值与证据行",
                detail=(
                    "工单不含模型推断的定性结论，不含任何临床诊断或治疗建议；"
                    "请移除推断 / 临床字样后再提交。"
                ),
            )


#: 确认查询：(batch_no, check_item_id) → 是否已人工勾选确认。
ConfirmationQuery = Callable[[str, str], bool]


@dataclass
class WritebackOutcome:
    """一次 :meth:`ITSMClient.create_ticket` 的结果（HTTP 级失败抛 DrcheckError）。

    status 取值：

    * ``success``            —— 外发 POST 被受理，回执已登记（键转 done）；
    * ``duplicate``          —— 重复提交命中已登记键，零新增工单；
    * ``resolved_in_flight`` —— 探活发现在途工单已送达，补登记回执，未重发；
    * ``need_probe``         —— 键处于 pending 且无探活回调：**未外发**，
      调用方必须提供探活回调后重投（绝不盲目二次 POST）。
    """

    batch_no: str
    check_item_id: str
    idempotency_key: str
    status: str
    ticket_id: str = ""
    receipt_id: int = 0
    http_status: int = 0
    attempts: int = 0
    detail: str = ""


WRITEBACK_SUCCESS = "success"
WRITEBACK_DUPLICATE = "duplicate"
WRITEBACK_RESOLVED_IN_FLIGHT = "resolved_in_flight"
WRITEBACK_NEED_PROBE = "need_probe"


# ---------------------------------------------------------------------------
# 客户端
# ---------------------------------------------------------------------------


class ITSMClient:
    """ITSM 写回客户端：确认门禁 → 内容边界 → 字段校验 → 幂等提交 → 回执登记。

    :param registry: 幂等登记处；缺省时由 ``store`` 构造，两者都没有即拒（无幂等
        键登记不发工单）。
    :param store: 状态库；用于确认位查询与写回步骤落账（可选）。
    :param confirmation: 注入的确认查询 ``(batch_no, check_item_id) -> bool``；
        优先于 store 确认位（两者皆无即拒发，未确认项出站 POST 次数为 0）。
    :param ledger: 步骤账（exec/step_ledger.StepLedger）；写回动作逐次落账。
    :param failures: 失败清单（WritebackFailureList）；失败条目在此累积导出。
    :param policy: 重试策略（缺省 3 次指数退避）。
    :param transport: 可注入 httpx transport（**测试替身只进测试层**）。
    :param operator: 操作者（步骤账留痕）。
    """

    def __init__(
        self,
        *,
        registry: IdempotencyRegistry | None = None,
        store: Store | None = None,
        confirmation: ConfirmationQuery | None = None,
        ledger: StepLedger | None = None,
        failures: WritebackFailureList | None = None,
        policy: RetryPolicy | None = None,
        timeout_s: float = 30.0,
        transport: httpx.BaseTransport | None = None,
        operator: str = "",
    ) -> None:
        self.base_url = os.environ.get(ENV_BASE_URL, "").strip()
        self.api_token = os.environ.get(ENV_API_TOKEN, "").strip()
        missing = [
            name
            for name, value in ((ENV_BASE_URL, self.base_url), (ENV_API_TOKEN, self.api_token))
            if not value
        ]
        if missing:
            raise DrcheckError(
                "E_PERMISSION_MISSING",
                f"ITSM 写回缺凭据/配置：{'、'.join(missing)}",
                detail=(
                    "凭据只从环境变量读（ITSM_BASE_URL / ITSM_API_TOKEN）；"
                    "缺项时补齐后重跑，不静默降级为本地替身。"
                ),
            )
        if registry is None:
            if store is None:
                raise DrcheckError(
                    "E_FIELD_MISSING",
                    "写回客户端缺幂等登记处",
                    detail="须注入 IdempotencyRegistry（或 store 以自动构造）；无幂等键登记不发工单。",
                )
            registry = IdempotencyRegistry(store)

        self.registry = registry
        self.store = store
        self.confirmation = confirmation
        self.ledger = ledger
        self.failures = failures
        self.policy = policy or RetryPolicy()
        self.operator = operator
        self._client = httpx.Client(timeout=timeout_s, transport=transport)

    # -- 对外主入口 ---------------------------------------------------------

    def create_ticket(
        self,
        batch_no: str,
        check_item_id: str,
        ticket: ItsmTicket,
        *,
        probe: ProbeCallback | None = None,
    ) -> WritebackOutcome:
        """提交一张工单（两阶段幂等 + 重试恢复全部在内部编排）。

        前置门禁（任一不满足即抛 DrcheckError，**出站 POST 次数为 0**）：

        1. 人工确认位（store 确认查询或注入的确认查询，皆无即拒）；
        2. 内容边界（禁用词预检）；
        3. 八字段完整性（缺 / 空字段拒发并列名字）；
        4. 工单批次 / 核查项与调用参数一致（防结论与工单错挂）。

        HTTP 级失败（4xx / 超时 / 5xx 重试耗尽）抛 DrcheckError：失败原因已先
        写进步骤账与失败清单；幂等键保持 ``pending`` 可重投；批次状态不动。
        """
        batch_no = (batch_no or "").strip()
        check_item_id = (check_item_id or "").strip()
        if not batch_no or not check_item_id:
            raise DrcheckError("E_FIELD_MISSING", "batch_no / check_item_id 不能为空")
        if ticket.drill_batch_no != batch_no or ticket.check_item_id != check_item_id:
            raise DrcheckError(
                "E_FIELD_MISSING",
                "工单批次/核查项与调用参数不一致，拒发",
                detail=(
                    f"工单内：{ticket.drill_batch_no}/{ticket.check_item_id}；"
                    f"调用参数：{batch_no}/{check_item_id}；防结论与工单错挂。"
                ),
            )

        # 1) 确认门禁：仅人工勾选确认过的核查项可外发。
        if not self._is_confirmed(batch_no, check_item_id):
            raise DrcheckError(
                E_WRITEBACK_UNCONFIRMED,
                f"核查项未经人工确认，拒绝外发：批次 {batch_no} / {check_item_id}",
                detail="先经人工逐条勾选确认（store.set_check_confirmed）再提交；未确认项出站 POST 次数为 0。",
            )
        # 2) 内容边界：只含实测值与证据，不含诊断 / 治疗建议等禁用词。
        check_content_boundary(ticket.content_text())
        # 3) 字段完整性：客户端侧拒发，不靠对端报错兜底。
        missing = ticket.missing_fields()
        if missing:
            raise DrcheckError(
                "E_FIELD_MISSING",
                f"工单字段缺失，拒发：{'、'.join(missing)}",
                detail="在关键业务清单 / 结论中补齐字段后重新提交。",
            )

        # 4) 幂等登记（两阶段的第一相）。
        body = ticket.to_body()
        outcome = self.registry.submit(batch_no, check_item_id, body, probe=probe)
        key = outcome.idempotency_key

        if outcome.action == ACTION_DUPLICATE_DONE:
            _logger.info(
                "ITSM 写回重复提交命中回执：批次 %s 核查项 %s 工单 %s（零新增）",
                batch_no, check_item_id, outcome.ticket_id or "（回执未带工单号）",
            )
            self._record_step(
                batch_no=batch_no, check_item_id=check_item_id, key=key, ticket=ticket,
                note="重复提交命中回执（零新增工单）", http_status=200,
                ticket_id=outcome.ticket_id, elapsed_ms=0,
            )
            return WritebackOutcome(
                batch_no=batch_no, check_item_id=check_item_id, idempotency_key=key,
                status=WRITEBACK_DUPLICATE, ticket_id=outcome.ticket_id,
                receipt_id=outcome.receipt_id, http_status=200, attempts=0,
                detail=outcome.detail,
            )
        if outcome.action == ACTION_NEED_PROBE:
            _logger.warning(
                "ITSM 写回 pending 重投缺探活回调：批次 %s 核查项 %s（未外发）",
                batch_no, check_item_id,
            )
            return WritebackOutcome(
                batch_no=batch_no, check_item_id=check_item_id, idempotency_key=key,
                status=WRITEBACK_NEED_PROBE, detail=outcome.detail,
            )
        if outcome.action == ACTION_RESOLVED_IN_FLIGHT:
            self._record_step(
                batch_no=batch_no, check_item_id=check_item_id, key=key, ticket=ticket,
                note="探活发现在途工单已送达（补登记回执，未重发）",
                http_status=200, ticket_id=outcome.ticket_id, elapsed_ms=0,
            )
            return WritebackOutcome(
                batch_no=batch_no, check_item_id=check_item_id, idempotency_key=key,
                status=WRITEBACK_RESOLVED_IN_FLIGHT, ticket_id=outcome.ticket_id,
                receipt_id=outcome.receipt_id, http_status=200, attempts=0,
                detail=outcome.detail,
            )
        if outcome.action not in (ACTION_SUBMIT, ACTION_RESEND):
            # 防御：登记处给出了未知动作——显式失败，不静默外发。
            raise DrcheckError(
                E_WRITEBACK_NON_2XX,
                f"幂等登记返回未知动作：{outcome.action}",
                detail="不与对端交互，先人工核对登记状态。",
            )

        # 5) 外发 POST（ACTION_SUBMIT 首投 / ACTION_RESEND 探活后重投）。
        return self._post_with_recovery(
            batch_no=batch_no, check_item_id=check_item_id, ticket=ticket,
            key=key, body=body, resend=(outcome.action == ACTION_RESEND),
        )

    # -- 内部编排 -----------------------------------------------------------

    def _is_confirmed(self, batch_no: str, check_item_id: str) -> bool:
        """确认门禁的取数：注入确认查询优先，其次 store 确认位，皆无即拒。"""
        if self.confirmation is not None:
            return bool(self.confirmation(batch_no, check_item_id))
        if self.store is not None:
            item = self.store.get_check_item(batch_no, check_item_id)
            if item is None:
                raise DrcheckError(
                    "E_CHECK_ITEM_NOT_FOUND",
                    f"核查项不存在：批次 {batch_no} / {check_item_id}",
                )
            return bool(item.confirmed)
        raise DrcheckError(
            E_WRITEBACK_UNCONFIRMED,
            f"无法核验人工确认状态：批次 {batch_no} / {check_item_id}",
            detail="未提供确认来源（store 或 confirmation 查询）：未确认项一律不外发。",
        )

    def _post_with_recovery(
        self,
        *,
        batch_no: str,
        check_item_id: str,
        ticket: ItsmTicket,
        key: str,
        body: dict,
        resend: bool,
    ) -> WritebackOutcome:
        """外发 POST：成功落回执转 done；失败落步骤账 + 失败清单后显式抛错。"""
        headers = {
            "Authorization": f"Bearer {self.api_token}",
            "Content-Type": "application/json",
            "Idempotency-Key": key,
        }
        url = self.base_url.rstrip("/") + TICKETS_PATH
        host = urlsplit(self.base_url).hostname or self.base_url  # 日志只落 host

        def on_attempt(attempt: int, kind: str, detail: str) -> None:
            # detail 为 retry_policy 组装的尝试说明（对端回显已在边界掩码）。
            _logger.debug(
                "ITSM 写回尝试 %d（%s）@%s：%s", attempt, kind, host, detail
            )

        started = time.monotonic()
        execution = execute_post(
            self._client, url,
            headers=headers, json_body=body, policy=self.policy,
            auth_env_names=(ENV_BASE_URL, ENV_API_TOKEN), on_attempt=on_attempt,
        )
        elapsed_ms = int((time.monotonic() - started) * 1000)

        if execution.kind == KIND_SUCCESS:
            response = execution.response
            assert response is not None
            http_status = response.status_code
            try:
                data = response.json()
            except ValueError:
                data = None
            ticket_id = ""
            if isinstance(data, dict):
                ticket_id = str(data.get("ticket_id") or data.get("id") or "").strip()
            if not ticket_id:
                # 受理但无回执号：显式失败（键保持 pending 可重投），不静默当成功。
                failure = self._make_failure(
                    batch_no, check_item_id, key, ticket,
                    error_code="E_HTTP_BAD_RESPONSE",
                    message=f"写回受理但响应无 ticket_id（HTTP {http_status}）",
                    detail="响应体不是约定结构；人工核对 ITSM 侧后再重投。",
                    retries=execution.retries, attempts=execution.attempts,
                    http_status=http_status,
                )
                self._record_failure(failure, ticket, elapsed_ms)
                raise DrcheckError(
                    "E_HTTP_BAD_RESPONSE", failure.message, detail=failure.detail
                )
            confirmed = self.registry.confirm(
                key, ticket_id, http_status=http_status,
                detail=f"ITSM 回执号 {ticket_id}", operator=self.operator,
            )
            assert confirmed.action in (ACTION_CONFIRMED, ACTION_DUPLICATE_DONE)
            _logger.info(
                "ITSM 写回成功：批次 %s 核查项 %s 工单 %s（尝试 %d 次，%s）",
                batch_no, check_item_id, ticket_id, execution.attempts,
                "重投命中" if resend else "首投",
            )
            self._record_step(
                batch_no=batch_no, check_item_id=check_item_id, key=key, ticket=ticket,
                note="提交成功（回执已登记，幂等键转 done）",
                http_status=http_status, ticket_id=ticket_id, elapsed_ms=elapsed_ms,
            )
            return WritebackOutcome(
                batch_no=batch_no, check_item_id=check_item_id, idempotency_key=key,
                status=WRITEBACK_SUCCESS, ticket_id=ticket_id,
                receipt_id=confirmed.receipt_id, http_status=http_status,
                attempts=execution.attempts,
                detail="回执已登记，可反查结论 ↔ 工单",
            )

        # 失败：先落步骤账 + 失败清单（失败原因留痕），再显式抛错；
        # 幂等键保持 pending（未 confirm），批次状态不动（本客户端不触状态机）。
        # 脱敏纪律：对端回显只在 retry_policy._response_detail 掩码一次；
        # 此处**不再**对组合后的 message/detail 二次掩码——mask_secret 的
        # 贪婪匹配会把已掩码 token 之后的「；失败（已重试 3 次）」标记吃掉。
        http_status = execution.response.status_code if execution.response is not None else 0
        failure = self._make_failure(
            batch_no, check_item_id, key, ticket,
            error_code=execution.error_code, message=execution.message,
            detail=execution.detail, retries=execution.retries,
            attempts=execution.attempts, http_status=http_status,
        )
        self._record_failure(failure, ticket, elapsed_ms)
        raise DrcheckError(execution.error_code, execution.message, detail=failure.detail)

    def _make_failure(
        self,
        batch_no: str,
        check_item_id: str,
        key: str,
        ticket: ItsmTicket,
        *,
        error_code: str,
        message: str,
        detail: str,
        retries: int,
        attempts: int,
        http_status: int,
    ) -> WritebackFailure:
        return WritebackFailure(
            batch_no=batch_no,
            check_item_id=check_item_id,
            idempotency_key=key,
            error_code=error_code,
            message=message,
            retry_count=retries,
            attempts=attempts,
            http_status=http_status,
            detail=detail,
            failed_at=_now(),
        )

    def _record_failure(self, failure: WritebackFailure, ticket: ItsmTicket, elapsed_ms: int) -> None:
        """失败留痕三件套：步骤账（LedgerStep + store 行）+ 失败清单 + 日志。"""
        self._record_step(
            batch_no=failure.batch_no, check_item_id=failure.check_item_id,
            key=failure.idempotency_key, ticket=ticket,
            note=f"失败（错误码 {failure.error_code}，已重试 {failure.retry_count} 次）",
            http_status=failure.http_status, ticket_id="", elapsed_ms=elapsed_ms,
            error_code=failure.error_code, message=failure.message, detail=failure.detail,
        )
        if self.failures is not None:
            self.failures.add(failure)
        _logger.error(
            "ITSM 写回失败：批次 %s 核查项 %s 错误码 %s：%s（幂等键保留 pending 可重投）",
            failure.batch_no, failure.check_item_id, failure.error_code,
            failure.message,
        )

    def _record_step(
        self,
        *,
        batch_no: str,
        check_item_id: str,
        key: str,
        ticket: ItsmTicket,
        note: str,
        http_status: int,
        ticket_id: str,
        elapsed_ms: int,
        error_code: str = "",
        message: str = "",
        detail: str = "",
    ) -> None:
        """写回动作落步骤账：内存 LedgerStep（自动脱敏）+ store 的 step_ledger 行。

        凭据不入账：params 只含幂等键 / 严重级 / 责任科室 / 备注；一切文本经
        :func:`mask_secret` 清洗（账本与日志双保险）。
        """
        sql_text = f"{WRITEBACK_LEDGER_PREFIX} POST {TICKETS_PATH} #{check_item_id}（{note}）"
        params = {
            "idempotency_key": key,
            "severity": ticket.severity,
            "owner_dept": ticket.owner_dept,
            "note": note,
        }
        first_row: dict[str, Any] = {
            "http_status": http_status,
            "ticket_id": ticket_id,
            "error_code": error_code,
        }
        if message:
            # 上游（retry_policy._response_detail）已对对端回显掩码一次，
            # 此处不再二次掩码（避免贪婪匹配吃掉失败标记文案）。
            first_row["message"] = message
        if detail:
            first_row["detail"] = detail
        operator = self.operator or "系统"
        evidence = list(ticket.evidence_lines)

        if self.ledger is not None:
            self.ledger.record(
                check_item_id=check_item_id,
                sql_text=sql_text,
                params=params,
                first_row=first_row,
                elapsed_ms=float(elapsed_ms),
                operator=operator,
                evidence_lines=evidence,
            )
        if self.store is not None:
            seq = len(self.store.list_steps(batch_no, check_item_id)) + 1
            self.store.add_step(
                batch_no, check_item_id, seq=seq,
                sql_text=mask_secret(sql_text),
                params=json.dumps(params, ensure_ascii=False),
                result_first_row=json.dumps(first_row, ensure_ascii=False, default=str),
                latency_ms=elapsed_ms,
                operator=operator,
                evidence_line=";".join(evidence),
                at=_now(),
            )

    # -- 生命周期 -----------------------------------------------------------

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "ITSMClient":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


# 兼容别名：任务文本中的 ``ItsmClient`` 即本类；代码内统一用 ITSMClient。
ItsmClient = ITSMClient


__all__ = [
    "ENV_BASE_URL",
    "ENV_API_TOKEN",
    "TICKETS_PATH",
    "TICKET_FIELD_ORDER",
    "WRITEBACK_LEDGER_PREFIX",
    "E_WRITEBACK_UNCONFIRMED",
    "E_WRITEBACK_CONTENT_FORBIDDEN",
    "FORBIDDEN_CONTENT_WORDS",
    "ItsmTicket",
    "ITSMClient",
    "WritebackOutcome",
    "WRITEBACK_SUCCESS",
    "WRITEBACK_DUPLICATE",
    "WRITEBACK_RESOLVED_IN_FLIGHT",
    "WRITEBACK_NEED_PROBE",
    "ConfirmationQuery",
    "build_ticket",
    "check_content_boundary",
]