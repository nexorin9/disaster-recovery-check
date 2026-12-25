# -*- coding: utf-8 -*-
"""整场批次回放与审计链导出（task id 46 · M4 状态层）。

按批次顺序重放，还原每核查项的完整链路：

* **步骤账**：exec/step_ledger 的 JSONL 记录与库内 ``step_ledger`` 记录双源；
* **模型调用元数据**：model_gateway 的审计结构（``AuditRecord``）——经注入的
  历史记录消费；当前状态库**没有模型调用表**（迁移冻结在 v2，本模块不改
  state/ 既有文件），故提供 :class:`ModelCallRecord` 数据结构 +
  :func:`import_model_call_records` 从 gateway 审计元数据导入的接口；
  接线点说明见模块末「集成接线点」；
* **判定事件**：batch_state 的迁移事件账（``batch_transitions``，成功与拒绝
  都落账）与核查项结论（``check_items.verdict``）；
* **写回事件**：``receipts`` 表（回执号 + 幂等键 + 状态）。

两条硬规则：

* **重放是纯读取**：不重新执行任何查询与模型调用——只调 store 的 list/get
  查询接口，不写库、不推进状态、不触模型网关；测试以替身计数断言重放期间
  数据库写调用与模型出站调用次数均为 0；
* **审计包导出**：单批次审计包（结构化文本 + csv + 步骤账 JSONL），供检查
  组与内审留档；JSONL 条数与库内步骤账记录条数一致（用例断言），且导出的
  JSONL 可回填 :func:`replay_batch` 做双源核对。

链路断点定位：某核查项链路缺环（如有实测值无判定依据、有判定无证据行、
已确认无回执、无步骤账、手册锚缺失）时，明确标出断在哪一步
（:class:`ChainBreak` + :data:`CHAIN_STAGES` 阶段名）。

重放一致率：:class:`ReplayConsistency` 逐步比对原批次记录——装配保真
（链路步骤逐字段等于库内原记录）+ JSONL 双源核对（提供 ``ledger_jsonl``
时，JSONL 步骤与库内记录逐字段比对，缺环 / 不一致都点名到核查项与序号）。

adapt 取舍（github_ref/smolagents/src/smolagents/memory.py:``AgentMemory.replay``）：
确认了源「按序走已保存步骤渲染、绝不重新执行」的回放语义与步骤级留痕结构
（ActionStep：code_action / observations / token_usage / timing 全留痕）；
复用纯读取回放原则与有序渲染方式（步骤账即回放源）；改写为多源链路
（步骤账 + 模型调用 + 实测值 + 证据 + 结论 + 回执 + 迁移事件）与断点定位
——源的 replay 只渲染已存步骤，没有「缺环检测」的对应能力。

集成接线点（留给主 Agent）：模型调用元数据若需入库持久化，应在
state/migrations.py 追加 v3 迁移（``model_calls`` 表）并补 Store 读写方法，
随后本模块可改为库内消费；当前以注入 ``gateway.audit_log`` 的导入记录为准
（:func:`import_model_call_records` 鸭子类型消费，不在运行期 import
drcheck.model_gateway，规避 model_gateway ↔ exec 包当前的循环导入）。
"""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass, field, fields
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable

from ..exec.step_ledger import LedgerStep, StepLedger, mask_secret
from ..verify.verdict import VERDICT_FAIL, VERDICT_PASS
from .store import StepLedgerRecord, Store

if TYPE_CHECKING:  # 运行期不 import（避免 model_gateway ↔ exec 循环导入）
    from ..model_gateway import AuditRecord

# ---------------------------------------------------------------------------
# 链路阶段（断点定位用；顺序即链路顺序）
# ---------------------------------------------------------------------------

STAGE_REGISTER = "核查项登记"
STAGE_LEDGER = "步骤账"
STAGE_MEASURE = "实测值"
STAGE_EVIDENCE = "证据行"
STAGE_JUDGE = "判定结论"
STAGE_CONFIRM = "人工确认"
STAGE_WRITEBACK = "写回回执"

