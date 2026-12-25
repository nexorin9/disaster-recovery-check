# -*- coding: utf-8 -*-
"""实体绑定测试（任务 id 38）。

覆盖：

* 三类歧义各一例（同一 system_code 命中多个库 / 同一库内同名表出现在不同
  schema / table 匹配多个候选）→ 一律拒绝并要求人工指定，拒绝信息含候选
  清单与建议指定字段；
* 正常绑定一例（目录唯一命中）；
* 缺项即「实体未绑定」（E_ENTITY_UNBOUND）；
* 人工指定结果落库（记操作者与时刻）并消解歧义，同批次后续不再重复报歧义；
* 显式断言不存在自动选库分支（歧义时 resolve 绝不正常返回）。
"""

from __future__ import annotations

import pytest

from conftest_state import new_store
from drcheck.core.errors import DrcheckError
from drcheck.state.entity_binding import (
    AMBIG_MULTI_CANDIDATE,
    AMBIG_MULTI_DB,
    AMBIG_MULTI_SCHEMA,
    COLUMN_WILDCARD,
    SOURCE_CATALOG,
    SOURCE_MANUAL,
    EntityBindingResolver,
    EntityCatalog,
    EntityQuery,
    TableRegistration,
)


@pytest.fixture()
def store(tmp_path):
    s = new_store(tmp_path)
    s.create_batch("B1")
    yield s
    s.close()


def _catalog(*registrations: TableRegistration) -> EntityCatalog:
    return EntityCatalog(list(registrations))


def _resolver(catalog: EntityCatalog, store) -> EntityBindingResolver:
    return EntityBindingResolver(catalog, store)


# ---------------------------------------------------------------------------
# 正常绑定
# ---------------------------------------------------------------------------


def test_normal_binding(store):
    """目录唯一命中 → 绑定成功，来源为 catalog。"""
    catalog = _catalog(
        TableRegistration("HIS", "生产", "his_prod", "dbo", "patients", "biz_ts"),
    )
    result = _resolver(catalog, store).resolve(
        "B1", "CK-01", EntityQuery("HIS", "生产", "patients", "biz_ts")
    )
    assert result.source == SOURCE_CATALOG
    assert result.registration.database == "his_prod"
    assert result.registration.schema == "dbo"
    assert result.qualified_name == "his_prod.dbo.patients.biz_ts"


# ---------------------------------------------------------------------------
# 三类歧义各一例：一律拒绝并要求人工指定
# ---------------------------------------------------------------------------


def test_ambiguity_multi_db_rejected_with_candidate_list(store):
    """歧义一：同一 system_code 命中多个库 → 拒绝，信息含候选清单。"""
    catalog = _catalog(
        TableRegistration("HIS", "生产", "his_prod", "dbo", "patients", "biz_ts"),
        TableRegistration("HIS", "生产", "his_dr", "dbo", "patients", "biz_ts"),
    )
    with pytest.raises(DrcheckError) as excinfo:
        _resolver(catalog, store).resolve(
            "B1", "CK-01", EntityQuery("HIS", "生产", "patients", "biz_ts")
        )
    assert excinfo.value.code == "E_ENTITY_AMBIGUOUS"
    detail = excinfo.value.detail
    # 拒绝信息里必须含候选清单（两个库都列出），而非自动选一个。
    assert "his_prod" in detail and "his_dr" in detail
    assert AMBIG_MULTI_DB in detail
    assert "人工指定" in detail


def test_ambiguity_multi_schema_rejected(store):
    """歧义二：同一库内同名表出现在不同 schema → 拒绝。"""
    catalog = _catalog(
        TableRegistration("HIS", "生产", "his_prod", "dbo", "patients", "biz_ts"),
        TableRegistration("HIS", "生产", "his_prod", "staging", "patients", "biz_ts"),
    )
    with pytest.raises(DrcheckError) as excinfo:
        _resolver(catalog, store).resolve(
            "B1", "CK-01", EntityQuery("HIS", "生产", "patients", "biz_ts")
        )
    assert excinfo.value.code == "E_ENTITY_AMBIGUOUS"
    assert "dbo" in excinfo.value.detail and "staging" in excinfo.value.detail
    assert AMBIG_MULTI_SCHEMA in excinfo.value.detail


def test_ambiguity_multi_candidate_rejected(store):
    """歧义三：table 匹配多个候选（行计数不绑定列，两个时间戳列同时命中）→ 拒绝。"""
    catalog = _catalog(
        TableRegistration("HIS", "生产", "his_prod", "dbo", "patients", "biz_ts"),
        TableRegistration("HIS", "生产", "his_prod", "dbo", "patients", "update_ts"),
    )
    with pytest.raises(DrcheckError) as excinfo:
        _resolver(catalog, store).resolve(
            "B1", "CK-01", EntityQuery("HIS", "生产", "patients", COLUMN_WILDCARD)
        )
    assert excinfo.value.code == "E_ENTITY_AMBIGUOUS"
    assert "biz_ts" in excinfo.value.detail and "update_ts" in excinfo.value.detail
    assert AMBIG_MULTI_CANDIDATE in excinfo.value.detail


