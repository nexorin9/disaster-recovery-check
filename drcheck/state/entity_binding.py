# -*- coding: utf-8 -*-
"""实体绑定：四元组校验 + 歧义拒绝 + 人工指定落库。

权威数据源与实体绑定（spec §5 / plan §5）的落地：手册条目号是唯一权威锚，
跨库实体靠 ``system_code + env + table + column`` 四元组显式给出。

三条硬规则：

1. **缺项即「实体未绑定」**（``E_ENTITY_UNBOUND``，已登记错误码）：四元组
   任一段为空即拒，不猜、不补默认值（``column`` 可用 ``"*"`` 表示该指标
   不绑定具体列，如 row_count）；
2. **歧义一律拒绝并要求人工指定**（``E_ENTITY_AMBIGUOUS``，已登记错误码）：
   同一 system_code 命中多个库 / 同一库内同名表出现在不同 schema / table
   匹配多个候选——绝不自动选一个；拒绝信息里必须带完整候选清单
   （库 / schema / 表 / 列）与建议人工指定的字段；
3. **人工指定结果落库**（store 的 ``entity_bindings`` 表，记操作者与时刻），
   同批次后续解析直接命中，不再重复报歧义。
"""

from __future__ import annotations

from dataclasses import dataclass

from ..core.errors import DrcheckError
from .store import EntityBindingRecord, Store

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

#: 绑定来源：目录唯一命中。
SOURCE_CATALOG = "catalog"
#: 绑定来源：人工指定（落库后复用）。
SOURCE_MANUAL = "manual"

#: 不绑定具体列的占位（与 verify/evidence.py 的行计数口径一致）。
COLUMN_WILDCARD = "*"

# 三类歧义的类型名（拒绝信息里点名是哪一类）。
AMBIG_MULTI_DB = "同一 system_code 命中多个库"
AMBIG_MULTI_SCHEMA = "同一库内同名表出现在不同 schema"
AMBIG_MULTI_CANDIDATE = "table 匹配多个候选"

_QUAD_FIELDS: tuple[str, ...] = ("system_code", "env", "table", "column")


def _same(a: str, b: str) -> bool:
    """四元组比对：去首尾空白 + 大小写不敏感（院内表名大小写混用常见）。"""
    return (a or "").strip().casefold() == (b or "").strip().casefold()


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TableRegistration:
    """目录里的一条表登记：系统 + 环境 + 库 + schema + 表 + 列。"""

    system_code: str
    env: str
    database: str
    schema: str
    table: str
    column: str


@dataclass(frozen=True)
class EntityQuery:
    """关键业务清单给出的一条四元组查询。"""

    system_code: str
    env: str
    table: str
    column: str


@dataclass
class BindingResult:
    """一次成功绑定的结果：选中的登记 + 来源（目录 / 人工指定）。"""

    batch_no: str
    check_item_id: str
    query: EntityQuery
    registration: TableRegistration
    source: str

    @property
    def qualified_name(self) -> str:
        """绑定后的全限定名：库.schema.表.列。"""
        r = self.registration
        return f"{r.database}.{r.schema}.{r.table}.{r.column}"


class EntityCatalog:
    """院内库表目录：实体绑定的候选来源（生产环境由资产台账 adapter 灌入）。"""

    def __init__(self, registrations: tuple[TableRegistration, ...] | list[TableRegistration] = ()) -> None:
        self._rows: list[TableRegistration] = list(registrations)

    def register(self, registration: TableRegistration) -> None:
        self._rows.append(registration)

    def all(self) -> list[TableRegistration]:
        return list(self._rows)


# ---------------------------------------------------------------------------
# 解析器
# ---------------------------------------------------------------------------


