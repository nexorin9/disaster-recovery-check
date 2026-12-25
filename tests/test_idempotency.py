# -*- coding: utf-8 -*-
"""幂等键与回执测试（任务 id 37）。

覆盖：

* 同批次重复提交零新增工单（键已 done → duplicate_done，回执数不变）；
* 进程重启后重投仍命中已登记键（幂等表落 SQLite）；
* 键冲突（同键不同请求体 / 结论被改过）→ 拒绝并报 E_IDEMPOTENCY_CONFLICT，
  原记录未被覆盖；
* pending 重投走探活分支：无回调 → need_probe；探不到 → resend；
  探到 → resolved_in_flight（补登记转 done，不重发）；
* Idempotency-Key = sha256(batch_no + ':' + check_item_id) 的格式锁定。
"""

from __future__ import annotations

import hashlib

import pytest

from conftest_state import new_store
from drcheck.core.errors import DrcheckError
from drcheck.state.idempotency import (
    ACTION_CONFIRMED,
    ACTION_DUPLICATE_DONE,
    ACTION_NEED_PROBE,
    ACTION_RESEND,
    ACTION_RESOLVED_IN_FLIGHT,
    ACTION_SUBMIT,
    IDEMPOTENCY_DONE,
    IDEMPOTENCY_PENDING,
    IdempotencyRegistry,
    ProbeReceipt,
    make_idempotency_key,
    request_fingerprint,
)


class FakeITSM:
    """ITSM 接收器的测试替身：只计工单创建次数（不是最终对接面）。"""

    def __init__(self) -> None:
        self.tickets: list[tuple[str, dict]] = []

    def create_ticket(self, body: dict, idempotency_key: str) -> str:
        self.tickets.append((idempotency_key, body))
        return f"TICKET-{len(self.tickets):04d}"


BODY = {
    "title": "整改工单",
    "system_name": "HIS",
    "observed_value": "850",
    "evidence_lines": ["HIS.备.t2.biz_ts@5"],
    "drill_batch_no": "B1",
    "check_item_id": "CK-01",
    "verdict": "不达标",
}


@pytest.fixture()
def env(tmp_path):
    store = new_store(tmp_path)
    store.create_batch("B1")
    store.add_check_item("B1", "CK-01", verdict="不达标")
    registry = IdempotencyRegistry(store)
    istsm = FakeITSM()
    yield store, registry, istsm
    store.close()


def _submit_and_confirm(registry: IdempotencyRegistry, istsm: FakeITSM, batch_no: str, check_item_id: str, body: dict):
    """完整两阶段：submit 占位 → （替身 ITSM 建单）→ confirm 转 done。"""
    outcome = registry.submit(batch_no, check_item_id, body)
    if outcome.action == ACTION_SUBMIT:
        ticket = istsm.create_ticket(body, outcome.idempotency_key)
        registry.confirm(outcome.idempotency_key, ticket)
    return outcome


# ---------------------------------------------------------------------------
# 键格式与指纹
# ---------------------------------------------------------------------------


def test_idempotency_key_format():
    """Idempotency-Key = sha256(batch_no + ':' + check_item_id)（hexdigest）。"""
    expected = hashlib.sha256("B1:CK-01".encode("utf-8")).hexdigest()
    assert make_idempotency_key("B1", "CK-01") == expected
    assert make_idempotency_key("B2", "CK-01") != expected
    assert make_idempotency_key("B1", "CK-02") != expected


def test_request_fingerprint_stable_and_sensitive():
    """指纹对键序不敏感、对内容敏感（键冲突的判据）。"""
    fp1 = request_fingerprint({"a": 1, "b": 2})
    assert fp1 == request_fingerprint({"b": 2, "a": 1})
    assert fp1 != request_fingerprint({"a": 1})
    assert fp1 != request_fingerprint({"a": 1, "b": 3})


# ---------------------------------------------------------------------------
# 重复提交零新增工单
# ---------------------------------------------------------------------------


def test_duplicate_submit_zero_new_tickets(env):
    store, registry, istsm = env
    _submit_and_confirm(registry, istsm, "B1", "CK-01", BODY)
    assert len(istsm.tickets) == 1

    # 同批次重复提交（同请求体）→ 命中回执，零新增工单。
    outcome = registry.submit("B1", "CK-01", BODY)
    assert outcome.action == ACTION_DUPLICATE_DONE
    assert outcome.ticket_id == "TICKET-0001"  # 回查到的就是首次建单的工单号
    assert len(istsm.tickets) == 1, "重复提交不得产生第二张工单"
    assert len(store.list_receipts("B1")) == 1, "回执登记不重复"


