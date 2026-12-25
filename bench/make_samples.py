# -*- coding: utf-8 -*-
"""基准样本确定性生成（task 6）。

与压力集（tests/stress/）的「故意错位」不同，基准样本要求**能跑出有意义的判定分布**：

* 规模：48 条核查项（≥40），覆盖 3 库 × 9 表 × 12 个时间戳列词表；
* 对齐：清单四元组（system_code/env/table_name/biz_ts_column）与快照列名**完全对齐**，
  阈值齐全（每条都有 threshold_value）；
* 结论分布：达标 22 / 不达标 9 / 待补证据 17 混合——待补证据来自三类真实边界：
  单侧库缺快照（lis_qc_result 灾备侧未导出）、空表（无可解析时间戳）、
  checksum 缺生产侧基准；
* 确定性：固定种子（SEED），同一命令重复执行产出内容一致的数据集
  （xlsx 属性与 zip 时间戳已归一）；不依赖网络。

生成物落 bench/samples/：checklist.csv（utf-8）、manual_bench.xlsx、thresholds.json、
snapshots/{表名}.csv。lis_qc_result 刻意**不生成快照**（单侧缺表维度）。
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import random
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

from openpyxl import Workbook

SEED = 20260601
FROZEN_DT = datetime(2026, 1, 1, 0, 0, 0)
CUTOFF = datetime(2026, 3, 18, 9, 0, 0)  # business_cutoff_at（业务截止时间）

# 3 库 × 9 表（与院内灾备演练口径一致的对象划分）
SYSTEM_TABLES: dict[str, tuple[str, ...]] = {
    "HIS": ("his_order_dtl", "his_patient_idx", "his_settle_main"),
    "LIS": ("lis_report_main", "lis_specimen_idx", "lis_qc_result"),
    "INSURANCE": ("med_ins_settle_dtl", "med_ins_front_receipt", "ins_transfer_log"),
}

# 12 个时间戳列词表（9 表 × 2 列轮转覆盖全部 12 列）
TS_COLUMNS: tuple[str, ...] = (
    "biz_ts", "last_op_time", "update_time", "create_time", "sync_ts", "audit_ts",
    "settle_ts", "report_ts", "receive_ts", "send_ts", "confirm_ts", "archive_ts",
)

ALL_TABLES: tuple[tuple[str, str], ...] = tuple(
    (system, table) for system, tables in SYSTEM_TABLES.items() for table in tables
)

# 单侧库缺表：LIS 的 lis_qc_result 在灾备侧未导出快照（待补证据维度之一）
MISSING_SNAPSHOT_TABLE = "lis_qc_result"

# 每表两个时间戳列（轮转取 TS_COLUMNS，保证 12 列全覆盖）
TABLE_TS_COLUMNS: dict[str, tuple[str, str]] = {
    table: (TS_COLUMNS[(2 * i) % len(TS_COLUMNS)], TS_COLUMNS[(2 * i + 1) % len(TS_COLUMNS)])
    for i, (_, table) in enumerate(ALL_TABLES)
}

# 每表快照形态：(行数, {时间戳列: 距业务截止时间的分钟数})。
# 负值 = 最大值落后于截止时间（lag 分钟）；0 行 = 空表。
TABLE_SHAPES: dict[str, tuple[int, dict[str, int]]] = {
    "his_order_dtl": (120, {"biz_ts": 2, "last_op_time": 3}),
    "his_patient_idx": (90, {"update_time": 30, "create_time": 120}),
    "his_settle_main": (0, {"sync_ts": 0, "audit_ts": 0}),
    "lis_report_main": (60, {"settle_ts": 1, "report_ts": 45}),
    "lis_specimen_idx": (45, {"receive_ts": 8, "send_ts": 60}),
    "med_ins_settle_dtl": (200, {"biz_ts": 10, "last_op_time": 7}),
    "med_ins_front_receipt": (88, {"update_time": 600, "create_time": 30}),
    "ins_transfer_log": (75, {"sync_ts": 5, "audit_ts": 90}),
    # lis_qc_result 不生成快照（MISSING_SNAPSHOT_TABLE）
}

_REMARKS = ("季度切换演练样本", "人工复核用", "对齐样本集", "基准对比数据")


def _fmt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _write_csv(path: Path, rows: list[list[str]], encoding: str = "utf-8") -> None:
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\r\n").writerows(rows)
    path.write_bytes(buf.getvalue().encode(encoding))


def _normalize_zip(path: Path) -> None:
    """把 zip 内条目时间戳归一为固定值，保证重复生成内容一致。"""
    raw = path.read_bytes()
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        entries = [(info, zf.read(info.filename)) for info in sorted(zf.infolist(), key=lambda i: i.filename)]
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as out:
        for info, data in entries:
            fixed = zipfile.ZipInfo(info.filename, date_time=(1980, 1, 1, 0, 0, 0))
            fixed.compress_type = zipfile.ZIP_DEFLATED
            fixed.external_attr = info.external_attr
            out.writestr(fixed, data)


def generate_snapshots(out_dir: Path, rng: random.Random) -> dict[str, int]:
    """按 TABLE_SHAPES 生成 8 张快照（lis_qc_result 缺快照）；返回 {系统.表: 行数}。"""
    snap_dir = out_dir / "snapshots"
    snap_dir.mkdir(parents=True, exist_ok=True)
    stats: dict[str, int] = {}
    for system, table in ALL_TABLES:
        if table == MISSING_SNAPSHOT_TABLE:
            continue
        n_rows, lags = TABLE_SHAPES[table]
        col_a, col_b = TABLE_TS_COLUMNS[table]
        header = ["id", col_a, col_b, "amount", "remark"]
        rows = [header]
        for r in range(1, n_rows + 1):
            cells: list[str] = []
            for col in (col_a, col_b):
                if r == n_rows:
                    # 末行 = 该列最大时间戳（刻意落后截止时间 lags[col] 分钟）
                    cells.append(_fmt(CUTOFF - timedelta(minutes=lags[col])))
                else:
                    extra = rng.randint(0, max(1, lags[col] + 30))
                    cells.append(_fmt(CUTOFF - timedelta(minutes=lags[col] + extra)))
            rows.append([f"{table[:3].upper()}-{r:05d}", cells[0], cells[1], str(rng.randint(1, 9999)), _REMARKS[r % len(_REMARKS)]])
        _write_csv(snap_dir / f"{table}.csv", rows)
        stats[f"{system}.{table}"] = n_rows
    return stats


def _checklist_rows() -> tuple[list[list[str]], dict[str, str]]:
    """48 条核查项：达标 22 / 不达标 9 / 待补证据 17（预期口径）。

    返回 (清单行, {check_item_id: 预期结论})。阈值按快照实际行数/最大时间戳设定，
    使每条的预期结论可被人工基线独立复核。
    """
    header = [
        "check_item_id", "manual_item_no", "system_code", "env", "table_name",
        "biz_ts_column", "metric", "threshold_value", "threshold_source",
    ]
    src = "院内演练方案（经验推断，待实测）"
    items: list[list[str]] = []
    expected: dict[str, str] = {}
    seq = 0

    # system_code 一律按表归属库派生（防手工误标，保证四元组对齐）
    table_system = {table: system for system, tables in SYSTEM_TABLES.items() for table in tables}

    def add(_system_hint: str, env: str, table: str, column: str, metric: str, threshold: str, want: str) -> None:
        nonlocal seq
        seq += 1
        items.append([f"CK-B{seq:03d}", f"HM-{seq:03d}", table_system[table], env, table, column, metric, threshold, src])
        expected[f"CK-B{seq:03d}"] = want

    # ---- max_ts ×12：达标 4 / 不达标 4 / 待补证据 4（缺快照 3 + 空表 1） ----
    add("HIS", "dr", "his_order_dtl", "biz_ts", "max_ts", "5", "达标")            # 滞后 2 分钟
    add("HIS", "dr", "his_order_dtl", "last_op_time", "max_ts", "5", "达标")      # 滞后 3 分钟
    add("HIS", "prod", "his_patient_idx", "update_time", "max_ts", "5", "不达标")  # 滞后 30 分钟
    add("LIS", "dr", "lis_report_main", "settle_ts", "max_ts", "5", "达标")       # 滞后 1 分钟
    add("LIS", "dr", "lis_specimen_idx", "send_ts", "max_ts", "5", "不达标")      # 滞后 60 分钟
    add("INSURANCE", "dr", "med_ins_settle_dtl", "biz_ts", "max_ts", "5", "不达标")  # 滞后 10 分钟
    add("INSURANCE", "dr", "med_ins_front_receipt", "update_time", "max_ts", "5", "不达标")  # 滞后 600 分钟
    add("LIS", "dr", MISSING_SNAPSHOT_TABLE, "confirm_ts", "max_ts", "5", "待补证据")   # 快照缺失
    add("LIS", "prod", MISSING_SNAPSHOT_TABLE, "archive_ts", "max_ts", "5", "待补证据")  # 快照缺失
    add("LIS", "dr", MISSING_SNAPSHOT_TABLE, "confirm_ts", "max_ts", "5", "待补证据")   # 快照缺失
    add("HIS", "dr", "his_settle_main", "sync_ts", "max_ts", "5", "待补证据")      # 空表无可解析时间戳
    add("INSURANCE", "prod", "ins_transfer_log", "sync_ts", "max_ts", "5", "达标")  # 滞后 5 分钟（边界，≤ 判达标）

    # ---- row_count ×12：达标 8 / 不达标 4 ----
    add("HIS", "dr", "his_order_dtl", "*", "row_count", "100", "达标")     # 120 行
    add("HIS", "prod", "his_order_dtl", "*", "row_count", "80", "达标")
    add("HIS", "dr", "his_patient_idx", "*", "row_count", "50", "达标")    # 90 行
    add("HIS", "prod", "his_patient_idx", "*", "row_count", "120", "不达标")  # 90 行，缺口 30
    add("HIS", "dr", "his_settle_main", "*", "row_count", "10", "不达标")  # 0 行，缺口 10
    add("LIS", "dr", "lis_report_main", "*", "row_count", "30", "达标")    # 60 行
    add("LIS", "prod", "lis_specimen_idx", "*", "row_count", "20", "达标")  # 45 行
    add("LIS", "dr", "lis_specimen_idx", "*", "row_count", "100", "不达标")  # 45 行，缺口 55
    add("INSURANCE", "dr", "med_ins_settle_dtl", "*", "row_count", "150", "达标")  # 200 行
    add("INSURANCE", "prod", "med_ins_front_receipt", "*", "row_count", "60", "达标")  # 88 行
    add("INSURANCE", "dr", "med_ins_front_receipt", "*", "row_count", "100", "不达标")  # 88 行，缺口 12
    add("LIS", "prod", "ins_transfer_log", "*", "row_count", "50", "达标")  # 75 行

    # ---- exists ×12：达标 10 / 不达标 1 / 待补证据 1 ----
    for system, env, table in (
        ("HIS", "dr", "his_order_dtl"), ("HIS", "prod", "his_patient_idx"),
        ("LIS", "dr", "lis_report_main"), ("LIS", "prod", "lis_specimen_idx"),
        ("INSURANCE", "dr", "med_ins_settle_dtl"), ("INSURANCE", "prod", "med_ins_front_receipt"),
        ("INSURANCE", "dr", "ins_transfer_log"), ("HIS", "prod", "his_order_dtl"),
        ("INSURANCE", "dr", "his_patient_idx"), ("LIS", "prod", "med_ins_settle_dtl"),
    ):
        add(system, env, table, "*", "exists", "存在且非空", "达标")
    add("HIS", "dr", "his_settle_main", "*", "exists", "存在且非空", "不达标")  # 空表
    add("LIS", "dr", MISSING_SNAPSHOT_TABLE, "*", "exists", "存在且非空", "待补证据")  # 快照缺失

    # ---- checksum ×12：全部待补证据（缺生产侧基准，与判定内核口径一致） ----
    checksum_targets = (
        ("HIS", "dr", "his_order_dtl", "biz_ts"), ("HIS", "prod", "his_patient_idx", "update_time"),
        ("LIS", "dr", "lis_report_main", "settle_ts"), ("LIS", "prod", "lis_specimen_idx", "receive_ts"),
        ("INSURANCE", "dr", "med_ins_settle_dtl", "biz_ts"), ("INSURANCE", "prod", "med_ins_front_receipt", "update_time"),
        ("LIS", "dr", "ins_transfer_log", "sync_ts"), ("HIS", "dr", "his_order_dtl", "last_op_time"),
        ("LIS", "prod", "his_patient_idx", "create_time"), ("INSURANCE", "dr", "med_ins_settle_dtl", "last_op_time"),
        ("HIS", "prod", "med_ins_front_receipt", "create_time"), ("INSURANCE", "prod", "ins_transfer_log", "audit_ts"),
    )
    for system, env, table, column in checksum_targets:
        add(system, env, table, column, "checksum", "1", "待补证据")

    assert len(items) == 48 and seq == 48
    return [header] + items, expected


def generate_manual(out_dir: Path, expected: dict[str, str]) -> Path:
    """生成切换手册 xlsx：48 条与核查项 1:1 对应（单级表头，干净对齐样本）。"""
    wb = Workbook()
    ws = wb.active
    ws.title = "切换手册"
    ws.append(["条目号", "条目内容", "指标", "阈值来源", "适用"])
    for idx in range(1, 49):
        item_no = f"HM-{idx:03d}"
        ws.append([
            item_no,
            f"确认第 {idx} 项关键业务数据在切换后备用环境够新且完整（预期 {expected[f'CK-B{idx:03d}']}）",
            "",
            "院内演练方案（经验推断，待实测）",
            "是",
        ])
    wb.properties.created = FROZEN_DT
    wb.properties.modified = FROZEN_DT
    path = out_dir / "manual_bench.xlsx"
    wb.save(path)
    _normalize_zip(path)
    return path


def generate(out_dir: Path, seed: int = SEED) -> dict[str, object]:
    """生成基准样本集到 out_dir，返回摘要（计数与预期结论分布）。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)
    snap_stats = generate_snapshots(out_dir, rng)
    checklist_rows, expected = _checklist_rows()
    _write_csv(out_dir / "checklist.csv", checklist_rows)
    generate_manual(out_dir, expected)
    thresholds = {
        "batch_no": "BENCH-BATCH-2026Q1",
        "business_cutoff_at": _fmt(CUTOFF),
        "source": "院内演练方案（经验推断：Δ/ρ/超时/重试均为运行时输入，待实测）",
        "probe_timeout_s": 30,
        "probe_retry": 3,
        "global_defaults": {"delta_minutes": 5, "min_row_ratio": 0.95},
    }
    (out_dir / "thresholds.json").write_text(
        json.dumps(thresholds, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8"
    )
    distribution: dict[str, int] = {}
    for want in expected.values():
        distribution[want] = distribution.get(want, 0) + 1
    return {
        "seed": seed,
        "check_items": len(checklist_rows) - 1,
        "systems": len(SYSTEM_TABLES),
        "tables": len(ALL_TABLES),
        "ts_columns": len(TS_COLUMNS),
        "snapshot_tables": len(snap_stats),
        "missing_snapshot_table": MISSING_SNAPSHOT_TABLE,
        "expected_verdict_distribution": distribution,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成基准对比样本集（固定种子可重跑，断网可用）")
    parser.add_argument("--out", default="bench/samples", help="输出目录（默认 bench/samples/）")
    parser.add_argument("--seed", type=int, default=SEED, help="随机种子（默认 20260601）")
    args = parser.parse_args(argv)
    summary = generate(Path(args.out), seed=args.seed)
    dist = summary["expected_verdict_distribution"]
    print(
        "基准样本生成完成：{} 条核查项 · {} 库 · {} 表 · {} 个时间戳列 · 预期结论分布 {}".format(
            summary["check_items"], summary["systems"], summary["tables"],
            summary["ts_columns"], json.dumps(dist, ensure_ascii=False),
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())