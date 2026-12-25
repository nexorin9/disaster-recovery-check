# -*- coding: utf-8 -*-
"""结论报告导出（task id 35 · M6 写回层）：《灾备切换演练结论》xlsx / csv。

报告**固定六节**（spec §3 工作闭环、§5 安全审计；交检查组与内审留档）：

    一、演练批次信息 / 二、逐条核查结论 / 三、待补证据项 /
    四、口径冲突项 / 五、未决阈值清单 / 六、签署位

逐条结论带实测值、证据行、手册条目号、依据出处；签署位三要素
（演练负责人 + 复核人 + 日期）。

硬规则：

* 待补证据项与未决阈值**单列成节并计数**，不与达标项混在一起；
* 口径冲突项消费 :mod:`drcheck.verify.conflicts` 的 ConflictRegistry
  （ConflictFinding 清单，含未裁定挂起依据）；
* 未决阈值清单消费 :mod:`drcheck.verify.thresholds` 的来源留痕
  （阈值未配置的核查项列出：清单阈值空 + 运行时阈值字段未配置 + 步骤账
  ``<阈值解析>`` 留痕步骤的来源文件/行号）；
* 报告只写实测值与证据，**不写模型推断的定性结论，不含任何临床诊断或治疗
  建议**——导出前对全文做禁用词预检，命中即拒（``E_WRITEBACK_CONTENT_FORBIDDEN``，
  未登记字符串码，交主 Agent 登记）。

adapt 取舍（github_ref）：源导出入口薄——``cli.py`` 是交互向导、
``agents.py:892 save`` / ``:970 to_dict`` 导出的是代码工件
（agent.json / prompts.yaml / tools/*.py）。确认了「结构化文件 + 显式字段
契约序列化」（``serialization.py:SafeSerializer`` 的 to_json_safe 纪律：
逐字段显式映射、默认不 pickle）的做法；改写为面向检查组的固定分节结论报告
（xlsx / csv 单文件、节标题成行），入口为函数 :func:`export_conclusion_report`，
CLI / UI 接线留主 Agent（cli.py 与 ui 在本任务禁区）。
"""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable

from ..core.errors import DrcheckError
from ..exec.step_ledger import mask_secret
from ..verify.conflicts import ConflictFinding
from ..verify.thresholds import THRESHOLD_LEDGER_PREFIX
from ..verify.verdict import (
    VERDICT_FAIL,
    VERDICT_MISSING,
    VERDICT_NO_THRESHOLD,
    VERDICT_PASS,
    VERDICT_UNVERIFIED,
    CheckVerdict,
)
from .itsm_client import E_WRITEBACK_CONTENT_FORBIDDEN, FORBIDDEN_CONTENT_WORDS

if TYPE_CHECKING:  # 运行期不 import batch（避免与并行代理的 exec 改动耦合）
    from ..batch import BatchResult
    from ..ingest.checklist_reader import CheckItem
    from ..state.store import Store
    from ..verify.thresholds import ResolvedThresholds

# ---------------------------------------------------------------------------
# 报告骨架常量
# ---------------------------------------------------------------------------

REPORT_TITLE = "灾备切换演练结论报告"

SECTION_BATCH_INFO = "一、演练批次信息"
SECTION_CHECK_VERDICTS = "二、逐条核查结论"
SECTION_PENDING_EVIDENCE = "三、待补证据项"
SECTION_CONFLICTS = "四、口径冲突项"
SECTION_UNRESOLVED_THRESHOLDS = "五、未决阈值清单"
SECTION_SIGNATURE = "六、签署位"

#: 固定六节（顺序即报告节序；测试锁标题齐全）。
ALL_SECTIONS: tuple[str, ...] = (
    SECTION_BATCH_INFO,
    SECTION_CHECK_VERDICTS,
    SECTION_PENDING_EVIDENCE,
    SECTION_CONFLICTS,
    SECTION_UNRESOLVED_THRESHOLDS,
    SECTION_SIGNATURE,
)

#: 签署位三要素（演练负责人 + 复核人 + 日期）。
SIGNATURE_ELEMENTS: tuple[str, ...] = ("演练负责人", "复核人", "日期")

COUNT_ROW_PREFIX = "计数："