class EntityBindingResolver:
    """四元组解析：缺项拒、歧义拒、唯一命中放行、人工指定落库后复用。"""

    def __init__(self, catalog: EntityCatalog, store: Store) -> None:
        self.catalog = catalog
        self.store = store

    # -- 查询候选（供 UI / 测试观察，不用于自动选择） ---------------------------

    def candidates_for(self, query: EntityQuery) -> list[TableRegistration]:
        """按四元组在目录里筛候选；``column == "*"`` 时不按列过滤。"""
        out: list[TableRegistration] = []
        for row in self.catalog.all():
            if not _same(row.system_code, query.system_code):
                continue
            if not _same(row.env, query.env):
                continue
            if not _same(row.table, query.table):
                continue
            if query.column.strip() != COLUMN_WILDCARD and not _same(row.column, query.column):
                continue
            out.append(row)
        return out

    # -- 解析主入口 -------------------------------------------------------------

    def resolve(self, batch_no: str, check_item_id: str, query: EntityQuery) -> BindingResult:
        """解析一条四元组；成功返回 :class:`BindingResult`，否则抛错。

        优先级：人工指定落库 > 目录唯一命中 > 歧义拒绝 / 未绑定拒绝。
        """
        # 1) 四元组校验：缺项即「实体未绑定」。
        missing = [name for name in _QUAD_FIELDS if not (getattr(query, name) or "").strip()]
        if missing:
            raise DrcheckError(
                "E_ENTITY_UNBOUND",
                f"实体未绑定：核查项 {check_item_id} 的四元组缺项（{'、'.join(missing)}）",
                detail="在关键业务清单补齐 system_code / env / table / column 后重跑；不猜、不补默认值。",
            )

        # 2) 人工指定优先：同批次后续不再重复报歧义。
        binding = self.store.find_binding(batch_no, check_item_id)
        if binding is not None:
            return BindingResult(
                batch_no=batch_no,
                check_item_id=check_item_id,
                query=query,
                registration=TableRegistration(
                    system_code=binding.system_code,
                    env=binding.env,
                    database=binding.database_name,
                    schema=binding.schema_name,
                    table=binding.table_name,
                    column=binding.column_name,
                ),
                source=SOURCE_MANUAL,
            )

        # 3) 目录候选：空 → 表列不存在；多 → 歧义拒绝（绝不自动选）。
        candidates = self.candidates_for(query)
        if not candidates:
            raise DrcheckError(
                "E_DB_TABLE_COLUMN_MISSING",
                f"表或列不存在：目录中未登记 {query.system_code}.{query.env}.{query.table}.{query.column}",
                detail="核对清单四元组与院内库表目录的实际对象名；模型写码引用不存在的表列时一律判「待补证据」。",
            )
        if len(candidates) > 1:
            raise self._ambiguous_error(check_item_id, query, candidates)

        return BindingResult(
            batch_no=batch_no,
            check_item_id=check_item_id,
            query=query,
            registration=candidates[0],
            source=SOURCE_CATALOG,
        )

    # -- 人工指定 ---------------------------------------------------------------

    def manual_designate(
        self,
        batch_no: str,
        check_item_id: str,
        registration: TableRegistration,
        operator: str,
        note: str = "",
    ) -> BindingResult:
        """把人工指定的候选落库（记操作者与时刻），并返回绑定结果。

        落库后同批次再 :meth:`resolve` 同一核查项直接命中人工指定，
        不再重复报歧义。
        """
        if not (operator or "").strip():
            raise DrcheckError("E_FIELD_MISSING", "人工指定必须记录操作者")
        missing = [
            name
            for name in ("database", "schema", "table", "column")
            if not (getattr(registration, name) or "").strip()
        ]
        if missing:
            raise DrcheckError(
                "E_ENTITY_UNBOUND",
                f"人工指定登记缺项（{'、'.join(missing)}）",
                detail="指定结果须是完整四元组（库 / schema / 表 / 列）。",
            )
        self.store.add_binding(
            batch_no=batch_no,
            check_item_id=check_item_id,
            system_code=registration.system_code,
            env=registration.env,
            database_name=registration.database,
            schema_name=registration.schema,
            table_name=registration.table,
            column_name=registration.column,
            operator=operator,
            note=note,
        )
        return BindingResult(
            batch_no=batch_no,
            check_item_id=check_item_id,
            query=EntityQuery(
                system_code=registration.system_code,
                env=registration.env,
                table=registration.table,
                column=registration.column,
            ),
            registration=registration,
            source=SOURCE_MANUAL,
        )

    def binding_record(self, batch_no: str, check_item_id: str) -> EntityBindingRecord | None:
        """查人工指定落库行（操作者与时刻）。"""
        return self.store.find_binding(batch_no, check_item_id)

    # -- 内部：歧义拒绝信息 ---------------------------------------------------------

    def _ambiguous_error(
        self, check_item_id: str, query: EntityQuery, candidates: list[TableRegistration]
    ) -> DrcheckError:
        """构造「拒绝并要求人工指定」的错误：候选清单 + 歧义类型 + 建议指定字段。"""
        databases = sorted({r.database for r in candidates})
        schemas = sorted({r.schema for r in candidates})

        kinds: list[str] = []
        if len(databases) > 1:
            kinds.append(f"{AMBIG_MULTI_DB}（{'、'.join(databases)}）")
        elif len(schemas) > 1:
            kinds.append(f"{AMBIG_MULTI_SCHEMA}（{'、'.join(schemas)}）")
        else:
            kinds.append(AMBIG_MULTI_CANDIDATE)

        lines = [f"实体歧义：核查项 {check_item_id} 拒绝自动选库，必须人工指定："]
        lines.append("候选清单：")
        for idx, r in enumerate(candidates, start=1):
            lines.append(f"  {idx}) 库={r.database} schema={r.schema} 表={r.table} 列={r.column}")
        lines.append(f"歧义类型：{'；'.join(kinds)}")
        lines.append("建议人工指定字段：database（库）、schema" + ("、column（列）" if len(schemas) == 1 and len(databases) == 1 else ""))
        return DrcheckError(
            "E_ENTITY_AMBIGUOUS",
            f"核查项 {check_item_id} 实体歧义：{('；'.join(kinds))}",
            detail="\n".join(lines),
        )