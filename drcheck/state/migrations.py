# -*- coding: utf-8 -*-
"""state 层 schema 的显式迁移脚本。

版本管理约定（硬约束：禁止在导入本模块时自动改表结构）：

* 每次表结构变更都追加一个 ``(version, sql)`` 迁移项，version 单调递增；
* 当前版本记录在 SQLite 的 ``PRAGMA user_version`` 里，由 :func:`migrate`
  显式推进——只有调用方（``Store.__init__`` / ``Store.migrate``）主动执行时
  才会落 DDL，模块导入本身零副作用；
* 迁移 SQL 一律使用 ``CREATE TABLE/INDEX IF NOT EXISTS``，中途失败后
  重跑不会把已建好的对象再炸一遍；
* 迁移只加不改：已发布的迁移项不得回改，历史版本靠 user_version 识别。

v1：任务 id 11 的七张核心表（批次 / 手册条目 / 核查项 / 实测值 / 证据 /
    步骤账 / 写回回执）。
v2：任务 id 36/37/38 的支撑表（状态迁移规则表 + 迁移事件账、实体绑定
    人工指定落库表、幂等键登记表）。
"""

from __future__ import annotations

import sqlite3

# ---------------------------------------------------------------------------
# v1：核心七表
# ---------------------------------------------------------------------------
_V1_SQL = """
CREATE TABLE IF NOT EXISTS batches (
    batch_no    TEXT PRIMARY KEY,
    status      TEXT NOT NULL DEFAULT '未导入',
    owner       TEXT NOT NULL DEFAULT '',
    drill_date  TEXT NOT NULL DEFAULT '',
    notes       TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL DEFAULT '',
    updated_at  TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS manual_items (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_no         TEXT NOT NULL,
    item_no          TEXT NOT NULL,
    item_text        TEXT NOT NULL DEFAULT '',
    metric           TEXT NOT NULL DEFAULT '',
    threshold_source TEXT NOT NULL DEFAULT '',
    applicable       TEXT NOT NULL DEFAULT '',
    row_no           INTEGER NOT NULL DEFAULT 0,
    source           TEXT NOT NULL DEFAULT '',
    created_at       TEXT NOT NULL DEFAULT '',
    UNIQUE (batch_no, item_no)
);
CREATE INDEX IF NOT EXISTS idx_manual_items_batch ON manual_items (batch_no);

CREATE TABLE IF NOT EXISTS check_items (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_no         TEXT NOT NULL,
    check_item_id    TEXT NOT NULL,
    manual_item_no   TEXT NOT NULL DEFAULT '',
    system_code      TEXT NOT NULL DEFAULT '',
    env              TEXT NOT NULL DEFAULT '',
    table_name       TEXT NOT NULL DEFAULT '',
    biz_ts_column    TEXT NOT NULL DEFAULT '',
    metric           TEXT NOT NULL DEFAULT '',
    threshold_value  TEXT NOT NULL DEFAULT '',
    threshold_source TEXT NOT NULL DEFAULT '',
    row_no           INTEGER NOT NULL DEFAULT 0,
    verdict          TEXT NOT NULL DEFAULT '',
    issues           TEXT NOT NULL DEFAULT '',
    confirmed        INTEGER NOT NULL DEFAULT 0,
    confirmed_by     TEXT NOT NULL DEFAULT '',
    confirmed_at     TEXT NOT NULL DEFAULT '',
    created_at       TEXT NOT NULL DEFAULT '',
    updated_at       TEXT NOT NULL DEFAULT '',
    UNIQUE (batch_no, check_item_id)
);
CREATE INDEX IF NOT EXISTS idx_check_items_batch ON check_items (batch_no);

CREATE TABLE IF NOT EXISTS measurements (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_no       TEXT NOT NULL,
    check_item_id  TEXT NOT NULL,
    item_no        TEXT NOT NULL DEFAULT '',
    observed_value TEXT NOT NULL DEFAULT '',
    measured_at    TEXT NOT NULL DEFAULT '',
    source         TEXT NOT NULL DEFAULT '',
    sql_text       TEXT NOT NULL DEFAULT '',
    latency_ms     INTEGER NOT NULL DEFAULT 0,
    tool_name      TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_measurements_item ON measurements (batch_no, check_item_id);

CREATE TABLE IF NOT EXISTS evidence (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_no      TEXT NOT NULL,
    check_item_id TEXT NOT NULL,
    evidence_line TEXT NOT NULL,
    source_file   TEXT NOT NULL DEFAULT '',
    row_no        INTEGER NOT NULL DEFAULT 0,
    UNIQUE (batch_no, check_item_id, evidence_line)
);
CREATE INDEX IF NOT EXISTS idx_evidence_item ON evidence (batch_no, check_item_id);

CREATE TABLE IF NOT EXISTS step_ledger (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_no         TEXT NOT NULL,
    check_item_id    TEXT NOT NULL,
    seq              INTEGER NOT NULL DEFAULT 0,
    sql_text         TEXT NOT NULL DEFAULT '',
    params           TEXT NOT NULL DEFAULT '',
    result_first_row TEXT NOT NULL DEFAULT '',
    latency_ms       INTEGER NOT NULL DEFAULT 0,
    operator         TEXT NOT NULL DEFAULT '',
    evidence_line    TEXT NOT NULL DEFAULT '',
    at               TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_step_ledger_item ON step_ledger (batch_no, check_item_id, seq);

CREATE TABLE IF NOT EXISTS receipts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_no        TEXT NOT NULL,
    check_item_id   TEXT NOT NULL,
    idempotency_key TEXT NOT NULL DEFAULT '',
    ticket_id       TEXT NOT NULL DEFAULT '',
    status          TEXT NOT NULL DEFAULT 'done',
    http_status     INTEGER NOT NULL DEFAULT 0,
    detail          TEXT NOT NULL DEFAULT '',
    operator        TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_receipts_batch ON receipts (batch_no);
CREATE INDEX IF NOT EXISTS idx_receipts_key ON receipts (idempotency_key);
"""

