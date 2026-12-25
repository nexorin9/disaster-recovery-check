# -*- coding: utf-8 -*-
"""确定性算子。

算子只做「量」的事：把一张快照算成一个实测值，并把取值位置回指成证据行。
算子不下结论——达标 / 不达标由 verify/verdict.py 的判定规则装配，
这样模型（后续接入）无论给出什么，都碰不到结论本身。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime

from ..ingest.snapshot_reader import SnapshotTable
from .evidence import EntityRef

# 院内导出的时间戳常见格式，逐一尝试；解析不了的不猜、不补默认值
TS_FORMATS: tuple[str, ...] = (
    "%Y-%m-%d %H:%M:%S",
    "%Y/%m/%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
)


@dataclass
class OperatorResult:
    """算子输出：实测值 + 证据行 + 跳过行数。"""

    value: object
    detail: str
    evidence: str
    skipped_rows: int = 0


def parse_timestamp(text: str) -> datetime | None:
    """解析时间戳；无法解析返回 None（由调用方计为脏行）。"""
    raw = (text or "").strip()
    if not raw:
        return None
    for fmt in TS_FORMATS:
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    return None


def op_max_ts(table: SnapshotTable, column: str, ref: EntityRef) -> OperatorResult:
    """取该列的最大时间戳，并回指取到最大值的行。"""
    best: datetime | None = None
    best_row_no = 0
    skipped = 0
    for row_no, value in table.column_values(column):
        parsed = parse_timestamp(value)
        if parsed is None:
            skipped += 1
            continue
        if best is None or parsed > best:
            best = parsed
            best_row_no = row_no
    if best is None:
        return OperatorResult(
            value=None,
            detail=f"列 {column} 内无可解析的时间戳（跳过 {skipped} 行）",
            evidence=ref.evidence(0),
            skipped_rows=skipped,
        )
    return OperatorResult(
        value=best,
        detail=f"列 {column} 最大时间戳 {best:%Y-%m-%d %H:%M:%S}",
        evidence=ref.evidence(best_row_no),
        skipped_rows=skipped,
    )


def op_row_count(table: SnapshotTable, ref: EntityRef) -> OperatorResult:
    """取表数据行数，并回指末行。"""
    count = len(table.rows)
    last_row_no = table.rows[-1][0] if table.rows else 0
    return OperatorResult(
        value=count,
        detail=f"表 {table.table_name} 共 {count} 行数据",
        evidence=ref.evidence(last_row_no),
    )


def op_checksum(table: SnapshotTable, column: str, ref: EntityRef) -> OperatorResult:
    """取该列全部值的 SHA-256 摘要（按行序以换行拼接），并回指末行。

    摘要是列内容的确定性度量：备用侧与生产侧快照逐行逐值一致时摘要必相等，
    任何一行一值不同摘要必不同。列不存在或表内无值时返回 None，
    由调用方判「待补证据」——不猜列、不补默认值。
    """
    if table.column_index(column) is None:
        return OperatorResult(
            value=None,
            detail=f"表 {table.table_name} 内不存在列 {column}",
            evidence=ref.evidence(0),
        )
    values = [value for _, value in table.column_values(column)]
    if not values:
        return OperatorResult(
            value=None,
            detail=f"列 {column} 无值（表为空）",
            evidence=ref.evidence(0),
        )
    digest = hashlib.sha256("\n".join(values).encode("utf-8")).hexdigest()
    last_row_no = table.rows[-1][0] if table.rows else 0
    return OperatorResult(
        value=digest,
        detail=f"列 {column} SHA-256 摘要 {digest[:12]}…（共 {len(values)} 行）",
        evidence=ref.evidence(last_row_no),
    )


def op_exists(table: SnapshotTable | None, ref: EntityRef) -> OperatorResult:
    """判断表快照是否存在且非空，并回指末行（空表回指第 0 行）。

    table=None 表示来源侧未取到该表（快照缺失 / 无权限 / 清单未登记），
    实测值记 False 并由调用方结合取数失败原因判「待补证据」；
    「未取到」与「取到了但是空表」是两回事，不得混判为不达标。
    """
    if table is None:
        return OperatorResult(
            value=False,
            detail="未取到该表快照",
            evidence=ref.evidence(0),
        )
    count = len(table.rows)
    last_row_no = table.rows[-1][0] if table.rows else 0
    if count:
        detail = f"表 {table.table_name} 存在且非空，共 {count} 行"
    else:
        detail = f"表 {table.table_name} 存在但为空表（0 行）"
    return OperatorResult(
        value=count > 0,
        detail=detail,
        evidence=ref.evidence(last_row_no),
    )
