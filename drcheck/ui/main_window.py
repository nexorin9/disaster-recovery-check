# -*- coding: utf-8 -*-
"""主屏（task 3 骨架 + task 13 业务接线 + task 41 状态与打磨）。

版式（见 docs/DESIGN.md §3 与 docs/concepts/visual-goal.md）：

    ┌─ 顶栏：批次选择 + 结论筛选 + 导入 / 开始 / 重跑 + 批次操作 + 抽屉开关 ─┐
    ├─ 中央：核查项表（唯一主角；勾选 + 五列，粘性表头 + 状态圆点） ───────┤
    ├─ 底部 dock：结论详情面板（点行展开：实测值 + 证据行回指 + 依据出处） ─┤
    ├─ 右侧 dock：步骤回放抽屉（StoreStepSource；选行按核查项过滤） ──────┤
    ├─ 底部：运行摘要条 + 唯一主按钮「确认并生成整改工单」 ───────────────┤
    └─ 状态条：批次 / 状态 / 模型与凭据就绪 + 轻量提示 ──────────────────┘

接线纪律：

* 业务只经 :class:`~drcheck.ui.controller.BatchController`（导入 → 跑批 →
  落库 → 确认 → 写回 → 导出）；本文件负责状态切换、勾选交互、二次确认、
  响应式与键盘可达，不直接触业务管线内部；
* **骨架兼容**：缺省 ``controller`` 时行为与 task 3 骨架一致（静态脱敏样例 +
  七态演示），``tests/ui/test_skeleton.py`` / ``test_tray.py`` 不回归；
* 三态由真实业务触发：加载态 = 跑批进度回调（当前步骤 + 已用时）；
  空态 = 未导入批次（给导入入口）；错态 = 缺件 / 缺凭据 / ITSM 非 2xx /
  模型不可达（``errors.describe()`` 处置建议 + ``DegradationReport.to_ui_status``
  + 重试或人工兜底入口）；
* 破坏性操作（清空批次 / 删除本地批次 / 批量改判）一律经 :class:`ConfirmDialog`
  二次确认；**禁原生 alert/prompt/confirm**；操作反馈走状态条 + 轻量提示；
* 快捷键：Ctrl+I 导入、Ctrl+Enter 生成工单、Esc 收起详情、空格切换勾选、
  方向键移动（QTableView 默认）；快捷键表由主 Agent 汇总进 docs；
* 界面 0 裸色值 / 0 裸字号（全走 ``theme`` 令牌）；图标 Lucide SVG，禁 emoji。
"""

from __future__ import annotations

import os
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QDialog,
    QDockWidget,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMainWindow,
    QMenu,
    QPushButton,
    QStackedWidget,
    QTableView,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..core.errors import DrcheckError, describe
from ..state.batch_state import HOLD_PENDING_EVIDENCE
from ..verify.verdict import ALL_VERDICTS
from . import icons, theme
from .controller import MODEL_ERROR_CODES
from .delegates import CheckCellDelegate, MonoCellDelegate, StatusDotDelegate
from .models import FILTER_ALL, ConfirmedCheckItemTableModel
from .replay_drawer import ReplayDrawer, StoreStepSource, format_elapsed
from .states import (
    CheckDetailPanel,
    ConfirmDialog,
    EmptyStateFrame,
    ErrorStateFrame,
    LoadingPanel,
    SummaryBar,
)

VIEW_DATA = "data"
VIEW_EMPTY = "empty"
VIEW_ERROR = "error"
VIEW_LOADING = "loading"

# 状态条口径（骨架模式）：批次 / 状态 / 模型与凭据就绪情况
_STATUS_SUFFIX = "模型未连接 · 凭据 3 项就绪 / 1 项缺失"

# 轻量提示驻留时长（毫秒）：非界面动效，不走 motion 令牌（同 tray 气泡常量手法）
_TOAST_MSECS = 4000


class _CheckTableView(QTableView):
    """核查项表：勾选列空格 / Enter 切换，其余列 Enter 展开详情。

    方向键移动沿用 QTableView 默认键位（键盘可达性测试断言焦点策略与移动）。
    """

    #: Enter 落在非勾选列时发出（主窗口据此展开结论详情）。
    enter_pressed = Signal(object)

    def keyPressEvent(self, event) -> None:
        key = event.key()
        index = self.currentIndex()
        if not event.modifiers() and index.isValid():
            confirm_col = ConfirmedCheckItemTableModel.COL_CONFIRM
            if key in (Qt.Key.Key_Space, Qt.Key.Key_Select) and index.column() == confirm_col:
                if index.flags() & Qt.ItemFlag.ItemIsUserCheckable:
                    self.model().toggle_check(index.row())
                    event.accept()
                    return
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                if index.column() == confirm_col:
                    if index.flags() & Qt.ItemFlag.ItemIsUserCheckable:
                        self.model().toggle_check(index.row())
                else:
                    self.enter_pressed.emit(index)
                event.accept()
                return
        super().keyPressEvent(event)


class _RejudgeDialog(QDialog):
    """批量改判参数框：作用范围 + 目标结论（六类之一）。

    只是参数选择，**不是**二次确认框；确认仍由 :class:`ConfirmDialog` 承担
    （破坏性操作必须二次确认，task 41）。
    """

    def __init__(self, parent=None, *, filtered_count: int = 0, checked_count: int = 0) -> None:
        super().__init__(parent)
        self.setObjectName("RejudgeDialog")
        self.setWindowTitle("批量改判")
        self.setModal(True)

        layout = QVBoxLayout(self)
        pad = theme.space_px("4")
        layout.setContentsMargins(pad, pad, pad, pad)
        layout.setSpacing(theme.space_px("2"))

        scope_caption = QLabel("作用范围")
        scope_caption.setObjectName("Caption")
        layout.addWidget(scope_caption)
        self.scope_combo = QComboBox()
        self.scope_combo.addItem(
            "当前筛选结果（{} 项）".format(filtered_count), "filtered"
        )
        self.scope_combo.addItem("已勾选确认项（{} 项）".format(checked_count), "checked")
        self.scope_combo.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        layout.addWidget(self.scope_combo)

        verdict_caption = QLabel("目标结论")
        verdict_caption.setObjectName("Caption")
        layout.addWidget(verdict_caption)
        self.verdict_combo = QComboBox()
        for verdict in ALL_VERDICTS:
            self.verdict_combo.addItem(verdict, verdict)
        self.verdict_combo.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        layout.addWidget(self.verdict_combo)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.cancel_button = QPushButton("取消")
        self.cancel_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.cancel_button.clicked.connect(self.reject)
        buttons.addWidget(self.cancel_button)
        self.confirm_button = QPushButton("下一步：二次确认")
        self.confirm_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.confirm_button.clicked.connect(self.accept)
        buttons.addWidget(self.confirm_button)
        layout.addLayout(buttons)

        self.setMinimumWidth(theme.size_px("drawer-w"))

    def scope(self) -> str:
        return str(self.scope_combo.currentData() or "filtered")

    def verdict(self) -> str:
        return str(self.verdict_combo.currentData() or "")


