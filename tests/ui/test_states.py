# -*- coding: utf-8 -*-
"""UI 状态与打磨的离屏验证（对应 task 41）。

锁住四组事实（全部真实业务触发，不是静态摆拍）：

* **三态**：加载态（跑批进度回调 → 当前步骤 + 已用时 + 忙碌主按钮）、
  空态（未导入批次 → 导入入口动作真能导入）、错误态（ITSM 非 2xx /
  缺凭据 / 模型不可达 → 原因 + 处置建议 + 重试或人工兜底入口；
  模型类错误文案走 ``DegradationReport.to_ui_status`` 口径）；
* **破坏性操作二次确认**：清空批次 / 删除本地批次 / 批量改判三处，
  确认 / 取消两路各有断言（取消无副作用、确认落后果）；
  确认框是主题化 QDialog，**不是**原生 alert/prompt/confirm；
* **响应式四档**：1440 / 1024 / 768 / 390 resize 后关键控件可见、
  不溢出；证据列与抽屉按策略退化；离屏渲染不塌；
* **键盘可达**：可交互元素焦点策略非 NoFocus、方向键移动选中、
  空格切换勾选列、Ctrl+I / Ctrl+Enter / Esc 快捷键真触发。
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QDialog,
    QFileDialog,
)

from drcheck.core.errors import DrcheckError
from drcheck.exec.degrade import reason_for_error_code, retry_hint_for
from drcheck.state.store import Store
from drcheck.ui import theme
from drcheck.ui.controller import BatchController
from drcheck.ui.main_window import (
    VIEW_DATA,
    VIEW_EMPTY,
    VIEW_ERROR,
    VIEW_LOADING,
    MainWindow,
)
from drcheck.ui.models import ConfirmedCheckItemTableModel
from drcheck.ui.states import ConfirmDialog
from drcheck.writeback import itsm_client as itsm_module

ROOT = Path(__file__).resolve().parents[2]
SAMPLES = ROOT / "tests" / "samples"
QSS = (ROOT / "theme" / "theme.qss").read_text(encoding="utf-8")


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
    assert result is not None
    return result


def _stub_confirm(window, answer):
    """注入二次确认替身：记录调用并给出确认 / 取消答案。"""
    calls: list = []

    def handler(title, consequence, confirm_text, danger):
        calls.append(
            {
                "title": title,
                "consequence": consequence,
                "confirm_text": confirm_text,
                "danger": danger,
            }
        )
        return answer

    window.confirm_handler = handler
    return calls


def _patch_itsm_transport(monkeypatch, handler):
    """给 ITSMClient 注入 MockTransport 替身接收器（测试替身只进测试层）。"""
    real_init = itsm_module.ITSMClient.__init__

    def patched_init(self, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        real_init(self, **kwargs)

    monkeypatch.setattr(itsm_module.ITSMClient, "__init__", patched_init)


# --------------------------------------------------------------------- 加载态


def test_loading_state_real_trigger(qtbot, window):
    """加载态：跑批真实触发——进度回调 + 当前步骤 + 已用时 + 忙碌主按钮。"""
    seen: list = []
    original = window._on_batch_progress

    def recording(step, detail, elapsed):
        seen.append((step, window.view_state, window.loading_panel.step_text))
        original(step, detail, elapsed)

    window._on_batch_progress = recording
    result = window.load_directory(SAMPLES)
    qtbot.wait(30)
    assert result is not None
    assert seen, "跑批应发出进度回调"
    assert all(state == VIEW_LOADING for _, state, _ in seen), "跑批全程处于加载态"
    assert any("已用" in text for _, _, text in seen), "加载态显示已用时"
    assert window.view_state == VIEW_DATA, "跑批结束回数据态"

    # 加载面板本体：进度条忙碌属性 + 主按钮忙碌期间禁用
    window.set_view_state(VIEW_LOADING)
    assert window.loading_panel.isVisible()
    assert window.loading_panel.progress.isVisible()
    assert window.loading_panel.progress.property("busy") == "true"
    assert "正在核验" in window.loading_panel.step_text
    assert window.primary_action.property("busy") == "true"
    assert window.primary_action.isEnabled() is False
    window.set_view_state(VIEW_DATA)


# --------------------------------------------------------------------- 空态


def test_empty_state_gives_import_entry(qtbot, window, monkeypatch):
    """空态：未导入批次——说清材料放哪，导入入口动作可点且真能导入。"""
    assert window.view_state == VIEW_EMPTY
    assert window.empty_state.isVisible()
    assert "inbox" in window.empty_state.hint_text, "空态没告诉用户材料放哪"
    action = window.empty_state.action_button
    assert action is not None
    assert action.text() == "导入演练批次"
    assert not action.icon().isNull(), "空态入口必须是真图标（Lucide SVG）"
    assert action.isEnabled()

    monkeypatch.setattr(
        QFileDialog, "getExistingDirectory", lambda *a, **k: str(SAMPLES)
    )
    action.click()
    qtbot.wait(80)
    assert window.view_state == VIEW_DATA
    assert window.model.rowCount() == 4


# --------------------------------------------------------------------- 错态


def test_error_state_itsm_non_2xx(qtbot, window, monkeypatch):
    """错态（ITSM 非 2xx）：原因（HTTP 状态码）+ 重试入口 + 人工兜底入口。"""
    monkeypatch.setenv("ITSM_BASE_URL", "https://itsm.example.internal")
    monkeypatch.setenv("ITSM_API_TOKEN", "bad-token")
    _import_samples(window, qtbot)
    window._model.toggle_check(0)
    qtbot.wait(20)

    def handler(request):
        return httpx.Response(400, json={"missing_fields": ["owner_dept"]})

    _patch_itsm_transport(monkeypatch, handler)
    window.on_generate_tickets()
    qtbot.wait(30)
    assert window.view_state == VIEW_ERROR
    assert "400" in window.error_state.message_text, "错态应含原因（HTTP 状态码）"
    assert window.error_state.hint_text.strip(), "错态必须给处置建议"
    assert window.error_state.action_button.text() == "重试"
    assert window.error_state.action_button.isEnabled()
    secondary = window.error_state.secondary_action_button
    assert secondary.isVisible(), "错态应有人工兜底入口"
    assert "失败清单" in secondary.text()


def test_error_state_model_unreachable_degradation(qtbot, window, controller):
    """错态（模型不可达）：文案走 DegradationReport.to_ui_status 口径 + 人工兜底。"""
    exc = DrcheckError("E_MODEL_UNREACHABLE", "连接失败 / 超时 / 5xx 重试耗尽")
    window._show_writeback_error(exc)
    qtbot.wait(20)
    assert window.view_state == VIEW_ERROR
    reason = reason_for_error_code("E_MODEL_UNREACHABLE")
    assert window.error_state.hint_text == retry_hint_for(reason), "提示应取降级重试口径"
    assert "模型" in window.error_state.message_text
    secondary = window.error_state.secondary_action_button
    assert secondary.isVisible()
    assert "人工" in secondary.text(), "兜底入口应指向人工路径"

    # to_ui_status 结构一致性：降级不出结论、不推进状态
    status = controller.degradation_status(exc, batch_no="B-X")
    assert status["state"] == "degraded"
    assert status["retry_hint"] == retry_hint_for(reason)
    assert status["error_code"] == "E_MODEL_UNREACHABLE"
    assert status["verdict_count"] == 0


def test_error_state_missing_credentials_no_silent_fallback(qtbot, window, monkeypatch):
    """错态（缺凭据）：不静默降级——列出缺失变量名 + 补齐后可重试。"""
    monkeypatch.delenv("ITSM_BASE_URL", raising=False)
    monkeypatch.delenv("ITSM_API_TOKEN", raising=False)
    _import_samples(window, qtbot)
    window._model.toggle_check(0)
    qtbot.wait(20)
    window.on_generate_tickets()
    qtbot.wait(30)
    assert window.view_state == VIEW_ERROR
    message = window.error_state.message_text
    assert "ITSM_BASE_URL" in message
    assert "ITSM_API_TOKEN" in message
    assert window.error_state.hint_text.strip()
    assert window.error_state.action_button.isEnabled()


# ------------------------------------------------------- 破坏性操作二次确认


def test_clear_batch_confirm_and_cancel(qtbot, window, store):
    """清空批次：取消无副作用；确认回空态但本地批次保留（显示级操作）。"""
    _import_samples(window, qtbot)
    calls = _stub_confirm(window, False)
    window.on_clear_batch()
    assert window.view_state == VIEW_DATA, "取消路径：无副作用"
    assert window._batch_no == "SAMPLE-BATCH"
    assert store.get_batch("SAMPLE-BATCH") is not None
    assert calls and calls[0]["title"] == "清空批次"
    assert "保留" in calls[0]["consequence"], "后果文案应写明本地库保留"

    _stub_confirm(window, True)
    window.on_clear_batch()
    assert window.view_state == VIEW_EMPTY
    assert window._batch_no == ""
    assert store.get_batch("SAMPLE-BATCH") is not None, "清空是显示级：本地批次保留"


def test_delete_batch_confirm_and_cancel(qtbot, window, store):
    """删除本地批次：取消不删；确认删除状态库记录（危险色确认按钮）。"""
    _import_samples(window, qtbot)
    _stub_confirm(window, False)
    window.on_delete_batch()
    assert store.get_batch("SAMPLE-BATCH") is not None, "取消路径：未删除"
    assert window._batch_no == "SAMPLE-BATCH"

    calls = _stub_confirm(window, True)
    window.on_delete_batch()
    assert store.get_batch("SAMPLE-BATCH") is None, "确认路径：本地批次已删除"
    assert window.view_state == VIEW_EMPTY
    assert calls[0]["danger"] is True, "删除是破坏性操作：危险色确认按钮"
    assert "不可恢复" in calls[0]["consequence"]


def test_rejudge_confirm_and_cancel(qtbot, window, store):
    """批量改判：取消结论不变；确认覆盖结论 + 审计留痕 + 挂起解除。"""
    _import_samples(window, qtbot)
    window._model.toggle_check(2)  # CK-03（待补证据）
    qtbot.wait(20)
    assert "核验中 · 待补证据" in window.status_label.text()

    _stub_confirm(window, False)
    assert window.on_rejudge("checked", "达标") is False
    assert (
        store.get_check_item("SAMPLE-BATCH", "CK-03").verdict == "待补证据"
    ), "取消路径：结论不变"

    calls = _stub_confirm(window, True)
    assert window.on_rejudge("checked", "达标") is True
    assert store.get_check_item("SAMPLE-BATCH", "CK-03").verdict == "达标"
    assert "待补证据" not in window.status_label.text(), "挂起解除后状态条回「核验中」"
    steps = store.list_steps("SAMPLE-BATCH", "CK-03")
    assert any("<人工改判>" in s.sql_text for s in steps), "改判应落审计步骤账"
    assert calls and "改判" in calls[0]["title"]


def test_confirm_dialog_structure(qtbot):
    """二次确认框本体：主题化 QDialog（非原生弹窗），确认 / 取消两路走 result()。"""
    dialog = ConfirmDialog(
        "删除本地批次", "后果：不可恢复。", confirm_text="删除", danger=True
    )
    qtbot.addWidget(dialog)
    assert dialog.confirm_button.text() == "删除"
    assert dialog.cancel_button.text() == "取消"
    assert dialog.confirm_button.objectName() == "DangerAction"
    assert dialog.consequence_label.text() == "后果：不可恢复。"
    for button in (dialog.confirm_button, dialog.cancel_button):
        assert button.focusPolicy() != Qt.FocusPolicy.NoFocus
    dialog.cancel_button.click()
    assert dialog.result() == QDialog.DialogCode.Rejected


def test_failure_list_export_fallback(qtbot, window, monkeypatch, tmp_path):
    """错态兜底入口真可用：导出写回失败清单 csv（核查项 + 失败原因入账）。"""
    monkeypatch.setenv("ITSM_BASE_URL", "https://itsm.example.internal")
    monkeypatch.setenv("ITSM_API_TOKEN", "bad-token")
    _import_samples(window, qtbot)
    window._model.toggle_check(0)
    qtbot.wait(20)

    def handler(request):
        return httpx.Response(400, json={"missing_fields": ["owner_dept"]})

    _patch_itsm_transport(monkeypatch, handler)
    window.on_generate_tickets()
    qtbot.wait(30)
    assert window.view_state == VIEW_ERROR

    out = tmp_path / "失败清单.csv"
    monkeypatch.setattr(
        QFileDialog, "getSaveFileName", lambda *a, **k: (str(out), "")
    )
    window.error_state.secondary_action_button.click()
    qtbot.wait(30)
    assert out.exists(), "兜底入口应真导出失败清单"
    text = out.read_text(encoding="utf-8-sig")
    assert "CK-01" in text and "400" in text
    assert "已导出" in window.flash_label.text()


# --------------------------------------------------------------------- 响应式


@pytest.mark.parametrize("width", [1440, 1024, 768, 390])
def test_responsive_widths_render(qtbot, window, width):
    """四档宽度：关键控件可见、不溢出；证据列 / 抽屉 / 次级动作按策略退化。"""
    _import_samples(window, qtbot)
    window.resize(width, 900)
    qtbot.wait(60)
    QApplication.processEvents()

    key_widgets = (
        window.import_button,
        window.filter_combo,
        window.table_view,
        window.primary_action,
        window.export_button,
        window.status_label,
    )
    for widget in key_widgets:
        name = widget.objectName() or type(widget).__name__
        assert widget.isVisible(), "宽度 {} 关键控件不可见：{}".format(width, name)
        position = widget.mapTo(window, QPoint(0, 0))
        assert position.x() >= 0, "宽度 {} 控件左溢：{}".format(width, name)
        assert (
            position.x() + widget.width() <= window.width() + 2
        ), "宽度 {} 控件右溢：{}".format(width, name)

    # 证据列（低优先列）：1200 以下隐藏
    assert (
        window.table_view.isColumnHidden(ConfirmedCheckItemTableModel.COL_EVIDENCE)
        == (width < 1200)
    )
    # 抽屉：1024 以下收起（768 / 390 单列退化）
    assert window.replay_drawer.isVisible() == (width >= 1024)
    # 顶栏次级动作：640 以下收起
    assert window.start_button.isVisible() == (width >= 640)
    # 离屏渲染不塌
    pixmap = window.grab()
    assert pixmap.width() > 0 and pixmap.height() > 0


def test_drawer_toggle_collapses_and_restores(qtbot, window):
    """抽屉可折叠：顶栏开关收起 / 恢复（1440 宽下用户意图优先）。"""
    _import_samples(window, qtbot)
    assert window.replay_drawer.isVisible()
    window.drawer_toggle.setChecked(False)
    qtbot.wait(20)
    assert not window.replay_drawer.isVisible(), "开关应能收起抽屉"
    window.drawer_toggle.setChecked(True)
    qtbot.wait(20)
    assert window.replay_drawer.isVisible(), "开关应能恢复抽屉"


# --------------------------------------------------------------------- 键盘


def test_interactive_controls_focus_reachable(qtbot, window):
    """焦点可达：可交互元素焦点策略非 NoFocus；:focus 规则在 theme.qss。"""
    _import_samples(window, qtbot)
    buttons = [
        button
        for button in window.findChildren(QAbstractButton)
        if not button.objectName().startswith("qt_")
    ]
    assert buttons
    for button in buttons:
        assert button.focusPolicy() != Qt.FocusPolicy.NoFocus, (
            "控件拿不到焦点：{}".format(button.objectName() or button.text())
        )
    for widget in (window.table_view, window.filter_combo, window.batch_combo):
        assert widget.focusPolicy() != Qt.FocusPolicy.NoFocus
    for rule in ("QPushButton:focus", "QToolButton:focus", "QComboBox:focus", "QTableView:focus"):
        assert rule in QSS, "theme.qss 缺少焦点规则：{}".format(rule)


def test_arrow_keys_move_table_selection(qtbot, window):
    """方向键移动选中（QTableView 默认键位）。"""
    _import_samples(window, qtbot)
    table = window.table_view
    table.setFocus()
    qtbot.wait(10)
    table.setCurrentIndex(window.model.index(0, 0))
    QTest.keyClick(table, Qt.Key_Down)
    qtbot.wait(10)
    assert table.currentIndex().row() == 1, "下方向键应移动选中行"
    QTest.keyClick(table, Qt.Key_Right)
    qtbot.wait(10)
    assert table.currentIndex().column() == 1
    QTest.keyClick(table, Qt.Key_Up)
    qtbot.wait(10)
    assert table.currentIndex().row() == 0


def test_space_toggles_confirm_on_check_column(qtbot, window, store):
    """空格键切换勾选列（确认动作的键盘可达）+ 确认位落库。"""
    _import_samples(window, qtbot)
    table = window.table_view
    table.setFocus()
    table.setCurrentIndex(
        window.model.index(0, ConfirmedCheckItemTableModel.COL_CONFIRM)
    )
    QTest.keyClick(table, Qt.Key_Space)
    qtbot.wait(20)
    assert "CK-01" in window._model.confirmed_ids
    assert store.get_check_item("SAMPLE-BATCH", "CK-01").confirmed is True


def test_ctrl_i_shortcut_imports(qtbot, window, monkeypatch):
    """Ctrl+I 快捷键真触发导入流程（离屏键事件分发）。"""
    monkeypatch.setattr(
        QFileDialog, "getExistingDirectory", lambda *a, **k: str(SAMPLES)
    )
    assert window.shortcut_import.key().toString() == "Ctrl+I"
    QTest.keyClick(window, Qt.Key_I, Qt.ControlModifier)
    qtbot.wait(80)
    assert window.view_state == VIEW_DATA
    assert window.model.rowCount() == 4


def test_ctrl_enter_shortcut_generates_tickets(qtbot, window, monkeypatch):
    """Ctrl+Enter 快捷键触发生成工单（注入凭据与 MockTransport 替身）。"""
    monkeypatch.setenv("ITSM_BASE_URL", "https://itsm.example.internal")
    monkeypatch.setenv("ITSM_API_TOKEN", "test-token")
    _import_samples(window, qtbot)
    window._model.toggle_check(0)
    qtbot.wait(20)
    captured: list = []

    def handler(request):
        captured.append(request)
        return httpx.Response(200, json={"ticket_id": "ITSM-9"})

    _patch_itsm_transport(monkeypatch, handler)
    assert window.shortcut_ticket.key().toString() == "Ctrl+Return"
    QTest.keyClick(window, Qt.Key_Return, Qt.ControlModifier)
    qtbot.wait(50)
    assert captured, "Ctrl+Enter 应触发生成工单"
    assert "工单" in window.flash_label.text(), "生成工单应有即时反馈"


def test_esc_closes_detail(qtbot, window):
    """Esc 收起结论详情面板。"""
    _import_samples(window, qtbot)
    window._on_table_clicked(window.model.index(0, 1))
    qtbot.wait(20)
    assert window.detail_dock.isVisible()
    assert window.shortcut_close_detail.key().toString() == "Esc"
    QTest.keyClick(window, Qt.Key_Escape)
    qtbot.wait(20)
    assert not window.detail_dock.isVisible()


# --------------------------------------------------------------------- 反馈


def test_export_report_feedback(qtbot, window, tmp_path):
    """导出报告即时反馈：状态条轻量提示 + 文件落盘（六节报告真导出）。"""
    _import_samples(window, qtbot)
    out = tmp_path / "结论报告.xlsx"
    assert window.export_report_to(out) is True
    assert out.exists() and out.stat().st_size > 0
    assert "已导出" in window.flash_label.text()