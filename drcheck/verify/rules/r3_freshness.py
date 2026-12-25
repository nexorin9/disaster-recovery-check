# -*- coding: utf-8 -*-
"""R3 双口径判定器（task 19 · 关键业务数据连续性与时效性）。

依据：国卫医发〔2018〕8 号十八项信息安全管理制度十八、（二）4——
「……安全性、真实性、**连续性**、完整性、稳定性、**时效性**、溯源性。」

装配语义与 verify/kernel.py 第 11 步（r3_dual）一致：分别取生产与备用两侧的
max_ts 与行数，双口径**同时成立**才判达标：

    口径一（时效性）：max_ts(备用) ≥ max_ts(生产) − Δ
    口径二（完整性）：行数比 = 备用行数 / 生产行数 ≥ ρ

合并规则：
* 两项同时成立 → 达标；
* 时间戳成立但行数比不足 → 不达标，标「数据未完整同步」；
* 行数比成立但时间戳落后 → 不达标，标「同步滞后」；
* 任一侧不可取数 → 待补证据；
* 行数比分母为零（生产侧空表）→ 待补证据，不做除零、不判达标。

阈值（Δ / ρ）取自 verify/thresholds.py 的 ResolvedThresholds（task 17）：
未配置 → 「阈值未配置」，不以缺省数值参与判定。分项结论与实测值一并写入
R3Result（结论报告数据结构，task 35 导出时逐项对回原始行；本模块只产出结构）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from ...core.errors import DrcheckError
from ...exec.step_ledger import StepLedger
from ..evidence import EntityRef
from ..operators import op_max_ts, op_row_count
from ..thresholds import ResolvedThresholds
from ..verdict import VERDICT_FAIL, VERDICT_MISSING, VERDICT_NO_THRESHOLD, VERDICT_PASS

R3_BASIS = "国卫医发〔2018〕8 号十八项信息安全管理制度十八、（二）4（连续性 / 时效性）"

SIDE_PROD = "prod"
SIDE_DR = "dr"
SIDE_LABELS = {SIDE_PROD: "生产侧", SIDE_DR: "备用侧"}

CRITERION_TS = "timestamp"
CRITERION_RATIO = "row_ratio"

MARK_NOT_SYNCED = "数据未完整同步"
MARK_LAGGING = "同步滞后"

# 步骤账中 R3 取数步骤的 sql_text 前缀
R3_LEDGER_PREFIX = "<R3取数>"


@dataclass
class SideEvidence:
    """一侧（生产 / 备用）的取数证据：max_ts + 行数 + 证据行。

    unretrieved=True 表示该侧未取到数（连接失败 / 无权限 / 快照缺失），
    与「取到了但是空表」是两回事：前者不可取数 → 待补证据；
    后者行数 0 → 分母为零同样待补证据，但语义不同，分开记。
    """

    side: str
    table_name: str
    max_ts: datetime | None = None
    row_count: int | None = None
    evidence_line: str = ""
    detail: str = ""
    unretrieved: bool = False


def side_from_snapshot(
    *,
    side: str,
    table: object,
    column: str,
    ref: EntityRef,
) -> SideEvidence:
    """从快照表用确定性算子（op_max_ts / op_row_count）取出一侧证据。"""
    ts_result = op_max_ts(table, column, ref)  # type: ignore[arg-type]
    row_result = op_row_count(table, ref)  # type: ignore[arg-type]
    return SideEvidence(
        side=side,
        table_name=table.table_name,  # type: ignore[attr-defined]
        max_ts=ts_result.value,
        row_count=int(row_result.value),
        evidence_line=row_result.evidence,
        detail=f"{ts_result.detail}；{row_result.detail}",
    )


@dataclass
class R3SubVerdict:
    """一个口径的分项结论与实测值（供人工复核逐项对回原始行）。"""

    criterion: str
    label: str
    ok: bool | None  # None = 不可取数，未判定
    observed: str
    threshold: str
    mark: str = ""


@dataclass
class R3Result:
    """R3 判定输出：合并结论 + 分项结论 + 两侧实测值 + 依据出处。"""

    check_item_id: str
    verdict: str
    sub_verdicts: list[R3SubVerdict] = field(default_factory=list)
    marks: list[str] = field(default_factory=list)
    observed: dict = field(default_factory=dict)
    threshold_text: str = ""
    detail: str = ""
    basis: str = R3_BASIS
    evidence_lines: list[str] = field(default_factory=list)
    measured_at: str = ""
    error_code: str | None = None


def _stamp(value: datetime | None) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S") if value is not None else ""


def judge_r3(
    *,
    check_item_id: str,
    prod: SideEvidence | None,
    dr: SideEvidence | None,
    thresholds: ResolvedThresholds,
    entity_ref: EntityRef | None = None,
    ledger: StepLedger | None = None,
    operator: str = "",
    measured_at: str | None = None,
) -> R3Result:
    """R3 双口径判定：输入两侧证据与已解析阈值，输出合并结论与分项结构。"""
    stamp = measured_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    delta = thresholds.get("delta_minutes")
    rho = thresholds.get("min_row_ratio")
    threshold_text = (
        f"Δ≤{delta:g} 分钟 ∧ ρ≥{rho:g}" if delta is not None and rho is not None else ""
    )

    def result(verdict: str, detail: str, *, sub_verdicts=None, marks=None,
               observed=None, evidence=None, error_code: str | None = None) -> R3Result:
        return R3Result(
            check_item_id=check_item_id,
            verdict=verdict,
            sub_verdicts=sub_verdicts or [],
            marks=marks or [],
            observed=observed or {},
            threshold_text=threshold_text,
            detail=detail,
            basis=R3_BASIS,
            evidence_lines=evidence or [],
            measured_at=stamp,
            error_code=error_code,
        )

    # 规则 1：阈值未配置 → 不取数判定，不以缺省数值参与
    if delta is None or rho is None:
        missing_names = [name for name, value in (("delta_minutes", delta), ("min_row_ratio", rho)) if value is None]
        return result(
            VERDICT_NO_THRESHOLD,
            f"R3 双口径阈值未配置（缺：{'、'.join(missing_names)}），不判达标",
            error_code="E_THRESHOLD_MISSING",
        )
    # 防御：阈值越界（正常路径由 thresholds.resolve_thresholds 拦截）
    if delta < 0 or rho <= 0 or rho > 1:
        raise DrcheckError(
            "E_THRESHOLD_OUT_OF_RANGE",
            f"R3 阈值越界（Δ={delta:g}，ρ={rho:g}），拒绝判定",
        )

    # 规则 2：任一侧不可取数 → 待补证据
    for side_ev in (prod, dr):
        if side_ev is None or side_ev.unretrieved:
            label = SIDE_LABELS.get(side_ev.side if side_ev else "", "未知侧")
            return result(
                VERDICT_MISSING,
                f"R3 双口径 {label}不可取数（未取到 / 无权限 / 快照缺失），待补证据，不判达标",
            )
    assert prod is not None and dr is not None  # 上面已拦截 None

    observed: dict = {
        "prod_max_ts": _stamp(prod.max_ts),
        "dr_max_ts": _stamp(dr.max_ts),
        "prod_rows": prod.row_count,
        "dr_rows": dr.row_count,
    }
    evidence: list[str] = []
    if entity_ref is not None:
        evidence.append(entity_ref.evidence(0))
    for side_ev in (prod, dr):
        if side_ev.evidence_line:
            evidence.append(side_ev.evidence_line)

    if ledger is not None:
        for side_ev in (prod, dr):
            label = SIDE_LABELS[side_ev.side]
            ledger.record(
                check_item_id=check_item_id,
                sql_text=f"{R3_LEDGER_PREFIX} {label} max_ts/行数",
                params={"side": side_ev.side, "table": side_ev.table_name},
                first_row={"max_ts": observed[f"{side_ev.side}_max_ts"], "row_count": side_ev.row_count},
                elapsed_ms=0.0,
                operator=operator,
                evidence_lines=[side_ev.evidence_line] if side_ev.evidence_line else evidence[:1],
                recorded_at=stamp,
            )

    # 行数不可取 → 待补证据
    if prod.row_count is None or dr.row_count is None:
        return result(
            VERDICT_MISSING,
            "R3 双口径行数未取到，待补证据，不判达标",
            observed=observed,
            evidence=evidence,
        )
    # 规则 3：分母为零（生产侧空表）→ 待补证据，不除零、不判达标
    if int(prod.row_count) == 0:
        return result(
            VERDICT_MISSING,
            "R3 双口径生产侧为空表（行数比分母为零），待补证据，不判达标",
            observed=observed,
            evidence=evidence,
        )

    # 时间戳不可解析（算子取不到值）→ 待补证据
    if prod.max_ts is None or dr.max_ts is None:
        which = "生产侧" if prod.max_ts is None else "备用侧"
        return result(
            VERDICT_MISSING,
            f"R3 双口径 {which}时间戳不可解析（max_ts 未取到），待补证据，不判达标",
            observed=observed,
            evidence=evidence,
        )

    ratio = float(dr.row_count) / float(prod.row_count)
    observed["row_ratio"] = round(ratio, 4)
    observed["dr_minus_prod_minutes"] = round((dr.max_ts - prod.max_ts).total_seconds() / 60.0, 2)

    # 口径一（时效性）：max_ts(备用) ≥ max_ts(生产) − Δ
    ts_floor = prod.max_ts - timedelta(minutes=float(delta))
    ts_ok = dr.max_ts >= ts_floor
    ts_sub = R3SubVerdict(
        criterion=CRITERION_TS,
        label="时间戳（时效性）",
        ok=ts_ok,
        observed=f"备用 max_ts {_stamp(dr.max_ts)}，生产 max_ts {_stamp(prod.max_ts)}（下限 {_stamp(ts_floor)}）",
        threshold=f"Δ≤{float(delta):g} 分钟",
        mark="" if ts_ok else MARK_LAGGING,
    )
    # 口径二（完整性）：行数比 ≥ ρ
    ratio_ok = ratio >= float(rho)
    ratio_sub = R3SubVerdict(
        criterion=CRITERION_RATIO,
        label="行数比（完整性）",
        ok=ratio_ok,
        observed=f"行数比 {ratio:.3f}（备用 {dr.row_count} / 生产 {prod.row_count}）",
        threshold=f"ρ≥{float(rho):g}",
        mark="" if ratio_ok else MARK_NOT_SYNCED,
    )

    if ts_ok and ratio_ok:
        return result(
            VERDICT_PASS,
            f"R3 双口径同时成立：{ts_sub.observed}；{ratio_sub.observed}（允许 {threshold_text}）",
            sub_verdicts=[ts_sub, ratio_sub],
            observed=observed,
            evidence=evidence,
        )

    marks = [sub.mark for sub in (ts_sub, ratio_sub) if sub.mark]
    observed_text = f"{ts_sub.observed}；{ratio_sub.observed}"
    if not ts_ok and not ratio_ok:
        detail = f"R3 双口径两项均不成立：{observed_text}（{'；'.join(marks)}）"
    elif not ts_ok:
        detail = f"R3 双口径不达标（同步滞后）：{observed_text}"
    else:
        detail = f"R3 双口径不达标（数据未完整同步）：{observed_text}"
    return result(
        VERDICT_FAIL,
        detail,
        sub_verdicts=[ts_sub, ratio_sub],
        marks=marks,
        observed=observed,
        evidence=evidence,
    )