# -*- coding: utf-8 -*-
"""桌面主屏业务接线的离屏验证（对应 task 13）。

锁住八件事（全部真实业务触发，不是静态摆拍）：

* **导入样例批次真跑**（tests/samples）：表格行数与六类结论正确，
  结论 / 实测值 / 证据 / 步骤账落状态库，批次状态走状态机
  （存在待补证据项 → 状态条「核验中 · 待补证据」）；
* **人工逐条勾选确认**：未勾选时唯一主按钮禁用；勾选 1 条后可点，
  确认位落 ``store.set_check_confirmed``；
* **生成工单**：走 ITSMClient + httpx.MockTransport 替身接收器，
  断言八字段键序 + ``Idempotency-Key`` 头 + 回执落库；未确认项出站为 0；
* **缺凭据不静默降级**：ITSM_BASE_URL / ITSM_API_TOKEN 缺失 → 错误态
  列出缺失环境变量名；
* **结论筛选**：全部 / 六类各档行数正确；
* **结论详情面板**：点行展开含实测值、证据行回指与依据出处，证据行可一键复制；
* **抽屉接线**：导入后 ``load_batch``、选行后按核查项过滤（StoreStepSource）；
* **分页 > 200 行** 与 **0 裸值扫描**（裸色值 / emoji / 裸尺寸）。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import httpx
import pytest
from PySide6.QtWidgets import QApplication

from drcheck.state.idempotency import make_idempotency_key
from drcheck.state.store import Store
from drcheck.ui import theme
from drcheck.ui.controller import BatchController
from drcheck.ui.main_window import (
    VIEW_DATA,
    VIEW_EMPTY,
    VIEW_ERROR,
    MainWindow,
)
from drcheck.ui.models import (
    PAGINATION_THRESHOLD,
    PAGE_SIZE,
    CheckRow,
    ConfirmedCheckItemTableModel,
)
from drcheck.ui.replay_drawer import STATE_BODY, ReplayDrawer
from drcheck.writeback.itsm_client import TICKET_FIELD_ORDER

ROOT = Path(__file__).resolve().parents[2]
SAMPLES = ROOT / "tests" / "samples"
UI_DIR = ROOT / "drcheck" / "ui"

HEX_RE = re.compile(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b")
EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000026BF\U0001F1E6-\U0001F1FF\U00002B00-\U00002BFF]"
)

# 样例批次的预期结论（tests/samples/README.md 的口径）
EXPECTED_VERDICTS = {
    "CK-01": "达标",
    "CK-02": "不达标",
    "CK-03": "待补证据",
    "CK-04": "阈值未配置",
}


@pytest.fixture(scope="module", autouse=True)
def _styled(qapp):
    """装载运行时唯一样式表（令牌编译产物）。"""
    theme.apply_stylesheet(qapp)


@pytest.fixture
def store(tmp_path):
    state = Store(tmp_path / "state.db")
    yield state
    state.close()


@pytest.fixture
def controller(store, tmp_path):
    return BatchController(store, inbox_root=tmp_path / "inbox")


@pytest.fixture
def window(qtbot, controller, store):
    win = MainWindow(controller=controller, store=store)
    qtbot.addWidget(win)
    win.resize(1440, 900)
    win.show()
    qtbot.wait(30)
    return win


def _import_samples(window, qtbot):
    result = window.load_directory(SAMPLES)
    qtbot.wait(30)
    assert result is not None, "样例批次导入失败：{}".format(
        window.error_state.message_text if window.view_state == VIEW_ERROR else "未知错误"
    )
    return result


# --------------------------------------------------------------------- 导入跑批


def test_import_sample_batch_rows_and_verdicts(qtbot, window, store):
    """导入样例批次真跑：行数 / 结论 / 手册条目号正确，事实全部落库。"""
    result = _import_samples(window, qtbot)
    assert window.view_state == VIEW_DATA
    rows = window.model.rows
    assert len(rows) == 4, "样例批次应产出 4 条核查项行"
    by_id = {row.check_item_id: row for row in rows}
    assert set(by_id) == set(EXPECTED_VERDICTS)
    for check_item_id, verdict in EXPECTED_VERDICTS.items():
        assert by_id[check_item_id].verdict == verdict
    assert by_id["CK-01"].manual_item_no == "HM-01"
    assert by_id["CK-02"].manual_item_no == "HM-02"
    assert by_id["CK-03"].manual_item_no == "HM-03"
    assert by_id["CK-02"].observed_value == "850", "实测值应来自快照真跑"
    assert by_id["CK-01"].evidence_line.startswith("HIS.dr.his_order_dtl.biz_ts@")

    # 结论 / 实测值 / 证据 / 步骤账落状态库（批次状态走状态机）
    assert result.status == "核验中"
    assert result.effective_state == "待补证据", "存在待补证据项：有效状态应为挂起态"
    assert result.pending_items == ["CK-03"]
    item = store.get_check_item(result.batch_no, "CK-01")
    assert item is not None and item.verdict == "达标"
    assert store.list_measurements(result.batch_no, "CK-01"), "实测值未落库"
    assert store.list_evidence(result.batch_no, "CK-01"), "证据行未落库"
    assert store.list_steps(result.batch_no, "CK-01"), "步骤账未落库"
    # 状态条口径：核验中 · 待补证据
    assert "核验中 · 待补证据" in window.status_label.text()
    assert result.batch_no in window.status_label.text()


def test_import_missing_directory_shows_error(qtbot, window, tmp_path):
    """导入失败走错态：写清错在哪（缺件）+ 处置建议 + 重试入口。"""
    result = window.load_directory(tmp_path / "不存在的目录")
    qtbot.wait(30)
    assert result is None
    assert window.view_state == VIEW_ERROR
    assert "投送目录不存在" in window.error_state.message_text
    assert window.error_state.hint_text.strip(), "错态必须给处置建议"
    assert window.error_state.action_button.text() == "重试导入"
    assert window.error_state.action_button.isEnabled()


def test_rerun_batch_keeps_rows_and_updates(qtbot, window, store):
    """重跑当前批次：结论覆盖、步骤账追加、界面回数据态。"""
    result = _import_samples(window, qtbot)
    before_steps = len(store.list_steps(result.batch_no, "CK-01"))
    window._on_rerun()
    qtbot.wait(30)
    assert window.view_state == VIEW_DATA
    assert window.model.rowCount() == 4
    after_steps = len(store.list_steps(result.batch_no, "CK-01"))
    assert after_steps > before_steps, "重跑应追加步骤账（审计只增不删）"


def test_open_existing_batch_reads_back_confirmation(qtbot, window, controller, store):
    """打开已落库批次：行模型与勾选确认位从状态库读回（不重跑）。"""
    result = _import_samples(window, qtbot)
    window._model.toggle_check(0)
    qtbot.wait(20)
    assert store.get_check_item(result.batch_no, "CK-01").confirmed is True

    win2 = MainWindow(controller=controller, store=store)
    qtbot.addWidget(win2)
    win2.resize(1440, 900)
    opened = win2.open_batch(result.batch_no)
    qtbot.wait(20)
    assert opened is not None
    assert win2.view_state == VIEW_DATA
    assert win2.model.rowCount() == 4
    assert "CK-01" in win2._model.confirmed_ids, "确认位应从状态库读回"
    assert win2.primary_action.isEnabled(), "有已确认项：主按钮可点"


def test_batch_combo_select_opens_batch(qtbot, controller, store):
    """顶栏批次下拉：未装载时占位项居首；选中已落库批次触发 open_batch。"""
    result = controller.import_batch(directory=SAMPLES)
    win = MainWindow(controller=controller, store=store)
    qtbot.addWidget(win)
    win.resize(1440, 900)
    win.show()
    qtbot.wait(30)
    assert win.batch_combo.currentData() == "", "未装载批次时占位项应被选中"
    idx = win.batch_combo.findData(result.batch_no)
    assert idx >= 0
    win.batch_combo.setCurrentIndex(idx)
    qtbot.wait(30)
    assert win.view_state == VIEW_DATA
    assert win.model.rowCount() == 4
    assert win._batch_no == result.batch_no


# --------------------------------------------------------------------- 勾选确认


def test_primary_disabled_until_confirmed(qtbot, window, store):
    """未勾选时主按钮禁用；勾选 1 条后可点；确认位落库。"""
    result = _import_samples(window, qtbot)
    assert window.primary_action.isEnabled() is False, "未勾选时主按钮必须禁用"

    window._model.toggle_check(0)  # CK-01
    qtbot.wait(20)
    assert window._model.confirmed_ids == {"CK-01"}
    assert store.get_check_item(result.batch_no, "CK-01").confirmed is True
    assert window.primary_action.isEnabled() is True, "勾选 1 条后主按钮可点"

    window._model.toggle_check(0)  # 取消勾选
    qtbot.wait(20)
    assert window.primary_action.isEnabled() is False
    assert store.get_check_item(result.batch_no, "CK-01").confirmed is False


def test_check_feedback_in_status_bar(qtbot, window):
    """勾选确认的即时反馈：状态条轻量提示（不弹原生框）。"""
    _import_samples(window, qtbot)
    window._model.toggle_check(1)
    qtbot.wait(20)
    assert "CK-02" in window.flash_label.text()
    assert "已确认" in window.flash_label.text()


# --------------------------------------------------------------------- 生成工单


def test_generate_tickets_mock_transport(qtbot, window, controller, store, monkeypatch):
    """工单走 MockTransport 替身接收器：八字段键序 + Idempotency-Key + 回执落库。"""
    monkeypatch.setenv("ITSM_BASE_URL", "https://itsm.example.internal")
    monkeypatch.setenv("ITSM_API_TOKEN", "test-token")
    result = _import_samples(window, qtbot)
    window._model.toggle_check(0)  # 只确认 CK-01
    qtbot.wait(20)

    captured: list = []

    def handler(request):
        captured.append(request)
        return httpx.Response(200, json={"ticket_id": "ITSM-7788"})

    run = controller.generate_tickets(result.batch_no, transport=httpx.MockTransport(handler))
    assert run.ok
    assert len(run.tickets) == 1
    assert len(captured) == 1, "只为已确认的 1 条出票"

    request = captured[0]
    body = json.loads(request.content)
    assert list(body.keys()) == list(TICKET_FIELD_ORDER), "body 八字段且严格按序"
    assert request.headers["Idempotency-Key"] == make_idempotency_key(
        result.batch_no, "CK-01"
    ), "Idempotency-Key 头与幂等键同口径"
    assert request.headers["Authorization"] == "Bearer test-token"
    assert body["drill_batch_no"] == result.batch_no
    assert body["check_item_id"] == "CK-01"
    assert body["evidence_lines"], "工单证据行非空（只含实测值与证据）"
    assert "达标" not in body["title"], "title 不拼定性结论词（内容边界）"

    # 回执落库：可反查「结论 ↔ 工单」
    receipt = store.find_receipt_by_check(result.batch_no, "CK-01")
    assert receipt is not None
    assert receipt.ticket_id == "ITSM-7788"


def test_generate_tickets_unconfirmed_item_zero_outbound(
    qtbot, window, controller, monkeypatch
):
    """确认门禁客户端侧二次把关：未确认项出站 POST 次数为 0。"""
    monkeypatch.setenv("ITSM_BASE_URL", "https://itsm.example.internal")
    monkeypatch.setenv("ITSM_API_TOKEN", "test-token")
    result = _import_samples(window, qtbot)

    captured: list = []

    def handler(request):
        captured.append(request)
        return httpx.Response(200, json={"ticket_id": "ITSM-0000"})

    run = controller.generate_tickets(
        result.batch_no, ["CK-02"], transport=httpx.MockTransport(handler)
    )
    assert captured == [], "未确认项的出站 POST 次数必须为 0"
    assert run.failures, "未确认项应进失败清单"
    assert run.failures[0].error_code == "E_WRITEBACK_UNCONFIRMED"


def test_generate_tickets_missing_credentials_error_state(
    qtbot, window, monkeypatch
):
    """缺 ITSM_BASE_URL / ITSM_API_TOKEN：不静默降级，错误态列出变量名。"""
    monkeypatch.delenv("ITSM_BASE_URL", raising=False)
    monkeypatch.delenv("ITSM_API_TOKEN", raising=False)
    _import_samples(window, qtbot)
    window._model.toggle_check(0)
    qtbot.wait(20)

    window.on_generate_tickets()
    qtbot.wait(20)
    assert window.view_state == VIEW_ERROR
    message = window.error_state.message_text
    assert "ITSM_BASE_URL" in message, "错误态必须列出缺失的环境变量名"
    assert "ITSM_API_TOKEN" in message
    assert window.error_state.hint_text.strip(), "错态必须给处置建议"
    assert window.error_state.action_button.isEnabled(), "缺凭据补齐后可重试"
    # 状态条同步直说缺凭据（不静默）
    assert "ITSM 凭据缺" in window.status_label.text()


def test_primary_button_blocked_without_confirmation(qtbot, window):
    """顺序约束：未勾选任何核查项时点主按钮只给提示、不外发。"""
    _import_samples(window, qtbot)
    window.on_generate_tickets()
    qtbot.wait(20)
    assert window.view_state == VIEW_DATA, "未勾选时不应进入错态，也不应外发"
    assert "勾选" in window.flash_label.text()


# --------------------------------------------------------------------- 筛选


def test_verdict_filter_counts(qtbot, window):
    """结论筛选各档行数正确（全部 / 六类）。"""
    _import_samples(window, qtbot)
    expected = {
        "": 4,
        "达标": 1,
        "不达标": 1,
        "待补证据": 1,
        "阈值未配置": 1,
        "不适用": 0,
        "未核验": 0,
    }
    for verdict, count in expected.items():
        idx = window.filter_combo.findData(verdict)
        assert idx >= 0, "筛选下拉缺少档位：{}".format(verdict or "全部")
        window.filter_combo.setCurrentIndex(idx)
        qtbot.wait(5)
        assert window.model.rowCount() == count, "筛选 {} 档行数不对".format(verdict or "全部")
        assert "共 {} 项".format(count) in window.page_label.text()
    # 回到「全部」
    window.filter_combo.setCurrentIndex(window.filter_combo.findData(""))
    qtbot.wait(5)
    assert window.model.rowCount() == 4

    # 顶栏下拉信号路径
    idx = window.filter_combo.findData("待补证据")
    assert idx >= 0
    window.filter_combo.setCurrentIndex(idx)
    qtbot.wait(10)
    assert window.model.rowCount() == 1
    row = window.model.page_rows()[0]
    assert row.check_item_id == "CK-03"


# --------------------------------------------------------------------- 详情面板


def test_detail_panel_shows_evidence_and_basis(qtbot, window):
    """点行展开详情：实测值 + 证据行回指 + 依据出处；证据行一键复制。"""
    _import_samples(window, qtbot)
    index = window.model.index(0, ConfirmedCheckItemTableModel.COL_CHECK_TEXT)
    window._on_table_clicked(index)
    qtbot.wait(20)

    assert window.detail_dock.isVisible(), "点行后详情面板应展开（内嵌 dock，不另开窗口）"
    panel = window.detail_panel
    assert "CK-01" in panel.title_label.text()
    assert panel.badge.text() == "达标"
    assert panel.badge.objectName() == "VerdictSuccess", "结论徽标走令牌 objectName"
    assert panel.observed_label.text() == "2026-03-18 09:50:03", "实测值来自状态库"
    assert "院内演练方案" in panel.basis_label.text(), "依据出处 = 阈值来源 + 手册行号"
    assert panel.evidence_list.count() >= 1
    evidence_text = panel.evidence_list.item(0).text()
    assert evidence_text.startswith("HIS.dr.his_order_dtl.biz_ts@")

    # 证据行回指原始行（lookup_evidence 真跑）
    assert "回指原始行" in panel.lookup_label.text()

    # 一键复制
    copied = panel.copy_evidence()
    assert copied == evidence_text
    assert QApplication.clipboard().text() == evidence_text

    # Esc / 收起按钮关闭详情
    window._close_detail()
    qtbot.wait(10)
    assert not window.detail_dock.isVisible()


# --------------------------------------------------------------------- 抽屉接线


def test_drawer_wiring_after_import_and_row_click(qtbot, window, store):
    """导入后抽屉装载批次步骤账；选行后按核查项过滤（StoreStepSource）。"""
    result = _import_samples(window, qtbot)
    drawer = window.replay_drawer
    assert drawer.view_state == STATE_BODY
    assert drawer.step_list.count() == 4, "抽屉应装载 4 条核查项的取数步骤"

    index = window.model.index(1, ConfirmedCheckItemTableModel.COL_CHECK_TEXT)
    window._on_table_clicked(index)
    qtbot.wait(20)
    assert drawer.step_list.count() == 1, "选行后抽屉按核查项过滤"
    assert "CK-02" in drawer.step_list.item(0).text()

    # 回到全览
    drawer.set_view_mode(ReplayDrawer.VIEW_BATCH)
    assert drawer.step_list.count() == 4


# --------------------------------------------------------------------- 分页


def test_pagination_beyond_200_rows(qtbot, window):
    """超过 200 行分页：页大小 / 页数 / 翻页后行内容随之变化。"""
    rows = [
        CheckRow(
            manual_item_no="HM-{:03d}".format(i + 1),
            check_text="核查项 {}".format(i + 1),
            observed_value=str(i),
            evidence_line="—",
            verdict="达标",
            check_item_id="CK-{:03d}".format(i + 1),
        )
        for i in range(250)
    ]
    window.set_rows(rows)
    qtbot.wait(20)
    assert len(rows) > PAGINATION_THRESHOLD
    assert window.model.needs_pagination is True
    assert window.model.page_count == 3
    assert window.model.rowCount() == PAGE_SIZE
    assert window.next_button.isEnabled()

    window._goto_page(1)
    assert window.model.page == 1
    assert window.model.data(window.model.index(0, 0)) == "HM-101"
    assert window.page_label.text().startswith("第 2 / 3 页")


# --------------------------------------------------------------------- 纪律


def test_ui_sources_have_no_bare_values():
    """0 裸色值 / 0 emoji / 0 裸尺寸（layout 调用里的裸数字，除 0/1）。"""
    sources = sorted(UI_DIR.glob("*.py")) + [ROOT / "drcheck" / "app.py"]
    for source in sources:
        text = source.read_text(encoding="utf-8")
        found_hex = HEX_RE.findall(text)
        assert not found_hex, "{} 里有裸色值：{}".format(source.name, sorted(set(found_hex)))
        found_emoji = EMOJI_RE.findall(text)
        assert not found_emoji, "{} 里有 emoji：{}".format(source.name, found_emoji)
        for func in (
            "setContentsMargins", "setSpacing", "addSpacing",
            "setFixedHeight", "setMaximumHeight", "setMinimumHeight",
        ):
            for match in re.finditer(re.escape(func) + r"\(([^)]*)\)", text):
                for token in match.group(1).split(","):
                    token = token.strip()
                    if re.fullmatch(r"\d+(\.\d+)?", token) and token not in ("0", "1"):
                        pytest.fail(
                            "{} 有裸尺寸：{}({})".format(source.name, func, match.group(1))
                        )


def test_no_native_dialogs_in_ui_layer():
    """禁原生 alert/prompt/confirm：界面层源码不出现 QMessageBox / QInputDialog。"""
    for name in ("main_window.py", "controller.py", "states.py", "models.py", "delegates.py"):
        source = (UI_DIR / name).read_text(encoding="utf-8")
        assert "QMessageBox" not in source, "{} 用了 QMessageBox".format(name)
        assert "QInputDialog" not in source, "{} 用了 QInputDialog".format(name)


def test_wired_window_starts_empty_with_import_entry(qtbot, window):
    """接线模式初始为空态（不拿静态样例冒充业务数据），给导入入口动作。"""
    assert window.view_state == VIEW_EMPTY
    assert window.model.rowCount() == 0
    action = window.empty_state.action_button
    assert action is not None
    assert action.text() == "导入演练批次"
    assert action.isEnabled()