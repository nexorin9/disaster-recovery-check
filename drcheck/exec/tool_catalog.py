# -*- coding: utf-8 -*-
"""院内只读工具目录（M2 输入侧，task 27）。

对照参考实现（github_ref/smolagents，只读）的取舍：

* ``tools.py:106 Tool``——确认了「类型化入参 + 注册时校验」的契约形态：
  inputs 每个入参带 type/description，``validate_arguments()`` 在装载期校验
  类属性与 forward 签名一致性。**复用**其 inputs schema 结构与
  AUTHORIZED_TYPES 词表、``to_code_prompt`` 的提示词渲染思路；**改写**两点：
  校验对象从「Python 调用签名」换成「院内只读取数动作的入参 dict」，且新增
  调用前的逐字段类型/必填/标识符格式校验（:meth:`DrCheckTool.check_arguments`），
  非法入参在进门（模型调用/打库）之前就被拒；
* ``cli.py`` 的工具目录装载（TOOL_MAPPING → available_tools → 注入 agent）——
  **复用**「目录登记 + 按名装载 + 未登记即报错」的装载模型；**改写**为
  :class:`ToolCatalog`：目录按当前只读账号实际可见范围过滤（注入可见表清单），
  依赖未注入的工具不登记（模型拿不到无权限表的工具）。

安全边界：所有工具一律只读；数据库工具的执行 SQL 由目录内固定模板生成，
表/列标识符经格式校验（防注入拼接），生成后再过一遍 sql_guard 白名单
（防御纵深）；连接一律经注入的 ConnFactory（与 schema_probe 同模式），
目录自身不持有任何连接与凭据。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Callable

from ..core.errors import DrcheckError
from .schema_probe import ConnFactory
from .sql_guard import inspect_sql

# ---- 新增错误码（字符串码，交主 Agent 登记进 ERROR_CODES） ----
E_TOOL_UNKNOWN = "E_TOOL_UNKNOWN"                        # 工具名未登记
E_TOOL_NOT_VISIBLE = "E_TOOL_NOT_VISIBLE"                # 表不在只读账号可见范围
E_TOOL_INPUT_INVALID = "E_TOOL_INPUT_INVALID"            # 入参逐字段校验不过
E_TOOL_OUTPUT_INVALID = "E_TOOL_OUTPUT_INVALID"          # 出参校验不过
E_TOOL_REGISTRATION_INVALID = "E_TOOL_REGISTRATION_INVALID"  # 注册校验不过
E_TOOL_EXECUTION_FAILED = "E_TOOL_EXECUTION_FAILED"      # 只读执行失败（兜底分类）

# 入参类型词表（对照 smolagents AUTHORIZED_TYPES，去掉媒体类型：院内取数用不到）
AUTHORIZED_TYPES = ("string", "integer", "number", "boolean", "array", "object", "any")

# 标识符格式：裸表名或 schema.table（防注入拼接；列名同此）
_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)?$")

# 数据库工具模板（表列标识符已经过格式校验，聚合函数为白名单内函数）
_SQL_MAX_TS = "SELECT max({column}) AS metric_value FROM {table}"
_SQL_ROW_COUNT = "SELECT count(*) AS metric_value FROM {table}"
_SQL_COLUMN_FETCH = "SELECT {column} FROM {table}"


@dataclass(frozen=True)
class ToolViolation:
    """一条工具契约违规：错误码 + 字段 + 原因（不复述敏感原文）。"""

    code: str
    field: str
    reason: str


@dataclass
class ToolCallRequest:
    """一次工具调用请求：工具名 + 类型化入参。"""

    tool_name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass
class ToolDispatch:
    """目录分发结果。

    stage 取值：
    * ``rejected``         —— 入参/可见性/登记校验不过，**未执行任何动作**；
    * ``execution_failed`` —— 只读执行失败（携错误码）；
    * ``output_invalid``   —— 执行成功但出参校验不过（结果不放行）；
    * ``executed``         —— 入参与出参均合规，result 为工具产出。
    """

    ok: bool
    stage: str
    violations: list[ToolViolation] = field(default_factory=list)
    result: dict | None = None
    error_code: str = ""
    message: str = ""


def _type_ok(expected: str, value: object) -> bool:
    """单类型判定：bool 不算 integer/number（防 True 当 1 用）。"""
    if expected == "any":
        return True
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    return False


@dataclass
class DrCheckTool:
    """一个院内只读取数工具：类型化入参 + 出参校验 + 注入的执行动作。

    :param inputs: 入参契约 {参数名: {"type": str, "description": str,
        "required": bool, "identifier": bool}}；identifier=True 的字符串参数
        额外做表/列标识符格式校验。
    :param output_type: 出参类型（AUTHORIZED_TYPES 之一）。
    :param output_required_keys: 出参 dict 必含键（出参校验）。
    :param executor: 注入的只读执行动作 ``executor(arguments) -> dict``；
        未注入的工具不登记（模型拿不到不能执行的工具）。
    :param scope_tables: 工具绑定的表（小写）；空表示不绑定表（HTTP 类工具）。
    """

    name: str
    description: str
    inputs: dict[str, dict]
    output_type: str
    executor: Callable[[dict], dict] | None = None
    output_required_keys: tuple[str, ...] = ()
    scope_tables: tuple[str, ...] = ()

    # ---- 注册期校验（对照 smolagents Tool.validate_arguments） ----

    def validate_registration(self) -> list[ToolViolation]:
        """装载期校验：必备属性、名称、入参契约、出参类型、执行动作。"""
        violations: list[ToolViolation] = []
        if not self.name or not re.match(r"^[a-z][a-z0-9_]*$", self.name):
            violations.append(ToolViolation(E_TOOL_REGISTRATION_INVALID, "name",
                                            f"工具名必须是合法小写标识符：{self.name!r}"))
        if not isinstance(self.description, str) or not self.description.strip():
            violations.append(ToolViolation(E_TOOL_REGISTRATION_INVALID, "description", "工具描述缺失"))
        if not isinstance(self.inputs, dict) or not self.inputs:
            violations.append(ToolViolation(E_TOOL_REGISTRATION_INVALID, "inputs", "入参契约缺失或为空"))
        else:
            for input_name, spec in self.inputs.items():
                if not isinstance(spec, dict) or "type" not in spec or "description" not in spec:
                    violations.append(ToolViolation(E_TOOL_REGISTRATION_INVALID, input_name,
                                                    "入参契约必须含 type 与 description"))
                    continue
                types = spec["type"] if isinstance(spec["type"], (list, tuple)) else [spec["type"]]
                bad = [t for t in types if t not in AUTHORIZED_TYPES]
                if bad:
                    violations.append(ToolViolation(E_TOOL_REGISTRATION_INVALID, input_name,
                                                    f"入参类型 {bad} 不在授权词表 {AUTHORIZED_TYPES}"))
        if self.output_type not in AUTHORIZED_TYPES:
            violations.append(ToolViolation(E_TOOL_REGISTRATION_INVALID, "output_type",
                                            f"出参类型 {self.output_type!r} 不在授权词表"))
        if self.executor is None:
            violations.append(ToolViolation(E_TOOL_REGISTRATION_INVALID, "executor",
                                            "执行动作未注入：依赖缺失的工具不得登记"))
        return violations

    # ---- 调用前逐字段校验（task 27 第 3 条：非法入参在进模型前就被拒） ----

    def check_arguments(self, arguments: dict) -> list[ToolViolation]:
        """逐字段校验类型与必填；返回违规列表（空列表 = 合规）。"""
        violations: list[ToolViolation] = []
        if not isinstance(arguments, dict):
            return [ToolViolation(E_TOOL_INPUT_INVALID, "", f"入参必须是 dict，实际为 {type(arguments).__name__}")]
        unknown = sorted(set(arguments) - set(self.inputs))
        for name in unknown:
            violations.append(ToolViolation(E_TOOL_INPUT_INVALID, name, "未登记的入参字段（越权传参）"))
        for name, spec in self.inputs.items():
            required = bool(spec.get("required", False))
            present = name in arguments and arguments[name] is not None
            if not present:
                if required:
                    violations.append(ToolViolation(E_TOOL_INPUT_INVALID, name, "缺少必填入参"))
                continue
            value = arguments[name]
            types = spec["type"] if isinstance(spec["type"], (list, tuple)) else [spec["type"]]
            if not any(_type_ok(t, value) for t in types):
                violations.append(ToolViolation(
                    E_TOOL_INPUT_INVALID, name,
                    f"入参类型不符：期望 {'/'.join(types)}，实际 {type(value).__name__}",
                ))
                continue
            if spec.get("identifier") and isinstance(value, str):
                if not _IDENTIFIER_RE.match(value.strip()):
                    violations.append(ToolViolation(
                        E_TOOL_INPUT_INVALID, name,
                        f"入参 {value!r} 不是合法表/列标识符（防注入拼接，拒绝执行）",
                    ))
                elif not value.strip():
                    violations.append(ToolViolation(E_TOOL_INPUT_INVALID, name, "入参为空串"))
            if isinstance(value, str) and not value.strip():
                violations.append(ToolViolation(E_TOOL_INPUT_INVALID, name, "入参为空串"))
        return violations

    # ---- 出参校验 ----

    def validate_output(self, output: object) -> list[ToolViolation]:
        """出参校验：类型与必含键；不合规的结果不放行。"""
        violations: list[ToolViolation] = []
        if not _type_ok(self.output_type, output):
            violations.append(ToolViolation(
                E_TOOL_OUTPUT_INVALID, "",
                f"出参类型不符：期望 {self.output_type}，实际 {type(output).__name__}",
            ))
            return violations
        if isinstance(output, dict):
            missing = [key for key in self.output_required_keys if key not in output]
            if missing:
                violations.append(ToolViolation(E_TOOL_OUTPUT_INVALID, "", f"出参缺必含键：{'、'.join(missing)}"))
        return violations

    # ---- 提示词渲染（对照 smolagents Tool.to_code_prompt 的改写） ----

    def to_prompt_text(self) -> str:
        """渲染进系统提示词的工具说明：名称 + 描述 + 入参签名 + 出参类型。"""
        args = ", ".join(
            f"{name}: {spec['type']}" + ("" if spec.get("required") else "（可缺省）")
            for name, spec in self.inputs.items()
        )
        lines = [
            f"- {self.name}({args}) -> {self.output_type}",
            f"  {self.description}",
        ]
        for name, spec in self.inputs.items():
            lines.append(f"  · {name}：{spec['description']}")
        return "\n".join(lines)


def _make_db_executor(conn_factory: ConnFactory, mode: str) -> Callable[[dict], dict]:
    """构造数据库类只读工具的注入执行动作。

    :param mode: ``max_ts`` / ``row_count``（聚合出参 metric_value）或
        ``checksum``（逐行取值算 SHA-256 摘要，与快照算子 op_checksum 同口径）。
        模板生成 SQL → 白名单复核 → 只读连接执行。
    """
    needs_column = mode in ("max_ts", "checksum")

    def executor(arguments: dict) -> dict:
        table = str(arguments["table_name"]).strip()
        column = str(arguments.get("column", "") or "").strip()
        if needs_column and not column:
            raise DrcheckError(E_TOOL_INPUT_INVALID, f"工具 read_table_{mode} 需要列参数 column")
        if mode == "max_ts":
            sql = _SQL_MAX_TS.format(table=table, column=column)
        elif mode == "row_count":
            sql = _SQL_ROW_COUNT.format(table=table)
        else:
            sql = _SQL_COLUMN_FETCH.format(table=table, column=column)
        guard = inspect_sql(sql)
        if not guard.allowed:
            # 防御纵深：模板生成的 SQL 理论必过白名单；不过则拒绝执行并落错误码
            raise DrcheckError(E_TOOL_EXECUTION_FAILED,
                               f"工具生成的 SQL 未过只读白名单：{guard.codes}")
        conn = conn_factory()
        cursor = conn.execute(sql)
        rows = cursor.fetchall() or []
        if mode == "checksum":
            values = [str(row[0]) for row in rows if row and row[0] is not None]
            digest = hashlib.sha256("\n".join(values).encode("utf-8")).hexdigest()
            return {"checksum": digest, "row_count": len(values), "sql_text": sql}
        value = rows[0][0] if rows else None
        return {"metric_value": value, "sql_text": sql, "row_count": len(rows)}

    return executor


def build_default_tools(
    *,
    conn_factory: ConnFactory | None = None,
    asset_reader: Any | None = None,
    monitor_reader: Any | None = None,
) -> list[DrCheckTool]:
    """登记院内只读工具（依赖未注入的工具不登记，模型拿不到不能执行的工具）。

    五类工具：读某库某表的时间戳 / 行数 / 校验和（需 conn_factory），
    读资产台账某系统（需 asset_reader：adapters/asset_ledger.AssetLedgerAdapter），
    读接口监测某回执（需 monitor_reader：adapters/interface_monitor.InterfaceMonitorAdapter）。
    """
    tools: list[DrCheckTool] = []
    if conn_factory is not None:
        tools.append(DrCheckTool(
            name="read_table_max_ts",
            description="读某库某表的最新业务时间戳（max 聚合，只读）",
            inputs={
                "system_code": {"type": "string", "description": "系统编码（清单四元组）", "required": True},
                "env": {"type": "string", "description": "环境（dr / prod）", "required": True},
                "table_name": {"type": "string", "description": "表名（可 schema.table）", "required": True, "identifier": True},
                "column": {"type": "string", "description": "业务时间戳列", "required": True, "identifier": True},
            },
            output_type="object",
            output_required_keys=("metric_value", "sql_text"),
            executor=_make_db_executor(conn_factory, "max_ts"),
        ))
        tools.append(DrCheckTool(
            name="read_table_row_count",
            description="读某库某表的总行数（count 聚合，只读）",
            inputs={
                "system_code": {"type": "string", "description": "系统编码（清单四元组）", "required": True},
                "env": {"type": "string", "description": "环境（dr / prod）", "required": True},
                "table_name": {"type": "string", "description": "表名（可 schema.table）", "required": True, "identifier": True},
            },
            output_type="object",
            output_required_keys=("metric_value", "sql_text"),
            executor=_make_db_executor(conn_factory, "row_count"),
        ))
        tools.append(DrCheckTool(
            name="read_table_checksum",
            description="读某库某表某列的校验和（逐行取值 SHA-256 摘要，与快照算子 op_checksum 同口径）",
            inputs={
                "system_code": {"type": "string", "description": "系统编码（清单四元组）", "required": True},
                "env": {"type": "string", "description": "环境（dr / prod）", "required": True},
                "table_name": {"type": "string", "description": "表名（可 schema.table）", "required": True, "identifier": True},
                "column": {"type": "string", "description": "校验列", "required": True, "identifier": True},
            },
            output_type="object",
            output_required_keys=("checksum", "row_count", "sql_text"),
            executor=_make_db_executor(conn_factory, "checksum"),
        ))
    if asset_reader is not None:
        tools.append(DrCheckTool(
            name="read_asset_ledger_system",
            description="读资产台账某系统：属于哪套灾备、落在哪个环境、责任科室（只读 HTTP）",
            inputs={
                "system_code": {"type": "string", "description": "资产台账系统编码", "required": True},
            },
            output_type="object",
            output_required_keys=("system_code", "env", "db_name", "owner_dept"),
            executor=lambda arguments: _asset_to_dict(asset_reader.fetch_system(str(arguments["system_code"]))),
        ))
    if monitor_reader is not None:
        tools.append(DrCheckTool(
            name="read_interface_receipt",
            description="读接口监测某前置机最近一次回执：回执时间、错误码与报文条数（只读 HTTP）",
            inputs={
                "front_machine_code": {"type": "string", "description": "医保前置机编码", "required": True},
            },
            output_type="object",
            output_required_keys=("front_machine", "receipt_time", "error_code", "message_count", "status"),
            executor=lambda arguments: _receipt_to_dict(monitor_reader.fetch_receipt(str(arguments["front_machine_code"]))),
        ))
    return tools


def _asset_to_dict(record: Any) -> dict:
    """AssetRecord → 工具出参 dict（只读适配产出统一化）。"""
    return {
        "system_code": getattr(record, "system_code", ""),
        "env": getattr(record, "env", ""),
        "db_name": getattr(record, "db_name", ""),
        "owner_dept": getattr(record, "owner_dept", ""),
        "dr_bundle": getattr(record, "dr_bundle", ""),
    }


def _receipt_to_dict(status: Any) -> dict:
    """ReceiptStatus → 工具出参 dict（只读适配产出统一化）。"""
    return {
        "front_machine": getattr(status, "front_machine", ""),
        "receipt_time": getattr(status, "receipt_time", ""),
        "error_code": getattr(status, "error_code", ""),
        "message_count": getattr(status, "message_count", 0),
        "status": getattr(status, "status", ""),
        "missing_parts": list(getattr(status, "missing_parts", []) or []),
    }


class ToolCatalog:
    """工具目录：登记 + 按只读账号可见范围过滤 + 调用前门禁 + 分发。

    :param visible_tables: 当前只读账号实际可见的表清单（schema.table 或裸表名，
        大小写不敏感）；数据库类工具按此过滤，范围外表的工具模型拿不到。
    :param tools: 登记的工具；缺省调 :func:`build_default_tools`（依赖需注入）。
    """

    def __init__(self, visible_tables: Any = (), *, tools: list[DrCheckTool] | None = None) -> None:
        if isinstance(visible_tables, str):
            visible_tables = [part for part in visible_tables.replace("、", ",").split(",") if part.strip()]
        self.visible_tables: frozenset[str] = frozenset(
            str(name).strip().lower() for name in (visible_tables or ()) if str(name).strip()
        )
        self._tools: dict[str, DrCheckTool] = {}
        for tool in tools if tools is not None else []:
            self.register(tool)

    # ---- 登记与过滤 ----

    def register(self, tool: DrCheckTool) -> None:
        """登记一个工具；注册校验不过即拒（E_TOOL_REGISTRATION_INVALID）。"""
        violations = tool.validate_registration()
        if violations:
            raise DrcheckError(
                E_TOOL_REGISTRATION_INVALID,
                f"工具 {tool.name or '（无名）'} 注册校验不过：" + "；".join(v.reason for v in violations),
            )
        if tool.name in self._tools:
            raise DrcheckError(E_TOOL_REGISTRATION_INVALID, f"工具名重复登记：{tool.name}")
        self._tools[tool.name] = tool

    def register_defaults(
        self,
        *,
        conn_factory: ConnFactory | None = None,
        asset_reader: Any | None = None,
        monitor_reader: Any | None = None,
    ) -> int:
        """登记缺省五类工具（依赖未注入的不登记），返回登记数。"""
        tools = build_default_tools(conn_factory=conn_factory, asset_reader=asset_reader, monitor_reader=monitor_reader)
        for tool in tools:
            self.register(tool)
        return len(tools)

    def tool_is_visible(self, tool: DrCheckTool) -> bool:
        """工具可见性：不绑定表的工具（HTTP 类）恒可见；绑定表的按可见范围过滤。"""
        if tool.scope_tables:
            return any(name in self.visible_tables for name in tool.scope_tables)
        if "table_name" in tool.inputs:
            # 数据库类通用工具的表在请求参数里，可见性在 check_request 逐请求判定；
            # 目录层面要求至少注入了可见范围，否则模型拿不到任何库表工具。
            return bool(self.visible_tables)
        return True

    def list_tools(self) -> list[DrCheckTool]:
        """按名称升序返回可见工具（模型只能从这份目录里挑）。"""
        return sorted(
            (tool for tool in self._tools.values() if self.tool_is_visible(tool)),
            key=lambda tool: tool.name,
        )

    def get(self, name: str) -> DrCheckTool | None:
        """按名取可见工具；未登记或不可见返回 None。"""
        tool = self._tools.get(name)
        if tool is None or not self.tool_is_visible(tool):
            return None
        return tool

    # ---- 请求构造与门禁 ----

    @staticmethod
    def metric_to_tool(metric: str) -> str:
        """清单指标 → 数据库类工具名（未识别指标返回空串，由调用方判待补证据）。"""
        return {
            "max_ts": "read_table_max_ts",
            "row_count": "read_table_row_count",
            "checksum": "read_table_checksum",
        }.get(str(metric or "").strip(), "")

    def build_request_from_check_item(self, check_item: Any) -> ToolCallRequest:
        """把关键业务清单条目转换成类型化工具调用请求（确定性侧，不经模型）。

        指标未识别或系统/环境/表缺项时仍构造请求，由 :meth:`check_request`
        逐字段拒（非法入参在进模型前就被拒）。
        """
        metric = str(getattr(check_item, "metric", "") or "").strip()
        tool_name = self.metric_to_tool(metric)
        arguments = {
            "system_code": str(getattr(check_item, "system_code", "") or ""),
            "env": str(getattr(check_item, "env", "") or ""),
            "table_name": str(getattr(check_item, "table_name", "") or ""),
            "column": str(getattr(check_item, "biz_ts_column", "") or ""),
        }
        if not tool_name:
            return ToolCallRequest(tool_name=metric or "（未识别指标）", arguments=arguments)
        if tool_name == "read_table_row_count":
            # 行数针对整张表，不绑定列：去掉 column 入参（避免越权字段被门禁误拒）
            arguments.pop("column", None)
        return ToolCallRequest(tool_name=tool_name, arguments=arguments)

    def check_request(self, request: ToolCallRequest) -> list[ToolViolation]:
        """调用前门禁：工具已登记 ∧ 在可见范围 ∧ 入参逐字段合规。"""
        violations: list[ToolViolation] = []
        tool = self._tools.get(request.tool_name)
        if tool is None:
            return [ToolViolation(E_TOOL_UNKNOWN, "tool_name", f"工具 {request.tool_name!r} 未登记")]
        if not self.tool_is_visible(tool):
            violations.append(ToolViolation(
                E_TOOL_NOT_VISIBLE, "tool_name",
                f"工具 {tool.name} 不在当前只读账号可见范围（未注入可见表清单）",
            ))
        table = str(request.arguments.get("table_name", "") or "").strip().lower()
        if table and self.visible_tables and not self._table_visible(table):
            violations.append(ToolViolation(
                E_TOOL_NOT_VISIBLE, "table_name",
                f"表 {table} 不在只读账号可见范围：模型拿不到无权限表的工具，转权限申请",
            ))
        violations.extend(tool.check_arguments(request.arguments))
        return violations

    def _table_visible(self, table_lower: str) -> bool:
        """可见范围判定：裸表名命中，或 schema.table 的 schema 段命中。"""
        if table_lower in self.visible_tables:
            return True
        head = table_lower.split(".", 1)[0]
        return any(visible == head or visible == table_lower or visible.endswith("." + table_lower)
                   for visible in self.visible_tables)

    def run_guarded(self, request: ToolCallRequest, on_valid: Callable[[dict], Any]) -> tuple[list[ToolViolation], Any]:
        """门禁式执行：先逐字段校验入参；**合法才执行 on_valid（如模型调用）**。

        非法入参直接拒绝：on_valid 一次都不会被调用（不浪费模型调用）。
        返回 ``(violations, result_or_None)``。
        """
        violations = self.check_request(request)
        if violations:
            return violations, None
        return [], on_valid(request.arguments)

    def dispatch(self, request: ToolCallRequest) -> ToolDispatch:
        """只读分发：门禁 → 执行注入动作 → 出参校验；任一环节不过都不放行结果。"""
        violations = self.check_request(request)
        if violations:
            return ToolDispatch(False, "rejected", violations, None,
                                error_code=violations[0].code,
                                message="；".join(v.reason for v in violations))
        tool = self._tools[request.tool_name]
        try:
            output = tool.executor(dict(request.arguments))  # type: ignore[union-attr]
        except DrcheckError as exc:
            return ToolDispatch(False, "execution_failed", [], None, error_code=exc.code, message=str(exc))
        except Exception as exc:  # 连接层异常统一归类，不静默
            return ToolDispatch(False, "execution_failed", [], None,
                                error_code=E_TOOL_EXECUTION_FAILED,
                                message=f"只读执行失败：{type(exc).__name__}: {exc}")
        output_violations = tool.validate_output(output)
        if output_violations:
            return ToolDispatch(False, "output_invalid", output_violations, None,
                                error_code=E_TOOL_OUTPUT_INVALID,
                                message="；".join(v.reason for v in output_violations))
        return ToolDispatch(True, "executed", [], output if isinstance(output, dict) else None)

    # ---- 提示词渲染 ----

    def prompt_text(self) -> str:
        """工具目录文本（仅可见工具）：并入系统提示词，模型只能从目录里挑。"""
        visible = self.list_tools()
        if not visible:
            return "（当前只读账号无可见工具：本批次不得引用任何库表，先补清单绑定与权限。）"
        return "\n".join(tool.to_prompt_text() for tool in visible)

    def describe(self) -> dict[str, Any]:
        """目录概览（供 UI 状态条 / 审计）：可见工具名与可见表数量，不含凭据。"""
        return {
            "tool_count": len(self._tools),
            "visible_tools": [tool.name for tool in self.list_tools()],
            "visible_table_count": len(self.visible_tables),
        }


__all__ = [
    "AUTHORIZED_TYPES",
    "E_TOOL_EXECUTION_FAILED",
    "E_TOOL_INPUT_INVALID",
    "E_TOOL_NOT_VISIBLE",
    "E_TOOL_OUTPUT_INVALID",
    "E_TOOL_REGISTRATION_INVALID",
    "E_TOOL_UNKNOWN",
    "DrCheckTool",
    "ToolCallRequest",
    "ToolCatalog",
    "ToolDispatch",
    "ToolViolation",
    "build_default_tools",
]
