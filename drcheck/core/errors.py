# -*- coding: utf-8 -*-
"""统一错误码与处置建议。

每个错误码带一句「处置建议」，供 CLI 摘要、结论报告与 UI 状态条直接引用；
错误码一旦在此登记，就不得在别处另起同义说法。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ErrorCode:
    code: str
    title: str
    hint: str


ERROR_CODES: dict[str, ErrorCode] = {
    "E_FILE_MISSING": ErrorCode(
        "E_FILE_MISSING",
        "文件缺失",
        "确认演练现场投送的目录与文件名，缺件时先补投再判定。",
    ),
    "E_FILE_UNDECODABLE": ErrorCode(
        "E_FILE_UNDECODABLE",
        "文件编码不可解析",
        "确认文件是否为 GB18030/GBK/UTF-8 之一；仍不可解析时转人工录入并记「人工录入」。",
    ),
    "E_FILE_UNPARSABLE": ErrorCode(
        "E_FILE_UNPARSABLE",
        "文件结构不可解析",
        "按提示的行号列号修正表头或数据行后重新投送。",
    ),
    "E_FIELD_MISSING": ErrorCode(
        "E_FIELD_MISSING",
        "关键字段缺失",
        "在关键业务清单补齐该列后重跑；补齐前该项只判「待补证据」，不得判达标。",
    ),
    "E_THRESHOLD_MISSING": ErrorCode(
        "E_THRESHOLD_MISSING",
        "阈值未配置",
        "由院内演练方案给出该核查项的允许值后重跑；未给出前一律不判达标。",
    ),
    "E_SNAPSHOT_MISSING": ErrorCode(
        "E_SNAPSHOT_MISSING",
        "快照文件缺失",
        "从备用库导出该表快照放入投送目录，或改走只读取数通道。",
    ),
    # ---- 只读 SQL 取数（统一错误码，上层判定与 UI 只认这些码） ----
    "E_DB_UNREACHABLE": ErrorCode(
        "E_DB_UNREACHABLE",
        "数据库连不上",
        "核对 DR_DB_DSN / HIS_DB_DSN 的主机与端口，确认演练机到库网络可达后重跑。",
    ),
    "E_DB_NO_PERMISSION": ErrorCode(
        "E_DB_NO_PERMISSION",
        "只读账号无权限",
        "该项转「待补证据（权限）」，用权限申请清单导出功能递交信息科补授权。",
    ),
    "E_DB_TABLE_COLUMN_MISSING": ErrorCode(
        "E_DB_TABLE_COLUMN_MISSING",
        "表或列不存在",
        "核对清单四元组（system_code/env/table/column）与库内实际对象名；模型写码引用不存在的表列时一律判「待补证据」。",
    ),
    "E_DB_TIMEOUT": ErrorCode(
        "E_DB_TIMEOUT",
        "查询超时",
        "大表视图查询超时按退避重试；仍超时则改走快照文件或缩小查询范围，不得静默改写实测值。",
    ),
    "E_DB_SYNTAX_ERROR": ErrorCode(
        "E_DB_SYNTAX_ERROR",
        "SQL 语法错误",
        "多为方言差异（分页/时间函数），交由 adapters/dialects.py 的方言层改写后重试。",
    ),
    # ---- 阈值与口径 ----
    "E_THRESHOLD_OUT_OF_RANGE": ErrorCode(
        "E_THRESHOLD_OUT_OF_RANGE",
        "阈值越界",
        "Δ < 0、ρ > 1、ρ ≤ 0、超时 ≤ 0 一律拒绝；请修正院内阈值输入后重跑，不静默改写为缺省值。",
    ),
    "E_THRESHOLD_CONFLICT": ErrorCode(
        "E_THRESHOLD_CONFLICT",
        "口径冲突",
        "两份手册（或清单内联）对同一核查项阈值不一致：批次挂起交人裁定，不取平均、不任选其一。",
    ),
    # ---- 实体绑定与批次状态 ----
    "E_ENTITY_AMBIGUOUS": ErrorCode(
        "E_ENTITY_AMBIGUOUS",
        "实体歧义",
        "同名表/同名系统/一表两库命中多个候选：拒绝并要求人工指定，绝不并轨猜测。",
    ),
    "E_ENTITY_UNBOUND": ErrorCode(
        "E_ENTITY_UNBOUND",
        "实体未绑定",
        "四元组（system_code/env/table/column）缺项：在关键业务清单补齐后重跑。",
    ),
    "E_BATCH_OCCUPIED": ErrorCode(
        "E_BATCH_OCCUPIED",
        "批次被占用",
        "另一进程正在使用同一批次：等待其结束或关闭重复打开的窗口，不互相覆盖。",
    ),
    "E_INVALID_TRANSITION": ErrorCode(
        "E_INVALID_TRANSITION",
        "非法状态跃迁",
        "批次状态机不允许该跃迁：核对当前状态与触发者；存在待补证据项时批次不得进入「已判定」。",
    ),
    "E_IDEMPOTENCY_CONFLICT": ErrorCode(
        "E_IDEMPOTENCY_CONFLICT",
        "幂等键冲突",
        "同一幂等键对应了不同请求体（结论被改过）：拒绝写回，先人工核对结论再重新提交。",
    ),
    # ---- 模型与写回 ----
    "E_MODEL_UNREACHABLE": ErrorCode(
        "E_MODEL_UNREACHABLE",
        "模型不可达",
        "连接失败/超时/5xx 重试耗尽：降级为人工勾选模板，不出结论、不推进批次状态、不写回 ITSM。",
    ),
    "E_MODEL_PROTOCOL_VIOLATION": ErrorCode(
        "E_MODEL_PROTOCOL_VIOLATION",
        "模型输出协议违规",
        "模型输出含结论字段或结构不合规：丢弃该轮输出并要求重写（≤2 次），仍违规转降级。",
    ),
    "E_PERMISSION_MISSING": ErrorCode(
        "E_PERMISSION_MISSING",
        "缺凭据",
        "按 doctor 输出补齐环境变量（DSN/Token/API Key）；缺凭据时不静默改连本地替身。",
    ),
    "E_WRITEBACK_NON_2XX": ErrorCode(
        "E_WRITEBACK_NON_2XX",
        "写回非 2xx",
        "ITSM 未受理：不推进批次状态、保留幂等键可重投；失败原因写进步骤账与工单失败清单。",
    ),
    "E_HTTP_BAD_RESPONSE": ErrorCode(
        "E_HTTP_BAD_RESPONSE",
        "接口返回非 2xx",
        "核对端点路径与请求参数；非 2xx 一律显式失败，不得当作成功或静默重试改写结果。",
    ),
    "E_DIALECT_UNKNOWN": ErrorCode(
        "E_DIALECT_UNKNOWN",
        "方言识别失败",
        "连接自检无法识别数据库方言（PG/MySQL/ODBC）：显式报错，不得静默按默认方言执行。",
    ),
    "E_CHECKLIST_UNREGISTERED": ErrorCode(
        "E_CHECKLIST_UNREGISTERED",
        "清单未登记该表",
        "关键业务清单未登记该手册条目对应的核查项：判「待补证据」，在清单补登记后重跑，不猜表不并轨。",
    ),
    "E_EVIDENCE_UNRESOLVED": ErrorCode(
        "E_EVIDENCE_UNRESOLVED",
        "证据行无法解析",
        "证据行不符合 system.env.table.column@行号 格式：核对来源文件与证据行生成逻辑，人工复核前不得引用。",
    ),
    # ---- 模型网关（task 7） ----
    "E_LLM_CONFIG_INVALID": ErrorCode(
        "E_LLM_CONFIG_INVALID",
        "模型配置错误",
        "4xx 鉴权/参数错误不重试：核对 LLM_BASE_URL / LLM_API_KEY / LLM_MODEL 后重跑。",
    ),
    "E_MODEL_RESPONSE_MALFORMED": ErrorCode(
        "E_MODEL_RESPONSE_MALFORMED",
        "模型响应不可解析",
        "2xx 响应体不是合法结构：按协议违规处理（丢弃并重写，≤2 次），仍不合规则降级。",
    ),
    # ---- SQL 只读白名单（task 24）：拦截码随结果回喂模型重写 ----
    "E_SQL_MULTI_STATEMENT": ErrorCode(
        "E_SQL_MULTI_STATEMENT",
        "多语句拦截",
        "只允许单条 SELECT/WITH…SELECT：拆掉分号后的附加语句再提交。",
    ),
    "E_SQL_WRITE_OP": ErrorCode(
        "E_SQL_WRITE_OP",
        "写操作拦截",
        "INSERT/UPDATE/DELETE/MERGE 等写语句一律拒绝：本产品对院内库只读，改写为 SELECT。",
    ),
    "E_SQL_DDL": ErrorCode(
        "E_SQL_DDL",
        "DDL 拦截",
        "CREATE/DROP/ALTER 等结构变更一律拒绝：只读账号不应产生 DDL，核对取数方向。",
    ),
    "E_SQL_COMMENT_BYPASS": ErrorCode(
        "E_SQL_COMMENT_BYPASS",
        "注释绕过拦截",
        "注释中藏写关键字/拆写标识符/去注释后暴露危险词：删除注释后重新生成 SQL。",
    ),
    "E_SQL_INJECTION_CONSTRUCT": ErrorCode(
        "E_SQL_INJECTION_CONSTRUCT",
        "注入构造拦截",
        "UNION 拼接式注入等构造一律拒绝：核对模型写码方向，只保留只读取数语句。",
    ),
    "E_SQL_DANGEROUS_FUNC": ErrorCode(
        "E_SQL_DANGEROUS_FUNC",
        "危险函数拦截",
        "pg_sleep 等延迟/副作用函数一律拒绝：改用白名单只读函数。",
    ),
    "E_SQL_UNAUTHORIZED_FUNC": ErrorCode(
        "E_SQL_UNAUTHORIZED_FUNC",
        "表外函数拦截",
        "函数不在只读白名单内：如需新函数，先在白名单配置中评审登记。",
    ),
    "E_SQL_NOT_READONLY": ErrorCode(
        "E_SQL_NOT_READONLY",
        "非只读语句",
        "最终语句不是 SELECT/WITH…SELECT：拒绝执行并回喂模型重写。",
    ),
    "E_SQL_EMPTY_STATEMENT": ErrorCode(
        "E_SQL_EMPTY_STATEMENT",
        "空语句",
        "SQL 为空或只有注释：要求模型给出可执行的只读语句。",
    ),
    # ---- 输出契约（task 23） ----
    "E_OUTPUT_UNPARSEABLE": ErrorCode(
        "E_OUTPUT_UNPARSEABLE",
        "模型输出不可解析",
        "输出不是约定的结构化形态：按协议违规丢弃并重写（≤2 次）。",
    ),
    "E_OUTPUT_FIELD_MISSING": ErrorCode(
        "E_OUTPUT_FIELD_MISSING",
        "输出字段缺失",
        "六字段（thought/sql/tables/columns/expected_metric/notes）缺项：回喂缺失字段名要求重写。",
    ),
    "E_OUTPUT_FIELD_TYPE": ErrorCode(
        "E_OUTPUT_FIELD_TYPE",
        "输出字段类型错",
        "字段类型与契约不符（如 tables 不是数组）：回喂类型要求重写。",
    ),
    "E_OUTPUT_CONCLUSION_LEAK": ErrorCode(
        "E_OUTPUT_CONCLUSION_LEAK",
        "结论字段泄漏",
        "模型越权下结论（verdict/结论/pass/fail 等）：丢弃该轮输出，连续违规转人工勾选模板降级。",
    ),
    "E_OUTPUT_TABLE_COLUMN_MISMATCH": ErrorCode(
        "E_OUTPUT_TABLE_COLUMN_MISMATCH",
        "表列与 SQL 不符",
        "tables[]/columns[] 与 SQL 文本不一致（口头与写码不符）：回喂差异要求重写。",
    ),
    # ---- schema 预检（task 25）：五类失败处置路径不同 ----
    "E_SCHEMA_TABLE_MISSING": ErrorCode(
        "E_SCHEMA_TABLE_MISSING",
        "预检：表不存在",
        "核对清单四元组与库内实际表名；确认不存在则判「待补证据」并转权限/建表申请，绝不判达标。",
    ),
    "E_SCHEMA_COLUMN_MISSING": ErrorCode(
        "E_SCHEMA_COLUMN_MISSING",
        "预检：列不存在",
        "多为模型幻觉列名：拦截该轮 SQL，判「待补证据」，回喂真实表头要求重写。",
    ),
    "E_SCHEMA_TYPE_MISMATCH": ErrorCode(
        "E_SCHEMA_TYPE_MISMATCH",
        "预检：类型不符",
        "返回列类型与 expected_metric 不匹配：判「待补证据」，人工核对口径后重跑。",
    ),
    "E_SCHEMA_VIEW_TIMEOUT": ErrorCode(
        "E_SCHEMA_VIEW_TIMEOUT",
        "预检：视图超时",
        "大表视图预检超时：退避重试后仍超时判「待补证据」，改走快照或缩小范围。",
    ),
    "E_SCHEMA_NO_PERMISSION": ErrorCode(
        "E_SCHEMA_NO_PERMISSION",
        "预检：无权限",
        "只读账号无该 schema 权限：判「待补证据（权限）」并导出权限申请清单。",
    ),
    "E_SCHEMA_PROBE_FAILED": ErrorCode(
        "E_SCHEMA_PROBE_FAILED",
        "预检失败（兜底）",
        "预检未通过且无法归入五类：判「待补证据」，把预检原文写进步骤账供人工排查。",
    ),
    # ---- 批次存储与状态（task 11/36） ----
    "E_BATCH_EXISTS": ErrorCode(
        "E_BATCH_EXISTS",
        "批次已存在",
        "同批次号拒绝覆盖创建：确认是要新建批次还是打开已有批次；导入 bundle 时同理。",
    ),
    "E_BATCH_NOT_FOUND": ErrorCode(
        "E_BATCH_NOT_FOUND",
        "批次不存在",
        "核对批次号或 DRCHECK_HOME 指向的状态库；迁移/回执操作前先确认批次已创建。",
    ),
    "E_CHECK_ITEM_NOT_FOUND": ErrorCode(
        "E_CHECK_ITEM_NOT_FOUND",
        "核查项不存在",
        "结论/确认操作指向了不存在的核查项：核对清单登记与批次导入是否完整。",
    ),
    "E_STORE_MIGRATION_FAILED": ErrorCode(
        "E_STORE_MIGRATION_FAILED",
        "存储迁移失败",
        "bundle 来自更高 schema 版本：升级本工具或换低版本导出的 bundle，不得强行承接。",
    ),
    "E_ARCHIVE_PRECONDITION": ErrorCode(
        "E_ARCHIVE_PRECONDITION",
        "归档前置不满足",
        "核查项未全部有结论 / 存在挂起项 / 写回回执不齐：补齐后再归档，缺一不得归档。",
    ),
    # ---- 取数适配（task 31/33） ----
    "E_METRIC_UNKNOWN": ErrorCode(
        "E_METRIC_UNKNOWN",
        "指标未知",
        "核查项指标不在 max_ts/row_count/checksum/exists 之内：在关键业务清单更正 metric 后重跑，不猜指标。",
    ),
    "E_THRESHOLD_UNIT_UNKNOWN": ErrorCode(
        "E_THRESHOLD_UNIT_UNKNOWN",
        "阈值单位未登记",
        "核对阈值输入的单位词表（分钟/小时、比例/百分数、秒）；未登记单位一律显式报错，不猜换算系数。",
    ),
    # ---- 工具目录与降级（task 27/29） ----
    "E_TOOL_UNKNOWN": ErrorCode(
        "E_TOOL_UNKNOWN",
        "工具未登记",
        "模型请求了工具目录之外的工具：拒绝执行，回喂可用工具清单要求重写。",
    ),
    "E_TOOL_NOT_VISIBLE": ErrorCode(
        "E_TOOL_NOT_VISIBLE",
        "工具超出只读范围",
        "目标表不在当前只读账号可见范围：判「待补证据（权限）」并转权限申请清单，不越权取数。",
    ),
    "E_TOOL_INPUT_INVALID": ErrorCode(
        "E_TOOL_INPUT_INVALID",
        "工具入参非法",
        "入参类型/必填/标识符格式不合：在进模型前就被拒，回喂具体字段要求修正。",
    ),
    "E_TOOL_OUTPUT_INVALID": ErrorCode(
        "E_TOOL_OUTPUT_INVALID",
        "工具出参非法",
        "出参结构与登记契约不符：该轮结果丢弃，检查工具实现或模型写码。",
    ),
    "E_TOOL_REGISTRATION_INVALID": ErrorCode(
        "E_TOOL_REGISTRATION_INVALID",
        "工具注册非法",
        "工具登记的入参 schema 不合法：修正目录定义后重启，不带病登记。",
    ),
    "E_TOOL_EXECUTION_FAILED": ErrorCode(
        "E_TOOL_EXECUTION_FAILED",
        "工具执行失败",
        "只读取数动作执行失败：按统一错误码分类处置（连不上/无权限/超时/表列不存在），不静默重试改写结果。",
    ),
    "E_DEGRADE_WRITEBACK_REFUSED": ErrorCode(
        "E_DEGRADE_WRITEBACK_REFUSED",
        "降级期间写回被拒",
        "模型不可达降级期间批次停在「核验中」：写回接口拒绝调用属预期保护，恢复模型端点或走人工勾选模板后再写回。",
    ),
    # ---- 写回门禁与内容边界（task 12/34/35） ----
    "E_WRITEBACK_UNCONFIRMED": ErrorCode(
        "E_WRITEBACK_UNCONFIRMED",
        "未经人工确认",
        "该核查项未经人工勾选确认，拒绝外发 ITSM 工单：先逐条确认结论，再点「确认并生成整改工单」。",
    ),
    "E_WRITEBACK_CONTENT_FORBIDDEN": ErrorCode(
        "E_WRITEBACK_CONTENT_FORBIDDEN",
        "内容越界（禁用词）",
        "工单/结论报告文本含「诊断」「治疗建议」等禁用词：本产品只写实测值与证据行，删除越界内容后再提交。",
    ),
}


class DrcheckError(Exception):
    """带错误码的业务异常。"""

    def __init__(self, code: str, message: str, detail: str = "") -> None:
        spec = ERROR_CODES.get(code)
        self.code = code
        self.title = spec.title if spec else "未登记错误码"
        self.hint = spec.hint if spec else "补登该错误码的处置建议。"
        self.detail = detail
        super().__init__(f"[{code}] {message}")


def describe(code: str) -> str:
    """返回错误码的一句话处置建议。"""
    spec = ERROR_CODES.get(code)
    return spec.hint if spec else "补登该错误码的处置建议。"


# 错误码常量：取值与 ERROR_CODES 的键一致（单一事实来源为本文件）。
# 包内其他模块需要以常量形式引用错误码时一律从这里导入，
# 避免反向依赖上游模块造成循环导入（如 model_gateway → exec → agent_loop → model_gateway）。
E_MODEL_PROTOCOL_VIOLATION: str = "E_MODEL_PROTOCOL_VIOLATION"
