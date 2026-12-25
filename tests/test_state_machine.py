# -*- coding: utf-8 -*-
"""批次状态机测试（任务 id 36）。

覆盖：

* 状态迁移表逐条覆盖：六条合法跃迁全通、非法跃迁全拒且带错误码
  （``E_INVALID_TRANSITION``），拒绝动作落事件账；
* 存在待补证据项时批次停在「核验中」（挂起态显式表达），不得进入「已判定」；
* 挂起项人工补齐后挂起解除；
* 归档前置三项（全部有结论 / 无挂起项 / 写回回执齐全）缺一均被拦下
  （``E_ARCHIVE_PRECONDITION``）。
"""

from __future__ import annotations

import pytest

from conftest_state import new_store
from drcheck.core.errors import DrcheckError
from drcheck.state.batch_state import (
    E_ARCHIVE_PRECONDITION,
    HOLD_PENDING_EVIDENCE,
    STATE_ARCHIVED,
    STATE_JUDGED,
    STATE_NOT_IMPORTED,
    STATE_SWITCHING,
    STATE_VERIFYING,
    TRANSITION_RULES,
    BatchStateMachine,
)
from drcheck.verify.verdict import VERDICT_MISSING, VERDICT_PASS


@pytest.fixture()
def sm(tmp_path):
    store = new_store(tmp_path)
    machine = BatchStateMachine(store)
    yield machine
    store.close()


def _prepare(sm: BatchStateMachine, batch_no: str, rule) -> None:
    """把批次摆到某条规则的源态，并备足该跃迁所需的数据前置。"""
    store = sm.store
    store.create_batch(batch_no)
    store.set_batch_status(batch_no, rule.from_state)
    if rule.to_state == HOLD_PENDING_EVIDENCE:
        # 挂起要求存在待补证据项。
        store.add_check_item(batch_no, "CK-P", verdict=VERDICT_MISSING)
    elif rule.from_state == HOLD_PENDING_EVIDENCE:
        # 解除挂起要求挂起项已补齐（无待补证据项）。
        store.add_check_item(batch_no, "CK-OK", verdict=VERDICT_PASS)
    elif rule.to_state in (STATE_JUDGED, STATE_ARCHIVED):
        # 判定 / 归档要求核查项都有结论且无挂起。
        store.add_check_item(batch_no, "CK-OK", verdict=VERDICT_PASS)


# ---------------------------------------------------------------------------
# 迁移表落盘与查询
# ---------------------------------------------------------------------------


def test_transition_table_persisted_and_queryable(sm):
    """迁移规则表落盘（源态 + 目标态 + 触发者），查询函数可取全。"""
    rules = sm.list_rules()
    assert len(rules) == len(TRANSITION_RULES)
    persisted = {(r.from_state, r.to_state, r.trigger) for r in rules}
    expected = {(r.from_state, r.to_state, r.trigger) for r in TRANSITION_RULES}
    assert persisted == expected
    # 每行都带触发者（actor），供 UI 状态条与结论报告引用。
    assert all(r.actor for r in rules)
    # 挂起态在表里单列（挂在核验中之下）。
    assert (STATE_VERIFYING, HOLD_PENDING_EVIDENCE, "evidence_missing") in persisted
    assert (HOLD_PENDING_EVIDENCE, STATE_VERIFYING, "evidence_filled") in persisted


# ---------------------------------------------------------------------------
# 合法跃迁全通
# ---------------------------------------------------------------------------


def test_legal_transitions_all_pass(sm):
    """状态迁移表逐条覆盖：六条合法跃迁全部通过且事件落账。"""
    for idx, rule in enumerate(TRANSITION_RULES):
        batch_no = f"B-LEGAL-{idx}"
        _prepare(sm, batch_no, rule)
        sm.transition(batch_no, rule.to_state, rule.trigger, rule.actor)
        # 挂起态不持久化：批次仍停在「核验中」；其余目标态照写。
        expected_status = STATE_VERIFYING if rule.to_state == HOLD_PENDING_EVIDENCE else rule.to_state
        assert sm.store.get_batch(batch_no).status == expected_status
        events = sm.list_events(batch_no)
        assert any(e.result == "ok" and e.to_state == rule.to_state and e.trigger == rule.trigger for e in events)


def test_happy_path_end_to_end(sm):
    """主路径：未导入 → 切换中 → 核验中 → 已判定 → 已归档。"""
    store = sm.store
    store.create_batch("B-PATH")
    assert sm.get_state("B-PATH") == STATE_NOT_IMPORTED
    sm.transition("B-PATH", STATE_SWITCHING, "import", "演练负责人")
    sm.transition("B-PATH", STATE_VERIFYING, "switch_complete", "演练负责人")
    store.add_check_item("B-PATH", "CK-01", verdict=VERDICT_PASS)
    sm.transition("B-PATH", STATE_JUDGED, "verify_complete", "演练负责人")
    sm.transition("B-PATH", STATE_ARCHIVED, "archive", "演练负责人")
    assert sm.get_state("B-PATH") == STATE_ARCHIVED


