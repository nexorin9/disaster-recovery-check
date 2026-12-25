# -*- coding: utf-8 -*-
"""幂等键与写回回执：同批次重复提交零新增工单。

契约（spec §2 / §5，plan §5）：

* ``Idempotency-Key = sha256(batch_no + ':' + check_item_id)``（hexdigest），
  与 ITSM 请求头 ``Idempotency-Key`` 同值；
* **两阶段登记**：提交前占位（``pending``），ITSM 回执后转（``done``）；
  ``pending`` 遇重投按「疑似在途」处理——先走探活回调（probe）确认工单
  是否已创建，再决定是否重发，绝不盲目二次 POST；
* **跨进程一致**：幂等键登记落 SQLite（store 的 ``idempotency_keys`` 表），
  进程重启后重投仍命中已登记键；
* **键冲突**：同一键但请求体不同（结论被改过）→ 拒绝并报
  ``E_IDEMPOTENCY_CONFLICT``（已登记错误码），不覆盖原工单。

回执表归属取舍：回执号登记在 **store 的 ``receipts`` 表**（任务 id 11 已
定义、随批次可导出迁移），幂等键登记在 store 的 ``idempotency_keys`` 表
（v2 迁移），两者同库同事务，避免另起一套 schema 管理点；``confirm``
写入回执并把键转 ``done``，回执 id 回挂到键行，可反查「哪条结论对应哪张工单」。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Callable

from ..core.errors import DrcheckError
from .store import IdempotencyKeyRecord, Store

# ---------------------------------------------------------------------------
# 登记状态与提交动作常量
# ---------------------------------------------------------------------------

IDEMPOTENCY_PENDING = "pending"
IDEMPOTENCY_DONE = "done"

#: 新键占位成功，调用方可向 ITSM 提交。
ACTION_SUBMIT = "submit"
#: 键已 done：重复提交命中回执，零新增工单。
ACTION_DUPLICATE_DONE = "duplicate_done"
#: 键处于 pending 且未提供探活回调：调用方必须先探活再决定重发。
ACTION_NEED_PROBE = "need_probe"
#: pending 重投 + 探活未发现回执：允许重发（登记保持 pending）。
ACTION_RESEND = "resend"
#: pending 重投 + 探活发现工单已送达：补登记回执并转 done，不重发。
ACTION_RESOLVED_IN_FLIGHT = "resolved_in_flight"
#: confirm 成功：回执已登记，键转 done。
ACTION_CONFIRMED = "confirmed"

#: 探活回调：给定幂等键，返回已创建工单的回执；未发现返回 None。
ProbeCallback = Callable[[str], "ProbeReceipt | None"]


@dataclass(frozen=True)
class ProbeReceipt:
    """探活回调的返回：疑似在途工单的回执信息。"""

    ticket_id: str
    http_status: int = 200
    detail: str = ""


@dataclass
class SubmitOutcome:
    """一次 submit / confirm 的结果：调用方据此决定是否外发 POST。"""

    action: str
    idempotency_key: str
    batch_no: str
    check_item_id: str
    receipt_id: int = 0
    ticket_id: str = ""
    detail: str = ""


def make_idempotency_key(batch_no: str, check_item_id: str) -> str:
    """``Idempotency-Key = sha256(batch_no + ':' + check_item_id)``（hexdigest）。"""
    raw = f"{batch_no}:{check_item_id}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def request_fingerprint(request_body: dict) -> str:
    """请求体指纹：键相同但体不同（结论被改过）即冲突的判据。"""
    raw = json.dumps(request_body, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class IdempotencyRegistry:
    """幂等键登记处：两阶段登记 + 探活重投 + 键冲突拒绝。"""

    def __init__(self, store: Store) -> None:
        self.store = store

    # -- 查询 ---------------------------------------------------------------

    def key_of(self, batch_no: str, check_item_id: str) -> str:
        return make_idempotency_key(batch_no, check_item_id)

    def record_of(self, batch_no: str, check_item_id: str) -> IdempotencyKeyRecord | None:
        """按批次 + 核查项查登记行（进程重启后仍命中）。"""
        return self.store.get_idempotency_key(self.key_of(batch_no, check_item_id))

    # -- 提交（两阶段的第一相） -------------------------------------------------

    def submit(
        self,
        batch_no: str,
        check_item_id: str,
        request_body: dict,
        probe: ProbeCallback | None = None,
    ) -> SubmitOutcome:
        """登记幂等键并给出本次应执行的动作。

        * 新键 → 占位 ``pending``，动作 ``submit``（调用方可外发）；
        * 键已 ``done`` → 动作 ``duplicate_done``，**零新增工单**；
        * 键处于 ``pending``（疑似在途）→ 有探活回调则先探回执：
          探到 → ``resolved_in_flight``（补登记、不重发）；
          探不到 → ``resend``（允许重发）；无回调 → ``need_probe``；
        * 同键但请求体指纹不同 → 抛 ``E_IDEMPOTENCY_CONFLICT``，不覆盖原工单。
        """
        key = make_idempotency_key(batch_no, check_item_id)
        fingerprint = request_fingerprint(request_body)
        row = self.store.get_idempotency_key(key)

        if row is None:
            self.store.add_idempotency_key(key, batch_no, check_item_id, fingerprint, IDEMPOTENCY_PENDING)
            return SubmitOutcome(
                action=ACTION_SUBMIT,
                idempotency_key=key,
                batch_no=batch_no,
                check_item_id=check_item_id,
                detail="已占位 pending，可向 ITSM 提交；回执后调 confirm 转 done",
            )

        if row.fingerprint != fingerprint:
            raise DrcheckError(
                "E_IDEMPOTENCY_CONFLICT",
                f"幂等键冲突：键 {key[:16]}… 对应的请求体与原登记不一致（结论被改过）",
                detail=(
                    f"原指纹 {row.fingerprint[:16]}…，新指纹 {fingerprint[:16]}…；"
                    "不覆盖原工单，先人工核对结论再重新提交。"
                ),
            )

        if row.status == IDEMPOTENCY_DONE:
            receipt = self.store.find_receipt_by_key(key)
            return SubmitOutcome(
                action=ACTION_DUPLICATE_DONE,
                idempotency_key=key,
                batch_no=batch_no,
                check_item_id=check_item_id,
                receipt_id=row.receipt_id,
                ticket_id=receipt.ticket_id if receipt else "",
                detail="同批次重复提交：已有回执，零新增工单",
            )

        # pending → 疑似在途：先探回执，再决定是否重发。
        if probe is None:
            return SubmitOutcome(
                action=ACTION_NEED_PROBE,
                idempotency_key=key,
                batch_no=batch_no,
                check_item_id=check_item_id,
                receipt_id=row.receipt_id,
                detail="登记为 pending（疑似在途）：重投前必须提供探活回调确认工单是否已创建",
            )
        found = probe(key)
        if found is not None:
            receipt_id = self.store.add_receipt(
                batch_no, check_item_id, key, found.ticket_id,
                status=IDEMPOTENCY_DONE, http_status=found.http_status, detail=found.detail,
            )
            self.store.set_idempotency_status(key, IDEMPOTENCY_DONE, receipt_id)
            return SubmitOutcome(
                action=ACTION_RESOLVED_IN_FLIGHT,
                idempotency_key=key,
                batch_no=batch_no,
                check_item_id=check_item_id,
                receipt_id=receipt_id,
                ticket_id=found.ticket_id,
                detail="探活发现工单已送达：补登记回执并转 done，不再重发",
            )
        return SubmitOutcome(
            action=ACTION_RESEND,
            idempotency_key=key,
            batch_no=batch_no,
            check_item_id=check_item_id,
            receipt_id=row.receipt_id,
            detail="探活未发现回执：允许重发（登记保持 pending，重发成功后 confirm 转 done）",
        )

    # -- 回执确认（两阶段的第二相） ------------------------------------------------

    def confirm(
        self,
        idempotency_key: str,
        ticket_id: str,
        http_status: int = 200,
        detail: str = "",
        operator: str = "",
    ) -> SubmitOutcome:
        """ITSM 受理成功后登记回执并把键转 ``done``（幂等：重复 confirm 不重复登记）。"""
        row = self.store.get_idempotency_key(idempotency_key)
        if row is None:
            raise DrcheckError(
                "E_IDEMPOTENCY_CONFLICT",
                f"幂等登记不存在：{idempotency_key[:16]}…",
                detail="先 submit 占位再 confirm；不静默新建登记。",
            )
        if row.status == IDEMPOTENCY_DONE:
            receipt = self.store.find_receipt_by_key(idempotency_key)
            return SubmitOutcome(
                action=ACTION_DUPLICATE_DONE,
                idempotency_key=idempotency_key,
                batch_no=row.batch_no,
                check_item_id=row.check_item_id,
                receipt_id=row.receipt_id,
                ticket_id=receipt.ticket_id if receipt else ticket_id,
                detail="该键已是 done：confirm 幂等，不重复登记回执",
            )
        receipt_id = self.store.add_receipt(
            row.batch_no, row.check_item_id, idempotency_key, ticket_id,
            status=IDEMPOTENCY_DONE, http_status=http_status, detail=detail, operator=operator,
        )
        self.store.set_idempotency_status(idempotency_key, IDEMPOTENCY_DONE, receipt_id)
        return SubmitOutcome(
            action=ACTION_CONFIRMED,
            idempotency_key=idempotency_key,
            batch_no=row.batch_no,
            check_item_id=row.check_item_id,
            receipt_id=receipt_id,
            ticket_id=ticket_id,
            detail="回执已登记，幂等键转 done",
        )