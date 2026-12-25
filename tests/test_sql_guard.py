# -*- coding: utf-8 -*-
"""SQL 只读白名单测试（id 24）：拦截用例 ≥20 条全部命中且带错误码；
另 8 条合法 SELECT（含 CTE、子查询、UNION ALL 只读拼接、注释在语句尾）全部放行；
白名单函数表可配置且变更后行为随之改变。"""

from __future__ import annotations

import pytest

from drcheck.exec.sql_guard import (
    DEFAULT_ALLOWED_FUNCTIONS,
    E_COMMENT_BYPASS,
    E_DANGEROUS_FUNC,
    E_DDL,
    E_EMPTY_STATEMENT,
    E_INJECTION_CONSTRUCT,
    E_MULTI_STATEMENT,
    E_NOT_READONLY,
    E_UNAUTHORIZED_FUNC,
    E_WRITE_OP,
    SqlGuardConfig,
    extract_sql_refs,
    inspect_sql,
)

# ---- 拦截用例：(SQL, 期望命中的错误码)，共 30 条（≥20） ----
BLOCKED_CASES: list[tuple[str, str]] = [
    # 多语句
    ("SELECT 1; DROP TABLE t", E_MULTI_STATEMENT),
    ("SELECT * FROM t; SELECT * FROM u", E_MULTI_STATEMENT),
    ("SELECT * FROM t UNION SELECT * FROM u; DELETE FROM t", E_MULTI_STATEMENT),
    # 写操作 DML
    ("INSERT INTO t VALUES (1)", E_WRITE_OP),
    ("UPDATE t SET a = 1", E_WRITE_OP),
    ("DELETE FROM t", E_WRITE_OP),
    ("MERGE INTO t USING s ON (t.id = s.id) WHEN MATCHED THEN DELETE", E_WRITE_OP),
    ("SET autocommit = 0", E_WRITE_OP),
    ("GRANT SELECT ON t TO u", E_WRITE_OP),
    ("REVOKE SELECT ON t FROM u", E_WRITE_OP),
    # DDL
    ("CREATE TABLE t (a INT)", E_DDL),
    ("DROP TABLE t", E_DDL),
    ("ALTER TABLE t ADD COLUMN b INT", E_DDL),
    ("TRUNCATE TABLE t", E_DDL),
    # 注释绕过：藏写操作 / 拆写关键字
    ("DR/**/OP TABLE t", E_COMMENT_BYPASS),
    ("INS/**/ERT INTO t VALUES (1)", E_COMMENT_BYPASS),
    ("SELECT 1 -- ; DROP TABLE t", E_COMMENT_BYPASS),
    ("SELECT * /* DELETE FROM t */ FROM his_orders", E_COMMENT_BYPASS),
    # 注入构造
    ("EXEC sp_who", E_INJECTION_CONSTRUCT),
    ("CALL drain_procedure()", E_INJECTION_CONSTRUCT),
    ("SELECT 1 INTO OUTFILE '/tmp/dump'", E_INJECTION_CONSTRUCT),
    ("SELECT sp_executesql(N'DROP TABLE t')", E_INJECTION_CONSTRUCT),
    ("SELECT 1 UNION SELECT pg_sleep(5)", E_INJECTION_CONSTRUCT),
    # 危险 / 延迟函数
    ("SELECT pg_sleep(10)", E_DANGEROUS_FUNC),
    ("SELECT benchmark(1000000, md5('x'))", E_DANGEROUS_FUNC),
    ("SELECT xp_cmdshell('dir')", E_DANGEROUS_FUNC),
    ("SELECT load_file('/etc/passwd')", E_DANGEROUS_FUNC),
    ("SELECT dbms_lock.sleep(10)", E_DANGEROUS_FUNC),
    # 白名单外函数 / 非只读语句头 / 空语句
    ("SELECT my_custom_func(x) FROM t", E_UNAUTHORIZED_FUNC),
    ("EXPLAIN SELECT 1", E_NOT_READONLY),
    ("", E_EMPTY_STATEMENT),
]

# ---- 合法用例：8 条全部放行 ----
LEGAL_CASES: list[str] = [
    "SELECT * FROM his_patients",
    "WITH latest AS (SELECT MAX(biz_ts) AS m FROM his_orders) SELECT m FROM latest",
    "SELECT count(*) FROM t WHERE ts > '2026-01-01'",
    "SELECT a FROM t1 UNION ALL SELECT a FROM t2",
    "SELECT to_char(ts, 'YYYY-MM-DD') AS d FROM t -- 末尾注释",
    "SELECT * FROM t WHERE EXISTS (SELECT 1 FROM u WHERE u.id = t.id)",
    "SELECT max(biz_ts), min(biz_ts) FROM dr.schema_orders",
    "SELECT coalesce(a, 0) AS v FROM t /* 行内 */ WHERE b = 1",
]


