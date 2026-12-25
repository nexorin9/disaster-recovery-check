# -*- coding: utf-8 -*-
"""task 14 · 真实运行截图采集（离屏渲染）。

用**真实应用接线**（drcheck.app 的 build_app + Store + BatchController +
MainWindow + TrayController）跑**真实样例批次**（tests/samples）与压力批次
（tests/stress 组装成规范投送目录），把主屏满数据 / 空态 / 错态 / 加载态 /
步骤回放抽屉 / 托盘常驻态与四档窗口宽度逐一 grab() 落盘 docs/screenshots/。

口径与诚实标注：
* 离屏环境（QT_QPA_PLATFORM=offscreen）下系统托盘图标不可见——托盘态证据
  为「状态条提醒计数 + 托盘菜单渲染件」，真实桌面会话下托盘气泡可见；
* 状态库用 build/capture-state 隔离（DRCHECK_HOME），不污染 ~/.dr-check；
* 错态走真实路径：ITSM 凭据缺失时点「生成工单」→ 错误态列缺失变量名（不静默降级）；
* 加载态在跑批进度回调内 grab（真实加载帧，不是摆拍）。

用法：``python scripts/capture_screenshots.py [--out docs/screenshots]``
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["DRCHECK_HOME"] = str(ROOT / "build" / "capture-state")

SAMPLES = ROOT / "tests" / "samples"
STRESS = ROOT / "tests" / "stress"
CAPTURE_SAMPLES = ROOT / "build" / "capture-samples"


def assemble_stress_dir() -> Path:
    """把压力集组装成 run_batch/resolve_inputs 认识的规范投送目录。

    压力集快照命名带库前缀（his_his_order_dtl.csv），规范口径是 {表名}.csv；
    阈值文件同理（stress_thresholds.json → thresholds.json）。组装只复制改名，
    不改 generate.py 的产物（压力集隔离声明不变）。
    """
    target = CAPTURE_SAMPLES / "stress"
    if target.exists():
        shutil.rmtree(target)
    (target / "snapshots").mkdir(parents=True)
    shutil.copy2(STRESS / "stress_manual.xlsx", target / "manual.xlsx")
    shutil.copy2(STRESS / "stress_checklist.csv", target / "checklist.csv")
    shutil.copy2(STRESS / "stress_thresholds.json", target / "thresholds.json")
    for snap in sorted((STRESS / "snapshots").glob("*.csv")):
        table = snap.stem.split("_", 1)[1]  # 去库前缀：his_his_order_dtl → his_order_dtl
        shutil.copy2(snap, target / "snapshots" / f"{table}.csv")
    return target


def grab(widget, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pixmap = widget.grab()
    assert not pixmap.isNull(), f"渲染为空：{path.name}"
    pixmap.save(str(path))
    print(f"  落盘 {path.relative_to(ROOT)}  {pixmap.width()}×{pixmap.height()}")


def pending_check_ids(store, batch_no: str, limit: int = 5) -> list[str]:
    """批次内待补证据核查项编号（真实库内数据，供托盘挂起提醒）。"""
    ids: list[str] = []
    for item in store.list_check_items(batch_no):
        verdict = getattr(item, "verdict", "") or ""
        if "待补证据" in verdict:
            ids.append(item.check_item_id)
        if len(ids) >= limit:
            break
    return ids


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="采集真实运行截图到 docs/screenshots/")
    parser.add_argument("--out", default=str(ROOT / "docs" / "screenshots"))
    args = parser.parse_args(argv)
    out_dir = Path(args.out)

    # 隔离状态库：重跑先清，保证截图可重复
    state_dir = ROOT / "build" / "capture-state"
    if state_dir.exists():
        shutil.rmtree(state_dir)

    from PySide6.QtWidgets import QApplication

    from drcheck.app import build_app, create_tray, enable_tray_residency
    from drcheck.state.store import Store
    from drcheck.ui.controller import BatchController
    from drcheck.ui.main_window import VIEW_DATA, VIEW_EMPTY, VIEW_ERROR, VIEW_LOADING, MainWindow

    app = build_app([])
    enable_tray_residency(app)
    store = Store()
    controller = BatchController(store)
    window = MainWindow(controller=controller, store=store)
    tray = create_tray(window)
    window.attach_tray(tray)

    window.resize(1440, 900)
    window.show()
    app.processEvents()

    print("采集真实运行截图（离屏渲染，真实应用接线）：")

    # ---- 02 空态：未导入批次（导入入口 + 材料放置说明） ----
    if window.view_state != VIEW_EMPTY:
        window.set_view_state(VIEW_EMPTY)
    app.processEvents()
    grab(window, out_dir / "02-empty.png")

    # ---- 04 加载态：真实跑批进度回调内 grab（压力批次 210 条，加载帧真实） ----
    stress_dir = assemble_stress_dir()
    loading_captured = {"done": False}
    original_progress = window._on_batch_progress

    def capturing_progress(step: str, detail: str, elapsed_ms: int) -> None:
        original_progress(step, detail, elapsed_ms)
        if not loading_captured["done"] and window.view_state == VIEW_LOADING:
            loading_captured["done"] = True
            grab(window, out_dir / "04-loading.png")

    window._on_batch_progress = capturing_progress
    window.load_directory(stress_dir)
    window._on_batch_progress = original_progress
    app.processEvents()
    assert window.view_state == VIEW_DATA, "压力批次导入后应回数据态"
    assert loading_captured["done"], "未捕获到真实加载帧"

    # ---- 01 主屏满数据：压力批次 210 条（分页/筛选/状态圆点/摘要条全在） ----
    grab(window, out_dir / "01-main-full.png")

    # ---- 05 步骤回放抽屉：选行 → 核查项视图（步骤账来自库内真实落账） ----
    window.table.selectRow(0)
    window.replay_drawer.show()
    window.replay_drawer.setVisible(True)
    app.processEvents()
    grab(window, out_dir / "05-replay-drawer.png")

    # ---- 06 托盘常驻态：真实提醒触发（挂起待补证据 + 预检到期）→ 状态条计数 + 菜单渲染件 ----
    batch_no = window._batch_no
    pending_ids = pending_check_ids(store, batch_no)
    tray.remind_pending_evidence(batch_no, pending_ids)
    tray.remind_precheck(batch_no, "2026-12-25")
    app.processEvents()
    grab(window, out_dir / "06-tray-statusbar.png")
    grab(tray._menu, out_dir / "06-tray-menu.png")

    # ---- 03 错态：真实路径——勾选后点「生成工单」，ITSM 凭据缺失不静默降级 ----
    window.set_view_state(VIEW_DATA)
    window._model.toggle_check(0)
    app.processEvents()
    window.on_generate_tickets()
    app.processEvents()
    assert window.view_state == VIEW_ERROR, "缺 ITSM 凭据时生成工单应切错误态"
    assert window.error_state.message_text.strip(), "错态必须含原因"
    grab(window, out_dir / "03-error.png")

    # ---- 07/08/09 四档窗口宽度：主屏不塌（1440 已截，补 1024/768/390） ----
    window.set_view_state(VIEW_DATA)
    for width, name in ((1024, "07-main-1024.png"), (768, "08-main-768.png"), (390, "09-main-390.png")):
        window.resize(width, 900 if width >= 768 else 780)
        app.processEvents()
        grab(window, out_dir / name)

    print(f"完成：{len(list(out_dir.glob('*.png')))} 张截图落盘 {out_dir.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
