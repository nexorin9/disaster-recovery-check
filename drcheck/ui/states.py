# -*- coding: utf-8 -*-
"""界面的三态容器与共享面板（task 3 骨架 + task 13/41 扩展）。

口径见 docs/DESIGN.md §8：

* **空态** —— 给下一步动作，不给空白页；
* **错态** —— 写清错在哪、怎么改（task 41 起支持动态换文案与重试 / 兜底入口）；
* **加载态** —— 进度条 + 当前步骤 + 已用时，不用一个转圈糊弄。

task 13/41 新增：

* :class:`ConfirmDialog` —— 破坏性操作二次确认框（主题化 QDialog，
  **不是**原生 alert/prompt/confirm；后果文案写清「会丢什么、能否恢复」）；
* :class:`CheckDetailPanel` —— 结论详情面板（点行展开：实测值 + 证据行
  回指 + 依据出处；证据行一键复制；嵌底部 dock 区，不另开窗口）。

尺寸 / 间距 / 图标边缘一律经 ``theme`` 令牌取数口，本文件 0 裸色值、0 裸字号。
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QFontMetrics
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from . import icons, theme
from .delegates import verdict_badge_object


def _restyle(widget) -> None:
    """动态 objectName / 属性改完后重刷样式（QSS 按 objectName 命中）。"""
    widget.style().unpolish(widget)
    widget.style().polish(widget)
    widget.update()


def _rebind_clicked(button, callback, attr: str) -> None:
    """把回调幂等绑定到按钮 ``clicked``：先断旧绑定再接新绑定。

    错态每次换文案都重试 / 兜底入口重挂，重复连接会叠加触发；
    用「记录已绑回调 → 定点断开 → 重连」代替无条件 ``disconnect()``，
    也避免无连接时 ``disconnect()`` 的 Failed to disconnect 告警。
    """
    previous = getattr(button, attr, None)
    if previous is not None:
        try:
            button.clicked.disconnect(previous)
        except (RuntimeError, TypeError):
            pass
    button.clicked.connect(callback)
    setattr(button, attr, callback)


class EmptyStateFrame(QFrame):
    """空态：一句说明 + 一个下一步动作入口。"""

    def __init__(self, title: str, hint: str, action_text: str = "", parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("EmptyStateFrame")
        self.setMaximumWidth(theme.size_px("state-w"))
        self.setMinimumWidth(theme.size_px("state-min-w"))
        self._action = QPushButton(action_text) if action_text else None
        if self._action is not None:
            self._action.setIcon(icons.icon("folder-open", "text-secondary"))
            self._action.setFocusPolicy(Qt.FocusPolicy.TabFocus)

        layout = QVBoxLayout(self)
        pad = theme.space_px("6")
        layout.setContentsMargins(pad, pad, pad, pad)
        layout.setSpacing(theme.space_px("2"))

        badge = QLabel()
        icon_edge = theme.size_px("icon-lg")
        badge.setPixmap(icons.icon("inbox", "muted-status", icon_edge).pixmap(icon_edge, icon_edge))
        badge.setAlignment(Qt.AlignmentFlag.AlignLeft)

        title_label = QLabel(title)
        title_label.setObjectName("SectionTitle")

        hint_label = QLabel(hint)
        hint_label.setObjectName("EmptyState")
        hint_label.setWordWrap(True)
        self._hint = hint_label

        layout.addWidget(badge)
        layout.addWidget(title_label)
        layout.addWidget(hint_label)
        if self._action is not None:
            layout.addWidget(self._action, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addStretch(1)

    @property
    def action_button(self) -> QPushButton | None:
        return self._action

    @property
    def hint_text(self) -> str:
        return self._hint.text()


class ErrorStateFrame(QFrame):
    """错态：错在哪 + 怎么改 + 重试入口（task 41：入口文案与回调可动态换）。"""

    def __init__(self, message: str, hint: str = "", action_text: str = "", parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("ErrorStateFrame")
        self.setMaximumWidth(theme.size_px("state-w"))
        self.setMinimumWidth(theme.size_px("state-min-w"))
        self._action = QPushButton(action_text) if action_text else None
        if self._action is not None:
            self._action.setIcon(icons.icon("refresh-cw", "danger"))
            self._action.setFocusPolicy(Qt.FocusPolicy.TabFocus)

        layout = QVBoxLayout(self)
        pad = theme.space_px("6")
        layout.setContentsMargins(pad, pad, pad, pad)
        layout.setSpacing(theme.space_px("2"))

        badge = QLabel()
        icon_edge = theme.size_px("icon-lg")
        badge.setPixmap(icons.icon("triangle-alert", "danger", icon_edge).pixmap(icon_edge, icon_edge))
        badge.setAlignment(Qt.AlignmentFlag.AlignLeft)

        self._message = QLabel(message)
        self._message.setObjectName("ErrorState")
        self._message.setWordWrap(True)

        self._hint = QLabel(hint)
        self._hint.setObjectName("Caption")
        self._hint.setWordWrap(True)

        # 次级动作入口（人工兜底）：默认隐藏，task 41 错态按错误类型挂接
        self._secondary = QPushButton()
        self._secondary.setIcon(icons.icon("file-down", "text-secondary"))
        self._secondary.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._secondary.setVisible(False)

        layout.addWidget(badge)
        layout.addWidget(self._message)
        layout.addWidget(self._hint)
        if self._action is not None:
            layout.addWidget(self._action, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(self._secondary, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addStretch(1)

    def set_error(self, message: str, hint: str = "") -> None:
        """换一条错误（写清错在哪、怎么改）。"""
        self._message.setText(message)
        self._hint.setText(hint)

    def set_action(self, text: str, on_click=None) -> None:
        """换主动作入口的文案与回调（重试 / 重新导入等）；文案为空则保留原样。"""
        if self._action is None or not text:
            return
        self._action.setText(text)
        if on_click is not None:
            _rebind_clicked(self._action, on_click, "_drcheck_action_slot")

    def set_secondary_action(self, text: str, on_click=None, icon_name: str = "") -> None:
        """挂 / 收次级人工兜底入口；文案为空即隐藏（七态之一）。"""
        if not text:
            self._secondary.setVisible(False)
            return
        self._secondary.setText(text)
        if icon_name:
            self._secondary.setIcon(icons.icon(icon_name, "text-secondary"))
        if on_click is not None:
            _rebind_clicked(self._secondary, on_click, "_drcheck_secondary_slot")
        self._secondary.setVisible(True)

    @property
    def action_button(self) -> QPushButton | None:
        return self._action

    @property
    def secondary_action_button(self) -> QPushButton:
        return self._secondary

    @property
    def message_text(self) -> str:
        return self._message.text()

    @property
    def hint_text(self) -> str:
        return self._hint.text()


class LoadingPanel(QWidget):
    """加载态：进度条 + 当前步骤 + 已用时。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setMaximumWidth(theme.size_px("state-w"))
        self.setMinimumWidth(theme.size_px("state-min-w"))
        layout = QVBoxLayout(self)
        pad = theme.space_px("6")
        layout.setContentsMargins(pad, pad, pad, pad)
        layout.setSpacing(theme.space_px("3"))

        self._badge = QLabel()
        icon_edge = theme.size_px("icon-lg")
        self._badge.setPixmap(icons.icon("loader-circle", "info", icon_edge).pixmap(icon_edge, icon_edge))
        self._badge.setAlignment(Qt.AlignmentFlag.AlignLeft)

        self._step = QLabel("正在准备核验…")
        self._step.setObjectName("SectionTitle")

        self._detail = QLabel("")
        self._detail.setObjectName("Caption")

        self._progress = QProgressBar()
        self._progress.setRange(0, 0)  # 忙碌态：不确定进度
        self._progress.setProperty("busy", "true")
        self._progress.setTextVisible(False)

        layout.addWidget(self._badge)
        layout.addWidget(self._step)
        layout.addWidget(self._detail)
        layout.addWidget(self._progress)
        layout.addStretch(1)

    def set_step(self, step: str, detail: str = "") -> None:
        """更新当前步骤与已用时。"""
        self._step.setText(step)
        self._detail.setText(detail)

    @property
    def progress(self) -> QProgressBar:
        return self._progress

    @property
    def step_text(self) -> str:
        return self._step.text()

    @property
    def detail_text(self) -> str:
        return self._detail.text()


