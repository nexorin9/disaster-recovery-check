# -*- coding: utf-8 -*-
"""结构化输出协议校验与违规重试（M2 防幻觉闸门）。

模型职责只限「取数与写码」：固定六字段 ``thought / sql / tables[] / columns[] /
expected_metric / notes``。一旦输出出现 verdict / 结论 / pass / fail 之类结论
字段，即判**协议违规**：丢弃该轮输出 → 携带违规原因重写（≤2 次）→ 仍违规转
人工勾选模板降级路径。**绝不放行结论字段**——判定一律由确定性算子出。

校验分四层：
1. 字段白名单：必填六字段、类型、数组元素类型；缺失或类型错即不合规；
2. 结论词扫描：对输出全文（含 notes 自由文本与字段名）扫描结论语义词
   （达标/不达标/结论/verdict/pass/fail/合格），命中即违规；
3. 交叉校验：tables[]/columns[] 必须与 sql 文本里出现的表列一致，不一致即不合规
   （防模型口头与写码不符）；
4. 违规处置：重写与降级由 :func:`enforce_with_retry` 编排。

错误码为新增字符串码（交主 Agent 登记）：E_OUTPUT_UNPARSEABLE /
E_OUTPUT_FIELD_MISSING / E_OUTPUT_FIELD_TYPE / E_OUTPUT_CONCLUSION_LEAK /
E_OUTPUT_TABLE_COLUMN_MISMATCH。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Callable

from .sql_guard import extract_sql_refs

# ---- 新增错误码（字符串码，交主 Agent 登记进 ERROR_CODES） ----
E_UNPARSEABLE = "E_OUTPUT_UNPARSEABLE"
E_FIELD_MISSING = "E_OUTPUT_FIELD_MISSING"
E_FIELD_TYPE = "E_OUTPUT_FIELD_TYPE"
E_CONCLUSION_LEAK = "E_OUTPUT_CONCLUSION_LEAK"
E_TABLE_COLUMN_MISMATCH = "E_OUTPUT_TABLE_COLUMN_MISMATCH"

# 必填六字段（顺序即输出契约顺序）
REQUIRED_FIELDS = ("thought", "sql", "tables", "columns", "expected_metric", "notes")
_STRING_FIELDS = ("thought", "sql", "expected_metric", "notes")
_LIST_FIELDS = ("tables", "columns")

# 结论语义词：中文按子串命中，英文按整词命中（pass_flag/failures 不误伤）
CONCLUSION_WORDS = ("达标", "不达标", "结论", "verdict", "pass", "fail", "合格")
_ENGLISH_CONCLUSION_WORDS = {"verdict", "pass", "fail"}
_CHINESE_CONCLUSION_WORDS = ("达标", "不达标", "结论", "合格")


@dataclass(frozen=True)
class Violation:
    """一条不合规/违规信息：错误码 + 字段 + 原因 + 片段（不含结论词原文，防回灌）。"""

    code: str
    field: str
    reason: str
    snippet: str = ""


@dataclass
class ContractReport:
    """单轮输出的校验报告。"""

    ok: bool
    violations: list[Violation] = field(default_factory=list)
    payload: dict | None = None  # ok=True 时给出规范化的六字段 dict


@dataclass
class ContractOutcome:
    """违规重试编排的最终结果。

    status == "ok"      —— 拿到合规六字段输出，可交 sql_guard/schema_probe 执行；
    status == "degraded" —— 重写次数用尽仍违规，转人工勾选模板降级路径
                            （ticket 为降级工单，院内模板字段已按 id 29 补全：
                            建议方向 / 建议指标 / 建议表列 / 阈值来源 / 违规摘要），
                            payload 恒为 None——结论字段绝不放行。
    """

    status: str
    payload: dict | None
    violations: list[Violation]
    violation_history: list[list[Violation]]
    attempts: int
    ticket: dict | None = None

    @property
    def degraded(self) -> bool:
        return self.status == "degraded"


def _ascii_words(text: str) -> set[str]:
    """词法切分（不用正则匹配整串）：提取 ASCII 词并大写。"""
    words: set[str] = set()
    buf: list[str] = []
    for ch in text:
        if ch.isascii() and (ch.isalnum() or ch == "_"):
            buf.append(ch)
        else:
            if buf:
                words.add("".join(buf))
                buf = []
    if buf:
        words.add("".join(buf))
    return words


def _scan_conclusion(text: str) -> str:
    """扫描结论文本，返回命中的第一个结论语义词；未命中返回空串。"""
    for word in _CHINESE_CONCLUSION_WORDS:
        if word in text:
            return word
    for word in _ascii_words(text):
        if word.lower() in _ENGLISH_CONCLUSION_WORDS:
            return word.lower()
    return ""


def parse_model_json(raw: str) -> object:
    """解析模型回复为 JSON 对象；容忍 ```json 围栏；解析失败返回 None。"""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        # 去掉首行围栏（``` 或 ```json）与末行围栏（```）
        body_lines = lines[1:]
        if body_lines and body_lines[-1].strip() == "```":
            body_lines = body_lines[:-1]
        text = "\n".join(body_lines).strip()
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


