# -*- coding: utf-8 -*-
"""模型不可达降级（M2，task 29）。

演练当天隔离网或模型端点不通是常态。降级必须让演练能继续，但守住
**三不原则**（spec §8）：不出结论、不推进批次状态、不写回 ITSM。

* 触发条件与归因：连接失败 / 超时耗尽 / 5xx 重试耗尽（E_MODEL_UNREACHABLE）、
  结构长期不合规（E_MODEL_PROTOCOL_VIOLATION / E_MODEL_RESPONSE_MALFORMED）、
  配置错误（E_LLM_CONFIG_INVALID，4xx 不重试，同样不出结论）；
* 人工勾选模板：手册条目 → 建议查询方向 + 建议指标 + 建议表列 + 阈值来源，
  复用 :func:`output_contract.build_manual_checklist_ticket` 的完整模板；
  **模板只给方向不给结论**：全文不含任何「达标 / 不达标」字样；
* 状态保护：降级期间批次停在「核验中」——本模块从不调用状态机 transition；
  写回经注入的 write_back 回调，:class:`WriteBackGate` 在降级期间拒绝一切
  调用（出站 POST 次数为 0）；
* 降级原因与重试次数落结构化日志（core/logging_setup 的 batch_context 口径）
  与 UI 状态条数据结构（:meth:`DegradationReport.to_ui_status`，task 41 消费）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from ..core.logging_setup import batch_context, get_logger
from ..state.batch_state import STATE_VERIFYING
from .output_contract import build_manual_checklist_ticket

# ---- 新增错误码（字符串码，交主 Agent 登记进 ERROR_CODES） ----
E_DEGRADE_WRITEBACK_REFUSED = "E_DEGRADE_WRITEBACK_REFUSED"  # 降级期间写回被拒

# 降级原因分类（与网关错误码一一对应；UI 状态条与日志只认这些分类）
REASON_UNREACHABLE = "model_unreachable"        # 连接失败 / 超时耗尽 / 5xx 重试耗尽
REASON_PROTOCOL_VIOLATION = "protocol_violation"  # 结构长期不合规（重写用尽仍违规）
REASON_CONFIG_INVALID = "config_invalid"        # 4xx 配置错误（不重试，同样不出结论）

_GATEWAY_ERROR_TO_REASON: dict[str, str] = {
    "E_MODEL_UNREACHABLE": REASON_UNREACHABLE,
    "E_MODEL_PROTOCOL_VIOLATION": REASON_PROTOCOL_VIOLATION,
    "E_MODEL_RESPONSE_MALFORMED": REASON_PROTOCOL_VIOLATION,
    "E_LLM_CONFIG_INVALID": REASON_CONFIG_INVALID,
}

_RETRY_HINTS: dict[str, str] = {
    REASON_UNREACHABLE: (
        "模型端点不可达（连接失败/超时/5xx 重试耗尽）：待网络与端点恢复后重跑本批次核验；"
        "降级期间批次停在「核验中」，产品侧不出结论、不写回工单。"
    ),
    REASON_PROTOCOL_VIOLATION: (
        "模型输出结构长期不合规（重写次数用尽仍违规）：请核对模型版本与六字段输出协议后重试；"
        "降级期间批次停在「核验中」，产品侧不出结论、不写回工单。"
    ),
    REASON_CONFIG_INVALID: (
        "模型网关配置错误（4xx 不重试）：请核对 LLM_BASE_URL / LLM_API_KEY / LLM_MODEL 后重试；"
        "降级期间批次停在「核验中」，产品侧不出结论、不写回工单。"
    ),
}


def reason_for_error_code(error_code: str) -> str:
    """网关错误码 → 降级原因分类；未知错误码兜底归「模型不可达」。"""
    return _GATEWAY_ERROR_TO_REASON.get(error_code, REASON_UNREACHABLE)


def retry_hint_for(reason: str) -> str:
    """降级原因 → 重试提示（UI 状态条与日志共用口径）。"""
    return _RETRY_HINTS.get(reason, _RETRY_HINTS[REASON_UNREACHABLE])


@dataclass
class DegradationReport:
    """一次降级的结构化报告：原因 / 重试次数 / 重试提示 / 人工勾选模板清单。

    :param reason: 降级原因分类（REASON_* 之一）。
    :param attempts: 网关侧已用的尝试次数（含重试）。
    :param retry_hint: 重试提示（操作者知道为什么没有结论、什么时候能重试）。
    :param tickets: 人工勾选模板清单（每核查项一张；conclusion 恒为 None）。
    :param verdicts: 降级**不出结论**：本字段恒为空列表（保留字段以显式断言）。
    """

    reason: str
    attempts: int
    retry_hint: str
    tickets: list[dict] = field(default_factory=list)
    error_code: str = ""
    batch_no: str = ""
    verdicts: list[str] = field(default_factory=list)

    def to_ui_status(self) -> dict:
        """UI 状态条数据结构（task 41 消费）：不含凭据、不含结论。"""
        return {
            "state": "degraded",
            "batch_no": self.batch_no,
            "reason": self.reason,
            "attempts": self.attempts,
            "retry_hint": self.retry_hint,
            "error_code": self.error_code,
            "ticket_count": len(self.tickets),
            "verdict_count": len(self.verdicts),
        }

    def to_log_dict(self) -> dict:
        """结构化日志载荷：原因 / 尝试次数 / 模板数 / 错误码（无凭据、无全文）。"""
        return {
            "reason": self.reason,
            "attempts": self.attempts,
            "error_code": self.error_code,
            "ticket_count": len(self.tickets),
            "batch_no": self.batch_no,
        }


class WriteBackGate:
    """降级期间的写回门禁：写回一律经注入回调，降级中拒绝调用。

    放行条件（三者同时满足才计数并调用回调）：

    1. 控制器未处于降级状态；
    2. 批次状态为「核验中」（经真实状态机查询，不猜测）；
    3. 写回回调已注入（真实 ITSM 客户端属 task 12，集成由主 Agent 接线）。

    任一不满足 → 返回拒绝记录（带 :data:`E_DEGRADE_WRITEBACK_REFUSED`），
    注入回调一次都不会被调用（出站 POST 次数为 0）。
    """

    def __init__(self, controller: "DegradeController") -> None:
        self._controller = controller
        self.outbound_calls = 0
        self.refusals: list[dict] = []

    @property
    def outbound_count(self) -> int:
        """实际出站调用次数（降级用例断言为 0）。"""
        return self.outbound_calls

    def submit(self, payload: dict) -> dict:
        """提交一次写回；被拒时返回拒绝记录，放行时调用注入回调。"""
        controller = self._controller
        if controller.degraded:
            return self._refuse(payload, "降级期间拒绝写回：不出结论、不推进批次状态、不写回 ITSM")
        machine = controller.machine
        if machine is not None:
            state = machine.get_state(controller.batch_no)
            if state != STATE_VERIFYING:
                return self._refuse(payload, f"批次状态为「{state}」而非「核验中」，拒绝写回")
        if controller.write_back is None:
            return self._refuse(payload, "写回回调未注入：不静默丢弃，显式拒绝")
        self.outbound_calls += 1
        return controller.write_back(payload)

    def _refuse(self, payload: dict, reason: str) -> dict:
        refusal = {
            "accepted": False,
            "error_code": E_DEGRADE_WRITEBACK_REFUSED,
            "reason": reason,
            "check_item_id": str(payload.get("check_item_id", "")),
        }
        self.refusals.append(refusal)
        get_logger("degrade").warning(
            "写回被拒：%s（check_item_id=%s）", reason, refusal["check_item_id"]
        )
        return refusal


class DegradeController:
    """降级编排器：模板生成 + 写回门禁 + 结构化日志。

    本控制器**从不**调用状态机 transition、**从不**直接调用写回回调
    （写回必须过 :class:`WriteBackGate`），从构造上保证三不原则。

    :param batch_no: 当前批次号。
    :param machine: 批次状态机（state/batch_state.BatchStateMachine；可缺省，
        缺省时门禁跳过状态核对，仅按降级状态拒绝）。
    :param write_back: 注入的写回回调 ``callback(payload) -> dict``；
        真实 ITSM 客户端属 task 12，测试用计数替身。
    :param operator: 操作者（落日志上下文）。
    """

    def __init__(
        self,
        *,
        batch_no: str,
        machine: Any | None = None,
        write_back: Callable[[dict], dict] | None = None,
        operator: str = "system",
    ) -> None:
        self.batch_no = batch_no
        self.machine = machine
        self.write_back = write_back
        self.operator = operator
        self._degraded = False
        self.reports: list[DegradationReport] = []
        self.gate = WriteBackGate(self)

    # ---- 状态查询 ----

    @property
    def degraded(self) -> bool:
        """是否处于降级期间（写回门禁据此拒绝）。"""
        return self._degraded

    # ---- 降级主入口 ----

    def handle_unreachable(
        self,
        *,
        error_code: str,
        message: str = "",
        attempts: int = 0,
        check_items: list[Any] | None = None,
        manual_items_by_no: dict[str, Any] | None = None,
        thresholds: Any | None = None,
        violations: list[Any] | None = None,
    ) -> DegradationReport:
        """模型不可达/协议违规用尽 → 生成人工勾选模板并落结构化日志。

        :param error_code: 网关错误码（E_MODEL_UNREACHABLE 等）。
        :param attempts: 已用尝试次数（落报告与日志）。
        :param check_items: 本批次待人工取证的核查项（ingest.CheckItem 列表）。
        :param manual_items_by_no: 手册条目号 → ManualItem（建议方向用）。
        :param thresholds: 运行时阈值（max_ts 方向附业务截止时间）。
        :param violations: 协议违规列表（进模板的违规摘要）。
        """
        reason = _GATEWAY_ERROR_TO_REASON.get(error_code, REASON_UNREACHABLE)
        tickets = [
            build_manual_checklist_ticket(
                violations or [],
                str(getattr(item, "check_item_id", "") or ""),
                manual_item=(manual_items_by_no or {}).get(str(getattr(item, "manual_item_no", "") or "")),
                check_item=item,
                thresholds=thresholds,
                reason=reason,
                attempts=attempts,
            )
            for item in (check_items or [])
        ]
        self._degraded = True
        report = DegradationReport(
            reason=reason,
            attempts=attempts,
            retry_hint=_RETRY_HINTS[reason],
            tickets=tickets,
            error_code=error_code,
            batch_no=self.batch_no,
            verdicts=[],  # 降级不出结论：结论列表恒空
        )
        self.reports.append(report)
        with batch_context(
            batch_no=self.batch_no,
            error_code=error_code,
            operator=self.operator,
        ):
            get_logger("degrade").warning(
                "模型降级：reason=%s attempts=%s tickets=%d message=%s",
                reason, attempts, len(tickets), message,
            )
        return report


__all__ = [
    "E_DEGRADE_WRITEBACK_REFUSED",
    "REASON_CONFIG_INVALID",
    "REASON_PROTOCOL_VIOLATION",
    "REASON_UNREACHABLE",
    "DegradationReport",
    "DegradeController",
    "WriteBackGate",
    "reason_for_error_code",
    "retry_hint_for",
]
