# -*- coding: utf-8 -*-
"""口径冲突检测与挂起（task 21 · M3 判定与证据层）。

多来源阈值（多份手册 / 清单内联阈值 / 运行时覆盖）按核查项 id 聚合，检出：

* **数值不一致**：同一字段归一化后取值不同（如 Δ=30 分钟 vs Δ=60 分钟）；
* **单位不一致**：同一字段单位不同（分钟 vs 小时、比例 vs 百分数），
  即使归一化后数值相等也须人工裁定口径（如 30 分钟 vs 0.5 小时）。

冲突处置（与 verify/kernel.py 第 4 步、core/errors.py E_THRESHOLD_CONFLICT 一致）：

* 检出冲突 → 该核查项**挂起**、批次停在「核验中」，不得进入「已判定」；
* **不得取平均、不得任选其一**；挂起与批次状态的接线属 task 36/13，
  本模块产出 ConflictFinding 结构与挂起标记（BatchHoldMarker）。

冲突清单导出：csv 列出核查项 id、两方取值、各自来源文件与行号，
供演练负责人当场裁定。

裁定回写：人工裁定结果写回冲突表并记裁定人与时刻；同批次再解析时
已裁定的（核查项, 字段）不再重复报冲突。冲突表持久化用本模块自管的
JSONL 文件（批次目录下 conflicts.jsonl），**不依赖 state/store.py**
（该模块由另一代理开发，接口未定；store 对接留给主 Agent）。
"""

from __future__ import annotations

import csv
import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from ..core.errors import DrcheckError
from .verdict import VERDICT_MISSING

# ---- 冲突种类 ----
CONFLICT_VALUE = "数值冲突"
CONFLICT_UNIT = "单位冲突"
STATUS_OPEN = "open"
STATUS_RESOLVED = "resolved"

# ---- 字段 → 单位归一化表（canonical 单位：分钟 / 比例 / 秒 / 次数） ----
# 值 = 该单位换算到 canonical 单位的乘数
FIELD_UNIT_FACTORS: dict[str, dict[str, float]] = {
    "delta_minutes": {"分钟": 1.0, "分": 1.0, "minute": 1.0, "小时": 60.0, "hour": 60.0, "秒": 1.0 / 60.0, "second": 1.0 / 60.0},
    "min_row_ratio": {"比例": 1.0, "ratio": 1.0, "百分数": 0.01, "percent": 0.01, "%": 0.01},
    "probe_timeout_s": {"秒": 1.0, "second": 1.0, "分钟": 60.0, "minute": 60.0},
    "probe_retry": {"次": 1.0, "count": 1.0, "times": 1.0},
}

# 冲突清单 csv 的列（核查项 id、两方取值、各自来源文件与行号、裁定信息）
CONFLICT_CSV_COLUMNS = (
    "finding_id",
    "check_item_id",
    "field",
    "kind",
    "value_a",
    "unit_a",
    "normalized_a",
    "source_a_file",
    "source_a_line",
    "source_a_kind",
    "value_b",
    "unit_b",
    "normalized_b",
    "source_b_file",
    "source_b_line",
    "source_b_kind",
    "status",
    "adjudicator",
    "adjudicated_at",
    "decision",
    "note",
)


@dataclass
class ThresholdClaim:
    """一条阈值来源声明：某核查项某字段在某来源文件某行给出的取值与单位。"""

    check_item_id: str
    field: str
    value: float
    unit: str
    source_file: str
    source_line: int = 0
    source_kind: str = ""
    """manual（手册）/ checklist_inline（清单内联）/ runtime_override（运行时覆盖）"""


