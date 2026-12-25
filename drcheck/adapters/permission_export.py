# -*- coding: utf-8 -*-
"""权限申请清单导出（task 30）。

院内只读账号往往只授权部分 schema：核查项因无权限跑不起来时，如果只说「跑不了」，
演练还是停摆。本模块把本次批次因权限失败的表列收集起来，按 库/schema/表 聚合去重，
产出可递交信息科的申请清单（csv + 纯文本两种格式）。

导出动作本身不改任何业务状态，只产出文件。
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from pathlib import Path

from ..core.errors import DrcheckError

# 需要的读权限类型（院内语境：SELECT 权限 / schema USAGE）
READ_PERMISSION = "SELECT（只读查询）"

CSV_HEADER = ["库名", "环境", "schema", "目标对象", "涉及列", "需要的读权限类型", "关联手册条目号与核查项", "申请原因"]


@dataclass
class PermissionFailure:
    """一条因权限失败的取数记录。"""

    system_code: str
    env: str
    table_name: str
    column: str = ""
    schema_name: str = ""
    manual_item_no: str = ""
    check_item_id: str = ""
    error_code: str = "E_DB_NO_PERMISSION"


@dataclass
class PermissionRequestItem:
    """聚合后的申请项：同一张表的不同列合并为一条。"""

    system_code: str
    env: str
    schema_name: str
    table_name: str
    columns: list[str] = field(default_factory=list)
    references: list[str] = field(default_factory=list)

    @property
    def target(self) -> str:
        schema = f"{self.schema_name}." if self.schema_name else ""
        return f"{schema}{self.table_name}"


class PermissionRequestExporter:
    """收集权限失败记录并导出可递交的申请清单。"""

    def __init__(self, failures: list[PermissionFailure] | None = None) -> None:
        # 只收集权限类失败；其他错误码（超时/表列不存在）走各自处置路径，不进申请清单
        self._failures: list[PermissionFailure] = [
            failure for failure in (failures or []) if failure.error_code == "E_DB_NO_PERMISSION"
        ]

    def add(self, failure: PermissionFailure) -> None:
        if failure.error_code != "E_DB_NO_PERMISSION":
            # 只收集权限类失败；其他错误码（超时/表列不存在）走各自处置路径
            return
        self._failures.append(failure)

    def aggregate(self) -> list[PermissionRequestItem]:
        """按 库/env/schema/表 聚合去重；同表多列合并为一条申请项。"""
        grouped: dict[tuple[str, str, str, str], PermissionRequestItem] = {}
        for failure in self._failures:
            key = (failure.system_code, failure.env, failure.schema_name, failure.table_name)
            item = grouped.get(key)
            if item is None:
                item = PermissionRequestItem(
                    system_code=failure.system_code,
                    env=failure.env,
                    schema_name=failure.schema_name,
                    table_name=failure.table_name,
                )
                grouped[key] = item
            if failure.column and failure.column not in item.columns:
                item.columns.append(failure.column)
            ref = "、".join(x for x in (failure.manual_item_no, failure.check_item_id) if x)
            if ref and ref not in item.references:
                item.references.append(ref)
        return sorted(grouped.values(), key=lambda i: (i.system_code, i.env, i.target))

    def export_csv(self, path: Path) -> Path:
        """导出 csv：库 / 对象 / 权限类型 / 关联手册条目号等列，便于贴进申请单。"""
        items = self.aggregate()
        if not items:
            raise DrcheckError("E_FILE_UNPARSABLE", "本次批次没有权限失败记录，无需导出申请清单")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(CSV_HEADER)
            for item in items:
                writer.writerow(
                    [
                        item.system_code,
                        item.env,
                        item.schema_name or "（清单未给出）",
                        item.target,
                        "、".join(item.columns) or "（整表）",
                        READ_PERMISSION,
                        "、".join(item.references) or "（未关联）",
                        "季度灾备切换演练核查需要只读访问该对象；只读账号当前无权限，核查项判「待补证据（权限）」。",
                    ]
                )
        return path

    def export_text(self, path: Path) -> Path:
        """导出纯文本：可直接贴进邮件或工单。"""
        items = self.aggregate()
        if not items:
            raise DrcheckError("E_FILE_UNPARSABLE", "本次批次没有权限失败记录，无需导出申请清单")
        lines = ["灾备切换核查 · 只读权限申请清单", ""]
        for idx, item in enumerate(items, start=1):
            lines.append(
                "{}. 库 {}（环境 {}）· 对象 {} · 涉及列：{}".format(
                    idx,
                    item.system_code,
                    item.env,
                    item.target,
                    "、".join(item.columns) or "（整表）",
                )
            )
            lines.append(f"   需要的读权限类型：{READ_PERMISSION}")
            lines.append(f"   关联手册条目号与核查项：{'、'.join(item.references) or '（未关联）'}")
            lines.append("   申请原因：季度灾备切换演练核查需要只读访问该对象。")
            lines.append("")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines), encoding="utf-8")
        return path
