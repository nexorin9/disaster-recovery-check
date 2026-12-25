# -*- coding: utf-8 -*-
"""跨库只读 SQL 取数适配守门（task 31）。

核心断言：
* 正常路径 Measurement 九字段齐全 + env 区分 + 证据行格式 system.env.table.column@行号
  + sql_text 留痕 + latency_ms > 0；
* 六类失败路径各一例且错误码正确（连不上 / 无权限 / 字段改名 / 方言差异 /
  非 UTF-8 结果集 / 视图超时），原生异常经 dialects.map_db_error 统一映射；
* 批量接口按 check_item_id 排序取数，同批次结果可复现（两次运行逐项相等）；
* 模型写码路径固定串联：sql_guard 白名单（拦截即不打库）→ schema 预检 → 执行。

替身连接只在测试数据层；产品代码经注入的连接工厂接口访问，不依赖任何驱动。
"""

from __future__ import annotations

import hashlib
import re

import pytest

from drcheck.adapters.sql_adapter import (
    E_METRIC_UNKNOWN,
    ReadOnlySqlAdapter,
    TOOL_NAME,
    generate_readonly_sql,
)
from drcheck.adapters.dialects import DIALECT_SPECS, DIALECT_MYSQL, DialectAdapter
from drcheck.core.errors import DrcheckError
from drcheck.exec.step_ledger import StepLedger
from drcheck.ingest.checklist_reader import CheckItem


# ---------------------------------------------------------------- 替身连接
class StubCursor:
    """替身游标：按 SQL 特征路由应答（information_schema 元数据 / LIMIT 1 试跑 / 全量取数）。"""

    def __init__(self, conn: "StubConnection") -> None:
        self.conn = conn
        self._sql = ""
        self.description: list[tuple] | None = None
        self._rows: list[tuple] = []

    def execute(self, sql: str, params: tuple | None = None) -> None:
        self.conn.executed.append((sql, params))
        self._sql = sql
        if self.conn.error is not None:
            raise self.conn.error
        if "information_schema" in sql:
            table = str(params[0]).lower() if params else ""
            cols = self.conn.tables.get(table)
            self.description = [("column_name",), ("data_type",)]
            self._rows = [(c, t) for c, t in (cols or {}).items()]
        elif "LIMIT 1" in sql and not sql.startswith("SELECT 1"):
            # LIMIT 1 试跑（schema_probe 的 trial 查询）；exists 的 SELECT 1 ... LIMIT 1 走全量取数分支
            self.description = [(col,) for col in self.conn.trial_columns]
            self._rows = list(self.conn.trial_rows)
        else:
            self.description = [(f"col{i}",) for i in range(len(self.conn.result_rows[0]))] if self.conn.result_rows else [("v",)]
            self._rows = list(self.conn.result_rows)

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def close(self) -> None:
        pass


class StubConnection:
    """替身只读连接：可配置原生异常（六类失败路径）与按环境路由的应答数据。"""

    def __init__(
        self,
        result_rows: tuple[tuple, ...] = (("2026-03-18 09:50:03",),),
        error: BaseException | None = None,
        tables: dict[str, dict[str, str]] | None = None,
        trial_columns: tuple[str, ...] = ("biz_ts",),
        trial_rows: tuple[tuple, ...] = (("2026-11-24 10:00:00",),),
        marker: str = "PostgreSQL 14.9",
    ) -> None:
        self.result_rows = [tuple(row) for row in result_rows]
        self.error = error
        self.tables = tables or {}
        self.trial_columns = tuple(trial_columns)
        self.trial_rows = [tuple(row) for row in trial_rows]
        self.marker = marker
        self.executed: list[tuple[str, tuple | None]] = []

    def server_version(self) -> str:
        return self.marker

    def cursor(self) -> StubCursor:
        return StubCursor(self)

    def close(self) -> None:
        pass


class _PgError(Exception):
    """PG 风格原生异常：带 sqlstate（pgcode）。"""

    def __init__(self, message: str, pgcode: str) -> None:
        self.pgcode = pgcode
        super().__init__(message)


class _MySqlError(Exception):
    """MySQL 风格原生异常：带 errno。"""

    def __init__(self, message: str, errno: int) -> None:
        self.errno = errno
        super().__init__(message)