CHAIN_STAGES: tuple[str, ...] = (
    STAGE_REGISTER,
    STAGE_LEDGER,
    STAGE_MEASURE,
    STAGE_EVIDENCE,
    STAGE_JUDGE,
    STAGE_CONFIRM,
    STAGE_WRITEBACK,
)

#: 审计包文件名（step_ledger.jsonl 条数与库内记录条数一致）。
AUDIT_TXT_NAME = "audit.txt"
AUDIT_CSV_NAME = "audit.csv"
AUDIT_JSONL_NAME = "step_ledger.jsonl"

AUDIT_CSV_COLUMNS = ("record_type", "check_item_id", "seq", "at", "content")


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


_STEP_RECORD_FIELDS = {f.name for f in fields(StepLedgerRecord)}


def _load_step_row(row: Any) -> StepLedgerRecord:
    """原始查询行 → StepLedgerRecord（与 store._load 同口径：字段名对齐装载）。"""
    return StepLedgerRecord(**{key: row[key] for key in row.keys() if key in _STEP_RECORD_FIELDS})


# ---------------------------------------------------------------------------
# 模型调用元数据（回放消费结构）
# ---------------------------------------------------------------------------


@dataclass
class ModelCallRecord:
    """一次模型调用的审计元数据（镜像 model_gateway.AuditRecord，凭据不入内）。

    硬规则与 AuditRecord 一致：不含 api_key、不含请求凭据，base_url 只落
    host（不落路径）；提示词全文不落盘，只落 sha256 哈希与掩码摘要；
    SQL 原文允许落盘。
    """

    request_id: str = ""
    model: str = ""
    base_url_host: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: float = 0.0
    schema_valid: bool = False
    attempts: int = 0
    degraded: bool = False
    error_code: str = ""
    check_item_id: str = ""
    prompt_sha256: str = ""
    prompt_summary: str = ""
    sql_text: str = ""
    recorded_at: str = ""

    def to_dict(self) -> dict:
        return {
            "request_id": self.request_id,
            "model": self.model,
            "base_url_host": self.base_url_host,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "latency_ms": self.latency_ms,
            "schema_valid": self.schema_valid,
            "attempts": self.attempts,
            "degraded": self.degraded,
            "error_code": self.error_code,
            "check_item_id": self.check_item_id,
            "prompt_sha256": self.prompt_sha256,
            "prompt_summary": self.prompt_summary,
            "sql_text": self.sql_text,
            "recorded_at": self.recorded_at,
        }


def import_model_call_records(records: Iterable[Any] | None) -> list[ModelCallRecord]:
    """从模型网关审计元数据导入：``AuditRecord`` 列表 → :class:`ModelCallRecord` 列表。

    鸭子类型消费（逐属性显式映射，缺属性给空值）：运行期不 import
    drcheck.model_gateway，因此本函数对 gateway 的 ``AuditRecord``、测试替身
    或历史导出记录通用；**永不携带凭据字段**（AuditRecord 契约本就不含）。
    """
    imported: list[ModelCallRecord] = []
    for record in records or []:
        imported.append(
            ModelCallRecord(
                request_id=str(getattr(record, "request_id", "") or ""),
                model=str(getattr(record, "model", "") or ""),
                base_url_host=str(getattr(record, "base_url_host", "") or ""),
                prompt_tokens=int(getattr(record, "prompt_tokens", 0) or 0),
                completion_tokens=int(getattr(record, "completion_tokens", 0) or 0),
                latency_ms=float(getattr(record, "latency_ms", 0.0) or 0.0),
                schema_valid=bool(getattr(record, "schema_valid", False)),
                attempts=int(getattr(record, "attempts", 0) or 0),
                degraded=bool(getattr(record, "degraded", False)),
                error_code=str(getattr(record, "error_code", "") or ""),
                check_item_id=str(getattr(record, "check_item_id", "") or ""),
                prompt_sha256=str(getattr(record, "prompt_sha256", "") or ""),
                prompt_summary=str(getattr(record, "prompt_summary", "") or ""),
                sql_text=str(getattr(record, "sql_text", "") or ""),
            )
        )
    return imported