# ---------------------------------------------------------------------------
# 非法跃迁全拒且带错误码
# ---------------------------------------------------------------------------

ILLEGAL_PAIRS = [
    (STATE_NOT_IMPORTED, STATE_VERIFYING),
    (STATE_NOT_IMPORTED, STATE_JUDGED),
    (STATE_NOT_IMPORTED, STATE_ARCHIVED),
    (STATE_NOT_IMPORTED, HOLD_PENDING_EVIDENCE),
    (STATE_SWITCHING, STATE_NOT_IMPORTED),
    (STATE_SWITCHING, STATE_JUDGED),
    (STATE_SWITCHING, STATE_ARCHIVED),
    (STATE_SWITCHING, HOLD_PENDING_EVIDENCE),
    (STATE_VERIFYING, STATE_NOT_IMPORTED),
    (STATE_VERIFYING, STATE_SWITCHING),
    (STATE_VERIFYING, STATE_ARCHIVED),
    (STATE_JUDGED, STATE_NOT_IMPORTED),
    (STATE_JUDGED, STATE_SWITCHING),
    (STATE_JUDGED, STATE_VERIFYING),
    (STATE_JUDGED, HOLD_PENDING_EVIDENCE),
    (STATE_ARCHIVED, STATE_NOT_IMPORTED),
    (STATE_ARCHIVED, STATE_SWITCHING),
    (STATE_ARCHIVED, STATE_VERIFYING),
    (STATE_ARCHIVED, STATE_JUDGED),
    (STATE_ARCHIVED, HOLD_PENDING_EVIDENCE),
    (HOLD_PENDING_EVIDENCE, STATE_JUDGED),
    (HOLD_PENDING_EVIDENCE, STATE_ARCHIVED),
    (HOLD_PENDING_EVIDENCE, STATE_NOT_IMPORTED),
    (HOLD_PENDING_EVIDENCE, STATE_SWITCHING),
]


@pytest.mark.parametrize("from_state,to_state", ILLEGAL_PAIRS)
def test_illegal_transitions_rejected_with_code(sm, from_state, to_state):
    """非法跃迁被拒（E_INVALID_TRANSITION）、状态不变、拒绝落账带错误码。"""
    batch_no = "B-ILLEGAL"
    sm.store.create_batch(batch_no)
    sm.store.set_batch_status(batch_no, from_state)
    with pytest.raises(DrcheckError) as excinfo:
        sm.transition(batch_no, to_state, "no_such_trigger", "演练负责人")
    assert excinfo.value.code == "E_INVALID_TRANSITION"
    assert sm.store.get_batch(batch_no).status == from_state
    events = sm.list_events(batch_no)
    assert any(e.result == "rejected" and e.error_code == "E_INVALID_TRANSITION" for e in events)


def test_wrong_trigger_on_legal_pair_rejected(sm):
    """源态目标态合法但触发者不符 → 同样拒绝。"""
    sm.store.create_batch("B-TRIG")
    with pytest.raises(DrcheckError) as excinfo:
        sm.transition("B-TRIG", STATE_SWITCHING, "wrong_trigger", "演练负责人")
    assert excinfo.value.code == "E_INVALID_TRANSITION"
    assert "触发者不符" in str(excinfo.value)


def test_transition_missing_batch_raises(sm):
    with pytest.raises(DrcheckError) as excinfo:
        sm.transition("NOPE", STATE_SWITCHING, "import")
    assert excinfo.value.code == "E_BATCH_NOT_FOUND"


# ---------------------------------------------------------------------------
# 挂起规则：有待补证据项时批次停在「核验中」
# ---------------------------------------------------------------------------


def test_pending_evidence_holds_batch_in_verifying(sm):
    """存在待补证据项时批次停在「核验中」，有效状态显式为「待补证据」，不得进「已判定」。"""
    store = sm.store
    store.create_batch("B-HOLD")
    store.add_check_item("B-HOLD", "CK-01", verdict=VERDICT_PASS)
    store.add_check_item("B-HOLD", "CK-02", verdict=VERDICT_MISSING)
    sm.transition("B-HOLD", STATE_SWITCHING, "import", "演练负责人")
    sm.transition("B-HOLD", STATE_VERIFYING, "switch_complete", "演练负责人")

    # 批次持久化状态停在「核验中」，有效状态为挂起态「待补证据」。
    assert store.get_batch("B-HOLD").status == STATE_VERIFYING
    assert sm.effective_state("B-HOLD") == HOLD_PENDING_EVIDENCE
    assert sm.pending_items("B-HOLD") == ["CK-02"]
    assert sm.has_pending_evidence("B-HOLD") is True

    # 不得进入「已判定」。
    with pytest.raises(DrcheckError) as excinfo:
        sm.transition("B-HOLD", STATE_JUDGED, "verify_complete", "演练负责人")
    assert excinfo.value.code == "E_INVALID_TRANSITION"
    assert "待补证据" in str(excinfo.value)

    # 挂起项被人工补齐后挂起解除，可进入「已判定」。
    store.set_check_verdict("B-HOLD", "CK-02", VERDICT_PASS)
    assert sm.effective_state("B-HOLD") == STATE_VERIFYING
    sm.transition("B-HOLD", STATE_JUDGED, "verify_complete", "演练负责人")
    assert store.get_batch("B-HOLD").status == STATE_JUDGED


