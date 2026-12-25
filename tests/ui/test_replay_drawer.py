# -*- coding: utf-8 -*-
"""步骤回放抽屉的离屏验证（对应 task 39：SQL 原文与证据行等宽可复制）。

锁住五件事：

* **步骤账展示**：步骤序号 / 关联核查项 / SQL 原文 / 入参 / 结果首行 / 耗时 /
  操作者 / 证据行，数据来自注入的 ``StepSource``（用例用内存步骤列表，
  不强制依赖真库）；
* **复制口径**：复制按钮只复制当前步骤的 SQL 原文与入参，与步骤账字段
  逐字段一致（剪贴板断言）；
* **两种视图**：按核查项过滤 / 按批次全览可切；无记录时给空态文案
  （指出该核查项尚未取数）；
* **回放零出站**：视图切换 / 选步 / 复制全部是内存缓存读取——计数替身连接
  记录回放期间数据库调用为 0，且步骤账里的 SQL 原文从未被重新执行；
* **七态**：抽屉的加载 / 空 / 错三态与复制按钮禁用态有断言。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QDockWidget

from drcheck.exec.step_ledger import StepLedger
from drcheck.state.store import Store
from drcheck.ui import theme
from drcheck.ui.replay_drawer import (
    STATE_BODY,
    STATE_EMPTY,
    STATE_ERROR,
    STATE_LOADING,
    LedgerStepSource,
    ReplayDrawer,
    StepSource,
    StoreStepSource,
    build_copy_text,
    format_elapsed,
)

ROOT = Path(__file__).resolve().parents[2]
UI_DIR = ROOT / "drcheck" / "ui"

HEX_RE = re.compile(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b")
EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000026BF\U0001F1E6-\U0001F1FF\U00002B00-\U00002BFF]"
)
MONO_FAMILIES = ("ui-monospace", "SF Mono", "JetBrains Mono", "Menlo", "Consolas", "Noto Sans Mono CJK SC")

SQL_A = "SELECT max(biz_ts) AS max_ts FROM his_order_dtl WHERE dept = :dept"
SQL_B = "SELECT count(*) AS cnt FROM med_ins_settle_dtl"
SQL_C = "SELECT checksum FROM his_patient_idx"


@pytest.fixture(scope="module", autouse=True)
def _styled(qapp):
    """装载运行时唯一样式表（令牌编译产物）。"""
    theme.apply_stylesheet(qapp)


@pytest.fixture
def ledger():
    """内存步骤账：CK-01 两步 + CK-02 一步（脱敏样例口径）。"""
    lg = StepLedger(batch_no="B-DEMO", env="dr")
    lg.record(
        check_item_id="CK-01",
        sql_text=SQL_A,
        params={"dept": "放射科", "limit": "5"},
        first_row={"max_ts": "2026-03-18 09:50:03"},
        elapsed_ms=8400.0,
        operator="张三",
        evidence_lines=["HIS.dr.his_order_dtl.biz_ts@3"],
        recorded_at="2026-03-18 09:50:11",
    )
    lg.record(
        check_item_id="CK-01",
        sql_text=SQL_B,
        params={"batch": "B-DEMO"},
        first_row={"cnt": 851},
        elapsed_ms=1230.0,
        operator="张三",
        evidence_lines=["INSURANCE.dr.med_ins_settle_dtl.*@851"],
        recorded_at="2026-03-18 09:51:02",
    )
    lg.record(
        check_item_id="CK-02",
        sql_text=SQL_C,
        params={},
        first_row=None,
        elapsed_ms=95.0,
        operator="李四",
        evidence_lines=[],
        recorded_at="2026-03-18 09:52:40",
    )
    return lg


@pytest.fixture
def drawer(qtbot, ledger):
    d = ReplayDrawer(source=LedgerStepSource(ledger))
    qtbot.addWidget(d)
    d.resize(320, 900)
    d.show()
    qtbot.wait(20)
    return d


class CountingConnection:
    """计数替身连接：包一层真连接，记录全部 ``execute`` 的 SQL。

    回放纪律的判据：装载步骤账只允许只读 ``step_ledger``；切换视图 / 选步 /
    复制必须零调用（抽屉只读内存缓存）；任何写语句、以及步骤账里的 SQL 原文
    被重新执行，都记为违规。
    """

    def __init__(self, inner) -> None:
        self._inner = inner
        self.executed: list = []
        self.writes = 0
        self.ledger_reads = 0

    def execute(self, sql, *args, **kwargs):
        self.executed.append(str(sql))
        upper = str(sql).strip().upper()
        if upper.startswith(("INSERT", "UPDATE", "DELETE", "REPLACE")):
            self.writes += 1
        elif upper.startswith("SELECT") and "step_ledger" in str(sql):
            self.ledger_reads += 1
        return self._inner.execute(sql, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._inner, name)


class CountingLedgerSource(LedgerStepSource):
    """计数内存源：断言「装载后一切交互都不再回源」。"""

    def __init__(self, ledger) -> None:
        super().__init__(ledger)
        self.calls = 0

    def list_steps(self, batch_no: str, check_item_id: str = "") -> list:
        self.calls += 1
        return super().list_steps(batch_no, check_item_id)


class BrokenSource(StepSource):
    """读取失败源：错态用例（写清错在哪、怎么改）。"""

    def list_steps(self, batch_no: str, check_item_id: str = "") -> list:
        raise RuntimeError("库被其他进程占用")


# --------------------------------------------------------------------- 展示


def test_load_batch_lists_all_steps_and_renders_detail(qtbot, drawer, ledger):
    """装载批次 → 步骤列表齐 + 当前步骤六项留痕与步骤账一致。"""
    assert drawer.view_state == STATE_EMPTY, "未装载时应为抽屉空态"
    assert drawer.load_batch("B-DEMO") is True
    assert drawer.view_state == STATE_BODY
    assert drawer.step_list.count() == 3
    assert "CK-01" in drawer.step_list.item(0).text()
    assert "8.4s" in drawer.step_list.item(0).text(), "耗时等宽口径应出现在列表行"

    steps = ledger.replay()
    first = steps[0]
    assert drawer.code_view.toPlainText() == first.sql_text
    assert "CK-01" in drawer.meta_label.text()
    assert "2026-03-18 09:50:11" in drawer.meta_label.text()
    assert "张三" in drawer.operator_label.text()
    assert "8.4s" in drawer.elapsed_label.text()
    assert "dept = 放射科" in drawer.params_view.toPlainText()
    assert "2026-03-18 09:50:03" in drawer.result_view.toPlainText()
    assert "HIS.dr.his_order_dtl.biz_ts@3" in drawer.evidence_view.toPlainText()
    assert drawer.copy_button.isEnabled()


def test_view_switch_between_filter_and_batch(drawer, ledger):
    """两种视图可切：按核查项过滤 / 按批次全览；过滤只裁内存不回源。"""
    drawer.load_batch("B-DEMO")
    assert drawer.item_combo.count() == 2, "核查项下拉应按步骤账去重填充"

    drawer.set_view_mode(ReplayDrawer.VIEW_CHECK, "CK-02")
    assert drawer.step_list.count() == 1
    assert "CK-02" in drawer.step_list.item(0).text()
    assert drawer.item_combo.isEnabled()

    drawer.set_view_mode(ReplayDrawer.VIEW_BATCH)
    assert drawer.step_list.count() == 3
    assert not drawer.item_combo.isEnabled(), "全览不区分核查项：下拉应为禁用态"

    # 下拉信号路径：切到过滤视图后改选另一个核查项
    drawer.set_view_mode(ReplayDrawer.VIEW_CHECK, "CK-01")
    idx = drawer.item_combo.findData("CK-02")
    drawer.item_combo.setCurrentIndex(idx)
    assert drawer.step_list.count() == 1
    assert "CK-02" in drawer.step_list.item(0).text()


# --------------------------------------------------------------------- 空态


def test_empty_state_wording_points_out_unfetched_item(qtbot, drawer, ledger):
    """无记录空态：指出该核查项尚未取数，并给「回到批次全览」下一步动作。"""
    drawer.load_batch("B-DEMO")
    drawer.set_view_mode(ReplayDrawer.VIEW_CHECK, "CK-42")
    assert drawer.view_state == STATE_EMPTY
    assert "CK-42" in drawer.empty_title.text()
    assert "尚未取数" in drawer.empty_title.text()
    assert drawer.empty_action.isVisible()
    assert drawer.empty_action.text() == "回到批次全览"

    drawer.empty_action.click()
    assert drawer.view_state == STATE_BODY
    assert drawer.step_list.count() == 3


def test_empty_state_for_batch_without_steps(qtbot):
    """批次没有步骤账：空态文案给出口径（开始核验后按批次顺序回放）。"""
    d = ReplayDrawer(source=LedgerStepSource(StepLedger(batch_no="B-EMPTY")))
    qtbot.addWidget(d)
    assert d.load_batch("B-EMPTY") is True
    assert d.view_state == STATE_EMPTY
    assert "B-EMPTY" in d.empty_title.text()
    assert "步骤账" in d.empty_title.text()
    assert not d.empty_action.isVisible(), "批次空态不给多余动作"


def test_empty_state_without_source(qtbot):
    """未注入数据源：抽屉默认空态「还没有可回放的步骤」。"""
    d = ReplayDrawer()
    qtbot.addWidget(d)
    assert isinstance(d, QDockWidget)
    assert d.view_state == STATE_EMPTY
    assert "还没有可回放的步骤" in d.empty_title.text()
    assert not d.copy_button.isEnabled()


# --------------------------------------------------------------------- 复制


def test_copy_only_copies_current_step_sql_and_params(qtbot, drawer, ledger):
    """复制按钮只复制当前步骤的 SQL 与入参，与步骤账字段逐字段一致。"""
    drawer.load_batch("B-DEMO")
    steps = ledger.replay()

    # 选中 CK-02 那一步（无入参）：复制文本 = SQL 原文，不含其他步骤的表
    drawer.select_step(2)
    text = drawer.copy_current()
    assert text == build_copy_text(steps[2])
    assert text == steps[2].sql_text
    assert SQL_C in text
    assert "his_order_dtl" not in text, "不得带上其他步骤的 SQL"
    assert QApplication.clipboard().text() == text

    # 选中带参步骤：复制文本含入参块，且与剪贴板一致
    drawer.select_step(0)
    text0 = drawer.copy_current()
    assert text0 == build_copy_text(steps[0])
    assert SQL_A in text0
    assert "-- 入参" in text0
    assert "dept = 放射科" in text0
    assert "limit = 5" in text0
    assert QApplication.clipboard().text() == text0
    assert drawer.last_copied_text == text0


def test_copy_without_selection_writes_nothing(qtbot, ledger):
    """无选中步骤：复制返回空串、不写剪贴板、按钮禁用。"""
    d = ReplayDrawer(source=LedgerStepSource(ledger))
    qtbot.addWidget(d)
    QApplication.clipboard().setText("SENTINEL")
    assert d.copy_current() == ""
    assert QApplication.clipboard().text() == "SENTINEL"
    assert not d.copy_button.isEnabled()


# ------------------------------------------------------------------ 零出站


def test_replay_issues_zero_database_calls(qtbot, tmp_path):
    """回放不重新执行任何查询：计数替身连接记录回放期间数据库调用为 0。"""
    store = Store(tmp_path / "state.db")
    store.create_batch("B-OUT", owner="演练负责人", drill_date="2026-12-25")
    store.add_check_item(
        "B-OUT", "CK-01", manual_item_no="HM-01", system_code="HIS", env="dr",
        table_name="his_order_dtl", biz_ts_column="biz_ts", metric="max_ts",
        threshold_value="5", row_no=1, verdict="待补证据",
    )
    store.add_step(
        "B-OUT", "CK-01", 1,
        sql_text="SELECT count(*) FROM his_order_dtl",
        params=json.dumps({"dept": "放射科"}),
        result_first_row=json.dumps({"cnt": 851}),
        latency_ms=123,
        operator="李四",
        evidence_line="HIS.dr.his_order_dtl.*@851",
        at="2026-03-18 09:00:00",
    )

    proxy = CountingConnection(store._conn)
    store._conn = proxy  # 计数替身连接就位（此后的任何 execute 都被记录）

    d = ReplayDrawer(source=StoreStepSource(store))
    qtbot.addWidget(d)
    assert d.load_batch("B-OUT") is True
    assert d.step_list.count() == 1
    assert proxy.ledger_reads >= 1, "装载应只读 step_ledger 表"
    assert proxy.writes == 0, "装载不得写库"
    executed_after_load = len(proxy.executed)

    # 完整回放交互：过滤 / 全览切换、选步、复制——必须零数据库调用
    d.set_view_mode(ReplayDrawer.VIEW_CHECK, "CK-01")
    d.select_step(0)
    d.copy_current()
    d.set_view_mode(ReplayDrawer.VIEW_BATCH)
    d.select_step(0)
    assert len(proxy.executed) == executed_after_load, "回放期间数据库出站调用必须为 0"
    assert proxy.writes == 0
    joined = "\n".join(proxy.executed)
    assert "his_order_dtl" not in joined, "步骤账里的 SQL 原文不得被重新执行"


def test_filter_switch_never_reads_source_again(qtbot, ledger):
    """视图切换与选步只裁内存缓存：内存源只在装载时被读一次。"""
    source = CountingLedgerSource(ledger)
    d = ReplayDrawer(source=source)
    qtbot.addWidget(d)
    d.load_batch("B-DEMO")
    assert source.calls == 1

    d.set_view_mode(ReplayDrawer.VIEW_CHECK, "CK-02")
    d.select_step(0)
    d.copy_current()
    d.set_view_mode(ReplayDrawer.VIEW_BATCH)
    assert source.calls == 1, "回放交互不得回源"


# --------------------------------------------------------------------- 七态


def test_loading_state(qtbot, drawer):
    """加载态：进度条 + 当前动作；结束按缓存回空态。"""
    drawer.set_loading(True)
    assert drawer.view_state == STATE_LOADING
    assert drawer.loading_progress.isVisible()
    assert drawer.loading_progress.property("busy") == "true"
    drawer.set_loading(False)
    assert drawer.view_state == STATE_EMPTY


def test_error_state_says_where_and_how(qtbot, ledger):
    """错态：写清错在哪、怎么改；重试入口可用且焦点可达。"""
    d = ReplayDrawer(source=BrokenSource())
    qtbot.addWidget(d)
    assert d.load_batch("B-BAD") is False
    assert d.view_state == STATE_ERROR
    assert "库被其他进程占用" in d.error_message.text()
    assert d.error_hint.text().strip(), "错态必须给处置建议"
    assert d.retry_button.isEnabled()
    assert d.retry_button.focusPolicy() != Qt.FocusPolicy.NoFocus

    # 重试：换上可用源后按原批次号重读成功
    d.set_source(LedgerStepSource(ledger))
    d.retry_button.click()
    assert d.view_state == STATE_BODY
    assert d.step_list.count() == 3


# --------------------------------------------------------------------- 纪律


def test_sql_and_result_views_are_mono_and_selectable(drawer):
    """SQL 原文与结果等宽（mono 栈）、只读但可全选复制。

    注意：QSS polish 会把控件字体解析到样式表声明的首选族（CodeView = Consolas），
    等宽要求以「解析后字体落在 mono 栈内」为判据；步骤列表是导航列表，
    走主题基线字体，不在等宽要求内（task 39 只要求 SQL 原文与结果等宽）。
    """
    drawer.load_batch("B-DEMO")
    for view in (drawer.code_view, drawer.params_view, drawer.result_view, drawer.evidence_view):
        assert view.isReadOnly()
        assert view.textInteractionFlags() & Qt.TextInteractionFlag.TextSelectableByMouse
        families = view.font().families()
        assert any(f in MONO_FAMILIES for f in families), families


def test_format_elapsed_tokens():
    """耗时口径：秒级一位小数、毫秒级整数（数字等宽由 mono 栈承载）。"""
    assert format_elapsed(8400.0) == "8.4s"
    assert format_elapsed(1230.0) == "1.2s"
    assert format_elapsed(95.0) == "95ms"
    assert format_elapsed(0.0) == "0ms"


def test_no_bare_values_in_new_ui_sources():
    """新界面文件纪律：0 裸色值 / 0 emoji / 0 裸间距字号（除 0/1）。"""
    for name in ("replay_drawer.py", "tray.py"):
        source = (UI_DIR / name).read_text(encoding="utf-8")
        assert not HEX_RE.findall(source), "{} 里有裸色值".format(name)
        assert not EMOJI_RE.findall(source), "{} 里有 emoji".format(name)
        for func in (
            "setContentsMargins", "setSpacing", "addSpacing",
            "setFixedHeight", "setMaximumHeight", "setMinimumHeight",
        ):
            for match in re.finditer(re.escape(func) + r"\(([^)]*)\)", source):
                for token in match.group(1).split(","):
                    token = token.strip()
                    if re.fullmatch(r"\d+(\.\d+)?", token) and token not in ("0", "1"):
                        pytest.fail("{} 有裸尺寸：{}({})".format(name, func, match.group(1)))


def test_store_source_conversion_matches_ledger_fields(tmp_path):
    """StoreStepSource：库内步骤账行 → LedgerStep 逐字段一致（纯读取）。"""
    store = Store(tmp_path / "state2.db")
    store.create_batch("B-CONV", owner="演练负责人")
    store.add_check_item("B-CONV", "CK-01", manual_item_no="HM-01", row_no=1)
    store.add_step(
        "B-CONV", "CK-01", 1,
        sql_text="SELECT 1",
        params=json.dumps({"dept": "放射科"}),
        result_first_row=json.dumps({"cnt": 851}),
        latency_ms=123,
        operator="李四",
        evidence_line="HIS.dr.his_order_dtl.*@851;HIS.dr.his_order_dtl.biz_ts@3",
        at="2026-03-18 09:00:00",
    )
    steps = StoreStepSource(store).list_steps("B-CONV")
    assert len(steps) == 1
    step = steps[0]
    assert step.step_no == 1
    assert step.check_item_id == "CK-01"
    assert step.sql_text == "SELECT 1"
    assert step.params == {"dept": "放射科"}
    assert step.first_row == {"cnt": 851}
    assert step.elapsed_ms == 123.0
    assert step.operator == "李四"
    assert step.evidence_lines == ["HIS.dr.his_order_dtl.*@851", "HIS.dr.his_order_dtl.biz_ts@3"]
    assert step.recorded_at == "2026-03-18 09:00:00"
    # 按核查项过滤与全览同口径
    assert StoreStepSource(store).list_steps("B-CONV", "CK-01") == steps
    assert StoreStepSource(store).list_steps("B-CONV", "CK-99") == []