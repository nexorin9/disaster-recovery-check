# -*- coding: utf-8 -*-
"""批次跑批：把投送材料跑成逐条结论与结论表。

主路径（一次调用内顺序完成，不依赖界面）：
    切换手册 + 关键业务清单 + 院内阈值  →  取数适配（文件投递）  →  确定性判定  →  out/verdicts.csv
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .core.errors import DrcheckError
from .core.logging_setup import batch_context, get_logger
from .core.run_summary import RunSummary
from .ingest.checklist_reader import ChecklistReadResult, read_checklist
from .ingest.manual_reader import ManualReadResult, read_manual
from .verify.verdict import (
    ALL_VERDICTS,
    ManualVerdict,
    Thresholds,
    aggregate_manual_item,
    judge_check_item,
    load_thresholds,
)

VERDICT_CSV_HEADER = [
    "手册条目号",
    "条目内容",
    "结论",
    "实测值",
    "阈值",
    "说明",
    "证据行",
    "证据来源文件",
    "依据出处",
    "实测时刻",
]


@dataclass
class BatchInputs:
    """一次跑批用到的材料路径。"""

    manual_path: Path
    checklist_path: Path
    thresholds_path: Path
    snapshot_dir: Path


@dataclass
class BatchResult:
    verdicts: list[ManualVerdict]
    summary: dict[str, object] = field(default_factory=dict)
    issues: list[str] = field(default_factory=list)
    summary_obj: RunSummary | None = None


def resolve_inputs(sample_dir: Path) -> BatchInputs:
    """在投送目录里定位四类材料，缺件即报错（不静默跳过）。"""
    if not sample_dir.exists():
        raise DrcheckError("E_FILE_MISSING", f"投送目录不存在：{sample_dir}")

    manual_candidates = sorted(sample_dir.glob("*.xlsx"))
    if not manual_candidates:
        raise DrcheckError("E_FILE_MISSING", f"投送目录内未找到切换手册（xlsx）：{sample_dir}")

    checklist_candidates = sorted(sample_dir.glob("*.csv"))
    if not checklist_candidates:
        raise DrcheckError("E_FILE_MISSING", f"投送目录内未找到关键业务清单（csv）：{sample_dir}")

    thresholds_path = sample_dir / "thresholds.json"
    if not thresholds_path.exists():
        raise DrcheckError("E_THRESHOLD_MISSING", f"投送目录内未找到院内阈值输入：{thresholds_path.name}")

    return BatchInputs(
        manual_path=manual_candidates[0],
        checklist_path=checklist_candidates[0],
        thresholds_path=thresholds_path,
        snapshot_dir=sample_dir / "snapshots",
    )


def run_batch(sample_dir: Path, out_dir: Path, batch_no: str | None = None) -> BatchResult:
    """跑一次批次，返回结论列表并把结论表写到 out_dir/verdicts.csv。"""
    logger = get_logger("batch")
    started = datetime.now()
    started_ms = started.timestamp()
    inputs = resolve_inputs(sample_dir)
    thresholds: Thresholds = load_thresholds(inputs.thresholds_path)
    manual_result: ManualReadResult = read_manual(inputs.manual_path)
    checklist_result: ChecklistReadResult = read_checklist(inputs.checklist_path)

    grouped: dict[str, list] = {}
    for check_item in checklist_result.items:
        grouped.setdefault(check_item.manual_item_no, []).append(check_item)

    measured_at = datetime.now()
    verdicts: list[ManualVerdict] = []
    not_applicable = 0
    missing_anchor = 0
    batch_no = batch_no or thresholds.batch_no

    for manual_item in manual_result.items:
        if not manual_item.has_anchor:
            missing_anchor += 1
            continue
        if not manual_item.is_applicable:
            not_applicable += 1
            continue
        with batch_context(batch_no=batch_no, check_item_id=manual_item.item_no):
            results = [
                judge_check_item(check_item, thresholds, inputs.snapshot_dir, measured_at)
                for check_item in grouped.get(manual_item.item_no, [])
            ]
        verdicts.append(aggregate_manual_item(manual_item, results, measured_at))

    counts = {verdict: 0 for verdict in ALL_VERDICTS}
    for verdict in verdicts:
        counts[verdict.verdict] = counts.get(verdict.verdict, 0) + 1

    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "verdicts.csv"
    with out_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(VERDICT_CSV_HEADER)
        for verdict in verdicts:
            writer.writerow(
                [
                    verdict.manual_item_no,
                    verdict.item_text,
                    verdict.verdict,
                    verdict.observed_value,
                    verdict.threshold,
                    verdict.detail,
                    " | ".join(verdict.evidence_lines),
                    " | ".join(dict.fromkeys(verdict.evidence_files)),
                    verdict.basis,
                    verdict.measured_at,
                ]
            )

    issues = list(manual_result.issues) + list(checklist_result.issues)
    summary: dict[str, object] = {
        "batch_no": batch_no or thresholds.batch_no,
        "manual_items": len(manual_result.items),
        "judged_items": len(verdicts),
        "not_applicable_items": not_applicable,
        "missing_anchor_rows": missing_anchor,
        "skipped_empty_rows": manual_result.skipped_empty_rows,
        "checklist_items": len(checklist_result.items),
        "verdict_counts": counts,
        "manual_encoding": "xlsx",
        "checklist_encoding": checklist_result.encoding,
        "thresholds_source": thresholds.source,
        "out_file": str(out_path),
    }

    # 运行摘要（task 45）：明细进日志，摘要落盘 out/summary.json 并可由 CLI 打印
    run_summary = RunSummary(
        batch_no=str(summary["batch_no"]),
        started_at=started.strftime("%Y-%m-%d %H:%M:%S"),
        ended_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        elapsed_ms=int((datetime.now().timestamp() - started_ms) * 1000),
        total_check_items=len(checklist_result.items),
        verdict_counts=counts,
        pending_evidence_count=counts.get("待补证据", 0),
        threshold_unset_count=counts.get("阈值未配置", 0),
        issues=issues,
        out_file=str(out_path),
    )
    run_summary.save_json(out_dir / "summary.json")
    logger.info(
        "批次完成：核查项 %d 条，结论分布 %s，挂起 %d 项，耗时 %d ms",
        run_summary.total_check_items,
        run_summary.verdict_counts,
        run_summary.pending_evidence_count,
        run_summary.elapsed_ms,
    )
    return BatchResult(verdicts=verdicts, summary=summary, issues=issues, summary_obj=run_summary)
