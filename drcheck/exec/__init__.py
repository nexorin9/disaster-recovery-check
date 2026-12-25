# -*- coding: utf-8 -*-
"""M2 受限只读执行层：SQL 白名单 / 输出契约 / schema 预检 / 步骤账 /
提示词装配 / 工具目录 / 模型不可达降级 / 模型取数主循环。

本包是「模型只负责取数与写码、判定一律由确定性算子出」这条职责切分的执行侧底座：

* ``sql_guard``      —— SQL 只读白名单解析器（多语句/写操作/DDL/注释绕过/注入构造/危险函数全拦截）；
* ``output_contract`` —— 模型六字段结构化输出协议校验与违规重写/降级；
* ``schema_probe``   —— 表列存在性与类型预检 + LIMIT 1 试跑（预检不过只落错误码，判定归 verdict 层）；
* ``step_ledger``    —— 步骤级执行账（六项留痕、凭据不入账、可回放、可导审计包）；
* ``prompt_builder`` —— 手册条目 + 清单条目 + 阈值摘要 + 取数方向约束 → 单一提示词对象
* ``tool_catalog``   —— 院内只读工具目录（类型化入参 + 出参校验 + 可见范围过滤 + 进模型前门禁）；
* ``degrade``        —— 模型不可达降级（人工勾选模板 + 写回门禁 + 结构化日志，三不原则）；
* ``agent_loop``     —— 模型取数主循环（写码 → 校验 → 预检 → 只读连接真跑 → 回喂，≤3 轮）。

真实数据库连接由后续任务的只读连接池提供，本包一律通过注入的连接工厂接口访问，
不直接依赖任何数据库驱动。
"""

from __future__ import annotations

from .agent_loop import (
    STATUS_AWAITING_EVIDENCE,
    STATUS_DEGRADED,
    STATUS_INPUT_REJECTED,
    STATUS_MEASURED,
    AgentLoop,
    CheckRunResult,
    RoundObservation,
    export_permission_requests,
)
from .degrade import (
    DegradationReport,
    DegradeController,
    WriteBackGate,
    reason_for_error_code,
    retry_hint_for,
)
from .output_contract import (
    CONCLUSION_WORDS,
    ContractOutcome,
    ContractReport,
    Violation,
    enforce_with_retry,
    validate_payload,
)
from .prompt_builder import (
    COMPLETION_MARKER,
    ChecklistEntryView,
    DEFAULT_FETCH_CONSTRAINTS,
    PromptBundle,
    PromptDigest,
    build_prompt,
    render_threshold_summary,
)
from .schema_probe import (
    OrchestrationResult,
    ProbeRequest,
    ProbeResult,
    SchemaProber,
    guard_then_probe,
)
from .sql_guard import (
    DEFAULT_ALLOWED_FUNCTIONS,
    GuardResult,
    GuardViolation,
    SqlGuardConfig,
    SqlRefs,
    extract_sql_refs,
    inspect_sql,
)
from .step_ledger import (
    STEP_FIELDS,
    LedgerStep,
    StepLedger,
    mask_secret,
    mask_param_value,
)
from .tool_catalog import (
    DrCheckTool,
    ToolCallRequest,
    ToolCatalog,
    ToolDispatch,
    ToolViolation,
    build_default_tools,
)

__all__ = [
    "CONCLUSION_WORDS",
    "COMPLETION_MARKER",
    "ContractOutcome",
    "ContractReport",
    "ChecklistEntryView",
    "AgentLoop",
    "CheckRunResult",
    "RoundObservation",
    "DEFAULT_ALLOWED_FUNCTIONS",
    "DEFAULT_FETCH_CONSTRAINTS",
    "DegradationReport",
    "DegradeController",
    "DrCheckTool",
    "PromptBundle",
    "PromptDigest",
    "GuardResult",
    "GuardViolation",
    "LedgerStep",
    "OrchestrationResult",
    "ProbeRequest",
    "ProbeResult",
    "STATUS_AWAITING_EVIDENCE",
    "STATUS_DEGRADED",
    "STATUS_INPUT_REJECTED",
    "STATUS_MEASURED",
    "STEP_FIELDS",
    "SchemaProber",
    "SqlGuardConfig",
    "SqlRefs",
    "StepLedger",
    "ToolCallRequest",
    "ToolCatalog",
    "ToolDispatch",
    "ToolViolation",
    "Violation",
    "WriteBackGate",
    "build_default_tools",
    "build_prompt",
    "enforce_with_retry",
    "extract_sql_refs",
    "export_permission_requests",
    "guard_then_probe",
    "inspect_sql",
    "mask_param_value",
    "mask_secret",
    "reason_for_error_code",
    "render_threshold_summary",
    "retry_hint_for",
    "validate_payload",
]