# ---------------------------------------------------------------------------
# 回放产物结构
# ---------------------------------------------------------------------------


@dataclass
class ChainBreak:
    """链路断点：某核查项的链路缺在哪一步，显式标出（不静默补全）。"""

    check_item_id: str
    missing_stage: str
    detail: str

    def describe(self) -> str:
        return f"[断点] {self.check_item_id} 断在「{self.missing_stage}」：{self.detail}"


@dataclass
class CheckChain:
    """一个核查项的完整链路（回放产物，按批次顺序装配）。"""

    check_item_id: str
    manual_item_no: str = ""
    verdict: str = ""
    confirmed: bool = False
    steps: list[dict] = field(default_factory=list)
    model_calls: list[ModelCallRecord] = field(default_factory=list)
    measurements: list[dict] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)
    receipts: list[dict] = field(default_factory=list)
    breaks: list[ChainBreak] = field(default_factory=list)


@dataclass
class ReplayConsistency:
    """重放一致率：逐步比对原批次记录（装配保真 + JSONL 双源核对）。"""

    total: int = 0
    matched: int = 0
    mismatches: list[str] = field(default_factory=list)

    @property
    def rate(self) -> float:
        return (self.matched / self.total) if self.total else 1.0


@dataclass
class BatchReplay:
    """一场批次的完整回放：链路（批次顺序）+ 断点 + 一致率 + 迁移事件账。"""

    batch_no: str
    batch_status: str = ""
    chains: list[CheckChain] = field(default_factory=list)
    model_calls_unassigned: list[ModelCallRecord] = field(default_factory=list)
    transitions: list[dict] = field(default_factory=list)
    breaks: list[ChainBreak] = field(default_factory=list)
    consistency: ReplayConsistency = field(default_factory=ReplayConsistency)
    replayed_at: str = ""

    def chain_of(self, check_item_id: str) -> CheckChain | None:
        for chain in self.chains:
            if chain.check_item_id == check_item_id:
                return chain
        return None


# ---------------------------------------------------------------------------
# 记录 → 字典装载（纯读取；字段与 store 记录一一对应）
# ---------------------------------------------------------------------------


def _step_to_dict(row: Any) -> dict:
    """库内步骤账行 → 链路步骤字典（与 STEP_FIELDS 对齐的可比字段）。"""
    return {
        "check_item_id": str(row.check_item_id),
        "step_no": int(row.seq),
        "sql_text": str(row.sql_text),
        "params": str(row.params),
        "first_row": str(row.result_first_row),
        "elapsed_ms": int(row.latency_ms),
        "operator": str(row.operator),
        "evidence_lines": str(row.evidence_line),
        "recorded_at": str(row.at),
    }


def _measurement_to_dict(row: Any) -> dict:
    return {
        "observed_value": str(row.observed_value),
        "measured_at": str(row.measured_at),
        "source": str(row.source),
        "sql_text": str(row.sql_text),
        "latency_ms": int(row.latency_ms),
        "tool_name": str(row.tool_name),
    }


def _receipt_to_dict(row: Any) -> dict:
    return {
        "ticket_id": str(row.ticket_id),
        "idempotency_key": str(row.idempotency_key),
        "status": str(row.status),
        "http_status": int(row.http_status),
        "operator": str(row.operator),
        "created_at": str(row.created_at),
    }


def _transition_to_dict(row: Any) -> dict:
    return {
        "from_state": str(row.from_state),
        "to_state": str(row.to_state),
        "trigger": str(row.trigger),
        "actor": str(row.actor),
        "result": str(row.result),
        "error_code": str(row.error_code),
        "at": str(row.at),
    }


