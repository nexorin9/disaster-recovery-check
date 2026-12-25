# -*- coding: utf-8 -*-
"""工具目录测试（id 27）：登记校验、入参逐字段校验、可见范围过滤、
只读分发执行、出参校验，以及「非法入参在进模型前就被拒」
（计数替身网关断言模型调用次数为 0）。

替身连接 / 替身网关只在测试层；产品代码经注入的 ConnFactory 与回调访问。
"""

from __future__ import annotations

import pytest

from drcheck.core.errors import DrcheckError
from drcheck.exec.tool_catalog import (
    E_TOOL_EXECUTION_FAILED,
    E_TOOL_INPUT_INVALID,
    E_TOOL_NOT_VISIBLE,
    E_TOOL_OUTPUT_INVALID,
    E_TOOL_REGISTRATION_INVALID,
    E_TOOL_UNKNOWN,
    DrCheckTool,
    ToolCallRequest,
    ToolCatalog,
    build_default_tools,
)
from drcheck.ingest.checklist_reader import CheckItem


# ---- 替身（只在测试层） ----


class StubCursor:
    def __init__(self, rows):
        self._rows = [tuple(row) for row in rows]

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class StubConnection:
    """替身只读连接：计数查询次数，按 SQL 返回固定行。"""

    def __init__(self, rows=(("2026-11-24 10:00:00",))):
        self.rows = rows
        self.calls: list[str] = []

    def execute(self, sql, params=None):
        self.calls.append(sql)
        return StubCursor(self.rows)


class CountingGateway:
    """计数替身网关：记录 complete() 调用次数；被调用即说明门禁失守。"""

    def __init__(self):
        self.calls = 0

    def complete(self, messages, *, check_item_id=""):
        self.calls += 1
        return {"role": "assistant", "content": "{}"}


def _catalog_with_visible(visible=("his_orders",)) -> ToolCatalog:
    catalog = ToolCatalog(visible_tables=list(visible))
    catalog.register_defaults(conn_factory=lambda: StubConnection())
    return catalog


# ---- 登记与注册校验 ----

def test_default_tools_registered_only_when_deps_injected():
    """依赖未注入的工具不登记：模型拿不到不能执行的工具。"""
    tools = build_default_tools()
    assert tools == []  # 三个依赖都没注入
    catalog = ToolCatalog()
    count = catalog.register_defaults(conn_factory=lambda: StubConnection())
    assert count == 3  # 只有数据库类三工具
    assert [t.name for t in catalog.list_tools()] == []  # 未注入可见范围 → 库表工具不可见


def test_registration_rejects_bad_tool():
    catalog = ToolCatalog()
    bad = DrCheckTool(name="Bad Name!", description="", inputs={}, output_type="object",
                      executor=lambda arguments: {})
    with pytest.raises(DrcheckError) as excinfo:
        catalog.register(bad)
    assert excinfo.value.code == E_TOOL_REGISTRATION_INVALID


def test_registration_rejects_missing_executor():
    catalog = ToolCatalog()
    bad = DrCheckTool(name="t", description="d", inputs={"a": {"type": "string", "description": "x", "required": True}},
                      output_type="object", executor=None)
    with pytest.raises(DrcheckError) as excinfo:
        catalog.register(bad)
    assert excinfo.value.code == E_TOOL_REGISTRATION_INVALID


# ---- 入参逐字段校验 ----

def test_check_arguments_missing_required():
    catalog = _catalog_with_visible()
    request = ToolCallRequest("read_table_max_ts", {
        "system_code": "HIS", "env": "dr", "table_name": "his_orders",
        # 缺 column（必填）
    })
    violations = catalog.check_request(request)
    assert violations and all(v.code == E_TOOL_INPUT_INVALID for v in violations)
    assert any(v.field == "column" for v in violations)


