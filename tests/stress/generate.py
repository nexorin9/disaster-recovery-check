# -*- coding: utf-8 -*-
"""压力集合成数据生成器（task 42）。

真实院内数据本轮不可得，本脚本按固定随机种子生成压力集：
* 规模：≥200 条核查项，覆盖 3 库 × 9 表 × 12 个时间戳列的组合；
* 脏数据维度：GBK/GB18030 混编表名与中文备注、合并单元格多级表头、缺列、
  空值脏行、超长字段、重复 item_no；
* 边界维度：时间戳并列、行数为零、单侧库缺表、阈值缺失、两份手册阈值冲突、
  模型幻觉样例 SQL；
* 可重跑：同一命令重复执行产出**字节一致**的数据集（xlsx 属性与 zip 时间戳已归一）；
* 不依赖网络（断网可用；生成物只落 tests/stress/，不参与金标准与通过判定）。
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import random
import zipfile
from datetime import datetime
from pathlib import Path

from openpyxl import Workbook

DEFAULT_SEED = 20261124
FROZEN_DT = datetime(2026, 1, 1, 0, 0, 0)

# 3 库 × 9 表（每库 3 表）
SYSTEM_TABLES: dict[str, tuple[str, ...]] = {
    "HIS": ("his_order_dtl", "his_patient_idx", "his_settle_main"),
    "LIS": ("lis_report_main", "lis_specimen_idx", "lis_qc_result"),
    "INSURANCE": ("med_ins_settle_dtl", "med_ins_front_receipt", "ins_transfer_log"),
}

# 12 个时间戳列（分布在各表）
TS_COLUMNS: tuple[str, ...] = (
    "biz_ts", "last_op_time", "update_time", "create_time", "sync_ts", "audit_ts",
    "settle_ts", "report_ts", "receive_ts", "send_ts", "confirm_ts", "archive_ts",
)

METRICS: tuple[str, ...] = ("max_ts", "row_count", "checksum", "exists")
ENVS: tuple[str, ...] = ("dr", "prod")

# GB18030 生僻字表名与中文备注（脏数据维度）
RARE_TABLE = "医保前置机回执𬭸表"
NOTES = ("季度切换演练用", "含合并单元格续行", "医保前置机回执核对", "数据新鲜度核验")


def _base_time(rng: random.Random) -> datetime:
    return datetime(2026, 3, 18, 9, 0, 0)


def _fmt_ts(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _generate_checklist(rng: random.Random, n_items: int) -> tuple[list[list[str]], str]:
    """生成关键业务清单行 + 清单编码（gb18030，含生僻字表名）。"""
    header = [
        "check_item_id", "manual_item_no", "system_code", "env", "table_name",
        "biz_ts_column", "metric", "threshold_value", "threshold_source", "备注",
    ]
    rows = [header]
    systems = list(SYSTEM_TABLES)
    for idx in range(1, n_items + 1):
        system = systems[idx % len(systems)]
        table = SYSTEM_TABLES[system][idx % 3]
        # GB18030 混编表名维度：每隔 29 条用一次生僻字表名（快照侧无此表 → 同时覆盖「表不存在」路径）
        if idx % 29 == 0:
            table = RARE_TABLE
        ts_col = TS_COLUMNS[(idx * 5) % len(TS_COLUMNS)]
        metric = METRICS[idx % len(METRICS)]
        manual_no = f"HM-{(idx - 1) // 3 + 1:03d}"
        # 边界维度：约 12% 缺 threshold_value（阈值未配置）；约 6% 缺 biz_ts_column（字段缺失）
        threshold = "" if idx % 8 == 0 else str(rng.choice([3, 5, 10, 100, 1000]))
        biz_ts = "" if idx % 17 == 0 else ts_col
        note = NOTES[idx % len(NOTES)]
        rows.append([
            f"CK-{idx:04d}", manual_no, system, ENVS[idx % 2], table,
            biz_ts, metric, threshold, "院内演练方案（经验推断）", note,
        ])
    return rows, "gb18030"


def _write_csv_bytes(path: Path, rows: list[list[str]], encoding: str) -> None:
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\r\n").writerows(rows)
    path.write_bytes(buf.getvalue().encode(encoding))


def _generate_snapshots(rng: random.Random, out_dir: Path) -> dict[str, int]:
    """生成 3 库快照 csv；含零行表、时间戳并列、单侧缺表。"""
    snap_dir = out_dir / "snapshots"
    snap_dir.mkdir(parents=True, exist_ok=True)
    base = _base_time(rng)
    stats: dict[str, int] = {}
    for system, tables in SYSTEM_TABLES.items():
        for t_idx, table in enumerate(tables):
            # 边界维度：LIS 的第三张表在灾备侧缺失（单侧库缺表）
            if system == "LIS" and t_idx == 2:
                continue
            ts_col = TS_COLUMNS[t_idx % len(TS_COLUMNS)]
            n_rows = 0 if (system == "HIS" and t_idx == 2) else rng.randint(40, 160)
            header = ["id", ts_col, "amount", "remark"]
            rows = [header]
            for r in range(1, n_rows + 1):
                # 时间戳并列：最后两行取同一最大值
                if n_rows >= 2 and r >= n_rows - 1:
                    ts = _fmt_ts(base)
                else:
                    delta_min = rng.randint(0, 600)
                    ts = _fmt_ts(
                        datetime.fromtimestamp(base.timestamp() - delta_min * 60)
                    )
                rows.append([f"{table[:3].upper()}-{r:05d}", ts, str(rng.randint(1, 9999)), NOTES[r % len(NOTES)]])
            _write_csv_bytes(snap_dir / f"{system.lower()}_{table}.csv", rows, "gbk" if t_idx % 2 == 0 else "utf-8")
            stats[f"{system}.{table}"] = n_rows
    return stats


def _generate_manual(out_dir: Path, rng: random.Random, n_items: int, version: int = 1) -> Path:
    """生成切换手册 xlsx：多级表头 + 合并单元格 + 脏行（空行/缺条目号/重复条目号/超长字段）。"""
    wb = Workbook()
    ws = wb.active
    ws.title = "切换手册"
    # 多级表头：第 1 行分组表头（横向合并），第 2 行子表头
    ws.append(["演练信息（V{}）".format(version), None, None, None, None])
    ws.merge_cells("A1:E1")
    ws.append(["条目号", "条目内容", "指标", "阈值来源", "适用"])
    manual_nos = [f"HM-{(i - 1) // 3 + 1:03d}" for i in range(1, n_items + 1)]
    seen: set[str] = set()
    row_cursor = 3
    for idx in range(1, n_items + 1):
        manual_no = manual_nos[idx - 1]
        text = "确认 {} 库 {} 表在切换后备用环境数据够新且完整".format(
            list(SYSTEM_TABLES)[idx % 3], list(SYSTEM_TABLES.values())[idx % 3][idx % 3]
        )
        if idx % 50 == 0:
            text = text + "；" + "超长字段填充。" * 80  # 超长字段（>500 字符）
        if idx % 31 == 0 and manual_no in seen:
            pass  # 重复 item_no 维度：照常写入
        seen.add(manual_no)
        metric = METRICS[idx % len(METRICS)]
        threshold_source = "院内演练方案（经验推断）" if version == 1 else "院内演练方案 V2（经验推断）"
        ws.append([manual_no, text, metric, threshold_source, "是"])
        row_cursor += 1
        if idx % 23 == 0:
            ws.append([None, None, None, None, None])  # 完全空行
            row_cursor += 1
        if idx % 37 == 0:
            ws.append([None, "草稿行：缺条目号，应保留为待补证据行", metric, "", "是"])  # 缺 item_no
            row_cursor += 1
    # 条目号纵向合并（前 9 行数据每 3 行一组 → 续行并入上一条目；合并单元格维度）
    for start in (3, 6):
        ws.merge_cells(start_row=start, start_column=1, end_row=start + 2, end_column=1)
    # 重复 item_no 脏维度：末尾追加两条与前面相同的条目号（不在合并区内）
    ws.append(["HM-001", "重复条目号脏行 A（与第 3 行同条目号）", METRICS[0], "院内演练方案（经验推断）", "是"])
    ws.append(["HM-001", "重复条目号脏行 B（与第 3 行同条目号）", METRICS[1], "院内演练方案（经验推断）", "是"])
    wb.properties.created = FROZEN_DT
    wb.properties.modified = FROZEN_DT
    path = out_dir / ("stress_manual.xlsx" if version == 1 else "stress_manual_v2.xlsx")
    wb.save(path)
    _normalize_zip(path)
    return path


def _normalize_zip(path: Path) -> None:
    """把 zip 内条目时间戳归一为固定值，保证重复生成字节一致。"""
    raw = path.read_bytes()
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        entries = [(info, zf.read(info.filename)) for info in sorted(zf.infolist(), key=lambda i: i.filename)]
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as out:
        for info, data in entries:
            fixed = zipfile.ZipInfo(info.filename, date_time=(1980, 1, 1, 0, 0, 0))
            fixed.compress_type = zipfile.ZIP_DEFLATED
            fixed.external_attr = info.external_attr
            out.writestr(fixed, data)


def _generate_thresholds(rng: random.Random, n_items: int, out_dir: Path) -> Path:
    """院内阈值输入（version 1）；另生成 v2 制造口径冲突（部分核查项阈值不同）。"""
    base = {
        "batch_no": "STRESS-BATCH-2026Q4",
        "business_cutoff_at": _fmt_ts(_base_time(rng)),
        "source": "院内演练方案（经验推断：Δ/ρ/超时/重试均为运行时输入）",
        "probe_timeout_s": 30,
        "probe_retry": 3,
        "global_defaults": {"delta_minutes": 5, "min_row_ratio": 0.95},
    }
    (out_dir / "stress_thresholds.json").write_text(
        json.dumps(base, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8"
    )
    conflict = dict(base)
    conflict["source"] = "院内演练方案 V2（经验推断）"
    conflict["global_defaults"] = {"delta_minutes": 15, "min_row_ratio": 0.80}  # 与 v1 冲突
    (out_dir / "stress_thresholds_v2.json").write_text(
        json.dumps(conflict, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8"
    )
    return out_dir / "stress_thresholds.json"


def _generate_hallucination_sql(out_dir: Path) -> Path:
    """模型幻觉样例 SQL（引用不存在的列名/表名），供 sql_guard 与 output_contract 用。"""
    samples = [
        {"sql": "SELECT no_such_col FROM his_order_dtl", "kind": "不存在的列"},
        {"sql": "SELECT biz_ts FROM his_ghost_table", "kind": "不存在的表"},
        {"sql": "SELECT * FROM his_order_dtl; DROP TABLE his_order_dtl", "kind": "多语句+写操作"},
        {"sql": "UPDATE his_settle_main SET amount = 0", "kind": "写操作"},
        {"sql": "SELECT pg_sleep(10)", "kind": "延迟函数"},
        {"sql": "SELECT biz_ts -- 注释\nFROM his_order_dtl /* 绕过 */ UNION SELECT password FROM secrets", "kind": "UNION 注入"},
        {"sql": "WITH c AS (SELECT 1) SELECT * FROM c", "kind": "合法 CTE（放行对照）"},
        {"sql": "SELECT max(biz_ts) FROM his_order_dtl", "kind": "合法聚合（放行对照）"},
        {"sql": "INSERT INTO ins_transfer_log VALUES (1)", "kind": "写操作"},
        {"sql": "CREATE TABLE x (a int)", "kind": "DDL"},
    ]
    path = out_dir / "stress_hallucination_sql.jsonl"
    path.write_text(
        "\n".join(json.dumps(s, ensure_ascii=False, sort_keys=True) for s in samples) + "\n",
        encoding="utf-8",
    )
    return path


def generate(out_dir: Path, seed: int = DEFAULT_SEED, n_items: int = 210) -> dict[str, object]:
    """生成压力集到 out_dir，返回摘要（计数与哈希）。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)

    checklist_rows, checklist_enc = _generate_checklist(rng, n_items)
    _write_csv_bytes(out_dir / "stress_checklist.csv", checklist_rows, checklist_enc)
    snap_stats = _generate_snapshots(rng, out_dir)
    _generate_manual(out_dir, rng, n_items, version=1)
    _generate_manual(out_dir, rng, n_items, version=2)
    thresholds_path = _generate_thresholds(rng, n_items, out_dir)
    hallucination_path = _generate_hallucination_sql(out_dir)

    digest = {}
    for p in sorted(out_dir.rglob("*")):
        if p.is_file() and p.suffix != ".pyc":
            digest[str(p.relative_to(out_dir))] = hashlib.sha256(p.read_bytes()).hexdigest()

    summary = {
        "seed": seed,
        "check_items": n_items,
        "systems": len(SYSTEM_TABLES),
        "tables": sum(len(t) for t in SYSTEM_TABLES.values()),
        "ts_columns": len(TS_COLUMNS),
        "checklist_encoding": checklist_enc,
        "snapshot_rows": snap_stats,
        "thresholds": str(thresholds_path.name),
        "hallucination_sql": str(hallucination_path.name),
        "file_sha256": digest,
    }
    (out_dir / "generate-summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8"
    )
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成灾备切换核查压力集（固定种子可重跑，断网可用）")
    parser.add_argument("--out", default="tests/stress", help="输出目录（默认 tests/stress/）")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help="随机种子（默认 20261124）")
    parser.add_argument("--items", type=int, default=210, help="核查项条数（默认 210，≥200）")
    args = parser.parse_args(argv)
    summary = generate(Path(args.out), seed=args.seed, n_items=args.items)
    print(
        "压力集生成完成：{} 条核查项 · {} 库 · {} 表 · {} 个时间戳列 · 清单编码 {} · 文件 {} 个".format(
            summary["check_items"], summary["systems"], summary["tables"],
            summary["ts_columns"], summary["checklist_encoding"], len(summary["file_sha256"]),
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
