# -*- coding: utf-8 -*-
"""右侧步骤回放抽屉（task 39 填实）。

抽屉回答的是演练负责人被追问时的那个问题：**这条结论怎么来的**——
这一步查了什么、用什么参数、返回第一行什么、耗时多久、谁点的、证据行在哪。

数据与纪律（docs/DESIGN.md §5、§8；spec §5 安全审计）：

* **只读步骤账，回放不重新执行任何查询**：数据经注入的 :class:`StepSource`
  一次性读入内存缓存（:meth:`ReplayDrawer.load_batch`），此后视图切换 /
  选步 / 复制全部是内存读取，步骤账里的 SQL 原文**永不被重新执行**
  （测试以计数替身连接断言回放期间数据库出站调用为 0）；
* SQL 原文 / 入参 / 结果首行 / 证据行走等宽字体栈（``font.mono-stack``，
  数字等宽即 tabular-nums 的等价实现），只读但可全选复制；
* 复制按钮**只复制当前步骤**的 SQL 原文与入参；
* 两种视图可切：**按核查项过滤** 与 **按批次全览**；无记录时给空态文案
  （指出该核查项尚未取数），文案口径按 docs/DESIGN.md §8「给下一步动作」；
* 七态：默认 / 悬停 / 按下 / 焦点可见 / 禁用由 theme.qss 与控件焦点策略承担，
  抽屉内部提供 加载 / 空 / 错 三态切换（:attr:`ReplayDrawer.view_state`）。

数据注入口径：测试用 :class:`LedgerStepSource`（内存步骤列表，不依赖真库）；
产品接线（task 13）用 :class:`StoreStepSource`（本地状态库 step_ledger 表，
只走 Store 公共只读接口，不持有也不触达任何院内库连接）。
"""

from __future__ import annotations

import json

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QDockWidget,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ..exec.step_ledger import LedgerStep
from . import icons, theme

# ---------------------------------------------------------------------------
# 视图与状态常量
# ---------------------------------------------------------------------------

#: 按批次全览：列出批次内全部步骤（按步骤序号升序）。
VIEW_BATCH = "batch"
#: 按核查项过滤：只看选中核查项的步骤。
VIEW_CHECK = "check"

#: 内容页（步骤列表 + 当前步骤详情 + 复制按钮）。
STATE_BODY = "body"
#: 空态：未装载 / 批次无步骤账 / 该核查项尚未取数。
STATE_EMPTY = "empty"
#: 加载态：读取步骤账中。
STATE_LOADING = "loading"
#: 错态：步骤账读取失败（写清错在哪、怎么改）。
STATE_ERROR = "error"

# 空态三种文案变体（口径见 docs/DESIGN.md §8）
EMPTY_NO_SOURCE = "no_source"
EMPTY_BATCH = "batch"
EMPTY_CHECK = "check_item"

_STACK_INDEX = {STATE_BODY: 0, STATE_EMPTY: 1, STATE_LOADING: 2, STATE_ERROR: 3}


# ---------------------------------------------------------------------------
# 展示格式化（等宽视图与复制共用同一口径）
# ---------------------------------------------------------------------------


def format_elapsed(elapsed_ms: float) -> str:
    """耗时格式化：秒级给一位小数（8.4s），毫秒级给整数（123ms）。"""
    ms = float(elapsed_ms or 0.0)
    if ms >= 1000.0:
        return "{:.1f}s".format(ms / 1000.0)
    return "{:.0f}ms".format(ms)


def format_params(params: dict) -> str:
    """入参格式化：``参数名 = 值`` 逐行；空入参给空串（调用方决定占位文案）。"""
    if not params:
        return ""
    return "\n".join("{} = {}".format(key, value) for key, value in params.items())


def format_first_row(first_row: object) -> str:
    """结果首行格式化：dict / list 走 JSON（不转义中文），None 给「无结果」。"""
    if first_row is None:
        return "（无结果）"
    if isinstance(first_row, (dict, list)):
        return json.dumps(first_row, ensure_ascii=False, default=str)
    return str(first_row)


