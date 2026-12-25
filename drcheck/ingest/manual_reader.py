# -*- coding: utf-8 -*-
"""切换手册（xlsx）读取。

现场真实形态：多级表头（横向合并的分组表头 + 子表头）、条目号纵向合并的续行、
完全空行、以及缺条目号的草稿脏行。解析原则：

* 合并单元格先按「同值向下/向右填充」还原，填充来源记录在 merge 关系里；
* 纵向合并的续行并入上一条目（文本以「；」续接），不产生第二个条目；
* 空行跳过并计数，不静默丢弃；
* 关键字段（条目号）缺失的行保留为待补证据行并记行号，不静默丢弃。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from openpyxl import load_workbook

from ..core.errors import DrcheckError

# 表头关键字 → 内部字段
_HEADER_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("item_no", ("条目号", "编号")),
    ("item_text", ("条目内容", "内容", "条款")),
    ("metric", ("指标", "度量", "方式")),
    ("threshold_source", ("阈值来源", "来源", "依据")),
    ("applicable", ("适用",)),
)

_HEADER_SCAN_LIMIT = 20


@dataclass
class ManualItem:
    """手册条目。item_no 为手册条目号，是本产品的权威锚。"""

    item_no: str
    item_text: str
    metric: str
    threshold_source: str
    applicable: str
    row_no: int
    issues: list[str] = field(default_factory=list)

    @property
    def is_applicable(self) -> bool:
        return self.applicable.strip() not in {"否", "不适用", "N", "no", "False"}

    @property
    def has_anchor(self) -> bool:
        return bool(self.item_no.strip())


@dataclass
class ManualReadResult:
    items: list[ManualItem]
    header_row_no: int
    skipped_empty_rows: int
    issues: list[str]
    # 扫描 PDF 无文本层：转窗口内人工逐条录入，条目来源记「人工录入」仍属权威锚
    manual_entry_required: bool = False


def _cell_text(value: object) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _locate_header(grid: list[tuple]) -> tuple[int, dict[str, int]]:
    """在表头区定位表头行，并给出内部字段 → 列号 的映射。"""
    for row_idx, row in enumerate(grid[:_HEADER_SCAN_LIMIT], start=1):
        cells = [_cell_text(v) for v in row]
        mapping: dict[str, int] = {}
        for field_name, keywords in _HEADER_KEYWORDS:
            for col_idx, text in enumerate(cells):
                if any(kw in text for kw in keywords):
                    mapping.setdefault(field_name, col_idx)
                    break
        if "item_no" in mapping and "item_text" in mapping:
            return row_idx, mapping
    first_row = [_cell_text(v) for v in (grid[0] if grid else ())][:8]
    raise DrcheckError(
        "E_FILE_UNPARSABLE",
        "未能在手册中定位表头行",
        detail=f"已扫描第 1–{min(_HEADER_SCAN_LIMIT, len(grid))} 行；表头需同时含「条目号」与「条目内容」列；第 1 行内容：{first_row}",
    )


# 手册条目行的编号样式：HM-01 / CK-2 等（大小写不限）
_ENTRY_LINE_RE = re.compile(r"^\s*([A-Za-z]+-\d+)\s+(.+?)\s*$")


def _read_pdf_manual(path: Path) -> ManualReadResult:
    """PDF 手册读取：有文本层按行抽条目；扫描 PDF 无文本层 → 人工录入分支。

    OCR 不在本轮范围：无文本层时不猜内容，转窗口内人工逐条录入，
    条目来源记「人工录入」仍属权威（spec §2 输入 A 的缺失处理）。
    """
    try:
        from pypdf import PdfReader
    except ImportError as exc:  # pypdf 在 requirements 内；缺了也不静默
        raise DrcheckError("E_PERMISSION_MISSING", "缺少 PDF 解析依赖 pypdf", detail=str(exc)) from exc
    try:
        reader = PdfReader(str(path))
        pages = list(reader.pages)
    except Exception as exc:
        raise DrcheckError("E_FILE_UNPARSABLE", f"PDF 手册无法打开：{path.name}", detail=str(exc)) from exc

    text_by_page = [(page.extract_text() or "") for page in pages]
    joined = "\n".join(text_by_page).strip()
    if not joined:
        return ManualReadResult(
            items=[],
            header_row_no=0,
            skipped_empty_rows=0,
            issues=[f"扫描 PDF 无文本层（{path.name}，共 {len(pages)} 页）：转人工录入，条目来源记「人工录入」"],
            manual_entry_required=True,
        )

    items: list[ManualItem] = []
    issues: list[str] = []
    skipped = 0
    for page_idx, page_text in enumerate(text_by_page, start=1):
        for line_no, line in enumerate(page_text.splitlines(), start=1):
            if not line.strip():
                skipped += 1
                continue
            match = _ENTRY_LINE_RE.match(line)
            if not match:
                continue
            item_no, item_text = match.group(1), match.group(2)
            items.append(
                ManualItem(
                    item_no=item_no,
                    item_text=item_text,
                    metric="",
                    threshold_source="",
                    applicable="是",
                    row_no=line_no,
                )
            )
    if not items:
        issues.append(
            f"PDF 有文本层但未识别出任何条目行（{path.name}）：请核对格式或转人工录入"
        )
    return ManualReadResult(
        items=items,
        header_row_no=0,
        skipped_empty_rows=skipped,
        issues=issues,
        manual_entry_required=not items,
    )


def _merged_origins(worksheet) -> dict[tuple[int, int], tuple[int, int]]:
    """合并单元格 → 原点坐标（1-based）。"""
    origins: dict[tuple[int, int], tuple[int, int]] = {}
    for rng in worksheet.merged_cells.ranges:
        for row in range(rng.min_row, rng.max_row + 1):
            for col in range(rng.min_col, rng.max_col + 1):
                origins[(row, col)] = (rng.min_row, rng.min_col)
    return origins


def read_manual(path: Path) -> ManualReadResult:
    if not path.exists():
        raise DrcheckError("E_FILE_MISSING", f"切换手册不存在：{path}")
    if path.suffix.lower() == ".pdf":
        return _read_pdf_manual(path)
    try:
        workbook = load_workbook(path, data_only=True)
    except Exception as exc:  # openpyxl 抛的异常类型很杂，统一转成业务错误码
        raise DrcheckError("E_FILE_UNPARSABLE", f"手册无法打开：{path.name}", detail=str(exc)) from exc

    worksheet = workbook.active
    grid = list(worksheet.iter_rows(values_only=True))
    if not grid:
        raise DrcheckError("E_FILE_UNPARSABLE", f"手册内容为空：{path.name}")

    header_row_no, col_map = _locate_header(grid)
    origins = _merged_origins(worksheet)

    def value_at(row_no: int, col_idx: int) -> tuple[str, bool]:
        """取值并返回 (文本, 是否为纵向合并的续行)。"""
        origin = origins.get((row_no, col_idx + 1))
        if origin is None:
            return _cell_text(grid[row_no - 1][col_idx] if col_idx < len(grid[row_no - 1]) else None), False
        origin_row, origin_col = origin
        raw = grid[origin_row - 1][origin_col - 1] if origin_col - 1 < len(grid[origin_row - 1]) else None
        return _cell_text(raw), origin_row != row_no

    items: list[ManualItem] = []
    issues: list[str] = []
    skipped_empty_rows = 0
    seen_columns = set(col_map.values())

    for row_no in range(header_row_no + 1, len(grid) + 1):
        values: dict[str, str] = {}
        continuations: dict[str, bool] = {}
        for field_name, col_idx in col_map.items():
            text, is_continuation = value_at(row_no, col_idx)
            values[field_name] = text
            continuations[field_name] = is_continuation

        row_is_blank = all(
            _cell_text(value) == ""
            for value in (grid[row_no - 1][c] if c < len(grid[row_no - 1]) else None for c in range(max(seen_columns) + 1))
        )
        if row_is_blank:
            skipped_empty_rows += 1
            continue

        item_no = values.get("item_no", "")
        item_text = values.get("item_text", "")

        # 纵向合并的续行：并入上一条目，不产生新条目
        if continuations.get("item_no") and items:
            items[-1].item_text = f"{items[-1].item_text}；{item_text}".strip("；")
            if values.get("threshold_source"):
                extra = values["threshold_source"]
                if extra not in items[-1].threshold_source:
                    items[-1].threshold_source = f"{items[-1].threshold_source}；{extra}"
            continue

        item = ManualItem(
            item_no=item_no,
            item_text=item_text,
            metric=values.get("metric", ""),
            threshold_source=values.get("threshold_source", ""),
            applicable=values.get("applicable", ""),
            row_no=row_no,
        )
        if not item.has_anchor:
            item.issues.append("缺手册条目号（草稿行）")
            issues.append(f"手册第 {row_no} 行缺条目号，已保留为待补证据行")
        if not item.is_applicable:
            issues.append(f"手册第 {row_no} 行标记为不适用，未参与判定")
        items.append(item)

    return ManualReadResult(
        items=items,
        header_row_no=header_row_no,
        skipped_empty_rows=skipped_empty_rows,
        issues=issues,
    )