def validate_payload(payload: object) -> ContractReport:
    """对一轮模型输出做四层校验，返回 ContractReport。"""
    violations: list[Violation] = []

    if not isinstance(payload, dict):
        violations.append(Violation(E_UNPARSEABLE, "", "输出不是 JSON 对象，无法按六字段契约解析"))
        return ContractReport(False, violations, None)

    # 1) 字段白名单：必填与类型
    for name in REQUIRED_FIELDS:
        if name not in payload:
            violations.append(Violation(E_FIELD_MISSING, name, f"缺少必填字段 {name}"))
    for name in _STRING_FIELDS:
        if name in payload and not isinstance(payload[name], str):
            violations.append(
                Violation(E_FIELD_TYPE, name, f"字段 {name} 应为字符串，实际为 {type(payload[name]).__name__}")
            )
    for name in _LIST_FIELDS:
        if name in payload:
            value = payload[name]
            if not isinstance(value, list):
                violations.append(
                    Violation(E_FIELD_TYPE, name, f"字段 {name} 应为字符串数组，实际为 {type(value).__name__}")
                )
            else:
                bad = [item for item in value if not isinstance(item, str)]
                if bad:
                    violations.append(Violation(E_FIELD_TYPE, name, f"字段 {name} 数组元素必须为字符串"))

    sql_text = payload.get("sql") if isinstance(payload.get("sql"), str) else ""
    if isinstance(payload.get("sql"), str) and not sql_text.strip():
        violations.append(Violation(E_FIELD_TYPE, "sql", "sql 字段为空：模型必须给出可执行的只读 SQL"))

    # 2) 结论词扫描：字段名与全部取值（含 notes 自由文本）
    for key, value in payload.items():
        hit = _scan_conclusion(str(key))
        if hit:
            violations.append(Violation(E_CONCLUSION_LEAK, str(key), "输出含结论字段名，模型越权下结论", snippet=field_snippet(str(key))))
            continue
        if isinstance(value, str):
            hit = _scan_conclusion(value)
            if hit:
                violations.append(Violation(E_CONCLUSION_LEAK, str(key), "输出全文含结论语义词", snippet=field_snippet(str(key))))
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, str):
                    hit = _scan_conclusion(item)
                    if hit:
                        violations.append(Violation(E_CONCLUSION_LEAK, str(key), "数组元素含结论语义词", snippet=field_snippet(item)))

    # 3) 交叉校验：tables[]/columns[] 与 sql 文本里的表列一致
    if sql_text.strip() and not any(v.code in (E_UNPARSEABLE, E_FIELD_MISSING, E_FIELD_TYPE) for v in violations):
        violations.extend(_cross_check_tables_columns(payload, sql_text))

    if violations:
        return ContractReport(False, violations, None)
    normalized = {name: payload[name] for name in REQUIRED_FIELDS}
    return ContractReport(True, [], normalized)


def field_snippet(text: str) -> str:
    """命中片段：只留长度与哈希前缀，不复述结论词原文（防违规内容回灌审计/工单）。"""
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
    return f"<含结论语义词的片段，长度 {len(text)}，sha256:{digest}>"


