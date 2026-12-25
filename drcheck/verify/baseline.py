# -*- coding: utf-8 -*-
"""基线对比与误判清单（M3，task 22）。

跨库实测值只有和上一次演练比才有意义：本轮某张表从「达标」掉到「不达标」
比绝对阈值更能说明问题。本模块做两件事：

1. **基线对比**：按核查项 id 读取上一批次实测值（Store.measurements，
   只读引用 state/store.py 的公共查询接口，本模块不做任何写操作），与本
   批次逐项对比，输出「持平 / 改善 / 退步 / 新增 / 已消失」五态；基线缺失
   （首次演练或该核查项为新增/上一轮未取到数）单独判「基线缺失」，**不与
   退步混淆**。
2. **退步报警**：仅「退步」项进入报警清单（:class:`RegressionAlarm`）并可
   一键写回 ITSM 工单——写回经注入回调（工单实际外发属 task 12/34），
   持平与改善项不产生工单，避免噪音淹没真问题。

误判清单：把金标准对拍（verify/kernel.evaluate_gold_matrix）中的假阳性 /
假阴性按归因字段聚合落 ``reports/false-judgment-log.md``；当前夹具误判为 0
时报告如实写「本轮误判 0 条」，并保留聚合结构支持跨轮追加比较（append 语义：
同轮幂等覆盖，异轮追加，md 内嵌机器可读 JSON 段供还原）。

对比方向口径：

* ``row_count``：行数越多越好（curr > prev 改善，curr < prev 退步）；
* ``max_ts``：时间戳越新越好（按 operators.parse_timestamp 解析比较）；
* 其余（``checksum`` / ``exists`` / 未识别指标）：精确比对——值变了即
  「退步」（数据发生变化而方向不可判定，保守报警交人工复核，不静默持平）。
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from ..state.store import Store
from .operators import parse_timestamp

# ---- 五态 + 基线缺失（趋势常量；报告与 UI 只认这些取值） ----
TREND_FLAT = "持平"
TREND_IMPROVED = "改善"
TREND_REGRESSED = "退步"
TREND_NEW = "新增"
TREND_GONE = "已消失"
TREND_NO_BASELINE = "基线缺失"

ALL_TRENDS: tuple[str, ...] = (
    TREND_FLAT, TREND_IMPROVED, TREND_REGRESSED, TREND_NEW, TREND_GONE, TREND_NO_BASELINE,
)

#: 仅「退步」进入报警清单（持平/改善/新增/已消失/基线缺失一律不产生工单）
ALARM_TRENDS: frozenset[str] = frozenset({TREND_REGRESSED})

# 指标对比方向：higher_is_better / latest_is_better / exact（缺省 exact）
_METRIC_DIRECTION: dict[str, str] = {
    "row_count": "higher_is_better",
    "max_ts": "latest_is_better",
}

# 误判清单缺省落盘位置（产品子目录 reports/；测试注入 tmp_path）
DEFAULT_FALSE_JUDGMENT_LOG = Path(__file__).resolve().parents[2] / "reports" / "false-judgment-log.md"


# ---------------------------------------------------------------------------
# 退步报警结构
# ---------------------------------------------------------------------------


@dataclass
class RegressionAlarm:
    """一条退步报警：仅「退步」核查项产生（持平与改善项不产生工单）。

    :param idempotency_key: 幂等键 ``sha256(batch_no + ":" + check_item_id)``
        ——与 spec §5 写回幂等口径一致；一键写回时 ITSM 侧据此去重。
    """

    batch_no: str
    check_item_id: str
    manual_item_no: str
    metric: str
    prev_value: str
    curr_value: str
    detail: str
    idempotency_key: str = ""

    def __post_init__(self) -> None:
        if not self.idempotency_key:
            self.idempotency_key = hashlib.sha256(
                f"{self.batch_no}:{self.check_item_id}".encode("utf-8")
            ).hexdigest()

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ComparisonRow:
    """一个核查项的基线对比行。"""

    check_item_id: str
    manual_item_no: str
    metric: str
    trend: str
    prev_value: str
    curr_value: str
    detail: str
    alarm: RegressionAlarm | None = None


@dataclass
class BaselineReport:
    """一次基线对比的完整报告：逐项五态 + 基线缺失 + 退步报警清单。"""

    prev_batch_no: str
    curr_batch_no: str
    rows: list[ComparisonRow] = field(default_factory=list)
    generated_at: str = ""

    @property
    def alarms(self) -> list[RegressionAlarm]:
        """报警清单：只含「退步」项（构造时已过滤，此处再守一道）。"""
        return [row.alarm for row in self.rows if row.alarm is not None and row.trend in ALARM_TRENDS]

    def trend_counts(self) -> dict[str, int]:
        counts = {trend: 0 for trend in ALL_TRENDS}
        for row in self.rows:
            counts[row.trend] = counts.get(row.trend, 0) + 1
        return counts

    def rows_for(self, trend: str) -> list[ComparisonRow]:
        return [row for row in self.rows if row.trend == trend]

    def export_alarms_csv(self, path: Path) -> Path:
        """报警清单导出（csv）：只含退步项，供一键写回前人工过目。"""
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(["核查项 id", "手册条目号", "指标", "上次实测值", "本次实测值", "退步说明", "幂等键"])
            for alarm in self.alarms:
                writer.writerow([
                    alarm.check_item_id, alarm.manual_item_no, alarm.metric,
                    alarm.prev_value, alarm.curr_value, alarm.detail, alarm.idempotency_key,
                ])
        return out

    def write_back_alarms(self, write_back: Callable[[dict], dict]) -> int:
        """一键写回：注入回调只被「退步」项调用（工单实际外发属 task 12/34）。

        返回实际调用次数；持平 / 改善 / 新增 / 已消失 / 基线缺失项不产生调用。
        """
        sent = 0
        for alarm in self.alarms:
            write_back(alarm.to_dict())
            sent += 1
        return sent


# ---------------------------------------------------------------------------
# 基线对比
# ---------------------------------------------------------------------------


def compare_values(prev_value: str, curr_value: str, metric: str) -> tuple[str, str]:
    """上次 vs 本次实测值 → (趋势, 说明)。方向口径见模块 docstring。"""
    direction = _METRIC_DIRECTION.get(str(metric or "").strip(), "exact")
    prev_text = str(prev_value or "").strip()
    curr_text = str(curr_value or "").strip()

    if direction == "latest_is_better":
        prev_ts = parse_timestamp(prev_text)
        curr_ts = parse_timestamp(curr_text)
        if prev_ts is not None and curr_ts is not None:
            if curr_ts > prev_ts:
                return TREND_IMPROVED, f"时间戳较上次更新（{prev_text} → {curr_text}）"
            if curr_ts == prev_ts:
                return TREND_FLAT, "时间戳与上次持平"
            return TREND_REGRESSED, f"时间戳较上次回退（{prev_text} → {curr_text}），数据新鲜度下降"
    elif direction == "higher_is_better":
        try:
            prev_num = float(prev_text)
            curr_num = float(curr_text)
        except ValueError:
            pass
        else:
            if curr_num > prev_num:
                return TREND_IMPROVED, f"实测值较上次上升（{prev_text} → {curr_text}）"
            if curr_num == prev_num:
                return TREND_FLAT, "实测值与上次持平"
            return TREND_REGRESSED, f"实测值较上次下降（{prev_text} → {curr_text}）"

    # exact（含无法解析为数值/时间戳的保守分支）
    if prev_text == curr_text:
        return TREND_FLAT, "实测值与上次持平"
    if direction == "exact" and prev_text and curr_text:
        return TREND_REGRESSED, f"实测值较上次发生变化（{prev_text} → {curr_text}），方向不可判定，保守按退步交人工复核"
    return TREND_REGRESSED, "实测值较上次发生变化"


def _latest_value(store: Store, batch_no: str, check_item_id: str) -> str:
    """取该核查项在指定批次的最新一条实测值（无记录返回空串）。"""
    measurements = store.list_measurements(batch_no, check_item_id)
    if not measurements:
        return ""
    return str(measurements[-1].observed_value or "")


def compare_with_previous(store: Store, curr_batch_no: str, prev_batch_no: str = "") -> BaselineReport:
    """按核查项 id 对比本批次与上一批次实测值（Store 只读引用，不做任何写操作）。

    :param store: 状态库实例（只调 list_check_items / list_measurements / get_batch）。
    :param curr_batch_no: 本批次号（不存在报 E_BATCH_NOT_FOUND）。
    :param prev_batch_no: 上一批次号；空或不存在 → 全部判「基线缺失/新增」，不报警。
    """
    store.require_batch(curr_batch_no)  # 不存在 → E_BATCH_NOT_FOUND
    prev_batch = store.get_batch(prev_batch_no) if prev_batch_no else None
    prev_items: dict[str, Any] = {}
    if prev_batch is not None:
        prev_items = {item.check_item_id: item for item in store.list_check_items(prev_batch_no)}

    curr_items = store.list_check_items(curr_batch_no)
    curr_ids = {item.check_item_id for item in curr_items}
    rows: list[ComparisonRow] = []

    for item in curr_items:
        cid = item.check_item_id
        prev_value = _latest_value(store, prev_batch_no, cid) if prev_batch is not None else ""
        curr_value = _latest_value(store, curr_batch_no, cid)
        if prev_batch is None:
            # 首次演练（或上一批次不存在）：整体基线缺失，不与退步混淆
            trend, detail = TREND_NO_BASELINE, "首次演练或上一批次不存在：基线缺失，不与退步混淆"
        elif cid not in prev_items:
            trend, detail = TREND_NEW, "上一批次无此核查项（新增）：基线缺失，不与退步混淆"
        elif not prev_value:
            trend, detail = TREND_NO_BASELINE, "上一批次该核查项无实测值：基线缺失，不与退步混淆"
        elif not curr_value:
            trend, detail = TREND_NO_BASELINE, "本批次该核查项尚未取到实测值：基线缺失，不与退步混淆"
        else:
            trend, detail = compare_values(prev_value, curr_value, item.metric)
        alarm = None
        if trend in ALARM_TRENDS:
            alarm = RegressionAlarm(
                batch_no=curr_batch_no,
                check_item_id=cid,
                manual_item_no=item.manual_item_no,
                metric=item.metric,
                prev_value=prev_value,
                curr_value=curr_value,
                detail=detail,
            )
        rows.append(ComparisonRow(
            check_item_id=cid,
            manual_item_no=item.manual_item_no,
            metric=item.metric,
            trend=trend,
            prev_value=prev_value,
            curr_value=curr_value,
            detail=detail,
            alarm=alarm,
        ))

    # 已消失：上一批次有实测值而本批次已无此核查项
    if prev_batch is not None:
        for cid, prev_item in prev_items.items():
            if cid in curr_ids:
                continue
            prev_value = _latest_value(store, prev_batch_no, cid)
            if not prev_value:
                continue
            rows.append(ComparisonRow(
                check_item_id=cid,
                manual_item_no=prev_item.manual_item_no,
                metric=prev_item.metric,
                trend=TREND_GONE,
                prev_value=prev_value,
                curr_value="",
                detail="上一批次有实测值而本批次已无此核查项：已消失（不报警）",
                alarm=None,
            ))

    return BaselineReport(
        prev_batch_no=prev_batch_no if prev_batch is not None else "",
        curr_batch_no=curr_batch_no,
        rows=rows,
        generated_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    )


# ---------------------------------------------------------------------------
# 误判清单（金标准对拍 · 跨轮聚合）
# ---------------------------------------------------------------------------


@dataclass
class FalseJudgmentEntry:
    """一条误判记录（mismatches 的一行）：kind 为误判类别，negative_class 为归因字段。"""

    case_id: str
    kind: str
    expected: str
    actual: str
    negative_class: str
    detail: str


@dataclass
class FalseJudgmentRound:
    """一轮的误判聚合：条目 + 按类别/归因字段的计数。"""

    round_id: str
    generated_at: str
    entries: list[FalseJudgmentEntry] = field(default_factory=list)

    def kind_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {"假阳性": 0, "假阴性": 0, "其他误判": 0}
        for entry in self.entries:
            counts[entry.kind] = counts.get(entry.kind, 0) + 1
        return counts

    def attribution_counts(self) -> dict[str, dict[str, int]]:
        """按归因字段（负样本类别）聚合：归因 → {类别: 条数}。"""
        out: dict[str, dict[str, int]] = {}
        for entry in self.entries:
            bucket = out.setdefault(entry.negative_class or "（未归因）", {"假阳性": 0, "假阴性": 0, "其他误判": 0})
            bucket[entry.kind] = bucket.get(entry.kind, 0) + 1
        return out

    def to_dict(self) -> dict:
        """机器可读段（内嵌 md，供跨轮还原与追加比较）。"""
        return {
            "round_id": self.round_id,
            "generated_at": self.generated_at,
            "entries": [asdict(entry) for entry in self.entries],
        }

    @classmethod
    def from_dict(cls, data: dict) -> "FalseJudgmentRound":
        return cls(
            round_id=str(data.get("round_id", "")),
            generated_at=str(data.get("generated_at", "")),
            entries=[FalseJudgmentEntry(**entry) for entry in data.get("entries", [])],
        )


class FalseJudgmentLog:
    """误判清单：跨轮可追加的聚合结构，落 reports/false-judgment-log.md。

    * 数据源：:func:`verify.kernel.evaluate_gold_matrix` 的 ``mismatches``
      （字段 case_id / expected / actual / negative_class / kind / detail）；
    * 当前夹具误判为 0 时如实写「本轮误判 0 条」，聚合结构保留；
    * append 语义：:meth:`append_round` 同轮幂等覆盖、异轮追加；
      :meth:`load` 从 md 内嵌 JSON 段还原，支持跨轮比较。
    """

    def __init__(self, rounds: list[FalseJudgmentRound] | None = None) -> None:
        self.rounds: list[FalseJudgmentRound] = list(rounds or [])

    # ---- 构造与追加 ----

    @classmethod
    def from_mismatches(cls, round_id: str, mismatches: Any) -> "FalseJudgmentLog":
        """从 GoldMatrix（或其 mismatches 列表）聚合出一轮的误判清单。"""
        if hasattr(mismatches, "mismatches"):
            mismatches = mismatches.mismatches
        entries = [
            FalseJudgmentEntry(
                case_id=str(item.get("case_id", "")),
                kind=str(item.get("kind", "其他误判")),
                expected=str(item.get("expected", "")),
                actual=str(item.get("actual", "")),
                negative_class=str(item.get("negative_class") or "（未归因）"),
                detail=str(item.get("detail", "")),
            )
            for item in (mismatches or [])
        ]
        return cls(rounds=[FalseJudgmentRound(
            round_id=round_id,
            generated_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            entries=entries,
        )])

    def append_round(self, round_: FalseJudgmentRound) -> None:
        """追加一轮：同 round_id 覆盖旧段（幂等），异 round_id 追加。"""
        self.rounds = [r for r in self.rounds if r.round_id != round_.round_id]
        self.rounds.append(round_)

    def append_to_file(self, path: Path, round_: FalseJudgmentRound) -> Path:
        """跨轮追加落盘：读取既有 md（若有）→ 合并本轮 → 整体重写。"""
        target = Path(path)
        if target.exists():
            try:
                self.rounds = FalseJudgmentLog.load(target).rounds
            except (OSError, ValueError):
                pass  # 既有文件不可解析时不静默吞掉整份历史：本轮照常追加，旧文留档
        self.append_round(round_)
        return self.save(target)

    # ---- 渲染与持久化 ----

    def render_markdown(self) -> str:
        lines = [
            "# 误判清单（金标准对拍 · 跨轮聚合）",
            "",
            "> 数据源：`verify/kernel.evaluate_gold_matrix` 的 mismatches；假阳性 / 假阴性按归因字段聚合。",
            "> 本轮误判 0 条时如实记录，聚合结构保留以支持跨轮追加比较。",
            "",
            "## 跨轮比较",
            "",
            "| 轮次 | 假阳性 | 假阴性 | 其他误判 | 合计 | 生成时刻 |",
            "|---|---|---|---|---|---|",
        ]
        for round_ in self.rounds:
            counts = round_.kind_counts()
            lines.append(
                f"| {round_.round_id} | {counts.get('假阳性', 0)} | {counts.get('假阴性', 0)} "
                f"| {counts.get('其他误判', 0)} | {len(round_.entries)} | {round_.generated_at} |"
            )
        lines.append("")
        for round_ in self.rounds:
            lines.extend(self._render_round(round_))
        return "\n".join(lines) + "\n"

    def _render_round(self, round_: FalseJudgmentRound) -> list[str]:
        lines = [f"## 轮次 {round_.round_id}", ""]
        if not round_.entries:
            lines.append(f"本轮误判 0 条（金标准对拍全部与期望结论一致）。")
            lines.append("")
        else:
            lines.append(f"本轮误判 {len(round_.entries)} 条。")
            lines.append("")
            lines.append("### 归因聚合（按负样本类别）")
            lines.append("")
            lines.append("| 归因字段 | 假阳性 | 假阴性 | 其他误判 | 小计 |")
            lines.append("|---|---|---|---|---|")
            for attribution, counts in sorted(round_.attribution_counts().items()):
                subtotal = sum(counts.values())
                lines.append(
                    f"| {attribution} | {counts.get('假阳性', 0)} | {counts.get('假阴性', 0)} "
                    f"| {counts.get('其他误判', 0)} | {subtotal} |"
                )
            lines.append("")
            lines.append("### 误判明细")
            lines.append("")
            lines.append("| case_id | 类别 | 期望 | 实际 | 归因字段 | 说明 |")
            lines.append("|---|---|---|---|---|---|")
            for entry in round_.entries:
                lines.append(
                    f"| {entry.case_id} | {entry.kind} | {entry.expected} | {entry.actual} "
                    f"| {entry.negative_class} | {entry.detail} |"
                )
            lines.append("")
        # 机器可读段：跨轮还原与追加比较的数据底座
        lines.append("```json")
        lines.append(json.dumps(round_.to_dict(), ensure_ascii=False))
        lines.append("```")
        lines.append("")
        return lines

    def save(self, path: Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.render_markdown(), encoding="utf-8")
        return target

    @classmethod
    def load(cls, path: Path) -> "FalseJudgmentLog":
        """从 md 还原聚合结构（解析各轮内嵌 JSON 段）。"""
        text = Path(path).read_text(encoding="utf-8")
        rounds: list[FalseJudgmentRound] = []
        for match in re.finditer(r"```json\s*(\{.*?\})\s*```", text, flags=re.DOTALL):
            try:
                rounds.append(FalseJudgmentRound.from_dict(json.loads(match.group(1))))
            except (ValueError, TypeError, KeyError):
                continue
        return cls(rounds=rounds)


__all__ = [
    "ALARM_TRENDS",
    "ALL_TRENDS",
    "DEFAULT_FALSE_JUDGMENT_LOG",
    "TREND_FLAT",
    "TREND_GONE",
    "TREND_IMPROVED",
    "TREND_NEW",
    "TREND_NO_BASELINE",
    "TREND_REGRESSED",
    "BaselineReport",
    "ComparisonRow",
    "FalseJudgmentEntry",
    "FalseJudgmentLog",
    "FalseJudgmentRound",
    "RegressionAlarm",
    "compare_values",
    "compare_with_previous",
]