class SummaryBar(QFrame):
    """底部运行摘要条：结论分布 + 唯一主操作。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("Card")
        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(
            theme.space_px("4"), theme.space_px("3"),
            theme.space_px("4"), theme.space_px("3"),
        )
        self._layout.setSpacing(theme.space_px("2"))
        self._summary_text = ""
        self._actions: list = []

        self._summary = QLabel()
        self._summary.setObjectName("Caption")
        self._layout.addWidget(self._summary)
        self._layout.addStretch(1)

    def set_summary(self, text: str) -> None:
        self._summary_text = str(text or "")
        self._summary.setText(self._summary_text)

    @property
    def summary_label(self) -> QLabel:
        return self._summary

    def add_action(self, widget) -> None:
        """把操作按钮挂到摘要条右侧（主按钮只有一个）。"""
        self._actions.append(widget)
        self._layout.addWidget(widget)

    def adapt_to_width(self, width: int) -> None:
        """窄屏退化：摘要文案按可用宽度省略，避免把右侧动作按钮挤出窗口。"""
        if not self._summary_text:
            return
        used = 2 * theme.space_px("4") + self._layout.spacing() * (2 + len(self._actions))
        for action in self._actions:
            used += action.sizeHint().width()
        available = max(0, width - used - theme.space_px("2"))
        metrics = QFontMetrics(self._summary.font())
        self._summary.setText(
            metrics.elidedText(self._summary_text, Qt.TextElideMode.ElideRight, available)
        )


class ConfirmDialog(QDialog):
    """破坏性操作二次确认框（task 41）。

    硬规则：主题化 QDialog，**不用**原生 alert/prompt/confirm；
    后果文案写清「会丢什么、能否恢复」；确认按钮走危险色令牌规则
    （``#DangerAction``），Esc / 取消都走 reject 路径（取消即无副作用）。
    """

    def __init__(
        self,
        title: str,
        consequence: str,
        *,
        confirm_text: str = "确认",
        cancel_text: str = "取消",
        danger: bool = True,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("ConfirmDialog")
        self.setWindowTitle(title)
        self.setModal(True)

        layout = QVBoxLayout(self)
        pad = theme.space_px("4")
        layout.setContentsMargins(pad, pad, pad, pad)
        layout.setSpacing(theme.space_px("3"))

        header = QHBoxLayout()
        header.setSpacing(theme.space_px("2"))
        icon_edge = theme.size_px("icon-lg")
        badge = QLabel()
        badge.setPixmap(
            icons.icon("triangle-alert", "danger", icon_edge).pixmap(icon_edge, icon_edge)
        )
        header.addWidget(badge)
        title_label = QLabel(title)
        title_label.setObjectName("SectionTitle")
        header.addWidget(title_label)
        header.addStretch(1)
        layout.addLayout(header)

        self.consequence_label = QLabel(consequence)
        self.consequence_label.setObjectName("EmptyState")
        self.consequence_label.setWordWrap(True)
        layout.addWidget(self.consequence_label)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.cancel_button = QPushButton(cancel_text)
        self.cancel_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.cancel_button.clicked.connect(self.reject)
        buttons.addWidget(self.cancel_button)
        self.confirm_button = QPushButton(confirm_text)
        self.confirm_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        if danger:
            self.confirm_button.setObjectName("DangerAction")
        self.confirm_button.clicked.connect(self.accept)
        buttons.addWidget(self.confirm_button)
        layout.addLayout(buttons)

        self.setMinimumWidth(theme.size_px("drawer-w"))


class CheckDetailPanel(QWidget):
    """结论详情面板（task 13 · 点行展开）：实测值 + 证据行回指 + 依据出处。

    嵌在底部 dock 区，**不另开窗口**；证据行一键复制。数据由主窗口从状态库
    ``get_check_detail`` 取来喂入（骨架模式退化为样例行字段），本面板只展示、
    不触业务管线。结论徽标走 ``#Verdict*`` 令牌规则（颜色 + 文字双编码）。
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("CheckDetailPanel")
        #: 最近一次复制的证据行文本（测试断言用）
        self.last_copied_text = ""

        layout = QVBoxLayout(self)
        pad = theme.space_px("3")
        layout.setContentsMargins(pad, pad, pad, pad)
        layout.setSpacing(theme.space_px("2"))

        # -- 标题行：核查项编号 + 结论徽标 + 收起 --
        header = QHBoxLayout()
        header.setSpacing(theme.space_px("2"))
        self.title_label = QLabel("核查项详情")
        self.title_label.setObjectName("SectionTitle")
        header.addWidget(self.title_label)
        self.badge = QLabel("")
        self.badge.setObjectName(verdict_badge_object("未核验"))
        header.addWidget(self.badge)
        header.addStretch(1)
        self.close_button = QPushButton("收起详情")
        self.close_button.setIcon(icons.icon("circle-minus", "text-secondary"))
        self.close_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        header.addWidget(self.close_button)
        layout.addLayout(header)

        # -- 实测值（等宽 + MetricValue 令牌样式） --
        observed_row = QHBoxLayout()
        observed_row.setSpacing(theme.space_px("2"))
        observed_caption = QLabel("实测值")
        observed_caption.setObjectName("Caption")
        observed_row.addWidget(observed_caption)
        self.observed_label = QLabel("—")
        self.observed_label.setObjectName("MetricValue")
        self.observed_label.setFont(theme.mono_font(self.observed_label.font()))
        observed_row.addWidget(self.observed_label)
        observed_row.addStretch(1)
        layout.addLayout(observed_row)

        # -- 依据出处 + 判定说明 --
        self.basis_label = QLabel("依据出处 —")
        self.basis_label.setObjectName("Caption")
        self.basis_label.setWordWrap(True)
        layout.addWidget(self.basis_label)
        self.detail_label = QLabel("")
        self.detail_label.setObjectName("Caption")
        self.detail_label.setWordWrap(True)
        layout.addWidget(self.detail_label)

        # -- 证据行回指（等宽列表 + 反查结果 + 一键复制） --
        self.evidence_caption = QLabel("证据行回指（system.env.table.column@行号）")
        self.evidence_caption.setObjectName("Caption")
        layout.addWidget(self.evidence_caption)
        self.evidence_list = QListWidget()
        self.evidence_list.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.evidence_list.setFont(theme.mono_font(self.evidence_list.font()))
        self.evidence_list.setMaximumHeight(theme.size_px("row-h") * 4)
        layout.addWidget(self.evidence_list)
        self.lookup_label = QLabel("")
        self.lookup_label.setObjectName("Caption")
        self.lookup_label.setWordWrap(True)
        layout.addWidget(self.lookup_label)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.copy_button = QPushButton("复制证据行")
        self.copy_button.setIcon(icons.icon("copy", "text-secondary"))
        self.copy_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.copy_button.setToolTip("把本核查项的全部证据行复制到剪贴板")
        self.copy_button.clicked.connect(self.copy_evidence)
        buttons.addWidget(self.copy_button)
        layout.addLayout(buttons)

    def show_check(self, check_row, detail=None, lookup_text: str = "") -> None:
        """摊开一个核查项的详情；``detail`` 为状态库 ``CheckDetail``（可缺省）。"""
        verdict = str(getattr(check_row, "verdict", "") or "")
        self.title_label.setText(
            "核查项 {} · 手册条目 {}".format(
                getattr(check_row, "check_item_id", "") or "—",
                getattr(check_row, "manual_item_no", "") or "—",
            )
        )
        self.badge.setText(verdict or "未核验")
        self.badge.setObjectName(verdict_badge_object(verdict))
        _restyle(self.badge)

        evidence: list[str] = []
        if detail is not None:
            measurements = list(getattr(detail, "measurements", []) or [])
            observed = measurements[-1].observed_value if measurements else ""
            manual = getattr(detail, "manual_item", None)
            if manual is not None and str(getattr(manual, "threshold_source", "") or ""):
                basis = "{}（手册第 {} 行）".format(manual.threshold_source, manual.row_no)
            else:
                basis = ""
            explanation = str(getattr(getattr(detail, "check_item", None), "issues", "") or "")
            evidence = [
                str(item.evidence_line)
                for item in (getattr(detail, "evidence", []) or [])
                if str(item.evidence_line or "").strip()
            ]
        else:
            observed = str(getattr(check_row, "observed_value", "") or "")
            basis = ""
            explanation = ""
            evidence = [
                line
                for line in str(getattr(check_row, "evidence_line", "") or "").split(" | ")
                if line and line != "—"
            ]

        self.observed_label.setText(observed or "—")
        self.basis_label.setText("依据出处 {}".format(basis or "—"))
        self.detail_label.setText("判定说明 {}".format(explanation or "—"))

        self.evidence_list.clear()
        for line in evidence:
            self.evidence_list.addItem(line)
        if lookup_text:
            self.lookup_label.setText(lookup_text)
        elif evidence:
            self.lookup_label.setText("回指不可用：本批次没有投送目录记录")
        else:
            self.lookup_label.setText("（无证据行）")

    def copy_evidence(self) -> str:
        """一键复制全部证据行；返回复制文本（测试断言用），空列表不写剪贴板。"""
        lines = [
            self.evidence_list.item(index).text()
            for index in range(self.evidence_list.count())
        ]
        text = "\n".join(lines)
        self.last_copied_text = text
        if not text:
            return text
        app = QApplication.instance()
        if app is not None:
            clipboard = app.clipboard()
            if clipboard is not None:
                clipboard.setText(text)
        return text
