# -*- coding: utf-8 -*-
"""阈值解析与「阈值未配置」判定（task 17 · M3 判定与证据层）。

解析运行时阈值输入（院内演练方案，spec §2 表 C）：

    delta_minutes   允许延迟 Δ（分钟）
    min_row_ratio   完整率 ρ（0 < ρ ≤ 1）
    probe_timeout_s 探测超时（秒）
    probe_retry     探测重试次数

按核查项 id 覆盖全局默认，产出带**来源标记**（global / per_item / 院内文件行号）
的阈值对象。三条硬规则（与 verify/verdict.py、verify/kernel.py 口径一致）：

1. 阈值缺失 → 结论落「阈值未配置」（VERDICT_NO_THRESHOLD），
   **不得以任何缺省数值参与判定，也不得判达标**；
2. 阈值越界（Δ < 0、ρ > 1、ρ ≤ 0、超时 ≤ 0、重试 < 0）一律拒绝并记
   错误码 E_THRESHOLD_OUT_OF_RANGE，**不静默改写为缺省值**；
3. 阈值来源留痕：每个阈值写入步骤账（取值 / 来源 / 解析时刻），复用
   exec/step_ledger.py 的 LedgerStep 数据结构——本模块**不改** step_ledger 的
   既有字段语义，而是以「一次阈值解析 = 一条步骤账记录」的方式组合进账本
   （sql_text 以 ``<阈值解析>`` 前缀标记，供 R4 完整性判定与结论报告引用）。

运行时输入形态（JSON，院内文件行号可选，用于来源留痕）：

    {
      "source_file": "院内演练方案.csv",
      "global": {"delta_minutes": 30, "min_row_ratio": 0.95,
                 "probe_timeout_s": 30, "probe_retry": 3},
      "items": {"CI-001": {"delta_minutes": 15}},
      "item_rows": {"CI-001": 12}
    }
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from ..core.errors import DrcheckError
from ..exec.step_ledger import LedgerStep, StepLedger
from ..ingest.checklist_reader import CheckItem
from .evidence import EntityRef
from .verdict import VERDICT_NO_THRESHOLD, CheckVerdict

# ---- 来源标记种类 ----
SOURCE_GLOBAL = "global"        # 全局默认段
SOURCE_PER_ITEM = "per_item"    # 按核查项 id 覆盖（院内演练方案逐项给出）
SOURCE_FILE_ROW = "file_row"    # 院内文件行号（逐项覆盖时回指来源文件行）

# 四个阈值字段（顺序即步骤账留痕顺序）
THRESHOLD_FIELDS: tuple[str, ...] = (
    "delta_minutes",
    "min_row_ratio",
    "probe_timeout_s",
    "probe_retry",
)

# 步骤账中阈值解析步骤的 sql_text 前缀（R4 与报告按此识别阈值留痕步骤）
THRESHOLD_LEDGER_PREFIX = "<阈值解析>"


@dataclass(frozen=True)
class ThresholdSource:
    """一个阈值的来源标记：种类 + 院内文件与行号（可空）。"""

    kind: str
    file: str = ""
    row_no: int = 0
    note: str = ""

    def describe(self) -> str:
        if self.kind == SOURCE_GLOBAL:
            return "全局默认"
        if self.row_no:
            return f"院内文件第 {self.row_no} 行（{self.file or '未记文件名'}）"
        return self.file or "逐项覆盖（未记行号）"


@dataclass
class ThresholdField:
    """单个阈值字段的解析结果：value=None 即「未配置」，绝不补默认值。"""

    name: str
    value: float | None
    source: ThresholdSource | None = None

    @property
    def configured(self) -> bool:
        return self.value is not None


@dataclass
class ResolvedThresholds:
    """一条核查项解析完毕的阈值对象（带逐字段来源标记与解析时刻）。"""

    check_item_id: str
    fields: dict[str, ThresholdField] = field(default_factory=dict)
    resolved_at: str = ""

    def get(self, name: str) -> float | None:
        """取字段值；未配置返回 None（调用方据此判「阈值未配置」）。"""
        tf = self.fields.get(name)
        return tf.value if tf is not None else None

    def source_of(self, name: str) -> ThresholdSource | None:
        tf = self.fields.get(name)
        return tf.source if tf is not None else None

    @property
    def missing_fields(self) -> list[str]:
        return [name for name in THRESHOLD_FIELDS if not self.fields.get(name, ThresholdField(name, None)).configured]

    @property
    def is_fully_configured(self) -> bool:
        return not self.missing_fields


def _coerce_number(name: str, raw: object) -> float:
    """阈值输入必须是数值；不是数值按「阈值未配置」语义拒绝（E_THRESHOLD_MISSING）。"""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raise DrcheckError("E_THRESHOLD_MISSING", f"核查项阈值 {name} 为空，未配置不得以缺省值顶替")
    try:
        return float(raw)
    except (TypeError, ValueError):
        raise DrcheckError(
            "E_THRESHOLD_MISSING",
            f"核查项阈值 {name} 不是数值：{raw!r}",
        ) from None


def validate_threshold(name: str, value: float) -> None:
    """越界校验：Δ < 0、ρ > 1、ρ ≤ 0、超时 ≤ 0、重试 < 0 一律拒绝。

    记错误码 E_THRESHOLD_OUT_OF_RANGE，不静默改写为缺省值（spec §4 与
    core/errors.py 的处置建议一致）。
    """
    bad = False
    if name == "delta_minutes" and value < 0:
        bad = True
    elif name == "min_row_ratio" and (value > 1 or value <= 0):
        bad = True
    elif name == "probe_timeout_s" and value <= 0:
        bad = True
    elif name == "probe_retry" and value < 0:
        bad = True
    if bad:
        raise DrcheckError(
            "E_THRESHOLD_OUT_OF_RANGE",
            f"阈值 {name}={value:g} 越界，拒绝解析（Δ须≥0、0<ρ≤1、超时须>0、重试须≥0）",
        )


def load_runtime_thresholds(path: Path) -> dict:
    """读取院内阈值输入文件（JSON）。文件缺失 / 不可解析即报错，不以缺省值兜底。"""
    path = Path(path)
    if not path.exists():
        raise DrcheckError("E_FILE_MISSING", f"院内阈值输入文件不存在：{path}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise DrcheckError("E_FILE_UNPARSABLE", f"院内阈值输入不是合法 JSON：{path.name}", detail=str(exc)) from exc
    if not isinstance(payload, dict):
        raise DrcheckError("E_FILE_UNPARSABLE", f"院内阈值输入应为对象结构：{path.name}")
    return payload


def resolve_thresholds(check_item_id: str, runtime: dict | None = None) -> ResolvedThresholds:
    """按核查项 id 解析阈值：逐项覆盖（per_item / 院内文件行号）优先于全局默认。

    未给出的字段值为 None（「阈值未配置」），**不补任何缺省数值**；
    已给出的字段逐一过越界校验，越界抛 E_THRESHOLD_OUT_OF_RANGE。
    """
    runtime = runtime or {}
    source_file = str(runtime.get("source_file", "") or "")
    item_rows = runtime.get("item_rows") or {}
    try:
        item_row_no = int(item_rows.get(check_item_id, 0) or 0)
    except (TypeError, ValueError):
        item_row_no = 0

    global_block = runtime.get("global") or {}
    item_block = (runtime.get("items") or {}).get(check_item_id) or {}

    resolved_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    fields: dict[str, ThresholdField] = {}
    for name in THRESHOLD_FIELDS:
        if name in item_block and item_block[name] is not None:
            value = _coerce_number(name, item_block[name])
            validate_threshold(name, value)
            source = ThresholdSource(
                kind=SOURCE_FILE_ROW if item_row_no else SOURCE_PER_ITEM,
                file=source_file,
                row_no=item_row_no,
                note="逐项覆盖全局默认" if item_row_no else "逐项给出",
            )
            fields[name] = ThresholdField(name=name, value=value, source=source)
        elif name in global_block and global_block[name] is not None:
            value = _coerce_number(name, global_block[name])
            validate_threshold(name, value)
            fields[name] = ThresholdField(
                name=name,
                value=value,
                source=ThresholdSource(kind=SOURCE_GLOBAL, note="全局默认段"),
            )
        else:
            # 未配置：值为 None，来源记「未配置」，绝不补默认值
            fields[name] = ThresholdField(
                name=name,
                value=None,
                source=ThresholdSource(kind=SOURCE_GLOBAL, note="未配置"),
            )
    return ResolvedThresholds(check_item_id=check_item_id, fields=fields, resolved_at=resolved_at)


def no_threshold_verdict(check_item: CheckItem, resolved: ResolvedThresholds | None = None) -> CheckVerdict:
    """阈值未配置核查项的结论装配：不取数、实测值不参与判定、不判达标。

    与 verify/verdict.judge_check_item 第 1 条硬规则同口径；resolved 传入时
    把缺哪几个字段写进 detail，供结论报告列出未决阈值。
    """
    ref = EntityRef(check_item.system_code, check_item.env, check_item.table_name, check_item.biz_ts_column)
    missing = resolved.missing_fields if resolved is not None else list(THRESHOLD_FIELDS)
    detail = (
        f"核查项 {check_item.check_item_id or '（无编号）'} 阈值未配置"
        f"（缺：{'、'.join(missing)}），未取数，实测值不参与判定，不判达标"
    )
    return CheckVerdict(
        check_item_id=check_item.check_item_id,
        verdict=VERDICT_NO_THRESHOLD,
        observed_value="",
        threshold="",
        detail=detail,
        evidence_lines=[ref.evidence(check_item.row_no)],
        evidence_files=["checklist.csv"],
    )


# ---- 阈值来源留痕（复用 step_ledger 数据结构，不改其既有字段语义） ----


@dataclass
class ThresholdTraceEntry:
    """一条阈值留痕：取值 / 来源 / 解析时刻（结论报告与 R4 完整性判定引用）。"""

    check_item_id: str
    field: str
    value: float | None
    source: ThresholdSource
    recorded_at: str

    def to_dict(self) -> dict:
        return {
            "check_item_id": self.check_item_id,
            "field": self.field,
            "value": self.value,
            "source_kind": self.source.kind,
            "source_file": self.source.file,
            "source_row": self.source.row_no,
            "recorded_at": self.recorded_at,
        }


def trace_thresholds(resolved: ResolvedThresholds, recorded_at: str | None = None) -> list[ThresholdTraceEntry]:
    """把解析结果展开为逐字段留痕条目（含未配置字段，值为 None）。"""
    stamp = recorded_at or resolved.resolved_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    entries: list[ThresholdTraceEntry] = []
    for name in THRESHOLD_FIELDS:
        tf = resolved.fields.get(name)
        value = tf.value if tf is not None else None
        source = (tf.source if tf is not None else None) or ThresholdSource(kind=SOURCE_GLOBAL, note="未配置")
        entries.append(
            ThresholdTraceEntry(
                check_item_id=resolved.check_item_id,
                field=name,
                value=value,
                source=source,
                recorded_at=stamp,
            )
        )
    return entries


def record_thresholds_to_ledger(
    ledger: StepLedger,
    resolved: ResolvedThresholds,
    operator: str,
    *,
    recorded_at: str | None = None,
) -> list[LedgerStep]:
    """阈值来源留痕写进步骤账：每个阈值字段记一条 LedgerStep。

    组合方式（不改 exec/step_ledger.py）：
    * ``sql_text``  = ``<阈值解析> <check_item_id>.<字段>``（前缀供 R4 / 报告识别）；
    * ``params``    = 取值与来源（经 step_ledger 既有脱敏）；
    * ``first_row`` = 是否配置 + 取值 + 来源描述；
    * ``evidence_lines`` = 来源文件与行号描述（阈值无实体证据行，记来源锚）。
    返回写入的 LedgerStep 列表。
    """
    steps: list[LedgerStep] = []
    for entry in trace_thresholds(resolved, recorded_at=recorded_at):
        source_desc = entry.source.describe() if entry.value is not None else "未配置"
        step = ledger.record(
            check_item_id=entry.check_item_id,
            sql_text=f"{THRESHOLD_LEDGER_PREFIX} {entry.check_item_id}.{entry.field}",
            params={
                "value": "" if entry.value is None else f"{entry.value:g}",
                "source_kind": entry.source.kind,
                "source_file": entry.source.file,
                "source_row": str(entry.source.row_no),
            },
            first_row={
                "configured": entry.value is not None,
                "value": entry.value,
                "source": source_desc,
            },
            elapsed_ms=0.0,
            operator=operator,
            evidence_lines=[f"thresholds:{entry.source.kind}:{entry.source.file or '-'}:{entry.source.row_no}@0"],
            recorded_at=entry.recorded_at,
        )
        steps.append(step)
    return steps


def threshold_ledger_steps(ledger: StepLedger, check_item_id: str) -> list[LedgerStep]:
    """从步骤账中取回某核查项的阈值留痕步骤（按 sql_text 前缀识别）。"""
    return [
        step
        for step in ledger.steps_for(check_item_id)
        if step.sql_text.startswith(THRESHOLD_LEDGER_PREFIX)
    ]