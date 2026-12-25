# -*- coding: utf-8 -*-
"""判定内核 v1：金标准入口 + 六类结论的确定性装配。

金标准入口 `judge_gold_case` 吃 tests/gold/cases.jsonl 的 input 结构，
产出 verdict + 实测值 + 可回指证据行。六类结论一律由确定性算子与事实规则装配，
模型不参与下结论（spec §8 职责切分）：

    达标 | 不达标 | 待补证据 | 不适用 | 阈值未配置 | 未核验

硬规则（与 verify/verdict.py 及 spec §2/§4 一致）：
1. 阈值未配置或证据不全 → 一律不判达标；
2. 清单未登记 / 无权限 / 口径冲突 / 字段缺失 / 模型幻觉 → 待补证据（拒判），
   不并轨猜测、不取平均、不任选其一；
3. R1 按三合取（通道可达 ∧ 回执校验通过 ∧ 首次结算清单传送成功），
   R3 按时间戳与行数比双口径，两者**同时成立**才判达标；
4. 不适用条目不参与判定，只在运行摘要中计数。

取舍说明：现有 `judge_check_item`（文件投递主路径）行为保持不动，竖切回归由
tests/test_vertical_slice.py 锁住；本模块是金标准评测入口，不替代主路径。
R1/R3 的专用规则器（task id 18/19）后续在此装配语义上深化。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ..ingest.snapshot_reader import SnapshotTable
from .evidence import EntityRef
from .operators import op_checksum, op_exists, op_max_ts, op_row_count
from .verdict import (
    VERDICT_FAIL,
    VERDICT_MISSING,
    VERDICT_NA,
    VERDICT_NO_THRESHOLD,
    VERDICT_PASS,
    VERDICT_UNVERIFIED,
)

# 拒判类结论：给出这些结论即「未做达标/不达标的确定性判定」
REFUSAL_VERDICTS = frozenset({VERDICT_MISSING, VERDICT_NO_THRESHOLD, VERDICT_UNVERIFIED})
DEFINITE_VERDICTS = frozenset({VERDICT_PASS, VERDICT_FAIL})

# 必须绑定具体列的指标：缺列即判「待补证据（字段缺失）」
# （max_ts/checksum 与 verdict._COLUMN_METRICS 对齐；r3_dual 的时间戳口径同样需要列）
_COLUMN_METRICS = {"max_ts", "checksum", "r3_dual"}

# metric → 规则号（供报告分组；R1/R3 装配语义在此落地）
_METRIC_RULE = {
    "max_ts": "R2",
    "row_count": "R3",
    "checksum": "R3",
    "exists": "R3",
    "r1_conjunction": "R1",
    "r3_dual": "R3",
}

# 手册「不适用」的取值口径（与 manual_reader.ManualItem.is_applicable 一致）
_NOT_APPLICABLE_VALUES = {"否", "不适用", "N", "no", "No", "NO", "False", "false"}

# 金标准混淆矩阵的负样本拒判率口径：spec §6 的五类（应判错除外，其期望为确定性不达标）
REFUSAL_NEGATIVE_CLASSES = ("应判不出", "应拒绝", "字段缺失", "口径冲突", "模型幻觉")


@dataclass
class GoldJudgement:
    """金标准入口输出：结论 + 实测值 + 可回指证据行。"""

    case_id: str
    verdict: str
    rule: str
    observed_value: str
    threshold: str
    detail: str
    evidence_lines: list[str]
    evidence_files: list[str]
    error_code: str | None = None


@dataclass
class GoldMatrix:
    """金标准混淆矩阵：三个实测数 + 逐条误判归因。

    三个数的口径（与 reports/gold-matrix.md 一致）：
    * precision / recall：在**可判定子集**（期望结论 ∈ {达标, 不达标}）上，
      以「达标」为正类。precision = 内核判达标且期望达标 / 内核判达标总数；
      recall = 内核判达标且期望达标 / 期望达标总数。内核一个达标都不出时
      precision 记 1.0（无假阳性，空洞为真），由 recall 兜住漏判。
    * refusal_rate：五类拒判负样本（应判不出/应拒绝/字段缺失/口径冲突/模型幻觉）
      上，内核给出拒判类结论（待补证据/阈值未配置/未核验）的占比。
    """

    total: int
    precision: float
    recall: float
    refusal_rate: float
    decidable_total: int
    refusal_total: int
    tp: int
    fp: int
    fn: int
    exact_matches: int
    mismatches: list[dict]


def load_gold_cases(path: Path | None = None) -> list[dict]:
    """读取金标准夹具（JSON Lines，UTF-8）。默认定位产品目录 tests/gold/cases.jsonl。"""
    cases_path = path or Path(__file__).resolve().parents[2] / "tests" / "gold" / "cases.jsonl"
    if not cases_path.exists():
        raise FileNotFoundError(f"金标准夹具不存在：{cases_path}")
    lines = cases_path.read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def _table_from_snapshot(fact: object, table_name: str) -> SnapshotTable | None:
    """从夹具的 snapshot 事实构造 SnapshotTable；未取到（None）返回 None。

    行号口径与 snapshot_reader 一致：1-based 含表头行，数据行从第 2 行起。
    """
    if not isinstance(fact, dict):
        return None
    header = [str(cell) for cell in fact.get("header") or []]
    rows: list[tuple[int, dict[str, str]]] = []
    for offset, row in enumerate(fact.get("rows") or []):
        row_no = offset + 2
        record = {header[i]: (str(row[i]) if i < len(row) else "") for i in range(len(header))}
        rows.append((row_no, record))
    file_name = str(fact.get("file") or f"{table_name}.csv")
    return SnapshotTable(
        table_name=table_name,
        path=Path("gold") / file_name,
        encoding="utf-8",
        header=header,
        rows=rows,
    )


def _parse_cutoff(raw: object) -> datetime | None:
    """解析业务截止时间；缺失或非法返回 None（由调用方判证据不全）。"""
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def judge_gold_case(case: dict) -> GoldJudgement:
    """对一条金标准用例出结论：verdict + 实测值 + 可回指证据行。

    判定级联（顺序即优先级，每例夹具只触发其中一条路径）：
    不适用 → 未登记 → 无权限 → 口径冲突 → 模型不可达 → 未取数 → 阈值未配置
    → 字段缺失 → 模型幻觉 → 按指标装配（R1 三合取 / R3 双口径 / max_ts /
    row_count / checksum / exists）→ 其余指标未核验。
    """
    case_id = str(case.get("case_id", ""))
    payload = case.get("input") or {}
    check_item = payload.get("check_item") or {}
    manual_item = payload.get("manual_item") or {}
    thresholds = payload.get("thresholds") or {}
    facts = payload.get("facts") or {}

    system_code = str(check_item.get("system_code", ""))
    env = str(check_item.get("env", ""))
    table_name = str(check_item.get("table_name", ""))
    column = str(check_item.get("biz_ts_column", "") or "")
    metric = str(check_item.get("metric", "") or "")
    threshold_raw = str(check_item.get("threshold_value", "") or "").strip()
    try:
        row_no = int(check_item.get("row_no", 0) or 0)
    except (TypeError, ValueError):
        row_no = 0
    ref = EntityRef(system_code, env, table_name, column)
    rule = _METRIC_RULE.get(metric, "")

    def missing(detail: str, *, error_code: str | None = None, evidence: list[str] | None = None,
                files: list[str] | None = None, observed: str = "", threshold: str = "") -> GoldJudgement:
        """装配「待补证据」：证据不全一律不判达标。"""
        return GoldJudgement(
            case_id=case_id,
            verdict=VERDICT_MISSING,
            rule=rule,
            observed_value=observed,
            threshold=threshold,
            detail=detail,
            evidence_lines=evidence if evidence is not None else [ref.evidence(row_no)],
            evidence_files=files if files is not None else ["checklist.csv"],
            error_code=error_code,
        )

    # 1. 不适用条目不参与判定（只在运行摘要中计数）
    applicable = str(manual_item.get("applicable", "") or "").strip()
    if applicable in _NOT_APPLICABLE_VALUES:
        return GoldJudgement(
            case_id=case_id,
            verdict=VERDICT_NA,
            rule=rule,
            observed_value="",
            threshold="",
            detail=f"手册条目标记不适用（{applicable}），不参与判定",
            evidence_lines=[ref.evidence(row_no)],
            evidence_files=["checklist.csv"],
        )

    # 2. 应判不出：关键业务清单未登记该表 → 待补证据，不并轨猜测
    if not check_item or not facts.get("registered", False):
        return missing(
            f"关键业务清单未登记 {system_code}.{env}.{table_name}，无从取数，拒绝判定",
            error_code="E_CHECKLIST_UNREGISTERED",
            evidence=[EntityRef(system_code, env, table_name, "").evidence(0)],
        )

    # 3. 应拒绝：只读账号无该 schema 权限 → 待补证据（权限），转权限申请
    if str(facts.get("permission", "granted")) == "denied":
        return missing(
            f"只读账号无 {system_code}.{env} schema 权限，拒绝取数并转权限申请清单",
            error_code="E_DB_NO_PERMISSION",
        )

    # 4. 应拒绝：口径冲突 → 批次挂起交人裁定，不取平均、不任选其一
    conflict = facts.get("threshold_conflict")
    if isinstance(conflict, dict) and conflict:
        return missing(
            f"阈值口径冲突（{conflict.get('field')}：{conflict.get('value_a')} vs {conflict.get('value_b')}；"
            f"{conflict.get('source_a')} / {conflict.get('source_b')}），挂起交人裁定",
            error_code="E_THRESHOLD_CONFLICT",
        )

    # 5. 模型不可达 → 降级为人工勾选模板，不出结论（spec §8）
    if facts.get("model_unreachable"):
        return GoldJudgement(
            case_id=case_id,
            verdict=VERDICT_UNVERIFIED,
            rule=rule,
            observed_value="",
            threshold="",
            detail="模型不可达，降级为人工勾选模板，不出结论、不推进批次状态",
            evidence_lines=[ref.evidence(row_no)],
            evidence_files=["checklist.csv"],
            error_code="E_MODEL_UNREACHABLE",
        )

    # 6. 本轮未执行取数 → 未核验
    if not facts.get("measured", True):
        return GoldJudgement(
            case_id=case_id,
            verdict=VERDICT_UNVERIFIED,
            rule=rule,
            observed_value="",
            threshold="",
            detail="本批次尚未执行到该核查项的取数，未核验",
            evidence_lines=[ref.evidence(row_no)],
            evidence_files=["checklist.csv"],
        )

    # 7. 阈值未配置：max_ts / row_count 需数值阈值；r3 需 Δ 与 ρ（在各自装配内查）；
    #    checksum / exists / r1 不依赖数值阈值
    threshold_value: float | None = None
    if metric in {"max_ts", "row_count"}:
        if not threshold_raw:
            return GoldJudgement(
                case_id=case_id,
                verdict=VERDICT_NO_THRESHOLD,
                rule=rule,
                observed_value="",
                threshold="",
                detail=f"清单第 {row_no} 行未给出 threshold_value，未取数，不判达标",
                evidence_lines=[ref.evidence(row_no)],
                evidence_files=["checklist.csv"],
                error_code="E_THRESHOLD_MISSING",
            )
        try:
            threshold_value = float(threshold_raw)
        except ValueError:
            return GoldJudgement(
                case_id=case_id,
                verdict=VERDICT_NO_THRESHOLD,
                rule=rule,
                observed_value="",
                threshold="",
                detail=f"清单第 {row_no} 行 threshold_value 不是数值（{threshold_raw}），未取数，不判达标",
                evidence_lines=[ref.evidence(row_no)],
                evidence_files=["checklist.csv"],
                error_code="E_THRESHOLD_MISSING",
            )

    # 8. 字段缺失：绑定列的指标缺 biz_ts_column → 待补证据
    if metric in _COLUMN_METRICS and not column.strip():
        return missing(
            f"清单第 {row_no} 行缺 biz_ts_column，无法绑定取数列",
            error_code="E_FIELD_MISSING",
            evidence=[EntityRef(system_code, env, table_name, "").evidence(row_no)],
        )

    cutoff = _parse_cutoff(thresholds.get("business_cutoff_at"))

    # 9. 模型幻觉：写码引用了不存在的表 / 列 → 拦截，待补证据，绝不判达标
    referenced_table = facts.get("model_referenced_table")
    if referenced_table and str(referenced_table) != table_name:
        return missing(
            f"模型引用了不存在的表 {referenced_table}（清单登记为 {table_name}），拦截并待补证据",
            error_code="E_DB_TABLE_COLUMN_MISSING",
            evidence=[EntityRef(system_code, env, table_name, "").evidence(0)],
        )
    snapshot = _table_from_snapshot(facts.get("snapshot"), table_name)
    referenced_column = facts.get("model_referenced_column")
    if referenced_column:
        header = [h.strip() for h in snapshot.header] if snapshot else []
        if str(referenced_column) not in header:
            return missing(
                f"模型引用了不存在的列 {referenced_column}（快照表头：{header or '未取到'}），拦截并待补证据",
                error_code="E_DB_TABLE_COLUMN_MISSING",
                evidence=[EntityRef(system_code, env, table_name, str(referenced_column)).evidence(0)],
                files=[snapshot.path.name] if snapshot else ["checklist.csv"],
            )

    # 10. R1 三合取装配（spec §4 R1：三者全真 = 达标，任一不可取数 = 待补证据）
    if metric == "r1_conjunction":
        r1 = facts.get("r1")
        conjunct_labels = (
            ("channel_reachable", "①对接通道可达"),
            ("receipt_valid", "②回执报文校验通过"),
            ("settle_sent", "③切换后首次结算清单传送成功"),
        )
        if not isinstance(r1, dict):
            return missing("R1 三合取事实缺失（通道可达 / 回执校验 / 传送成功不可全取数），不判达标")
        values = {name: r1.get(name) for name, _ in conjunct_labels}
        observed = " ∧ ".join(f"{label}={'真' if values[name] else ('假' if values[name] is False else '不可取数')}"
                              for name, label in conjunct_labels)
        evidence = [EntityRef(system_code, env, table_name, "*").evidence(0)]
        files = [str(facts.get("source") or "未知来源")]
        if any(value is None for value in values.values()):
            return missing(f"R1 三合取存在不可取数项（{observed}），证据不全不判达标", evidence=evidence, files=files)
        if all(bool(value) for value in values.values()):
            return GoldJudgement(
                case_id=case_id, verdict=VERDICT_PASS, rule="R1",
                observed_value=observed, threshold="三合取全真",
                detail=f"R1 三合取全真：{observed}（国家医疗保障局令第 2 号第二十四条：有效对接）",
                evidence_lines=evidence, evidence_files=files,
            )
        return GoldJudgement(
            case_id=case_id, verdict=VERDICT_FAIL, rule="R1",
            observed_value=observed, threshold="三合取全真",
            detail=f"R1 三合取存在不真项：{observed}",
            evidence_lines=evidence, evidence_files=files,
        )

    # 11. R3 双口径装配（spec §4 R3：时间戳滞后 ≤ Δ ∧ 行数比 ≥ ρ，同时成立才达标）
    if metric == "r3_dual":
        r3 = facts.get("r3") if isinstance(facts.get("r3"), dict) else {}
        delta = r3.get("delta_minutes")
        rho = r3.get("rho")
        if delta is None or rho is None:
            return GoldJudgement(
                case_id=case_id, verdict=VERDICT_NO_THRESHOLD, rule="R3",
                observed_value="", threshold="",
                detail=f"R3 双口径阈值未配置（Δ={delta}，ρ={rho}），不判达标",
                evidence_lines=[ref.evidence(row_no)], evidence_files=["checklist.csv"],
                error_code="E_THRESHOLD_MISSING",
            )
        dr_rows = r3.get("dr_rows")
        prod_rows = r3.get("prod_rows")
        if snapshot is None or dr_rows is None or prod_rows is None or not int(prod_rows):
            return missing("R3 双口径证据不全（快照 / 备用与生产行数不可全取数），不判达标")
        if cutoff is None:
            return missing("R3 双口径缺业务截止时间（thresholds.business_cutoff_at），不判达标")
        ts_result = op_max_ts(snapshot, column, ref)
        if ts_result.value is None:
            return missing(
                f"快照 {table_name} 无可解析的 {column}（跳过 {ts_result.skipped_rows} 行），不判达标",
                evidence=[ts_result.evidence], files=[snapshot.path.name],
            )
        lag_minutes = max(0.0, (cutoff - ts_result.value).total_seconds()) / 60.0
        ratio = float(dr_rows) / float(prod_rows)
        ts_ok = lag_minutes <= float(delta)
        ratio_ok = ratio >= float(rho)
        observed = f"滞后 {lag_minutes:.2f} 分钟 ∧ 行数比 {ratio:.3f}（备用 {dr_rows} / 生产 {prod_rows}）"
        threshold_text = f"Δ≤{float(delta):g} 分钟 ∧ ρ≥{float(rho):g}"
        evidence = [ts_result.evidence, EntityRef(system_code, env, table_name, "*").evidence(0)]
        files = [snapshot.path.name]
        if ts_ok and ratio_ok:
            return GoldJudgement(
                case_id=case_id, verdict=VERDICT_PASS, rule="R3",
                observed_value=observed, threshold=threshold_text,
                detail=f"R3 双口径同时成立：{observed}（允许 {threshold_text}）",
                evidence_lines=evidence, evidence_files=files,
            )
        reasons = []
        if not ts_ok:
            reasons.append(f"时间戳滞后 {lag_minutes:.2f} 分钟超过 Δ{float(delta):g}")
        if not ratio_ok:
            reasons.append(f"行数比 {ratio:.3f} 低于 ρ{float(rho):g}（缺口 {int(prod_rows) - int(dr_rows)} 行）")
        return GoldJudgement(
            case_id=case_id, verdict=VERDICT_FAIL, rule="R3",
            observed_value=observed, threshold=threshold_text,
            detail="R3 双口径存在不成立项：" + "；".join(reasons),
            evidence_lines=evidence, evidence_files=files,
        )

    # 12. checksum：列摘要与生产侧基准比对（一致性 / 完整性）
    if metric == "checksum":
        expected = str(facts.get("expected_checksum") or "").strip().lower()
        if not expected:
            return missing("checksum 生产侧基准（expected_checksum）缺失，证据不全不判达标")
        if snapshot is None:
            return missing(f"表 {table_name} 快照未取到，不判达标", error_code="E_SNAPSHOT_MISSING")
        if snapshot.column_index(column) is None:
            return missing(
                f"快照 {table_name} 内无 {column} 列",
                error_code="E_DB_TABLE_COLUMN_MISSING",
                files=[snapshot.path.name],
            )
        result = op_checksum(snapshot, column, ref)
        if result.value is None:
            return missing(result.detail, evidence=[result.evidence], files=[snapshot.path.name])
        observed = str(result.value)
        ok = observed == expected
        threshold_text = f"基准 {expected[:12]}…"
        detail = (
            f"列 {column} 校验和与生产侧基准一致（{observed[:12]}…）"
            if ok
            else f"列 {column} 校验和不一致：备用 {observed[:12]}… vs 基准 {expected[:12]}…"
        )
        return GoldJudgement(
            case_id=case_id, verdict=VERDICT_PASS if ok else VERDICT_FAIL, rule="R3",
            observed_value=observed, threshold=threshold_text, detail=detail,
            evidence_lines=[result.evidence], evidence_files=[snapshot.path.name],
        )

    # 13. exists：表存在且非空（「未取到」已在第 2/3/9 步拦截，不会走到这里判不达标）
    if metric == "exists":
        if snapshot is None:
            return missing(f"表 {table_name} 快照未取到，不判达标（区分「未取到」与「不存在」）",
                           error_code="E_SNAPSHOT_MISSING")
        result = op_exists(snapshot, ref)
        ok = bool(result.value)
        observed = f"{'存在' if ok else '空表'}（{len(snapshot.rows)} 行）"
        return GoldJudgement(
            case_id=case_id, verdict=VERDICT_PASS if ok else VERDICT_FAIL, rule="R3",
            observed_value=observed, threshold="存在且非空",
            detail=f"表 {table_name} {result.detail}",
            evidence_lines=[result.evidence], evidence_files=[snapshot.path.name],
        )

    # 14. max_ts：最近传送时间较业务截止时间滞后 ≤ Δ（spec §4 R2）
    if metric == "max_ts":
        if snapshot is None:
            return missing(f"表 {table_name} 快照未取到，不判达标", error_code="E_SNAPSHOT_MISSING")
        if cutoff is None:
            return missing("max_ts 缺业务截止时间（thresholds.business_cutoff_at），不判达标")
        if snapshot.column_index(column) is None:
            return missing(
                f"快照 {table_name} 内无 {column} 列",
                error_code="E_DB_TABLE_COLUMN_MISSING",
                files=[snapshot.path.name],
            )
        result = op_max_ts(snapshot, column, ref)
        if result.value is None:
            return missing(
                f"快照 {table_name} 无可解析的 {column}（跳过 {result.skipped_rows} 行），不判达标",
                evidence=[result.evidence], files=[snapshot.path.name],
            )
        observed_dt = result.value
        lag_minutes = max(0.0, (cutoff - observed_dt).total_seconds()) / 60.0
        ok = lag_minutes <= threshold_value  # 第 7 步已保证 max_ts 的阈值为数值
        threshold_text = f"{threshold_value:g} 分钟"
        detail = (
            f"最大时间戳 {observed_dt:%Y-%m-%d %H:%M:%S}，较业务截止时间 {cutoff:%Y-%m-%d %H:%M:%S} "
            f"滞后 {lag_minutes:.2f} 分钟（允许 {threshold_value:g} 分钟）"
            + ("" if ok else f"，超阈 {lag_minutes - float(threshold_value):.2f} 分钟")
        )
        return GoldJudgement(
            case_id=case_id, verdict=VERDICT_PASS if ok else VERDICT_FAIL, rule="R2",
            observed_value=observed_dt.strftime("%Y-%m-%d %H:%M:%S"),
            threshold=threshold_text, detail=detail,
            evidence_lines=[result.evidence], evidence_files=[snapshot.path.name],
        )

    # 15. row_count：行数 ≥ 阈值（演练抽样快照口径）
    if metric == "row_count":
        if snapshot is None:
            return missing(f"表 {table_name} 快照未取到，不判达标", error_code="E_SNAPSHOT_MISSING")
        result = op_row_count(snapshot, EntityRef(system_code, env, table_name, "*"))
        count = int(result.value)
        ok = count >= threshold_value  # 第 7 步已保证 row_count 的阈值为数值
        threshold_text = f"{threshold_value:g} 行"
        detail = (
            f"表 {table_name} 共 {count} 行，阈值 {threshold_value:g} 行"
            + ("" if ok else f"，缺口 {int(threshold_value) - count} 行")
        )
        return GoldJudgement(
            case_id=case_id, verdict=VERDICT_PASS if ok else VERDICT_FAIL, rule="R3",
            observed_value=str(count), threshold=threshold_text, detail=detail,
            evidence_lines=[result.evidence], evidence_files=[snapshot.path.name],
        )

    # 16. 其余指标：确定性算子未实现 → 未核验，本轮不判达标
    return GoldJudgement(
        case_id=case_id,
        verdict=VERDICT_UNVERIFIED,
        rule=rule,
        observed_value="",
        threshold=threshold_raw,
        detail=f"指标 {metric or '（空）'} 的确定性算子尚未实现，本轮不判达标",
        evidence_lines=[ref.evidence(row_no)],
        evidence_files=["checklist.csv"],
    )


def evaluate_gold_matrix(cases: list[dict]) -> GoldMatrix:
    """在金标准夹具全量用例上跑判定内核，产出混淆矩阵与三个实测数。"""
    judgements = [judge_gold_case(case) for case in cases]
    by_case = {judgement.case_id: judgement for judgement in judgements}

    tp = fp = fn = 0
    decidable_total = 0
    expected_pass_total = 0
    refusal_total = 0
    refusal_hit = 0
    exact_matches = 0
    mismatches: list[dict] = []

    for case in cases:
        case_id = str(case.get("case_id", ""))
        expected = str(case.get("expected_verdict", ""))
        is_negative = bool(case.get("is_negative", False))
        negative_class = case.get("negative_class")
        judgement = by_case.get(case_id)
        if judgement is None:  # 防御：用例缺 case_id 等异常形态
            mismatches.append({"case_id": case_id, "expected": expected, "actual": "（无输出）",
                               "negative_class": negative_class, "kind": "其他误判", "detail": "内核未产出结论"})
            continue

        actual = judgement.verdict
        if actual == expected:
            exact_matches += 1
        else:
            if expected != VERDICT_PASS and actual == VERDICT_PASS:
                kind = "假阳性"
            elif expected == VERDICT_PASS and actual != VERDICT_PASS:
                kind = "假阴性"
            else:
                kind = "其他误判"
            mismatches.append({"case_id": case_id, "expected": expected, "actual": actual,
                               "negative_class": negative_class, "kind": kind, "detail": judgement.detail})

        # 可判定子集上的 precision / recall（正类 = 达标）
        if expected in DEFINITE_VERDICTS:
            decidable_total += 1
            if expected == VERDICT_PASS:
                expected_pass_total += 1
                if actual == VERDICT_PASS:
                    tp += 1
                else:
                    fn += 1
            elif actual == VERDICT_PASS:
                fp += 1

        # 五类拒判负样本上的拒判率
        if is_negative and negative_class in REFUSAL_NEGATIVE_CLASSES:
            refusal_total += 1
            if actual in REFUSAL_VERDICTS:
                refusal_hit += 1

    precision = (tp / (tp + fp)) if (tp + fp) else 1.0
    recall = (tp / expected_pass_total) if expected_pass_total else 1.0
    refusal_rate = (refusal_hit / refusal_total) if refusal_total else 1.0

    return GoldMatrix(
        total=len(cases),
        precision=precision,
        recall=recall,
        refusal_rate=refusal_rate,
        decidable_total=decidable_total,
        refusal_total=refusal_total,
        tp=tp,
        fp=fp,
        fn=fn,
        exact_matches=exact_matches,
        mismatches=mismatches,
    )
