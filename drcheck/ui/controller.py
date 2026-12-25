# -*- coding: utf-8 -*-
"""批次编排服务（task 13/41）：主屏到业务管线的唯一接线口。

链路（一次导入内顺序完成，全部同步调用、不触 GUI）：

    导入投送目录（inbox/<批次号>/ 或选定目录）
      → resolve_inputs + read_manual / read_checklist
      → judge_check_item（确定性判定，模型不参与下结论）
      → 结论 / 实测值 / 证据 / 步骤账落 Store
      → batches 状态走 BatchStateMachine（未导入 → 切换中 → 核验中；
        存在待补证据项时批次停「核验中」，effective_state 返回挂起态
        「待补证据」，UI 状态条显示「核验中 · 待补证据」）
      → 表格行模型数据（CheckRow 含 check_item_id）
      → 人工逐条勾选确认（set_check_confirmed）
      → 生成整改工单（ITSMClient：确认门禁客户端侧二次把关 + 八字段 +
        Idempotency-Key；缺 ITSM_BASE_URL / ITSM_API_TOKEN 显式抛
        E_PERMISSION_MISSING 并列变量名，**不静默降级**）
      → 导出结论报告（export_conclusion_report 固定六节）

错误文案纪律：一律带 :func:`~drcheck.core.errors.describe` 处置建议；
模型相关错误经 :class:`~drcheck.exec.degrade.DegradationReport.to_ui_status`
渲染（:meth:`BatchController.degradation_status`）。

进度回调：``on_progress(step, detail, elapsed_ms)`` 由调用方（主窗口）注入，
主窗口据此切加载态并刷新「当前步骤 + 已用时」；本模块不 import 任何 Qt 控件。
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from ..batch import resolve_inputs
from ..core.errors import DrcheckError, describe
from ..core.logging_setup import get_logger
from ..exec.degrade import (
    DegradationReport,
    reason_for_error_code,
    retry_hint_for,
)
from ..ingest.checklist_reader import read_checklist
from ..ingest.manual_reader import read_manual
from ..state.batch_state import (
    HOLD_PENDING_EVIDENCE,
    STATE_ARCHIVED,
    STATE_JUDGED,
    STATE_SWITCHING,
    STATE_VERIFYING,
    BatchStateMachine,
)
from ..state.idempotency import make_idempotency_key
from ..state.store import Store
from ..verify.evidence import lookup_evidence
from ..verify.verdict import (
    ALL_VERDICTS,
    VERDICT_UNVERIFIED,
    judge_check_item,
    load_thresholds,
)
from ..writeback.itsm_client import (
    ENV_API_TOKEN,
    ENV_BASE_URL,
    ITSMClient,
    WRITEBACK_DUPLICATE,
    WRITEBACK_NEED_PROBE,
    WRITEBACK_RESOLVED_IN_FLIGHT,
    WRITEBACK_SUCCESS,
    build_ticket,
)
from ..writeback.report_export import export_conclusion_report, report_input_from_store
from ..writeback.retry_policy import WritebackFailure, WritebackFailureList
from . import theme
from .models import CheckRow

# ---------------------------------------------------------------------------
# 步骤账前缀（与 ``<阈值解析>`` / ``<ITSM写回>`` 同手法，供回放与审计识别）
# ---------------------------------------------------------------------------

#: 文件投递取数步骤前缀：本路径读快照文件、不出站 SQL，前缀如实标注。
SNAPSHOT_LEDGER_PREFIX = "<文件投递取数>"
#: 人工改判步骤前缀（破坏性操作的审计留痕）。
REJUDGE_LEDGER_PREFIX = "<人工改判>"

#: 投送根目录名（产品子目录下 ``inbox/<批次号>/``）。
INBOX_DIRNAME = "inbox"

#: 模型相关错误码 → 降级渲染（task 41 错误态用 to_ui_status 口径）。
MODEL_ERROR_CODES = frozenset(
    {
        "E_MODEL_UNREACHABLE",
        "E_MODEL_PROTOCOL_VIOLATION",
        "E_MODEL_RESPONSE_MALFORMED",
        "E_LLM_CONFIG_INVALID",
    }
)

#: 结论 → 工单严重级（流程分级，不是定性结论；工单正文只含实测值与证据）。
_SEVERITY_BY_VERDICT = {
    "不达标": "高",
    "待补证据": "中",
    "阈值未配置": "中",
    "未核验": "低",
    "达标": "低",
    "不适用": "低",
}

#: 写回受理 / 补登记的成功口径（need_probe 与失败不算出票）。
ACCEPTED_STATUSES = frozenset(
    {WRITEBACK_SUCCESS, WRITEBACK_DUPLICATE, WRITEBACK_RESOLVED_IN_FLIGHT}
)


# ---------------------------------------------------------------------------
# 结果结构
# ---------------------------------------------------------------------------


@dataclass
class BatchLoadResult:
    """一次导入 / 打开 / 重跑的结果：行模型 + 批次状态口径。"""

    batch_no: str
    rows: list[CheckRow] = field(default_factory=list)
    status: str = ""
    effective_state: str = ""
    pending_items: list[str] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    elapsed_ms: int = 0
    summary: dict[str, Any] = field(default_factory=dict)

    @property
    def on_hold(self) -> bool:
        """批次是否因待补证据项处于挂起态（状态条显示「核验中 · 待补证据」）。"""
        return self.effective_state == HOLD_PENDING_EVIDENCE


@dataclass
class TicketRunResult:
    """一次「确认并生成整改工单」的结果：出票情况 + 失败清单。"""

    batch_no: str
    outcomes: list = field(default_factory=list)
    failures: list = field(default_factory=list)
    pending_resubmit: list = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """全部条目都已出票或命中回执（无失败、无待重投）。"""
        return not self.failures and not self.pending_resubmit

    @property
    def tickets(self) -> list:
        """已受理 / 已命中回执的工单结果。"""
        return [outcome for outcome in self.outcomes if outcome.status in ACCEPTED_STATUSES]


def _progress_emitter(on_progress: Callable[[str, str, int], None] | None, started: float):
    """把可选回调包装成 ``progress(step, detail)``（自动带已用时毫秒）。"""
    if on_progress is None:
        return lambda step, detail="": None

    def emit(step: str, detail: str = "") -> None:
        on_progress(step, detail, int((time.monotonic() - started) * 1000))

    return emit


# ---------------------------------------------------------------------------
# 批次编排服务
# ---------------------------------------------------------------------------


class BatchController:
    """桌面主屏的批次编排：导入 → 跑批 → 落库 → 确认 → 写回 → 导出。

    :param store: 本地状态库（唯一数据出口；本类不持任何院内库连接）。
    :param inbox_root: 投送根目录；缺省为产品子目录下 ``inbox/``。
    :param operator: 操作者（确认位 / 步骤账 / 迁移事件留痕）。
    """

    def __init__(
        self,
        store: Store,
        *,
        inbox_root: str | Path | None = None,
        operator: str = "演练负责人",
    ) -> None:
        self.store = store
        self.machine = BatchStateMachine(store)
        self.operator = operator
        self.inbox_root = Path(inbox_root) if inbox_root else theme.ROOT / INBOX_DIRNAME
        self.log = get_logger("ui.controller")
        #: 批次号 → 投送目录（本会话内导入过 / 重跑过的批次才有记录）
        self._source_dirs: dict[str, Path] = {}

    # ------------------------------------------------------------------ 查询

    def list_inbox_batches(self) -> list[str]:
        """投送根目录下的批次号候选（``inbox/<批次号>/`` 子目录名）。"""
        if not self.inbox_root.exists():
            return []
        return sorted(
            path.name for path in self.inbox_root.iterdir() if path.is_dir()
        )

    def list_batches(self) -> list:
        """状态库内全部批次记录（按创建时刻排序）。"""
        return self.store.list_batches()

    def source_dir_of(self, batch_no: str) -> Path | None:
        """批次对应的投送目录（未记录给 None：证据回指与重跑据此判断）。"""
        return self._source_dirs.get(batch_no)

    def effective_state(self, batch_no: str) -> str:
        """批次有效状态（五主态之一；存在待补证据项时为挂起态「待补证据」）。"""
        self.store.require_batch(batch_no)
        return self.machine.effective_state(batch_no)

    def confirmed_ids(self, batch_no: str) -> list[str]:
        """库内已人工勾选确认的核查项编号（确认位的真源在状态库）。"""
        return [
            item.check_item_id
            for item in self.store.list_check_items(batch_no)
            if item.confirmed
        ]

    def itsm_env_missing(self) -> list[str]:
        """缺失的 ITSM 凭据环境变量名（状态条与错误态消费；不静默降级）。"""
        return [
            name
            for name in (ENV_BASE_URL, ENV_API_TOKEN)
            if not os.environ.get(name, "").strip()
        ]

    # ------------------------------------------------------------------ 导入跑批

    def import_batch(
        self,
        *,
        directory: str | Path | None = None,
        batch_no: str = "",
        on_progress: Callable[[str, str, int], None] | None = None,
    ) -> BatchLoadResult:
        """导入投送目录并完成跑批落库（新批次；重复批次号显式拒绝）。

        :param directory: 投送目录（含手册 xlsx / 清单 csv / thresholds.json /
            snapshots/）；缺省时按 ``inbox/<batch_no>/`` 定位。
        :raises DrcheckError: 缺件 / 批次号重复 / 不可解析等（已登记错误码，
            消息与处置建议齐备），由主窗口切错误态。
        """
        started = time.monotonic()
        target = self._resolve_directory(directory, batch_no)
        progress = _progress_emitter(on_progress, started)

        progress("解析投送目录", str(target))
        inputs = resolve_inputs(target)
        progress("读取院内阈值", inputs.thresholds_path.name)
        thresholds = load_thresholds(inputs.thresholds_path)
        batch_no = (batch_no or "").strip() or thresholds.batch_no or target.name

        progress("读取切换手册", inputs.manual_path.name)
        manual_result = read_manual(inputs.manual_path)
        progress("读取关键业务清单", inputs.checklist_path.name)
        checklist_result = read_checklist(inputs.checklist_path)

        progress("登记批次", batch_no)
        self.store.create_batch(
            batch_no, owner=self.operator, notes="投送目录：{}".format(target)
        )
        self.machine.transition(batch_no, STATE_SWITCHING, "import", self.operator)

        judgments = self._judge_all(inputs, thresholds, checklist_result, manual_result, progress)

        progress("结论与实测值落库", "{} 条核查项".format(len(judgments)))
        self._persist_judgments(batch_no, inputs, manual_result, checklist_result, judgments)

        self.machine.transition(batch_no, STATE_VERIFYING, "switch_complete", self.operator)
        self._source_dirs[batch_no] = target

        elapsed_ms = int((time.monotonic() - started) * 1000)
        result = self._load_result(batch_no, elapsed_ms)
        progress(
            "跑批完成",
            "有效状态：{} · 核查项 {} 条".format(result.effective_state, len(result.rows)),
        )
        return result

    def open_batch(
        self,
        batch_no: str,
        *,
        on_progress: Callable[[str, str, int], None] | None = None,
    ) -> BatchLoadResult:
        """打开已落库批次（纯读取行模型与有效状态，不重新跑批）。"""
        started = time.monotonic()
        progress = _progress_emitter(on_progress, started)
        progress("读取批次", batch_no)
        record = self.store.require_batch(batch_no)
        result = self._load_result(batch_no, int((time.monotonic() - started) * 1000))
        result.status = record.status
        progress("批次已打开", "{} 条核查项".format(len(result.rows)))
        return result

    def rerun_batch(
        self,
        batch_no: str,
        *,
        directory: str | Path | None = None,
        on_progress: Callable[[str, str, int], None] | None = None,
    ) -> BatchLoadResult:
        """重跑已有批次的核验：重新判定并**覆盖结论**，实测值 / 步骤账追加。

        审计只追加不删除：重跑追加新的步骤账行；勾选确认位保留（结论被覆盖
        后确认位不自动清除——是否重新确认由演练负责人掌握）。已「已判定 /
        已归档」的批次拒绝重跑（非法跃迁，带处置建议）。
        """
        started = time.monotonic()
        target = Path(directory) if directory else self._source_dirs.get(batch_no)
        if target is None:
            raise DrcheckError(
                "E_FILE_MISSING",
                "批次 {} 没有投送目录记录，无法重跑".format(batch_no),
                detail="请通过「导入演练批次」重新选择投送目录。",
            )
        record = self.store.require_batch(batch_no)
        if record.status in (STATE_JUDGED, STATE_ARCHIVED):
            raise DrcheckError(
                "E_INVALID_TRANSITION",
                "批次 {} 已处于「{}」，拒绝重跑".format(batch_no, record.status),
                detail=describe("E_INVALID_TRANSITION"),
            )
        progress = _progress_emitter(on_progress, started)

        progress("解析投送目录", str(target))
        inputs = resolve_inputs(target)
        thresholds = load_thresholds(inputs.thresholds_path)
        progress("读取切换手册", inputs.manual_path.name)
        manual_result = read_manual(inputs.manual_path)
        progress("读取关键业务清单", inputs.checklist_path.name)
        checklist_result = read_checklist(inputs.checklist_path)

        judgments = self._judge_all(inputs, thresholds, checklist_result, manual_result, progress)
        progress("覆盖结论并追加留痕", "{} 条核查项".format(len(judgments)))
        self._persist_rerun(batch_no, inputs, manual_result, checklist_result, judgments)

        if record.status == STATE_SWITCHING:
            self.machine.transition(batch_no, STATE_VERIFYING, "switch_complete", self.operator)
        self._source_dirs[batch_no] = target

        result = self._load_result(batch_no, int((time.monotonic() - started) * 1000))
        progress("重跑完成", "有效状态：{}".format(result.effective_state))
        return result

    # ------------------------------------------------------------------ 判定与落库

    def _resolve_directory(self, directory, batch_no: str) -> Path:
        """定位投送目录：显式目录优先；批次号按 ``inbox/<批次号>/``。"""
        if directory:
            path = Path(directory)
            if not path.exists():
                raise DrcheckError("E_FILE_MISSING", "投送目录不存在：{}".format(path))
            return path
        if not (batch_no or "").strip():
            raise DrcheckError(
                "E_FIELD_MISSING",
                "未提供投送目录或批次号",
                detail="把切换手册与关键业务清单放进 {}\\<批次号>\\，或现场选择目录。".format(
                    self.inbox_root
                ),
            )
        path = self.inbox_root / batch_no.strip()
        if not path.exists():
            raise DrcheckError(
                "E_FILE_MISSING",
                "投送目录不存在：{}".format(path),
                detail="先把切换手册与关键业务清单投入该目录，再点「导入演练批次」。",
            )
        return path

    def _judge_all(self, inputs, thresholds, checklist_result, manual_result, progress):
        """对全部适用且有锚的手册条目下的核查项逐条判定（确定性算子）。

        返回 ``[(CheckItem, CheckVerdict, elapsed_ms), ...]``；不适用条目与
        缺锚行只计数不判定（与 ``batch.run_batch`` 口径一致）。
        """
        grouped: dict[str, list] = {}
        for check_item in checklist_result.items:
            grouped.setdefault(check_item.manual_item_no, []).append(check_item)

        measured_at = datetime.now()
        judgments: list[tuple] = []
        not_applicable = 0
        missing_anchor = 0
        unregistered: list[str] = []
        for manual_item in manual_result.items:
            if not manual_item.has_anchor:
                missing_anchor += 1
                continue
            if not manual_item.is_applicable:
                not_applicable += 1
                continue
            items = grouped.get(manual_item.item_no, [])
            if not items:
                unregistered.append(manual_item.item_no)
            for check_item in items:
                step_started = time.monotonic()
                verdict = judge_check_item(
                    check_item, thresholds, inputs.snapshot_dir, measured_at
                )
                elapsed = int((time.monotonic() - step_started) * 1000)
                judgments.append((check_item, verdict, elapsed))
                progress(
                    "核验 {}".format(check_item.check_item_id or manual_item.item_no),
                    verdict.verdict,
                )
        self._last_run_meta = {
            "not_applicable": not_applicable,
            "missing_anchor": missing_anchor,
            "unregistered": unregistered,
        }
        return judgments

    def _persist_judgments(self, batch_no, inputs, manual_result, checklist_result, judgments) -> None:
        """新批次落库：手册条目 / 核查项 / 实测值 / 证据 / 步骤账。"""
        for manual_item in manual_result.items:
            if not manual_item.has_anchor:
                continue
            self.store.add_manual_item(
                batch_no,
                manual_item.item_no,
                item_text=manual_item.item_text,
                metric=manual_item.metric,
                threshold_source=manual_item.threshold_source,
                applicable=manual_item.applicable,
                row_no=manual_item.row_no,
                source="切换手册",
            )
        for check_item, verdict, elapsed in judgments:
            self.store.add_check_item(
                batch_no,
                check_item.check_item_id,
                manual_item_no=check_item.manual_item_no,
                system_code=check_item.system_code,
                env=check_item.env,
                table_name=check_item.table_name,
                biz_ts_column=check_item.biz_ts_column,
                metric=check_item.metric,
                threshold_value=check_item.threshold_value,
                threshold_source=check_item.threshold_source,
                row_no=check_item.row_no,
                verdict=verdict.verdict,
                issues=verdict.detail,
            )
            self._persist_item_facts(batch_no, check_item, verdict, elapsed, inputs)

    def _persist_rerun(self, batch_no, inputs, manual_result, checklist_result, judgments) -> None:
        """重跑落库：结论覆盖（set_check_verdict），事实追加（审计只增不删）。"""
        existing = {
            item.check_item_id for item in self.store.list_check_items(batch_no)
        }
        for check_item, verdict, elapsed in judgments:
            if check_item.check_item_id in existing:
                self.store.set_check_verdict(
                    batch_no, check_item.check_item_id, verdict.verdict, verdict.detail
                )
            else:
                self.store.add_check_item(
                    batch_no,
                    check_item.check_item_id,
                    manual_item_no=check_item.manual_item_no,
                    system_code=check_item.system_code,
                    env=check_item.env,
                    table_name=check_item.table_name,
                    biz_ts_column=check_item.biz_ts_column,
                    metric=check_item.metric,
                    threshold_value=check_item.threshold_value,
                    threshold_source=check_item.threshold_source,
                    row_no=check_item.row_no,
                    verdict=verdict.verdict,
                    issues=verdict.detail,
                )
            self._persist_item_facts(batch_no, check_item, verdict, elapsed, inputs)

    def _persist_item_facts(self, batch_no, check_item, verdict, elapsed, inputs) -> None:
        """单条核查项的实测值 / 证据 / 步骤账落库（导入与重跑共用）。"""
        # CheckVerdict 不带实测时刻（judge 内部已按批次统一时刻判定）；
        # 落库时刻以本条判定完成时间为准，与结论表「实测时刻」同口径格式。
        measured_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.store.add_measurement(
            batch_no,
            check_item.check_item_id,
            observed_value=verdict.observed_value,
            measured_at=measured_at,
            source="文件投递快照",
            latency_ms=elapsed,
            tool_name="judge_check_item",
            item_no=check_item.manual_item_no,
        )
        source_file = " | ".join(dict.fromkeys(verdict.evidence_files))
        for line in verdict.evidence_lines:
            self.store.add_evidence(
                batch_no,
                check_item.check_item_id,
                evidence_line=line,
                source_file=source_file,
                row_no=check_item.row_no,
            )
        seq = len(self.store.list_steps(batch_no, check_item.check_item_id)) + 1
        self.store.add_step(
            batch_no,
            check_item.check_item_id,
            seq,
            sql_text="{} 读取快照 {} · 指标 {} · 结论 {}".format(
                SNAPSHOT_LEDGER_PREFIX,
                check_item.table_name,
                check_item.metric,
                verdict.verdict,
            ),
            params=json.dumps(
                {
                    "check_item_id": check_item.check_item_id,
                    "metric": check_item.metric,
                    "threshold_value": check_item.threshold_value or "（未配置）",
                    "snapshot_dir": str(inputs.snapshot_dir),
                },
                ensure_ascii=False,
            ),
            result_first_row=json.dumps(
                {
                    "observed_value": verdict.observed_value or "（未取数）",
                    "verdict": verdict.verdict,
                    "detail": verdict.detail,
                },
                ensure_ascii=False,
            ),
            latency_ms=elapsed,
            operator=self.operator,
            evidence_line=";".join(verdict.evidence_lines),
            at=measured_at,
        )

    def _load_result(self, batch_no: str, elapsed_ms: int) -> BatchLoadResult:
        """从状态库装配结果：行模型 + 有效状态 + 挂起清单 + 摘要。"""
        record = self.store.require_batch(batch_no)
        rows = self.rows_for_batch(batch_no)
        pending = self.machine.pending_items(batch_no)
        effective = self.machine.effective_state(batch_no)
        counts: dict[str, int] = {}
        for row in rows:
            counts[row.verdict] = counts.get(row.verdict, 0) + 1
        meta = getattr(self, "_last_run_meta", {}) or {}
        summary = {
            "batch_no": batch_no,
            "status": record.status,
            "effective_state": effective,
            "check_items": len(rows),
            "verdict_counts": counts,
            "pending_items": pending,
            "not_applicable_items": meta.get("not_applicable", 0),
            "missing_anchor_rows": meta.get("missing_anchor", 0),
            "unregistered_manual_items": meta.get("unregistered", []),
        }
        return BatchLoadResult(
            batch_no=batch_no,
            rows=rows,
            status=record.status,
            effective_state=effective,
            pending_items=pending,
            issues=[],
            elapsed_ms=elapsed_ms,
            summary=summary,
        )

    def rows_for_batch(self, batch_no: str) -> list[CheckRow]:
        """状态库 → 表格行模型（核查项粒度；实测值取最新一条测量）。"""
        manual_by_no = {item.item_no: item for item in self.store.list_manual_items(batch_no)}
        rows: list[CheckRow] = []
        for item in self.store.list_check_items(batch_no):
            measurements = self.store.list_measurements(batch_no, item.check_item_id)
            observed = measurements[-1].observed_value if measurements else ""
            evidence = [
                record.evidence_line
                for record in self.store.list_evidence(batch_no, item.check_item_id)
                if str(record.evidence_line or "").strip()
            ]
            manual = manual_by_no.get(item.manual_item_no)
            check_text = ""
            if manual is not None:
                check_text = manual.item_text
            rows.append(
                CheckRow(
                    manual_item_no=item.manual_item_no,
                    check_text=check_text or "核查项 {}（{}）".format(
                        item.check_item_id, item.metric or "未登记指标"
                    ),
                    observed_value=observed or "—",
                    evidence_line=" | ".join(evidence) if evidence else "—",
                    verdict=item.verdict or VERDICT_UNVERIFIED,
                    check_item_id=item.check_item_id,
                )
            )
        return rows

    # ------------------------------------------------------------------ 确认与改判

    def confirm_check(self, batch_no: str, check_item_id: str, checked: bool) -> None:
        """人工逐条勾选确认落库（确认回写的前置：未确认项一律不外发）。"""
        self.store.set_check_confirmed(
            batch_no, check_item_id, bool(checked), operator=self.operator
        )

    def rejudge(
        self,
        batch_no: str,
        check_item_ids,
        new_verdict: str,
        *,
        reason: str = "",
    ) -> list[CheckRow]:
        """批量改判（破坏性操作；调用方必须先经二次确认）。

        覆盖指定核查项的结论并落审计步骤账（``<人工改判>`` 前缀）；
        勾选确认位保留。批次有效状态由新结论重新派生（挂起自动解除 / 复现）。
        """
        if new_verdict not in ALL_VERDICTS:
            raise DrcheckError(
                "E_FIELD_MISSING",
                "未知结论：{}".format(new_verdict),
                detail="结论只有六类：" + "、".join(ALL_VERDICTS),
            )
        record = self.store.require_batch(batch_no)
        if record.status == STATE_ARCHIVED:
            raise DrcheckError(
                "E_INVALID_TRANSITION",
                "批次 {} 已归档，拒绝改判".format(batch_no),
                detail=describe("E_INVALID_TRANSITION"),
            )
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for check_item_id in check_item_ids:
            item = self.store.require_check_item(batch_no, check_item_id)
            old = item.verdict or "（无结论）"
            if item.verdict == new_verdict:
                continue
            self.store.set_check_verdict(
                batch_no,
                check_item_id,
                new_verdict,
                "人工改判：{} → {}{}".format(old, new_verdict, "（{}".format(reason) + "）" if reason else ""),
            )
            seq = len(self.store.list_steps(batch_no, check_item_id)) + 1
            self.store.add_step(
                batch_no,
                check_item_id,
                seq,
                sql_text="{} 结论 {} → {}".format(REJUDGE_LEDGER_PREFIX, old, new_verdict),
                params=json.dumps(
                    {"operator": self.operator, "reason": reason or "（未填）"},
                    ensure_ascii=False,
                ),
                result_first_row=json.dumps({"changed_at": stamp}, ensure_ascii=False),
                latency_ms=0,
                operator=self.operator,
                evidence_line="",
                at=stamp,
            )
            self.log.info(
                "批量改判：批次 %s 核查项 %s %s → %s", batch_no, check_item_id, old, new_verdict
            )
        return self.rows_for_batch(batch_no)

    # ------------------------------------------------------------------ 写回

    def generate_tickets(
        self,
        batch_no: str,
        check_item_ids=None,
        *,
        transport=None,
        probe=None,
    ) -> TicketRunResult:
        """为已勾选确认的核查项生成整改工单（ITSMClient 全权编排）。

        :param check_item_ids: 缺省取库内全部已确认项；显式传入时客户端侧
            确认门禁仍逐条二次把关（未确认项抛 ``E_WRITEBACK_UNCONFIRMED``，
            出站 POST 次数为 0）。
        :param transport: 可注入 httpx transport（测试替身只进测试层）。
        :raises DrcheckError: 缺凭据（``E_PERMISSION_MISSING``，列变量名，
            不静默降级）或批次不存在。
        """
        record = self.store.require_batch(batch_no)
        if check_item_ids is None:
            ids = self.confirmed_ids(batch_no)
        else:
            ids = [str(item).strip() for item in check_item_ids if str(item).strip()]
        if not ids:
            raise DrcheckError(
                "E_WRITEBACK_UNCONFIRMED",
                "没有已勾选确认的核查项，拒绝生成工单",
                detail=describe("E_WRITEBACK_UNCONFIRMED"),
            )

        client = ITSMClient(store=self.store, transport=transport, operator=self.operator)
        owner_dept = record.owner or "信息科"
        result = TicketRunResult(batch_no=batch_no)
        try:
            for check_item_id in ids:
                detail = self.store.get_check_detail(check_item_id, batch_no)
                if detail is None:
                    result.failures.append(
                        WritebackFailure(
                            batch_no=batch_no,
                            check_item_id=check_item_id,
                            idempotency_key=make_idempotency_key(batch_no, check_item_id),
                            error_code="E_CHECK_ITEM_NOT_FOUND",
                            message="核查项不存在：批次 {} / {}".format(batch_no, check_item_id),
                            detail=describe("E_CHECK_ITEM_NOT_FOUND"),
                            failed_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        )
                    )
                    continue
                item = detail.check_item
                measurements = list(detail.measurements or [])
                observed = measurements[-1].observed_value if measurements else ""
                ticket = build_ticket(
                    system_name=item.system_code or "未知系统",
                    severity=_SEVERITY_BY_VERDICT.get(item.verdict, "低"),
                    observed_value=observed or "（未取数）",
                    evidence_lines=[
                        str(row.evidence_line)
                        for row in (detail.evidence or [])
                        if str(row.evidence_line or "").strip()
                    ],
                    owner_dept=owner_dept,
                    drill_batch_no=batch_no,
                    check_item_id=check_item_id,
                    item_no=item.manual_item_no,
                )
                try:
                    outcome = client.create_ticket(batch_no, check_item_id, ticket, probe=probe)
                    result.outcomes.append(outcome)
                    if outcome.status == WRITEBACK_NEED_PROBE:
                        result.pending_resubmit.append(outcome)
                except DrcheckError as exc:
                    # 客户端已把 HTTP 级失败落步骤账；门禁类错误在此补入失败清单。
                    # 单条失败不中断整批：其余条目继续，失败原因随清单导出。
                    result.failures.append(
                        WritebackFailure(
                            batch_no=batch_no,
                            check_item_id=check_item_id,
                            idempotency_key=make_idempotency_key(batch_no, check_item_id),
                            error_code=exc.code,
                            message="{}".format(exc),
                            detail=exc.detail or describe(exc.code),
                            failed_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        )
                    )
                    self.log.warning(
                        "工单生成失败（单条不中断）：批次 %s 核查项 %s 错误码 %s",
                        batch_no, check_item_id, exc.code,
                    )
        finally:
            client.close()
        return result

    def export_failures(self, failures, out_path: str | Path) -> Path:
        """导出写回失败清单（csv / 文本）：人工兜底入口，带着原因去找人。"""
        listing = WritebackFailureList()
        listing.extend(failures or [])
        return listing.export_csv(out_path)

    # ------------------------------------------------------------------ 导出与回指

    def export_report(self, batch_no: str, out_path: str | Path) -> Path:
        """导出《灾备切换演练结论》报告（固定六节；内容边界预检在导出模块内）。"""
        report = report_input_from_store(self.store, batch_no)
        return export_conclusion_report(report, out_path)

    def lookup_evidence_line(self, batch_no: str, evidence_line: str):
        """证据行回指原始行（:func:`verify.evidence.lookup_evidence`）。

        无投送目录记录或证据行不可解析时给 None（详情面板退化为「回指不可用」，
        不臆造原始行内容）。
        """
        target = self._source_dirs.get(batch_no)
        if target is None or not str(evidence_line or "").strip():
            return None
        try:
            return lookup_evidence(evidence_line, target / "snapshots")
        except DrcheckError:
            return None

    def degradation_status(self, exc: DrcheckError, batch_no: str = "") -> dict:
        """模型相关错误 → :meth:`DegradationReport.to_ui_status` 口径。

        task 41 错误态文案：原因分类 + 重试提示（``retry_hint_for``）+
        错误码处置建议；降级期间批次停「核验中」、不出结论、不写回。
        """
        reason = reason_for_error_code(exc.code)
        report = DegradationReport(
            reason=reason,
            attempts=0,
            retry_hint=retry_hint_for(reason),
            error_code=exc.code,
            batch_no=batch_no,
            verdicts=[],
        )
        status = report.to_ui_status()
        status["hint"] = exc.detail or describe(exc.code)
        return status

    # ------------------------------------------------------------------ 破坏性操作

    #: 批次作用域的表（与 ``Store.BUNDLE_TABLES`` 同口径）；删除只作用于这些表。
    _DELETE_TABLES = (
        "batches",
        "manual_items",
        "check_items",
        "measurements",
        "evidence",
        "step_ledger",
        "receipts",
        "batch_transitions",
        "entity_bindings",
        "idempotency_keys",
    )

    def delete_batch(self, batch_no: str, *, backup: bool = False) -> Path | None:
        """删除本地状态库中一个批次的全部记录（破坏性；调用方先二次确认）。

        .. warning:: 接口缺口的临时代码
            :class:`~drcheck.state.store.Store` 当前**没有公开删除接口**
            （本任务只读边界：不改 ``state/**``）。此方法经 store 连接在
            单事务内完成删除；若 Store 后续公开 ``delete_batch``，应把本
            方法改为直接转调（缺口已在集成报告中登记给主 Agent）。
        """
        self.store.require_batch(batch_no)
        backup_path: Path | None = None
        if backup:
            backup_path = self.store.export_batch(batch_no)
        conn = self.store._conn  # 临时口径：见方法 docstring 的缺口说明
        conn.execute("BEGIN IMMEDIATE")
        try:
            for table in self._DELETE_TABLES:
                conn.execute("DELETE FROM {} WHERE batch_no = ?".format(table), (batch_no,))
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        self.store.release_batch(batch_no)  # 未持锁时为 no-op
        self._source_dirs.pop(batch_no, None)
        self.log.warning(
            "删除本地批次：%s（备份=%s）", batch_no, backup_path if backup_path else "无"
        )
        return backup_path


__all__ = [
    "ACCEPTED_STATUSES",
    "BatchController",
    "BatchLoadResult",
    "INBOX_DIRNAME",
    "MODEL_ERROR_CODES",
    "REJUDGE_LEDGER_PREFIX",
    "SNAPSHOT_LEDGER_PREFIX",
    "TicketRunResult",
]