# 结论归并优先级（与 verify/verdict.py 的 _PRIORITY 同口径：最需人工处理的在前）
_VERDICT_PRIORITY = {
    VERDICT_MISSING: 0,
    VERDICT_FAIL: 1,
    VERDICT_NO_THRESHOLD: 2,
    VERDICT_UNVERIFIED: 3,
    VERDICT_PASS: 4,
}


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------------------
# 报告行结构
# ---------------------------------------------------------------------------

VERDICT_COLUMNS = (
    "手册条目号", "条目内容", "结论", "实测值", "阈值", "说明",
    "证据行", "证据来源文件", "依据出处", "实测时刻", "核查项id",
)

CHECK_COLUMNS = (
    "核查项id", "手册条目号", "系统.环境.表", "指标", "阈值取值", "阈值来源",
    "结论", "实测值", "说明", "证据行", "确认状态", "工单号",
)

PENDING_COLUMNS = (
    "核查项id", "手册条目号", "系统.环境.表", "缺失/待补原因", "证据行", "阈值来源",
)

CONFLICT_COLUMNS = (
    "冲突编号", "核查项id", "字段", "冲突类型",
    "取值A（单位/来源）", "取值B（单位/来源）", "状态", "说明",
)

THRESHOLD_COLUMNS = (
    "核查项id", "手册条目号", "系统.环境.表", "指标",
    "未配置阈值字段", "来源留痕", "说明",
)


@dataclass
class ReportVerdictRow:
    """逐条核查结论的一行（手册条目粒度，与 run_batch 结论同口径）。"""

    manual_item_no: str
    item_text: str
    verdict: str
    observed_value: str = ""
    threshold: str = ""
    detail: str = ""
    evidence_lines: list[str] = field(default_factory=list)
    evidence_files: list[str] = field(default_factory=list)
    basis: str = ""
    measured_at: str = ""
    check_item_ids: list[str] = field(default_factory=list)

    def as_row(self) -> list[str]:
        return [
            self.manual_item_no,
            self.item_text,
            self.verdict,
            self.observed_value,
            self.threshold,
            self.detail,
            " | ".join(self.evidence_lines),
            " | ".join(dict.fromkeys(self.evidence_files)),
            self.basis,
            self.measured_at,
            "、".join(self.check_item_ids),
        ]


@dataclass
class ReportCheckRow:
    """核查项的一行（核查项粒度）：供待补证据 / 未决阈值分节与结论↔工单反查。"""

    check_item_id: str
    manual_item_no: str = ""
    system_code: str = ""
    env: str = ""
    table_name: str = ""
    metric: str = ""
    threshold_value: str = ""
    threshold_source: str = ""
    verdict: str = ""
    observed_value: str = ""
    detail: str = ""
    evidence_lines: list[str] = field(default_factory=list)
    confirmed: bool = False
    ticket_id: str = ""

    @property
    def entity(self) -> str:
        return f"{self.system_code}.{self.env}.{self.table_name}"

    def as_row(self) -> list[str]:
        return [
            self.check_item_id,
            self.manual_item_no,
            self.entity,
            self.metric,
            self.threshold_value,
            self.threshold_source,
            self.verdict,
            self.observed_value,
            self.detail,
            " | ".join(self.evidence_lines),
            "已确认" if self.confirmed else "未确认",
            self.ticket_id,
        ]


@dataclass
class ThresholdRow:
    """未决阈值清单的一行：阈值未配置的核查项 + 来源留痕。"""

    check_item_id: str
    manual_item_no: str = ""
    entity: str = ""
    metric: str = ""
    missing_fields: list[str] = field(default_factory=list)
    source_text: str = ""
    detail: str = ""

    def as_row(self) -> list[str]:
        return [
            self.check_item_id,
            self.manual_item_no,
            self.entity,
            self.metric,
            "、".join(self.missing_fields),
            self.source_text,
            self.detail,
        ]


def _conflict_side_row(value: float, unit: str, source_file: str, source_line: int) -> str:
    return f"{value:g}{unit}（{source_file or '-'} 第 {source_line} 行）"


@dataclass
class ReportInput:
    """一份报告的全部输入：批次信息 + 三种粒度的行 + 冲突与未决阈值。"""

    batch_no: str
    owner: str = ""
    drill_date: str = ""
    batch_status: str = ""
    generated_at: str = ""
    verdict_rows: list[ReportVerdictRow] = field(default_factory=list)
    check_rows: list[ReportCheckRow] = field(default_factory=list)
    conflict_findings: list[ConflictFinding] = field(default_factory=list)
    threshold_rows: list[ThresholdRow] = field(default_factory=list)
    notes: str = ""


