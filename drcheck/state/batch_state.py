# -*- coding: utf-8 -*-
"""批次状态机：五主态 + 「待补证据」挂起态。

主态（落 ``batches.status``，只有这五个会被持久化）：

    未导入 → 切换中 → 核验中 → 已判定 → 已归档

挂起态「待补证据」**不是第六个主态**：它挂在「核验中」之下，由核查项的
结论派生——只要批次停在「核验中」且存在任一结论为「待补证据」的核查项，
:meth:`BatchStateMachine.effective_state` 就返回 :data:`HOLD_PENDING_EVIDENCE`，
供 UI 状态条显示「核验中 · 待补证据」；结论表与迁移规则表里也单列挂起行。

硬规则（spec §5 / plan §5）：

* 存在任一「待补证据」核查项时，批次**不得**进入「已判定」
  （:data:`E_INVALID_TRANSITION`，已登记错误码）；
* 挂起项被人工补齐（结论改掉）后挂起自动解除，无需显式跃迁；
* 归档前置三项缺一不得归档：核查项全部有结论、无挂起项、写回回执齐全
  （:data:`E_ARCHIVE_PRECONDITION`，新错误码，待主 Agent 登记）；
* 非法跃迁被拒**并记事件账**（``batch_transitions`` 表，拒绝行带错误码）。

状态迁移规则表落盘在 ``state_transitions``（表名 + 允许的源态 + 目标态 +
触发者），由 :meth:`BatchStateMachine.list_rules` 查询，供 UI 状态条与
结论报告引用。
"""

from __future__ import annotations

from dataclasses import dataclass

from ..core.errors import DrcheckError
from ..verify.verdict import VERDICT_MISSING
from .store import Store, TransitionEventRecord, TransitionRuleRecord

# ---------------------------------------------------------------------------
# 状态常量
# ---------------------------------------------------------------------------

STATE_NOT_IMPORTED = "未导入"
STATE_SWITCHING = "切换中"
STATE_VERIFYING = "核验中"
STATE_JUDGED = "已判定"
STATE_ARCHIVED = "已归档"

#: 挂起态：挂在「核验中」之下，由待补证据核查项派生，不持久化为第六主态。
HOLD_PENDING_EVIDENCE = "待补证据"

#: 五个主态（会被写进 batches.status 的全部取值）。
MAIN_STATES: tuple[str, ...] = (
    STATE_NOT_IMPORTED,
    STATE_SWITCHING,
    STATE_VERIFYING,
    STATE_JUDGED,
    STATE_ARCHIVED,
)

#: 全部状态（主态 + 挂起态），供 UI 渲染状态条。
ALL_STATES: tuple[str, ...] = MAIN_STATES + (HOLD_PENDING_EVIDENCE,)

# ---------------------------------------------------------------------------
# 新错误码（未登记于 core/errors.py，按约定用字符串码 raise，交主 Agent 统一登记）
# ---------------------------------------------------------------------------

#: 归档前置条件不满足（核查项全部有结论 / 无挂起项 / 写回回执齐全，缺一即拒）。
E_ARCHIVE_PRECONDITION = "E_ARCHIVE_PRECONDITION"


@dataclass(frozen=True)
class TransitionRule:
    """一条允许的状态迁移规则：源态 + 目标态 + 触发者 + 说明。"""

    from_state: str
    to_state: str
    trigger: str
    actor: str
    description: str = ""


#: 状态迁移表（唯一真源；构造状态机时灌入 state_transitions 表落盘）。
TRANSITION_RULES: tuple[TransitionRule, ...] = (
    TransitionRule(
        STATE_NOT_IMPORTED, STATE_SWITCHING, "import", "演练负责人",
        "投送切换手册与关键业务清单后进入切换中",
    ),
    TransitionRule(
        STATE_SWITCHING, STATE_VERIFYING, "switch_complete", "演练负责人",
        "切换动作完成，开始逐条核验",
    ),
    TransitionRule(
        STATE_VERIFYING, HOLD_PENDING_EVIDENCE, "evidence_missing", "系统",
        "存在待补证据核查项时自动挂起（批次仍停在核验中）",
    ),
    TransitionRule(
        HOLD_PENDING_EVIDENCE, STATE_VERIFYING, "evidence_filled", "演练负责人",
        "挂起项被人工补齐后解除挂起，回到核验中",
    ),
    TransitionRule(
        STATE_VERIFYING, STATE_JUDGED, "verify_complete", "演练负责人",
        "全部核验完成且无挂起项后方可判定（有待补证据项时拒绝）",
    ),
    TransitionRule(
        STATE_JUDGED, STATE_ARCHIVED, "archive", "演练负责人",
        "归档前置三项齐备后归档（缺结论 / 有挂起 / 回执缺任一即拒）",
    ),
)


