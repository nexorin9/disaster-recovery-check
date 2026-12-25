# -*- coding: utf-8 -*-
"""桌面端入口：``python -m drcheck.app``。

业务接线（task 13）：启动时建本地状态库 :class:`~drcheck.state.store.Store`
与批次编排服务 :class:`~drcheck.ui.controller.BatchController` 并注入
``MainWindow``——主屏的导入 / 跑批 / 确认 / 写回 / 导出全部经控制器走业务
管线；未注入控制器时主窗口退化为骨架演示（测试口径）。

托盘常驻（task 40）：

* :func:`enable_tray_residency` —— ``setQuitOnLastWindowClosed(False)``：
  关闭主窗口不退出进程，托盘菜单「退出」（``TrayController.quit_requested``
  → ``app.quit``）才真正结束；
* 启动时初始化 :class:`~drcheck.ui.tray.TrayController` 并挂到 MainWindow
  （状态条提醒计数出口，见 ``MainWindow.attach_tray``）；
* 离屏 / 无托盘环境 ``QSystemTrayIcon`` 不可用时降级为
  「仅状态条提醒 + 日志记录」，不崩不报错（降级口径在 tray.py）。

样式在应用启动时统一装载 ``theme/theme.qss``，界面里不再出现散写色值。
"""

from __future__ import annotations

import sys

from PySide6.QtWidgets import QApplication

from .state.store import Store
from .ui import theme
from .ui.controller import BatchController
from .ui.main_window import MainWindow
from .ui.tray import TrayController


def build_app(argv=None) -> QApplication:
    """建应用并装载运行时样式。"""
    app = QApplication(list(argv) if argv is not None else sys.argv)
    app.setApplicationName("灾备切换核查")
    app.setOrganizationName("drcheck")
    theme.apply_stylesheet(app)
    return app


def enable_tray_residency(app: QApplication) -> None:
    """托盘常驻前提：关闭主窗口不退出进程（task 40）。

    退出只有两条路：托盘菜单「退出」或进程被结束。测试以本函数 +
    ``quitOnLastWindowClosed`` 标志与事件处理断言「关闭窗口后进程存活」。
    """
    app.setQuitOnLastWindowClosed(False)


def create_tray(window, **kwargs) -> TrayController:
    """建托盘控制器（app 入口与测试共用同一接线口径）。"""
    return TrayController(window=window, **kwargs)


def main(argv=None) -> int:
    app = build_app(argv)
    enable_tray_residency(app)
    store = Store()
    controller = BatchController(store)
    window = MainWindow(controller=controller, store=store)
    tray = create_tray(window)
    window.attach_tray(tray)
    tray.quit_requested.connect(app.quit)
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