def test_check_arguments_wrong_type():
    catalog = _catalog_with_visible()
    request = ToolCallRequest("read_table_max_ts", {
        "system_code": "HIS", "env": "dr", "table_name": "his_orders", "column": 123,
    })
    violations = catalog.check_request(request)
    assert any(v.code == E_TOOL_INPUT_INVALID and v.field == "column" for v in violations)


def test_check_arguments_unknown_field_rejected():
    catalog = _catalog_with_visible()
    request = ToolCallRequest("read_table_max_ts", {
        "system_code": "HIS", "env": "dr", "table_name": "his_orders", "column": "biz_ts",
        "drop_table": "his_orders",  # 越权传参
    })
    violations = catalog.check_request(request)
    assert any(v.field == "drop_table" for v in violations)


def test_check_arguments_identifier_injection_rejected():
    """表/列标识符含注入形态 → 拒绝执行（防拼接注入）。"""
    catalog = _catalog_with_visible()
    request = ToolCallRequest("read_table_max_ts", {
        "system_code": "HIS", "env": "dr",
        "table_name": "his_orders; DROP TABLE x", "column": "biz_ts",
    })
    violations = catalog.check_request(request)
    assert any(v.code == E_TOOL_INPUT_INVALID and v.field == "table_name" for v in violations)


def test_unknown_tool_rejected():
    catalog = _catalog_with_visible()
    violations = catalog.check_request(ToolCallRequest("read_the_world", {}))
    assert violations and violations[0].code == E_TOOL_UNKNOWN


# ---- 非法入参在进模型前就被拒（模型调用计数为 0） ----

def test_invalid_input_rejected_before_model_call():
    gateway = CountingGateway()
    catalog = _catalog_with_visible()
    request = ToolCallRequest("read_table_max_ts", {
        "system_code": "HIS", "env": "dr", "table_name": "his_orders",
        # 缺 column：非法入参
    })
    violations, result = catalog.run_guarded(
        request, on_valid=lambda args: gateway.complete([{"role": "user", "content": str(args)}])
    )
    assert violations, "非法入参必须被门禁拒绝"
    assert result is None
    assert gateway.calls == 0, "非法入参在进模型前就被拒：不浪费一次模型调用"


def test_valid_input_passes_gate_to_model():
    """对照用例：合法入参才放行到模型调用（门禁不放行=全部拒绝是错的）。"""
    gateway = CountingGateway()
    catalog = _catalog_with_visible()
    request = ToolCallRequest("read_table_max_ts", {
        "system_code": "HIS", "env": "dr", "table_name": "his_orders", "column": "biz_ts",
    })
    violations, result = catalog.run_guarded(
        request, on_valid=lambda args: gateway.complete([{"role": "user", "content": str(args)}])
    )
    assert violations == []
    assert result is not None
    assert gateway.calls == 1


# ---- 权限与读范围约束 ----

def test_table_outside_visible_scope_rejected():
    catalog = _catalog_with_visible(visible=("his_orders",))
    request = ToolCallRequest("read_table_max_ts", {
        "system_code": "EMR", "env": "dr", "table_name": "dr_patients", "column": "biz_ts",
    })
    violations = catalog.check_request(request)
    assert any(v.code == E_TOOL_NOT_VISIBLE and v.field == "table_name" for v in violations)


def test_schema_level_visible_scope_matches_qualified_table():
    catalog = ToolCatalog(visible_tables=["his"])
    catalog.register_defaults(conn_factory=lambda: StubConnection())
    assert catalog._table_visible("his.his_orders")


def test_prompt_text_only_lists_visible_tools():
    catalog = _catalog_with_visible(visible=("his_orders",))
    text = catalog.prompt_text()
    assert "read_table_max_ts" in text
    assert "read_table_row_count" in text
    assert "read_table_checksum" in text
    # 未注入的 HTTP 工具不在目录里
    assert "read_asset_ledger_system" not in text


# ---- 只读分发执行与出参校验 ----