def _cross_check_tables_columns(payload: dict, sql_text: str) -> list[Violation]:
    """tables[]/columns[] 必须与 SQL 文本里出现的表列一致，不一致即不合规。"""
    violations: list[Violation] = []
    refs = extract_sql_refs(sql_text)

    declared_tables = {str(t).lower() for t in payload.get("tables", []) if isinstance(t, str)}
    known_tables = {t.lower() for t in refs.tables} | {c.lower() for c in refs.cte_names}
    physical_tables = {t.lower() for t in refs.tables} - {c.lower() for c in refs.cte_names}

    extra_tables = sorted(declared_tables - known_tables)
    undeclared_tables = sorted(physical_tables - declared_tables)
    if extra_tables or undeclared_tables:
        parts = []
        if extra_tables:
            parts.append("SQL 中未出现：" + ",".join(extra_tables))
        if undeclared_tables:
            parts.append("SQL 中出现但未声明：" + ",".join(undeclared_tables))
        violations.append(
            Violation(E_TABLE_COLUMN_MISMATCH, "tables", "；".join(parts) + "。tables[] 须与 SQL 引用的表一致")
        )

    declared_columns = {str(c).lower() for c in payload.get("columns", []) if isinstance(c, str)}
    sql_columns = {c.lower() for c in refs.columns}
    extra_columns = sorted(declared_columns - sql_columns)
    undeclared_columns = sorted(sql_columns - declared_columns)
    if extra_columns or undeclared_columns:
        parts = []
        if extra_columns:
            parts.append("SQL 中未出现：" + ",".join(extra_columns))
        if undeclared_columns:
            parts.append("SQL 中出现但未声明：" + ",".join(undeclared_columns))
        violations.append(
            Violation(E_TABLE_COLUMN_MISMATCH, "columns", "；".join(parts) + "。columns[] 须与 SQL 引用的列一致")
        )

    return violations


# 模板自由文本的结论语义词清洗（只给方向不给结论；最长词先替换防误替）
_CONCLUSION_SCRUB_PAIRS = (("不达标", "***"), ("达标", "***"), ("合格", "***"))
_ENGLISH_SCRUB_WORDS = ("verdict", "pass", "fail")


def scrub_conclusion_words(text: str) -> str:
    """把自由文本中的结论语义词掩码为 ***（人工勾选模板专用）。

    降级模板只给查询方向与建议字段，绝不出现「达标 / 不达标」等结论语义词；
    手册/清单来源文本不可控，入模板前一律过本函数清洗。
    """
    out = text or ""
    for word, replacement in _CONCLUSION_SCRUB_PAIRS:
        out = out.replace(word, replacement)
    for word in _ENGLISH_SCRUB_WORDS:
        out = re.sub(rf"(?i)\b{word}\b", "***", out)
    return out


# 指标 → 建议查询方向模板（确定性装配；不含任何结论语义词）
_DIRECTION_BY_METRIC = {
    "max_ts": "在 {env} 环境只读连接上查 {table} 表 {column} 列的最大值，与业务截止时间比较滞后",
    "row_count": "在 {env} 环境只读连接上查 {table} 表总行数，与阈值比较",
    "checksum": "在 {env} 环境只读连接上取 {table} 表 {column} 列逐行摘要，与生产侧基准比较",
    "exists": "确认 {env} 环境 {table} 表存在且非空",
    "r1_conjunction": "逐项确认对接通道可达、回执报文校验、切换后首次结算清单传送三个事实",
    "r3_dual": "同时取 {table} 表时间戳滞后与备用/生产行数比两个口径",
}


