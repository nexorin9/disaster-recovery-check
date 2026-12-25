# -*- coding: utf-8 -*-
"""测试全局配置。

界面用例走**离屏渲染**：无显示环境下也能跑，且渲染结果可复现。
"""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
