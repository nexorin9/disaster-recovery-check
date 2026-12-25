# -*- coding: utf-8 -*-
"""判定规则：六类结论的装配。

结论只有六类，且一律由确定性算子与规则装配，模型（后续接入）不参与下结论：

    达标 | 不达标 | 待补证据 | 不适用 | 阈值未配置 | 未核验

三条硬规则：
1. 阈值未配置 → 一律不判达标（且不取数，实测值不参与判定）；
2. 关键字段缺失 / 证据不可取 → 待补证据，不得降级为部分达标；
3. 不适用条目不参与判定，但在运行摘要中计数。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from ..core.errors import DrcheckError
from ..ingest.checklist_reader import CheckItem
from ..ingest.manual_reader import ManualItem
from ..ingest.snapshot_reader import read_snapshot
from .evidence import EntityRef
from .operators import op_exists, op_max_ts, op_row_count

VERDICT_PASS = "达标"
VERDICT_FAIL = "不达标"
VERDICT_MISSING = "待补证据"
VERDICT_NA = "不适用"
VERDICT_NO_THRESHOLD = "阈值未配置"
VERDICT_UNVERIFIED = "未核验"

ALL_VERDICTS = (
    VERDICT_PASS,
    VERDICT_FAIL,
    VERDICT_MISSING,
    VERDICT_NA,
    VERDICT_NO_THRESHOLD,
    VERDICT_UNVERIFIED,
)

# 结论优先级：一条手册条目下挂了多条核查项时，取最需人工处理的那一类
_PRIORITY = {
    VERDICT_MISSING: 0,
    VERDICT_FAIL: 1,
    VERDICT_NO_THRESHOLD: 2,
    VERDICT_UNVERIFIED: 3,
    VERDICT_PASS: 4,
}

# 需要绑定具体列的指标：这些指标缺列即判「待补证据（字段缺失）」
_COLUMN_METRICS = {"max_ts", "checksum"}


@dataclass
class Thresholds:
    """院内运行时阈值输入。Δ 与 ρ 由关键业务清单逐项给出，全局段只放缺省值。"""

    business_cutoff_at: datetime
    source: str
    batch_no: str
    probe_timeout_s: float = 30.0
    probe_retry: int = 3
    global_defaults: dict[str, float] = field(default_factory=dict)

    def default_for(self, metric: str) -> float | None:
        return self.global_defaults.get(metric)


def load_thresholds(path: Path) -> Thresholds:
    """读取院内阈值输入文件。缺失即报错，不以缺省值兜底。"""
    if not path.exists():
        raise DrcheckError("E_FILE_MISSING", f"阈值输入文件不存在：{path}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise DrcheckError("E_FILE_UNPARSABLE", f"阈值输入文件不是合法 JSON：{path.name}", detail=str(exc)) from exc

    cutoff_raw = str(payload.get("business_cutoff_at", "")).strip()
    if not cutoff_raw:
        raise DrcheckError("E_THRESHOLD_MISSING", "阈值输入缺 business_cutoff_at（业务截止时间）")
    cutoff = datetime.strptime(cutoff_raw, "%Y-%m-%d %H:%M:%S")
    return Thresholds(
        business_cutoff_at=cutoff,
        source=str(payload.get("source", "")),
        batch_no=str(payload.get("batch_no", "")),
        probe_timeout_s=float(payload.get("probe_timeout_s", 30)),
        probe_retry=int(payload.get("probe_retry", 3)),
        global_defaults={k: float(v) for k, v in (payload.get("global_defaults") or {}).items()},
    )


@dataclass
class CheckVerdict:
    """单条核查项（清单行）的判定结果。"""

    check_item_id: str
    verdict: str
    observed_value: str
    threshold: str
    detail: str
    evidence_lines: list[str]
    evidence_files: list[str]


@dataclass
class ManualVerdict:
    """一条手册条目的结论（多条核查项归并后的结果）。"""

    manual_item_no: str
    item_text: str
    verdict: str
    observed_value: str
    threshold: str
    detail: str
    evidence_lines: list[str]
    evidence_files: list[str]
    basis: str
    measured_at: str


def _parse_number(raw: str) -> float | None:
    try:
        return float(str(raw).strip())
    except (TypeError, ValueError):
        return None


def judge_check_item(
    item: CheckItem,
    thresholds: Thresholds,
    snapshot_dir: Path,
    measured_at: datetime | None = None,
) -> CheckVerdict:
    """对一条清单行出结论。"""
    stamp = (measured_at or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
    ref = EntityRef(item.system_code, item.env, item.table_name, item.biz_ts_column)

    # exists / checksum 不依赖数值阈值（与 kernel.py 第 7 步口径一致：
    # 「阈值未配置」不拦这两个指标；但证据不全仍一律不判达标）
    if item.metric == "exists":
        try:
            table = read_snapshot(snapshot_dir, item.table_name)
        except DrcheckError as exc:
            return CheckVerdict(
                check_item_id=item.check_item_id,
                verdict=VERDICT_MISSING,
                observed_value="",
                threshold="存在且非空",
                detail=f"快照不可取：{exc.detail or exc.title}；「未取到」与「不存在」不混判",
                evidence_lines=[EntityRef(item.system_code, item.env, item.table_name, "*").evidence(item.row_no)],
                evidence_files=["checklist.csv"],
            )
        result = op_exists(table, EntityRef(item.system_code, item.env, item.table_name, "*"))
        ok = bool(result.value)
        return CheckVerdict(
            check_item_id=item.check_item_id,
            verdict=VERDICT_PASS if ok else VERDICT_FAIL,
            observed_value=f"{'存在' if ok else '空表'}（{len(table.rows)} 行）",
            threshold="存在且非空",
            detail=f"表 {item.table_name} {result.detail}",
            evidence_lines=[result.evidence],
            evidence_files=[table.path.name],
        )

    if item.metric == "checksum":
        if not item.has_timestamp_column:
            return CheckVerdict(
                check_item_id=item.check_item_id,
                verdict=VERDICT_MISSING,
                observed_value="",
                threshold="",
                detail=f"清单第 {item.row_no} 行缺 biz_ts_column，无法绑定校验列",
                evidence_lines=[EntityRef(item.system_code, item.env, item.table_name, "").evidence(item.row_no)],
                evidence_files=["checklist.csv"],
            )
        return CheckVerdict(
            check_item_id=item.check_item_id,
            verdict=VERDICT_MISSING,
            observed_value="",
            threshold="",
            detail="checksum 缺生产侧基准（expected_checksum），证据不全，不判达标",
            evidence_lines=[ref.evidence(item.row_no)],
            evidence_files=["checklist.csv"],
        )

    # 规则 1：阈值未配置 → 不取数、不判达标
    if not item.has_threshold:
        return CheckVerdict(
            check_item_id=item.check_item_id,
            verdict=VERDICT_NO_THRESHOLD,
            observed_value="",
            threshold="",
            detail=f"清单第 {item.row_no} 行未给出 threshold_value，未取数，不参与判定",
            evidence_lines=[EntityRef(item.system_code, item.env, item.table_name, item.biz_ts_column).evidence(item.row_no)],
            evidence_files=["checklist.csv"],
        )

    # 规则 2：需要列的指标缺列 → 待补证据（字段缺失）
    if item.metric in _COLUMN_METRICS and not item.has_timestamp_column:
        return CheckVerdict(
            check_item_id=item.check_item_id,
            verdict=VERDICT_MISSING,
            observed_value="",
            threshold=item.threshold_value,
            detail=f"清单第 {item.row_no} 行缺 biz_ts_column，无法取数",
            evidence_lines=[EntityRef(item.system_code, item.env, item.table_name, "").evidence(item.row_no)],
            evidence_files=["checklist.csv"],
        )

    threshold_value = _parse_number(item.threshold_value)
    if threshold_value is None:
        return CheckVerdict(
            check_item_id=item.check_item_id,
            verdict=VERDICT_NO_THRESHOLD,
            observed_value="",
            threshold="",
            detail=f"清单第 {item.row_no} 行 threshold_value 不是数值，未取数，不参与判定",
            evidence_lines=[EntityRef(item.system_code, item.env, item.table_name, item.biz_ts_column).evidence(item.row_no)],
            evidence_files=["checklist.csv"],
        )

    try:
        table = read_snapshot(snapshot_dir, item.table_name)
    except DrcheckError as exc:
        return CheckVerdict(
            check_item_id=item.check_item_id,
            verdict=VERDICT_MISSING,
            observed_value="",
            threshold=item.threshold_value,
            detail=f"快照不可取：{exc.detail or exc.title}",
            evidence_lines=[EntityRef(item.system_code, item.env, item.table_name, item.biz_ts_column).evidence(item.row_no)],
            evidence_files=["checklist.csv"],
        )

    if item.metric == "max_ts":
        if table.column_index(item.biz_ts_column) is None:
            return CheckVerdict(
                check_item_id=item.check_item_id,
                verdict=VERDICT_MISSING,
                observed_value="",
                threshold=item.threshold_value,
                detail=f"快照 {item.table_name} 内无 {item.biz_ts_column} 列",
                evidence_lines=[ref.evidence(0)],
                evidence_files=[table.path.name],
            )
        result = op_max_ts(table, item.biz_ts_column, ref)
        if result.value is None:
            return CheckVerdict(
                check_item_id=item.check_item_id,
                verdict=VERDICT_MISSING,
                observed_value="",
                threshold=f"{threshold_value:g} 分钟",
                detail=f"快照 {item.table_name} 无可解析的 {item.biz_ts_column}（跳过 {result.skipped_rows} 行）",
                evidence_lines=[result.evidence],
                evidence_files=[table.path.name],
            )
        observed = result.value
        lag_seconds = max(0.0, (thresholds.business_cutoff_at - observed).total_seconds())
        lag_minutes = lag_seconds / 60.0
        ok = lag_minutes <= threshold_value
        return CheckVerdict(
            check_item_id=item.check_item_id,
            verdict=VERDICT_PASS if ok else VERDICT_FAIL,
            observed_value=observed.strftime("%Y-%m-%d %H:%M:%S"),
            threshold=f"{threshold_value:g} 分钟",
            detail=(
                f"最大时间戳 {observed:%Y-%m-%d %H:%M:%S}，较业务截止时间 "
                f"{thresholds.business_cutoff_at:%Y-%m-%d %H:%M:%S} 滞后 {lag_minutes:.2f} 分钟"
                f"（允许 {threshold_value:g} 分钟）"
            ),
            evidence_lines=[result.evidence],
            evidence_files=[table.path.name],
        )

    if item.metric == "row_count":
        # 行数针对整张表，不绑定具体列：证据行的列位记 *
        result = op_row_count(table, EntityRef(item.system_code, item.env, item.table_name, "*"))
        count = int(result.value)
        ok = count >= threshold_value
        return CheckVerdict(
            check_item_id=item.check_item_id,
            verdict=VERDICT_PASS if ok else VERDICT_FAIL,
            observed_value=str(count),
            threshold=f"{threshold_value:g} 行",
            detail=(
                f"表 {item.table_name} 共 {count} 行，阈值 {threshold_value:g} 行"
                + ("" if ok else f"，缺口 {int(threshold_value) - count} 行")
            ),
            evidence_lines=[result.evidence],
            evidence_files=[table.path.name],
        )

    return CheckVerdict(
        check_item_id=item.check_item_id,
        verdict=VERDICT_UNVERIFIED,
        observed_value="",
        threshold=item.threshold_value,
        detail=f"指标 {item.metric} 的算子尚未实现，本轮不判达标",
        evidence_lines=[ref.evidence(item.row_no)],
        evidence_files=["checklist.csv"],
    )


def aggregate_manual_item(
    manual: ManualItem,
    results: list[CheckVerdict],
    measured_at: datetime | None = None,
) -> ManualVerdict:
    """把一条手册条目下的多条核查项归并成一条结论。"""
    stamp = (measured_at or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
    basis = f"{manual.threshold_source}（手册第 {manual.row_no} 行）" if manual.threshold_source else f"手册第 {manual.row_no} 行"

    if not results:
        return ManualVerdict(
            manual_item_no=manual.item_no,
            item_text=manual.item_text,
            verdict=VERDICT_MISSING,
            observed_value="",
            threshold="",
            detail="关键业务清单未登记该手册条目的核查项",
            evidence_lines=[],
            evidence_files=[],
            basis=basis,
            measured_at=stamp,
        )

    ordered = sorted(results, key=lambda r: _PRIORITY.get(r.verdict, 9))
    primary = ordered[0]
    details = [f"{r.check_item_id}：{r.detail}" for r in ordered]
    return ManualVerdict(
        manual_item_no=manual.item_no,
        item_text=manual.item_text,
        verdict=primary.verdict,
        observed_value=primary.observed_value,
        threshold=primary.threshold,
        detail="；".join(details),
        evidence_lines=[line for r in ordered for line in r.evidence_lines],
        evidence_files=[name for r in ordered for name in r.evidence_files],
        basis=basis,
        measured_at=stamp,
    )
