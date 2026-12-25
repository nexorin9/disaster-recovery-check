# -*- coding: utf-8 -*-
"""托盘常驻与批次提醒（task 40）。

演练当天演练负责人不会一直盯着主窗口，因此窗口关闭后进程仍驻留托盘，
三类关键事件即时提醒（spec §1 触发时刻；docs/DESIGN.md §7 托盘图标口径）：

* **演练日预检到期**：按批次演练日期，演练日前 24 小时开启预检窗口；
* **核查项挂起待补证据**：数据源口径为 ``state/batch_state.effective_state``
  ——批次停在「核验中」且存在待补证据项 / 冲突挂起时返回挂起态「待补证据」；
* **ITSM 工单回执号到达**：提醒内含工单号与关联核查项。

硬规则：

* **不弹模态阻塞框**（演练中会打断操作）：提醒走托盘气泡 ``showMessage``
  + 状态条计数（:attr:`TrayController.status_text`，task 41 消费）+ 结构化日志；
* **去重**：同一事件在同批次内不重复提醒（事件键 = 批次号 + 事件类型 +
  核查项 id / 工单号）；已提醒集合持久在控制器内，不随主窗口显隐重置——
  重新打开主窗口不重放旧提醒；
* **降级**：离屏 / 无托盘环境 ``QSystemTrayIcon`` 不可用时，降级为
  「仅状态条提醒 + 日志记录」，不崩不报错；
* **退出只有一条路**：托盘菜单「退出」发 :attr:`TrayController.quit_requested`
  信号，由 ``app.py`` 接 ``QApplication.quit``——「关闭窗口不退出」由
  ``app.setQuitOnLastWindowClosed(False)`` 保证（见 drcheck/app.py）。

通知出口可注入：``TrayController(notify=...)`` 接受 ``callable(TrayReminder)``，
测试用计数替身，不依赖真实托盘可用性。提醒数据结构
:class:`TrayReminder`（``to_dict()`` / ``event_key``）可被 task 41（状态条计数）
与 task 14（截图证据）消费。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QMenu, QSystemTrayIcon

from ..core.logging_setup import get_logger
from ..state.batch_state import HOLD_PENDING_EVIDENCE
from . import icons

# ---------------------------------------------------------------------------
# 提醒事件类型（task 41 状态条计数按此分桶）
# ---------------------------------------------------------------------------

#: 演练日预检到期（按批次演练日期，演练日前 24 小时）。
EVENT_DRILL_PRECHECK = "drill_precheck"
#: 核查项挂起待补证据（批次存在待补证据项 / 冲突挂起）。
EVENT_PENDING_EVIDENCE = "pending_evidence"
#: ITSM 工单回执号到达。
EVENT_ITSM_RECEIPT = "itsm_receipt"

#: 事件类型 → 状态条 / 日志的中文口径。
EVENT_LABELS = {
    EVENT_DRILL_PRECHECK: "演练日预检",
    EVENT_PENDING_EVIDENCE: "待补证据",
    EVENT_ITSM_RECEIPT: "工单回执",
}

#: 预检提前量：演练日前 24 小时（spec §1 触发时刻③「演练前 24 小时预检」）。
PRECHECK_LEAD = timedelta(hours=24)

#: 托盘气泡展示时长（毫秒）。托盘气泡不是界面动效，不走 motion 令牌；
#: 集中为常量便于统一调整。
_BUBBLE_MSECS = 5000


def tray_is_available() -> bool:
    """系统托盘是否可用。

    Qt6 把 C++ 的 ``isAvailable()`` 更名为 ``isSystemTrayAvailable()``；
    本函数两个名字都探（新绑定优先），都不可得时按不可用处理——
    离屏环境（``QT_QPA_PLATFORM=offscreen``）必然走降级路径。
    """
    checker = getattr(QSystemTrayIcon, "isSystemTrayAvailable", None)
    if checker is None:
        checker = getattr(QSystemTrayIcon, "isAvailable", None)
    if checker is None:
        return False
    try:
        return bool(checker())
    except Exception:  # 个别平台探测异常按不可用降级，不崩调用方
        return False


def _parse_drill_date(text: str) -> datetime | None:
    """演练日期解析（``YYYY-MM-DD`` 前缀）；缺失 / 不可解析给 None（不猜日期）。"""
    try:
        return datetime.strptime(str(text).strip()[:10], "%Y-%m-%d")
    except (ValueError, TypeError):
        return None


# ---------------------------------------------------------------------------
# 提醒数据结构（task 41 / task 14 消费）
# ---------------------------------------------------------------------------


@dataclass
class TrayReminder:
    """一条托盘提醒：批次号 + 事件类型 + 定位字段 + 文案。

    字段口径可 JSON 序列化（``to_dict()``），不含任何凭据与患者可识别明细。
    """

    batch_no: str
    event_type: str
    check_item_id: str = ""
    ticket_id: str = ""
    title: str = ""
    body: str = ""
    occurred_at: str = ""

    @property
    def event_key(self) -> tuple:
        """去重事件键：批次号 + 事件类型 + 核查项 id（无核查项的回执落到工单号）。

        挂起提醒是批次级事件（check_item_id 为空），同批次内只提醒一次；
        同核查项的重复回执视为同一事件——幂等键口径保证一个核查项至多
        一张工单，重复到达不重复提醒（演练中重复弹窗比不提醒更打扰）。
        """
        return (self.batch_no, self.event_type, self.check_item_id or self.ticket_id)

    def to_dict(self) -> dict:
        """结构化载荷（日志 / 状态条计数 / 截图证据共用）。"""
        return {
            "batch_no": self.batch_no,
            "event_type": self.event_type,
            "event_label": EVENT_LABELS.get(self.event_type, self.event_type),
            "check_item_id": self.check_item_id,
            "ticket_id": self.ticket_id,
            "title": self.title,
            "body": self.body,
            "occurred_at": self.occurred_at,
        }


# ---------------------------------------------------------------------------
# 托盘控制器
# ---------------------------------------------------------------------------


class TrayController(QObject):
    """托盘常驻控制器：三类批次提醒 + 去重 + 不可用降级。

    :param window: 主窗口（「打开主窗口 / 查看挂起项」动作的对象；可缺省）。
    :param notify: 注入的通知出口 ``callable(TrayReminder)``；缺省出口 =
        托盘气泡（可用时）+ 结构化日志。状态条计数经 :attr:`reminders_changed`
        信号发出，与出口注入与否无关。
    :param now: 时钟注入（演练日预检判定用；缺省 ``datetime.now``）。
    """

    #: 状态条计数文案（每次新提醒后发出；task 41 接线点）。
    reminders_changed = Signal(str)
    #: 「查看挂起项」：带出当前挂起核查项 id 列表（task 13 据此过滤核查项表）。
    view_pending_requested = Signal(list)
    #: 「退出」：app.py 接 ``QApplication.quit``——控制器自身永不真退（测试安全）。
    quit_requested = Signal()

    def __init__(
        self,
        *,
        window: Any | None = None,
        notify: Callable[[TrayReminder], None] | None = None,
        now: Callable[[], datetime] | None = None,
        parent: Any | None = None,
    ) -> None:
        super().__init__(parent)
        self._window = window
        self._injected_notify = notify
        self._now = now or datetime.now
        self.log = get_logger("tray")

        #: 已提醒事件键集合：持久在控制器内，不随主窗口显隐重置。
        self._reminded: set = set()
        #: 三类提醒计数（task 41 状态条分桶消费）。
        self.counts: dict = {
            EVENT_DRILL_PRECHECK: 0,
            EVENT_PENDING_EVIDENCE: 0,
            EVENT_ITSM_RECEIPT: 0,
        }
        #: 提醒流水（最近优先追加；截图与排障消费）。
        self.recent: list = []
        #: 当前挂起核查项 id 列表（「查看挂起项」菜单消费）。
        self.pending_items: list = []

        self.tray_available = tray_is_available()
        self._tray: QSystemTrayIcon | None = None
        self._build_menu()
        if self.tray_available:
            self._build_tray()

    # ------------------------------------------------------------------ 状态

    @property
    def degraded(self) -> bool:
        """托盘不可用 → 降级为「仅状态条提醒 + 日志记录」。"""
        return not self.tray_available

    def status_text(self) -> str:
        """状态条计数文案：提醒总数 + 三类分桶（不弹模态，计数常驻可见）。"""
        total = sum(self.counts.values())
        if total <= 0:
            return ""
        return "提醒 {} 条 · {} {} · {} {} · {} {}".format(
            total,
            EVENT_LABELS[EVENT_DRILL_PRECHECK],
            self.counts[EVENT_DRILL_PRECHECK],
            EVENT_LABELS[EVENT_PENDING_EVIDENCE],
            self.counts[EVENT_PENDING_EVIDENCE],
            EVENT_LABELS[EVENT_ITSM_RECEIPT],
            self.counts[EVENT_ITSM_RECEIPT],
        )

    # ------------------------------------------------------------------ 菜单

    def _build_menu(self) -> None:
        """托盘菜单三项：打开主窗口 / 查看挂起项 / 退出。

        菜单与动作**始终构建**——离屏降级路径下测试仍能触发并断言三项动作。
        """
        menu = QMenu()
        self.open_action = menu.addAction("打开主窗口")
        self.pending_action = menu.addAction(icons.icon("bell", "text-secondary"), "查看挂起项")
        menu.addSeparator()
        self.quit_action = menu.addAction("退出")
        self.open_action.triggered.connect(self.open_main_window)
        self.pending_action.triggered.connect(self.view_pending)
        self.quit_action.triggered.connect(self.request_quit)
        self._menu = menu

    def _build_tray(self) -> None:
        """托盘图标（shield-check，批次待确认口径）+ 菜单 + 双击打开主窗口。"""
        self._tray = QSystemTrayIcon(self)
        self._tray.setIcon(icons.icon("shield-check", "primary"))
        self._tray.setToolTip("灾备切换核查")
        self._tray.setContextMenu(self._menu)
        self._tray.activated.connect(self._on_tray_activated)
        self._tray.show()

    def _on_tray_activated(self, reason) -> None:
        """双击托盘图标 = 打开主窗口（左键单击由系统展开菜单）。"""
        try:
            is_double = reason == QSystemTrayIcon.ActivationReason.DoubleClick
        except AttributeError:  # 个别绑定枚举路径不同：按双击处理不炸
            is_double = True
        if is_double:
            self.open_main_window()

    # ------------------------------------------------------------------ 动作

    def open_main_window(self) -> None:
        """菜单「打开主窗口」：显示并前置主窗口（进程仍由托盘常驻）。"""
        window = self._window
        if window is not None:
            window.show()
            window.raise_()
            window.activateWindow()
        self.log.info("托盘：打开主窗口")

    def view_pending(self) -> None:
        """菜单「查看挂起项」：打开主窗口并发出挂起清单（task 13 接线点）。"""
        self.open_main_window()
        self.view_pending_requested.emit(list(self.pending_items))

    def request_quit(self) -> None:
        """菜单「退出」：只发信号，由 app.py 接 ``QApplication.quit``。

        控制器自身不直接 quit——测试环境触发该动作不会拆掉共享 QApplication。
        """
        self.log.info("托盘：退出")
        self.quit_requested.emit()

    # ------------------------------------------------------------------ 提醒

    def notify(self, reminder: TrayReminder) -> bool:
        """派发一条提醒；同事件键已提醒过则去重返回 False（不重复）。

        去重命中也**不弹任何框**：演练中重复弹窗比不提醒更打扰。
        """
        key = reminder.event_key
        if key in self._reminded:
            self.log.debug("托盘提醒去重：%s", json.dumps(reminder.to_dict(), ensure_ascii=False))
            return False
        self._reminded.add(key)
        self.counts[reminder.event_type] = self.counts.get(reminder.event_type, 0) + 1
        reminder.occurred_at = self._now().strftime("%Y-%m-%d %H:%M:%S")
        self.recent.append(reminder)
        self._dispatch(reminder)
        self.reminders_changed.emit(self.status_text())
        return True

    def remind_precheck(
        self,
        batch_no: str,
        drill_date: str,
        *,
        lead: timedelta = PRECHECK_LEAD,
    ) -> bool:
        """演练日预检到期提醒：``now ≥ 演练日 − lead（默认 24 小时）`` 时触发。

        演练日期缺失 / 不可解析 → 不提醒、记日志（不猜日期）；
        未到预检窗口 → 返回 False（等下次扫描再判）。
        """
        day = _parse_drill_date(drill_date)
        if day is None:
            self.log.warning(
                "演练日预检：批次 %s 的演练日缺失或不可解析（%r），跳过提醒", batch_no, drill_date
            )
            return False
        due = day - lead
        now = self._now()
        if now < due:
            return False
        return self.notify(
            TrayReminder(
                batch_no=batch_no,
                event_type=EVENT_DRILL_PRECHECK,
                title="演练日预检到期",
                body=(
                    "批次 {} 的演练日为 {}，预检窗口已开启（演练日前 {} 小时）："
                    "请核对切换手册与关键业务清单已投入 inbox/。".format(
                        batch_no, drill_date, int(lead.total_seconds() // 3600)
                    )
                ),
            )
        )

    def remind_pending_evidence(
        self,
        batch_no: str,
        check_item_ids: Any = (),
        *,
        effective_state: str = "",
    ) -> bool:
        """核查项挂起待补证据提醒。

        数据源口径：``state/batch_state.effective_state`` —— 批次停在「核验中」
        且存在待补证据项 / 冲突挂起时返回挂起态「待补证据」。挂起态成立或
        传入清单非空即触发（批次级去重）；挂起解除（非挂起态且清单为空）
        时清空挂起列表、不发提醒。
        """
        items = sorted({str(item).strip() for item in (check_item_ids or []) if str(item).strip()})
        if effective_state != HOLD_PENDING_EVIDENCE and not items:
            self.pending_items = []
            return False
        self.pending_items = sorted(set(self.pending_items) | set(items))
        listed = "、".join(items) if items else "（见主窗口核查项表）"
        return self.notify(
            TrayReminder(
                batch_no=batch_no,
                event_type=EVENT_PENDING_EVIDENCE,
                title="核查项挂起 · 待补证据",
                body=(
                    "批次 {} 存在待补证据核查项（{}）：补齐前批次不得进入「已判定」。".format(
                        batch_no, listed
                    )
                ),
            )
        )

    def remind_receipt(self, batch_no: str, check_item_id: str, ticket_id: str) -> bool:
        """ITSM 工单回执号到达提醒：提醒内含工单号与关联核查项。"""
        ticket = str(ticket_id or "").strip()
        if not ticket:
            self.log.warning(
                "工单回执提醒：批次 %s / %s 回执号为空，跳过", batch_no, check_item_id
            )
            return False
        return self.notify(
            TrayReminder(
                batch_no=batch_no,
                event_type=EVENT_ITSM_RECEIPT,
                check_item_id=str(check_item_id or ""),
                ticket_id=ticket,
                title="工单回执已到达",
                body=(
                    "核查项 {} 的整改工单已被 ITSM 受理：回执号 {}（批次 {}）。".format(
                        check_item_id or "—", ticket, batch_no
                    )
                ),
            )
        )

    # ------------------------------------------------------------------ 出口

    def _dispatch(self, reminder: TrayReminder) -> None:
        """通知出口：注入替身优先；否则托盘气泡（可用时）+ 结构化日志。

        降级路径（托盘不可用）日志是提醒的唯一落地出口之一——
        「仅状态条提醒 + 日志记录」，不崩不报错。
        """
        if self._injected_notify is not None:
            self._injected_notify(reminder)
            return
        self.log.info("批次提醒：%s", json.dumps(reminder.to_dict(), ensure_ascii=False))
        if self.tray_available and self._tray is not None:
            icon = (
                QSystemTrayIcon.MessageIcon.Warning
                if reminder.event_type == EVENT_PENDING_EVIDENCE
                else QSystemTrayIcon.MessageIcon.Information
            )
            self._tray.showMessage(reminder.title, reminder.body, icon, _BUBBLE_MSECS)


__all__ = [
    "EVENT_DRILL_PRECHECK",
    "EVENT_ITSM_RECEIPT",
    "EVENT_LABELS",
    "EVENT_PENDING_EVIDENCE",
    "PRECHECK_LEAD",
    "TrayController",
    "TrayReminder",
    "tray_is_available",
]