# ---------------------------------------------------------------------------
# 行构造器
# ---------------------------------------------------------------------------


def verdict_rows_from_batch_result(result: "BatchResult") -> list[ReportVerdictRow]:
    """把 run_batch 的结论列表映射为报告行（手册条目粒度）。"""
    rows: list[ReportVerdictRow] = []
    for verdict in result.verdicts:
        rows.append(
            ReportVerdictRow(
                manual_item_no=verdict.manual_item_no,
                item_text=verdict.item_text,
                verdict=verdict.verdict,
                observed_value=verdict.observed_value,
                threshold=verdict.threshold,
                detail=verdict.detail,
                evidence_lines=list(verdict.evidence_lines),
                evidence_files=list(verdict.evidence_files),
                basis=verdict.basis,
                measured_at=verdict.measured_at,
            )
        )
    return rows


def check_rows_from_judgments(
    judgments: Iterable[CheckVerdict],
    checklist: Iterable["CheckItem"],
    *,
    confirmed_map: dict[str, bool] | None = None,
    ticket_map: dict[str, str] | None = None,
) -> list[ReportCheckRow]:
    """把判定层产出（CheckVerdict）+ 清单行映射为核查项粒度报告行。"""
    items_by_id = {item.check_item_id: item for item in checklist}
    rows: list[ReportCheckRow] = []
    for judgment in judgments:
        item = items_by_id.get(judgment.check_item_id)
        rows.append(
            ReportCheckRow(
                check_item_id=judgment.check_item_id,
                manual_item_no=item.manual_item_no if item else "",
                system_code=item.system_code if item else "",
                env=item.env if item else "",
                table_name=item.table_name if item else "",
                metric=item.metric if item else "",
                threshold_value=item.threshold_value if item else "",
                threshold_source=item.threshold_source if item else "",
                verdict=judgment.verdict,
                observed_value=judgment.observed_value,
                detail=judgment.detail,
                evidence_lines=list(judgment.evidence_lines),
                confirmed=bool((confirmed_map or {}).get(judgment.check_item_id, False)),
                ticket_id=str((ticket_map or {}).get(judgment.check_item_id, "")),
            )
        )
    return rows


def threshold_rows_from_check_rows(check_rows: Iterable[ReportCheckRow]) -> list[ThresholdRow]:
    """由核查项行派生未决阈值清单：清单阈值取值（threshold_value）为空即未配置。

    运行时阈值字段的来源留痕（``<阈值解析>`` 步骤账 / ResolvedThresholds）由
    :func:`report_input_from_store` 补充；本函数是无状态库时的最小口径。
    """
    rows: list[ThresholdRow] = []
    for row in check_rows:
        if not str(row.threshold_value).strip():
            rows.append(
                ThresholdRow(
                    check_item_id=row.check_item_id,
                    manual_item_no=row.manual_item_no,
                    entity=row.entity,
                    metric=row.metric,
                    missing_fields=["threshold_value"],
                    source_text=row.threshold_source or "（未记来源）",
                    detail="清单阈值未配置：未取数，不判达标；由院内演练方案给出允许值后重跑",
                )
            )
    return rows


def report_input_from_batch_result(
    result: "BatchResult",
    check_rows: Iterable[ReportCheckRow],
    *,
    batch_no: str = "",
    owner: str = "",
    drill_date: str = "",
    batch_status: str = "",
    conflict_findings: list[ConflictFinding] | None = None,
    generated_at: str = "",
) -> ReportInput:
    """run_batch 产物 → 报告输入（无状态库路径；计数与批次实际对齐）。"""
    rows = list(check_rows)
    summary: dict[str, Any] = getattr(result, "summary", {}) or {}
    return ReportInput(
        batch_no=batch_no or str(summary.get("batch_no", "")),
        owner=owner,
        drill_date=drill_date,
        batch_status=batch_status or "（未落库）",
        generated_at=generated_at or _now(),
        verdict_rows=verdict_rows_from_batch_result(result),
        check_rows=rows,
        conflict_findings=list(conflict_findings or []),
        threshold_rows=threshold_rows_from_check_rows(rows),
        notes=str(summary.get("thresholds_source", "")),
    )


