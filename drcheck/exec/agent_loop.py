# -*- coding: utf-8 -*-
"""模型取数主循环（M2，task 9）。

对齐源产品「模型现场写码并真跑 → 解析 → 执行 → 写 memory」主路径
（github_ref/smolagents agents.py:1638 ``CodeAgent._step_stream`` 与
memory.py:51 ``ActionStep``），改写为院内核查语境：

    手册条目 + 关键业务清单 + 运行时阈值 → 调 ModelGateway → 结构化输出校验
    → sql_guard → schema_probe → 经注入 ConnFactory 在只读连接上真跑
    → 结果回喂下一轮（≤3 轮）。

取舍说明（对照源产品，主 Agent 记入 progress.txt）：

* **执行对象**：源产品执行任意 Python 代码块（parse_code_blobs →
  python_executor）；本循环执行**白名单只读 SQL**——模型输出先过
  output_contract 六字段校验，再过 sql_guard 与 schema_probe，最后才在
  只读连接上真跑。安全边界从「受限解释器」换成「SQL 白名单 + 只读连接」。
* **终止信号**：源产品用 final_answer 代码块（``is_final_answer``）收尾；
  本循环用 notes 字段的完成标记 ``data_fetch_complete``（见
  prompt_builder.COMPLETION_MARKER）——不破坏六字段契约，也不授予模型
  任何结论权（判定一律由确定性算子出）。
* **记账结构**：源产品 ActionStep 记 model_input_messages / code_action /
  observations / token_usage；本循环把取数链路落到演练证据链——
  step_ledger.LedgerStep 六项留痕（SQL 原文 / 入参 / 结果首行 / 耗时 /
  操作者 / 证据行，入参经 mask_secret 脱敏）+ 统一 Measurement
  （core/measurement.py，三形态 conformance 契约）。
* **失败处置**：协议违规丢弃该轮并要求重写（≤2 次），仍违规转降级
  （exec/degrade，三不原则：不出结论、不推进批次状态、不写回 ITSM）；
  schema 预检不过让模型重写（≤2 次），仍不过标「待补证据（字段/权限）」
  并可导出权限申请清单（adapters/permission_export）；模型不可达同降级。
* **连接注入**：与 schema_probe 同模式——真实执行连接由只读连接池
  （exec/readonly_pool.py，他人负责）在集成阶段经 ConnFactory 接入，
  本模块不 import 它、不持有任何驱动与凭据。

新错误码（字符串码，交主 Agent 登记）：无新增——本循环只复用
E_MODEL_UNREACHABLE / E_MODEL_PROTOCOL_VIOLATION / E_SCHEMA_* /
E_DB_NO_PERMISSION 等既有与已报告错误码。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from ..adapters.permission_export import PermissionFailure, PermissionRequestExporter
from ..core.errors import E_MODEL_PROTOCOL_VIOLATION
from ..core.measurement import Measurement
from ..verify.evidence import EntityRef
from ..verify.verdict import VERDICT_MISSING
from .degrade import DegradationReport, DegradeController, reason_for_error_code, retry_hint_for
from .output_contract import Violation, build_manual_checklist_ticket
from .prompt_builder import COMPLETION_MARKER, build_prompt
from .schema_probe import (
    E_NO_PERMISSION,
    ConnFactory,
    ProbeRequest,
    SchemaProber,
    guard_then_probe,
)
from .sql_guard import SqlGuardConfig
from .step_ledger import LedgerStep, StepLedger
from .tool_catalog import ToolCatalog

# ---- 状态常量（CheckRunResult.status） ----
STATUS_MEASURED = "measured"                  # 取数成功：Measurement 产出（结论归判定层）
STATUS_AWAITING_EVIDENCE = "awaiting_evidence"  # 待补证据（字段/权限/轮次用尽）
STATUS_DEGRADED = "degraded"                  # 模型不可达/协议违规用尽 → 人工勾选模板
STATUS_INPUT_REJECTED = "input_rejected"      # 非法入参在进模型前被拒（模型调用次数 0）

# 主循环参数：每核查项模型调用 ≤3 轮；协议违规与执行侧违规各自重写 ≤2 次
DEFAULT_MAX_ROUNDS = 3
DEFAULT_MAX_REWRITES = 2

# 证据行上限（步骤账只留前 N 行回指，防大结果集撑爆账本）
EVIDENCE_LINE_LIMIT = 20

# Measurement.tool_name：只读 SQL 主循环路径的取数工具名
TOOL_NAME = "agent_loop_readonly_sql"


@dataclass
class RoundObservation:
    """一轮的观测记录（回喂链路的内存版；落盘版是 LedgerStep）。"""

    round_no: int
    stage: str  # executed / protocol_violation / blocked_by_guard / probe_failed / binding_mismatch / execution_failed
    sql_text: str = ""
    first_row: object = None
    elapsed_ms: float = 0.0
    detail: str = ""


@dataclass
class CheckRunResult:
    """单核查项一次主循环运行的完整结果。

    :param verdict: 六类结论之一或空串。**降级与轮次耗尽不出结论**（空串）；
        待补证据由确定性预检/门禁指向（VERDICT_MISSING），不是模型判断。
    :param degradation: 降级报告（仅 STATUS_DEGRADED 非空）。
    """

    check_item_id: str
    status: str
    verdict: str = ""
    detail: str = ""
    measurement: Measurement | None = None
    observations: list[RoundObservation] = field(default_factory=list)
    ledger_steps: list[LedgerStep] = field(default_factory=list)
    tickets: list[dict] = field(default_factory=list)
    degradation: DegradationReport | None = None
    permission_failures: list[PermissionFailure] = field(default_factory=list)
    model_calls: int = 0


def export_permission_requests(
    failures: list[PermissionFailure], out_dir: Path
) -> tuple[Path, Path] | None:
    """有权限失败时导出权限申请清单（csv + 纯文本）；无失败返回 None。

    调用 adapters/permission_export（task 30 已完成）：只收集
    E_DB_NO_PERMISSION 类失败，按 库/env/schema/表 聚合去重。
    """
    if not failures:
        return None
    exporter = PermissionRequestExporter(failures)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    return (
        exporter.export_csv(out / "permission-requests.csv"),
        exporter.export_text(out / "permission-requests.txt"),
    )


class AgentLoop:
    """模型取数主循环（每核查项 ≤3 轮：写码 → 校验 → 预检 → 真跑 → 回喂）。

    :param gateway: ModelGateway 或同签名替身（``complete(messages,
        check_item_id=...) -> GatewayResult``）。
    :param conn_factory: 注入的只读连接工厂（与 schema_probe 同模式）。
    :param catalog: 工具目录；注入后在模型调用前做入参校验门禁。
    :param ledger: 步骤账；注入后每轮真跑落六项留痕。
    :param operator: 操作者（步骤账留痕）。
    :param store / batch_no: 可选——Measurement 与步骤账持久化到状态库。
    :param degrade: DegradeController；注入后降级走完整编排（模板 + 门禁 + 日志）。
    :param prober: 可选共享预检器（批次内缓存复用）；缺省每循环自建。
    :param guard_config: 可选 SQL 白名单配置。
    """

    def __init__(
        self,
        *,
        gateway: Any,
        conn_factory: ConnFactory,
        catalog: ToolCatalog | None = None,
        ledger: StepLedger | None = None,
        operator: str = "drcheck-agent",
        store: Any | None = None,
        batch_no: str = "",
        degrade: DegradeController | None = None,
        prober: SchemaProber | None = None,
        guard_config: SqlGuardConfig | None = None,
        max_rounds: int = DEFAULT_MAX_ROUNDS,
        max_rewrites: int = DEFAULT_MAX_REWRITES,
    ) -> None:
        self._gateway = gateway
        self._conn_factory = conn_factory
        self._catalog = catalog
        self._ledger = ledger
        self._operator = operator
        self._store = store
        self._batch_no = batch_no
        self._degrade = degrade
        self._prober = prober or SchemaProber(conn_factory)
        self._guard_config = guard_config
        self._max_rounds = max_rounds
        self._max_rewrites = max_rewrites

    # ---- 主入口 ----

    def run_check_item(
        self,
        manual_item: Any,
        check_item: Any,
        thresholds: Any | None = None,
    ) -> CheckRunResult:
        """跑一个核查项的取数主循环（结论装配不在本模块：判定归 verdict 层）。"""
        check_item_id = str(getattr(check_item, "check_item_id", "") or "")

        # 0) 工具入参门禁：非法入参在进模型前就被拒（不浪费一次模型调用）
        if self._catalog is not None:
            request = self._catalog.build_request_from_check_item(check_item)
            violations = self._catalog.check_request(request)
            if violations:
                detail = "；".join(f"[{v.code}] {v.field}：{v.reason}" for v in violations)
                return CheckRunResult(
                    check_item_id=check_item_id,
                    status=STATUS_INPUT_REJECTED,
                    verdict=VERDICT_MISSING,  # 清单绑定缺项/越权 → 待补证据（确定性指向）
                    detail=f"入参门禁拒绝（未调用模型）：{detail}",
                    model_calls=0,
                )

        # 1) 提示词装配（手册条目 + 清单条目 + 阈值摘要 + 取数方向约束 + 工具目录）
        bundle = build_prompt(
            manual_item,
            [check_item],
            thresholds=thresholds,
            visible_scope=self._catalog.visible_tables if self._catalog is not None else (),
            tool_catalog_text=self._catalog.prompt_text() if self._catalog is not None else "",
        )
        messages: list[dict] = bundle.messages()

        observations: list[RoundObservation] = []
        ledger_steps: list[LedgerStep] = []
        permission_failures: list[PermissionFailure] = []
        measurement: Measurement | None = None
        model_calls = 0
        protocol_rewrites = 0
        exec_rewrites = 0

        # 2) 主循环：≤3 轮
        for round_no in range(1, self._max_rounds + 1):
            model_calls += 1
            result = self._gateway.complete(messages, check_item_id=check_item_id)

            # 2a) 模型不可达 / 配置错误 / 协议违规用尽 → 降级（三不原则）
            if not result.ok:
                if (
                    result.error_code == E_MODEL_PROTOCOL_VIOLATION
                    and protocol_rewrites < self._max_rewrites
                ):
                    protocol_rewrites += 1
                    observations.append(
                        RoundObservation(round_no, "protocol_violation", detail=result.message)
                    )
                    messages = messages + [self._rewrite_feedback(
                        "协议违规", result.message or "输出不符合六字段契约或含结论字段"
                    )]
                    continue
                return self._degrade_path(
                    result, check_item, manual_item, thresholds,
                    observations, ledger_steps, permission_failures, model_calls,
                )

            payload = result.payload or {}
            sql_text = str(payload.get("sql", "") or "")

            # 2b) 清单绑定核对：SQL 必须引用清单登记的表（防查错库）
            bound_table = str(getattr(check_item, "table_name", "") or "").strip().lower()
            declared = {str(t).strip().lower() for t in payload.get("tables", [])}
            if bound_table and bound_table not in declared:
                if exec_rewrites < self._max_rewrites:
                    exec_rewrites += 1
                    observations.append(RoundObservation(
                        round_no, "binding_mismatch", sql_text,
                        detail=f"SQL 未引用清单登记表 {bound_table}",
                    ))
                    messages = messages + [self._rewrite_feedback(
                        "绑定不符",
                        f"清单登记的表是 {bound_table}，你的 SQL 未引用它；只围绕该表取数，不得查错库。",
                    )]
                    continue
                return self._awaiting_evidence(
                    check_item, observations, ledger_steps, permission_failures, model_calls,
                    detail=f"绑定核对重写用尽：SQL 始终未引用清单登记表 {bound_table}",
                )

            # 2c) sql_guard → schema_probe（固定串联；预检不过只落错误码）
            orch = guard_then_probe(
                sql_text,
                self._probe_request(check_item, payload),
                self._conn_factory,
                self._guard_config,
                self._prober,
            )
            if orch.stage == "blocked_by_guard":
                if exec_rewrites < self._max_rewrites:
                    exec_rewrites += 1
                    guard_detail = "；".join(
                        f"[{v.code}] {v.snippet}：{v.suggestion}" for v in orch.guard.violations
                    )
                    observations.append(RoundObservation(
                        round_no, "blocked_by_guard", sql_text, detail=guard_detail
                    ))
                    messages = messages + [self._rewrite_feedback("白名单拦截", guard_detail)]
                    continue
                return self._awaiting_evidence(
                    check_item, observations, ledger_steps, permission_failures, model_calls,
                    detail=f"白名单拦截重写用尽：{guard_detail}",
                )
            if orch.stage == "probe_failed":
                probe = orch.probe
                code = probe.code if probe else ""
                if code == E_NO_PERMISSION:
                    # 无权限 → 收集权限失败（供申请清单导出），处置同预检不过
                    permission_failures.append(PermissionFailure(
                        system_code=str(getattr(check_item, "system_code", "") or ""),
                        env=str(getattr(check_item, "env", "") or ""),
                        table_name=str(getattr(check_item, "table_name", "") or ""),
                        column=str(getattr(check_item, "biz_ts_column", "") or ""),
                        manual_item_no=str(getattr(check_item, "manual_item_no", "") or ""),
                        check_item_id=check_item_id,
                        error_code="E_DB_NO_PERMISSION",  # 登记码（申请清单只收这一类）
                    ))
                if exec_rewrites < self._max_rewrites:
                    exec_rewrites += 1
                    probe_detail = probe.message if probe else "预检失败"
                    observations.append(RoundObservation(
                        round_no, "probe_failed", sql_text, detail=f"[{code}] {probe_detail}"
                    ))
                    messages = messages + [self._rewrite_feedback(
                        "预检不过",
                        f"[{code}] {probe_detail}。请按真实表头重写 SQL；缺字段/无权限时不得猜测列名。",
                    )]
                    continue
                return self._awaiting_evidence(
                    check_item, observations, ledger_steps, permission_failures, model_calls,
                    detail=f"预检不过（判待补证据：字段/权限）：[{code}] {probe_detail}",
                    probe_code=code,
                )

            # 2d) 在只读连接上真跑全量取数（orch.full_fetch_sql 已过 guard+probe）
            started = time.monotonic()
            try:
                conn = self._conn_factory()
                cursor = conn.execute(orch.full_fetch_sql)
                rows = list(cursor.fetchall() or [])
            except Exception as exc:
                observations.append(RoundObservation(
                    round_no, "execution_failed", sql_text,
                    detail=f"{type(exc).__name__}: {exc}",
                ))
                return self._awaiting_evidence(
                    check_item, observations, ledger_steps, permission_failures, model_calls,
                    detail=f"只读执行失败（不静默改写实测值）：{type(exc).__name__}: {exc}",
                )
            elapsed_ms = (time.monotonic() - started) * 1000
            first_row = list(rows[0]) if rows else None

            # 2e) 步骤记账：六项留痕（入参经 mask_secret 脱敏；提示词只存哈希与摘要）
            evidence_lines = self._evidence_lines(check_item, rows)
            params = {
                "system_code": str(getattr(check_item, "system_code", "") or ""),
                "env": str(getattr(check_item, "env", "") or ""),
                "table_name": str(getattr(check_item, "table_name", "") or ""),
                "column": str(getattr(check_item, "biz_ts_column", "") or ""),
                "metric": str(getattr(check_item, "metric", "") or ""),
            }
            if self._ledger is not None:
                step = self._ledger.record(
                    check_item_id=check_item_id,
                    sql_text=sql_text,
                    params=params,
                    first_row=first_row,
                    elapsed_ms=elapsed_ms,
                    operator=self._operator,
                    evidence_lines=evidence_lines,
                    prompt=bundle.full_text,
                )
                ledger_steps.append(step)

            # 2f) 统一 Measurement（三形态 conformance：仅 tool_name 允许不同）
            measurement = Measurement(
                item_no=str(getattr(manual_item, "item_no", "") or getattr(check_item, "manual_item_no", "") or ""),
                check_item_id=check_item_id,
                observed_value=self._observed_value(first_row),
                measured_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                source=".".join(
                    part for part in (
                        str(getattr(check_item, "system_code", "") or ""),
                        str(getattr(check_item, "env", "") or ""),
                        str(getattr(check_item, "table_name", "") or ""),
                        str(getattr(check_item, "biz_ts_column", "") or "") or "*",
                    ) if part
                ),
                evidence_lines=evidence_lines,
                sql_text=sql_text,
                latency_ms=int(elapsed_ms),
                tool_name=TOOL_NAME,
                env=str(getattr(check_item, "env", "") or ""),
            )
            # 2f') 可选持久化：Measurement 与步骤账落状态库
            self._persist(measurement, params, first_row, elapsed_ms, evidence_lines, round_no)
            observations.append(RoundObservation(
                round_no, "executed", sql_text, first_row, elapsed_ms,
                f"取到 {len(rows)} 行",
            ))

            # 2g) 完成标记 → 结束；否则结果回喂下一轮
            notes = str(payload.get("notes", "") or "")
            if COMPLETION_MARKER in notes:
                break
            messages = messages + [
                {"role": "assistant", "content": json.dumps(payload, ensure_ascii=False)},
                {"role": "user", "content": (
                    f"第 {round_no} 轮取数结果：SQL={sql_text}；结果首行={first_row}；"
                    f"耗时 {elapsed_ms:.1f} 毫秒。若本核查项取数完毕，请在 notes 写入 "
                    f"{COMPLETION_MARKER}；否则继续完善 SQL（仍只允许只读取数）。"
                )},
            ]

        # 3) 轮次用尽：有成功执行 → measured；无 → 待补证据
        if measurement is not None:
            return CheckRunResult(
                check_item_id=check_item_id,
                status=STATUS_MEASURED,
                verdict="",  # 结论归判定层（确定性算子），主循环不出结论
                detail=f"取数完成（{len(observations)} 轮观测，模型调用 {model_calls} 次）",
                measurement=measurement,
                observations=observations,
                ledger_steps=ledger_steps,
                permission_failures=permission_failures,
                model_calls=model_calls,
            )
        return self._awaiting_evidence(
            check_item, observations, ledger_steps, permission_failures, model_calls,
            detail="轮次用尽仍未产出可执行的只读取数（未下结论）",
        )

    # ---- 内部分支 ----

    def _probe_request(self, check_item: Any, payload: dict) -> ProbeRequest:
        """预检请求：以清单绑定表为权威锚，列用模型声明的列（防幻觉列名）。

        expected_metric 留空：试跑返回列与指标名的匹配归判定层，预检只核
        表列存在性、类型与权限（与 schema_probe 的口径一致）。
        """
        table = str(getattr(check_item, "table_name", "") or "").strip()
        if not table:
            tables = payload.get("tables") or []
            table = str(tables[0]).strip() if tables else ""
        columns = tuple(str(c) for c in (payload.get("columns") or []) if str(c).strip())
        if not columns:
            bound_column = str(getattr(check_item, "biz_ts_column", "") or "").strip()
            columns = (bound_column,) if bound_column else ()
        return ProbeRequest(
            env=str(getattr(check_item, "env", "") or ""),
            table=table,
            columns=columns,
            expected_metric="",
        )

    @staticmethod
    def _evidence_lines(check_item: Any, rows: list) -> list[str]:
        """证据行：system.env.table.column@行号（行号 1-based 含表头，数据行从 2 起）。"""
        ref = EntityRef(
            str(getattr(check_item, "system_code", "") or ""),
            str(getattr(check_item, "env", "") or ""),
            str(getattr(check_item, "table_name", "") or ""),
            str(getattr(check_item, "biz_ts_column", "") or "") or "*",
        )
        return [ref.evidence(idx + 2) for idx in range(min(len(rows), EVIDENCE_LINE_LIMIT))]

    @staticmethod
    def _observed_value(first_row: object) -> str:
        """实测值：单列取该列值，多列取整行 JSON（与快照路径同口径为字符串）。"""
        if first_row is None:
            return ""
        if isinstance(first_row, (list, tuple)) and len(first_row) == 1:
            return str(first_row[0])
        return json.dumps(first_row, ensure_ascii=False, default=str)

    @staticmethod
    def _rewrite_feedback(kind: str, detail: str) -> dict:
        """重写回喂消息：携带违规/拦截原因（不复述结论词原文）。"""
        return {
            "role": "user",
            "content": f"[{kind}] {detail}\n请据此重写，仍按六字段 JSON 输出，只取数写码、不下结论。",
        }

    def _degrade_path(
        self,
        result: Any,
        check_item: Any,
        manual_item: Any,
        thresholds: Any,
        observations: list[RoundObservation],
        ledger_steps: list[LedgerStep],
        permission_failures: list[PermissionFailure],
        model_calls: int,
    ) -> CheckRunResult:
        """降级分支：人工勾选模板；**不出结论、不推进批次状态、不写回 ITSM**。"""
        check_item_id = str(getattr(check_item, "check_item_id", "") or "")
        error_code = str(getattr(result, "error_code", "") or "")
        message = str(getattr(result, "message", "") or "")
        attempts = int(getattr(getattr(result, "audit", None), "attempts", 0) or 0)
        violations = [Violation(error_code, "", message)] if message else []

        if self._degrade is not None:
            report = self._degrade.handle_unreachable(
                error_code=error_code or "E_MODEL_UNREACHABLE",
                message=message,
                attempts=attempts,
                check_items=[check_item],
                manual_items_by_no=(
                    {str(getattr(manual_item, "item_no", "")): manual_item}
                    if manual_item is not None else None
                ),
                thresholds=thresholds,
                violations=violations,
            )
        else:
            reason = reason_for_error_code(error_code)
            report = DegradationReport(
                reason=reason,
                attempts=attempts,
                retry_hint=retry_hint_for(reason),
                tickets=[build_manual_checklist_ticket(
                    violations, check_item_id,
                    manual_item=manual_item, check_item=check_item,
                    thresholds=thresholds, reason=reason, attempts=attempts,
                )],
                error_code=error_code,
                batch_no=self._batch_no,
                verdicts=[],
            )
        return CheckRunResult(
            check_item_id=check_item_id,
            status=STATUS_DEGRADED,
            verdict="",  # 降级不出结论
            detail=f"模型降级（{report.reason}）：{message}",
            observations=observations,
            ledger_steps=ledger_steps,
            tickets=report.tickets,
            degradation=report,
            permission_failures=permission_failures,
            model_calls=model_calls,
        )

    def _awaiting_evidence(
        self,
        check_item: Any,
        observations: list[RoundObservation],
        ledger_steps: list[LedgerStep],
        permission_failures: list[PermissionFailure],
        model_calls: int,
        *,
        detail: str,
        probe_code: str = "",
    ) -> CheckRunResult:
        """待补证据分支：确定性指向（字段/权限），不是模型判断。"""
        if probe_code == E_NO_PERMISSION and permission_failures:
            detail = detail + "（已收集权限失败记录，可导出权限申请清单）"
        return CheckRunResult(
            check_item_id=str(getattr(check_item, "check_item_id", "") or ""),
            status=STATUS_AWAITING_EVIDENCE,
            verdict=VERDICT_MISSING,
            detail=detail,
            observations=observations,
            ledger_steps=ledger_steps,
            permission_failures=permission_failures,
            model_calls=model_calls,
        )

    def _persist(
        self,
        measurement: Measurement,
        params: dict,
        first_row: object,
        elapsed_ms: float,
        evidence_lines: list[str],
        round_no: int,
    ) -> None:
        """可选持久化：Measurement 与步骤账落状态库（只经 Store 公共接口）。"""
        if self._store is None or not self._batch_no:
            return
        self._store.add_measurement(
            self._batch_no,
            measurement.check_item_id,
            observed_value=measurement.observed_value,
            measured_at=measurement.measured_at,
            source=measurement.source,
            sql_text=measurement.sql_text,
            latency_ms=measurement.latency_ms,
            tool_name=measurement.tool_name,
            item_no=measurement.item_no,
        )
        self._store.add_step(
            self._batch_no,
            measurement.check_item_id,
            round_no,
            sql_text=measurement.sql_text,
            params=json.dumps(params, ensure_ascii=False),
            result_first_row=json.dumps(first_row, ensure_ascii=False, default=str),
            latency_ms=int(elapsed_ms),
            operator=self._operator,
            evidence_line=";".join(evidence_lines),
        )


__all__ = [
    "DEFAULT_MAX_REWRITES",
    "DEFAULT_MAX_ROUNDS",
    "EVIDENCE_LINE_LIMIT",
    "STATUS_AWAITING_EVIDENCE",
    "STATUS_DEGRADED",
    "STATUS_INPUT_REJECTED",
    "STATUS_MEASURED",
    "TOOL_NAME",
    "AgentLoop",
    "CheckRunResult",
    "RoundObservation",
    "export_permission_requests",
]