def _item(**overrides) -> CheckItem:
    base = dict(
        check_item_id="CK-01",
        manual_item_no="HM-01",
        system_code="HIS",
        env="dr",
        table_name="his_order_dtl",
        biz_ts_column="biz_ts",
        metric="max_ts",
        threshold_value="5",
        threshold_source="院内演练方案 2026 第一版 §3.2",
        row_no=2,
    )
    base.update(overrides)
    return CheckItem(**base)


# ---------------------------------------------------------------- 正常路径：九字段齐全
def test_happy_path_max_ts_measurement():
    conn = StubConnection(result_rows=(("2026-03-18 09:50:03.456789+08",),))
    adapter = ReadOnlySqlAdapter(lambda env: conn)
    m = adapter.measure(_item())
    # 九字段齐全且取值正确
    assert m.item_no == "HM-01"
    assert m.check_item_id == "CK-01"
    assert m.observed_value == "2026-03-18 09:50:03"  # 时间统一为 naive 秒（dialects 口径）
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", m.measured_at)
    assert m.source == "HIS.dr.his_order_dtl.biz_ts"
    assert m.evidence_lines == ["HIS.dr.his_order_dtl.biz_ts@0"]  # 聚合取数默认不回指具体行
    assert m.sql_text == 'SELECT MAX("biz_ts") FROM "his_order_dtl"'  # sql_text 留痕
    assert m.latency_ms > 0  # 实测耗时（不足 1ms 记 1ms）
    assert m.tool_name == TOOL_NAME
    assert m.env == "dr"
    # 确定性 SQL 与方言 quote 一致
    assert conn.executed[-1][0] == m.sql_text


def test_happy_path_row_count_and_exists():
    conn = StubConnection(result_rows=((850,),))
    adapter = ReadOnlySqlAdapter(lambda env: conn, latency_ms=2)
    m = adapter.measure(_item(metric="row_count"))
    assert m.observed_value == "850"
    assert m.sql_text == 'SELECT COUNT(*) FROM "his_order_dtl"'
    assert m.source == "HIS.dr.his_order_dtl.*"  # 行数针对整张表，列位记 *
    assert m.evidence_lines == ["HIS.dr.his_order_dtl.*@0"]

    empty_conn = StubConnection(result_rows=())
    adapter2 = ReadOnlySqlAdapter(lambda env: empty_conn, latency_ms=2)
    m2 = adapter2.measure(_item(metric="exists"))
    assert m2.observed_value == "空表"
    assert m2.sql_text == 'SELECT 1 FROM "his_order_dtl" LIMIT 1'

    hit_conn = StubConnection(result_rows=((1,),))
    adapter3 = ReadOnlySqlAdapter(lambda env: hit_conn, latency_ms=2)
    m3 = adapter3.measure(_item(metric="exists"))
    assert m3.observed_value == "存在"


def test_happy_path_checksum_same_digest_as_operator():
    values = ("2026-03-18 09:41:12", "2026-03-18 09:50:03")
    conn = StubConnection(result_rows=tuple((v,) for v in values))
    adapter = ReadOnlySqlAdapter(lambda env: conn, latency_ms=2)
    m = adapter.measure(_item(metric="checksum"))
    expected = hashlib.sha256("\n".join(values).encode("utf-8")).hexdigest()
    assert m.observed_value == expected  # 与 verify/operators.op_checksum 同口径


def test_mysql_identifier_quoting_via_dialect():
    conn = StubConnection(result_rows=(("2026-03-18 09:50:03",),), marker="MySQL 8.0.35")
    adapter = ReadOnlySqlAdapter(lambda env: conn, latency_ms=2)
    m = adapter.measure(_item())
    assert m.sql_text == "SELECT MAX(`biz_ts`) FROM `his_order_dtl`"  # 反引号引用走方言层


def test_generate_readonly_sql_is_deterministic():
    quote = DialectAdapter(DIALECT_SPECS["postgresql"]).quote
    item = _item()
    assert generate_readonly_sql(item, quote) == generate_readonly_sql(item, quote)


# ---------------------------------------------------------------- 六类失败路径：错误码逐一对照
def test_failure_unreachable():
    conn = StubConnection(error=_PgError("connection failed", pgcode="08001"))
    adapter = ReadOnlySqlAdapter(lambda env: conn)
    with pytest.raises(DrcheckError) as exc_info:
        adapter.measure(_item())
    assert exc_info.value.code == "E_DB_UNREACHABLE"