def report_input_from_store(
    store: "Store",
    batch_no: str,
    *,
    conflict_findings: list[ConflictFinding] | None = None,
    resolved_thresholds: dict[str, "ResolvedThresholds"] | None = None,
    generated_at: str = "",
) -> ReportInput:
    """状态库 → 报告输入（生产路径：结论 / 确认位 / 工单回执 / 阈值留痕全取自库内）。"""
    batch = store.require_batch(batch_no)  # 不存在 → E_BATCH_NOT_FOUND
    manual_by_no = {item.item_no: item for item in store.list_manual_items(batch_no)}
    receipts_by_item: dict[str, list] = {}
    for receipt in store.list_receipts(batch_no):
        receipts_by_item.setdefault(receipt.check_item_id, []).append(receipt)

    check_rows: list[ReportCheckRow] = []
    threshold_rows: list[ThresholdRow] = []
    for item in store.list_check_items(batch_no):
        cid = item.check_item_id
        measurements = store.list_measurements(batch_no, cid)
        latest = measurements[-1] if measurements else None
        evidence = [row.evidence_line for row in store.list_evidence(batch_no, cid)]
        receipts = receipts_by_item.get(cid, [])
        manual = manual_by_no.get(item.manual_item_no)
        row = ReportCheckRow(
            check_item_id=cid,
            manual_item_no=item.manual_item_no,
            system_code=item.system_code,
            env=item.env,
            table_name=item.table_name,
            metric=item.metric,
            threshold_value=item.threshold_value,
            threshold_source=item.threshold_source,
            verdict=item.verdict,
            observed_value=latest.observed_value if latest else "",
            detail=item.issues,
            evidence_lines=evidence,
            confirmed=bool(item.confirmed),
            ticket_id=receipts[-1].ticket_id if receipts else "",
        )
        check_rows.append(row)

        # 未决阈值：清单阈值空 + 运行时阈值字段未配置（来源留痕）。
        missing: list[str] = []
        if not str(item.threshold_value).strip():
            missing.append("threshold_value")
        source_text = item.threshold_source or "（未记来源）"
        resolved = (resolved_thresholds or {}).get(cid)
        if resolved is not None:
            for name in resolved.missing_fields:
                if name not in missing:
                    missing.append(name)
            if resolved.missing_fields:
                first_field = resolved.fields.get(resolved.missing_fields[0])
                if first_field is not None and first_field.source is not None:
                    source_text = first_field.source.describe()
        # 步骤账中的阈值留痕步骤（record_thresholds_to_ledger 写入，前缀识别）。
        for step in store.list_steps(batch_no, cid):
            if not str(step.sql_text).startswith(THRESHOLD_LEDGER_PREFIX):
                continue
            try:
                params = json.loads(step.params or "{}")
            except ValueError:
                params = {}
            field_name = str(step.sql_text)[len(THRESHOLD_LEDGER_PREFIX):].strip()
            field_name = field_name.rsplit(".", 1)[-1] if "." in field_name else field_name
            if not params.get("value", "") and field_name and field_name not in missing:
                missing.append(field_name)
            if params.get("source_file"):
                source_text = (
                    f"{params.get('source_kind', '-')}："
                    f"{params.get('source_file')} 第 {params.get('source_row', 0)} 行"
                )
        if missing:
            threshold_rows.append(
                ThresholdRow(
                    check_item_id=cid,
                    manual_item_no=item.manual_item_no,
                    entity=row.entity,
                    metric=item.metric,
                    missing_fields=missing,
                    source_text=source_text,
                    detail=(
                        "阈值未配置字段：" + "、".join(missing)
                        + "；未取数，不判达标；由院内演练方案给出允许值后重跑"
                    ),
                )
            )

    verdict_rows = _aggregate_manual_rows(check_rows, manual_by_no)
    return ReportInput(
        batch_no=batch.batch_no,
        owner=batch.owner,
        drill_date=batch.drill_date,
        batch_status=batch.status,
        generated_at=generated_at or _now(),
        verdict_rows=verdict_rows,
        check_rows=check_rows,
        conflict_findings=list(conflict_findings or []),
        threshold_rows=threshold_rows,
        notes="",
    )


