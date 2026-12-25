# -*- coding: utf-8 -*-
"""SQL 只读白名单解析器（M2 安全底座）。

模型产出的 SQL 在打到院内库之前必须先过这里：只允许 SELECT / WITH…SELECT 与
白名单只读函数；多语句、写操作、DDL、注释绕过（``--`` 与 ``/* */`` 藏写操作或
拆分关键字）、UNION 拼接式注入、延迟/危险函数（pg_sleep 等）全部拦截。

解析方式（硬约束）：以 sqlparse 分词 + 自写关键字与语句边界判定，**不依赖正则
匹配整串**；CTE（WITH）须确认最终语句为 SELECT。拦截信息结构化返回：错误码 +
命中片段 + 建议改写方向，便于回喂模型重写。

白名单函数表可配置（``SqlGuardConfig.allowed_functions``），表外函数一律拦截，
函数表变更行为随之改变。

错误码为新增字符串码（未登记进 core/errors.py，清单交主 Agent 统一登记）：
E_SQL_MULTI_STATEMENT / E_SQL_WRITE_OP / E_SQL_DDL / E_SQL_COMMENT_BYPASS /
E_SQL_INJECTION_CONSTRUCT / E_SQL_DANGEROUS_FUNC / E_SQL_UNAUTHORIZED_FUNC /
E_SQL_NOT_READONLY / E_SQL_EMPTY_STATEMENT。
"""

from __future__ import annotations

from dataclasses import dataclass, field

import sqlparse
from sqlparse import tokens as T

# ---- 新增错误码（字符串码，交主 Agent 登记进 ERROR_CODES） ----
E_MULTI_STATEMENT = "E_SQL_MULTI_STATEMENT"
E_WRITE_OP = "E_SQL_WRITE_OP"
E_DDL = "E_SQL_DDL"
E_COMMENT_BYPASS = "E_SQL_COMMENT_BYPASS"
E_INJECTION_CONSTRUCT = "E_SQL_INJECTION_CONSTRUCT"
E_DANGEROUS_FUNC = "E_SQL_DANGEROUS_FUNC"
E_UNAUTHORIZED_FUNC = "E_SQL_UNAUTHORIZED_FUNC"
E_NOT_READONLY = "E_SQL_NOT_READONLY"
E_EMPTY_STATEMENT = "E_SQL_EMPTY_STATEMENT"

# 写操作 / 权限与状态变更类关键字（出现在语句首即拦截；GRANT/REVOKE 属 DCL）
WRITE_KEYWORDS = frozenset(
    {
        "INSERT", "UPDATE", "DELETE", "MERGE", "REPLACE",
        "GRANT", "REVOKE", "SET", "COPY", "LOAD",
        "VACUUM", "ANALYZE", "REINDEX", "LOCK", "UNLOCK",
        "SAVEPOINT", "COMMIT", "ROLLBACK", "BEGIN", "START",
    }
)

# DDL 类关键字（任意深度出现即拦截；字符串字面量内的同名词不会被误伤，
# 因为 sqlparse 将其归为 Literal.String 而非 Keyword）
DDL_KEYWORDS = frozenset({"CREATE", "ALTER", "DROP", "TRUNCATE"})

# 注入构造关键字：语句级存储过程调用入口
INJECTION_KEYWORDS = frozenset({"EXEC", "EXECUTE", "CALL"})

# 注入构造函数
INJECTION_FUNCTIONS = frozenset({"sp_executesql"})

# 延迟 / 危险函数黑名单（优先于白名单判定）
DANGEROUS_FUNCTIONS = frozenset(
    {"pg_sleep", "sleep", "benchmark", "load_file", "lo_import", "lo_export", "xp_cmdshell", "dbms_lock.sleep"}
)

# 默认只读函数白名单：表外函数一律拦截；可通过 SqlGuardConfig 配置
DEFAULT_ALLOWED_FUNCTIONS = frozenset(
    {
        "max", "min", "count", "sum", "avg", "coalesce", "nvl", "isnull", "nullif",
        "to_char", "to_date", "length", "upper", "lower", "trim", "ltrim", "rtrim",
        "abs", "round", "floor", "ceil", "greatest", "least",
        "substr", "substring", "replace", "concat", "left", "right", "lpad", "rpad",
        "cast", "extract", "now", "current_date", "current_timestamp", "date_trunc",
        "row_number", "rank", "dense_rank", "lag", "lead", "md5",
    }
)