def build_manual_checklist_ticket(
    violations: list[Violation],
    check_item_id: str,
    *,
    manual_item=None,
    check_item=None,
    thresholds=None,
    reason: str = "",
    attempts: int = 0,
) -> dict:
    """默认降级路径：人工勾选工单（完整版，id 29 补全院内模板字段）。

    返回结构化模板 dict：check_item_id / 建议查询方向 / 建议指标 / 建议表列 /
    阈值来源 / 违规摘要（reasons）/ conclusion（恒为 None）。

    硬规则：
    * 模板**只给方向不给结论**：conclusion 恒为 None，全文不含「达标 / 不达标」
      等结论语义词（来源自由文本经 :func:`scrub_conclusion_words` 清洗）；
    * 判定字段全部来自手册条目与关键业务清单的确定性字段（四元组 + 指标 +
      阈值来源），模型输出只进违规摘要，不进建议字段；
    * 既有调用方（enforce_with_retry 缺省降级）按位置参 ``(violations,
      check_item_id)`` 调用仍兼容：无上下文时建议字段标「未登记」，不猜测。
    """
    system_code = str(getattr(check_item, "system_code", "") or getattr(manual_item, "system_code", "") or "")
    env = str(getattr(check_item, "env", "") or "")
    table = str(getattr(check_item, "table_name", "") or "")
    column = str(getattr(check_item, "biz_ts_column", "") or "")
    metric = str(getattr(check_item, "metric", "") or getattr(manual_item, "metric", "") or "")

    if table:
        direction_template = _DIRECTION_BY_METRIC.get(metric, "按手册条目人工取证")
        suggested_direction = scrub_conclusion_words(
            direction_template.format(env=env or "（环境未登记）", table=table, column=column or "（列未登记）")
        )
        suggested_table_columns = ".".join(
            part for part in (system_code, env, table, column or "*") if part
        )
    else:
        suggested_direction = "按手册条目人工取证：清单未给出实体绑定，先补四元组再取数"
        suggested_table_columns = "（未登记）"

    threshold_source = str(
        getattr(check_item, "threshold_source", "")
        or getattr(manual_item, "threshold_source", "")
        or ""
    ).strip()
    cutoff = getattr(thresholds, "business_cutoff_at", None)
    if cutoff is not None and metric == "max_ts":
        threshold_source = (threshold_source + f"；业务截止时间 {cutoff:%Y-%m-%d %H:%M:%S}").strip("；")

    return {
        "status": "degraded_manual_checklist",
        "check_item_id": check_item_id,
        "manual_item_no": str(getattr(manual_item, "item_no", "") or getattr(check_item, "manual_item_no", "") or ""),
        "suggested_direction": suggested_direction,
        "suggested_metric": metric or "（未登记）",
        "suggested_table_columns": scrub_conclusion_words(suggested_table_columns),
        "threshold_source": scrub_conclusion_words(threshold_source) or "（未登记：勾选前请核对阈值来源）",
        # 违规摘要：错误码 + 字段 + 原因（片段经哈希化，不复述结论词原文）
        "reasons": [f"[{v.code}] {v.field}：{v.reason}" for v in violations],
        "degrade_reason": reason,
        "attempts": attempts,
        "conclusion": None,
        "next_action": "转人工勾选模板：由演练人员按手册条目人工取证并勾选，产品侧不出结论。",
    }


# 降级接口签名：(违规列表, 核查项 id) → 降级工单 dict（id 29 已补全完整模板；
# 关键字参数 manual_item / check_item / thresholds / reason / attempts 提供上下文）
ManualChecklistFallback = Callable[[list[Violation], str], dict]
# 重写接口签名：(违规列表, 已用轮次) → 新一轮模型原始回复文本
RewriteFn = Callable[[list[Violation], int], str]


def enforce_with_retry(
    raw_text: str,
    *,
    rewrite_fn: RewriteFn | None = None,
    max_rewrites: int = 2,
    fallback_fn: ManualChecklistFallback | None = None,
    check_item_id: str = "",
) -> ContractOutcome:
    """校验 → 违规丢弃 → 携带违规原因重写（≤2 次）→ 仍违规转人工勾选模板降级。

    :param raw_text: 模型原始回复文本（JSON 字符串，可带围栏）。
    :param rewrite_fn: 重写回调；产品接线时由 agent 循环调用 ModelGateway 实现，
        回调入参为上一轮违规列表与已用轮次，返回新一轮原始回复。
    :param max_rewrites: 最大重写次数（缺省 2，即总共最多 3 轮）。
    :param fallback_fn: 降级回调；缺省用 :func:`build_manual_checklist_ticket`。
    :param check_item_id: 关联核查项 id（落进步骤账与降级工单）。
    """
    history: list[list[Violation]] = []
    current = raw_text
    attempts = 0
    while True:
        attempts += 1
        payload = parse_model_json(current)
        report = validate_payload(payload)
        history.append(report.violations)
        if report.ok:
            return ContractOutcome("ok", report.payload, report.violations, history, attempts, None)
        if rewrite_fn is not None and attempts - 1 < max_rewrites:
            current = rewrite_fn(report.violations, attempts - 1)
            continue
        fallback = (fallback_fn or build_manual_checklist_ticket)(report.violations, check_item_id)
        return ContractOutcome("degraded", None, report.violations, history, attempts, fallback)