def _rule_key(rule: TransitionRule) -> tuple[str, str, str]:
    return (rule.from_state, rule.to_state, rule.trigger)


_RULES_BY_KEY: dict[tuple[str, str, str], TransitionRule] = {
    _rule_key(r): r for r in TRANSITION_RULES
}


class BatchStateMachine:
    """批次状态机：校验迁移表 + 挂起规则 + 归档前置，并把事件落账。"""

    def __init__(self, store: Store) -> None:
        self.store = store
        # 规则表落盘（幂等灌入：已存在的规则零新增），供 UI / 报告查询。
        self.store.seed_transition_rules(
            [(r.from_state, r.to_state, r.trigger, r.actor, r.description) for r in TRANSITION_RULES]
        )

    # -- 查询接口 -----------------------------------------------------------

    def get_state(self, batch_no: str) -> str:
        """批次当前持久化状态（五主态之一）。"""
        return self.store.require_batch(batch_no).status

    def effective_state(self, batch_no: str) -> str:
        """批次有效状态：核验中且有待补证据项时返回挂起态「待补证据」。"""
        status = self.get_state(batch_no)
        if status == STATE_VERIFYING and self.has_pending_evidence(batch_no):
            return HOLD_PENDING_EVIDENCE
        return status

    def pending_items(self, batch_no: str) -> list[str]:
        """列出结论为「待补证据」的核查项编号。"""
        return [
            item.check_item_id
            for item in self.store.list_check_items(batch_no)
            if item.verdict == VERDICT_MISSING
        ]

    def has_pending_evidence(self, batch_no: str) -> bool:
        return bool(self.pending_items(batch_no))

    def list_rules(self) -> list[TransitionRuleRecord]:
        """查询落盘的状态迁移规则表（表名 + 源态 + 目标态 + 触发者）。"""
        return self.store.list_transition_rules()

    def list_events(self, batch_no: str) -> list[TransitionEventRecord]:
        """查询批次的迁移事件账（含被拒行与其错误码）。"""
        return self.store.list_transition_events(batch_no)

    def check_archive_preconditions(self, batch_no: str) -> tuple[bool, list[str]]:
        """归档前置三项检查：全部有结论 ∧ 无挂起项 ∧ 写回回执齐全。

        返回 ``(是否齐备, 缺项原因清单)``。批次内无核查项时前两项空真
        （「全部有结论」对空集成立），第三项同样空真。
        """
        reasons: list[str] = []
        items = self.store.list_check_items(batch_no)
        for item in items:
            if not item.verdict.strip():
                reasons.append(f"核查项 {item.check_item_id} 尚无结论")
            elif item.verdict == VERDICT_MISSING:
                reasons.append(f"核查项 {item.check_item_id} 处于待补证据（挂起未解除）")
        for item in items:
            if item.confirmed and self.store.find_receipt_by_check(batch_no, item.check_item_id) is None:
                reasons.append(f"核查项 {item.check_item_id} 已确认写回但无回执")
        return (not reasons), reasons

    # -- 迁移动作 -----------------------------------------------------------

    def transition(self, batch_no: str, to_state: str, trigger: str, actor: str = "") -> str:
        """执行一次状态迁移；成功返回迁移后的有效状态。

        拒绝路径一律先落事件账（带错误码）再抛 :class:`DrcheckError`：

        * 迁移表里没有这条（源态, 目标态, 触发者）→ ``E_INVALID_TRANSITION``；
        * 进入「已判定」但存在待补证据项 → ``E_INVALID_TRANSITION``；
        * 挂起 / 解除挂起与派生状态不符 → ``E_INVALID_TRANSITION``；
        * 归档前置三项缺一 → ``E_ARCHIVE_PRECONDITION``。
        """
        batch = self.store.require_batch(batch_no)  # 不存在 → E_BATCH_NOT_FOUND
        current = batch.status
        rule = _RULES_BY_KEY.get((current, to_state, trigger))

        if rule is None:
            pair_exists = any(
                r.from_state == current and r.to_state == to_state for r in TRANSITION_RULES
            )
            if pair_exists:
                allowed = "、".join(
                    f"{r.trigger}（{r.actor}）" for r in TRANSITION_RULES
                    if r.from_state == current and r.to_state == to_state
                )
                message = f"非法跃迁：{current}→{to_state} 的触发者不符，允许的是 {allowed}；收到 {trigger or '（空）'}"
            else:
                message = f"非法跃迁：{current}→{to_state} 不在状态迁移表内"
            self._log_rejected(batch_no, current, to_state, trigger, actor, "E_INVALID_TRANSITION")
            raise DrcheckError("E_INVALID_TRANSITION", message, detail=f"批次 {batch_no} 当前状态：{current}")

        # 挂起 / 解除挂起：与派生状态保持一致性校验。
        if to_state == HOLD_PENDING_EVIDENCE and not self.has_pending_evidence(batch_no):
            message = f"非法跃迁：批次 {batch_no} 没有待补证据核查项，无需挂起"
            self._log_rejected(batch_no, current, to_state, trigger, actor, "E_INVALID_TRANSITION")
            raise DrcheckError("E_INVALID_TRANSITION", message)
        if current == HOLD_PENDING_EVIDENCE and to_state == STATE_VERIFYING and self.has_pending_evidence(batch_no):
            pending = "、".join(self.pending_items(batch_no))
            message = f"非法跃迁：挂起项尚未补齐（{pending}），不能解除挂起"
            self._log_rejected(batch_no, current, to_state, trigger, actor, "E_INVALID_TRANSITION")
            raise DrcheckError("E_INVALID_TRANSITION", message)

        # 进入「已判定」：存在待补证据项即拒（硬规则）。
        if to_state == STATE_JUDGED:
            pending = self.pending_items(batch_no)
            if pending:
                message = (
                    f"非法跃迁：批次 {batch_no} 存在 {len(pending)} 个待补证据核查项"
                    f"（{('、'.join(pending))}），不得进入「已判定」"
                )
                self._log_rejected(batch_no, current, to_state, trigger, actor, "E_INVALID_TRANSITION")
                raise DrcheckError("E_INVALID_TRANSITION", message, detail="先补齐挂起项结论再判定。")

        # 进入「已归档」：前置三项缺一即拒。
        if to_state == STATE_ARCHIVED:
            ok, reasons = self.check_archive_preconditions(batch_no)
            if not ok:
                message = f"归档前置条件不满足：{('；'.join(reasons))}"
                self._log_rejected(batch_no, current, to_state, trigger, actor, E_ARCHIVE_PRECONDITION)
                raise DrcheckError(E_ARCHIVE_PRECONDITION, message, detail=f"批次 {batch_no}；逐项补齐后再归档。")

        # 落状态：挂起态不持久化（批次仍停在「核验中」），其余写 batches.status。
        if to_state != HOLD_PENDING_EVIDENCE:
            self.store.set_batch_status(batch_no, to_state)
        self.store.add_transition_event(batch_no, current, to_state, trigger, actor, result="ok")
        return self.effective_state(batch_no)

    def _log_rejected(
        self,
        batch_no: str,
        from_state: str,
        to_state: str,
        trigger: str,
        actor: str,
        error_code: str,
    ) -> None:
        """把被拒的跃迁记入事件账（带错误码），不静默。

        事件表只存「态 + 触发者 + 错误码」；拒绝原因的完整文本由
        :class:`DrcheckError` 的 message/detail 承载，交上层结构化日志。
        """
        self.store.add_transition_event(
            batch_no, from_state, to_state, trigger, actor,
            result="rejected", error_code=error_code,
        )