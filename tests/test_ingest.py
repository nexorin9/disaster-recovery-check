# -*- coding: utf-8 -*-
"""文件投递适配层守门（task 10）。

六组用例：四类编码探测 / 合并单元格向下填充 / 缺列 / 空值脏行 /
无文本层 PDF（人工录入分支）/ 解析失败落具体行列。
"""

from __future__ import annotations

import csv
from pathlib import Path

import pytest
from openpyxl import Workbook

from drcheck.core.errors import DrcheckError
from drcheck.ingest.checklist_reader import read_checklist
from drcheck.ingest.encoding import detect_encoding, read_text
from drcheck.ingest.manual_reader import read_manual

HEADER = ["check_item_id", "manual_item_no", "system_code", "env", "table_name", "biz_ts_column", "metric", "threshold_value", "threshold_source"]


def _write_csv(path: Path, rows: list[list[str]], encoding: str = "utf-8") -> None:
    with path.open("w", encoding=encoding, newline="") as handle:
        csv.writer(handle).writerows(rows)


# ---------------------------------------------------------------- 1. 四类编码
def test_encoding_detection_four_kinds(tmp_path):
    cases = [
        ("utf-8-sig", b"\xef\xbb\xbf" + "系统,表名\nHIS,医嘱表\n".encode("utf-8")),
        ("utf-8", "系统,表名\nHIS,医嘱表\n".encode("utf-8")),
        ("gbk", "系统,表名\nHIS,医嘱表\n".encode("gbk")),
        ("gb18030", "系统,表名\nHIS,医保前置机回执𬭸表\n".encode("gb18030")),
    ]
    for expected, raw in cases:
        path = tmp_path / f"{expected}.csv"
        path.write_bytes(raw)
        assert detect_encoding(raw) == expected
        text, used = read_text(path)
        assert used == expected
        assert "医保前置机回执𬭸表" in text or expected != "gb18030"


def test_gb18030_rare_char_roundtrip(tmp_path):
    path = tmp_path / "rare.csv"
    path.write_bytes("表名,备注\n医保前置机回执𬭸表,切换演练用\n".encode("gb18030"))
    text, used = read_text(path)
    assert used == "gb18030"
    assert "𬭸" in text, "GB18030 生僻字必须原样保留，不得转 ? 号"


# ---------------------------------------------------------------- 2. 合并单元格
def test_manual_merged_cells_filled_downward(tmp_path):
    path = tmp_path / "manual_merged.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.append(["条目号", "条目内容", "适用", "阈值来源"])
    ws.append(["HM-01", "确认 HIS 主库数据已切换", "是", "院内方案"])
    ws.append([None, "确认医保前置机回执正常", "是", "院内方案"])
    ws.merge_cells("A2:A3")  # 条目号纵向合并 → 续行并入上一条目
    ws.append(["", "", "", ""])  # 完全空行（显式空串才会写入 XML）
    wb.save(path)

    result = read_manual(path)
    assert len(result.items) == 1
    assert result.items[0].item_no == "HM-01"
    assert "确认 HIS 主库数据已切换；确认医保前置机回执正常" == result.items[0].item_text
    assert result.skipped_empty_rows == 1


# ---------------------------------------------------------------- 3. 缺列
def test_checklist_missing_key_columns_kept_with_issues(tmp_path):
    path = tmp_path / "checklist.csv"
    _write_csv(
        path,
        [
            HEADER,
            ["CK-01", "HM-01", "HIS", "dr", "his_order_dtl", "", "max_ts", "5", "院内方案"],  # 缺 biz_ts_column
            ["", "HM-02", "HIS", "dr", "his_order_dtl", "biz_ts", "row_count", "100", "院内方案"],  # 缺 check_item_id
            ["CK-03", "HM-03", "HIS", "dr", "his_order_dtl", "biz_ts", "max_ts", "", "院内方案"],  # 缺 threshold_value
        ],
    )
    result = read_checklist(path)
    assert len(result.items) == 3, "缺列的行必须保留，不静默丢弃"
    ck01, ck_missing_id, ck03 = result.items
    assert any("biz_ts_column" in issue for issue in ck01.issues)
    assert any("核查项编号" in issue for issue in ck_missing_id.issues)
    assert any("threshold_value" in issue for issue in ck03.issues)
    assert any("第 3 行" in issue for issue in result.issues), "脏行必须带行号"


# ---------------------------------------------------------------- 4. 空值脏行
def test_blank_rows_skipped_and_counted(tmp_path):
    path = tmp_path / "checklist.csv"
    rows = [HEADER, ["CK-01", "HM-01", "HIS", "dr", "t1", "biz_ts", "max_ts", "5", "s"]]
    _write_csv(path, rows)
    # 直接操作字节流插入空行更贴近现场（csv.reader 会看到空行）
    raw = path.read_text(encoding="utf-8")
    path.write_text(raw + "\n\n", encoding="utf-8")
    result = read_checklist(path)
    assert len(result.items) == 1, "完全空行跳过"

    manual = tmp_path / "manual.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.append(["条目号", "条目内容"])
    ws.append([None, None])
    ws.append(["HM-01", "条目一"])
    wb.save(manual)
    manual_result = read_manual(manual)
    assert manual_result.skipped_empty_rows == 1
    assert [item.item_no for item in manual_result.items] == ["HM-01"]


# ---------------------------------------------------------------- 5. PDF 无文本层
def _build_pdf(content_stream: bytes) -> bytes:
    """构造最小合法 PDF（偏移量精确计算，pypdf 可解析）。"""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(content_stream)).encode() + b" >>\nstream\n" + content_stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for idx, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{idx} 0 obj\n".encode() + body + b"\nendobj\n"
    xref_pos = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode()
    return bytes(out)


def test_pdf_without_text_layer_goes_manual_entry(tmp_path):
    path = tmp_path / "scan_manual.pdf"
    path.write_bytes(_build_pdf(b""))  # 空内容流 = 扫描无文本层
    result = read_manual(path)
    assert result.manual_entry_required is True
    assert result.items == []
    assert any("人工录入" in issue for issue in result.issues), "无文本层须记「人工录入」分支"


def test_pdf_with_text_layer_extracts_entries(tmp_path):
    stream = b"BT /F1 12 Tf 72 720 Td (HM-01 check standby db freshness) Tj ET"
    path = tmp_path / "text_manual.pdf"
    path.write_bytes(_build_pdf(stream))
    result = read_manual(path)
    assert result.manual_entry_required is False
    assert [item.item_no for item in result.items] == ["HM-01"]
    assert "check standby db freshness" in result.items[0].item_text


# ---------------------------------------------------------------- 6. 解析失败落行列
def test_unparsable_manual_reports_row_location(tmp_path):
    path = tmp_path / "bad_manual.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.append(["第一列", "第二列", "第三列"])  # 不含「条目号」「条目内容」
    ws.append(["a", "b", "c"])
    wb.save(path)
    with pytest.raises(DrcheckError) as exc_info:
        read_manual(path)
    assert exc_info.value.code == "E_FILE_UNPARSABLE"
    assert "第 1 行" in (exc_info.value.detail or ""), "解析失败必须给出具体行列信息"


def test_unparsable_checklist_reports_required_fields(tmp_path):
    path = tmp_path / "bad_checklist.csv"
    _write_csv(path, [["甲", "乙"], ["1", "2"]])
    with pytest.raises(DrcheckError) as exc_info:
        read_checklist(path)
    assert exc_info.value.code == "E_FILE_UNPARSABLE"
    assert "check_item_id" in (exc_info.value.detail or "")