def _aggregate_manual_rows(
    check_rows: list[ReportCheckRow],
    manual_by_no: dict[str, Any],
) -> list[ReportVerdictRow]:
    """按手册条目归并核查项行（优先级口径与 verify/verdict.aggregate_manual_item 一致）。"""
    groups: dict[str, list[ReportCheckRow]] = {}
    for row in check_rows:
        key = row.manual_item_no or f"@{row.check_item_id}"
        groups.setdefault(key, []).append(row)

    aggregated: list[ReportVerdictRow] = []
    for key, rows in groups.items():
        ordered = sorted(rows, key=lambda r: _VERDICT_PRIORITY.get(r.verdict, 9))
        primary = ordered[0]
        manual = manual_by_no.get(key)
        basis = ""
        if manual is not None:
            source = getattr(manual, "threshold_source", "") or ""
            basis = f"{source}（手册第 {getattr(manual, 'row_no', 0)} 行）" if source else f"手册第 {getattr(manual, 'row_no', 0)} 行"
        aggregated.append(
            ReportVerdictRow(
                manual_item_no=primary.manual_item_no,
                item_text=getattr(manual, "item_text", "") if manual else "",
                verdict=primary.verdict,
                observed_value=primary.observed_value,
                threshold="",
                detail="；".join(f"{r.check_item_id}：{r.detail}" for r in ordered if r.detail),
                evidence_lines=[line for r in ordered for line in r.evidence_lines],
                evidence_files=[],
                basis=basis,
                measured_at="",
                check_item_ids=[r.check_item_id for r in ordered],
            )
        )
    aggregated.sort(key=lambda r: r.manual_item_no)
    return aggregated


# ---------------------------------------------------------------------------
# 渲染与导出
# ---------------------------------------------------------------------------


def _validate_content(rows: list[list[str]]) -> None:
    """内容边界预检：报告全文（所有单元格）不得含禁用词（诊断 / 治疗建议）。"""
    for row in rows:
        for cell in row:
            text = str(cell)
            for word in FORBIDDEN_CONTENT_WORDS:
                if word in text:
                    raise DrcheckError(
                        E_WRITEBACK_CONTENT_FORBIDDEN,
                        f"结论报告文本含禁用词「{word}」：拒发",
                        detail="报告只写实测值与证据，不写模型推断的定性结论，不含任何临床诊断或治疗建议。",
                    )


def render_rows(report: ReportInput) -> list[list[str]]:
    """把报告输入渲染为行序列（xlsx 与 csv 共用同一逻辑行结构）。"""
    rows: list[list[str]] = [[REPORT_TITLE]]

    # 一、演练批次信息
    rows.append([SECTION_BATCH_INFO])
    verdict_counts: dict[str, int] = {}
    for row in report.verdict_rows:
        verdict_counts[row.verdict] = verdict_counts.get(row.verdict, 0) + 1
    distribution = " / ".join(f"{name} {verdict_counts[name]} 条" for name in sorted(verdict_counts)) or "（无结论行）"
    rows.append(["批次号", report.batch_no])
    rows.append(["演练负责人", report.owner or "（未登记）"])
    rows.append(["演练日期", report.drill_date or "（未登记）"])
    rows.append(["批次状态", report.batch_status or "（未登记）"])
    rows.append(["核查项数", str(len(report.check_rows))])
    rows.append(["结论分布", distribution])
    if report.notes:
        rows.append(["阈值来源", report.notes])
    rows.append(["报告生成时刻", report.generated_at or _now()])

    # 二、逐条核查结论
    rows.append([SECTION_CHECK_VERDICTS])
    rows.append([f"{COUNT_ROW_PREFIX}{len(report.verdict_rows)} 条"])
    rows.append(list(VERDICT_COLUMNS))
    for row in report.verdict_rows:
        rows.append(row.as_row())

    # 三、待补证据项（单列成节并计数，不与达标项混在一起）
    pending = [row for row in report.check_rows if row.verdict == VERDICT_MISSING]
    rows.append([SECTION_PENDING_EVIDENCE])
    rows.append([f"{COUNT_ROW_PREFIX}{len(pending)} 条（单列，不与达标项混排）"])
    rows.append(list(PENDING_COLUMNS))
    for row in pending:
        rows.append([
            row.check_item_id, row.manual_item_no, row.entity,
            row.detail, " | ".join(row.evidence_lines), row.threshold_source,
        ])

    # 四、口径冲突项（消费 ConflictRegistry 的检出）
    rows.append([SECTION_CONFLICTS])
    rows.append([f"{COUNT_ROW_PREFIX}{len(report.conflict_findings)} 条"])
    rows.append(list(CONFLICT_COLUMNS))
    for finding in report.conflict_findings:
        rows.append([
            finding.finding_id,
            finding.check_item_id,
            finding.field,
            finding.kind,
            _conflict_side_row(finding.value_a, finding.unit_a, finding.source_a_file, finding.source_a_line),
            _conflict_side_row(finding.value_b, finding.unit_b, finding.source_b_file, finding.source_b_line),
            finding.status,
            mask_secret(finding.detail),
        ])

    # 五、未决阈值清单（单列成节并计数；来源留痕）
    rows.append([SECTION_UNRESOLVED_THRESHOLDS])
    rows.append([f"{COUNT_ROW_PREFIX}{len(report.threshold_rows)} 条（单列，不与达标项混排）"])
    rows.append(list(THRESHOLD_COLUMNS))
    for row in report.threshold_rows:
        rows.append(row.as_row())

    # 六、签署位（演练负责人 + 复核人 + 日期）
    rows.append([SECTION_SIGNATURE])
    rows.append(["演练负责人（签字）：____________　日期：____________"])
    rows.append(["复核人（签字）：____________　日期：____________"])
    rows.append(["演练日期：____________"])
    rows.append(["说明：演练总评由演练负责人人工签署；本报告只含实测值与证据，不含模型推断的定性结论。"])
    return rows