# sqlparse 中按关键字类型处理的 ttype（用于危险词扫描）
_KEYWORD_TTYPES = (T.Keyword, T.Keyword.DML, T.Keyword.DDL, T.Keyword.CTE, T.Keyword.DCL)

SUGGESTIONS = {
    E_MULTI_STATEMENT: "只允许单条只读语句：删除分号拼接的多余语句后重写为一条 SELECT。",
    E_WRITE_OP: "禁止写操作与状态变更（INSERT/UPDATE/DELETE/MERGE/GRANT/SET 等）：改写为 SELECT 只读查询。",
    E_DDL: "禁止 DDL（CREATE/ALTER/DROP/TRUNCATE）：不得改动表结构，改写为 SELECT。",
    E_COMMENT_BYPASS: "注释不得用于隐藏写操作或拆分关键字：移除注释后以纯 SELECT 语句重写。",
    E_INJECTION_CONSTRUCT: "禁止注入构造（INTO OUTFILE / EXEC / CALL / sp_executesql / UNION 拼接危险载荷）：改写为无副作用的只读 SELECT。",
    E_DANGEROUS_FUNC: "禁止延迟/危险函数（pg_sleep、benchmark、load_file 等）：删除该函数调用。",
    E_UNAUTHORIZED_FUNC: "函数不在只读白名单内：仅使用白名单函数（max/min/count/sum/coalesce/to_char 等），或去掉该调用。",
    E_NOT_READONLY: "语句必须以 SELECT 开头（或 WITH…SELECT）：改写为只读查询。",
    E_EMPTY_STATEMENT: "SQL 为空：请给出完整的只读 SELECT 语句。",
}


@dataclass(frozen=True)
class GuardViolation:
    """一条拦截信息：错误码 + 命中片段 + 建议改写方向。"""

    code: str
    snippet: str
    suggestion: str


@dataclass
class GuardResult:
    """白名单检查结论。allowed=False 时 violations 非空，可回喂模型重写。"""

    allowed: bool
    sql: str
    violations: list[GuardViolation] = field(default_factory=list)

    @property
    def codes(self) -> list[str]:
        return [v.code for v in self.violations]


@dataclass
class SqlGuardConfig:
    """白名单配置。函数表可配置，变更行为随之改变。"""

    allowed_functions: frozenset[str] = DEFAULT_ALLOWED_FUNCTIONS
    dangerous_functions: frozenset[str] = DANGEROUS_FUNCTIONS


@dataclass
class SqlRefs:
    """从 SQL 文本中提取的表列引用（供输出契约做字段与值的交叉校验）。"""

    tables: list[str] = field(default_factory=list)   # 物理表引用（含 schema.table），不含 CTE 名
    cte_names: list[str] = field(default_factory=list)  # WITH 定义的 CTE 别名
    columns: list[str] = field(default_factory=list)  # 列引用（裸列名；排除别名/函数名/限定词）


def _ascii_words(text: str) -> set[str]:
    """把文本拆成 ASCII 词（大写）。不用正则匹配整串，只做词法切分。"""
    words: set[str] = set()
    buf: list[str] = []
    for ch in text:
        if ch.isascii() and (ch.isalnum() or ch == "_"):
            buf.append(ch)
        else:
            if buf:
                words.add("".join(buf).upper())
                buf = []
    if buf:
        words.add("".join(buf).upper())
    return words


def _significant(tokens) -> list:
    return [t for t in tokens if not t.is_whitespace]


def _has_content(stmt) -> bool:
    """语句是否含实质内容（排除纯空白/分号/注释）。"""
    for tok in stmt.flatten():
        if tok.is_whitespace:
            continue
        if tok.ttype is T.Punctuation and tok.value == ";":
            continue
        if tok.ttype in T.Comment:
            continue
        return True
    return False


def _strip_comments_verbatim(sql: str) -> str:
    """逐字移除注释 token（不补空格），用于识别被注释拆写的关键字。

    例：``INS/**/ERT INTO t`` → ``INSERT INTO t``；``DR/**/OP`` → ``DROP``。
    行尾的良性注释移除后不影响语句结构。
    """
    parts: list[str] = []
    for stmt in sqlparse.parse(sql):
        for tok in stmt.flatten():
            if tok.ttype in T.Comment:
                continue
            parts.append(tok.value)
    return "".join(parts)