def _ledger_step_matches_row(step: LedgerStep, row: Any) -> bool:
    """JSONL 步骤账（exec 格式）与库内记录（store 格式）逐字段核对。"""
    try:
        params_db = json.loads(row.params or "{}")
    except ValueError:
        params_db = None
    try:
        first_row_db: Any = json.loads(row.result_first_row) if row.result_first_row else ""
    except ValueError:
        first_row_db = row.result_first_row
    evidence_joined = ";".join(step.evidence_lines)
    return (
        step.check_item_id == str(row.check_item_id)
        and step.step_no == int(row.seq)
        and step.sql_text == str(row.sql_text)
        and params_db == step.params
        and (first_row_db == step.first_row or str(first_row_db) == str(step.first_row))
        and int(step.elapsed_ms) == int(row.latency_ms)
        and step.operator == str(row.operator)
        and evidence_joined == str(row.evidence_line)
        and step.recorded_at == str(row.at)
    )


def _row_to_ledger_step(row: Any) -> LedgerStep:
    """库内步骤账行 → exec 的 LedgerStep（审计包 JSONL 用，可回填重放核对）。

    提示词两字段（prompt_sha256 / prompt_summary）库内 schema 没有对应列，
    导出时置空串——审计包不虚构库内不存在的留痕。
    """
    try:
        params = json.loads(row.params or "{}")
    except ValueError:
        params = {}
    try:
        first_row: Any = json.loads(row.result_first_row) if row.result_first_row else ""
    except ValueError:
        first_row = row.result_first_row
    evidence_line = str(row.evidence_line or "")
    return LedgerStep(
        step_no=int(row.seq),
        check_item_id=str(row.check_item_id),
        sql_text=str(row.sql_text),
        params=dict(params) if isinstance(params, dict) else {},
        first_row=first_row,
        elapsed_ms=float(row.latency_ms),
        operator=str(row.operator),
        evidence_lines=[line for line in evidence_line.split(";") if line] if evidence_line else [],
        recorded_at=str(row.at),
        prompt_sha256="",
        prompt_summary="",
    )


# ---------------------------------------------------------------------------
# 回放主入口（纯读取）
# ---------------------------------------------------------------------------