def export_xlsx(report: ReportInput, out_path: str | Path) -> Path:
    """导出 xlsx：单工作表「结论报告」，六节按行排布，节标题加粗。"""
    from openpyxl import Workbook
    from openpyxl.styles import Font

    rows = render_rows(report)
    _validate_content(rows)
    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    book = Workbook()
    sheet = book.active
    sheet.title = "结论报告"
    for row in rows:
        sheet.append(row)
    section_cells = set(ALL_SECTIONS) | {REPORT_TITLE}
    for row_cells in sheet.iter_rows():
        for cell in row_cells:
            if isinstance(cell.value, str) and cell.value in section_cells:
                cell.font = Font(bold=True, size=12)
    sheet.column_dimensions["A"].width = 22
    sheet.column_dimensions["B"].width = 40
    book.save(path)
    return path


def export_csv(report: ReportInput, out_path: str | Path) -> Path:
    """导出 csv：与 xlsx 同一逻辑行结构（utf-8-sig，Excel 可直接打开）。"""
    rows = render_rows(report)
    _validate_content(rows)
    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        for row in rows:
            writer.writerow(row)
    return path


def export_conclusion_report(report: ReportInput, out_path: str | Path, *, fmt: str | None = None) -> Path:
    """按扩展名（或显式 ``fmt``）导出《灾备切换演练结论》：``xlsx`` / ``csv``。"""
    suffix = (fmt or Path(out_path).suffix).lower().lstrip(".")
    if suffix == "xlsx":
        return export_xlsx(report, out_path)
    if suffix == "csv":
        return export_csv(report, out_path)
    raise DrcheckError(
        "E_FIELD_MISSING",
        f"无法识别的报告导出格式：{suffix or Path(out_path).suffix or '（空）'}",
        detail="仅支持 xlsx 与 csv 两种格式。",
    )


__all__ = [
    "REPORT_TITLE",
    "SECTION_BATCH_INFO",
    "SECTION_CHECK_VERDICTS",
    "SECTION_PENDING_EVIDENCE",
    "SECTION_CONFLICTS",
    "SECTION_UNRESOLVED_THRESHOLDS",
    "SECTION_SIGNATURE",
    "ALL_SECTIONS",
    "SIGNATURE_ELEMENTS",
    "COUNT_ROW_PREFIX",
    "VERDICT_COLUMNS",
    "CHECK_COLUMNS",
    "PENDING_COLUMNS",
    "CONFLICT_COLUMNS",
    "THRESHOLD_COLUMNS",
    "ReportVerdictRow",
    "ReportCheckRow",
    "ThresholdRow",
    "ReportInput",
    "verdict_rows_from_batch_result",
    "check_rows_from_judgments",
    "threshold_rows_from_check_rows",
    "report_input_from_batch_result",
    "report_input_from_store",
    "render_rows",
    "export_xlsx",
    "export_csv",
    "export_conclusion_report",
]