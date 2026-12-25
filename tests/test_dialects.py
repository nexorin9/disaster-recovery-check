# -*- coding: utf-8 -*-
"""方言差异隔离层守门（task 26）。

核心断言：三个方言替身跑同一份检查查询，归一后的输出结构逐字段相等；
方言识别失败报错而非静默用默认方言；时间取值统一为 naive 秒并显式标注精度损失；
各方言原生错误映射到同一组统一错误码。
"""

from __future__ import annotations

import pytest

from drcheck.adapters.dialects import (
    DIALECT_MYSQL,
    DIALECT_ODBC,
    DIALECT_POSTGRESQL,
    DialectAdapter,
    map_db_error,
    normalize_timestamp,
)
from drcheck.core.errors import DrcheckError

# 同一份事实，三种方言的原生取值形态
NOW_PG = "2026-03-18 09:50:03.123456+08"
NOW_MYSQL = "2026-03-18 09:50:03"
NOW_ODBC = "2026-03-18 09:50:03.000000000"
UNIFIED_TS = "2026-03-18 09:50:03"


class StubCursor:
    def __init__(self, conn: "StubConnection") -> None:
        self.conn = conn
        self._sql = ""

    def execute(self, sql: str) -> None:
        self.conn.executed.append(sql)
        self._sql = sql

    def fetchone(self):
        return (self.conn.respond(self._sql),)


class StubConnection:
    """DB-API 风格替身：按 SQL 形态回不同方言的原生取值。"""

    def __init__(self, marker: str, now_value: str) -> None:
        self.marker = marker
        self.now_value = now_value
        self.executed: list[str] = []

    def cursor(self) -> StubCursor:
        return StubCursor(self)

    def server_version(self) -> str:
        return self.marker

    def respond(self, sql: str):
        if "COUNT(*)" in sql:
            return 850
        if "MAX(" in sql:
            return self.now_value
        if "CURRENT_TIMESTAMP" in sql or "NOW()" in sql:
            return self.now_value
        # 标识符自检查询：回原列名（替身不模拟引用差异，结构一致即可）
        return "biz_ts"


PG_CONN = lambda: StubConnection("PostgreSQL 14.9", NOW_PG)  # noqa: E731
MYSQL_CONN = lambda: StubConnection("MySQL 8.0.35", NOW_MYSQL)  # noqa: E731
ODBC_CONN = lambda: StubConnection("Oracle 19c", NOW_ODBC)  # noqa: E731


def test_three_dialect_stubs_produce_identical_unified_structure():
    results = []
    for conn_factory in (PG_CONN, MYSQL_CONN, ODBC_CONN):
        adapter = DialectAdapter.connect_and_detect(conn_factory())
        results.append(adapter.selfcheck(conn_factory(), "his_order_dtl", "biz_ts"))

    # 结构逐字段相等（方言名与精度标注除外——它们本就应随方言而变）
    assert results[0].row_count == results[1].row_count == results[2].row_count == 850
    assert results[0].max_ts.value == results[1].max_ts.value == results[2].max_ts.value == UNIFIED_TS
    assert results[0].now.value == results[1].now.value == results[2].now.value == UNIFIED_TS
    assert results[0].identifier == results[1].identifier == results[2].identifier == "biz_ts"
    assert {r.dialect for r in results} == {DIALECT_POSTGRESQL, DIALECT_MYSQL, DIALECT_ODBC}


def test_precision_loss_is_explicitly_marked():
    pg = normalize_timestamp(NOW_PG)
    assert pg.value == UNIFIED_TS
    assert "已截断时区" in pg.precision_loss and "已截断亚秒精度" in pg.precision_loss
    mysql = normalize_timestamp(NOW_MYSQL)
    assert mysql.precision_loss == ""
    odbc = normalize_timestamp(NOW_ODBC)
    assert odbc.value == UNIFIED_TS
    assert odbc.precision_loss == "已截断亚秒精度"


def test_unparseable_timestamp_raises():
    with pytest.raises(DrcheckError) as exc_info:
        normalize_timestamp("不是时间")
    assert exc_info.value.code == "E_FILE_UNPARSABLE"


def test_dialect_detection_failure_is_explicit():
    class UnknownConn(StubConnection):
        def server_version(self) -> str:
            return "SomeUnknownDB 1.0"

    with pytest.raises(DrcheckError) as exc_info:
        DialectAdapter.connect_and_detect(UnknownConn("x", ""))
    assert exc_info.value.code == "E_DIALECT_UNKNOWN", "识别失败必须报错，不得静默用默认方言"


def test_pagination_and_quoting_per_dialect():
    pg = DialectAdapter.connect_and_detect(PG_CONN())
    mysql = DialectAdapter.connect_and_detect(MYSQL_CONN())
    odbc = DialectAdapter.connect_and_detect(ODBC_CONN())
    assert pg.paginate("SELECT * FROM t", 100, 0).endswith("LIMIT 100 OFFSET 0")
    assert mysql.paginate("SELECT * FROM t", 100, 20).endswith("LIMIT 20, 100")
    assert odbc.paginate("SELECT * FROM t", 100, 0).endswith("OFFSET 0 ROWS FETCH NEXT 100 ROWS ONLY")
    assert pg.quote("order") == '"order"'
    assert mysql.quote("order") == "`order`"
    assert pg.quote('we"ird') == '"we""ird"'


class _PgError(Exception):
    pgcode = "42501"


class _MySqlError(Exception):
    errno = 1146


def test_native_errors_map_to_unified_codes():
    assert map_db_error(_PgError("permission denied for schema dr")) == "E_DB_NO_PERMISSION"
    assert map_db_error(_MySqlError("Table 'dr.his_order_dtl' doesn't exist")) == "E_DB_TABLE_COLUMN_MISSING"
    assert map_db_error(RuntimeError("connection timeout")) == "E_DB_TIMEOUT"
    assert map_db_error(RuntimeError("Access denied for user")) == "E_DB_NO_PERMISSION"
    assert map_db_error(RuntimeError("syntax error at line 1")) == "E_DB_SYNTAX_ERROR"
