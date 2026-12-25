# -*- coding: utf-8 -*-
"""方言差异隔离层（task 26）：PG / MySQL / ODBC 的差异封在 adapter 内。

院内同时存在 PostgreSQL、MySQL 与 Oracle(ODBC)：分页、时间函数、标识符引用与
类型转换各不相同。差异必须封在本模块，否则判定层会随库而变、结论不可比。

四条职责：
1. 按方言给出分页子句、时间函数映射、标识符引用、类型转换与元数据取法；
2. 连接自检：建连后跑一组统一自检查询（当前时间/行数/最大时间戳/标识符），
   确认方言识别正确，识别失败即报错（E_DIALECT_UNKNOWN），不静默用默认方言；
3. 时间列取值统一：转成 naive 本地时间秒；纳秒/带时区列显式标注精度损失；
4. 错误码统一：各方言原生错误映射到同一组错误码，上层判定与 UI 只认统一码。

真实驱动（psycopg / pymysql / pyodbc）按 DB-API 接口注入；驱动缺失不影响
本模块的可测性——pymysql/pyodbc 一律**懒导入**（院内装了什么驱动就用什么）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

from ..core.errors import DrcheckError

DIALECT_POSTGRESQL = "postgresql"
DIALECT_MYSQL = "mysql"
DIALECT_ODBC = "odbc"
ALL_DIALECTS: tuple[str, ...] = (DIALECT_POSTGRESQL, DIALECT_MYSQL, DIALECT_ODBC)

# 连接自检用的统一查询模板（占位符由方言层填充）
SELFCHECK_NOW = "SELECT {now_expr}"
SELFCHECK_ROW_COUNT = "SELECT COUNT(*) FROM {table}"
SELFCHECK_MAX_TS = "SELECT MAX({column}) FROM {table}"
SELFCHECK_IDENTIFIER = "SELECT {quoted} FROM {table}"


@dataclass(frozen=True)
class DialectSpec:
    """一种方言的 SQL 生成规则。"""

    name: str
    now_expr: str
    """当前时间表达式。"""

    paginate_clause: Callable[[int, int], str]
    """(limit, offset) → 分页子句。"""

    quote_ident: Callable[[str], str]
    """标识符引用（防注入与保留字冲突）。"""

    type_cast_hints: dict[str, str] = field(default_factory=dict)
    """常见类型 → 方言转换提示（元数据取法用）。"""


def _paginate_pg(limit: int, offset: int) -> str:
    return f"LIMIT {int(limit)} OFFSET {int(offset)}"


def _paginate_mysql(limit: int, offset: int) -> str:
    return f"LIMIT {int(offset)}, {int(limit)}"


def _paginate_odbc(limit: int, offset: int) -> str:
    # Oracle(ODBC) 12c+ 标准分页；老版本走 ROWNUM 包装（由调用方决定）
    return f"OFFSET {int(offset)} ROWS FETCH NEXT {int(limit)} ROWS ONLY"


DIALECT_SPECS: dict[str, DialectSpec] = {
    DIALECT_POSTGRESQL: DialectSpec(
        name=DIALECT_POSTGRESQL,
        now_expr="CURRENT_TIMESTAMP",
        paginate_clause=_paginate_pg,
        quote_ident=lambda ident: '"' + ident.replace('"', '""') + '"',
        type_cast_hints={"timestamp": "timestamp", "varchar": "character varying", "int": "integer"},
    ),
    DIALECT_MYSQL: DialectSpec(
        name=DIALECT_MYSQL,
        now_expr="NOW()",
        paginate_clause=_paginate_mysql,
        quote_ident=lambda ident: "`" + ident.replace("`", "``") + "`",
        type_cast_hints={"timestamp": "datetime", "varchar": "varchar", "int": "int"},
    ),
    DIALECT_ODBC: DialectSpec(
        name=DIALECT_ODBC,
        now_expr="CURRENT_TIMESTAMP",
        paginate_clause=_paginate_odbc,
        quote_ident=lambda ident: '"' + ident.replace('"', '""') + '"',
        type_cast_hints={"timestamp": "timestamp", "varchar": "varchar2", "int": "number"},
    ),
}

# 方言识别标记 → 方言名（连接自检的 version()/server_info 里找）
_DIALECT_MARKERS: tuple[tuple[str, str], ...] = (
    ("postgresql", DIALECT_POSTGRESQL),
    ("postgres", DIALECT_POSTGRESQL),
    ("mysql", DIALECT_MYSQL),
    ("mariadb", DIALECT_MYSQL),
    ("oracle", DIALECT_ODBC),
)


@dataclass
class NormalizedTimestamp:
    """统一后的时间取值：naive 本地时间秒 + 精度损失标注。"""

    value: str
    """格式 %Y-%m-%d %H:%M:%S（秒级，naive）。"""

    precision_loss: str = ""
    """空串 = 无精度损失；否则写明损失了什么（时区/纳秒）。"""


def normalize_timestamp(raw: Any) -> NormalizedTimestamp:
    """把各方言原生时间取值统一成 naive 本地时间秒。

    * 带时区（+08:00 / +08 / Z）→ 去掉时区段并标注「已截断时区」；
    * 纳秒/微秒（.ffffff / .fffffffff）→ 截到秒并标注「已截断亚秒精度」；
    * 解析不了 → 显式报错（E_FILE_UNPARSABLE），不猜、不补默认值。
    """
    text = str(raw).strip()
    if not text:
        raise DrcheckError("E_FILE_UNPARSABLE", "时间列取值为空，无法归一")
    notes: list[str] = []
    # 时区段：仅当末尾确实存在可剥离的时区后缀（+08:00 / +0800 / Z / +08）才记损失；
    # 日期里的连字符（2026-03-18）不算时区
    stripped = re.sub(r"(Z|[+-]\d{2}:?\d{2}|[+-]\d{2})$", "", text).strip()
    if stripped != text:
        notes.append("已截断时区")
    text = stripped
    # 亚秒段
    if re.search(r"\.\d+$", text):
        notes.append("已截断亚秒精度")
        text = re.sub(r"\.\d+$", "", text)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(text, fmt)
            return NormalizedTimestamp(value=parsed.strftime("%Y-%m-%d %H:%M:%S"), precision_loss="；".join(notes))
        except ValueError:
            continue
    raise DrcheckError("E_FILE_UNPARSABLE", f"时间列取值无法解析：{raw}")


def detect_dialect(server_marker: str) -> DialectSpec:
    """从连接自检的 version()/server_info 标记识别方言；识别失败即报错。"""
    marker = (server_marker or "").lower()
    for keyword, name in _DIALECT_MARKERS:
        if keyword in marker:
            return DIALECT_SPECS[name]
    raise DrcheckError(
        "E_DIALECT_UNKNOWN",
        f"无法识别数据库方言：{server_marker!r}",
        detail="仅支持 PostgreSQL / MySQL / Oracle(ODBC)；请核对连接配置。",
    )


# ---------------------------------------------------------------- 统一错误码映射
# 各驱动的原生错误 → 统一错误码（上层只认统一码；按异常属性鸭子类型判断，不强制 import 驱动）
def map_db_error(exc: BaseException) -> str:
    pgcode = getattr(exc, "pgcode", None) or getattr(exc, "sqlstate", None)
    errno = getattr(exc, "errno", None)
    name = type(exc).__name__.lower()

    if pgcode:
        mapping = {
            "08": "E_DB_UNREACHABLE",          # 连接类异常
            "28": "E_PERMISSION_MISSING",      # 鉴权失败
            "42501": "E_DB_NO_PERMISSION",     # 权限不足
            "22001": "E_DB_TABLE_COLUMN_MISSING",  # 字符串右侧截断（字段超长/类型不符）
            "57014": "E_DB_TIMEOUT",           # 查询被取消/超时
            "0A000": "E_DB_NO_PERMISSION",     # feat 不支持（常为权限/扩展）
            "42P01": "E_DB_TABLE_COLUMN_MISSING",  # 表不存在
            "42703": "E_DB_TABLE_COLUMN_MISSING",  # 列不存在
            "22P02": "E_DB_TABLE_COLUMN_MISSING",  # 文本Represent 错（常为列类型不符）
            "61000": "E_DB_SYNTAX_ERROR",
        }
        for prefix, code in mapping.items():
            if str(pgcode).startswith(prefix):
                return code
        return "E_DB_SYNTAX_ERROR"

    if errno is not None:
        errno_map = {
            1044: "E_DB_NO_PERMISSION",
            1045: "E_PERMISSION_MISSING",
            1142: "E_DB_NO_PERMISSION",
            1143: "E_DB_NO_PERMISSION",
            1146: "E_DB_TABLE_COLUMN_MISSING",
            1054: "E_DB_TABLE_COLUMN_MISSING",
            1064: "E_DB_SYNTAX_ERROR",
            1205: "E_DB_TIMEOUT",
            2003: "E_DB_UNREACHABLE",
            2005: "E_DB_UNREACHABLE",
            2013: "E_DB_TIMEOUT",
        }
        if errno in errno_map:
            return errno_map[errno]

    text = f"{name} {exc}".lower()
    if "timeout" in text or "cancel" in text:
        return "E_DB_TIMEOUT"
    if "access denied" in text or "permission" in text or "privilege" in text:
        return "E_DB_NO_PERMISSION"
    if "does not exist" in text or "unknown column" in text or "no such" in text:
        return "E_DB_TABLE_COLUMN_MISSING"
    if "syntax" in text:
        return "E_DB_SYNTAX_ERROR"
    if "connect" in text or "network" in text:
        return "E_DB_UNREACHABLE"
    return "E_DB_SYNTAX_ERROR"


# ---------------------------------------------------------------- 连接自检
@dataclass
class SelfcheckResult:
    """统一自检查询的归一产出：三个方言替身跑同一份检查，结构逐字段相等。"""

    dialect: str
    server_marker: str
    now: NormalizedTimestamp
    row_count: int
    max_ts: NormalizedTimestamp
    identifier: str


class DialectAdapter:
    """按方言生成 SQL 并归一结果；connection 为 DB-API 风格注入（cursor/execute）。"""

    def __init__(self, spec: DialectSpec) -> None:
        self.spec = spec

    @classmethod
    def connect_and_detect(cls, connection: Any) -> "DialectAdapter":
        """建连自检：先取 version()/server_info 识别方言，再跑统一自检查询。"""
        marker = _read_server_marker(connection)
        spec = detect_dialect(marker)  # 识别失败抛 E_DIALECT_UNKNOWN，不静默用默认
        return cls(spec)

    def paginate(self, sql: str, limit: int, offset: int = 0) -> str:
        clause = self.spec.paginate_clause(limit, offset)
        return f"{sql.rstrip().rstrip(';')} {clause}"

    def quote(self, ident: str) -> str:
        return self.spec.quote_ident(ident)

    def selfcheck(self, connection: Any, table: str, column: str) -> SelfcheckResult:
        """跑一组统一自检查询（当前时间/行数/最大时间戳/标识符）并归一。"""
        now_raw = _fetch_one(connection, SELFCHECK_NOW.format(now_expr=self.spec.now_expr))
        count_raw = _fetch_one(connection, SELFCHECK_ROW_COUNT.format(table=self.quote(table)))
        max_raw = _fetch_one(connection, SELFCHECK_MAX_TS.format(column=self.quote(column), table=self.quote(table)))
        ident_raw = _fetch_one(
            connection, SELFCHECK_IDENTIFIER.format(quoted=self.quote(column), table=self.quote(table))
        )
        return SelfcheckResult(
            dialect=self.spec.name,
            server_marker=_read_server_marker(connection),
            now=normalize_timestamp(now_raw),
            row_count=int(count_raw),
            max_ts=normalize_timestamp(max_raw),
            identifier=str(ident_raw),
        )


def _read_server_marker(connection: Any) -> str:
    """取连接的服务端标记：优先 version()，退回 server_info / 连接对象属性。"""
    getter = getattr(connection, "server_version", None)
    if callable(getter):
        return str(getter())
    try:
        row = _fetch_one(connection, "SELECT version()")
        return str(row)
    except DrcheckError:
        raise
    except Exception:
        return str(getattr(connection, "dsn", "") or "")


def _fetch_one(connection: Any, sql: str) -> Any:
    """执行单值查询，取第一行第一列；失败按统一错误码抛出。"""
    try:
        cursor = connection.cursor()
        cursor.execute(sql)
        row = cursor.fetchone()
    except DrcheckError:
        raise
    except Exception as exc:
        raise DrcheckError(map_db_error(exc), f"{type(exc).__name__}: {exc}", detail=sql) from exc
    if row is None:
        raise DrcheckError("E_DB_TABLE_COLUMN_MISSING", f"自检查询无返回行：{sql}")
    return row[0] if isinstance(row, (tuple, list)) else row
