# -*- coding: utf-8 -*-
"""主屏骨架的离屏渲染验证（对应 task 3：灰度视觉骨架 + 七态齐备）。

锁住的是三件事：

* **版式**：顶栏（批次选择 + 状态条）、中央核查项表、右侧步骤回放抽屉、底部运行摘要条；
* **表格**：粘性表头、行悬停、数值右对齐 + 等宽、状态圆点 + 文字、超 200 行分页；
* **纪律**：图标走 Lucide SVG（禁 emoji）、界面代码里没有裸色值、颜色不单独承载含义。

悬停 / 按下 / 焦点可见三态的**视觉**由 theme/theme.qss（令牌编译产物）承担，
本用例锁住「这些规则存在」与「控件具备产生这些状态的前提」；
加载 / 空 / 错 / 禁用四态是真实的状态切换与属性断言。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QAbstractButton, QDockWidget, QStyleOptionViewItem, QTableView

from drcheck.ui import icons, theme
from drcheck.ui.delegates import MonoCellDelegate, StatusDotDelegate, verdict_role
from drcheck.ui.main_window import VIEW_DATA, VIEW_EMPTY, VIEW_ERROR, VIEW_LOADING, MainWindow
from drcheck.ui.models import (
    PAGINATION_THRESHOLD,
    PAGE_SIZE,
    SAMPLE_ROWS,
    CheckItemTableModel,
    CheckRow,
)

ROOT = Path(__file__).resolve().parents[2]
QSS = (ROOT / "theme" / "theme.qss").read_text(encoding="utf-8")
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
    qtbot.wait(30)
    return win


# --------------------------------------------------------------------- 版式


def test_layout_has_all_regions(window):
    """顶栏（批次选择）、中央核查项表、右侧抽屉、底部摘要条四块都在。"""
    assert window.batch_combo.count() >= 1, "顶栏没有批次选择"
    assert isinstance(window.table_view, QTableView), "中央区域没有核查项表"
    assert isinstance(window.replay_drawer, QDockWidget), "右侧没有步骤回放抽屉"
    assert window.dockWidgetArea(window.replay_drawer) == Qt.DockWidgetArea.RightDockWidgetArea
    assert window.summary_bar is not None, "底部没有运行摘要条"
    assert window.primary_action.objectName() == "PrimaryAction", "底部缺唯一主按钮"
    assert window.status_label.text().startswith("批次 "), "状态条没有批次与状态口径"


def test_table_columns_match_visual_goal(window):
    """核查项表的五列与视觉目标卡一致（手册条目号 / 核查项 / 实测值 / 证据行 / 结论）。"""
    model = window.model
    assert model.COLUMNS == ("手册条目号", "核查项", "实测值", "证据行", "结论")
    header = window.table_view.model()
    for col, name in enumerate(model.COLUMNS):
        assert header.headerData(col, Qt.Orientation.Horizontal) == name


# --------------------------------------------------------------------- 表格


def test_table_shows_sample_rows(window):
    """骨架阶段表里是静态脱敏样例，行数与样例一致。"""
    model = window.model
    assert model.rowCount() == len(SAMPLE_ROWS)
    assert window.table_view.model().rowCount() == len(SAMPLE_ROWS)
    assert model.data(model.index(0, 0)) == SAMPLE_ROWS[0].manual_item_no


def test_table_header_is_sticky_and_rows_hoverable(window):
    """粘性表头 + 行悬停 + 斑马行 + 行高表高都按令牌落。"""
    table = window.table_view
    assert table.verticalHeader().isHidden(), "行号列应隐藏（行号由条目号列承担）"
    assert table.alternatingRowColors(), "表格应开斑马行"
    assert table.hasMouseTracking(), "行悬停需要开启鼠标跟踪"
    assert table.horizontalHeader().height() == theme.size_px("header-h")
    assert table.verticalHeader().defaultSectionSize() == theme.size_px("row-h")


def test_numeric_column_is_mono_and_right_aligned(window):
    """实测值列走等宽字体（tabular-nums 的等价实现）并右对齐。"""
    delegate = window.table_view.itemDelegateForColumn(CheckItemTableModel.COL_OBSERVED)
    assert isinstance(delegate, MonoCellDelegate)
    assert CheckItemTableModel.COL_OBSERVED in MonoCellDelegate.RIGHT_ALIGN_COLUMNS

    option = QStyleOptionViewItem()
    delegate.initStyleOption(option, window.model.index(0, CheckItemTableModel.COL_OBSERVED))
    assert option.displayAlignment & Qt.AlignmentFlag.AlignRight
    families = option.font.families()
    assert any(family in ("SF Mono", "Consolas", "Menlo", "JetBrains Mono") for family in families), families


def test_status_column_is_dot_plus_text(window):
    """状态圆点 + 文字：颜色不单独承载含义。"""
    delegate = window.table_view.itemDelegateForColumn(CheckItemTableModel.COL_VERDICT)
    assert isinstance(delegate, StatusDotDelegate)

    roles = {
        verdict_role(v) for v in ("达标", "不达标", "待补证据", "阈值未配置", "不适用", "未核验")
    }
    assert len(roles) >= 4, "不同结论应映射到不同语义色位"

    verdicts = {
        window.model.data(window.model.index(row, CheckItemTableModel.COL_VERDICT))
        for row in range(window.model.rowCount())
    }
    assert {"达标", "不达标", "待补证据"} <= verdicts, "样例里应同时出现三类主要结论"
    for verdict in verdicts:
        assert verdict, "状态文字为空：颜色不得单独承载含义"


def test_pagination_beyond_threshold():
    """超过 200 行即分页，翻页后行内容随之变化。"""
    rows = []
    for i in range(250):
        base = SAMPLE_ROWS[i % len(SAMPLE_ROWS)]
        rows.append(
            CheckRow(
                manual_item_no="HM-{:03d}".format(i + 1),
                check_text=base.check_text,
                observed_value=base.observed_value,
                evidence_line=base.evidence_line,
                verdict=base.verdict,
            )
        )
    model = CheckItemTableModel(rows)
    assert model.needs_pagination is True
    assert model.page_count == 3
    assert model.rowCount() == PAGE_SIZE

    model.set_page(1)
    assert model.rowCount() == PAGE_SIZE
    assert model.page_label().startswith("第 2 / 3 页")
    assert model.data(model.index(0, 0)) == "HM-101"

    model.set_page(2)
    assert model.data(model.index(0, 0)) == "HM-201"

    model.set_page(0)
    assert model.page_label() == "第 1 / 3 页 · 共 250 项"


def test_small_batch_has_no_pagination(window):
    """样例只有 12 行，不启用分页（翻页按钮禁用）。"""
    assert window.model.needs_pagination is False
    assert window.model.page_count == 1
    assert window.prev_button.isEnabled() is False
    assert window.next_button.isEnabled() is False
    assert len(SAMPLE_ROWS) <= PAGINATION_THRESHOLD


# --------------------------------------------------------------------- 七态


def test_state_default(window):
    """默认态：有数据，核查项表可见。"""
    assert window.view_state == VIEW_DATA
    assert window.table_view.isVisible()
    assert window.page_label.text().startswith("第 1 / 1 页")


def test_state_hover_and_pressed_have_style_rules(window):
    """悬停 / 按下 / 焦点可见三态由令牌编译出的 QSS 承担，规则必须在。"""
    for rule in (
        "QPushButton:hover",
        "QPushButton:pressed",
        "QPushButton:focus",
        "QPushButton:disabled",
        "QTableView::item:hover",
        "QTableView:focus",
    ):
        assert rule in QSS, "theme.qss 缺少状态规则：{}".format(rule)
    assert window.table_view.hasMouseTracking()


def test_state_focus_is_reachable(window):
    """焦点可见：可交互控件都能用键盘走到，不许出现 NoFocus 的按钮。

    Qt 自带的内部控件（表头角落按钮等，objectName 以 ``qt_`` 开头）不在此列。
    """
    buttons = [
        button
        for button in window.findChildren(QAbstractButton)
        if not button.objectName().startswith("qt_")
    ]
    assert buttons, "窗口里没有可交互控件"
    for button in buttons:
        assert button.focusPolicy() != Qt.FocusPolicy.NoFocus, "控件拿不到焦点：{}".format(
            button.objectName() or button.text()
        )
    assert window.table_view.focusPolicy() != Qt.FocusPolicy.NoFocus


def test_state_disabled_primary_action(window):
    """禁用态：未勾选任何核查项时，唯一主按钮不可点。"""
    assert window.primary_action.isEnabled() is False
    window.set_confirmed_count(0)
    assert window.primary_action.isEnabled() is False
    window.set_confirmed_count(2)
    assert window.primary_action.isEnabled() is True
    window.set_confirmed_count(0)
    assert window.primary_action.isEnabled() is False


def test_state_loading(window):
    """加载态：进度条 + 当前步骤 + 忙碌属性；主按钮在忙碌期间禁用。"""
    window.set_view_state(VIEW_LOADING)
    assert window.loading_panel.isVisible()
    assert window.loading_panel.progress.isVisible()
    assert "正在核验" in window.loading_panel.step_text
    assert window.primary_action.property("busy") == "true"
    assert window.primary_action.isEnabled() is False


def test_state_empty_gives_next_action(window):
    """空态：写清下一步动作，不给空白页。"""
    window.set_view_state(VIEW_EMPTY)
    assert window.empty_state.isVisible()
    assert "inbox" in window.empty_state.hint_text, "空态没告诉用户材料放哪"
    action = window.empty_state.action_button
    assert action is not None and action.text() == "导入演练批次"
    assert action.icon().isNull() is False


def test_state_error_says_where_and_how(window):
    """错态：写清错在哪、怎么改。"""
    window.set_view_state(VIEW_ERROR)
    assert window.error_state.isVisible()
    assert "第 3 行第 2 列" in window.error_state.message_text
    assert "GB18030" in window.error_state.message_text
    assert window.error_state.hint_text.strip(), "错态没有给处置建议"


# --------------------------------------------------------------------- 纪律


def test_icons_are_lucide_svg_not_emoji(window):
    """图标位全部走 Lucide SVG；emoji 不得作图标。"""
    required = [
        "folder-open", "play", "refresh-cw",
        "circle-check", "circle-x", "circle-alert", "circle-minus",
        "file-search", "copy", "clock", "user",
        "ticket-plus", "file-down", "shield-check", "bell",
        "inbox", "loader-circle", "triangle-alert",
    ]
    for name in required:
        path = icons.icon_path(name)
        assert path.exists(), "缺少图标资源：{}".format(name)
        assert path.read_text(encoding="utf-8").lstrip().startswith("<svg")

    assert window.import_button.icon().isNull() is False, "顶栏按钮没有真图标"
    assert window.primary_action.icon().isNull() is False, "主按钮没有真图标"

    for source in sorted(UI_DIR.glob("*.py")):
        found = EMOJI_RE.findall(source.read_text(encoding="utf-8"))
        assert not found, "界面代码里出现 emoji：{}".format(source.name)


def test_ui_source_has_no_bare_color_values():
    """界面代码里不出现裸色值：颜色一律经令牌取数口。"""
    for source in sorted(UI_DIR.glob("*.py")):
        found = HEX_RE.findall(source.read_text(encoding="utf-8"))
        assert not found, "{} 里有裸色值：{}".format(source.name, sorted(set(found)))
    assert "theme.color(" in (UI_DIR / "delegates.py").read_text(encoding="utf-8")


def test_summary_bar_reports_verdict_counts(window):
    """底部运行摘要条给出结论分布（不是一句口号）。"""
    text = window.summary_bar._summary.text()
    assert "核查项 12" in text
    assert "达标" in text and "不达标" in text and "待补证据" in text


# ----------------------------------------------------------------- 离屏渲染


def test_offscreen_render_writes_skeleton_png(window, qtbot):
    """离屏渲染落 build/ui-check/skeleton.png（构建目录，发布前清理会删）。"""
    out_dir = ROOT / "build" / "ui-check"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "skeleton.png"

    window.set_view_state(VIEW_DATA)
    qtbot.wait(30)
    pixmap = window.grab()
    assert pixmap.width() > 0 and pixmap.height() > 0
    assert pixmap.save(str(out_path)), "离屏渲染未能落盘"

    image = QImage(str(out_path))
    assert not image.isNull(), "落盘的 PNG 不可读"
    assert image.width() >= 1440 and image.height() >= 900
    assert out_path.stat().st_size > 0
