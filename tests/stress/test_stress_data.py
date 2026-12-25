# -*- coding: utf-8 -*-
"""压力集数据守门（task 42）。

只验数据形状与可重跑性，不验判定准确率（压力集不参与通过判定，见 README.md）。
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from generate import RARE_TABLE, SYSTEM_TABLES, TS_COLUMNS, generate  # noqa: E402

STRESS_DIR = Path(__file__).resolve().parent


@pytest.fixture(scope="module")
def generated(tmp_path_factory):
    out_a = tmp_path_factory.mktemp("stress_a")
    out_b = tmp_path_factory.mktemp("stress_b")
    summary_a = generate(out_a)
    summary_b = generate(out_b)
    return out_a, out_b, summary_a, summary_b


def test_deterministic_byte_identical(generated):
    out_a, out_b, summary_a, summary_b = generated
    assert summary_a["file_sha256"] == summary_b["file_sha256"], "同一命令重复执行必须产出字节一致的数据集"
    for name in ("stress_checklist.csv", "stress_manual.xlsx", "stress_thresholds.json"):
        assert hashlib.sha256((out_a / name).read_bytes()).hexdigest() == hashlib.sha256(
            (out_b / name).read_bytes()).hexdigest(), f"{name} 两次生成不一致"


def test_scale_and_combination(generated):
    out_a, _, summary, _ = generated
    assert summary["check_items"] >= 200
    assert summary["systems"] == 3 and len(SYSTEM_TABLES) == 3
    assert summary["tables"] == 9 and sum(len(t) for t in SYSTEM_TABLES.values()) == 9
    assert summary["ts_columns"] == 12 and len(TS_COLUMNS) == 12

    from drcheck.ingest.checklist_reader import read_checklist

    result = read_checklist(out_a / "stress_checklist.csv")
    assert len(result.items) >= 200, "清单核查项必须 ≥200 条"
    assert result.encoding == "gb18030"
    systems = {item.system_code for item in result.items}
    assert systems == set(SYSTEM_TABLES)
    assert any(item.table_name == RARE_TABLE for item in result.items), "GB18030 生僻字表名必须出现在清单中"
    raw = (out_a / "stress_checklist.csv").read_bytes()
    assert RARE_TABLE.encode("gb18030") in raw


def test_dirty_dimensions(generated):
    out_a, _, _, _ = generated
    from drcheck.ingest.manual_reader import read_manual

    manual = read_manual(out_a / "stress_manual.xlsx")
    assert manual.skipped_empty_rows >= 1, "空值脏行维度：必须有空行被跳过并计数"
    assert any(not item.has_anchor for item in manual.items), "缺 item_no 脏行必须保留"
    assert any(len(item.item_text) > 500 for item in manual.items), "超长字段维度"
    assert any("；" in item.item_text for item in manual.items), "合并单元格续行必须并入上一条目"
    item_nos = [item.item_no for item in manual.items if item.item_no]
    assert len(item_nos) != len(set(item_nos)), "重复 item_no 脏维度：必须存在同条目号的多行"


def test_boundary_dimensions(generated):
    out_a, _, _, _ = generated
    snap_dir = out_a / "snapshots"
    # 单侧库缺表：LIS 第三张表无快照
    assert not (snap_dir / "lis_lis_qc_result.csv").exists()
    # 行数为零：HIS 第三张表快照只有表头
    zero_rows = (snap_dir / "his_his_settle_main.csv").read_text(encoding="utf-8").splitlines()
    assert len(zero_rows) == 1
    # 时间戳并列：某张表最后两行时间戳相同
    lines = (snap_dir / "his_his_order_dtl.csv").read_bytes().decode("gbk").splitlines()
    data_lines = lines[1:]
    assert len(data_lines) >= 2
    assert data_lines[-1].split(",")[1] == data_lines[-2].split(",")[1]

    # 阈值缺失：清单中 ≥20 条缺 threshold_value
    from drcheck.ingest.checklist_reader import read_checklist

    checklist = read_checklist(out_a / "stress_checklist.csv")
    missing_threshold = [item for item in checklist.items if not item.has_threshold]
    assert len(missing_threshold) >= 20
    # 口径冲突：两份阈值文件的全局缺省不同
    v1 = json.loads((out_a / "stress_thresholds.json").read_text(encoding="utf-8"))
    v2 = json.loads((out_a / "stress_thresholds_v2.json").read_text(encoding="utf-8"))
    assert v1["global_defaults"] != v2["global_defaults"]
    # 模型幻觉样例 SQL
    hallucination = (out_a / "stress_hallucination_sql.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(hallucination) >= 10
    kinds = {json.loads(line)["kind"] for line in hallucination}
    assert "不存在的列" in kinds and "写操作" in kinds


def test_isolation_declaration():
    readme = (STRESS_DIR / "README.md").read_text(encoding="utf-8")
    assert "不参与金标准与通过判定" in readme