def _comment_texts(stmt) -> list[str]:
    return [tok.value for tok in stmt.flatten() if tok.ttype in T.Comment]


def _dangerous_keywords(tokens) -> set[str]:
    """收集 token 流中作为关键字出现的危险词（字符串字面量不会误伤）。"""
    found: set[str] = set()
    dangerous = WRITE_KEYWORDS | DDL_KEYWORDS | INJECTION_KEYWORDS
    for tok in tokens:
        if tok.is_whitespace or tok.ttype in T.Comment:
            continue
        if tok.ttype in _KEYWORD_TTYPES:
            for word in _ascii_words(tok.value):
                if word in dangerous:
                    found.add(word)
    return found


def _function_names(tokens) -> set[str]:
    """收集函数调用名（小写、含点号限定）。Name/可调用关键字后紧跟 '(' 即函数。"""
    names: set[str] = set()
    sig = _significant(tokens)
    pending: list[str] = []
    for idx, tok in enumerate(sig):
        if tok.ttype is T.Name or (tok.ttype in _KEYWORD_TTYPES and tok.value.upper() in {"CAST", "EXTRACT"}):
            pending.append(tok.value)
            continue
        if tok.ttype is T.Punctuation and tok.value == ".":
            pending.append(".")
            continue
        if tok.ttype is T.Punctuation and tok.value == "(" and pending:
            names.add("".join(pending).lower())
            pending = []
            continue
        pending = []
    return names


def _is_dangerous_function(name_lower: str, cfg: SqlGuardConfig) -> bool:
    if name_lower in cfg.dangerous_functions:
        return True
    last = name_lower.rsplit(".", 1)[-1]
    return last in {"pg_sleep", "sleep", "benchmark", "load_file", "lo_import", "lo_export", "xp_cmdshell"}


def _check_functions(sig_tokens, cfg: SqlGuardConfig, violations: list[GuardViolation]) -> None:
    """白名单函数判定：危险函数 > 注入函数 > 表白名单函数。"""
    pending: list[str] = []
    for tok in sig_tokens:
        if tok.ttype is T.Name or (tok.ttype in _KEYWORD_TTYPES and tok.value.upper() in {"CAST", "EXTRACT"}):
            pending.append(tok.value)
            continue
        if tok.ttype is T.Punctuation and tok.value == ".":
            pending.append(".")
            continue
        if tok.ttype is T.Punctuation and tok.value == "(" and pending:
            full = "".join(pending).lower()
            last = full.rsplit(".", 1)[-1]
            if _is_dangerous_function(full, cfg):
                violations.append(GuardViolation(E_DANGEROUS_FUNC, f"{full}(...)", SUGGESTIONS[E_DANGEROUS_FUNC]))
            elif last in INJECTION_FUNCTIONS or full in INJECTION_FUNCTIONS:
                violations.append(GuardViolation(E_INJECTION_CONSTRUCT, f"{full}(...)", SUGGESTIONS[E_INJECTION_CONSTRUCT]))
            elif last not in cfg.allowed_functions:
                violations.append(GuardViolation(E_UNAUTHORIZED_FUNC, f"{full}(...)", SUGGESTIONS[E_UNAUTHORIZED_FUNC]))
            pending = []
            continue
        pending = []


