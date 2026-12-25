#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成「真实形态」演练样例输入（确定性，可重跑）。

产物全部落在 tests/samples/ 下：
  manual_drill.xlsx  —— 灾备切换手册：多级表头 + 合并单元格 + 续行 + 空行 + 缺条目号脏行
  checklist.csv      —— 关键业务清单：GB18030 编码 + 生僻字表名 + 缺列行 + 缺阈值行
  thresholds.json    —— 院内运行时阈值输入（业务截止时间 + Δ / ρ / 超时 / 重试）
  snapshots/*.csv    —— 演练前导出的脱敏表快照（供 max_ts / row_count 算子真跑）

本脚本只造样例，不含任何判定逻辑；判定在 drcheck/verify/ 内。
所有标识与时间均为脱敏占位，不含真实批次号、住院号、患者信息。
"""

from __future__ import annotations

import json
from pathlib import Path

from openpyxl import Workbook

SAMPLES = Path(__file__).resolve().parents[1] / "tests" / "samples"

# 生僻字：GB18030 四字节区可表示、GBK 无法表示的老厂商表名用字
# （用于验证「编码探测 + 生僻字原样保留，不转 ? 号」）
RARE_CHAR = "𬭸"


def build_manual(path: Path) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "切换手册"

    # 第 1 行：封面标题
    ws.append(["灾备切换演练手册（脱敏样例）"])
    # 第 2 行：一级表头（横向合并）
    ws.append(["核查项", None, "判定依据", None, "适用范围"])
    # 第 3 行：二级表头
    ws.append(["手册条目号", "条目内容", "指标类型", "阈值来源", "是否适用"])
    # 第 4 行起：数据
    ws.append(["HM-01", "切换后备用环境关键业务表数据须与生产环境同步，且新鲜度在允许延迟内", "max_ts", "院内演练方案 2026 年一季度 §3.2", "是"])
    ws.append(["HM-02", "切换后备用环境医保结算清单须完整，行数缺口不得超过阈值", "row_count", "院内演练方案 2026 年一季度 §3.4", "是"])
    # HM-03 跨两行：条目号纵向合并，第二行为续行
    ws.append(["HM-03", "切换后医保前置机须与医保信息系统保持有效对接，回执可查且逐字段校验", None, "院内演练方案 2026 年一季度 §4.1", "是"])
    ws.append([None, "（续）回执报文须逐字段校验通过", None, "院内演练方案 2026 年一季度 §4.2", "是"])
    # 脏行：条目号缺失（草稿行）
    ws.append([None, "（草稿未定稿）切换后须确认备用库网络策略已同步", None, None, "待定"])
    # 脏行：完全空行
    ws.append([])
    # 不适用条目
    ws.append(["HM-04", "切换后须确认备用环境监控告警通道可用（本轮不适用）", "exists", "院内演练方案 2026 年一季度 §5.1", "否"])

    ws.merge_cells("A2:B2")
    ws.merge_cells("C2:D2")
    ws.merge_cells("A6:A7")

    for col, width in zip("ABCDE", (14, 52, 12, 32, 12)):
        ws.column_dimensions[col].width = width

    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)


def build_checklist(path: Path) -> None:
    header = "check_item_id,manual_item_no,system_code,env,table_name,biz_ts_column,metric,threshold_value,threshold_source"
    rows = [
        # 达标候选：备用侧最大时间戳滞后 3 分钟 ≤ Δ 5 分钟
        "CK-01,HM-01,HIS,dr,his_order_dtl,biz_ts,max_ts,5,院内演练方案 2026 年一季度 §3.2",
        # 不达标候选：备用侧结算清单行数 850 < 阈值 1000
        "CK-02,HM-02,INSURANCE,dr,med_ins_settle_dtl,biz_ts,row_count,1000,院内演练方案 2026 年一季度 §3.4",
        # 缺 biz_ts_column → 待补证据（字段缺失）；表名带 GB18030 生僻字
        f"CK-03,HM-03,INSURANCE,dr,医保前置机回执{RARE_CHAR}表,,max_ts,3,院内演练方案 2026 年一季度 §4.1",
        # 缺 threshold_value → 阈值未配置（不得判达标）
        "CK-04,HM-03,HIS,dr,his_patient_idx,biz_ts,max_ts,,院内演练方案 2026 年一季度 §4.2",
    ]
    content = "\n".join([header, *rows]) + "\n"
    # 以 GB18030 落盘：含 GBK 无法表示的生僻字，编码探测必须落到 gb18030
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content.encode("gb18030"))


def build_thresholds(path: Path) -> None:
    payload = {
        "source": "院内演练方案 2026 年一季度 §2（运行时输入，非仓库常量）",
        "batch_no": "SAMPLE-BATCH",
        "business_cutoff_at": "2026-03-18 09:53:00",
        "probe_timeout_s": 30,
        "probe_retry": 3,
        # Δ 与 ρ 由关键业务清单逐项给出；全局缺省值留空，用于演示「阈值未配置」路径
        "global_defaults": {},
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def build_snapshots(snap_dir: Path) -> None:
    snap_dir.mkdir(parents=True, exist_ok=True)

    # HIS 备用侧医嘱明细：末行不是最大时间戳，最大值在中间行（验证 max_ts 真算）
    lines = ["order_id,biz_ts,amount"]
    for idx, ts in enumerate(["2026-03-18 09:41:12", "2026-03-18 09:50:03", "2026-03-18 09:46:40"], start=1):
        lines.append(f"SAMPLE-ORDER-{idx:04d},{ts},{(idx * 37) % 500}.00")
    lines.append("SAMPLE-ORDER-0004,,120.00")  # 脏行：时间戳为空，算子须跳过并计数
    (snap_dir / "his_order_dtl.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")

    # 医保结算清单：行数 850 < 阈值 1000 → 不达标
    lines = ["settle_id,biz_ts,amount"]
    for idx in range(1, 851):
        lines.append(f"SAMPLE-SETTLE-{idx:05d},2026-03-18 09:{idx % 60:02d}:00,{(idx * 13) % 900}.00")
    (snap_dir / "med_ins_settle_dtl.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")

    # 患者索引快照：以 GBK 落盘，验证快照侧同样要走编码探测
    lines = ["patient_idx,biz_ts"]
    for idx in range(1, 6):
        lines.append(f"SAMPLE-IDX-{idx:04d},2026-03-18 09:{40 + idx:02d}:11")
    (snap_dir / "his_patient_idx.csv").write_bytes(("\n".join(lines) + "\n").encode("gbk"))


def main() -> None:
    build_manual(SAMPLES / "manual_drill.xlsx")
    build_checklist(SAMPLES / "checklist.csv")
    build_thresholds(SAMPLES / "thresholds.json")
    build_snapshots(SAMPLES / "snapshots")
    print(f"样例已生成：{SAMPLES}")


if __name__ == "__main__":
    main()
