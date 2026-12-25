# -*- coding: utf-8 -*-
"""R4 步骤账完整性判定器（task 20 · 核查过程可追溯）。

依据：国卫医发〔2018〕8 号十八、（二）7——「定期开展患者诊疗信息安全自查工作，
建立患者诊疗信息系统安全事故责任管理、**追溯机制**」。

逐项核对步骤账六项字段（复用 exec/step_ledger.py 的 STEP_FIELDS / LedgerStep
数据结构，**不另建简化账**）：

    sql_text（SQL 原文）/ params（入参）/ first_row（结果首行）/
    elapsed_ms（耗时）/ operator（操作者）/ evidence_lines（证据行）

判定联动：完整性不通过的核查项，结论不得为「达标」或「不达标」，
降为「待补证据（步骤账缺项）」并列出缺哪几项（apply_r4_gate）。

操作者字段取自当前登录操作者与批次上下文（StepLedger.record 的 operator 入参）；
缺操作者的历史批次**不得补写**——提供显式的人工补录接口 record_manual_backfill：
只登记补录留痕（补录人 + 时刻 + 原因），不改写原步骤，R4 判定仍按缺项处理，
留痕供人工确认时回查。补录台账持久化为 JSONL（模块自管，不依赖 state/store.py）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from ...exec.step_ledger import LedgerStep, StepLedger
from ..verdict import VERDICT_FAIL, VERDICT_MISSING, VERDICT_PASS

R4_BASIS = "国卫医发〔2018〕8 号十八、（二）7（责任管理 / 追溯机制）"

# 六项留痕字段（与 step_ledger.STEP_FIELDS 中参与完整性判定的六项一致）
SIX_AUDIT_FIELDS: tuple[str, ...] = (
    "sql_text",
    "params",
    "first_row",
    "elapsed_ms",
    "operator",
    "evidence_lines",
)

FIELD_LABELS: dict[str, str] = {
    "sql_text": "SQL 原文",
    "params": "入参",
    "first_row": "结果首行",
    "elapsed_ms": "耗时",
    "operator": "操作者",
    "evidence_lines": "证据行",
}

GATE_INCOMPLETE = "步骤账缺项"
GATE_COMPLETE = "完整"


@dataclass
class ManualBackfillRecord:
    """一条人工补录留痕：补录人与时刻必留，原步骤不改写。"""

    backfill_id: str
    check_item_id: str
    step_no: int
    field: str
    operator: str
    recorded_at: str
    reason: str = ""
    note: str = "人工补录"

    def to_dict(self) -> dict:
        return {
            "backfill_id": self.backfill_id,
            "check_item_id": self.check_item_id,
            "step_no": self.step_no,
            "field": self.field,
            "operator": self.operator,
            "recorded_at": self.recorded_at,
            "reason": self.reason,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "ManualBackfillRecord":
        return cls(
            backfill_id=str(data.get("backfill_id", "")),
            check_item_id=str(data.get("check_item_id", "")),
            step_no=int(data.get("step_no", 0) or 0),
            field=str(data.get("field", "")),
            operator=str(data.get("operator", "")),
            recorded_at=str(data.get("recorded_at", "")),
            reason=str(data.get("reason", "")),
            note=str(data.get("note", "人工补录")),
        )


class ManualBackfillLog:
    """人工补录台账：内存记录 + JSONL 持久化（模块自管，落批次目录）。"""

    def __init__(self) -> None:
        self._records: list[ManualBackfillRecord] = []

    @property
    def records(self) -> list[ManualBackfillRecord]:
        return list(self._records)

    def append(self, record: ManualBackfillRecord) -> ManualBackfillRecord:
        self._records.append(record)
        return record

    def records_for(self, check_item_id: str, step_no: int | None = None) -> list[ManualBackfillRecord]:
        return [
            r for r in self._records
            if r.check_item_id == check_item_id and (step_no is None or r.step_no == step_no)
        ]

    def save_jsonl(self, path: Path) -> int:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        text = "".join(
            json.dumps(r.to_dict(), ensure_ascii=False, sort_keys=True) + "\n" for r in self._records
        )
        path.write_text(text, encoding="utf-8")
        return len(self._records)

    @classmethod
    def load_jsonl(cls, path: Path) -> "ManualBackfillLog":
        log = cls()
        path = Path(path)
        if not path.exists():
            return log
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                log._records.append(ManualBackfillRecord.from_dict(json.loads(line)))
        return log


def record_manual_backfill(
    log: ManualBackfillLog,
    *,
    check_item_id: str,
    step_no: int,
    field_name: str,
    operator: str,
    reason: str = "",
    recorded_at: str | None = None,
) -> ManualBackfillRecord:
    """显式人工补录接口：登记「谁在何时为何补录哪一步的哪个字段」。

    历史批次缺操作者不得静默补写——本接口只留痕，不改写原 LedgerStep；
    补录后该核查项的 R4 完整性判定仍按缺项处理（待人工确认回填）。
    """
    if field_name not in SIX_AUDIT_FIELDS:
        raise ValueError(f"人工补录字段 {field_name!r} 不在六项留痕字段内")
    if not str(operator or "").strip():
        raise ValueError("人工补录必须记补录人（操作者）")
    stamp = recorded_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    record = ManualBackfillRecord(
        backfill_id=f"BF-{len(log.records) + 1:04d}",
        check_item_id=check_item_id,
        step_no=step_no,
        field=field_name,
        operator=operator,
        recorded_at=stamp,
        reason=reason,
    )
    return log.append(record)


@dataclass
class StepGap:
    """一步骤账的缺项：缺哪几字段 + 有无人工补录留痕。"""

    step_no: int
    missing_fields: list[str]
    backfills: list[ManualBackfillRecord] = field(default_factory=list)

    def missing_labels(self) -> str:
        return "、".join(FIELD_LABELS.get(name, name) for name in self.missing_fields)


@dataclass
class R4Result:
    """R4 完整性判定输出：gate + 缺项清单 + 补录留痕 + 依据出处。"""

    check_item_id: str
    complete: bool
    gate: str
    steps_checked: int
    gaps: list[StepGap] = field(default_factory=list)
    missing_fields: list[str] = field(default_factory=list)
    backfills: list[ManualBackfillRecord] = field(default_factory=list)
    detail: str = ""
    basis: str = R4_BASIS
    # 完整性不通过时的降档结论（待补证据）；通过时为空串（不改动原结论）
    verdict: str = ""


def step_missing_fields(step: LedgerStep) -> list[str]:
    """核对一步步骤账的六项字段，返回缺失字段名清单（英文字段名）。"""
    missing: list[str] = []
    if not str(step.sql_text or "").strip():
        missing.append("sql_text")
    if not (step.params or {}):
        missing.append("params")
    if step.first_row is None:
        missing.append("first_row")
    if step.elapsed_ms is None or float(step.elapsed_ms) < 0:
        missing.append("elapsed_ms")
    if not str(step.operator or "").strip():
        missing.append("operator")
    if not (step.evidence_lines or []):
        missing.append("evidence_lines")
    return missing


def check_step_completeness(
    ledger: StepLedger,
    check_item_id: str,
    *,
    backfill_log: ManualBackfillLog | None = None,
) -> R4Result:
    """逐项核对某核查项的步骤账六项字段，输出缺失字段清单与降档结论。"""
    steps = ledger.steps_for(check_item_id)
    if not steps:
        return R4Result(
            check_item_id=check_item_id,
            complete=False,
            gate=GATE_INCOMPLETE,
            steps_checked=0,
            gaps=[StepGap(step_no=0, missing_fields=list(SIX_AUDIT_FIELDS))],
            missing_fields=list(SIX_AUDIT_FIELDS),
            detail=f"核查项 {check_item_id} 在步骤账中无任何记录，六项留痕全缺（{GATE_INCOMPLETE}）",
        )

    gaps: list[StepGap] = []
    backfills: list[ManualBackfillRecord] = []
    union_missing: list[str] = []
    for step in sorted(steps, key=lambda s: s.step_no):
        missing = step_missing_fields(step)
        if not missing:
            continue
        step_backfills = backfill_log.records_for(check_item_id, step.step_no) if backfill_log else []
        gaps.append(StepGap(step_no=step.step_no, missing_fields=missing, backfills=step_backfills))
        backfills.extend(step_backfills)
        for name in missing:
            if name not in union_missing:
                union_missing.append(name)

    if not gaps:
        return R4Result(
            check_item_id=check_item_id,
            complete=True,
            gate=GATE_COMPLETE,
            steps_checked=len(steps),
            detail=f"核查项 {check_item_id} 步骤账 {len(steps)} 步六项字段齐全",
        )

    gap_text = "；".join(
        f"第 {gap.step_no} 步缺 {gap.missing_labels()}"
        + (f"（已有人工补录留痕：{'、'.join(r.operator + '@' + r.recorded_at for r in gap.backfills)}，待人工确认）"
           if gap.backfills else "")
        for gap in gaps
    )
    return R4Result(
        check_item_id=check_item_id,
        complete=False,
        gate=GATE_INCOMPLETE,
        steps_checked=len(steps),
        gaps=gaps,
        missing_fields=union_missing,
        backfills=backfills,
        detail=f"步骤账缺项：{gap_text}",
        verdict=VERDICT_MISSING,
    )


def apply_r4_gate(verdict: str, result: R4Result) -> tuple[str, str]:
    """判定联动：完整性不通过的核查项，结论不得为「达标 / 不达标」。

    降为「待补证据（步骤账缺项）」并在 detail 追加缺项清单；
    完整时原结论原样返回。
    """
    if result.complete:
        return verdict, ""
    if verdict in (VERDICT_PASS, VERDICT_FAIL):
        return VERDICT_MISSING, f"待补证据（步骤账缺项）：{result.detail}（依据：{R4_BASIS}）"
    return verdict, result.detail