# -*- coding: utf-8 -*-
"""基准对比入口（task 6）：人工口径基线 vs 本产品端到端（run_batch）。

复现命令（产品根目录执行）：

    python -m bench.benchmark --out reports/benchmark.json

口径固定（task 6 要求）：

* 同一批核查项：bench/samples/（48 条，≥40；3 库 9 表 12 时间戳列）；
* 同一套阈值：bench/samples/thresholds.json；
* 同一份结论口径：达标 / 不达标 / 待补证据 / 阈值未配置（人工基线独立实现，
  见 bench/manual_baseline.py，不 import drcheck 判定代码）；
* 本产品侧为**真实测量**的端到端墙钟耗时（run_batch 全路径：解析 → 取数 → 判定 → 落结论表）；
* 人工侧 40 分钟/批为 spec §1 现场现状的**经验推断 / 待实测**取值，按同批条数折算；
  人工基线脚本自身的机器耗时只作次要参考，不得冒充人工耗时。

产出 report.json：规模、两侧耗时、结论分布、逐条差异清单与差异说明。
判定结论字段两次运行必须一致；耗时字段允许波动。
"""

from __future__ import annotations

import argparse
import json
import tempfile
import time
from pathlib import Path

from . import make_samples
from .manual_baseline import ManualBaseline

PRODUCT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SAMPLES = PRODUCT_ROOT / "bench" / "samples"
DEFAULT_OUT = PRODUCT_ROOT / "reports" / "benchmark.json"


