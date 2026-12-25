# -*- coding: utf-8 -*-
"""关键业务清单（csv）读取。

关键业务清单是跨库实体的显式绑定处：system_code + env + table_name + biz_ts_column
四元组缺一不可，缺列的条目保留在清单里并标出缺哪一列（后续判「待补证据（字段缺失）」），
不静默丢弃，也不擅自猜一个列名。
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from pathlib import Path

from ..core.errors import DrcheckError
from .encoding import read_text

# 内部字段 → 表头关键字
_HEADER_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("check_item_id", ("check_item_id", "核查项编号", "清单编号")),
    ("manual_item_no", ("manual_item_no", "手册条目号", "条目号")),
    ("system_code", ("system_code", "系统编码", "系统")),
    ("env", ("env", "环境")),
    ("table_name", ("table_name", "表名")),
    ("biz_ts_column", ("biz_ts_column", "业务时间戳列", "时间戳列")),
    ("metric", ("metric", "指标")),
    ("threshold_value", ("threshold_value", "阈值")),
    ("threshold_source", ("threshold_source", "阈值来源", "来源")),
)

_REQUIRED_FIELDS = ("check_item_id", "manual_item_no", "system_code", "env", "table_name", "metric")


@dataclass
class CheckItem:
    """关键业务清单的一行：一条核查项与其实体绑定。"""

    check_item_id: str
    manual_item_no: str
    system_code: str
    env: str
    table_name: str
    biz_ts_column: str
    metric: str
    threshold_value: str
    threshold_source: str
    row_no: int
    issues: list[str] = field(default_factory=list)

    @property
    def has_timestamp_column(self) -> bool:
        return bool(self.biz_ts_column.strip())

    @property
    def has_threshold(self) -> bool:
        return bool(self.threshold_value.strip())


@dataclass
class ChecklistReadResult:
    items: list[CheckItem]
    encoding: str
    issues: list[str]


def _locate_header(rows: list[list[str]]) -> tuple[int, dict[str, int]]:
    for row_idx, row in enumerate(rows[:10]):
        mapping: dict[str, int] = {}
        for field_name, keywords in _HEADER_KEYWORDS:
            for col_idx, text in enumerate(row):
                if text.strip() in keywords or any(kw in text for kw in keywords):
                    mapping.setdefault(field_name, col_idx)
                    break
        if all(name in mapping for name in _REQUIRED_FIELDS):
            return row_idx, mapping
    raise DrcheckError(
        "E_FILE_UNPARSABLE",
        "未能在关键业务清单中定位表头行",
        detail="表头需含 " + "、".join(_REQUIRED_FIELDS),
    )


def read_checklist(path: Path) -> ChecklistReadResult:
    if not path.exists():
        raise DrcheckError("E_FILE_MISSING", f"关键业务清单不存在：{path}")
    text, encoding = read_text(path)
    rows = list(csv.reader(text.splitlines()))
    rows = [row for row in rows if any(cell.strip() for cell in row)]
    if not rows:
        raise DrcheckError("E_FILE_UNPARSABLE", f"关键业务清单为空：{path.name}")

    header_idx, col_map = _locate_header(rows)
    issues: list[str] = []
    items: list[CheckItem] = []

    for row_no, row in enumerate(rows[header_idx + 1 :], start=header_idx + 2):
        def cell(name: str) -> str:
            idx = col_map.get(name)
            if idx is None or idx >= len(row):
                return ""
            return row[idx].strip()

        item = CheckItem(
            check_item_id=cell("check_item_id"),
            manual_item_no=cell("manual_item_no"),
            system_code=cell("system_code"),
            env=cell("env"),
            table_name=cell("table_name"),
            biz_ts_column=cell("biz_ts_column"),
            metric=cell("metric"),
            threshold_value=cell("threshold_value"),
            threshold_source=cell("threshold_source"),
            row_no=row_no,
        )
        if not item.check_item_id:
            item.issues.append("缺核查项编号")
            issues.append(f"清单第 {row_no} 行缺核查项编号，已保留为待补证据行")
        if not item.has_timestamp_column:
            item.issues.append("缺 biz_ts_column（该项判「待补证据（字段缺失）」）")
            issues.append(f"清单第 {row_no} 行缺 biz_ts_column，该项将判「待补证据（字段缺失）」")
        if not item.has_threshold:
            item.issues.append("缺 threshold_value（该项判「阈值未配置」）")
            issues.append(f"清单第 {row_no} 行缺 threshold_value，该项将判「阈值未配置」")
        items.append(item)

    return ChecklistReadResult(items=items, encoding=encoding, issues=issues)