def test_no_auto_select_branch(store):
    """显式断言：歧义时 resolve 绝不正常返回（不存在自动选库分支）。"""
    catalog = _catalog(
        TableRegistration("HIS", "生产", "his_prod", "dbo", "patients", "biz_ts"),
        TableRegistration("HIS", "生产", "his_dr", "dbo", "patients", "biz_ts"),
    )
    resolver = _resolver(catalog, store)
    query = EntityQuery("HIS", "生产", "patients", "biz_ts")
    with pytest.raises(DrcheckError):
        resolver.resolve("B1", "CK-01", query)
    # candidates_for 只罗列候选供人工核对，不代为选择。
    assert len(resolver.candidates_for(query)) == 2


# ---------------------------------------------------------------------------
# 缺项 → 实体未绑定
# ---------------------------------------------------------------------------


def test_missing_field_unbound(store):
    """四元组缺 table → E_ENTITY_UNBOUND，点名缺项。"""
    catalog = _catalog(
        TableRegistration("HIS", "生产", "his_prod", "dbo", "patients", "biz_ts"),
    )
    with pytest.raises(DrcheckError) as excinfo:
        _resolver(catalog, store).resolve("B1", "CK-01", EntityQuery("HIS", "生产", "", "biz_ts"))
    assert excinfo.value.code == "E_ENTITY_UNBOUND"
    assert "table" in str(excinfo.value)


def test_missing_multiple_fields_unbound(store):
    """多段缺项 → 全部点名。"""
    catalog = _catalog()
    with pytest.raises(DrcheckError) as excinfo:
        _resolver(catalog, store).resolve("B1", "CK-01", EntityQuery("", "", "", ""))
    assert excinfo.value.code == "E_ENTITY_UNBOUND"
    text = str(excinfo.value)
    for field_name in ("system_code", "env", "table", "column"):
        assert field_name in text


def test_table_not_in_catalog(store):
    """四元组齐但目录无登记 → 表或列不存在（E_DB_TABLE_COLUMN_MISSING）。"""
    catalog = _catalog()
    with pytest.raises(DrcheckError) as excinfo:
        _resolver(catalog, store).resolve(
            "B1", "CK-01", EntityQuery("LIS", "生产", "lab_result", "biz_ts")
        )
    assert excinfo.value.code == "E_DB_TABLE_COLUMN_MISSING"


# ---------------------------------------------------------------------------
# 人工指定落库并消解歧义
# ---------------------------------------------------------------------------


def test_manual_designation_resolves_ambiguity(store):
    """人工指定落库（记操作者与时刻）后，同批次后续不再重复报歧义。"""
    catalog = _catalog(
        TableRegistration("HIS", "生产", "his_prod", "dbo", "patients", "biz_ts"),
        TableRegistration("HIS", "生产", "his_dr", "dbo", "patients", "biz_ts"),
    )
    resolver = _resolver(catalog, store)
    query = EntityQuery("HIS", "生产", "patients", "biz_ts")

    # 先报歧义。
    with pytest.raises(DrcheckError):
        resolver.resolve("B1", "CK-01", query)

    # 人工指定其一（落库，记操作者与时刻）。
    chosen = TableRegistration("HIS", "生产", "his_dr", "dbo", "patients", "biz_ts")
    result = resolver.manual_designate("B1", "CK-01", chosen, operator="张管理", note="演练当天确认走备库")
    assert result.source == SOURCE_MANUAL
    assert result.registration.database == "his_dr"

    record = resolver.binding_record("B1", "CK-01")
    assert record is not None
    assert record.operator == "张管理"
    assert record.designated_at  # 有时刻
    assert record.database_name == "his_dr"
    assert record.note == "演练当天确认走备库"

    # 同批次后续解析直接命中人工指定，不再报歧义。
    again = resolver.resolve("B1", "CK-01", query)
    assert again.source == SOURCE_MANUAL
    assert again.registration.database == "his_dr"

    # 同批次另一核查项未指定 → 仍报歧义（指定按核查项粒度生效）。
    with pytest.raises(DrcheckError):
        resolver.resolve("B1", "CK-02", query)


def test_manual_designate_requires_operator(store):
    """人工指定必须记录操作者。"""
    catalog = _catalog(
        TableRegistration("HIS", "生产", "his_prod", "dbo", "patients", "biz_ts"),
    )
    resolver = _resolver(catalog, store)
    with pytest.raises(DrcheckError):
        resolver.manual_designate(
            "B1", "CK-01",
            TableRegistration("HIS", "生产", "his_prod", "dbo", "patients", "biz_ts"),
            operator="",
        )


def test_manual_designate_requires_full_registration(store):
    """人工指定须是完整登记（库/schema/表/列齐）。"""
    catalog = _catalog()
    resolver = _resolver(catalog, store)
    with pytest.raises(DrcheckError) as excinfo:
        resolver.manual_designate(
            "B1", "CK-01",
            TableRegistration("HIS", "生产", "his_prod", "dbo", "patients", ""),
            operator="张管理",
        )
    assert excinfo.value.code == "E_ENTITY_UNBOUND"