class MainWindow(QMainWindow):
    """灾备切换核查 · 主窗口。"""

    def __init__(self, rows=None, controller=None, store=None, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("灾备切换核查")
        self.resize(1440, 900)

        self._controller = controller
        self._store = store
        #: 当前装载的批次号（空 = 未导入）
        self._batch_no = ""
        # 人工确认过的核查项数：未勾选时主按钮禁用
        self._confirmed_count = 0
        self._state = VIEW_DATA
        self._importing = False
        self._drawer_wanted = True
        self._detail_wanted = False
        self._flash_seq = 0
        self._syncing_combo = False
        self._syncing_filter = False
        #: 最近一次写回失败清单（兜底导出入口消费）
        self._last_failures: list = []
        #: 二次确认注入点（测试断言确认 / 取消两路；缺省主题化 ConfirmDialog）
        self.confirm_handler = None

        # 初始行模型：显式 rows 优先；接线模式（有 controller）从空集起步
        # （空态给导入入口，不拿静态样例冒充业务数据）；骨架模式保留脱敏样例。
        if rows is not None:
            initial_rows = rows
        elif controller is not None:
            initial_rows = []
        else:
            initial_rows = None
        self._model = ConfirmedCheckItemTableModel(initial_rows)

        self._build_central()
        self._build_drawer()
        self._build_detail_dock()
        self._build_status_bar()
        self._build_shortcuts()

        empty_action = self.empty_state.action_button
        if empty_action is not None:
            empty_action.clicked.connect(self.on_import_batch)

        if controller is not None:
            self._wire_controller()
            self.set_view_state(VIEW_EMPTY)
        else:
            self.set_view_state(VIEW_DATA)
        self._relax_narrow_minimums()
        self._apply_responsive_layout()

    def _relax_narrow_minimums(self) -> None:
        """窄屏可达性（task 41）：把布局最小宽度的贡献者放开到 0。

        只改最小值（布局 clamp 用），不改 sizeHint——宽屏下各控件仍按令牌
        尺寸排布；窄屏下窗口才缩得下去，缩下去后由
        :meth:`_apply_responsive_layout` 隐藏低优先列 / 收起抽屉 / 省略摘要。
        注意宽高必须一起设（``setMinimumSize``）：只设宽度时最小值不完整，
        布局会当作未设置而回退 ``minimumSizeHint``，窗口就缩不下去。

        窗口自身给一个显式小最小值（drawer-w × 5 行高）：QDockWidget 内部
        坚持 210px 最小宽、卡片框的 minimumSizeHint 又较大，光放开子控件
        窗口仍缩不到窄屏档；显式最小值优先于布局提示参与 clamp。
        """
        self.setMinimumSize(theme.size_px("drawer-w"), theme.size_px("row-h") * 5)
        for widget in (
            self.batch_caption,
            self.filter_caption,
            self.progress_caption,
            self.batch_combo,
            self.filter_combo,
            self.table,
            # 抽屉最小宽度由 replay_drawer 定为 drawer-w 令牌；这里放开实例最小值，
            # 让 768 以下「单列退化」能把窗口缩到 390（≥768 时抽屉仍按 sizeHint 排布）。
            self.replay_drawer,
            self.summary_bar.summary_label,
            self.top_bar,
            self.summary_bar,
        ):
            widget.setMinimumSize(0, 0)

    # ------------------------------------------------------------------ 版式

    def _build_central(self) -> None:
        central = QWidget()
        outer = QVBoxLayout(central)
        margin = theme.space_px("4")
        outer.setContentsMargins(margin, margin, margin, margin)
        outer.setSpacing(theme.space_px("3"))

        outer.addWidget(self._build_top_bar())
        outer.addWidget(self._build_center(), 1)
        outer.addWidget(self._build_bottom_bar())

        self.setCentralWidget(central)

    def _build_top_bar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("Card")
        self.top_bar = bar
        row = QHBoxLayout(bar)
        row.setContentsMargins(
            theme.space_px("4"), theme.space_px("3"),
            theme.space_px("4"), theme.space_px("3"),
        )
        row.setSpacing(theme.space_px("2"))

        self.import_button = QToolButton()
        self.import_button.setIcon(icons.icon("folder-open", "text-secondary"))
        self.import_button.setToolTip("导入演练批次（inbox/<批次号>/ 或现场选择目录）· Ctrl+I")
        self.import_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.import_button.clicked.connect(self.on_import_batch)
        row.addWidget(self.import_button)

        self.batch_caption = QLabel("演练批次")
        self.batch_caption.setObjectName("Caption")
        row.addWidget(self.batch_caption)

        self.batch_combo = QComboBox()
        self.batch_combo.addItems(["SAMPLE-BATCH", "SAMPLE-BATCH-2026Q2"])
        self.batch_combo.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.batch_combo.setToolTip("切换已导入的批次（打开不重跑）")
        self.batch_combo.currentIndexChanged.connect(self._on_batch_combo)
        row.addWidget(self.batch_combo)

        self.filter_caption = QLabel("结论")
        self.filter_caption.setObjectName("Caption")
        row.addWidget(self.filter_caption)

        self.filter_combo = QComboBox()
        self.filter_combo.addItem(FILTER_ALL, "")
        for verdict in ("达标", "不达标", "待补证据", "阈值未配置", "不适用", "未核验"):
            self.filter_combo.addItem(verdict, verdict)
        self.filter_combo.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.filter_combo.setToolTip("按结论分类筛选核查项（全部 / 六类结论）")
        self.filter_combo.currentIndexChanged.connect(self._on_filter_changed)
        row.addWidget(self.filter_combo)

        self.start_button = QToolButton()
        self.start_button.setIcon(icons.icon("play", "text-secondary"))
        self.start_button.setToolTip("开始核验（对当前批次重新跑批判定）")
        self.start_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.start_button.clicked.connect(self._on_rerun)
        row.addWidget(self.start_button)

        self.rerun_button = QToolButton()
        self.rerun_button.setIcon(icons.icon("refresh-cw", "text-secondary"))
        self.rerun_button.setToolTip("重跑当前批次")
        self.rerun_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.rerun_button.clicked.connect(self._on_rerun)
        row.addWidget(self.rerun_button)

        self.batch_ops_button = QToolButton()
        self.batch_ops_button.setIcon(icons.icon("inbox", "text-secondary"))
        self.batch_ops_button.setToolTip("批次操作：清空 / 删除本地批次 / 批量改判（均二次确认）")
        self.batch_ops_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.batch_ops_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        menu = QMenu(self.batch_ops_button)
        self.clear_action = menu.addAction(
            icons.icon("circle-minus", "text-secondary"), "清空批次显示"
        )
        self.delete_action = menu.addAction(
            icons.icon("circle-x", "danger"), "删除本地批次…"
        )
        menu.addSeparator()
        self.rejudge_action = menu.addAction(
            icons.icon("refresh-cw", "text-secondary"), "批量改判…"
        )
        self.clear_action.triggered.connect(self.on_clear_batch)
        self.delete_action.triggered.connect(self.on_delete_batch)
        self.rejudge_action.triggered.connect(self._on_rejudge_menu)
        self.batch_ops_button.setMenu(menu)
        row.addWidget(self.batch_ops_button)

        self.drawer_toggle = QToolButton()
        self.drawer_toggle.setIcon(icons.icon("file-search", "text-secondary"))
        self.drawer_toggle.setToolTip("展开 / 收起右侧步骤回放抽屉")
        self.drawer_toggle.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.drawer_toggle.setCheckable(True)
        self.drawer_toggle.setChecked(True)
        self.drawer_toggle.toggled.connect(self._on_drawer_toggle)
        row.addWidget(self.drawer_toggle)

        row.addStretch(1)

        self.progress_caption = QLabel("本步 8.4s · 取数命中 3 表 · 证据行 12")
        self.progress_caption.setObjectName("Caption")
        row.addWidget(self.progress_caption)

        return bar

    def _build_center(self) -> QStackedWidget:
        self._stack = QStackedWidget()

        # --- 有数据：核查项表（本产品的唯一主角） ---
        data_page = QWidget()
        data_layout = QVBoxLayout(data_page)
        data_layout.setContentsMargins(0, 0, 0, 0)
        data_layout.setSpacing(theme.space_px("2"))

        self.table = _CheckTableView()
        self.table.setObjectName("VerdictTable")
        self.table.setModel(self._model)
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setMouseTracking(True)
        self.table.setFocusPolicy(Qt.FocusPolicy.TabFocus)

        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(theme.size_px("row-h"))
        header = self.table.horizontalHeader()
        header.setHighlightSections(False)
        header.setFixedHeight(theme.size_px("header-h"))
        header.setSectionResizeMode(
            ConfirmedCheckItemTableModel.COL_CONFIRM, QHeaderView.ResizeMode.Fixed
        )
        header.setSectionResizeMode(
            ConfirmedCheckItemTableModel.COL_MANUAL_NO, QHeaderView.ResizeMode.Fixed
        )
        header.setSectionResizeMode(
            ConfirmedCheckItemTableModel.COL_CHECK_TEXT, QHeaderView.ResizeMode.Stretch
        )
        header.setSectionResizeMode(
            ConfirmedCheckItemTableModel.COL_OBSERVED, QHeaderView.ResizeMode.Fixed
        )
        header.setSectionResizeMode(
            ConfirmedCheckItemTableModel.COL_EVIDENCE, QHeaderView.ResizeMode.Fixed
        )
        header.setSectionResizeMode(
            ConfirmedCheckItemTableModel.COL_VERDICT, QHeaderView.ResizeMode.Fixed
        )
        self.table.setColumnWidth(
            ConfirmedCheckItemTableModel.COL_CONFIRM,
            theme.size_px("icon-md") + 2 * theme.space_px("3"),
        )
        self.table.setColumnWidth(
            ConfirmedCheckItemTableModel.COL_MANUAL_NO, theme.size_px("col-item-no")
        )
        self.table.setColumnWidth(
            ConfirmedCheckItemTableModel.COL_OBSERVED, theme.size_px("col-observed")
        )
        self.table.setColumnWidth(
            ConfirmedCheckItemTableModel.COL_EVIDENCE, theme.size_px("col-evidence")
        )
        self.table.setColumnWidth(
            ConfirmedCheckItemTableModel.COL_VERDICT, theme.size_px("col-verdict")
        )

        self.table.setItemDelegateForColumn(
            ConfirmedCheckItemTableModel.COL_CONFIRM, CheckCellDelegate(self.table)
        )
        self.table.setItemDelegateForColumn(
            ConfirmedCheckItemTableModel.COL_VERDICT, StatusDotDelegate(self.table)
        )
        self.table.setItemDelegateForColumn(
            ConfirmedCheckItemTableModel.COL_MANUAL_NO, MonoCellDelegate(self.table)
        )
        self.table.setItemDelegateForColumn(
            ConfirmedCheckItemTableModel.COL_OBSERVED, MonoCellDelegate(self.table)
        )
        self.table.setItemDelegateForColumn(
            ConfirmedCheckItemTableModel.COL_EVIDENCE, MonoCellDelegate(self.table)
        )
        self.table.clicked.connect(self._on_table_clicked)
        self.table.enter_pressed.connect(self._on_table_clicked)
        self._model.check_toggled.connect(self._on_check_toggled)

        data_layout.addWidget(self.table, 1)
        data_layout.addWidget(self._build_pagination())
        self._stack.addWidget(data_page)

        # --- 空态 ---
        self.empty_state = EmptyStateFrame(
            "还没有导入演练批次",
            "把切换手册和关键业务清单放进 inbox/<演练批次号>/，或直接拖进窗口，然后点左上角「导入演练批次」。",
            "导入演练批次",
        )
        self._stack.addWidget(self._centered(self.empty_state))

        # --- 错态 ---
        self.error_state = ErrorStateFrame(
            "第 3 行第 2 列：GB18030 解码失败",
            "确认该文件是否为 UTF-8 / GBK / GB18030 之一；仍不可解析时转人工录入并记「人工录入」。",
            "重试导入",
        )
        self._stack.addWidget(self._centered(self.error_state))

        # --- 加载态 ---
        self.loading_panel = LoadingPanel()
        self.loading_panel.set_step("正在核验 HM-04 · 已用 8.4s", "取数命中 1 表 · 证据行 1")
        self._stack.addWidget(self._centered(self.loading_panel))

        return self._stack

    @staticmethod
    def _centered(widget) -> QWidget:
        """状态面板居中摆放：不让它拉成一整块灰底。"""
        holder = QWidget()
        column = QVBoxLayout(holder)
        column.setContentsMargins(0, 0, 0, 0)
        column.addStretch(1)
        column.addWidget(widget, 0, Qt.AlignmentFlag.AlignHCenter)
        column.addStretch(1)
        return holder

    def _build_pagination(self) -> QWidget:
        bar = QWidget()
        row = QHBoxLayout(bar)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(theme.space_px("2"))

        self.page_label = QLabel()
        self.page_label.setObjectName("Caption")
        row.addWidget(self.page_label)
        row.addStretch(1)

        self.prev_button = QPushButton("上一页")
        self.prev_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.prev_button.clicked.connect(lambda: self._goto_page(self._model.page - 1))
        row.addWidget(self.prev_button)

        self.next_button = QPushButton("下一页")
        self.next_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.next_button.clicked.connect(lambda: self._goto_page(self._model.page + 1))
        row.addWidget(self.next_button)

        return bar

    def _build_bottom_bar(self) -> SummaryBar:
        self.summary_bar = SummaryBar()

        self.export_button = QPushButton("导出结论")
        self.export_button.setIcon(icons.icon("file-down", "text-secondary"))
        self.export_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.export_button.setToolTip("导出《灾备切换演练结论》报告（固定六节）")
        self.export_button.clicked.connect(self.on_export_report)
        self.summary_bar.add_action(self.export_button)

        # 一屏一个主角：底部只有这一个主按钮
        self.primary_action = QPushButton("确认并生成整改工单")
        self.primary_action.setObjectName("PrimaryAction")
        self.primary_action.setIcon(icons.icon("ticket-plus", "on-primary"))
        self.primary_action.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        # Ctrl+Enter 由窗口级 QShortcut 承担（_build_shortcuts），按钮不再单独挂快捷键，
        # 避免焦点在按钮上时双路径触发。
        self.primary_action.setToolTip(
            "逐条勾选确认后，才允许写回 ITSM 生成整改工单 · Ctrl+Enter"
        )
        self.primary_action.clicked.connect(self.on_generate_tickets)
        self.summary_bar.add_action(self.primary_action)

        return self.summary_bar

    def _build_drawer(self) -> None:
        source = StoreStepSource(self._store) if self._store is not None else None
        self.replay_drawer = ReplayDrawer(source=source)
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.replay_drawer)

    def _build_detail_dock(self) -> None:
        """结论详情面板：底部 dock 内嵌，不另开窗口（task 13）。"""
        self.detail_panel = CheckDetailPanel()
        self.detail_dock = QDockWidget("结论详情", self)
        self.detail_dock.setObjectName("DetailDock")
        self.detail_dock.setWidget(self.detail_panel)
        self.detail_dock.setAllowedAreas(Qt.DockWidgetArea.BottomDockWidgetArea)
        self.detail_dock.setFeatures(QDockWidget.DockWidgetFeature.NoDockWidgetFeatures)
        self.addDockWidget(Qt.DockWidgetArea.BottomDockWidgetArea, self.detail_dock)
        self.detail_dock.setVisible(False)
        self.detail_panel.close_button.clicked.connect(self._close_detail)

    def _build_status_bar(self) -> None:
        self.status_label = QLabel()
        self.status_label.setObjectName("StatusText")
        self.statusBar().addWidget(self.status_label)
        # 轻量提示位（操作反馈；禁原生 alert/prompt/confirm）
        self.flash_label = QLabel()
        self.flash_label.setObjectName("StatusText")
        self.statusBar().addPermanentWidget(self.flash_label)
        self.statusBar().setSizeGripEnabled(False)

    def _build_shortcuts(self) -> None:
        """主要动作快捷键：Ctrl+I 导入 / Ctrl+Enter 生成工单 / Esc 收起详情。"""
        self.shortcut_import = QShortcut(QKeySequence("Ctrl+I"), self)
        self.shortcut_import.activated.connect(self.on_import_batch)
        self.shortcut_ticket = QShortcut(QKeySequence("Ctrl+Return"), self)
        self.shortcut_ticket.activated.connect(self.on_generate_tickets)
        self.shortcut_close_detail = QShortcut(QKeySequence("Escape"), self)
        self.shortcut_close_detail.activated.connect(self._close_detail)

    # ------------------------------------------------------------------ 状态

    def set_view_state(self, state: str) -> None:
        """切换中央区域的状态：data / empty / error / loading。"""
        pages = {VIEW_DATA: 0, VIEW_EMPTY: 1, VIEW_ERROR: 2, VIEW_LOADING: 3}
        if state not in pages:
            raise ValueError("未知的界面状态：{}".format(state))
        self._state = state
        self._stack.setCurrentIndex(pages[state])

        busy = state == VIEW_LOADING
        self.primary_action.setProperty("busy", "true" if busy else "false")
        self.primary_action.setEnabled((not busy) and self._confirmed_count > 0)
        self._restyle(self.primary_action)

        self._refresh_summary()
        self._refresh_pagination()
        self._refresh_status_text()

    @property
    def view_state(self) -> str:
        return self._state

    def _refresh_status_text(self) -> None:
        if self._controller is None:
            batch = self.batch_combo.currentText()
            phase = {
                VIEW_DATA: "状态 核验中",
                VIEW_EMPTY: "状态 未开始",
                VIEW_ERROR: "状态 导入失败",
                VIEW_LOADING: "状态 核验中",
            }[self._state]
            self.status_label.setText("批次 {} · {} · {}".format(batch, phase, _STATUS_SUFFIX))
            return
        if self._importing or self._state == VIEW_LOADING:
            phase = "状态 核验中（跑批进行中）"
            batch = self._batch_no or "（未导入）"
        elif self._batch_no:
            try:
                effective = self._controller.effective_state(self._batch_no)
            except DrcheckError:
                effective = ""
            if effective == HOLD_PENDING_EVIDENCE:
                state_text = "核验中 · 待补证据"
            elif effective:
                state_text = effective
            else:
                state_text = "未知"
            phase = "状态 {}".format(state_text)
            batch = self._batch_no
        else:
            phase = "状态 未开始"
            batch = "（未导入）"
        self.status_label.setText(
            "批次 {} · {} · {}".format(batch, phase, self._readiness_text())
        )

    def _readiness_text(self) -> str:
        """模型与凭据就绪情况（缺凭据不静默：状态条直接点名缺失变量）。"""
        model_ready = all(
            os.environ.get(name, "").strip()
            for name in ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL")
        )
        parts = ["模型 已连接" if model_ready else "模型未连接"]
        missing = self._controller.itsm_env_missing() if self._controller is not None else []
        if missing:
            parts.append("ITSM 凭据缺 {}".format("、".join(missing)))
        else:
            parts.append("ITSM 凭据 2 项就绪")
        return " · ".join(parts)

    def _refresh_summary(self) -> None:
        rows = self._model.rows
        counts = {}
        for row in rows:
            counts[row.verdict] = counts.get(row.verdict, 0) + 1
        evidence = sum(1 for row in rows if row.evidence_line and row.evidence_line != "—")
        confirmed = len(self._model.confirmed_ids)
        self.summary_bar.set_summary(
            "核查项 {} · 达标 {} · 不达标 {} · 待补证据 {} · 已确认 {} · 证据行 {} 条".format(
                len(rows),
                counts.get("达标", 0),
                counts.get("不达标", 0),
                counts.get("待补证据", 0),
                confirmed,
                evidence,
            )
        )

    def _refresh_pagination(self) -> None:
        self.page_label.setText(self._model.page_label())
        single = self._model.page_count <= 1
        self.prev_button.setEnabled((not single) and self._model.page > 0)
        self.next_button.setEnabled((not single) and self._model.page < self._model.page_count - 1)

    def _goto_page(self, page: int) -> None:
        self._model.set_page(page)
        self._refresh_pagination()

    @staticmethod
    def _restyle(widget) -> None:
        """动态属性（busy 等）改完后重刷样式。"""
        widget.style().unpolish(widget)
        widget.style().polish(widget)
        widget.update()

    def _flash(self, text: str) -> None:
        """轻量提示：状态条右侧驻留数秒后自动清除（不弹任何原生框）。"""
        self._flash_seq += 1
        seq = self._flash_seq
        self.flash_label.setText(text)
        QTimer.singleShot(_TOAST_MSECS, lambda: self._clear_flash(seq))

    def _clear_flash(self, seq: int) -> None:
        if seq == self._flash_seq:
            try:
                self.flash_label.setText("")
            except RuntimeError:
                pass  # 窗口已销毁（测试 teardown 路径）：定时回调自然失效，不报错

    def closeEvent(self, event) -> None:
        """关窗时让未触发的轻量提示定时回调自然失效（不碰已销毁控件）。"""
        self._flash_seq += 1
        super().closeEvent(event)

    # ------------------------------------------------------------ 对外接口

    @property
    def model(self) -> ConfirmedCheckItemTableModel:
        return self._model

    @property
    def table_view(self) -> QTableView:
        return self.table

    @property
    def batch_no(self) -> str:
        return self._batch_no

    def set_rows(self, rows) -> None:
        """换一批核查项（接线判定后由批次结果替换静态样例）。"""
        self._model.set_rows(rows)
        self._refresh_summary()
        self._refresh_pagination()

    def set_confirmed_count(self, count: int) -> None:
        """人工勾选确认的条数：决定主按钮是否可点。"""
        self._confirmed_count = max(0, int(count))
        self.primary_action.setEnabled(
            self._confirmed_count > 0 and self._state != VIEW_LOADING
        )
        self._restyle(self.primary_action)

    def _refresh_confirmed_count(self) -> None:
        ids = self._model.confirmed_ids
        if self._batch_no:
            row_ids = {row.check_item_id for row in self._model.rows if row.check_item_id}
            ids = ids & row_ids
        self.set_confirmed_count(len(ids))

    # ------------------------------------------------------------ 接线：批次

    def _wire_controller(self) -> None:
        """控制器接线：抽屉数据源 + 批次下拉（task 13 最小改动面）。"""
        self._refresh_batch_combo()

    def _refresh_batch_combo(self) -> None:
        if self._controller is None:
            return
        self._syncing_combo = True
        try:
            self.batch_combo.clear()
            if not self._batch_no:
                # 未装载批次时占位项居首且被选中：选「某批次」才发信号触发 open_batch
                # （若直接选中批次项，用户再选同一项不会重复触发，界面停在空态）。
                self.batch_combo.addItem("（未导入批次）", "")
            for record in self._controller.list_batches():
                self.batch_combo.addItem(record.batch_no, record.batch_no)
            for name in self._controller.list_inbox_batches():
                if self.batch_combo.findData(name) < 0:
                    self.batch_combo.addItem("{}（待导入）".format(name), "")
            if self._batch_no:
                idx = self.batch_combo.findData(self._batch_no)
                if idx >= 0:
                    self.batch_combo.setCurrentIndex(idx)
        finally:
            self._syncing_combo = False

    def _on_batch_combo(self, index: int) -> None:
        if self._syncing_combo or index < 0:
            return
        batch_no = str(self.batch_combo.itemData(index) or "")
        if not batch_no or batch_no == self._batch_no:
            return
        self.open_batch(batch_no)

    def open_batch(self, batch_no: str):
        """打开已落库批次（纯读取；不重新跑批）。"""
        if self._controller is None:
            self._flash("未接入批次服务：请从桌面入口启动（drcheck.app）")
            return None
        try:
            result = self._controller.open_batch(batch_no)
        except DrcheckError as exc:
            self._show_business_error(
                exc, action_text="重试", retry=lambda: self.open_batch(batch_no)
            )
            return None
        self._apply_batch_result(result, announce=False)
        self._flash("已打开批次 {}".format(batch_no))
        return result

    def on_import_batch(self) -> None:
        """导入演练批次：选投送目录 → 跑批 → 落库 → 行模型（Ctrl+I）。"""
        if self._controller is None:
            self._flash("未接入批次服务：请从桌面入口启动（drcheck.app）")
            return
        directory = QFileDialog.getExistingDirectory(
            self, "选择演练批次投送目录", str(self._controller.inbox_root)
        )
        if not directory:
            return
        self.load_directory(Path(directory))

    def load_directory(self, directory, batch_no: str = ""):
        """导入投送目录并跑批（快捷键 / 空态动作 / 测试共用的无对话框入口）。"""
        return self._run_with_loading(
            lambda: self._controller.import_batch(
                directory=directory, batch_no=batch_no, on_progress=self._on_batch_progress
            ),
            error_action="重试导入",
        )

    def _run_with_loading(self, fn, *, error_action: str = "重试"):
        """长任务统一编排：切加载态 → 执行 → 成功落数据态 / 失败落错态。"""
        if self._controller is None:
            self._flash("未接入批次服务：请从桌面入口启动（drcheck.app）")
            return None
        self._importing = True
        self._set_busy_controls(True)
        self.set_view_state(VIEW_LOADING)
        self.loading_panel.set_step("正在跑批…", "导入 → 判定 → 落库")
        QApplication.processEvents()
        try:
            result = fn()
        except DrcheckError as exc:
            self._importing = False
            self._set_busy_controls(False)
            self._show_business_error(
                exc,
                action_text=error_action,
                retry=lambda: self._run_with_loading(fn, error_action=error_action),
                secondary_text="重新选择投送目录",
                secondary_icon="folder-open",
                secondary_on_click=self.on_import_batch,
            )
            return None
        except Exception as exc:  # 未预期错误不静默：显式错态 + 处置建议
            self._importing = False
            self._set_busy_controls(False)
            self._show_business_error_text(
                "未预期错误：{}".format(exc),
                describe("E_FILE_UNPARSABLE"),
                action_text=error_action,
                retry=lambda: self._run_with_loading(fn, error_action=error_action),
            )
            return None
        self._importing = False
        self._set_busy_controls(False)
        self._apply_batch_result(result)
        return result

    def _on_batch_progress(self, step: str, detail: str, elapsed_ms: int) -> None:
        """跑批进度回调：加载态显示当前步骤与已用时（task 41 真实触发）。"""
        if self._state != VIEW_LOADING:
            self.set_view_state(VIEW_LOADING)
        self.loading_panel.set_step(
            "正在核验 {} · 已用 {}".format(step, format_elapsed(elapsed_ms)), detail
        )
        # 同步跑批不切线程：泵事件保持加载态画面响应（重入由 _importing 门禁挡住）
        QApplication.processEvents()

    def _set_busy_controls(self, busy: bool) -> None:
        for button in (
            self.import_button,
            self.start_button,
            self.rerun_button,
            self.batch_ops_button,
        ):
            button.setEnabled(not busy)

    def _apply_batch_result(self, result, *, announce: bool = True) -> None:
        """批次结果 → 界面：行模型 + 确认位 + 状态下拉 + 抽屉装载 + 状态条。"""
        self._batch_no = result.batch_no
        self._model.set_verdict_filter("")
        self._sync_filter_combo()
        self.set_rows(result.rows)
        confirmed = (
            set(self._controller.confirmed_ids(result.batch_no))
            if self._controller is not None
            else set()
        )
        self._model.set_confirmed_ids(confirmed)
        self._refresh_batch_combo()
        self.set_view_state(VIEW_DATA)
        self._refresh_confirmed_count()
        self._refresh_status_text()
        if self._store is not None:
            # 换批次先回全览视图，避免上一批次的核查项过滤残留在新批次上
            self.replay_drawer.set_view_mode(ReplayDrawer.VIEW_BATCH)
            self.replay_drawer.load_batch(result.batch_no)
        evidence_rows = sum(
            1 for row in result.rows if row.evidence_line and row.evidence_line != "—"
        )
        self.progress_caption.setText(
            "本批 {} 项 · 已用 {} · 证据行 {} 条".format(
                len(result.rows), format_elapsed(result.elapsed_ms), evidence_rows
            )
        )
        if announce:
            hold = " · 存在待补证据项，批次挂起「核验中 · 待补证据」" if result.on_hold else ""
            self._flash(
                "批次 {} 导入完成：核查项 {} 条{}".format(
                    result.batch_no, len(result.rows), hold
                )
            )

    def _on_rerun(self) -> None:
        if self._controller is None:
            self._flash("未接入批次服务：请从桌面入口启动（drcheck.app）")
            return
        if not self._batch_no:
            self._flash("请先导入或打开一个演练批次")
            return
        batch_no = self._batch_no
        self._run_with_loading(
            lambda: self._controller.rerun_batch(
                batch_no, on_progress=self._on_batch_progress
            ),
            error_action="重试",
        )

    # ------------------------------------------------------------ 接线：勾选

    def _on_table_clicked(self, index) -> None:
        """行点击：勾选列切换确认位；其余列展开详情 + 抽屉按核查项过滤。"""
        if not index.isValid():
            return
        if index.column() == ConfirmedCheckItemTableModel.COL_CONFIRM:
            self._model.toggle_check(index.row())
            return
        rows = self._model.page_rows()
        if not (0 <= index.row() < len(rows)):
            return
        check_row = rows[index.row()]
        self._show_detail(check_row)
        if check_row.check_item_id and self._batch_no:
            self.replay_drawer.set_view_mode(
                ReplayDrawer.VIEW_CHECK, check_row.check_item_id
            )

    def _on_check_toggled(self, check_item_id: str, checked: bool) -> None:
        """勾选确认落库（set_check_confirmed）+ 主按钮刷新 + 轻量提示。"""
        if self._controller is not None and self._batch_no:
            try:
                self._controller.confirm_check(self._batch_no, check_item_id, checked)
            except DrcheckError as exc:
                self._show_business_error(
                    exc,
                    action_text="重试",
                    retry=lambda: self._on_check_toggled(check_item_id, checked),
                )
                return
        self._refresh_confirmed_count()
        self._flash(
            "核查项 {} {}".format(check_item_id, "已确认" if checked else "已取消确认")
        )

    # ------------------------------------------------------------ 接线：详情

    def _show_detail(self, check_row) -> None:
        detail = None
        lookup_text = ""
        if self._store is not None and self._batch_no and check_row.check_item_id:
            try:
                detail = self._store.get_check_detail(check_row.check_item_id, self._batch_no)
            except DrcheckError:
                detail = None
            if detail is not None:
                evidence = [
                    str(row.evidence_line)
                    for row in (detail.evidence or [])
                    if str(row.evidence_line or "").strip()
                ]
                if evidence and self._controller is not None:
                    lookup = self._controller.lookup_evidence_line(
                        self._batch_no, evidence[0]
                    )
                    if lookup is not None:
                        if lookup.found:
                            lookup_text = "回指原始行（{} 第 {} 行）：{}".format(
                                lookup.file or "—",
                                lookup.row_no,
                                lookup.row,
                            )
                        else:
                            lookup_text = "回指未命中：{}".format(
                                lookup.detail or "来源行不可取"
                            )
        self.detail_panel.show_check(check_row, detail=detail, lookup_text=lookup_text)
        self._detail_wanted = True
        self._refresh_detail_visibility()

    def _close_detail(self) -> None:
        self._detail_wanted = False
        self._refresh_detail_visibility()

    def _refresh_detail_visibility(self) -> None:
        self.detail_dock.setVisible(self._detail_wanted and self.width() >= 768)

    # ------------------------------------------------------------ 接线：筛选

    def _on_filter_changed(self, index: int) -> None:
        if self._syncing_filter or index < 0:
            return
        verdict = str(self.filter_combo.itemData(index) or "")
        self._model.set_verdict_filter(verdict)
        self._refresh_pagination()

    def _sync_filter_combo(self) -> None:
        self._syncing_filter = True
        try:
            idx = self.filter_combo.findData(self._model.verdict_filter)
            if idx >= 0:
                self.filter_combo.setCurrentIndex(idx)
        finally:
            self._syncing_filter = False

    # ------------------------------------------------------------ 接线：写回

    def on_generate_tickets(self) -> None:
        """唯一主按钮：确认并生成整改工单（勾选后才可点；缺凭据走错态）。"""
        if self._controller is None or not self._batch_no:
            self._flash("请先导入演练批次")
            return
        if self._state == VIEW_LOADING:
            return
        ids = sorted(self._model.confirmed_ids)
        if not ids:
            self._flash("请先人工逐条勾选确认核查项，再生成整改工单")
            return
        try:
            result = self._controller.generate_tickets(self._batch_no, ids)
        except DrcheckError as exc:
            self._last_failures = []
            self._show_writeback_error(exc)
            return
        self._last_failures = list(result.failures)
        tickets = result.tickets
        if tickets:
            shown = "、".join(outcome.ticket_id for outcome in tickets[:3])
            if len(tickets) > 3:
                shown += "…"
            self._flash("已生成 {} 张整改工单：{}".format(len(tickets), shown))
            tray = getattr(self, "_tray", None)
            if tray is not None:
                for outcome in tickets:
                    if outcome.ticket_id:
                        tray.remind_receipt(
                            self._batch_no, outcome.check_item_id, outcome.ticket_id
                        )
        if result.failures:
            first = result.failures[0]
            ui = first.to_ui_status()
            self._show_business_error_text(
                ui["message"],
                ui.get("detail") or describe(first.error_code),
                action_text="重试",
                retry=self.on_generate_tickets,
                secondary_text="导出失败清单",
                secondary_icon="file-down",
                secondary_on_click=self._export_failure_list_dialog,
            )
        elif result.pending_resubmit:
            self._flash(
                "幂等键保留 pending：重投需探活回调，请人工核对 ITSM 侧后再提交"
            )

    def _show_writeback_error(self, exc: DrcheckError) -> None:
        """写回错误分流：模型类错误走降级口径，其余走通用错误态。"""
        if exc.code in MODEL_ERROR_CODES and self._controller is not None:
            status = self._controller.degradation_status(exc, batch_no=self._batch_no)
            self._show_business_error_text(
                "{}：{}".format(status.get("title", exc.title), exc),
                status["retry_hint"],
                action_text="重试",
                retry=self.on_generate_tickets,
                secondary_text="导出结论报告转人工",
                secondary_icon="file-down",
                secondary_on_click=self._export_report_dialog,
            )
            return
        self._show_business_error(
            exc,
            action_text="重试",
            retry=self.on_generate_tickets,
            secondary_text="导出失败清单",
            secondary_icon="file-down",
            secondary_on_click=self._export_failure_list_dialog,
        )

    def _show_business_error(
        self,
        exc: DrcheckError,
        *,
        action_text: str = "重试",
        retry=None,
        secondary_text: str = "",
        secondary_icon: str = "file-down",
        secondary_on_click=None,
    ) -> None:
        body = str(exc)
        message_part = body.split("] ", 1)[1] if body.startswith("[") and "] " in body else body
        self._show_business_error_text(
            "{}：{}".format(exc.title, message_part),
            exc.detail or describe(exc.code),
            action_text=action_text,
            retry=retry,
            secondary_text=secondary_text,
            secondary_icon=secondary_icon,
            secondary_on_click=secondary_on_click,
        )

    def _show_business_error_text(
        self,
        message: str,
        hint: str,
        *,
        action_text: str = "重试",
        retry=None,
        secondary_text: str = "",
        secondary_icon: str = "file-down",
        secondary_on_click=None,
    ) -> None:
        self.error_state.set_error(message, hint)
        self.error_state.set_action(action_text, retry)
        self.error_state.set_secondary_action(
            secondary_text, secondary_on_click, secondary_icon
        )
        self.set_view_state(VIEW_ERROR)

    # ------------------------------------------------------------ 接线：导出

    def on_export_report(self) -> None:
        if self._controller is None or not self._batch_no:
            self._flash("请先导入演练批次")
            return
        self._export_report_dialog()

    def _export_report_dialog(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self,
            "导出结论报告",
            "结论报告-{}.xlsx".format(self._batch_no or "未命名批次"),
            "Excel (*.xlsx);;CSV (*.csv)",
        )
        if path:
            self.export_report_to(path)

    def export_report_to(self, path) -> bool:
        """导出《灾备切换演练结论》（固定六节）；成功 / 失败都有即时反馈。"""
        if self._controller is None or not self._batch_no:
            self._flash("请先导入演练批次")
            return False
        try:
            out = self._controller.export_report(self._batch_no, path)
        except DrcheckError as exc:
            self._show_business_error(
                exc, action_text="重试导出", retry=lambda: self.export_report_to(path)
            )
            return False
        except OSError as exc:
            self._show_business_error_text(
                "结论报告导出失败：{}".format(exc),
                describe("E_FILE_MISSING"),
                action_text="",
            )
            return False
        self._flash("结论报告已导出：{}".format(out.name))
        return True

    def _export_failure_list_dialog(self) -> None:
        if self._controller is None or not self._batch_no:
            return
        path, _ = QFileDialog.getSaveFileName(
            self,
            "导出写回失败清单",
            "写回失败清单-{}.csv".format(self._batch_no),
            "CSV (*.csv)",
        )
        if path:
            self._export_failure_list_to(path)

    def _export_failure_list_to(self, path) -> bool:
        try:
            out = self._controller.export_failures(self._last_failures, path)
        except (DrcheckError, OSError) as exc:
            self._show_business_error_text(
                "失败清单导出失败：{}".format(exc),
                describe("E_FILE_MISSING"),
                action_text="",
            )
            return False
        self._flash("写回失败清单已导出：{}".format(out.name))
        return True

    # ------------------------------------------------------------ 破坏性操作

    def _confirm(
        self, title: str, consequence: str, *, confirm_text: str = "确认", danger: bool = True
    ) -> bool:
        """破坏性操作二次确认：注入点优先，缺省主题化 QDialog（非原生弹窗）。"""
        if self.confirm_handler is not None:
            return bool(
                self.confirm_handler(
                    title=title, consequence=consequence, confirm_text=confirm_text, danger=danger
                )
            )
        dialog = ConfirmDialog(
            title, consequence, confirm_text=confirm_text, danger=danger, parent=self
        )
        return dialog.exec() == QDialog.DialogCode.Accepted

    def on_clear_batch(self) -> None:
        """清空批次（窗口显示级；本地状态库记录保留）。"""
        if self._controller is None:
            self._flash("未接入批次服务：请从桌面入口启动（drcheck.app）")
            return
        if not self._batch_no and self._state == VIEW_EMPTY:
            self._flash("当前没有可清空的批次")
            return
        ok = self._confirm(
            "清空批次",
            "将清空当前窗口显示的批次内容并回到空态。本地状态库中的批次记录、结论、"
            "勾选确认位与写回回执保留；如需彻底删除本地数据，请使用「删除本地批次」。",
            confirm_text="清空",
            danger=False,
        )
        if not ok:
            self._flash("已取消清空批次")
            return
        self._reset_loaded_batch()
        self._flash("已清空当前批次显示（本地状态库记录保留）")

    def on_delete_batch(self) -> None:
        """删除本地批次（状态库记录不可恢复；二次确认）。"""
        if self._controller is None or not self._batch_no:
            self._flash("请先导入或打开一个演练批次")
            return
        batch_no = self._batch_no
        ok = self._confirm(
            "删除本地批次",
            "将从本地状态库删除批次 {} 的全部记录（核查项 / 实测值 / 证据 / 步骤账 / "
            "写回回执 / 幂等键），且不可恢复；投送目录材料保留。如需留档，请先取消"
            "并导出结论报告。".format(batch_no),
            confirm_text="删除",
            danger=True,
        )
        if not ok:
            self._flash("已取消删除本地批次")
            return
        try:
            self._controller.delete_batch(batch_no)
        except DrcheckError as exc:
            self._show_business_error(
                exc, action_text="重试", retry=lambda: self.on_delete_batch()
            )
            return
        self._reset_loaded_batch()
        self._flash("已删除本地批次 {}".format(batch_no))

    def _reset_loaded_batch(self) -> None:
        self._batch_no = ""
        self.set_rows([])
        self._model.set_confirmed_ids(set())
        self.set_confirmed_count(0)
        self._detail_wanted = False
        self._refresh_detail_visibility()
        self._refresh_batch_combo()
        self.set_view_state(VIEW_EMPTY)
        self._refresh_status_text()

    def _on_rejudge_menu(self) -> None:
        if self._controller is None or not self._batch_no:
            self._flash("请先导入或打开一个演练批次")
            return
        dialog = _RejudgeDialog(
            self,
            filtered_count=len(self._model.visible_rows()),
            checked_count=len(self._model.confirmed_ids),
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            self._flash("已取消批量改判")
            return
        self.on_rejudge(dialog.scope(), dialog.verdict())

    def on_rejudge(self, scope: str = "checked", verdict: str = "") -> bool:
        """批量改判（破坏性）：覆盖范围内核查项结论并落审计；必须二次确认。"""
        if self._controller is None or not self._batch_no:
            self._flash("请先导入或打开一个演练批次")
            return False
        if verdict not in ALL_VERDICTS:
            self._flash("请选择目标结论（六类之一）")
            return False
        ids = self._rejudge_ids(scope)
        if not ids:
            self._flash("当前范围没有可改判的核查项")
            return False
        ok = self._confirm(
            "批量改判",
            "将把 {} 个核查项的结论覆盖为「{}」并落审计留痕（人工改判步骤账）。"
            "勾选确认位保留；已写回工单的条目在 ITSM 侧会因幂等键冲突拒绝重投。"
            "批次有效状态按新结论重新派生。".format(len(ids), verdict),
            confirm_text="改判",
            danger=True,
        )
        if not ok:
            self._flash("已取消批量改判")
            return False
        try:
            rows = self._controller.rejudge(self._batch_no, ids, verdict)
        except DrcheckError as exc:
            self._show_business_error(
                exc, action_text="重试", retry=lambda: self.on_rejudge(scope, verdict)
            )
            return False
        self.set_rows(rows)
        self._refresh_confirmed_count()
        self._refresh_status_text()
        if self._store is not None:
            self.replay_drawer.load_batch(self._batch_no)
        self._flash("批量改判完成：{} 项 → {}".format(len(ids), verdict))
        return True

    def _rejudge_ids(self, scope: str) -> list:
        if scope == "checked":
            return sorted(self._model.confirmed_ids)
        return [row.check_item_id for row in self._model.visible_rows() if row.check_item_id]

    # ------------------------------------------------------------ 响应式

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._apply_responsive_layout()

    def _apply_responsive_layout(self) -> None:
        """响应式两档 + 窄屏（task 41）：1440 / 1024 不塌；768 退化单列；390 不塌。

        策略：证据列是低优先列，1200 以下隐藏（1440 全列、1024 隐证据列都不塌）；
        抽屉可折叠，1024 以下强制收起（768 / 390 单列退化），以上恢复用户意图；
        768 以下收起顶栏次级文案，640 以下收起开始 / 重跑 / 批次操作按钮；
        摘要条按可用宽度省略。
        """
        width = self.width()
        self.table.setColumnHidden(
            ConfirmedCheckItemTableModel.COL_EVIDENCE, width < 1200
        )
        drawer_visible = self._drawer_wanted and width >= 1024
        if self.replay_drawer.isVisible() != drawer_visible:
            self.replay_drawer.setVisible(drawer_visible)
        self.progress_caption.setVisible(width >= 768)
        self.batch_caption.setVisible(width >= 768)
        self.filter_caption.setVisible(width >= 768)
        for button in (self.start_button, self.rerun_button, self.batch_ops_button):
            button.setVisible(width >= 640)
        self.summary_bar.adapt_to_width(width)
        self._refresh_detail_visibility()

    def _on_drawer_toggle(self, checked: bool) -> None:
        self._drawer_wanted = checked
        self._apply_responsive_layout()

    # ------------------------------------------------------------ 托盘接线

    def attach_tray(self, tray) -> None:
        """挂托盘控制器（task 40，最小接线改动）。

        只做两件事：状态条右侧挂一个提醒计数标签、把控制器的
        ``reminders_changed`` 信号接到刷新上。版式 / 七态 / 主按钮逻辑不动；
        「关闭窗口不退出」由 app 层 ``setQuitOnLastWindowClosed(False)``
        与托盘「退出」保证（见 drcheck/app.py）。
        """
        self._tray = tray
        self.tray_status_label = QLabel()
        self.tray_status_label.setObjectName("StatusText")
        self.statusBar().addPermanentWidget(self.tray_status_label)
        tray.reminders_changed.connect(self._refresh_tray_status)
        self._refresh_tray_status()

    def _refresh_tray_status(self, text: str = "") -> None:
        """状态条提醒计数（task 41 消费同一口径；无提醒时给常驻文案）。"""
        tray = getattr(self, "_tray", None)
        if tray is not None and not text:
            text = tray.status_text()
        self.tray_status_label.setText(text or "托盘常驻 · 暂无提醒")