# ---------------------------------------------------------------------------
# v2：状态机 / 幂等 / 实体绑定支撑表
# ---------------------------------------------------------------------------
_V2_SQL = """
CREATE TABLE IF NOT EXISTS state_transitions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    from_state  TEXT NOT NULL,
    to_state    TEXT NOT NULL,
    trigger     TEXT NOT NULL,
    actor       TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    UNIQUE (from_state, to_state, trigger)
);

CREATE TABLE IF NOT EXISTS batch_transitions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_no   TEXT NOT NULL,
    from_state TEXT NOT NULL DEFAULT '',
    to_state   TEXT NOT NULL,
    trigger    TEXT NOT NULL DEFAULT '',
    actor      TEXT NOT NULL DEFAULT '',
    result     TEXT NOT NULL DEFAULT 'ok',
    error_code TEXT NOT NULL DEFAULT '',
    at         TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_batch_transitions_batch ON batch_transitions (batch_no);

CREATE TABLE IF NOT EXISTS entity_bindings (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_no      TEXT NOT NULL,
    check_item_id TEXT NOT NULL,
    system_code   TEXT NOT NULL DEFAULT '',
    env           TEXT NOT NULL DEFAULT '',
    database_name TEXT NOT NULL DEFAULT '',
    schema_name   TEXT NOT NULL DEFAULT '',
    table_name    TEXT NOT NULL DEFAULT '',
    column_name   TEXT NOT NULL DEFAULT '',
    operator      TEXT NOT NULL DEFAULT '',
    designated_at TEXT NOT NULL DEFAULT '',
    note          TEXT NOT NULL DEFAULT '',
    UNIQUE (batch_no, check_item_id)
);
CREATE INDEX IF NOT EXISTS idx_entity_bindings_batch ON entity_bindings (batch_no);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key TEXT NOT NULL UNIQUE,
    batch_no        TEXT NOT NULL,
    check_item_id   TEXT NOT NULL,
    fingerprint     TEXT NOT NULL DEFAULT '',
    status          TEXT NOT NULL DEFAULT 'pending',
    receipt_id      INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL DEFAULT '',
    updated_at      TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_idempotency_keys_batch ON idempotency_keys (batch_no);
"""

#: 显式迁移表：``[(版本号, 迁移 SQL)]``，版本号即目标 user_version。
MIGRATIONS: list[tuple[int, str]] = [
    (1, _V1_SQL),
    (2, _V2_SQL),
]

#: 代码侧的当前 schema 版本（= 最后一个迁移项的版本号）。
SCHEMA_VERSION: int = MIGRATIONS[-1][0]


def read_version(conn: sqlite3.Connection) -> int:
    """读取库上记录的 user_version（不执行任何迁移）。"""
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def migrate(conn: sqlite3.Connection) -> int:
    """把库从当前 user_version 显式推进到 :data:`SCHEMA_VERSION`。

    只在本函数被调用时才落 DDL；导入本模块不会触发任何表结构变化。
    返回迁移后的版本号。
    """
    current = read_version(conn)
    if current >= SCHEMA_VERSION:
        return current
    for version, sql in MIGRATIONS:
        if version <= current:
            continue
        conn.executescript(sql)
        # PRAGMA user_version 只接受整数字面量，version 来自本模块常量，安全。
        conn.execute(f"PRAGMA user_version={int(version)}")
    return SCHEMA_VERSION