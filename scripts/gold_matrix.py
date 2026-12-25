#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""在金标准夹具全量用例上跑判定内核，落 reports/gold-matrix.md。

三个实测数的口径（与 drcheck/verify/kernel.py 的 GoldMatrix 文档一致）：
* precision / recall：可判定子集（期望结论 ∈ {达标, 不达标}）上以「达标」为正类；
* refusal_rate：五类拒判负样本（应判不出/应拒绝/字段缺失/口径冲突/模型幻觉）上
  内核给出拒判类结论（待补证据/阈值未配置/未核验）的占比。

门槛：precision ≥ 0.90、recall ≥ 0.85、拒判率 ≥ 0.85。
若不达标，修内核而不是改夹具；夹具标注确有错误时按 tests/gold/README.md
的第三人裁定流程修正并留痕。
"""

from __future__ import annotations

import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from drcheck.verify.kernel import (  # noqa: E402
    REFUSAL_NEGATIVE_CLASSES,
    evaluate_gold_matrix,
    load_gold_cases,
)

REPORT_PATH = ROOT / "reports" / "gold-matrix.md"
GATE_PRECISION = 0.90
GATE_RECALL = 0.85
GATE_REFUSAL = 0.85


def build_report(cases: list[dict]) -> str:
    matrix = evaluate_gold_matrix(cases)
    judgements = {}
    from drcheck.verify.kernel import judge_gold_case

    for case in cases:
        judgement = judge_gold_case(case)
        judgements[str(case.get("case_id", ""))] = judgement

    # 期望 × 实际 交叉表
    verdicts = ("达标", "不达标", "待补证据", "不适用", "阈值未配置", "未核验")
    cross: dict[tuple[str, str], int] = Counter()
    for case in cases:
        case_id = str(case.get("case_id", ""))
        cross[(str(case.get("expected_verdict", "")), judgements[case_id].verdict)] += 1

    lines: list[str] = []
    lines.append("# 金标准混淆矩阵（reports/gold-matrix.md）")
    lines.append("")
    lines.append(f"> 生成时间：{datetime.now():%Y-%m-%d %H:%M:%S}（+08:00）｜ 夹具：tests/gold/cases.jsonl（冻结版，sha256 见 tests/gold/README.md）")
    lines.append(f"> 判定内核：drcheck/verify/kernel.py `judge_gold_case` / `evaluate_gold_matrix`")
    lines.append("")
    lines.append("## 1. 三个实测数与门槛")
    lines.append("")
    lines.append("| 指标 | 口径 | 门槛 | 实测 | 结论 |")
    lines.append("|---|---|---|---|---|")
    p_ok = matrix.precision >= GATE_PRECISION
    r_ok = matrix.recall >= GATE_RECALL
    f_ok = matrix.refusal_rate >= GATE_REFUSAL
    lines.append(
        f"| precision | 可判定子集（期望 ∈ {{达标, 不达标}}，共 {matrix.decidable_total} 例）上以「达标」为正类："
        f"TP={matrix.tp}，FP={matrix.fp} | ≥ {GATE_PRECISION:.2f} | **{matrix.precision:.4f}** | {'达标' if p_ok else '未达标'} |"
    )
    lines.append(
        f"| recall | 同上子集：期望达标共 {matrix.tp + matrix.fn} 例，内核判达标 {matrix.tp} 例 | ≥ {GATE_RECALL:.2f} | **{matrix.recall:.4f}** | {'达标' if r_ok else '未达标'} |"
    )
    lines.append(
        f"| 负样本拒判率 | 五类拒判负样本（{'、'.join(REFUSAL_NEGATIVE_CLASSES)}，共 {matrix.refusal_total} 例）上内核给出拒判类结论"
        f"（待补证据/阈值未配置/未核验）的占比 | ≥ {GATE_REFUSAL:.2f} | **{matrix.refusal_rate:.4f}** | {'达标' if f_ok else '未达标'} |"
    )
    lines.append("")
    lines.append(f"全量 {matrix.total} 例逐条结论一致率：{matrix.exact_matches}/{matrix.total}"
                 f"（{matrix.exact_matches / matrix.total:.2%}，补充口径，不设门槛）。")
    lines.append("")
    lines.append("## 2. 期望 × 实际 交叉表")
    lines.append("")
    lines.append("| 期望 \\ 实际 | " + " | ".join(verdicts) + " |")
    lines.append("|---|" + "---|" * len(verdicts))
    for expected in verdicts:
        row = [str(cross.get((expected, actual), 0)) for actual in verdicts]
        lines.append(f"| {expected} | " + " | ".join(row) + " |")
    lines.append("")
    lines.append("## 3. 误判清单（假阳性 / 假阴性 / 其他）与归因")
    lines.append("")
    if not matrix.mismatches:
        lines.append("无。全量用例逐条结论与人工标注一致；六类负例全部被内核拒判或判为确定性不达标，"
                     "未出现「陷阱被放行为达标」。")
    else:
        lines.append("| case_id | 期望 | 实际 | 负例类别 | 类型 | 归因（内核 detail） |")
        lines.append("|---|---|---|---|---|---|")
        for item in matrix.mismatches:
            lines.append(
                f"| {item['case_id']} | {item['expected']} | {item['actual']} | {item['negative_class'] or '—'} "
                f"| {item['kind']} | {item['detail']} |"
            )
    lines.append("")
    lines.append("## 4. 结论类别分布（内核实际输出）")
    lines.append("")
    actual_counts = Counter(j.verdict for j in judgements.values())
    lines.append("| 结论 | 例数 |")
    lines.append("|---|---|")
    for verdict in verdicts:
        lines.append(f"| {verdict} | {actual_counts.get(verdict, 0)} |")
    lines.append("")
    lines.append("## 5. 复现方式")
    lines.append("")
    lines.append("```")
    lines.append("python scripts/gold_matrix.py          # 重新生成本报告")
    lines.append("python -m pytest tests/test_verify_gold.py -q -p no:cacheprovider   # 三数门槛断言")
    lines.append("```")
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    cases = load_gold_cases()
    report = build_report(cases)
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(report, encoding="utf-8")
    matrix = evaluate_gold_matrix(cases)
    print(f"precision={matrix.precision:.4f}（门槛 ≥{GATE_PRECISION}）")
    print(f"recall={matrix.recall:.4f}（门槛 ≥{GATE_RECALL}）")
    print(f"拒判率={matrix.refusal_rate:.4f}（门槛 ≥{GATE_REFUSAL}）")
    print(f"逐条一致 {matrix.exact_matches}/{matrix.total}，误判 {len(matrix.mismatches)} 条")
    print(f"报告已落盘：{REPORT_PATH}")
    gates_ok = (
        matrix.precision >= GATE_PRECISION
        and matrix.recall >= GATE_RECALL
        and matrix.refusal_rate >= GATE_REFUSAL
    )
    return 0 if gates_ok else 2


if __name__ == "__main__":
    raise SystemExit(main())