def test_failure_no_permission():
    conn = StubConnection(error=_PgError("permission denied for table his_order_dtl", pgcode="42501"))
    adapter = ReadOnlySqlAdapter(lambda env: conn)
    with pytest.raises(DrcheckError) as exc_info:
        adapter.measure(_item())
    assert exc_info.value.code == "E_DB_NO_PERMISSION"


def test_failure_column_renamed():
    conn = StubConnection(error=_PgError('column "biz_ts_v2" does not exist', pgcode="42703"))
    adapter = ReadOnlySqlAdapter(lambda env: conn)
    with pytest.raises(DrcheckError) as exc_info:
        adapter.measure(_item())
    assert exc_info.value.code == "E_DB_TABLE_COLUMN_MISSING"


def test_failure_dialect_syntax_error():
    conn = StubConnection(error=_MySqlError("You have an error in your SQL syntax", errno=1064))
    adapter = ReadOnlySqlAdapter(lambda env: conn)
    with pytest.raises(DrcheckError) as exc_info:
        adapter.measure(_item())
    assert exc_info.value.code == "E_DB_SYNTAX_ERROR"


def test_failure_non_utf8_result_set():
    # GBK 字节的取值：显式报 E_FILE_UNDECODABLE，不猜编码、不替换字符
    conn = StubConnection(result_rows=((b"\xca\xfd\xbe\xddata-not-utf8",),))
    adapter = ReadOnlySqlAdapter(lambda env: conn)
    with pytest.raises(DrcheckError) as exc_info:
        adapter.measure(_item())
    assert exc_info.value.code == "E_FILE_UNDECODABLE"


def test_failure_view_timeout():
    conn = StubConnection(error=_PgError("canceling statement due to statement timeout", pgcode="57014"))
    adapter = ReadOnlySqlAdapter(lambda env: conn)
    with pytest.raises(DrcheckError) as exc_info:
        adapter.measure(_item())
    assert exc_info.value.code == "E_DB_TIMEOUT"


def test_failure_missing_driver_style_text_mapping():
    # 无原生属性时按异常文本映射（dialects.map_db_error 的兜底路径）
    conn = StubConnection(error=RuntimeError("Access denied for user 'dr_ro'"))
    adapter = ReadOnlySqlAdapter(lambda env: conn)
    with pytest.raises(DrcheckError) as exc_info:
        adapter.measure(_item())
    assert exc_info.value.code == "E_DB_NO_PERMISSION"


# ---------------------------------------------------------------- 环境区分：不跨环境混用
def test_env_dr_and_prod_never_mixed():
    dr_conn = StubConnection(result_rows=(("2026-03-18 09:50:03",),))
    prod_conn = StubConnection(result_rows=(("2026-03-19 08:00:00",),))

    def conn_for_env(env: str):
        return {"dr": dr_conn, "prod": prod_conn}[env]

    adapter = ReadOnlySqlAdapter(conn_for_env, latency_ms=1)
    m_dr = adapter.measure(_item(env="dr"))
    m_prod = adapter.measure(_item(env="prod"))
    assert m_dr.env == "dr" and m_prod.env == "prod"
    assert m_dr.observed_value == "2026-03-18 09:50:03"
    assert m_prod.observed_value == "2026-03-19 08:00:00"
    assert m_dr.comparison_key() != m_prod.comparison_key()
    # 连接按 env 路由：各环境只打自己的连接
    assert dr_conn.executed and prod_conn.executed
    assert all("his_order_dtl" in sql for sql, _ in dr_conn.executed + prod_conn.executed)


# ---------------------------------------------------------------- 批量：排序稳定 + 可复现
def test_batch_sorted_by_check_item_id_and_reproducible():
    items = [
        _item(check_item_id="CK-03", manual_item_no="HM-03"),
        _item(check_item_id="CK-01", manual_item_no="HM-01"),
        _item(check_item_id="CK-02", manual_item_no="HM-02"),
    ]
    conn = StubConnection(result_rows=(("2026-03-18 09:50:03",),))
    adapter = ReadOnlySqlAdapter(lambda env: conn, measured_at="2026-11-24 16:00:00", latency_ms=0)
    first = adapter.measure_batch(items)
    second = adapter.measure_batch(items)
    assert [m.check_item_id for m in first] == ["CK-01", "CK-02", "CK-03"]
    assert first == second  # 同批次两次运行逐项相等（注入时刻/耗时口径）
    assert all(m.measured_at == "2026-11-24 16:00:00" for m in first)
    assert all(m.latency_ms == 0 for m in first)


