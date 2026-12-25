# -*- coding: utf-8 -*-
"""schema 预检测试（id 25）：五类失败各一例 + 合法路径一例 + 缓存命中一例
（替身连接计数断言同表列只探一次）+ guard_then_probe 串联顺序断言。

替身连接只在测试层；产品代码经注入的连接工厂接口访问，不依赖任何驱动。
"""

from __future__ import annotations

import pytest

from drcheck.exec.schema_probe import (
    E_COLUMN_MISSING,
    E_NO_PERMISSION,
    E_TABLE_MISSING,
    E_TYPE_MISMATCH,
    E_VIEW_TIMEOUT,
    ProbeRequest,
    SchemaProber,
    guard_then_probe,
)
from drcheck.verify.verdict import VERDICT_MISSING


class StubCursor:
    """替身游标：固定行集与列描述。"""

    def __init__(self, rows, columns):
        self._rows = [tuple(row) for row in rows]
        self.description = [(col,) for col in columns]

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class StubConnection:
    """替身只读连接：按 SQL 特征路由应答，并计数查询次数。"""

    def __init__(
        self,
        tables=None,
        meta_error=None,
        trial_error=None,
        trial_columns=("biz_ts",),
        trial_rows=(),
    ):
        self.tables = tables or {}
        self.meta_error = meta_error
        self.trial_error = trial_error
        self.trial_columns = tuple(trial_columns)
        self.trial_rows = [dict(row) for row in trial_rows]
        self.calls: list[tuple[str, tuple | None]] = []

    @property
    def metadata_call_count(self) -> int:
        return sum(1 for sql, _ in self.calls if "information_schema" in sql)

    @property
    def trial_call_count(self) -> int:
        return sum(1 for sql, _ in self.calls if "LIMIT 1" in sql)

    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        if "information_schema" in sql:
            if self.meta_error is not None:
                raise self.meta_error
            table = str(params[0]).lower() if params else ""
            cols = self.tables.get(table)
            if cols is None:
                return StubCursor([], ["column_name", "data_type"])
            return StubCursor([(c, t) for c, t in cols.items()], ["column_name", "data_type"])
        if self.trial_error is not None:
            raise self.trial_error
        rows = [tuple(row.get(col) for col in self.trial_columns) for row in self.trial_rows]
        return StubCursor(rows, list(self.trial_columns))


def _request(**overrides) -> ProbeRequest:
    base = dict(env="dr", table="his_orders", columns=("biz_ts",), expected_metric="biz_ts")
    base.update(overrides)
    return ProbeRequest(**base)


# ---- 五类失败各一例：预检不过一律指向「待补证据」，绝不判达标 ----

def test_table_missing():
    conn = StubConnection(tables={})
    result = SchemaProber(lambda: conn).probe(_request())
    assert result.ok is False
    assert result.code == E_TABLE_MISSING
    assert result.verdict_hint == VERDICT_MISSING  # 判定装配归 verdict 层，此处只给指向


def test_column_missing():
    conn = StubConnection(tables={"his_orders": {"biz_ts": "timestamp"}})
    result = SchemaProber(lambda: conn).probe(_request(columns=("biz_ts", "wrong_col")))
    assert result.ok is False
    assert result.code == E_COLUMN_MISSING
    assert "wrong_col" in result.message
    assert result.verdict_hint == VERDICT_MISSING


def test_type_mismatch():
    conn = StubConnection(
        tables={"his_orders": {"biz_ts": "integer"}},
        trial_columns=("biz_ts",),
        trial_rows=[{"biz_ts": 1}],
    )
    result = SchemaProber(lambda: conn).probe(_request(expected_type="timestamp"))
    assert result.ok is False
    assert result.code == E_TYPE_MISMATCH
    assert result.verdict_hint == VERDICT_MISSING


def test_view_timeout():
    conn = StubConnection(
        tables={"his_orders": {"biz_ts": "timestamp"}},
        trial_error=TimeoutError("LIMIT 1 试跑查询 timeout"),
    )
    result = SchemaProber(lambda: conn).probe(_request())
    assert result.ok is False
    assert result.code == E_VIEW_TIMEOUT
    assert result.verdict_hint == VERDICT_MISSING