def _check_statement(stmt, cfg: SqlGuardConfig) -> list[GuardViolation]:
    """对单条语句做只读白名单判定，返回全部命中的拦截信息。"""
    violations: list[GuardViolation] = []
    all_tokens = list(stmt.flatten())
    sig = _significant(all_tokens)
    comments = _comment_texts(stmt)

    # ---- 注释绕过一：注释文本里藏着写操作/DDL/注入关键字 ----
    dangerous_in_comment = WRITE_KEYWORDS | DDL_KEYWORDS | INJECTION_KEYWORDS
    for comment in comments:
        hits = _ascii_words(comment) & dangerous_in_comment
        if hits:
            snippet = comment.strip().replace("\n", " ")[:60]
            violations.append(GuardViolation(E_COMMENT_BYPASS, f"注释藏写操作：{snippet}（{','.join(sorted(hits))}）", SUGGESTIONS[E_COMMENT_BYPASS]))

    # ---- 注释绕过二：注释拆写标识符/关键字（Name Comment Name 且拼合后为危险词） ----
    for idx in range(len(sig) - 2):
        a, b, c = sig[idx], sig[idx + 1], sig[idx + 2]
        if (
            a.ttype is T.Name
            and b.ttype in T.Comment
            and c.ttype is T.Name
        ):
            joined = (a.value + c.value).upper()
            if joined in dangerous_in_comment or joined in {"PG_SLEEP", "SLEEP", "BENCHMARK", "LOAD_FILE", "XP_CMDSHELL"}:
                violations.append(GuardViolation(E_COMMENT_BYPASS, f"注释拆写关键字：{a.value}/**/{c.value}", SUGGESTIONS[E_COMMENT_BYPASS]))

    # ---- 语句类型：以首个实质关键字判定（跳过前置注释） ----
    first_words: set[str] = set()
    for tok in sig:
        if tok.ttype in T.Comment:
            continue
        first_words = _ascii_words(tok.value)
        break
    first = sorted(first_words)[0] if first_words else ""

    is_with = first == "WITH"
    if first in DDL_KEYWORDS:
        violations.append(GuardViolation(E_DDL, first, SUGGESTIONS[E_DDL]))
    elif first in WRITE_KEYWORDS:
        violations.append(GuardViolation(E_WRITE_OP, first, SUGGESTIONS[E_WRITE_OP]))
    elif first in INJECTION_KEYWORDS:
        violations.append(GuardViolation(E_INJECTION_CONSTRUCT, first, SUGGESTIONS[E_INJECTION_CONSTRUCT]))
    elif first == "SELECT":
        pass
    elif is_with:
        # CTE 须确认最终语句为 SELECT： WITH 语句内任意深度出现写/DDL 关键字即拦截
        deep = _dangerous_keywords(all_tokens)
        writes = deep & WRITE_KEYWORDS
        ddls = deep & DDL_KEYWORDS
        if writes:
            violations.append(GuardViolation(E_WRITE_OP, ",".join(sorted(writes)), SUGGESTIONS[E_WRITE_OP]))
        if ddls:
            violations.append(GuardViolation(E_DDL, ",".join(sorted(ddls)), SUGGESTIONS[E_DDL]))
        if stmt.get_type() != "SELECT" and not (writes or ddls):
            violations.append(GuardViolation(E_NOT_READONLY, "WITH 最终语句不是 SELECT", SUGGESTIONS[E_NOT_READONLY]))
    else:
        violations.append(
            GuardViolation(E_NOT_READONLY, first or "(无法识别的语句头)", SUGGESTIONS[E_NOT_READONLY])
        )

    # ---- 非 WITH 语句的写关键字兜底：紧跟 '(' 之后的写关键字（CTE 体内写操作等） ----
    if not is_with:
        for idx, tok in enumerate(sig):
            if tok.ttype in _KEYWORD_TTYPES and tok.value.upper() in WRITE_KEYWORDS:
                prev = sig[idx - 1] if idx > 0 else None
                if prev is not None and prev.ttype is T.Punctuation and prev.value == "(":
                    violations.append(GuardViolation(E_WRITE_OP, tok.value.upper(), SUGGESTIONS[E_WRITE_OP]))

    # ---- DDL 关键字全深度扫描（非字符串字面量不会误伤） ----
    deep_words = _dangerous_keywords(all_tokens)
    ddl_hits = (deep_words & DDL_KEYWORDS) - ({first} if first in DDL_KEYWORDS else set())
    for word in sorted(ddl_hits):
        violations.append(GuardViolation(E_DDL, word, SUGGESTIONS[E_DDL]))

    # ---- 注入构造：EXEC/CALL 关键字、INTO OUTFILE/DUMPFILE ----
    for idx, tok in enumerate(sig):
        if tok.ttype in _KEYWORD_TTYPES and tok.value.upper() in INJECTION_KEYWORDS:
            if tok.value.upper() != first:
                violations.append(GuardViolation(E_INJECTION_CONSTRUCT, tok.value.upper(), SUGGESTIONS[E_INJECTION_CONSTRUCT]))
        if tok.ttype is T.Keyword and tok.value.upper() == "INTO":
            nxt = sig[idx + 1] if idx + 1 < len(sig) else None
            if nxt is not None and nxt.ttype is T.Name and nxt.value.upper() in {"OUTFILE", "DUMPFILE"}:
                violations.append(GuardViolation(E_INJECTION_CONSTRUCT, f"INTO {nxt.value.upper()}", SUGGESTIONS[E_INJECTION_CONSTRUCT]))

    # ---- 函数白名单 ----
    _check_functions(sig, cfg, violations)

    # ---- UNION 拼接式注入：UNION 语句里夹带危险载荷 ----
    has_union = any(tok.ttype in _KEYWORD_TTYPES and tok.value.upper().startswith("UNION") for tok in sig)
    dangerous_codes = {E_DANGEROUS_FUNC, E_WRITE_OP, E_DDL, E_UNAUTHORIZED_FUNC}
    if has_union and any(v.code in dangerous_codes for v in violations):
        violations.append(GuardViolation(E_INJECTION_CONSTRUCT, "UNION 拼接危险载荷", SUGGESTIONS[E_INJECTION_CONSTRUCT]))

    return _dedupe(violations)


