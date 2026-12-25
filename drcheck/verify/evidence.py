# -*- coding: utf-8 -*-
"""证据行回指。

证据行格式固定为 `system_code.env.table.column@行号`：前四段是跨库实体绑定的
四元组，@ 之后是该实体在来源文件中的行号。结论可据此反查原始行，
人工复核时能当场把结论和原始记录对上。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ..core.errors import DrcheckError
from ..ingest.snapshot_reader import read_snapshot, snapshot_path


@dataclass(frozen=True)
class EntityRef:
    """跨库实体绑定四元组：系统 + 环境 + 表 + 列。"""

    system_code: str
    env: str
    table_name: str
    column: str

    def evidence(self, row_no: int) -> str:
        column = self.column.strip() or "<未登记列>"
        return f"{self.system_code}.{self.env}.{self.table_name}.{column}@{row_no}"


@dataclass(frozen=True)
class EvidenceLookup:
    """证据行反查结果：回指的四元组与行号 + 原始行内容。

    found=False 时 row 为 None，detail 写明原因（文件缺失 / 行号不存在等），
    供人工复核时当场看到「对不上」，而不是抛错中断。
    """

    ref: EntityRef
    row_no: int
    file: str | None
    row: dict[str, str] | None
    found: bool
    detail: str = ""


def parse_evidence(line: str) -> tuple[EntityRef, int]:
    """把证据行 `system.env.table.column@行号` 解析回四元组与行号。

    四元组各段约定不含点号（清单显式绑定，杜绝并轨猜测）；列段为 `*`
    或 `<未登记列>` 时原样保留在 EntityRef.column。格式不合法抛
    DrcheckError（错误码 E_EVIDENCE_UNRESOLVED，未登记码有优雅降级）。
    """
    raw = (line or "").strip()
    if "@" not in raw:
        raise DrcheckError("E_EVIDENCE_UNRESOLVED", f"证据行缺 @ 分隔符：{line!r}")
    head, _, tail = raw.rpartition("@")
    parts = head.split(".")
    if len(parts) != 4:
        raise DrcheckError("E_EVIDENCE_UNRESOLVED", f"证据行四元组段数不为 4：{line!r}")
    try:
        row_no = int(tail)
    except ValueError:
        raise DrcheckError("E_EVIDENCE_UNRESOLVED", f"证据行行号不是整数：{line!r}") from None
    system_code, env, table_name, column = (part.strip() for part in parts)
    if not (system_code and env and table_name):
        raise DrcheckError("E_EVIDENCE_UNRESOLVED", f"证据行四元组存在空段：{line!r}")
    return EntityRef(system_code, env, table_name, column), row_no


def lookup_evidence(line: str, snapshot_dir: Path) -> EvidenceLookup:
    """从结论的证据行反查原始行。

    按四元组中的表名定位投送目录下的快照文件（<表名>.csv），再按行号
    （1-based，含表头行，与 snapshot_reader 口径一致）取回原始行内容。
    """
    ref, row_no = parse_evidence(line)
    path = snapshot_path(snapshot_dir, ref.table_name)
    if not path.exists():
        return EvidenceLookup(
            ref=ref,
            row_no=row_no,
            file=path.name,
            row=None,
            found=False,
            detail=f"快照文件不存在：{path.name}",
        )
    try:
        table = read_snapshot(snapshot_dir, ref.table_name)
    except DrcheckError as exc:
        return EvidenceLookup(
            ref=ref,
            row_no=row_no,
            file=path.name,
            row=None,
            found=False,
            detail=f"快照不可解析：{exc.detail or exc.title}",
        )
    for file_row_no, record in table.rows:
        if file_row_no == row_no:
            return EvidenceLookup(ref=ref, row_no=row_no, file=path.name, row=record, found=True)
    return EvidenceLookup(
        ref=ref,
        row_no=row_no,
        file=path.name,
        row=None,
        found=False,
        detail=f"快照内不存在行号 {row_no}（数据行 1-based 含表头；0 表示未指向具体行）",
    )
