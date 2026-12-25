# -*- coding: utf-8 -*-
"""权限申请清单导出守门（task 30）。

核心断言：同一张表不同列的失败合并为一条申请项；导出含库/对象/权限类型/关联条目号；
导出动作不改任何业务状态（只产出文件）。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from drcheck.adapters.permission_export import PermissionFailure, PermissionRequestExporter
from drcheck.core.errors import DrcheckError


def _failures() -> list[PermissionFailure]:
    return [
        # 同表两列 → 应合并为一条
        PermissionFailure("HIS", "dr", "his_order_dtl", "biz_ts", "his", "HM-01", "CK-01"),
        PermissionFailure("HIS", "dr", "his_order_dtl", "last_op_time", "his", "HM-01", "CK-02"),
        # 同表另一列，不同核查项 → 仍并入同一条
        PermissionFailure("HIS", "dr", "his_order_dtl", "amount", "his", "HM-02", "CK-05"),
        # 另一张表 → 独立一条
        PermissionFailure("INSURANCE", "dr", "med_ins_settle_dtl", "settle_ts", "ins", "HM-03", "CK-07"),
        # 非权限失败 → 不进申请清单
        PermissionFailure("LIS", "dr", "lis_report_main", "report_ts", "lis", "HM-04", "CK-09", error_code="E_DB_TIMEOUT"),
    ]


def test_same_table_columns_merge_into_one_request():
    exporter = PermissionRequestExporter()
    for failure in _failures():
        exporter.add(failure)
    items = exporter.aggregate()
    assert len(items) == 2, "同表多列必须合并为一条申请项"
    his_item = next(item for item in items if item.table_name == "his_order_dtl")
    assert his_item.columns == ["biz_ts", "last_op_time", "amount"]
    assert his_item.references == ["HM-01、CK-01", "HM-01、CK-02", "HM-02、CK-05"]
    ins_item = next(item for item in items if item.table_name == "med_ins_settle_dtl")
    assert ins_item.columns == ["settle_ts"]


def test_export_csv_has_required_columns(tmp_path):
    exporter = PermissionRequestExporter(_failures())
    path = exporter.export_csv(tmp_path / "permission_request.csv")
    text = path.read_text(encoding="utf-8-sig")
    assert "库名" in text and "目标对象" in text and "需要的读权限类型" in text
    assert "关联手册条目号与核查项" in text
    assert "his_order_dtl" in text and "HM-01" in text
    assert "E_DB_TIMEOUT" not in text, "非权限失败不得混入申请清单"


def test_export_text_is_submittable(tmp_path):
    exporter = PermissionRequestExporter(_failures())
    path = exporter.export_text(tmp_path / "permission_request.txt")
    text = path.read_text(encoding="utf-8")
    assert "灾备切换核查 · 只读权限申请清单" in text
    assert "SELECT（只读查询）" in text
    assert text.count("需要的读权限类型") == 2, "两条申请项各给一次权限类型"


def test_export_does_not_touch_business_state(tmp_path, monkeypatch):
    """导出只产出文件：不写数据库、不改动传入记录。"""
    exporter = PermissionRequestExporter(_failures())
    before = len(exporter._failures)
    exporter.export_csv(tmp_path / "req.csv")
    assert len(exporter._failures) == before
    # 除导出文件外不产生任何其他文件
    produced = sorted(p.name for p in tmp_path.iterdir())
    assert produced == ["req.csv"]


def test_empty_failures_refuse_to_export(tmp_path):
    exporter = PermissionRequestExporter()
    with pytest.raises(DrcheckError):
        exporter.export_csv(tmp_path / "empty.csv")
