# -*- coding: utf-8 -*-
"""三形态一致性测试（task 33）：同一份样例经三条路进入，产出逐字段相等。

锁住的契约（spec §2 / §7）：文件投递 / 只读 SQL（替身连接）/ 正式接口读
（MockTransport，写法参考 tests/test_http_adapters.py）三条 adapter 对同一批
核查项的同一批实测事实，必须产出 comparison_key 逐字段相等的 Measurement；
**仅 tool_name 允许因路径不同而不同**（该字段即为此而存在）。

==== 时变 / 路径相关字段的注入口径（测试注释要求写明）====
* measured_at：三条路径注入同一时刻 FIXED_MEASURED_AT（生产上各路径记各自实测时刻）；
* latency_ms：三条路径注入 0（零耗时替身口径；task 31 的正常路径另测实测耗时 > 0）；
* sql_text：三条路径共用同一份确定性只读 SQL 基准（由 generate_readonly_sql 产出并
  与基准值交叉校验）；生产缺省下文件/接口路径为空串（见 measurement.py 约定），
  一致性测试注入同一基准以保证 comparison_key 逐字段可比；
* evidence_lines：文件路径由 verify/operators 自然回指样例快照行（CK-01 → 第 3 行，
  CK-02 → 末行 851）；SQL 替身连接与接口替身端点按同一事实基准配置行号并经
  evidence_row_no / payload 注入对齐（生产上 SQL 聚合取数默认 @0，不回指具体行）。
* 替身数据源（SQL 替身连接、MockTransport 端点）只在测试层；产品适配层不依赖它们。
  真实院内端点本轮未实连（README 说明由主 Agent 在 task 15 统一处理）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

import httpx
import pytest

from drcheck.adapters.dialects import DIALECT_POSTGRESQL, DIALECT_SPECS, DialectAdapter
from drcheck.adapters.file_delivery import FileDeliveryAdapter
from drcheck.adapters.http_base import request_with_retry
from drcheck.adapters.sql_adapter import ReadOnlySqlAdapter, generate_readonly_sql
from drcheck.core.errors import DrcheckError
from drcheck.core.measurement import Measurement
from drcheck.ingest.checklist_reader import CheckItem, read_checklist
from drcheck.verify.evidence import EntityRef, parse_evidence

SAMPLES = Path(__file__).resolve().parent / "samples"
FIXED_MEASURED_AT = "2026-11-24 16:00:00"

# comparison_key 的字段名（与 core/measurement.py 的比对键逐项对应）
_COMPARISON_FIELDS = (
    "item_no",
    "check_item_id",
    "observed_value",
    "measured_at",
    "source",
    "evidence_lines",
    "sql_text",
    "latency_ms",
    "env",
)


# ---------------------------------------------------------------- 事实基准（与样例快照同一批实测事实）
@dataclass(frozen=True)
class FactBaseline:
    """一条核查项的实测事实基准：三条路径的替身数据源都按它配置。"""

    observed_value: str
    evidence_row_no: int
    sql_text: str  # 确定性只读 SQL 基准（pg 引用口径）


CONFORMANCE_FACTS: dict[str, FactBaseline] = {
    # CK-01：his_order_dtl.csv 第 3 行为最大时间戳（第 5 行 biz_ts 为空，算子跳过）
    "CK-01": FactBaseline(
        observed_value="2026-03-18 09:50:03",
        evidence_row_no=3,
        sql_text='SELECT MAX("biz_ts") FROM "his_order_dtl"',
    ),
    # CK-02：med_ins_settle_dtl.csv 共 850 行数据（行号 2..851），行数回指末行
    "CK-02": FactBaseline(
        observed_value="850",
        evidence_row_no=851,
        sql_text='SELECT COUNT(*) FROM "med_ins_settle_dtl"',
    ),
}


def diff_measurements(a: Measurement, b: Measurement) -> str:
    """逐字段比对两个 Measurement（口径：comparison_key，仅 tool_name 允许不同）。

    全等返回空串；否则返回**第一处不等字段**与两侧取值，便于定位是解析错、
    方言错还是接口语义错。
    """
    if a.comparison_key() == b.comparison_key():
        return ""
    for name in _COMPARISON_FIELDS:
        va, vb = getattr(a, name), getattr(b, name)
        if name == "evidence_lines":
            va, vb = list(va), list(vb)
        if va != vb:
            label_a = a.tool_name or "a"
            label_b = b.tool_name or "b"
            return f"不等字段 {name}：{label_a}={va!r} vs {label_b}={vb!r}"
    return "comparison_key 结构不一致（字段数或顺序已变化）"


# ---------------------------------------------------------------- 正式接口读（一致性测试层适配）
class HttpMeasurementAdapter:
    """正式接口读路径（测试层适配）：httpx 协议边界 + MockTransport 替身端点。

    产品侧的正式 HTTP 读适配（资产台账 / 接口监测，task 32）由
    tests/test_http_adapters.py 守门；本腿复用同一套 http_base 重试/错误语义，
    把替身端点响应装配成统一 Measurement。替身端点返回与快照样例同一批实测事实。
    """

    TOOL_NAME = "http_interface"

    def __init__(self, base_url: str, transport: httpx.BaseTransport) -> None:
        self._client = httpx.Client(base_url=base_url, transport=transport, timeout=5.0)

    def measure(self, item: CheckItem, *, sql_text: str = "", measured_at: str = "", latency_ms: int = 0) -> Measurement:
        outcome = request_with_retry(
            self._client,
            "GET",
            f"/api/v1/measurements/{item.check_item_id}",
            retry=1,
            backoff_base_s=0.0,
        )
        payload = outcome.payload
        if not isinstance(payload, dict) or "observed_value" not in payload:
            raise DrcheckError("E_HTTP_BAD_RESPONSE", f"接口响应结构不可识别：{item.check_item_id}")
        row_no = int(payload.get("evidence_row_no", 0))
        metric = (item.metric or "").strip().lower()
        column = (item.biz_ts_column or "").strip()
        evidence_column = column if metric in ("max_ts", "checksum") else "*"
        ref = EntityRef(item.system_code, item.env, item.table_name, evidence_column)
        return Measurement(
            item_no=item.manual_item_no,
            check_item_id=item.check_item_id,
            observed_value=str(payload["observed_value"]),
            measured_at=measured_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            source=f"{item.system_code}.{item.env}.{item.table_name}.{evidence_column}",
            evidence_lines=[ref.evidence(row_no)],
            sql_text=sql_text,
            latency_ms=int(latency_ms),
            tool_name=self.TOOL_NAME,
            env=item.env,
        )

    def close(self) -> None:
        self._client.close()


def _stub_endpoint(request: httpx.Request) -> httpx.Response:
    """替身端点（只在测试层）：按核查项编号返回事实基准。"""
    check_item_id = request.url.path.rsplit("/", 1)[-1]
    fact = CONFORMANCE_FACTS.get(check_item_id)
    if fact is None:
        return httpx.Response(404, json={"detail": "no such measurement"})
    return httpx.Response(
        200,
        json={"observed_value": fact.observed_value, "evidence_row_no": fact.evidence_row_no},
    )


# ---------------------------------------------------------------- 只读 SQL 替身连接（只在测试层）
class _ConformanceStubCursor:
    def __init__(self, conn: "ConformanceSqlStub") -> None:
        self.conn = conn
        self._sql = ""

    def execute(self, sql: str, params=None) -> None:
        self.conn.executed.append(sql)
        self._sql = sql

    def fetchall(self):
        sql = self._sql
        if "MAX(" in sql and "his_order_dtl" in sql:
            return [(CONFORMANCE_FACTS["CK-01"].observed_value,)]
        if "COUNT(*)" in sql and "med_ins_settle_dtl" in sql:
            return [(int(CONFORMANCE_FACTS["CK-02"].observed_value),)]
        raise AssertionError(f"替身连接未预期该 SQL：{sql}")

    def close(self) -> None:
        pass


class ConformanceSqlStub:
    """只读 SQL 替身连接（只在测试层）：对确定性查询返回与快照样例同一批实测事实。"""

    def __init__(self) -> None:
        self.executed: list[str] = []

    def server_version(self) -> str:
        return "PostgreSQL 14.9"

    def cursor(self) -> _ConformanceStubCursor:
        return _ConformanceStubCursor(self)

    def close(self) -> None:
        pass


# ---------------------------------------------------------------- 夹具与三条路径
@pytest.fixture(scope="module")
def conformance_items() -> list[CheckItem]:
    """真实样例清单里的同一批核查项（CK-01 / CK-02，按 check_item_id 排序）。"""
    checklist = read_checklist(SAMPLES / "checklist.csv")
    items = [item for item in checklist.items if item.check_item_id in CONFORMANCE_FACTS]
    assert {item.check_item_id for item in items} == set(CONFORMANCE_FACTS)
    return sorted(items, key=lambda it: it.check_item_id)


def _run_file_path(items: list[CheckItem]) -> list[Measurement]:
    adapter = FileDeliveryAdapter(SAMPLES / "snapshots")
    out: list[Measurement] = []
    for item in items:
        fact = CONFORMANCE_FACTS[item.check_item_id]
        out.append(adapter.measure(item, sql_text=fact.sql_text, measured_at=FIXED_MEASURED_AT, latency_ms=0))
    return out


def _run_sql_path(items: list[CheckItem], stub: ConformanceSqlStub) -> list[Measurement]:
    adapter = ReadOnlySqlAdapter(lambda env: stub)
    out: list[Measurement] = []
    for item in items:
        fact = CONFORMANCE_FACTS[item.check_item_id]
        out.append(
            adapter.measure(
                item,
                measured_at=FIXED_MEASURED_AT,
                latency_ms=0,
                evidence_row_no=fact.evidence_row_no,
            )
        )
    return out


def _run_http_path(items: list[CheckItem]) -> list[Measurement]:
    adapter = HttpMeasurementAdapter("http://measurements.test", httpx.MockTransport(_stub_endpoint))
    try:
        out: list[Measurement] = []
        for item in items:
            fact = CONFORMANCE_FACTS[item.check_item_id]
            out.append(adapter.measure(item, sql_text=fact.sql_text, measured_at=FIXED_MEASURED_AT, latency_ms=0))
        return out
    finally:
        adapter.close()


# ---------------------------------------------------------------- 一致性主断言
def test_three_paths_produce_identical_comparison_keys(conformance_items):
    m_file = _run_file_path(conformance_items)
    m_sql = _run_sql_path(conformance_items, ConformanceSqlStub())
    m_http = _run_http_path(conformance_items)

    assert [m.check_item_id for m in m_file] == ["CK-01", "CK-02"]
    for a, b, c in zip(m_file, m_sql, m_http):
        # comparison_key 全等（除 tool_name 外的全部字段）
        assert a.comparison_key() == b.comparison_key() == c.comparison_key()
        assert diff_measurements(a, b) == ""
        assert diff_measurements(a, c) == ""
        assert diff_measurements(b, c) == ""
        # 仅 tool_name 允许不同：三条路径各占一个名字
        assert len({a.tool_name, b.tool_name, c.tool_name}) == 3
        assert {a.tool_name, b.tool_name, c.tool_name} == {"file_delivery", "sql_readonly", "http_interface"}


def test_nine_fields_carry_the_same_fact(conformance_items):
    """逐字段核对九字段取值：三条路径都承载同一批实测事实。"""
    m_file = _run_file_path(conformance_items)
    m_sql = _run_sql_path(conformance_items, ConformanceSqlStub())
    m_http = _run_http_path(conformance_items)

    for item, a, b, c in zip(conformance_items, m_file, m_sql, m_http):
        fact = CONFORMANCE_FACTS[item.check_item_id]
        for m in (a, b, c):
            assert m.item_no == item.manual_item_no
            assert m.check_item_id == item.check_item_id
            assert m.observed_value == fact.observed_value
            assert m.measured_at == FIXED_MEASURED_AT  # 注入时刻口径
            assert m.latency_ms == 0  # 零耗时替身口径
            assert m.env == "dr"
            # sql_text：SQL 路径为生成值，文件/接口路径为注入基准——三者全等
            assert m.sql_text == fact.sql_text
            # 证据行格式 system.env.table.column@行号，可被产品解析器回指
            assert len(m.evidence_lines) == 1
            ref, row_no = parse_evidence(m.evidence_lines[0])
            assert row_no == fact.evidence_row_no
            assert (ref.system_code, ref.env, ref.table_name) == (item.system_code, item.env, item.table_name)
            assert m.source == f"{item.system_code}.{item.env}.{item.table_name}.{ref.column}"
        # 确定性 SQL 生成器与基准交叉校验（pg 引用口径）
        quote = DialectAdapter(DIALECT_SPECS[DIALECT_POSTGRESQL]).quote
        assert generate_readonly_sql(item, quote) == fact.sql_text


def test_sql_path_executes_the_deterministic_query(conformance_items):
    stub = ConformanceSqlStub()
    _run_sql_path(conformance_items, stub)
    # 取数顺序稳定：按 check_item_id 排序执行，SQL 与基准一致
    assert stub.executed == [CONFORMANCE_FACTS["CK-01"].sql_text, CONFORMANCE_FACTS["CK-02"].sql_text]


# ---------------------------------------------------------------- 篡改一侧：比对失败并打印第一处不等
def test_tampered_observed_value_fails_with_field_and_values(conformance_items):
    m_file = _run_file_path(conformance_items)
    m_sql = _run_sql_path(conformance_items, ConformanceSqlStub())

    tampered = replace(m_sql[0], observed_value="2026-01-01 00:00:00")
    assert tampered.comparison_key() != m_file[0].comparison_key()
    diff = diff_measurements(m_file[0], tampered)
    assert "observed_value" in diff  # 打印第一处不等字段
    assert "2026-03-18 09:50:03" in diff  # 左侧取值
    assert "2026-01-01 00:00:00" in diff  # 右侧取值
    assert "file_delivery" in diff and "sql_readonly" in diff  # 两侧路径可辨


def test_tampered_late_field_reports_first_unequal(conformance_items):
    """前序字段全等时，第一处不等字段应是最后被篡改的字段（逐字段扫描口径）。"""
    m_file = _run_file_path(conformance_items)
    m_http = _run_http_path(conformance_items)

    tampered = replace(m_http[1], latency_ms=5)
    diff = diff_measurements(m_file[1], tampered)
    assert diff.startswith("不等字段 latency_ms")
    assert "0" in diff and "5" in diff


def test_diff_of_equal_pair_is_empty(conformance_items):
    m_file = _run_file_path(conformance_items)
    m_sql = _run_sql_path(conformance_items, ConformanceSqlStub())
    assert diff_measurements(m_file[0], m_sql[0]) == ""


def test_evidence_line_format_is_strict(conformance_items):
    """证据行必须是 system.env.table.column@行号 形态（行号为整数）。"""
    pattern = re.compile(r"^[^.]+\.dr\.[^.]+\.[^.]+@\d+$")
    for measurement in _run_file_path(conformance_items) + _run_http_path(conformance_items):
        for line in measurement.evidence_lines:
            assert pattern.match(line), f"证据行格式不符：{line}"