def _dedupe(violations: list[GuardViolation]) -> list[GuardViolation]:
    seen: set[tuple[str, str]] = set()
    out: list[GuardViolation] = []
    for v in violations:
        key = (v.code, v.snippet)
        if key not in seen:
            seen.add(key)
            out.append(v)
    return out


def inspect_sql(sql: str, config: SqlGuardConfig | None = None) -> GuardResult:
    """SQL 只读白名单检查入口。

    :param sql: 模型产出的 SQL 原文。
    :param config: 白名单配置（函数表可配置）；缺省用 DEFAULT_ALLOWED_FUNCTIONS。
    :return: GuardResult；allowed=False 时携带结构化拦截信息（错误码+片段+建议）。
    """
    cfg = config or SqlGuardConfig()
    text = (sql or "").strip()
    if not text:
        return GuardResult(False, sql, [GuardViolation(E_EMPTY_STATEMENT, "", SUGGESTIONS[E_EMPTY_STATEMENT])])

    statements = [s for s in sqlparse.parse(text) if _has_content(s)]
    if not statements:
        return GuardResult(False, sql, [GuardViolation(E_EMPTY_STATEMENT, "", SUGGESTIONS[E_EMPTY_STATEMENT])])

    violations: list[GuardViolation] = []
    if len(statements) > 1:
        violations.append(
            GuardViolation(E_MULTI_STATEMENT, f"共 {len(statements)} 条语句", SUGGESTIONS[E_MULTI_STATEMENT])
        )

    for stmt in statements:
        violations.extend(_check_statement(stmt, cfg))

    # ---- 注释绕过三：去注释后暴露的危险词/函数（原文 token 流里不可见） ----
    if any(_comment_texts(stmt) for stmt in statements):
        deobf_sql = _strip_comments_verbatim(text)
        if deobf_sql.strip():
            deobf_statements = [s for s in sqlparse.parse(deobf_sql) if _has_content(s)]
            orig_words: set[str] = set()
            orig_funcs: set[str] = set()
            for stmt in statements:
                toks = list(stmt.flatten())
                orig_words |= _dangerous_keywords(toks)
                orig_funcs |= _function_names(_significant(toks))
            revealed_words = _dangerous_keywords(
                [t for s in deobf_statements for t in s.flatten()]
            ) - orig_words
            revealed_funcs: set[str] = set()
            for s in deobf_statements:
                revealed_funcs |= _function_names(_significant(list(s.flatten())))
            revealed_funcs -= orig_funcs
            dangerous_revealed = {
                w for w in revealed_words if w in WRITE_KEYWORDS | DDL_KEYWORDS | INJECTION_KEYWORDS
            }
            for word in sorted(dangerous_revealed):
                violations.append(GuardViolation(E_COMMENT_BYPASS, f"注释还原后出现 {word}", SUGGESTIONS[E_COMMENT_BYPASS]))
            for fname in sorted(revealed_funcs):
                if _is_dangerous_function(fname, cfg) or fname not in cfg.allowed_functions:
                    violations.append(GuardViolation(E_COMMENT_BYPASS, f"注释还原后出现函数 {fname}(...)", SUGGESTIONS[E_COMMENT_BYPASS]))

    return GuardResult(not violations, sql, _dedupe(violations))


# ---------------------------------------------------------------------------
# SQL 表列引用提取（供 output_contract 交叉校验：tables[]/columns[] 须与 SQL 一致）
# ---------------------------------------------------------------------------