def replay_batch(
    store: Store,
    batch_no: str,
    *,
    model_calls: list[ModelCallRecord] | None = None,
    ledger_jsonl: str | Path | None = None,
) -> BatchReplay:
    """按批次顺序回放一场批次：还原每核查项的完整链路并定位断点。

    **纯读取**：只调 store 的查询接口（require_batch / list_*），不重新执行
    任何查询与模型调用，不写库、不推进批次状态。

    :param model_calls: 注入的模型调用元数据（:func:`import_model_call_records`
        的产物或等价的 :class:`ModelCallRecord` 列表）；按 ``check_item_id``
        挂到对应链路，未挂钩的进 :attr:`BatchReplay.model_calls_unassigned`。
    :param ledger_jsonl: 执行层步骤账 JSONL（``StepLedger.save_jsonl`` 格式）；
        提供时与库内记录做双源核对，不一致点名到核查项与序号。
    """
    batch = store.require_batch(batch_no)  # 只读；不存在 → E_BATCH_NOT_FOUND

    calls_by_item: dict[str, list[ModelCallRecord]] = {}
    unassigned: list[ModelCallRecord] = []
    for call in model_calls or []:
        if call.check_item_id:
            calls_by_item.setdefault(call.check_item_id, []).append(call)
        else:
            unassigned.append(call)

    jsonl_steps: dict[tuple[str, int], LedgerStep] = {}
    if ledger_jsonl is not None:
        ledger = StepLedger.load_jsonl(Path(ledger_jsonl), batch_no=batch_no)
        for step in ledger.steps:
            jsonl_steps[(step.check_item_id, step.step_no)] = step

    receipts_by_item: dict[str, list] = {}
    for receipt in store.list_receipts(batch_no):
        receipts_by_item.setdefault(receipt.check_item_id, []).append(receipt)

    manual_nos = {item.item_no for item in store.list_manual_items(batch_no)}

    chains: list[CheckChain] = []
    breaks: list[ChainBreak] = []
    consistency = ReplayConsistency()

    # list_check_items 已按 (row_no, id) 排序 = 批次顺序。
    for item in store.list_check_items(batch_no):
        cid = item.check_item_id
        step_rows = store.list_steps(batch_no, cid)
        measurement_rows = store.list_measurements(batch_no, cid)
        evidence_rows = store.list_evidence(batch_no, cid)
        receipts = receipts_by_item.get(cid, [])

        steps = [_step_to_dict(row) for row in step_rows]
        item_breaks: list[ChainBreak] = []

        # 断点定位：链路缺环显式标出（不静默补全、不猜测）。
        if item.manual_item_no and item.manual_item_no not in manual_nos:
            item_breaks.append(
                ChainBreak(cid, STAGE_REGISTER, f"手册条目锚缺失：{item.manual_item_no} 未登记")
            )
        if not step_rows:
            item_breaks.append(
                ChainBreak(cid, STAGE_LEDGER, "无步骤账：R4 可追溯不满足，取数过程无法还原")
            )
        if measurement_rows and not str(item.verdict).strip():
            item_breaks.append(
                ChainBreak(cid, STAGE_JUDGE, "有实测值无判定依据：实测值在库、结论为空")
            )
        if str(item.verdict).strip():
            if not evidence_rows:
                item_breaks.append(
                    ChainBreak(cid, STAGE_EVIDENCE, "有判定无证据行：结论无法反查原始记录")
                )
            if item.verdict in (VERDICT_PASS, VERDICT_FAIL) and not measurement_rows:
                item_breaks.append(
                    ChainBreak(cid, STAGE_MEASURE, "有判定无实测值：达标/不达结论缺实测支撑")
                )
        if bool(item.confirmed) and not receipts:
            item_breaks.append(
                ChainBreak(cid, STAGE_WRITEBACK, "已人工确认但缺写回回执：结论 ↔ 工单断链")
            )

        breaks.extend(item_breaks)
        chains.append(
            CheckChain(
                check_item_id=cid,
                manual_item_no=item.manual_item_no,
                verdict=item.verdict,
                confirmed=bool(item.confirmed),
                steps=steps,
                model_calls=list(calls_by_item.get(cid, [])),
                measurements=[_measurement_to_dict(row) for row in measurement_rows],
                evidence=[str(row.evidence_line) for row in evidence_rows],
                receipts=[_receipt_to_dict(row) for row in receipts],
                breaks=item_breaks,
            )
        )

        # 比对一：装配保真——链路步骤逐字段等于库内原记录。
        for row, assembled in zip(step_rows, steps):
            consistency.total += 1
            raw = {
                "check_item_id": str(row.check_item_id),
                "step_no": int(row.seq),
                "sql_text": str(row.sql_text),
                "params": str(row.params),
                "first_row": str(row.result_first_row),
                "elapsed_ms": int(row.latency_ms),
                "operator": str(row.operator),
                "evidence_lines": str(row.evidence_line),
                "recorded_at": str(row.at),
            }
            if assembled == raw:
                consistency.matched += 1
            else:
                consistency.mismatches.append(f"{cid} seq={row.seq} 链路步骤与库内记录不一致")

        # 比对二（提供 JSONL 时）：双源核对，缺环 / 不一致点名。
        if ledger_jsonl is not None:
            db_keys = {(cid, int(row.seq)) for row in step_rows}
            for (jsonl_cid, jsonl_no), jsonl_step in jsonl_steps.items():
                if jsonl_cid != cid:
                    continue
                consistency.total += 1
                row = next((r for r in step_rows if int(r.seq) == jsonl_no), None)
                if row is None:
                    consistency.mismatches.append(
                        f"{jsonl_cid} seq={jsonl_no} JSONL 步骤无库内对应记录"
                    )
                elif _ledger_step_matches_row(jsonl_step, row):
                    consistency.matched += 1
                else:
                    consistency.mismatches.append(
                        f"{jsonl_cid} seq={jsonl_no} JSONL 步骤与库内记录字段不一致"
                    )
            for key in db_keys:
                if key not in jsonl_steps:
                    consistency.total += 1
                    consistency.mismatches.append(
                        f"{key[0]} seq={key[1]} 库内步骤在 JSONL 中缺失"
                    )

    # JSONL 中的孤儿步骤（库内无对应核查项）：显式点名，不静默丢弃。
    if ledger_jsonl is not None:
        known_items = {chain.check_item_id for chain in chains}
        for (jsonl_cid, jsonl_no) in jsonl_steps:
            if jsonl_cid not in known_items:
                consistency.total += 1
                consistency.mismatches.append(
                    f"{jsonl_cid} seq={jsonl_no} JSONL 步骤的核查项不在库内"
                )

    return BatchReplay(
        batch_no=batch.batch_no,
        batch_status=batch.status,
        chains=chains,
        model_calls_unassigned=unassigned,
        transitions=[_transition_to_dict(row) for row in store.list_transition_events(batch_no)],
        breaks=breaks,
        consistency=consistency,
        replayed_at=_now(),
    )