def test_confirm_is_idempotent(env):
    store, registry, istsm = env
    outcome = registry.submit("B1", "CK-01", BODY)
    ticket = istsm.create_ticket(BODY, outcome.idempotency_key)
    registry.confirm(outcome.idempotency_key, ticket)
    # 重复 confirm 同一键 → 不重复登记回执。
    again = registry.confirm(outcome.idempotency_key, ticket)
    assert again.action == ACTION_DUPLICATE_DONE
    assert len(store.list_receipts("B1")) == 1


# ---------------------------------------------------------------------------
# 跨进程一致：重启后重投命中
# ---------------------------------------------------------------------------


def test_resubmit_after_restart_hits_registered_key(env):
    store, registry, istsm = env
    _submit_and_confirm(registry, istsm, "B1", "CK-01", BODY)

    # 模拟进程重启：同一库上重建登记处。
    registry2 = IdempotencyRegistry(store)
    outcome = registry2.submit("B1", "CK-01", BODY)
    assert outcome.action == ACTION_DUPLICATE_DONE
    assert len(istsm.tickets) == 1

    record = registry2.record_of("B1", "CK-01")
    assert record is not None
    assert record.status == IDEMPOTENCY_DONE
    assert record.receipt_id > 0


def test_pending_resubmit_after_restart_goes_probe(env):
    store, registry, istsm = env
    registry.submit("B1", "CK-01", BODY)  # 仅占位 pending
    registry2 = IdempotencyRegistry(store)  # 重启
    outcome = registry2.submit("B1", "CK-01", BODY, probe=lambda k: ProbeReceipt(ticket_id="T-RESTART"))
    assert outcome.action == ACTION_RESOLVED_IN_FLIGHT
    assert outcome.ticket_id == "T-RESTART"
    assert registry2.record_of("B1", "CK-01").status == IDEMPOTENCY_DONE


# ---------------------------------------------------------------------------
# 键冲突：拒绝且不覆盖原工单
# ---------------------------------------------------------------------------


def test_key_conflict_rejected_and_original_intact(env):
    store, registry, istsm = env
    _submit_and_confirm(registry, istsm, "B1", "CK-01", BODY)
    original = registry.record_of("B1", "CK-01")
    original_fingerprint = original.fingerprint
    original_receipts = len(store.list_receipts("B1"))

    # 同一键但请求体不同（结论被改过）→ 拒绝。
    changed = dict(BODY, verdict="达标", observed_value="999")
    with pytest.raises(DrcheckError) as excinfo:
        registry.submit("B1", "CK-01", changed)
    assert excinfo.value.code == "E_IDEMPOTENCY_CONFLICT"

    # 原记录未被覆盖：指纹、状态、回执数、工单数均不变。
    after = registry.record_of("B1", "CK-01")
    assert after.fingerprint == original_fingerprint
    assert after.status == IDEMPOTENCY_DONE
    assert len(store.list_receipts("B1")) == original_receipts
    assert len(istsm.tickets) == 1


def test_confirm_missing_key_raises(env):
    store, registry, istsm = env
    with pytest.raises(DrcheckError) as excinfo:
        registry.confirm("nonexistent-key-abcdef", "T-1")
    assert excinfo.value.code == "E_IDEMPOTENCY_CONFLICT"


# ---------------------------------------------------------------------------
# pending 重投走探活分支
# ---------------------------------------------------------------------------


def test_pending_resubmit_goes_probe_branch(env):
    store, registry, istsm = env
    # 首次提交仅占位（pending），尚未 confirm。
    outcome = registry.submit("B1", "CK-01", BODY)
    assert outcome.action == ACTION_SUBMIT
    assert registry.record_of("B1", "CK-01").status == IDEMPOTENCY_PENDING

    # pending 重投且无探活回调 → need_probe（不得盲目重发）。
    no_probe = registry.submit("B1", "CK-01", BODY)
    assert no_probe.action == ACTION_NEED_PROBE

    # 探活未发现回执 → 允许重发（登记保持 pending）。
    resend = registry.submit("B1", "CK-01", BODY, probe=lambda k: None)
    assert resend.action == ACTION_RESEND
    assert registry.record_of("B1", "CK-01").status == IDEMPOTENCY_PENDING

    # 探活发现工单已送达 → 补登记回执并转 done，不再重发。
    resolved = registry.submit("B1", "CK-01", BODY, probe=lambda k: ProbeReceipt(ticket_id="T-INFLIGHT"))
    assert resolved.action == ACTION_RESOLVED_IN_FLIGHT
    assert resolved.ticket_id == "T-INFLIGHT"
    assert registry.record_of("B1", "CK-01").status == IDEMPOTENCY_DONE
    assert len(store.list_receipts("B1")) == 1

    # 此时再重投 → 命中 done，零新增。
    assert registry.submit("B1", "CK-01", BODY).action == ACTION_DUPLICATE_DONE
    # 全程没有真正向替身 ITSM 建过单（重投都走探活分支）。
    assert len(istsm.tickets) == 0