@dataclass
class ConflictFinding:
    """一条冲突检出：两方取值、各自来源、状态与裁定留痕。"""

    finding_id: str
    check_item_id: str
    field: str
    kind: str
    value_a: float
    unit_a: str
    source_a_file: str
    source_a_line: int
    source_a_kind: str
    value_b: float
    unit_b: str
    source_b_file: str
    source_b_line: int
    source_b_kind: str
    detail: str
    status: str = STATUS_OPEN
    adjudicator: str = ""
    adjudicated_at: str = ""
    decision: str = ""
    note: str = ""

    def to_dict(self) -> dict:
        return {
            "finding_id": self.finding_id,
            "check_item_id": self.check_item_id,
            "field": self.field,
            "kind": self.kind,
            "value_a": self.value_a,
            "unit_a": self.unit_a,
            "source_a_file": self.source_a_file,
            "source_a_line": self.source_a_line,
            "source_a_kind": self.source_a_kind,
            "value_b": self.value_b,
            "unit_b": self.unit_b,
            "source_b_file": self.source_b_file,
            "source_b_line": self.source_b_line,
            "source_b_kind": self.source_b_kind,
            "detail": self.detail,
            "status": self.status,
            "adjudicator": self.adjudicator,
            "adjudicated_at": self.adjudicated_at,
            "decision": self.decision,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "ConflictFinding":
        return cls(
            finding_id=str(data.get("finding_id", "")),
            check_item_id=str(data.get("check_item_id", "")),
            field=str(data.get("field", "")),
            kind=str(data.get("kind", "")),
            value_a=float(data.get("value_a", 0.0)),
            unit_a=str(data.get("unit_a", "")),
            source_a_file=str(data.get("source_a_file", "")),
            source_a_line=int(data.get("source_a_line", 0) or 0),
            source_a_kind=str(data.get("source_a_kind", "")),
            value_b=float(data.get("value_b", 0.0)),
            unit_b=str(data.get("unit_b", "")),
            source_b_file=str(data.get("source_b_file", "")),
            source_b_line=int(data.get("source_b_line", 0) or 0),
            source_b_kind=str(data.get("source_b_kind", "")),
            detail=str(data.get("detail", "")),
            status=str(data.get("status", STATUS_OPEN)),
            adjudicator=str(data.get("adjudicator", "")),
            adjudicated_at=str(data.get("adjudicated_at", "")),
            decision=str(data.get("decision", "")),
            note=str(data.get("note", "")),
        )

    def export_row(self) -> list:
        d = self.to_dict()
        return [
            d["finding_id"],
            d["check_item_id"],
            d["field"],
            d["kind"],
            f"{d['value_a']:g}",
            d["unit_a"],
            f"{normalize_unit(self.field, d['value_a'], d['unit_a']):g}",
            d["source_a_file"],
            str(d["source_a_line"]),
            d["source_a_kind"],
            f"{d['value_b']:g}",
            d["unit_b"],
            f"{normalize_unit(self.field, d['value_b'], d['unit_b']):g}",
            d["source_b_file"],
            str(d["source_b_line"]),
            d["source_b_kind"],
            d["status"],
            d["adjudicator"],
            d["adjudicated_at"],
            d["decision"],
            d["note"],
        ]


@dataclass
class BatchHoldMarker:
    """批次挂起标记：存在未裁定冲突的核查项挂起，批次停在「核验中」。

    与批次状态机（核验中 → 已判定）的接线属 task 36/13；本结构只承载
    挂起事实与依据，供状态层消费。
    """

    batch_no: str
    held_check_items: list[str]
    reason: str
    marked_at: str = ""


def normalize_unit(field_name: str, value: float, unit: str) -> float:
    """把取值归一化到 canonical 单位（Δ→分钟、ρ→比例、超时→秒、重试→次数）。

    单位未登记 → 记新错误码 E_THRESHOLD_UNIT_UNKNOWN（未登记码有优雅降级，
    补登处置建议留给主 Agent），不猜换算系数。
    """
    factors = FIELD_UNIT_FACTORS.get(field_name)
    if factors is None:
        raise DrcheckError("E_THRESHOLD_UNIT_UNKNOWN", f"字段 {field_name} 无单位归一化表，无法检测口径冲突")
    factor = factors.get(str(unit).strip())
    if factor is None:
        raise DrcheckError(
            "E_THRESHOLD_UNIT_UNKNOWN",
            f"字段 {field_name} 的单位 {unit!r} 未登记（已知单位：{'、'.join(sorted(factors))}）",
        )
    return float(value) * factor


def _finding_id(check_item_id: str, field_name: str, kind: str, a: ThresholdClaim, b: ThresholdClaim) -> str:
    raw = f"{check_item_id}|{field_name}|{kind}|{a.source_file}:{a.source_line}|{b.source_file}:{b.source_line}"
    return "CF-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def detect_conflicts(
    claims: list[ThresholdClaim],
    *,
    skip_groups: set[tuple[str, str]] | None = None,
) -> list[ConflictFinding]:
    """按核查项 id 聚合多来源阈值，检出数值不一致与单位不一致。

    skip_groups：已裁定的（核查项, 字段）组——同批次再解析不再重复报冲突。
    检出冲突只记录与挂起，不取平均、不任选其一。
    """
    skip_groups = skip_groups or set()
    groups: dict[tuple[str, str], list[ThresholdClaim]] = {}
    for claim in claims:
        groups.setdefault((claim.check_item_id, claim.field), []).append(claim)

    findings: list[ConflictFinding] = []
    for (check_item_id, field_name), group in sorted(groups.items()):
        if (check_item_id, field_name) in skip_groups or len(group) < 2:
            continue
        # 单位一致性：组内出现多种单位即单位冲突（归一化后相等也须人工裁定口径）
        units = {str(c.unit).strip() for c in group}
        if len(units) > 1:
            a = group[0]
            b = next(c for c in group[1:] if str(c.unit).strip() != str(a.unit).strip())
            findings.append(
                ConflictFinding(
                    finding_id=_finding_id(check_item_id, field_name, CONFLICT_UNIT, a, b),
                    check_item_id=check_item_id,
                    field=field_name,
                    kind=CONFLICT_UNIT,
                    value_a=a.value, unit_a=a.unit,
                    source_a_file=a.source_file, source_a_line=a.source_line, source_a_kind=a.source_kind,
                    value_b=b.value, unit_b=b.unit,
                    source_b_file=b.source_file, source_b_line=b.source_line, source_b_kind=b.source_kind,
                    detail=(
                        f"{check_item_id}.{field_name} 单位口径不一致："
                        f"{a.value:g}{a.unit}（{a.source_file} 第 {a.source_line} 行） vs "
                        f"{b.value:g}{b.unit}（{b.source_file} 第 {b.source_line} 行），挂起交人裁定"
                    ),
                )
            )
        # 数值一致性：归一化后取值不同即数值冲突
        norm_values = [normalize_unit(field_name, c.value, c.unit) for c in group]
        if len({round(v, 9) for v in norm_values}) > 1:
            order = sorted(range(len(group)), key=lambda i: norm_values[i])
            a = group[order[0]]
            b = group[order[-1]]
            findings.append(
                ConflictFinding(
                    finding_id=_finding_id(check_item_id, field_name, CONFLICT_VALUE, a, b),
                    check_item_id=check_item_id,
                    field=field_name,
                    kind=CONFLICT_VALUE,
                    value_a=a.value, unit_a=a.unit,
                    source_a_file=a.source_file, source_a_line=a.source_line, source_a_kind=a.source_kind,
                    value_b=b.value, unit_b=b.unit,
                    source_b_file=b.source_file, source_b_line=b.source_line, source_b_kind=b.source_kind,
                    detail=(
                        f"{check_item_id}.{field_name} 阈值数值不一致："
                        f"{a.value:g}{a.unit}（{a.source_file} 第 {a.source_line} 行） vs "
                        f"{b.value:g}{b.unit}（{b.source_file} 第 {b.source_line} 行），挂起交人裁定"
                    ),
                )
            )
    return findings


