# -*- coding: utf-8 -*-
"""表格 delegate：状态圆点 + 文字、等宽数值列。

两条硬约束（见 docs/DESIGN.md §2.2、§5）：

1. **颜色不单独承载含义** —— 状态圆点旁永远有结论文字，色觉障碍用户靠文字也读得懂；
2. **数字等宽** —— Qt 没有 ``font-variant-numeric: tabular-nums``，改由等宽字体族
   （``font.mono-stack``）承载，数值列右对齐，位数变化不跳字。
"""

from __future__ import annotations

from PySide6.QtCore import QRect, QRectF, Qt
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QStyle, QStyleOptionButton, QStyledItemDelegate

from . import theme

# 结论 → 令牌颜色角色（语义四色 + 灰阶「不适用」）
VERDICT_ROLE = {
    "达标": "success",
    "不达标": "danger",
    "待补证据": "warning",
    "阈值未配置": "warning",
    "不适用": "muted-status",
    "未核验": "info",
}


def verdict_role(verdict: str) -> str:
    """结论对应的令牌颜色角色；未登记的结论退到灰阶，不臆造语义色。"""
    return VERDICT_ROLE.get(verdict, "muted-status")


# 结论 → 主题徽标 objectName（theme.qss 的 QLabel#Verdict* 规则，颜色 + 文字双编码）
VERDICT_BADGE = {
    "达标": "VerdictSuccess",
    "不达标": "VerdictDanger",
    "待补证据": "VerdictWarning",
    "阈值未配置": "VerdictWarning",
    "不适用": "VerdictMuted",
    "未核验": "VerdictInfo",
}


def verdict_badge_object(verdict: str) -> str:
    """结论对应的徽标 objectName；未登记的结论退到灰阶徽标。"""
    return VERDICT_BADGE.get(verdict, "VerdictMuted")


def _paint_panel(painter: QPainter, option) -> None:
    """让控件自己画底（选中 / 悬停 / 斑马行），保证行悬停与选中态不被自绘吃掉。"""
    widget = option.widget
    if widget is None:
        return
    widget.style().drawPrimitive(
        QStyle.PrimitiveElement.PE_PanelItemViewItem, option, painter, widget
    )


class StatusDotDelegate(QStyledItemDelegate):
    """结论列：状态圆点 + 文字。"""

    def paint(self, painter: QPainter, option, index) -> None:
        _paint_panel(painter, option)
        verdict = str(index.data(Qt.ItemDataRole.DisplayRole) or "")

        dot = theme.size_px("dot")
        pad = theme.space_px("3")
        gap = theme.space_px("2")
        rect = option.rect

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(theme.color(verdict_role(verdict)))
        center_x = rect.left() + pad + dot / 2
        painter.drawEllipse(
            QRectF(center_x - dot / 2, rect.center().y() - dot / 2, dot, dot)
        )

        painter.setPen(option.palette.color(option.palette.ColorRole.Text))
        text_left = rect.left() + pad + dot + gap
        painter.drawText(
            QRect(text_left, rect.top(), max(0, rect.right() - text_left), rect.height()),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            verdict,
        )
        painter.restore()

    def sizeHint(self, option, index):
        size = super().sizeHint(option, index)
        size.setWidth(size.width() + theme.space_px("3"))
        return size


class MonoCellDelegate(QStyledItemDelegate):
    """等宽单元格：手册条目号 / 实测值 / 证据行。数值列右对齐。"""

    RIGHT_ALIGN_COLUMNS = (2,)

    def initStyleOption(self, option, index) -> None:
        super().initStyleOption(option, index)
        option.font = theme.mono_font(option.font)
        if index.column() in self.RIGHT_ALIGN_COLUMNS:
            option.displayAlignment = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter


class CheckCellDelegate(QStyledItemDelegate):
    """人工确认勾选列（task 13）：自绘复选框 + 面板底（悬停 / 选中不被吃掉）。

    切换入口统一在 :meth:`ConfirmedCheckItemTableModel.toggle_check`
    （鼠标 ``clicked`` 信号与空格键），本 delegate 只负责绘制：
    ``editorEvent`` 显式不处理勾选切换，避免与视图原生行为形成双路径。
    无 ``ItemIsUserCheckable`` 标志的行（骨架样例行）画禁用态占位框，
    不冒充可勾选。
    """

    def paint(self, painter: QPainter, option, index) -> None:
        _paint_panel(painter, option)
        widget = option.widget
        if widget is None:
            return

        checkable = bool(index.flags() & Qt.ItemFlag.ItemIsUserCheckable)
        enabled = bool(index.flags() & Qt.ItemFlag.ItemIsEnabled)
        state = index.data(Qt.ItemDataRole.CheckStateRole)

        edge = theme.size_px("icon-md")
        rect = option.rect
        box = QRect(
            rect.left() + (rect.width() - edge) // 2,
            rect.center().y() - edge // 2,
            edge,
            edge,
        )

        painter.save()
        button_option = QStyleOptionButton()
        button_option.rect = box
        button_option.state = QStyle.StateFlag.State_Enabled
        if not enabled or not checkable:
            button_option.state &= ~QStyle.StateFlag.State_Enabled
        if checkable and state == Qt.CheckState.Checked:
            button_option.state |= QStyle.StateFlag.State_On
        else:
            button_option.state |= QStyle.StateFlag.State_Off
        widget.style().drawPrimitive(
            QStyle.PrimitiveElement.PE_IndicatorCheckBox, button_option, painter, widget
        )
        painter.restore()

    def sizeHint(self, option, index):
        size = super().sizeHint(option, index)
        size.setWidth(theme.size_px("icon-md") + 2 * theme.space_px("3"))
        return size

    def editorEvent(self, event, model, option, index) -> bool:
        # 勾选切换唯一入口是模型的 toggle_check；此处显式不处理，杜绝双路径。
        return False
