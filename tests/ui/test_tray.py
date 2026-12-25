# -*- coding: utf-8 -*-
"""托盘常驻与批次提醒的离屏验证（对应 task 40）。

锁住六件事：

* **三类提醒各触发一次**（计数替身断言）：演练日预检到期 / 核查项挂起待补证据 /
  ITSM 工单回执号到达（提醒内含工单号与关联核查项）；
* **去重**：同一事件在同批次内不重复提醒（事件键 = 批次号 + 事件类型 +
  核查项 id / 工单号）；重新打开主窗口不重放旧提醒（已提醒集合持久在控制器内）；
* **关闭窗口后进程存活**：``enable_tray_residency`` 落 ``quitOnLastWindowClosed(False)``，
  关闭主窗口后 QApplication 仍在且事件处理可继续（不必真起进程）；
* **托盘不可用降级**：离屏环境 ``isSystemTrayAvailable()`` 为 False →
  「仅状态条提醒 + 日志记录」，不崩不报错；
* **菜单三项动作**（打开主窗口 / 查看挂起项 / 退出）各有断言；
* **不弹模态阻塞框**：提醒出口只有气泡 / 计数 / 日志，源码扫描无 QMessageBox。
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication, QSystemTrayIcon

from drcheck.app import enable_tray_residency
from drcheck.state.batch_state import HOLD_PENDING_EVIDENCE, STATE_VERIFYING
from drcheck.ui import theme
from drcheck.ui.main_window import MainWindow
from drcheck.ui.tray import (
    EVENT_DRILL_PRECHECK,
    EVENT_ITSM_RECEIPT,
    EVENT_LABELS,
    EVENT_PENDING_EVIDENCE,
    TrayController,
    TrayReminder,
    tray_is_available,
)

ROOT = Path(__file__).resolve().parents[2]
UI_DIR = ROOT / "drcheck" / "ui"

HEX_RE = re.compile(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b")
EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000026BF\U0001F1E6-\U0001F1FF\U00002B00-\U00002BFF]"
)


@pytest.fixture(scope="module", autouse=True)
def _styled(qapp):
    """装载运行时唯一样式表（令牌编译产物）。"""
    theme.apply_stylesheet(qapp)


@pytest.fixture
def window(qtbot):
    win = MainWindow()
    qtbot.addWidget(win)
    win.resize(1440, 900)
    win.show()
    qtbot.wait(20)
    return win


class CountingNotify:
    """计数替身出口：记录全部提醒，不依赖真实托盘可用性。"""

    def __init__(self) -> None:
        self.calls: list = []

    def __call__(self, reminder: TrayReminder) -> None:
        self.calls.append(reminder)


@pytest.fixture
def counter():
    return CountingNotify()


# --------------------------------------------------------------- 三类提醒


def test_three_event_types_fire_once_each(window, counter):
    """三类提醒各触发一次；重复触发被去重；文案口径齐（工单号 + 核查项）。"""
    tray = TrayController(
        window=window, notify=counter, now=lambda: datetime(2026, 12, 24, 10, 0, 0)
    )

    assert tray.remind_precheck("B-1", "2026-12-25") is True
    assert tray.remind_precheck("B-1", "2026-12-25") is False, "同批次同事件不重复提醒"

    assert tray.remind_pending_evidence("B-1", ["CK-02"], effective_state=HOLD_PENDING_EVIDENCE) is True
    assert tray.remind_pending_evidence("B-1", ["CK-02"], effective_state=HOLD_PENDING_EVIDENCE) is False

    assert tray.remind_receipt("B-1", "CK-03", "ITSM-7788") is True
    assert tray.remind_receipt("B-1", "CK-03", "ITSM-7788") is False

    assert len(counter.calls) == 3
    assert tray.counts == {
        EVENT_DRILL_PRECHECK: 1,
        EVENT_PENDING_EVIDENCE: 1,
        EVENT_ITSM_RECEIPT: 1,
    }

    precheck, pending, receipt = counter.calls
    assert "2026-12-25" in precheck.body and "预检" in precheck.title
    assert "CK-02" in pending.body and "待补证据" in pending.body
    # 回执提醒内含工单号与关联核查项（task 40 硬口径）
    assert "ITSM-7788" in receipt.body and "CK-03" in receipt.body
    assert receipt.ticket_id == "ITSM-7788" and receipt.check_item_id == "CK-03"


def test_precheck_window_not_due_or_unparsable(counter):
    """预检判定：未到演练日前 24 小时不提醒；演练日缺失 / 不可解析不提醒不崩。"""
    tray = TrayController(notify=counter, now=lambda: datetime(2026, 12, 20, 8, 0, 0))
    assert tray.remind_precheck("B-2", "2026-12-25") is False
    assert counter.calls == []

    assert tray.remind_precheck("B-2", "") is False
    assert tray.remind_precheck("B-2", "not-a-date") is False
    assert counter.calls == []


def test_dedup_scope_is_batch_plus_event_plus_item(counter):
    """去重边界按事件键（批次号 + 事件类型 + 核查项 id / 工单号）：

    换批次 / 换核查项算新事件；同批次同核查项的重复回执视为同一事件
    （幂等键口径保证一个核查项至多一张工单，重复到达不重复提醒）。
    """
    tray = TrayController(notify=counter, now=lambda: datetime(2026, 12, 24, 10, 0, 0))
    assert tray.remind_receipt("B-1", "CK-03", "ITSM-1") is True
    assert tray.remind_receipt("B-1", "CK-03", "ITSM-1") is False
    assert tray.remind_receipt("B-2", "CK-03", "ITSM-1") is True, "不同批次是新事件"
    assert tray.remind_receipt("B-1", "CK-04", "ITSM-1") is True, "不同核查项是新事件"
    assert tray.remind_receipt("B-1", "CK-03", "ITSM-2") is False, "同核查项重复回执不重复提醒"
    assert len(counter.calls) == 3
    assert "3 条" in tray.status_text()


def test_pending_hold_release_clears_list_without_reminder(counter):
    """挂起解除（非挂起态且无清单）：清空挂起列表、不发提醒。"""
    tray = TrayController(notify=counter)
    assert tray.remind_pending_evidence("B-1", ["CK-02"], effective_state=HOLD_PENDING_EVIDENCE) is True
    assert tray.pending_items == ["CK-02"]
    assert tray.remind_pending_evidence("B-1", [], effective_state=STATE_VERIFYING) is False
    assert tray.pending_items == []
    assert len(counter.calls) == 1


# ------------------------------------------------------- 重开窗口不重放


def test_reopen_window_does_not_replay_old_reminders(qtbot, window, counter):
    """重新打开主窗口不重放旧提醒：已提醒集合持久在控制器内。"""
    tray = TrayController(window=window, notify=counter)
    texts: list = []
    tray.reminders_changed.connect(texts.append)

    assert tray.remind_pending_evidence("B-1", ["CK-02"], effective_state=HOLD_PENDING_EVIDENCE) is True
    assert len(counter.calls) == 1
    assert texts and "待补证据" in texts[-1], "状态条计数出口必须发出"

    # 关闭再打开主窗口（托盘常驻语义）：旧提醒不重放
    window.hide()
    qtbot.wait(10)
    window.show()
    qtbot.wait(10)
    assert tray.remind_pending_evidence("B-1", ["CK-02", "CK-05"], effective_state=HOLD_PENDING_EVIDENCE) is False
    assert len(counter.calls) == 1
    assert tray.pending_items == ["CK-02", "CK-05"], "挂起清单仍随状态更新（菜单消费）"


# ------------------------------------------------------- 关闭窗口进程存活


def test_close_window_keeps_app_alive(qtbot, qapp, window):
    """关闭窗口后进程存活：quitOnLastWindowClosed=False + 事件处理可继续。"""
    original = qapp.quitOnLastWindowClosed()
    try:
        enable_tray_residency(qapp)
        assert qapp.quitOnLastWindowClosed() is False

        window.close()
        qtbot.wait(30)
        assert QApplication.instance() is qapp, "关闭主窗口不得结束应用（托盘常驻）"
        qapp.processEvents()  # 事件循环仍可继续
        assert qapp.quitOnLastWindowClosed() is False

        # 「退出」只发信号：触发它不会拆掉共享 QApplication（app.py 接 quit）
        tray = TrayController(window=window)
        quit_spied: list = []
        tray.quit_requested.connect(lambda: quit_spied.append(1))
        tray.quit_action.trigger()
        assert quit_spied == [1]
        assert QApplication.instance() is qapp
    finally:
        qapp.setQuitOnLastWindowClosed(original)


# ------------------------------------------------------- 托盘不可用降级


class _CollectHandler(logging.Handler):
    """日志收集替身：断言降级路径的「日志记录」。"""

    def __init__(self) -> None:
        super().__init__()
        self.messages: list = []

    def emit(self, record) -> None:
        self.messages.append(record.getMessage())


def test_tray_unavailable_degrades_to_status_and_log(qtbot, window):
    """离屏降级：托盘不可用 → 仅状态条提醒 + 日志记录，不崩不报错。"""
    assert QSystemTrayIcon.isSystemTrayAvailable() is False, "离屏环境前提"
    assert tray_is_available() is False

    collector = _CollectHandler()
    logger = logging.getLogger("drcheck.tray")
    logger.addHandler(collector)
    try:
        tray = TrayController(window=window)  # 缺省出口（无注入替身）
        assert tray.degraded is True
        assert tray._tray is None, "不可用时不建托盘图标"

        texts: list = []
        tray.reminders_changed.connect(texts.append)
        assert tray.remind_receipt("B-1", "CK-03", "ITSM-9") is True
        # 状态条计数出口不因降级而失效
        assert texts and "工单回执" in texts[-1]
        assert tray.counts[EVENT_ITSM_RECEIPT] == 1
        # 降级路径必须记日志
        assert any("批次提醒" in message for message in collector.messages)
    finally:
        logger.removeHandler(collector)


# ------------------------------------------------------- 菜单三项动作


def test_menu_has_three_actions_and_icons(window, counter):
    """菜单三项齐备：打开主窗口 / 查看挂起项 / 退出；图标走 Lucide SVG 禁 emoji。"""
    tray = TrayController(window=window, notify=counter)
    assert tray.open_action.text() == "打开主窗口"
    assert tray.pending_action.text() == "查看挂起项"
    assert tray.quit_action.text() == "退出"
    assert tray.pending_action.icon().isNull() is False, "菜单图标必须是真图标（Lucide SVG）"


def test_open_main_window_action(qtbot, window, counter):
    """「打开主窗口」：隐藏后触发动作 → 主窗口重新可见。"""
    tray = TrayController(window=window, notify=counter)
    window.hide()
    qtbot.wait(10)
    assert not window.isVisible()
    tray.open_action.trigger()
    assert window.isVisible()


def test_view_pending_action_emits_items(qtbot, window, counter):
    """「查看挂起项」：打开主窗口并发出挂起清单（task 13 接线点）。"""
    tray = TrayController(window=window, notify=counter)
    tray.remind_pending_evidence("B-1", ["CK-02"], effective_state=HOLD_PENDING_EVIDENCE)
    pending_spied: list = []
    tray.view_pending_requested.connect(pending_spied.append)

    window.hide()
    qtbot.wait(10)
    tray.pending_action.trigger()
    assert pending_spied == [["CK-02"]]
    assert window.isVisible()


# ------------------------------------------------------- 数据结构与纪律


def test_reminder_structure_consumable_by_downstream():
    """提醒数据结构可被 task 41（状态条计数）与 task 14（截图）消费。"""
    reminder = TrayReminder(
        batch_no="B-1",
        event_type=EVENT_ITSM_RECEIPT,
        check_item_id="CK-03",
        ticket_id="ITSM-7788",
        title="工单回执已到达",
        body="核查项 CK-03 的整改工单已被 ITSM 受理：回执号 ITSM-7788（批次 B-1）。",
        occurred_at="2026-12-24 10:00:00",
    )
    assert reminder.event_key == ("B-1", EVENT_ITSM_RECEIPT, "CK-03")
    payload = reminder.to_dict()
    assert payload["event_label"] == EVENT_LABELS[EVENT_ITSM_RECEIPT]
    assert payload["ticket_id"] == "ITSM-7788"
    assert set(payload) == {
        "batch_no", "event_type", "event_label", "check_item_id",
        "ticket_id", "title", "body", "occurred_at",
    }


def test_reminders_never_modal_and_no_bare_values():
    """提醒不弹模态阻塞框；tray.py 无裸色值 / emoji / 裸尺寸。"""
    source = (UI_DIR / "tray.py").read_text(encoding="utf-8")
    assert "QMessageBox" not in source, "提醒不得弹模态阻塞框（演练中会打断操作）"
    assert ".exec(" not in source and ".exec_(" not in source
    assert not HEX_RE.findall(source)
    assert not EMOJI_RE.findall(source)
    for func in ("setContentsMargins", "setSpacing", "setFixedHeight", "setMaximumHeight"):
        for match in re.finditer(re.escape(func) + r"\(([^)]*)\)", source):
            for token in match.group(1).split(","):
                token = token.strip()
                assert not (re.fullmatch(r"\d+(\.\d+)?", token) and token not in ("0", "1")), (
                    "tray.py 有裸尺寸：{}({})".format(func, match.group(1))
                )