def test_hold_transition_requires_pending_items(sm):
    """没有待补证据项时显式挂起被拒（挂起由数据派生，不是空操作）。"""
    store = sm.store
    store.create_batch("B-NOHOLD")
    store.add_check_item("B-NOHOLD", "CK-01", verdict=VERDICT_PASS)
    sm.transition("B-NOHOLD", STATE_SWITCHING, "import")
    sm.transition("B-NOHOLD", STATE_VERIFYING, "switch_complete")
    with pytest.raises(DrcheckError) as excinfo:
        sm.transition("B-NOHOLD", HOLD_PENDING_EVIDENCE, "evidence_missing", "系统")
    assert excinfo.value.code == "E_INVALID_TRANSITION"


# ---------------------------------------------------------------------------
# 归档前置：三项缺一均被拦下
# ---------------------------------------------------------------------------


def _archive_ready(sm: BatchStateMachine, batch_no: str = "B-ARCH"):
    store = sm.store
    store.create_batch(batch_no)
    sm.transition(batch_no, STATE_SWITCHING, "import")
    sm.transition(batch_no, STATE_VERIFYING, "switch_complete")
    return store


def test_archive_blocked_when_verdict_missing(sm):
    """前置一缺：有核查项尚无结论 → 拦下。"""
    store = _archive_ready(sm)
    store.add_check_item("B-ARCH", "CK-NOVERDICT", verdict="")
    store.add_check_item("B-ARCH", "CK-OK", verdict=VERDICT_PASS)
    sm.transition("B-ARCH", STATE_JUDGED, "verify_complete")
    with pytest.raises(DrcheckError) as excinfo:
        sm.transition("B-ARCH", STATE_ARCHIVED, "archive")
    assert excinfo.value.code == E_ARCHIVE_PRECONDITION
    assert "尚无结论" in str(excinfo.value)


def test_archive_blocked_when_pending_item(sm):
    """前置二缺：存在挂起项 → 拦下（判定后证据失效转挂起同样拦）。"""
    store = _archive_ready(sm)
    store.add_check_item("B-ARCH", "CK-OK", verdict=VERDICT_PASS)
    sm.transition("B-ARCH", STATE_JUDGED, "verify_complete")
    # 已判定后某项转为待补证据（如复核发现证据失效）。
    store.set_check_verdict("B-ARCH", "CK-OK", VERDICT_MISSING)
    ok, reasons = sm.check_archive_preconditions("B-ARCH")
    assert ok is False
    with pytest.raises(DrcheckError) as excinfo:
        sm.transition("B-ARCH", STATE_ARCHIVED, "archive")
    assert excinfo.value.code == E_ARCHIVE_PRECONDITION
    assert "待补证据" in str(excinfo.value)


def test_archive_blocked_when_receipt_missing(sm):
    """前置三缺：已确认写回但无回执 → 拦下。"""
    store = _archive_ready(sm)
    store.add_check_item("B-ARCH", "CK-OK", verdict=VERDICT_PASS)
    sm.transition("B-ARCH", STATE_JUDGED, "verify_complete")
    store.set_check_confirmed("B-ARCH", "CK-OK", True, operator="li")
    with pytest.raises(DrcheckError) as excinfo:
        sm.transition("B-ARCH", STATE_ARCHIVED, "archive")
    assert excinfo.value.code == E_ARCHIVE_PRECONDITION
    assert "无回执" in str(excinfo.value)


def test_archive_passes_when_all_preconditions_met(sm):
    """三项齐备 → 放行归档。"""
    store = _archive_ready(sm)
    store.add_check_item("B-ARCH", "CK-OK", verdict=VERDICT_PASS)
    sm.transition("B-ARCH", STATE_JUDGED, "verify_complete")
    store.set_check_confirmed("B-ARCH", "CK-OK", True, operator="li")
    store.add_receipt("B-ARCH", "CK-OK", ticket_id="T-1")
    ok, reasons = sm.check_archive_preconditions("B-ARCH")
    assert ok is True and reasons == []
    sm.transition("B-ARCH", STATE_ARCHIVED, "archive")
    assert store.get_batch("B-ARCH").status == STATE_ARCHIVED