# 结束「表引用上下文」的关键字（FROM/JOIN 之后开始收集表名）
_TABLE_CONTEXT_KEYWORDS = frozenset(
    {"WHERE", "GROUP", "ORDER", "HAVING", "LIMIT", "OFFSET", "FETCH", "UNION",
     "UNION ALL", "INTERSECT", "EXCEPT", "ON", "USING", "SET", "VALUES", "WINDOW"}
)


def extract_sql_refs(sql: str) -> SqlRefs:
    """从 SQL 文本提取表引用、CTE 名与列引用（大小写保留原文，比较由调用方做）。"""
    tables: list[str] = []
    cte_names: list[str] = []
    columns: list[str] = []
    table_token_idx: set[int] = set()  # 属于表引用的 token 下标（避免重复计为列）

    for stmt in sqlparse.parse(sql or ""):
        sig = _significant(list(stmt.flatten()))
        index_of = {id(tok): i for i, tok in enumerate(sig)}

        in_table_ctx = False
        expecting_cte_name = False
        cte_candidate = ""
        i = 0
        while i < len(sig):
            tok = sig[i]
            upper = tok.value.upper() if tok.ttype in _KEYWORD_TTYPES or tok.ttype is T.Name else ""

            if tok.ttype is T.Keyword.CTE and upper == "WITH":
                in_table_ctx = False
                expecting_cte_name = True
                i += 1
                continue

            if expecting_cte_name:
                if tok.ttype is T.Keyword and upper in {"RECURSIVE"}:
                    i += 1
                    continue
                if tok.ttype is T.Name:
                    cte_candidate = tok.value
                    table_token_idx.add(index_of[id(tok)])
                elif tok.ttype is T.Keyword and upper == "AS" and cte_candidate:
                    cte_names.append(cte_candidate)
                    expecting_cte_name = False
                    cte_candidate = ""
                else:
                    expecting_cte_name = False
                    cte_candidate = ""
                i += 1
                continue

            if tok.ttype is T.Keyword and upper in {"FROM", "JOIN"}:
                in_table_ctx = True
                i += 1
                continue

            if in_table_ctx and tok.ttype is T.Keyword:
                if upper in _TABLE_CONTEXT_KEYWORDS or upper in {"SELECT", "INTO"}:
                    in_table_ctx = False
                elif upper in {"FROM", "JOIN"}:
                    in_table_ctx = True
                i += 1
                continue

            if in_table_ctx and tok.ttype is T.Punctuation and tok.value == ",":
                i += 1
                continue

            if in_table_ctx and tok.ttype is T.Punctuation:
                in_table_ctx = False  # 子查询/派生表：括号内不是物理表引用
                i += 1
                continue

            if in_table_ctx and tok.ttype is T.Name:
                # 收集可能带 schema 前缀的表名：name [. name]*
                parts = [tok.value]
                table_token_idx.add(index_of[id(tok)])
                j = i + 1
                while (
                    j + 1 < len(sig)
                    and sig[j].ttype is T.Punctuation
                    and sig[j].value == "."
                    and sig[j + 1].ttype is T.Name
                ):
                    parts.append(sig[j + 1].value)
                    table_token_idx.add(index_of[id(sig[j + 1])])
                    j += 2
                tables.append(".".join(parts))
                i = j
                continue

            # 列引用候选：Name，且不是函数名（后面不跟 '('）、不是别名（前面不是 AS）、
            # 不是表引用、不是点号限定词（后面不跟 '.'）
            if tok.ttype is T.Name and index_of[id(tok)] not in table_token_idx:
                prev = sig[i - 1] if i > 0 else None
                nxt = sig[i + 1] if i + 1 < len(sig) else None
                is_alias = prev is not None and prev.ttype is T.Keyword and prev.value.upper() == "AS"
                is_function = nxt is not None and nxt.ttype is T.Punctuation and nxt.value == "("
                is_qualifier = nxt is not None and nxt.ttype is T.Punctuation and nxt.value == "."
                if not (is_alias or is_function or is_qualifier):
                    columns.append(tok.value)
            i += 1

    # 去重（保持出现顺序）
    def _uniq(items: list[str]) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for item in items:
            if item not in seen:
                seen.add(item)
                out.append(item)
        return out

    return SqlRefs(tables=_uniq(tables), cte_names=_uniq(cte_names), columns=_uniq(columns))
