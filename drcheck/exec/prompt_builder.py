# -*- coding: utf-8 -*-
"""提示词装配（M2 输入侧，task 27）。

把手册条目文本 + 关键业务清单条目 + 运行时阈值摘要 + 取数方向约束装配成
**单一提示词对象**（:class:`PromptBundle`，dataclass），供 exec/agent_loop
经 ModelGateway 发给模型。

硬规则（spec §8）：

* 模型只负责取数与写码：提示词必须写明六字段输出协议
  ``thought / sql / tables[] / columns[] / expected_metric / notes``，
  并声明「出现 verdict / 结论 / pass / fail 等结论字段即协议违规」；
* **提示词全文默认不落盘**：落盘接口只提供 :meth:`PromptBundle.summary_and_hash`
  （掩码摘要 + sha256 哈希），与 model_gateway 的审计口径、step_ledger 的
  STEP_FIELDS（prompt_sha256 / prompt_summary）一致；
* 凭据不入提示词：装配文本一律经 ``mask_secret`` 清洗（阈值来源等自由
  文本可能携带 DSN 口令段）；
* 读范围约束：只读账号实际可见的表清单注入提示词，模型不得引用范围外表。

取舍说明（对照 smolagents）：源产品 ``CodeAgent.initialize_system_prompt``
（agents.py:1620）用模板变量把工具目录拼进系统提示词；本模块不改写模板机制，
而是把「院内核查语境」的结构化字段（手册条目/清单条目/阈值摘要/取数方向约束）
收敛为一个可哈希、可审计、可复现的 dataclass，工具目录文本由
exec/tool_catalog.py 的 ``ToolCatalog.prompt_text()`` 单独提供并在装配时并入。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

from .step_ledger import mask_secret, scrub_prompt_summary

# 取数方向约束（默认值）：模型职责边界 + 输出协议 + 只读白名单 + 读范围。
# 注意：约束文本本身要**点名**被禁的结论词（告知模型），这与「模型输出不得
# 含结论词」是两回事——网关只扫描模型回复，不扫描提示词。
DEFAULT_FETCH_CONSTRAINTS: tuple[str, ...] = (
    "你只负责取数与写码，不得下任何定性结论：输出含 verdict / 结论 / pass / fail "
    "等结论字段或结论语义词（达标、不达标、合格）即判协议违规，该轮输出会被丢弃。",
    "输出固定六字段 JSON：thought / sql / tables / columns / expected_metric / notes；"
    "tables 与 columns 必须与 sql 引用的表列完全一致。",
    "sql 只允许单条只读 SELECT 或 WITH…SELECT；写操作、DDL、多语句、注释绕过与"
    "白名单外函数一律被拦截。",
    "不得引用只读账号可见范围之外的表与列；范围外对象一律改走权限申请，不得猜测。",
    "判定一律由确定性算子完成：你产出的实测值与证据行只供算子使用。",
)

# 完成标记：模型认为本核查项取数完毕时写入 notes（终止信号，不授予结论权）。
# 对照源产品 final_answer 代码块（agents.py 的 is_final_answer）改写为 notes 标记，
# 以免破坏六字段输出契约。
COMPLETION_MARKER = "data_fetch_complete"


@dataclass(frozen=True)
class ChecklistEntryView:
    """关键业务清单条目的提示词视图（字段与 ingest.checklist_reader.CheckItem 对齐）。"""

    check_item_id: str
    manual_item_no: str
    system_code: str
    env: str
    table_name: str
    biz_ts_column: str
    metric: str
    threshold_value: str
    threshold_source: str
    row_no: int = 0


@dataclass(frozen=True)
class PromptDigest:
    """提示词落盘载荷：只有摘要与哈希，**绝无全文**（task 27 硬规则）。"""

    prompt_sha256: str
    prompt_summary: str
    manual_item_no: str
    check_item_ids: tuple[str, ...]

    def to_dict(self) -> dict:
        """可 JSON 序列化（供步骤账 / 审计日志落盘）。"""
        return {
            "prompt_sha256": self.prompt_sha256,
            "prompt_summary": self.prompt_summary,
            "manual_item_no": self.manual_item_no,
            "check_item_ids": list(self.check_item_ids),
        }


@dataclass
class PromptBundle:
    """单一提示词对象：手册条目 + 清单条目 + 阈值摘要 + 取数方向约束。

    :param manual_item_no: 手册条目号（权威锚）。
    :param manual_item_text: 手册条目文本。
    :param manual_threshold_source: 手册侧阈值来源（与清单侧阈值来源并列呈现）。
    :param checklist_entries: 关键业务清单条目视图（可多条，跨库 fan-out 场景）。
    :param threshold_summary: 运行时阈值摘要文本（由 Thresholds 渲染）。
    :param constraints: 取数方向约束；缺省用 :data:`DEFAULT_FETCH_CONSTRAINTS`。
    :param visible_scope: 只读账号实际可见的表清单（小写）。
    :param tool_catalog_text: 工具目录文本（ToolCatalog.prompt_text() 的结果，可空）。
    """

    manual_item_no: str
    manual_item_text: str = ""
    manual_threshold_source: str = ""
    checklist_entries: list[ChecklistEntryView] = field(default_factory=list)
    threshold_summary: str = ""
    constraints: tuple[str, ...] = DEFAULT_FETCH_CONSTRAINTS
    visible_scope: tuple[str, ...] = ()
    tool_catalog_text: str = ""

    # ---- 全文（仅内存中供网关调用，不落盘） ----

    @property
    def system_text(self) -> str:
        """系统段：职责边界 + 输出协议 + 取数方向约束 + 读范围。"""
        lines = [
            "你是灾备切换核查的取数协办，只负责取数与写码，判定一律由确定性算子出。",
            "",
            "【取数方向约束】",
        ]
        lines.extend(f"{idx}. {mask_secret(text)}" for idx, text in enumerate(self.constraints, start=1))
        lines.append("")
        lines.append("【只读账号可见表范围】")
        if self.visible_scope:
            lines.append("、".join(self.visible_scope))
            lines.append("范围外的表与列一律不得引用；如确需访问，转权限申请清单。")
        else:
            lines.append("（未注入可见范围：本批次不得引用任何具体表，先补清单绑定。）")
        if self.tool_catalog_text:
            lines.append("")
            lines.append("【院内只读工具目录】")
            lines.append(self.tool_catalog_text)
        return "\n".join(lines)

    @property
    def user_text(self) -> str:
        """用户段：手册条目 + 清单条目 + 阈值摘要（自由文本经掩码清洗）。"""
        lines = [
            "【切换手册条目】",
            f"条目号：{self.manual_item_no or '（未登记）'}",
            f"条目内容：{mask_secret(self.manual_item_text) or '（无文本）'}",
        ]
        if self.manual_threshold_source:
            lines.append(f"手册侧阈值来源：{mask_secret(self.manual_threshold_source)}")
        lines.append("")
        lines.append("【关键业务清单条目】")
        if not self.checklist_entries:
            lines.append("（清单未登记核查项：本条目判「待补证据」，不得取数下结论。）")
        for entry in self.checklist_entries:
            lines.append(
                f"- {entry.check_item_id}（清单第 {entry.row_no} 行）："
                f"系统 {entry.system_code} / 环境 {entry.env} / 表 {entry.table_name}"
                f" / 时间戳列 {entry.biz_ts_column or '（缺）'}"
                f" / 指标 {entry.metric or '（缺）'}"
                f" / 阈值 {entry.threshold_value or '（未配置）'}"
                f" / 阈值来源 {mask_secret(entry.threshold_source) or '（未登记）'}"
            )
        lines.append("")
        lines.append("【运行时阈值摘要】")
        lines.append(mask_secret(self.threshold_summary) or "（无阈值输入：max_ts / row_count 类指标一律不判达标）")
        lines.append("")
        lines.append("请按六字段 JSON 输出本核查项的只读取数 SQL；取数完毕时在 notes 写入完成标记。")
        return "\n".join(lines)

    @property
    def full_text(self) -> str:
        """提示词全文（系统段 + 用户段）：仅用于本轮网关调用与哈希计算，默认不落盘。"""
        return f"{self.system_text}\n\n{self.user_text}"

    def messages(self) -> list[dict]:
        """OpenAI-compatible 消息列表（供 ModelGateway.complete 直接消费）。"""
        return [
            {"role": "system", "content": self.system_text},
            {"role": "user", "content": self.user_text},
        ]

    # ---- 落盘接口：只落摘要与哈希 ----

    def summary_and_hash(self) -> PromptDigest:
        """返回落盘载荷：sha256 哈希 + 掩码摘要（scrub_prompt_summary 同口径）。

        **不含提示词全文**——调用方只应把本对象写入步骤账 / 审计日志。
        """
        text = self.full_text
        return PromptDigest(
            prompt_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
            prompt_summary=scrub_prompt_summary(text),
            manual_item_no=self.manual_item_no,
            check_item_ids=tuple(entry.check_item_id for entry in self.checklist_entries),
        )


def render_threshold_summary(thresholds) -> str:
    """把 verify.verdict.Thresholds 渲染成阈值摘要文本（只读引用，不改其结构）。

    :param thresholds: Thresholds 实例或 None；None 时返回空串（由装配层提示
        「无阈值输入不判达标」）。
    """
    if thresholds is None:
        return ""
    lines = [
        f"业务截止时间：{getattr(thresholds, 'business_cutoff_at', '')}",
        f"阈值来源：{getattr(thresholds, 'source', '') or '（未登记）'}",
        f"批次号：{getattr(thresholds, 'batch_no', '') or '（未登记）'}",
        f"预检超时：{getattr(thresholds, 'probe_timeout_s', '')} 秒",
        f"预检重试：{getattr(thresholds, 'probe_retry', '')} 次",
    ]
    defaults = getattr(thresholds, "global_defaults", None) or {}
    if defaults:
        rendered = "、".join(f"{key}={value:g}" if isinstance(value, float) else f"{key}={value}"
                             for key, value in sorted(defaults.items()))
        lines.append(f"全局缺省阈值：{rendered}")
    return "\n".join(lines)


def build_prompt(
    manual_item,
    checklist_entries,
    *,
    thresholds=None,
    constraints: tuple[str, ...] | None = None,
    visible_scope: tuple[str, ...] | str = (),
    tool_catalog_text: str = "",
) -> PromptBundle:
    """装配单一提示词对象。

    :param manual_item: 手册条目（ingest.manual_reader.ManualItem 或同构对象；
        字段 item_no / item_text / threshold_source，鸭子类型）。
    :param checklist_entries: 清单条目列表（ingest.checklist_reader.CheckItem 或
        :class:`ChecklistEntryView`；字段缺项按「（缺）」呈现，不静默丢弃）。
    :param thresholds: 运行时阈值（verdict.Thresholds；None 表示无阈值输入）。
    :param constraints: 取数方向约束；缺省用 :data:`DEFAULT_FETCH_CONSTRAINTS`。
    :param visible_scope: 可见表清单（列表或顿号串；一律转小写）。
    :param tool_catalog_text: 工具目录文本（ToolCatalog.prompt_text()）。
    """
    views = [entry if isinstance(entry, ChecklistEntryView) else ChecklistEntryView(
        check_item_id=getattr(entry, "check_item_id", ""),
        manual_item_no=getattr(entry, "manual_item_no", ""),
        system_code=getattr(entry, "system_code", ""),
        env=getattr(entry, "env", ""),
        table_name=getattr(entry, "table_name", ""),
        biz_ts_column=getattr(entry, "biz_ts_column", ""),
        metric=getattr(entry, "metric", ""),
        threshold_value=getattr(entry, "threshold_value", ""),
        threshold_source=getattr(entry, "threshold_source", ""),
        row_no=int(getattr(entry, "row_no", 0) or 0),
    ) for entry in (checklist_entries or [])]

    if isinstance(visible_scope, str):
        scope = tuple(part.strip().lower() for part in visible_scope.replace("、", ",").split(",") if part.strip())
    else:
        scope = tuple(str(name).strip().lower() for name in visible_scope if str(name).strip())

    return PromptBundle(
        manual_item_no=str(getattr(manual_item, "item_no", "") or ""),
        manual_item_text=str(getattr(manual_item, "item_text", "") or ""),
        manual_threshold_source=str(getattr(manual_item, "threshold_source", "") or ""),
        checklist_entries=views,
        threshold_summary=render_threshold_summary(thresholds),
        constraints=tuple(constraints) if constraints is not None else DEFAULT_FETCH_CONSTRAINTS,
        visible_scope=scope,
        tool_catalog_text=tool_catalog_text,
    )


__all__ = [
    "COMPLETION_MARKER",
    "ChecklistEntryView",
    "DEFAULT_FETCH_CONSTRAINTS",
    "PromptBundle",
    "PromptDigest",
    "build_prompt",
    "render_threshold_summary",
]