# ---------------------------------------------------------------------------
# 审计包导出（结构化文本 + csv + 步骤账 JSONL）
# ---------------------------------------------------------------------------


def export_audit_bundle(
    store: Store,
    batch_no: str,
    out_dir: str | Path,
    *,
    model_calls: list[ModelCallRecord] | None = None,
) -> dict[str, Any]:
    """导出单批次审计包：``audit.txt`` + ``audit.csv`` + ``step_ledger.jsonl``。

    * ``step_ledger.jsonl``：库内步骤账逐行 JSON（exec 的 LedgerStep 字段口径，
      可回填 :func:`replay_batch` 的 ``ledger_jsonl`` 做双源核对）；
      **条数与库内记录条数一致**（用例断言）。
    * ``audit.txt``：结构化文本——断点摘要 + 逐核查项链路（批次顺序）+
      批次迁移事件账。
    * ``audit.csv``：平铺行（record_type / check_item_id / seq / at / content）。

    导出内容只来自已脱敏的记录，文本字段再经 :func:`mask_secret` 清洗，
    凭据明文不入任何导出文件。返回 ``{audit_txt, audit_csv, step_ledger_jsonl,
    counts}``。
    """
    replay = replay_batch(store, batch_no, model_calls=model_calls)
    directory = Path(out_dir)
    directory.mkdir(parents=True, exist_ok=True)

    # 全量步骤账（批次作用域，按 seq / id 排序）：审计包条数与库内一致。
    step_rows = [
        _load_step_row(row)
        for row in store._query(  # 同包内直读：审计导出需要批次全量步骤（list_steps 按核查项取）
            "SELECT * FROM step_ledger WHERE batch_no = ? ORDER BY seq, id", (batch_no,)
        )
    ]

    # 脱敏纪律：只对可能携带凭据的字段（sql_text / params 取值）逐字段掩码，
    # 且只在记录入口掩码一次；其余字段是库内已脱敏记录的忠实镜像——
    # 不对组合后的 JSON 串整体再掩码（mask_secret 的贪婪匹配会把已掩码
    # token 之后的失败标记文案吃掉，损害审计保真）。
    def _masked_payload(row: Any) -> dict:
        step = _row_to_ledger_step(row)
        payload = step.to_dict()
        payload["batch_no"] = batch_no
        payload["sql_text"] = mask_secret(str(payload.get("sql_text", "")))
        # params 保持对象形态（LedgerStep.from_dict 可直接回填），逐键掩码取值。
        payload["params"] = {k: mask_secret(str(v)) for k, v in (step.params or {}).items()}
        return payload

    jsonl_path = directory / AUDIT_JSONL_NAME
    payloads = [_masked_payload(row) for row in step_rows]
    jsonl_path.write_text(
        "".join(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n" for payload in payloads),
        encoding="utf-8",
    )

    txt_path = directory / AUDIT_TXT_NAME
    txt_path.write_text(_render_audit_text(replay, batch_no, step_rows), encoding="utf-8")

    csv_path = directory / AUDIT_CSV_NAME
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(list(AUDIT_CSV_COLUMNS))
        payload_by_key = {(p["check_item_id"], int(p["step_no"])): p for p in payloads}
        for chain in replay.chains:
            for step in chain.steps:
                key = (chain.check_item_id, int(step["step_no"]))
                payload = payload_by_key.get(key, step)
                writer.writerow([
                    "step", chain.check_item_id, step["step_no"], step["recorded_at"],
                    json.dumps(payload, ensure_ascii=False, default=str),
                ])
            for call in chain.model_calls:
                writer.writerow([
                    "model_call", chain.check_item_id, "", call.recorded_at or _now(),
                    json.dumps(call.to_dict(), ensure_ascii=False),
                ])
            for measurement in chain.measurements:
                writer.writerow([
                    "measurement", chain.check_item_id, "", measurement.get("measured_at", ""),
                    json.dumps(measurement, ensure_ascii=False),
                ])
            for line in chain.evidence:
                writer.writerow([
                    "evidence", chain.check_item_id, "", "", line,
                ])
            for receipt in chain.receipts:
                writer.writerow([
                    "receipt", chain.check_item_id, "", receipt.get("created_at", ""),
                    json.dumps(receipt, ensure_ascii=False),
                ])
        for call in replay.model_calls_unassigned:
            writer.writerow([
                "model_call_unassigned", "", "", _now(),
                json.dumps(call.to_dict(), ensure_ascii=False),
            ])
        for transition in replay.transitions:
            writer.writerow([
                "transition", "", "", transition.get("at", ""),
                json.dumps(transition, ensure_ascii=False),
            ])
        for brk in replay.breaks:
            writer.writerow(["break", brk.check_item_id, "", _now(), brk.describe()])

    counts = {
        "steps": len(step_rows),
        "chains": len(replay.chains),
        "breaks": len(replay.breaks),
        "model_calls": len(model_calls or []),
        "consistency_total": replay.consistency.total,
        "consistency_matched": replay.consistency.matched,
        "consistency_rate": replay.consistency.rate,
    }
    return {
        "audit_txt": txt_path,
        "audit_csv": csv_path,
        "step_ledger_jsonl": jsonl_path,
        "counts": counts,
    }


def _masked_params_text(params_text: str) -> str:
    """params JSON 串逐键掩码（不对组合串整体再掩码，避免吃掉失败标记文案）。"""
    try:
        params = json.loads(params_text or "{}")
    except ValueError:
        return mask_secret(params_text)
    if isinstance(params, dict):
        return json.dumps({k: mask_secret(str(v)) for k, v in params.items()}, ensure_ascii=False)
    return mask_secret(params_text)


def _render_audit_text(replay: BatchReplay, batch_no: str, step_rows: list) -> str:
    """审计包结构化文本：头部 + 断点摘要 + 逐链路段 + 迁移事件账。"""
    lines = [
        "# 灾备切换核查 批次审计包",
        f"batch_no: {batch_no}",
        f"batch_status: {replay.batch_status}",
        f"generated_at: {replay.replayed_at}",
        f"chain_count: {len(replay.chains)}",
        f"step_count: {len(step_rows)}",
        f"model_call_count: {sum(len(c.model_calls) for c in replay.chains) + len(replay.model_calls_unassigned)}",
        f"break_count: {len(replay.breaks)}",
        f"consistency: {replay.consistency.matched}/{replay.consistency.total}"
        f"（一致率 {replay.consistency.rate:.2%}）",
        "",
        "== 链路断点摘要 ==",
    ]
    if replay.breaks:
        for brk in replay.breaks:
            lines.append(brk.describe())
    else:
        lines.append("（无断点）")
    lines.append("")
    lines.append("== 逐核查项链路（批次顺序）==")
    for chain in replay.chains:
        lines.append("")
        lines.append(f"--- 核查项 {chain.check_item_id}（手册条目 {chain.manual_item_no or '-'}）---")
        lines.append(f"verdict: {chain.verdict or '（无结论）'}")
        lines.append(f"confirmed: {'是' if chain.confirmed else '否'}")
        lines.append(f"ticket: {chain.receipts[-1]['ticket_id'] if chain.receipts else '（无回执）'}")
        lines.append("步骤账：")
        if chain.steps:
            for step in chain.steps:
                lines.append(
                    f"  seq={step['step_no']} at={step['recorded_at']} operator={step['operator']} "
                    f"elapsed_ms={step['elapsed_ms']}"
                )
                lines.append(f"    sql: {mask_secret(step['sql_text'])}")
                lines.append(f"    params: {_masked_params_text(step['params'])}")
                lines.append(f"    first_row: {step['first_row']}")
                lines.append(f"    evidence: {mask_secret(step['evidence_lines'])}")
        else:
            lines.append("  （无步骤账——断点见摘要）")
        if chain.model_calls:
            lines.append("模型调用：")
            for call in chain.model_calls:
                lines.append(
                    f"  request_id={call.request_id} model={call.model} host={call.base_url_host} "
                    f"tokens={call.prompt_tokens}/{call.completion_tokens} "
                    f"latency_ms={call.latency_ms} schema_valid={call.schema_valid} "
                    f"attempts={call.attempts} degraded={call.degraded} error_code={call.error_code or '-'}"
                )
        if chain.measurements:
            lines.append("实测值：")
            for measurement in chain.measurements:
                lines.append(
                    f"  {measurement['observed_value']} @ {measurement['measured_at']}"
                    f"（source={measurement['source']} tool={measurement['tool_name']}）"
                )
        if chain.evidence:
            lines.append("证据行：")
            for line in chain.evidence:
                lines.append(f"  {line}")
        if chain.breaks:
            lines.append("断点：")
            for brk in chain.breaks:
                lines.append(f"  {brk.describe()}")
    lines.append("")
    lines.append("== 批次状态迁移事件账 ==")
    if replay.transitions:
        for transition in replay.transitions:
            outcome = "ok" if transition["result"] == "ok" else f"rejected（{transition['error_code']}）"
            lines.append(
                f"  {transition['from_state']} → {transition['to_state']} "
                f"trigger={transition['trigger'] or '-'} actor={transition['actor'] or '-'} "
                f"result={outcome} at={transition['at']}"
            )
    else:
        lines.append("  （无迁移事件）")
    lines.append("")
    return "\n".join(lines)


__all__ = [
    "STAGE_REGISTER",
    "STAGE_LEDGER",
    "STAGE_MEASURE",
    "STAGE_EVIDENCE",
    "STAGE_JUDGE",
    "STAGE_CONFIRM",
    "STAGE_WRITEBACK",
    "CHAIN_STAGES",
    "AUDIT_TXT_NAME",
    "AUDIT_CSV_NAME",
    "AUDIT_JSONL_NAME",
    "AUDIT_CSV_COLUMNS",
    "ModelCallRecord",
    "import_model_call_records",
    "ChainBreak",
    "CheckChain",
    "ReplayConsistency",
    "BatchReplay",
    "replay_batch",
    "export_audit_bundle",
]