# ---------------------------------------------------------------- 模型写码路径：guard_then_probe 固定串联
def test_model_sql_blocked_by_guard_before_db():
    conn = StubConnection(tables={"his_order_dtl": {"biz_ts": "timestamp"}})
    adapter = ReadOnlySqlAdapter(lambda env: conn)
    with pytest.raises(DrcheckError) as exc_info:
        adapter.measure(_item(), sql_text="DROP TABLE his_order_dtl")
    assert exc_info.value.code == "E_SQL_DDL"
    assert conn.executed == [], "白名单先行：拦截即不打库"


def test_model_sql_probe_failed_table_missing():
    conn = StubConnection(tables={})  # 元数据查无此表 → 预检不过
    adapter = ReadOnlySqlAdapter(lambda env: conn)
    with pytest.raises(DrcheckError) as exc_info:
        adapter.measure(_item(), sql_text="SELECT biz_ts FROM his_order_dtl")
    assert exc_info.value.code == "E_SCHEMA_TABLE_MISSING"
    assert "待补证据" in str(exc_info.value)  # 预检不过只指向待补证据，判定归 verdict 层


def test_model_sql_ready_path_executes_given_sql():
    conn = StubConnection(
        tables={"his_order_dtl": {"biz_ts": "timestamp"}},
        trial_columns=("biz_ts",),
        trial_rows=(("2026-11-24 10:00:00",),),
        result_rows=(("2026-03-18 09:50:03",),),
    )
    adapter = ReadOnlySqlAdapter(lambda env: conn, measured_at="2026-11-24 16:00:00", latency_ms=5)
    sql = 'SELECT MAX("biz_ts") FROM "his_order_dtl"'
    m = adapter.measure(_item(), sql_text=sql)
    assert m.sql_text == sql  # 模型写码路径同样留痕 SQL 原文
    assert m.observed_value == "2026-03-18 09:50:03"
    executed_sqls = [s for s, _ in conn.executed]
    # 固定串联顺序：元数据预检 → LIMIT 1 试跑 → 全量取数
    assert any("information_schema" in s for s in executed_sqls)
    assert any("LIMIT 1" in s for s in executed_sqls)
    assert executed_sqls[-1] == sql


# ---------------------------------------------------------------- 清单缺项与未登记指标
def test_max_ts_without_column_raises_field_missing():
    adapter = ReadOnlySqlAdapter(lambda env: StubConnection())
    with pytest.raises(DrcheckError) as exc_info:
        adapter.measure(_item(biz_ts_column=""))
    assert exc_info.value.code == "E_FIELD_MISSING"
    assert "biz_ts_column" in str(exc_info.value)


def test_unknown_metric_raises_explicit_code():
    adapter = ReadOnlySqlAdapter(lambda env: StubConnection())
    with pytest.raises(DrcheckError) as exc_info:
        adapter.measure(_item(metric="median"))
    assert exc_info.value.code == E_METRIC_UNKNOWN  # 新增字符串码（交主 Agent 登记）


# ---------------------------------------------------------------- 步骤账：SQL 留痕、凭据不入账
def test_ledger_records_sql_and_never_credentials():
    ledger = StepLedger(batch_no="B-01", env="dr")
    conn = StubConnection(result_rows=(("2026-03-18 09:50:03",),))
    adapter = ReadOnlySqlAdapter(lambda env: conn, ledger=ledger, latency_ms=3)
    adapter.measure(_item())
    step = ledger.steps[0]
    assert step.sql_text == 'SELECT MAX("biz_ts") FROM "his_order_dtl"'
    assert step.params["env"] == "dr"
    assert "dsn" not in step.params  # 适配层只见连接不见连接串，凭据无从入账
    text = ledger.to_jsonl_text()
    assert "password" not in text.lower()
    assert "://" not in text  # 步骤账中不出现任何连接串