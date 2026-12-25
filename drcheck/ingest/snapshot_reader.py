# -*- coding: utf-8 -*-
"""表快照读取（演练前从备用库导出的脱敏 csv）。

快照文件按表名命名，放在投送目录的 snapshots/ 下。读取时同样走编码探测
（老厂商导出常见 GBK），并保留每个数据行在源文件中的行号，供证据行回指。
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path

from ..core.errors import DrcheckError
from .encoding import read_text


@dataclass
class SnapshotTable:
    """一张表快照。rows 里每行带其在源文件中的行号（1-based，含表头行）。"""

    table_name: str
    path: Path
    encoding: str
    header: list[str]
    rows: list[tuple[int, dict[str, str]]]

    def column_index(self, column: str) -> int | None:
        for idx, name in enumerate(self.header):
            if name.strip() == column.strip():
                return idx
        return None

    def column_values(self, column: str) -> list[tuple[int, str]]:
        idx = self.column_index(column)
        if idx is None:
            return []
        return [(row_no, row.get(column, "")) for row_no, row in self.rows]


def snapshot_path(snapshot_dir: Path, table_name: str) -> Path:
    return snapshot_dir / f"{table_name}.csv"


def read_snapshot(snapshot_dir: Path, table_name: str) -> SnapshotTable:
    path = snapshot_path(snapshot_dir, table_name)
    if not path.exists():
        raise DrcheckError("E_SNAPSHOT_MISSING", f"快照缺失：{table_name}", detail=str(path))
    text, encoding = read_text(path)
    rows = [row for row in csv.reader(text.splitlines())]
    if not rows:
        raise DrcheckError("E_FILE_UNPARSABLE", f"快照为空：{table_name}")
    header = [cell.strip() for cell in rows[0]]
    body = []
    for row_no, row in enumerate(rows[1:], start=2):
        if not any(cell.strip() for cell in row):
            continue
        record = {header[i]: row[i] if i < len(row) else "" for i in range(len(header))}
        body.append((row_no, record))
    return SnapshotTable(table_name=table_name, path=path, encoding=encoding, header=header, rows=body)