def format_evidence(evidence_lines: list) -> str:
    """证据行格式化：逐行 ``system.env.table.column@行号``。"""
    lines = [str(line) for line in (evidence_lines or []) if str(line).strip()]
    return "\n".join(lines) if lines else "（无证据行）"


def build_copy_text(step: LedgerStep) -> str:
    """复制文本口径：**只含当前步骤**的 SQL 原文与入参（task 39）。

    不带步骤头注释，保证复制结果可直接粘进 SQL 客户端复跑核对；
    无入参时只给 SQL 原文。
    """
    lines = [str(step.sql_text).rstrip()]
    params_text = format_params(step.params or {})
    if params_text:
        lines.append("")
        lines.append("-- 入参")
        lines.extend(params_text.splitlines())
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 步骤账读取口（可注入）
# ---------------------------------------------------------------------------


def _record_to_ledger_step(row) -> LedgerStep:
    """库内 step_ledger 行 → :class:`LedgerStep`（纯读取转换）。

    字段口径与 ``state/replay.py`` 的 ``_row_to_ledger_step`` 一致：
    params / result_first_row 按 JSON 解析，解析失败不臆造（空入参 / 原文照给）；
    evidence_line 按 ``;`` 拆回列表。
    """
    try:
        params = json.loads(row.params or "{}")
    except (ValueError, TypeError):
        params = {}
    if not isinstance(params, dict):
        params = {}
    raw_first_row = row.result_first_row
    try:
        first_row = json.loads(raw_first_row) if raw_first_row else None
    except (ValueError, TypeError):
        first_row = raw_first_row
    evidence = str(row.evidence_line or "")
    return LedgerStep(
        step_no=int(row.seq),
        check_item_id=str(row.check_item_id),
        sql_text=str(row.sql_text or ""),
        params={str(k): str(v) for k, v in params.items()},
        first_row=first_row,
        elapsed_ms=float(row.latency_ms or 0.0),
        operator=str(row.operator or ""),
        evidence_lines=[line for line in evidence.split(";") if line],
        recorded_at=str(row.at or ""),
    )


class StepSource:
    """步骤账读取接口（可注入）：``list_steps(batch_no, check_item_id="")``。

    实现方只负责**读**步骤账；抽屉不向实现方传入任何院内库连接，
    从接口上保证「回放不重新执行任何查询」。
    """

    def list_steps(self, batch_no: str, check_item_id: str = "") -> list:
        raise NotImplementedError


class LedgerStepSource(StepSource):
    """内存步骤账源：包装 ``exec.StepLedger``（或带 ``replay()`` / ``steps`` 的替身）。

    测试用例的主入口：内存步骤列表，不强制依赖真库。
    """

    def __init__(self, ledger) -> None:
        self._ledger = ledger

    def list_steps(self, batch_no: str, check_item_id: str = "") -> list:
        replay = getattr(self._ledger, "replay", None)
        if callable(replay):
            steps = list(replay())
        else:
            steps = list(getattr(self._ledger, "steps", []))
        if check_item_id:
            steps = [s for s in steps if s.check_item_id == check_item_id]
        return sorted(steps, key=lambda s: s.step_no)


class StoreStepSource(StepSource):
    """本地状态库源：只读 ``step_ledger`` 表，且只走 Store 的公共只读接口。

    * 按核查项过滤 → ``store.list_steps(batch_no, check_item_id)``；
    * 批次全览 → 逐核查项 ``list_steps`` 后按步骤序号合并（Store 无批次全量
      步骤的公共接口，本源不自拼 SQL、不触私有属性）；
    * **永不执行 ``sql_text``**：本源不持有也不接收任何院内库连接。
    """

    def __init__(self, store) -> None:
        self._store = store

    def list_steps(self, batch_no: str, check_item_id: str = "") -> list:
        if check_item_id:
            rows = list(self._store.list_steps(batch_no, check_item_id))
        else:
            rows = []
            for item in self._store.list_check_items(batch_no):
                rows.extend(self._store.list_steps(batch_no, item.check_item_id))
        steps = [_record_to_ledger_step(row) for row in rows]
        steps.sort(key=lambda s: s.step_no)
        return steps


