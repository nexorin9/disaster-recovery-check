# -*- coding: utf-8 -*-
"""基准对比包（task 6）：人工口径基线 vs 本产品端到端。

包含：
* ``make_samples``  —— 确定性基准样本生成（固定种子，可重跑）；
* ``manual_baseline`` —— 人工口径基线脚本（独立实现，**不 import drcheck**）；
* ``benchmark``     —— 对比入口（``python -m bench.benchmark --out reports/benchmark.json``）。
"""

from __future__ import annotations