class ConflictRegistry:
    """冲突表：模块自管 JSONL 持久化（批次目录 conflicts.jsonl），不依赖 state/store.py。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._findings: list[ConflictFinding] = []
        if self.path.exists():
            for line in self.path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line:
                    self._findings.append(ConflictFinding.from_dict(json.loads(line)))

    @property
    def findings(self) -> list[ConflictFinding]:
        return list(self._findings)

    def open_findings(self) -> list[ConflictFinding]:
        return [f for f in self._findings if f.status == STATUS_OPEN]

    def resolved_groups(self) -> set[tuple[str, str]]:
        """已裁定的（核查项, 字段）组：再解析不再重复报冲突。"""
        return {(f.check_item_id, f.field) for f in self._findings if f.status == STATUS_RESOLVED}

    def record_findings(self, findings: list[ConflictFinding]) -> int:
        """登记新检出（按 finding_id 去重），返回新增条数。"""
        known = {f.finding_id for f in self._findings}
        added = 0
        for finding in findings:
            if finding.finding_id in known:
                continue
            self._findings.append(finding)
            added += 1
        if added:
            self.save()
        return added

    def adjudicate(
        self,
        finding_id: str,
        *,
        adjudicator: str,
        decision: str,
        note: str = "",
        adjudicated_at: str | None = None,
    ) -> ConflictFinding:
        """人工裁定回写：记裁定人与时刻，状态落 resolved。"""
        if not str(adjudicator or "").strip():
            raise DrcheckError("E_FIELD_MISSING", "裁定回写必须记裁定人")
        for finding in self._findings:
            if finding.finding_id == finding_id:
                finding.status = STATUS_RESOLVED
                finding.adjudicator = adjudicator
                finding.decision = decision
                finding.note = note
                finding.adjudicated_at = adjudicated_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                self.save()
                return finding
        raise DrcheckError("E_FILE_UNPARSABLE", f"冲突表中不存在 finding_id={finding_id}")

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        text = "".join(
            json.dumps(f.to_dict(), ensure_ascii=False, sort_keys=True) + "\n" for f in self._findings
        )
        self.path.write_text(text, encoding="utf-8")

    def export_csv(self, out_path: Path) -> Path:
        """冲突清单导出：核查项 id、两方取值、各自来源文件与行号，供当场裁定。"""
        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with open(out_path, "w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(list(CONFLICT_CSV_COLUMNS))
            for finding in self._findings:
                writer.writerow(finding.export_row())
        return out_path


def detect_and_hold(
    batch_dir: Path,
    claims: list[ThresholdClaim],
    *,
    batch_no: str = "",
) -> tuple[list[ConflictFinding], BatchHoldMarker]:
    """检测 + 落表 + 挂起标记的一站式入口（冲突表落批次目录 conflicts.jsonl）。

    返回（本次全部未裁定冲突, 挂起标记）。已裁定组不再重复报冲突。
    """
    registry = ConflictRegistry(batch_dir / "conflicts.jsonl")
    fresh = detect_conflicts(claims, skip_groups=registry.resolved_groups())
    registry.record_findings(fresh)
    open_findings = registry.open_findings()
    held = sorted({f.check_item_id for f in open_findings})
    marker = BatchHoldMarker(
        batch_no=batch_no,
        held_check_items=held,
        reason="存在未裁定的阈值口径冲突，批次停在「核验中」，不得进入「已判定」",
        marked_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    )
    return open_findings, marker


def apply_conflict_gate(
    verdict: str,
    findings: list[ConflictFinding],
    check_item_id: str,
) -> tuple[str, str, str | None]:
    """冲突挂起对结论的联动：有未裁定冲突的核查项不得判「达标 / 不达标」。

    降为「待补证据」并记 E_THRESHOLD_CONFLICT（与 kernel 第 4 步口径一致）；
    无冲突时原结论原样返回。
    """
    held = [f for f in findings if f.status == STATUS_OPEN and f.check_item_id == check_item_id]
    if not held:
        return verdict, "", None
    detail = "；".join(f.detail for f in held)
    return (
        VERDICT_MISSING,
        f"阈值口径冲突挂起，交人裁定（{detail}）；批次停在「核验中」，不得进入「已判定」",
        "E_THRESHOLD_CONFLICT",
    )