# ---------------------------------------------------------------------------
# 抽屉本体
# ---------------------------------------------------------------------------


class ReplayDrawer(QDockWidget):
    """步骤回放抽屉：步骤账展示 / 视图切换 / 当前步骤复制 / 加载空错三态。"""

    #: 视图模式（模块常量同名暴露为类属性，方便外部接线引用）。
    VIEW_BATCH = VIEW_BATCH
    VIEW_CHECK = VIEW_CHECK

    def __init__(self, parent=None, source: StepSource | None = None) -> None:
        super().__init__("步骤回放", parent)
        self.setObjectName("ReplayDrawer")
        self.setAllowedAreas(Qt.DockWidgetArea.RightDockWidgetArea)
        self.setFeatures(
            QDockWidget.DockWidgetFeature.DockWidgetMovable
            | QDockWidget.DockWidgetFeature.DockWidgetFloatable
        )
        self.setMinimumWidth(theme.size_px("drawer-w"))

        self._source = source
        self._batch_no = ""
        self._steps: list = []
        self._filtered: list = []
        self._current: LedgerStep | None = None
        self._view_mode = VIEW_BATCH
        self._check_item_id = ""
        self._last_load: str = ""
        self._syncing = False
        #: 最近一次复制的文本（测试断言用；真实剪贴板在离屏环境同样可写）
        self.last_copied_text = ""

        self._build_body()
        self.set_view_mode(VIEW_BATCH)

    # ------------------------------------------------------------------ 版式

    def _build_body(self) -> None:
        body = QWidget()
        layout = QVBoxLayout(body)
        pad = theme.space_px("3")
        layout.setContentsMargins(pad, pad, pad, pad)
        layout.setSpacing(theme.space_px("2"))

        # -- 视图切换：常显（空态 / 错态下也能切回全览，不给死路） --
        view_row = QHBoxLayout()
        view_row.setSpacing(theme.space_px("2"))
        view_label = QLabel("视图")
        view_label.setObjectName("Caption")
        self.view_combo = QComboBox()
        self.view_combo.addItem("按批次全览", VIEW_BATCH)
        self.view_combo.addItem("按核查项过滤", VIEW_CHECK)
        self.view_combo.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.view_combo.currentIndexChanged.connect(self._on_view_combo)
        view_row.addWidget(view_label)
        view_row.addWidget(self.view_combo, 1)
        layout.addLayout(view_row)

        item_row = QHBoxLayout()
        item_row.setSpacing(theme.space_px("2"))
        item_label = QLabel("核查项")
        item_label.setObjectName("Caption")
        self.item_combo = QComboBox()
        self.item_combo.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.item_combo.setEnabled(False)  # 全览不区分核查项：禁用态（七态之一）
        self.item_combo.currentIndexChanged.connect(self._on_item_combo)
        item_row.addWidget(item_label)
        item_row.addWidget(self.item_combo, 1)
        layout.addLayout(item_row)

        self._stack = QStackedWidget()
        self._stack.addWidget(self._build_content_page())
        self._stack.addWidget(self._build_empty_page())
        self._stack.addWidget(self._build_loading_page())
        self._stack.addWidget(self._build_error_page())
        layout.addWidget(self._stack, 1)

        self.setWidget(body)

    def _build_content_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(theme.space_px("2"))

        # 步骤列表：导航列表走主题基线字体（QSS 装配）；序号 / 核查项 / 耗时
        # 的等宽要求落在下方四块详情视图（SQL / 入参 / 结果首行 / 证据行）。
        self.step_list = QListWidget()
        self.step_list.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.step_list.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.step_list.currentRowChanged.connect(self._on_row_changed)
        layout.addWidget(self.step_list, 1)

        # 当前步骤详情：元信息 + 四块等宽只读视图 + 复制按钮
        self.detail_group = QWidget()
        detail = QVBoxLayout(self.detail_group)
        detail.setContentsMargins(0, 0, 0, 0)
        detail.setSpacing(theme.space_px("1"))

        self.meta_label = QLabel()
        self.meta_label.setObjectName("Caption")
        self.meta_label.setWordWrap(True)
        detail.addWidget(self.meta_label)

        icon_row = QHBoxLayout()
        icon_row.setSpacing(theme.space_px("1"))
        icon_edge = theme.size_px("icon-sm")
        self.elapsed_badge = QLabel()
        self.elapsed_badge.setPixmap(
            icons.icon("clock", "text-secondary", icon_edge).pixmap(icon_edge, icon_edge)
        )
        self.elapsed_label = QLabel()
        self.elapsed_label.setObjectName("Caption")
        self.operator_badge = QLabel()
        self.operator_badge.setPixmap(
            icons.icon("user", "text-secondary", icon_edge).pixmap(icon_edge, icon_edge)
        )
        self.operator_label = QLabel()
        self.operator_label.setObjectName("Caption")
        icon_row.addWidget(self.elapsed_badge)
        icon_row.addWidget(self.elapsed_label)
        icon_row.addSpacing(theme.space_px("2"))
        icon_row.addWidget(self.operator_badge)
        icon_row.addWidget(self.operator_label)
        icon_row.addStretch(1)
        detail.addLayout(icon_row)

        self.code_view = self._add_mono_view(detail, "SQL 原文", stretch=1)
        self.code_view.setMinimumHeight(theme.size_px("row-h") * 3)
        self.params_view = self._add_mono_view(detail, "入参")
        self.result_view = self._add_mono_view(detail, "结果首行")
        self.evidence_view = self._add_mono_view(detail, "证据行")

        self.copy_button = QPushButton("复制 SQL 与入参")
        self.copy_button.setIcon(icons.icon("copy", "text-secondary"))
        self.copy_button.setEnabled(False)  # 无选中步骤时禁用（七态之一）
        self.copy_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.copy_button.setToolTip("只复制当前步骤的 SQL 原文与入参")
        self.copy_button.clicked.connect(self.copy_current)
        detail.addWidget(self.copy_button)

        # 详情组按内容自然 sizing（stretch 0）：抽屉的主角是「这条结论怎么来的」
        # 的四块留痕；剩余空间全部给步骤列表（stretch 1），窄高窗口下列表先压缩。
        layout.addWidget(self.detail_group, 0)
        self.detail_group.setVisible(False)
        return page

    def _add_mono_view(self, layout: QVBoxLayout, caption_text: str, stretch: int = 0) -> QPlainTextEdit:
        """一块等宽只读视图（SQL / 入参 / 结果首行 / 证据行共用）。"""
        caption = QLabel(caption_text)
        caption.setObjectName("Caption")
        layout.addWidget(caption)
        view = QPlainTextEdit()
        view.setObjectName("CodeView")
        view.setReadOnly(True)
        view.setFont(theme.mono_font(view.font()))
        view.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.TextSelectableByKeyboard
        )
        if stretch:
            layout.addWidget(view, stretch)
        else:
            # 次级留痕视图（入参 / 结果首行 / 证据行）限高两行，超出滚动；
            # SQL 原文不限高（详情组的主角）。
            view.setMaximumHeight(theme.size_px("row-h") * 2)
            layout.addWidget(view)
        return view

    def _build_empty_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(theme.space_px("2"))

        icon_edge = theme.size_px("icon-lg")
        badge = QLabel()
        badge.setPixmap(
            icons.icon("file-search", "muted-status", icon_edge).pixmap(icon_edge, icon_edge)
        )
        layout.addWidget(badge)

        self.empty_title = QLabel()
        self.empty_title.setObjectName("SectionTitle")
        self.empty_hint = QLabel()
        self.empty_hint.setObjectName("EmptyState")
        self.empty_hint.setWordWrap(True)
        layout.addWidget(self.empty_title)
        layout.addWidget(self.empty_hint)

        # 空态给下一步动作：核查项无记录时可一键回到批次全览
        self.empty_action = QPushButton()
        self.empty_action.setIcon(icons.icon("refresh-cw", "text-secondary"))
        self.empty_action.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.empty_action.setVisible(False)
        self.empty_action.clicked.connect(lambda: self.set_view_mode(VIEW_BATCH))
        layout.addWidget(self.empty_action, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addStretch(1)
        return page

    def _build_loading_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(theme.space_px("2"))

        icon_edge = theme.size_px("icon-lg")
        badge = QLabel()
        badge.setPixmap(
            icons.icon("loader-circle", "info", icon_edge).pixmap(icon_edge, icon_edge)
        )
        layout.addStretch(1)
        layout.addWidget(badge)

        self.loading_title = QLabel("正在读取步骤账…")
        self.loading_title.setObjectName("SectionTitle")
        layout.addWidget(self.loading_title)

        self.loading_detail = QLabel("")
        self.loading_detail.setObjectName("Caption")
        self.loading_detail.setWordWrap(True)
        layout.addWidget(self.loading_detail)

        self.loading_progress = QProgressBar()
        self.loading_progress.setRange(0, 0)  # 忙碌态：不确定进度
        self.loading_progress.setProperty("busy", "true")
        self.loading_progress.setTextVisible(False)
        layout.addWidget(self.loading_progress)
        layout.addStretch(1)
        return page

    def _build_error_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(theme.space_px("2"))

        icon_edge = theme.size_px("icon-lg")
        badge = QLabel()
        badge.setPixmap(
            icons.icon("triangle-alert", "danger", icon_edge).pixmap(icon_edge, icon_edge)
        )
        layout.addStretch(1)
        layout.addWidget(badge)

        self.error_message = QLabel()
        self.error_message.setObjectName("ErrorState")
        self.error_message.setWordWrap(True)
        layout.addWidget(self.error_message)

        self.error_hint = QLabel()
        self.error_hint.setObjectName("Caption")
        self.error_hint.setWordWrap(True)
        layout.addWidget(self.error_hint)

        self.retry_button = QPushButton("重试")
        self.retry_button.setIcon(icons.icon("refresh-cw", "danger"))
        self.retry_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.retry_button.clicked.connect(self._retry)
        layout.addWidget(self.retry_button, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addStretch(1)
        return page

    # ------------------------------------------------------------------ 数据

    @property
    def view_state(self) -> str:
        """当前抽屉状态：body / empty / loading / error（测试与 task 41 消费）。"""
        return (STATE_BODY, STATE_EMPTY, STATE_LOADING, STATE_ERROR)[self._stack.currentIndex()]

    def set_source(self, source: StepSource | None) -> None:
        """换步骤账读取口（接线判定后由批次数据源替换）。"""
        self._source = source

    def load_batch(self, batch_no: str) -> bool:
        """把批次步骤账一次性读入内存（**唯一回源动作**）。

        成功后进入内容页并自动选中第一步；失败进入错态（写清错在哪、怎么改）。
        此后的视图切换 / 选步 / 复制都不再回源——回放零出站由此保证。
        """
        if self._source is None:
            self._show_empty(EMPTY_NO_SOURCE)
            return False
        self._last_load = batch_no
        self.set_loading(True)
        try:
            steps = self._source.list_steps(batch_no)
        except Exception as exc:  # 读取失败不静默：进错态给处置建议
            self.error_message.setText("步骤账读取失败：{}".format(exc))
            self.error_hint.setText(
                "确认本地状态库未被其他进程占用后点「重试」；"
                "回放只读步骤账，不会重新执行任何查询。"
            )
            self._stack.setCurrentIndex(_STACK_INDEX[STATE_ERROR])
            return False
        self._batch_no = batch_no
        self._steps = sorted(steps, key=lambda s: s.step_no)
        self._refresh_item_combo()
        self.set_loading(False)
        return True

    def _retry(self) -> None:
        """错态重试：按上一次装载的批次号重读。"""
        if self._last_load:
            self.load_batch(self._last_load)
        else:
            self._show_empty(EMPTY_NO_SOURCE)

    def set_loading(self, busy: bool) -> None:
        """加载态切换：忙碌给进度条 + 当前动作；结束按缓存回内容页或空态。"""
        if busy:
            scope = "批次 {}".format(self._batch_no) if self._batch_no else "只读步骤账"
            self.loading_detail.setText("{}：不会重新执行任何查询".format(scope))
            self._stack.setCurrentIndex(_STACK_INDEX[STATE_LOADING])
        else:
            self._apply_filter()

    def show_error(self, message: str, hint: str = "") -> None:
        """错态：写清错在哪、怎么改（docs/DESIGN.md §8）。"""
        self.error_message.setText(message)
        self.error_hint.setText(hint or "请重试；仍不可读时转人工录入并记「人工录入」。")
        self._stack.setCurrentIndex(_STACK_INDEX[STATE_ERROR])

    # ------------------------------------------------------------------ 视图

    def set_view_mode(self, mode: str, check_item_id: str = "") -> None:
        """切换视图：按批次全览 / 按核查项过滤。

        过滤只裁内存缓存（:meth:`_apply_filter`），**不回源**；
        核查项无记录时进空态并指出「该核查项尚未取数」。
        """
        if mode not in (VIEW_BATCH, VIEW_CHECK):
            raise ValueError("未知的视图模式：{}".format(mode))
        self._view_mode = mode
        self._check_item_id = check_item_id if mode == VIEW_CHECK else ""
        self.item_combo.setEnabled(mode == VIEW_CHECK)
        self._syncing = True
        try:
            vidx = self.view_combo.findData(mode)
            if vidx >= 0:
                self.view_combo.setCurrentIndex(vidx)
            if mode == VIEW_CHECK and check_item_id:
                cidx = self.item_combo.findData(check_item_id)
                if cidx >= 0:
                    self.item_combo.setCurrentIndex(cidx)
        finally:
            self._syncing = False
        self._apply_filter()

    def _on_view_combo(self, index: int) -> None:
        if self._syncing or index < 0:
            return
        mode = self.view_combo.itemData(index)
        if mode == VIEW_CHECK:
            current = self.item_combo.currentData()
            self.set_view_mode(VIEW_CHECK, str(current) if current else "")
        else:
            self.set_view_mode(VIEW_BATCH)

    def _on_item_combo(self, index: int) -> None:
        if self._syncing or index < 0 or self._view_mode != VIEW_CHECK:
            return
        self.set_view_mode(VIEW_CHECK, str(self.item_combo.itemData(index) or ""))

    def _refresh_item_combo(self) -> None:
        """核查项下拉按步骤账里出现过的核查项去重填充（保持批次顺序）。"""
        self._syncing = True
        try:
            self.item_combo.clear()
            seen: list = []
            for step in self._steps:
                if step.check_item_id not in seen:
                    seen.append(step.check_item_id)
            for check_item_id in seen:
                self.item_combo.addItem(check_item_id, check_item_id)
        finally:
            self._syncing = False

    def _apply_filter(self) -> None:
        """按当前视图裁内存缓存并回填列表（零出站）。"""
        if self._view_mode == VIEW_CHECK and self._check_item_id:
            visible = [s for s in self._steps if s.check_item_id == self._check_item_id]
            empty_kind = EMPTY_CHECK
        else:
            visible = list(self._steps)
            empty_kind = EMPTY_BATCH if self._batch_no else EMPTY_NO_SOURCE
        self._filtered = visible

        self._syncing = True
        try:
            self.step_list.clear()
            for step in visible:
                self.step_list.addItem(
                    "步骤 #{} · {} · {}".format(
                        step.step_no, step.check_item_id, format_elapsed(step.elapsed_ms)
                    )
                )
        finally:
            self._syncing = False

        if visible:
            self.select_step(0)
        else:
            self._current = None
            self.detail_group.setVisible(False)
            self.copy_button.setEnabled(False)
            self._show_empty(empty_kind)

    def _show_empty(self, kind: str) -> None:
        """空态文案：给下一步动作，不给空白页（docs/DESIGN.md §8）。"""
        if kind == EMPTY_NO_SOURCE:
            title = "还没有可回放的步骤"
            hint = (
                "选中左侧任一核查项，这里会摊开这一步查了什么、用了什么参数、"
                "返回第一行什么。回放只读步骤账，不会重新执行任何查询。"
            )
            action_text = ""
        elif kind == EMPTY_BATCH:
            title = "批次 {} 还没有步骤账".format(self._batch_no)
            hint = (
                "开始核验后，这里按批次顺序回放每一步取数：只读步骤账，"
                "不重新执行任何查询。"
            )
            action_text = ""
        else:
            title = "核查项 {} 尚未取数".format(self._check_item_id)
            hint = (
                "该核查项还没有步骤账记录——对它开始核验并完成取数后，"
                "这里会摊开这一步的 SQL 原文、入参、结果首行与证据行。"
            )
            action_text = "回到批次全览"
        self.empty_title.setText(title)
        self.empty_hint.setText(hint)
        self.empty_action.setText(action_text)
        self.empty_action.setVisible(bool(action_text))
        self._stack.setCurrentIndex(_STACK_INDEX[STATE_EMPTY])

    # ------------------------------------------------------------------ 步骤

    def _on_row_changed(self, row: int) -> None:
        if self._syncing:
            return
        if row >= 0:
            self.select_step(row)

    def select_step(self, index: int) -> None:
        """选中当前视图的第 index 步并渲染详情（纯内存读取）。"""
        if not (0 <= index < len(self._filtered)):
            return
        step = self._filtered[index]
        self._current = step
        self._syncing = True
        try:
            if self.step_list.currentRow() != index:
                self.step_list.setCurrentRow(index)
        finally:
            self._syncing = False
        self._render_detail(step)
        self.detail_group.setVisible(True)
        self.copy_button.setEnabled(True)
        if self._stack.currentIndex() != _STACK_INDEX[STATE_BODY]:
            self._stack.setCurrentIndex(_STACK_INDEX[STATE_BODY])

    def _render_detail(self, step: LedgerStep) -> None:
        """把一步的六项留痕 + 序号 / 核查项 / 时刻摊开（只读展示，不执行）。"""
        self.meta_label.setText(
            "步骤 #{} · 核查项 {} · {}".format(step.step_no, step.check_item_id, step.recorded_at)
        )
        self.elapsed_label.setText("耗时 {}".format(format_elapsed(step.elapsed_ms)))
        self.operator_label.setText("操作者 {}".format(step.operator or "—"))
        self.code_view.setPlainText(step.sql_text)
        self.params_view.setPlainText(format_params(step.params or {}) or "（无入参）")
        self.result_view.setPlainText(format_first_row(step.first_row))
        self.evidence_view.setPlainText(format_evidence(step.evidence_lines))

    # ------------------------------------------------------------------ 复制

    def copy_current(self) -> str:
        """只复制**当前步骤**的 SQL 原文与入参；返回复制文本（测试断言用）。

        无选中步骤时不写剪贴板、返回空串（复制按钮此时为禁用态）。
        """
        if self._current is None:
            return ""
        text = build_copy_text(self._current)
        self.last_copied_text = text
        app = QApplication.instance()
        if app is not None:
            clipboard = app.clipboard()
            if clipboard is not None:
                clipboard.setText(text)
        return text