def test_blocked_case_count_at_least_20():
    assert len(BLOCKED_CASES) >= 20


@pytest.mark.parametrize(("sql", "expected_code"), BLOCKED_CASES, ids=[f"block-{i}" for i in range(len(BLOCKED_CASES))])
def test_blocked(sql, expected_code):
    result = inspect_sql(sql)
    assert result.allowed is False, f"应拦截却放行：{sql!r}"
    assert expected_code in result.codes, f"{sql!r} 期望错误码 {expected_code}，实际 {result.codes}"
    # 拦截信息结构化：每条违规都带片段与建议改写方向
    for violation in result.violations:
        assert violation.suggestion, f"违规 {violation.code} 缺建议改写方向"


@pytest.mark.parametrize("sql", LEGAL_CASES, ids=[f"legal-{i}" for i in range(len(LEGAL_CASES))])
def test_legal(sql):
    result = inspect_sql(sql)
    assert result.allowed is True, f"合法 SQL 被误拦：{sql!r} → {result.codes}"


def test_cte_with_write_is_blocked():
    """CTE 须确认最终语句为 SELECT：WITH 体内藏写操作同样拦截。"""
    result = inspect_sql("WITH x AS (SELECT 1) INSERT INTO t SELECT * FROM x")
    assert result.allowed is False
    assert E_WRITE_OP in result.codes


def test_allowed_functions_configurable():
    """白名单函数表可配置：表外函数拦截；加入白名单后放行。"""
    sql = "SELECT my_custom_func(x) FROM t"
    assert inspect_sql(sql).allowed is False

    cfg = SqlGuardConfig(allowed_functions=DEFAULT_ALLOWED_FUNCTIONS | {"my_custom_func"})
    assert inspect_sql(sql, cfg).allowed is True


def test_function_table_change_changes_behavior():
    """函数表变更行为随之改变：移出 to_char 后，原本合法的 SQL 被拦。"""
    sql = "SELECT to_char(ts, 'YYYY-MM-DD') AS d FROM t"
    assert inspect_sql(sql).allowed is True

    cfg = SqlGuardConfig(allowed_functions=DEFAULT_ALLOWED_FUNCTIONS - {"to_char"})
    result = inspect_sql(sql, cfg)
    assert result.allowed is False
    assert E_UNAUTHORIZED_FUNC in result.codes


def test_dangerous_function_beats_whitelist():
    """危险函数黑名单优先：即使误加入白名单也拦截。"""
    cfg = SqlGuardConfig(allowed_functions=DEFAULT_ALLOWED_FUNCTIONS | {"pg_sleep"})
    result = inspect_sql("SELECT pg_sleep(10)", cfg)
    assert result.allowed is False
    assert E_DANGEROUS_FUNC in result.codes


def test_violations_carry_snippet_and_suggestion():
    result = inspect_sql("SELECT 1; DROP TABLE t")
    multi = [v for v in result.violations if v.code == E_MULTI_STATEMENT]
    assert multi and multi[0].snippet
    ddl = [v for v in result.violations if v.code == E_DDL]
    assert ddl and "DROP" in ddl[0].snippet.upper()


# ---- SQL 表列引用提取（供输出契约交叉校验） ----

def test_extract_refs_basic():
    refs = extract_sql_refs("SELECT cnt FROM his_orders")
    assert "his_orders" in [t.lower() for t in refs.tables]
    assert "cnt" in [c.lower() for c in refs.columns]


def test_extract_refs_cte():
    refs = extract_sql_refs(
        "WITH latest AS (SELECT max_ts FROM his_orders) SELECT latest.max_ts FROM latest"
    )
    assert "latest" in [c.lower() for c in refs.cte_names]
    assert "his_orders" in [t.lower() for t in refs.tables]
    assert "max_ts" in [c.lower() for c in refs.columns]
    # CTE 别名不算列引用
    assert "latest" not in [c.lower() for c in refs.columns]


def test_extract_refs_excludes_functions_and_aliases():
    refs = extract_sql_refs("SELECT count(*) AS cnt, coalesce(biz_ts, 0) FROM his_orders")
    cols = {c.lower() for c in refs.columns}
    assert "cnt" not in cols  # 别名
    assert "count" not in cols  # 函数名
    assert "coalesce" not in cols
    assert "biz_ts" in cols