def _verdict_counts(results: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in results:
        counts[item["verdict"]] = counts.get(item["verdict"], 0) + 1
    return counts


def run_benchmark(sample_dir: Path, out_path: Path) -> dict:
    """跑一次完整对比，返回 report dict（并落盘 JSON）。"""
    # ---- 样本就绪（缺失时按固定种子确定性生成；已提交则直接使用） ----
    needed = [sample_dir / "checklist.csv", sample_dir / "manual_bench.xlsx", sample_dir / "thresholds.json"]
    if not all(p.exists() for p in needed):
        make_samples.generate(sample_dir)

    # ---- 本产品端到端（run_batch 全路径，真实测量） ----
    from drcheck.batch import run_batch
    from drcheck.ingest.checklist_reader import read_checklist

    out_dir = Path(tempfile.mkdtemp(prefix="bench-out-"))
    started = time.perf_counter()
    batch_result = run_batch(sample_dir, out_dir)
    wall_ms = (time.perf_counter() - started) * 1000.0

    checklist = read_checklist(sample_dir / "checklist.csv")
    n_items = len(checklist.items)
    item_no_to_check = {item.manual_item_no: item.check_item_id for item in checklist.items}
    product_by_item = {
        item_no_to_check.get(v.manual_item_no, v.manual_item_no): {
            "verdict": v.verdict,
            "observed_value": v.observed_value,
        }
        for v in batch_result.verdicts
    }
    product_verdict_counts = _verdict_counts(
        [{"verdict": v.verdict} for v in batch_result.verdicts]
    )

    # ---- 人工口径基线（独立实现，逐表打开快照 → 看最大时间戳 → 人工比阈值） ----
    baseline = ManualBaseline(sample_dir)
    baseline_results, baseline_machine_s = baseline.run()
    baseline_by_item = {item["check_item_id"]: item for item in baseline_results}
    baseline_verdict_counts = _verdict_counts(baseline_results)
    human_estimate = baseline.human_estimate(n_items)

    # ---- 逐条比对（同一批核查项、同一结论口径） ----
    diffs: list[dict] = []
    for item in checklist.items:
        product = product_by_item.get(item.check_item_id)
        human = baseline_by_item.get(item.check_item_id)
        if product is None or human is None:
            diffs.append({
                "check_item_id": item.check_item_id,
                "type": "缺项",
                "detail": f"产品结论存在={product is not None}，人工基线存在={human is not None}",
            })
            continue
        if product["verdict"] != human["verdict"] or product["observed_value"] != human["observed_value"]:
            diffs.append({
                "check_item_id": item.check_item_id,
                "type": "结论或实测值差异",
                "product_verdict": product["verdict"],
                "human_verdict": human["verdict"],
                "product_observed": product["observed_value"],
                "human_observed": human["observed_value"],
            })

    missing_evidence_items = [
        item["check_item_id"] for item in baseline_results if item["verdict"] == "待补证据"
    ]

    report = {
        "schema_version": 1,
        "scale": {
            "check_items": n_items,
            "systems": len(make_samples.SYSTEM_TABLES),
            "tables": len(make_samples.ALL_TABLES),
            "ts_columns": len(make_samples.TS_COLUMNS),
            "missing_snapshot_table": make_samples.MISSING_SNAPSHOT_TABLE,
        },
        "product_end_to_end": {
            "entry": "drcheck.batch.run_batch（解析 → 文件投递取数 → 确定性判定 → 落结论表）",
            "wall_ms": round(wall_ms, 3),
            "per_item_avg_ms": round(wall_ms / n_items, 6) if n_items else 0.0,
            "verdict_counts": product_verdict_counts,
            "run_summary_elapsed_ms": batch_result.summary_obj.elapsed_ms if batch_result.summary_obj else None,
            "measurement": "真实测量（墙钟）",
        },
        "manual_baseline": {
            "implementation": "bench/manual_baseline.py（独立实现，不 import drcheck 判定代码）",
            "human_batch_minutes": human_estimate["batch_minutes"],
            "human_per_item_seconds": round(human_estimate["per_item_seconds"], 4),
            "human_estimate_note": human_estimate["note"],
            "human_estimate_basis": human_estimate["basis"],
            "machine_elapsed_ms": round(baseline_machine_s * 1000.0, 3),
            "machine_elapsed_note": "人工基线脚本的机器耗时（次要参考，非人工耗时，非实测人工数字）",
            "actions": {
                "tables_opened": baseline.tables_opened,
                "max_ts_checked": baseline.max_ts_checked,
                "thresholds_compared": baseline.thresholds_compared,
            },
            "verdict_counts": baseline_verdict_counts,
        },
        "comparison": {
            "items": n_items,
            "verdict_and_observed_diffs": len(diffs),
            "diffs": diffs,
            "missing_evidence_handled": (
                f"待补证据 {len(missing_evidence_items)} 项（{', '.join(missing_evidence_items)}）："
                "人工口径与产品口径一致——不出结论、挂起列原因（快照缺失/空表无时间戳/checksum 缺生产侧基准），"
                "不得静默判达标"
            ),
            "diff_explanation": (
                "零差异：两侧同一批核查项、同一套阈值、同一份结论口径；"
                "差异仅可能来自口径不一致，本样本对齐口径下逐条结论与实测值完全一致"
                if not diffs else
                f"存在 {len(diffs)} 条差异，逐条列于 diffs，需核对口径后解释"
            ),
        },
        "headline": {
            "row": "40 分钟/批（经验推断 / 待实测） → 本产品端到端实测 {:.3f} 秒/批".format(wall_ms / 1000.0),
            "note": (
                "spec §3 验收承诺为「3 分钟内拿到逐条结论」；本产品实测远快于该上限，"
                "如实写实测值，不凑数到 3 分钟"
            ),
        },
        "reproduce": "python -m bench.benchmark --out reports/benchmark.json",
    }

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="人工口径基线 vs 本产品端到端基准对比（task 6）")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="报告 JSON 落盘路径（默认 reports/benchmark.json）")
    parser.add_argument("--samples", default=str(DEFAULT_SAMPLES), help="基准样本目录（默认 bench/samples/）")
    args = parser.parse_args(argv)
    report = run_benchmark(Path(args.samples), Path(args.out))
    product = report["product_end_to_end"]
    human = report["manual_baseline"]
    comparison = report["comparison"]
    print(
        "基准对比完成：{} 条核查项 · 产品端到端实测 {:.3f} 秒（每条 {:.3f} 毫秒）· "
        "人工基线 {:.0f} 分钟/批（{}）· 逐条差异 {} 条 · 报告 {}".format(
            comparison["items"],
            product["wall_ms"] / 1000.0,
            product["per_item_avg_ms"],
            human["human_batch_minutes"],
            human["human_estimate_note"],
            comparison["verdict_and_observed_diffs"],
            args.out,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())