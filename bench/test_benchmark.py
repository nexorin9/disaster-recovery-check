# -*- coding: utf-8 -*-
"""基准对比可复现性守门（task 6）。

断言：
* ``python -m bench.benchmark`` 退出码 0；
* 两次运行的 report 关键数字一致：判定结论字段（两侧结论分布 + 逐条差异）必须相同，
  耗时字段允许波动；
* 人工基线模块独立性：bench/manual_baseline.py 源码不得 import drcheck
  （否则不是基线）。
"""

from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path

from bench.benchmark import main as benchmark_main
from bench.manual_baseline import ManualBaseline  # noqa: F401  （仅用于存在性检查）

PRODUCT_ROOT = Path(__file__).resolve().parent.parent
BASELINE_SOURCE = PRODUCT_ROOT / "bench" / "manual_baseline.py"


def _run_once(out_name: str) -> dict:
    out_path = Path(tempfile.gettempdir()) / out_name
    code = benchmark_main(["--out", str(out_path)])
    assert code == 0, "bench 命令退出码必须为 0"
    return json.loads(out_path.read_text(encoding="utf-8"))


def test_baseline_module_never_imports_drcheck():
    """人工基线独立实现：源码中不得出现 drcheck 的 import（注释提及不算）。"""
    source = BASELINE_SOURCE.read_text(encoding="utf-8")
    offenders = [
        line
        for line in source.splitlines()
        if re.match(r"\s*(import|from)\s+drcheck\b", line)
    ]
    assert offenders == [], f"人工基线不得调用 drcheck 代码：{offenders}"


def test_benchmark_reproducible_verdict_fields():
    first = _run_once("bench-repro-1.json")
    second = _run_once("bench-repro-2.json")
    # 判定结论字段必须一致（耗时字段允许波动）
    assert first["product_end_to_end"]["verdict_counts"] == second["product_end_to_end"]["verdict_counts"]
    assert first["manual_baseline"]["verdict_counts"] == second["manual_baseline"]["verdict_counts"]
    assert first["comparison"]["verdict_and_observed_diffs"] == second["comparison"]["verdict_and_observed_diffs"]
    assert first["comparison"]["diffs"] == second["comparison"]["diffs"]
    assert first["scale"] == second["scale"]
    # 同批条数、阈值与结论口径固定
    assert first["scale"]["check_items"] >= 40
    assert first["manual_baseline"]["human_batch_minutes"] == 40.0