def test_no_permission():
    conn = StubConnection(meta_error=PermissionError("permission denied for table his_orders"))
    result = SchemaProber(lambda: conn).probe(_request())
    assert result.ok is False
    assert result.code == E_NO_PERMISSION
    assert result.verdict_hint == VERDICT_MISSING


# ---- 合法路径一例 ----

def test_ok_path():
    conn = StubConnection(
        tables={"his_orders": {"biz_ts": "timestamp without time zone"}},
        trial_columns=("biz_ts",),
        trial_rows=[{"biz_ts": "2026-11-24 10:00:00"}],
    )
    result = SchemaProber(lambda: conn).probe(_request(expected_type="timestamp"))
    assert result.ok is True
    assert result.code == ""
    assert result.column_types["biz_ts"] == "timestamp without time zone"
    assert result.trial_columns == ["biz_ts"]
    assert result.first_row == {"biz_ts": "2026-11-24 10:00:00"}
    assert result.cached is False
    assert result.verdict_hint == ""  # 预检通过不预设结论，判定归 verdict 层


def test_expected_metric_mismatch():
    """LIMIT 1 返回列与 expected_metric 不匹配 → 类型不符类错误码。"""
    conn = StubConnection(
        tables={"his_orders": {"biz_ts": "timestamp", "amount": "numeric"}},
        trial_columns=("amount",),
        trial_rows=[{"amount": 1}],
    )
    result = SchemaProber(lambda: conn).probe(_request(columns=("amount",), expected_metric="biz_ts"))
    assert result.ok is False
    assert result.code == E_TYPE_MISMATCH


# ---- 缓存命中一例：同表列只探一次 ----

def test_cache_hit_same_table_column_probed_once():
    conn = StubConnection(
        tables={"his_orders": {"biz_ts": "timestamp"}},
        trial_columns=("biz_ts",),
        trial_rows=[{"biz_ts": "x"}],
    )
    prober = SchemaProber(lambda: conn)
    first = prober.probe(_request())
    second = prober.probe(_request())
    assert first.ok and second.ok
    assert first.cached is False
    assert second.cached is True
    assert conn.metadata_call_count == 1  # 同一表列只探一次
    assert conn.trial_call_count == 1


def test_cache_key_includes_env_no_cross_db_reuse():
    conn = StubConnection(
        tables={"his_orders": {"biz_ts": "timestamp"}},
        trial_columns=("biz_ts",),
        trial_rows=[{"biz_ts": "x"}],
    )
    prober = SchemaProber(lambda: conn)
    prober.probe(_request(env="dr"))
    prober.probe(_request(env="standby"))  # 环境不同 → 不复用缓存
    assert conn.metadata_call_count == 2


# ---- guard_then_probe：串联顺序固定（白名单先行，拦截即不打库） ----

def test_guard_then_probe_blocked_before_db():
    conn = StubConnection(tables={"his_orders": {"biz_ts": "timestamp"}})
    orch = guard_then_probe("INSERT INTO his_orders VALUES (1)", _request(), lambda: conn)
    assert orch.stage == "blocked_by_guard"
    assert orch.probe is None
    assert conn.calls == []  # 便宜、无副作用的白名单先行：未打库


def test_guard_then_probe_ready():
    conn = StubConnection(
        tables={"his_orders": {"biz_ts": "timestamp"}},
        trial_columns=("biz_ts",),
        trial_rows=[{"biz_ts": "x"}],
    )
    sql = "SELECT biz_ts FROM his_orders"
    orch = guard_then_probe(sql, _request(), lambda: conn)
    assert orch.stage == "ready"
    assert orch.guard.allowed is True
    assert orch.probe is not None and orch.probe.ok is True
    assert orch.full_fetch_sql == sql  # 全量取数 SQL 交只读连接池（后续任务）执行


def test_guard_then_probe_probe_failed():
    conn = StubConnection(tables={})
    orch = guard_then_probe("SELECT biz_ts FROM his_orders", _request(table="ghost_table"), lambda: conn)
    assert orch.stage == "probe_failed"
    assert orch.probe is not None
    assert orch.probe.code == E_TABLE_MISSING