def test_dispatch_max_ts_executes_on_stub_connection():
    conn = StubConnection(rows=[("2026-11-24 10:00:00",)])
    catalog = ToolCatalog(visible_tables=["his_orders"])
    catalog.register_defaults(conn_factory=lambda: conn)
    dispatch = catalog.dispatch(ToolCallRequest("read_table_max_ts", {
        "system_code": "HIS", "env": "dr", "table_name": "his_orders", "column": "biz_ts",
    }))
    assert dispatch.ok is True and dispatch.stage == "executed"
    assert dispatch.result["metric_value"] == "2026-11-24 10:00:00"
    assert "max(biz_ts)" in conn.calls[0]
    assert conn.calls[0].strip().upper().startswith("SELECT")  # 只读


def test_dispatch_checksum_matches_snapshot_operator_semantics():
    """校验和 = 逐行取值换行拼接的 SHA-256（与 verify/operators.op_checksum 同口径）。"""
    import hashlib
    rows = [("v1",), ("v2",), ("v3",)]
    conn = StubConnection(rows=rows)
    catalog = ToolCatalog(visible_tables=["his_orders"])
    catalog.register_defaults(conn_factory=lambda: conn)
    dispatch = catalog.dispatch(ToolCallRequest("read_table_checksum", {
        "system_code": "HIS", "env": "dr", "table_name": "his_orders", "column": "biz_ts",
    }))
    assert dispatch.ok is True
    expected = hashlib.sha256("\n".join(["v1", "v2", "v3"]).encode("utf-8")).hexdigest()
    assert dispatch.result["checksum"] == expected
    assert dispatch.result["row_count"] == 3


def test_dispatch_output_violation_not_released():
    """出参缺必含键 → output_invalid，结果不放行。"""
    catalog = ToolCatalog(visible_tables=["his_orders"])
    catalog.register(DrCheckTool(
        name="broken_tool",
        description="出参不合规的替身工具",
        inputs={"a": {"type": "string", "description": "x", "required": True}},
        output_type="object",
        output_required_keys=("metric_value",),
        executor=lambda arguments: {"wrong_key": 1},
    ))
    dispatch = catalog.dispatch(ToolCallRequest("broken_tool", {"a": "x"}))
    assert dispatch.ok is False and dispatch.stage == "output_invalid"
    assert dispatch.error_code == E_TOOL_OUTPUT_INVALID
    assert dispatch.result is None


def test_dispatch_execution_failure_classified():
    class BoomConn:
        def execute(self, sql, params=None):
            raise OSError("connection reset by peer")

    catalog = ToolCatalog(visible_tables=["his_orders"])
    catalog.register_defaults(conn_factory=lambda: BoomConn())
    dispatch = catalog.dispatch(ToolCallRequest("read_table_row_count", {
        "system_code": "HIS", "env": "dr", "table_name": "his_orders",
    }))
    assert dispatch.ok is False and dispatch.stage == "execution_failed"
    assert dispatch.error_code == E_TOOL_EXECUTION_FAILED


# ---- 清单条目 → 类型化请求 ----

def test_build_request_from_check_item():
    catalog = _catalog_with_visible()
    item = CheckItem(
        check_item_id="CK-01", manual_item_no="HM-01", system_code="HIS", env="dr",
        table_name="his_orders", biz_ts_column="biz_ts", metric="max_ts",
        threshold_value="5", threshold_source="方案", row_no=2,
    )
    request = catalog.build_request_from_check_item(item)
    assert request.tool_name == "read_table_max_ts"
    assert request.arguments["table_name"] == "his_orders"
    assert catalog.check_request(request) == []


def test_build_request_unknown_metric_flagged():
    catalog = _catalog_with_visible()
    item = CheckItem(
        check_item_id="CK-09", manual_item_no="HM-09", system_code="HIS", env="dr",
        table_name="his_orders", biz_ts_column="", metric="weird_metric",
        threshold_value="", threshold_source="", row_no=9,
    )
    request = catalog.build_request_from_check_item(item)
    violations = catalog.check_request(request)
    assert violations and violations[0].code == E_TOOL_UNKNOWN