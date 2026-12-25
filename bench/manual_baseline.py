# -*- coding: utf-8 -*-
"""人工口径基线脚本（task 6 · 独立实现）。

模拟演练现场的人工动作，**逐表打开快照 → 看最大时间戳 → 人工比阈值**：

* 本模块**不 import drcheck 的任何代码**（包括判定代码）——否则就不是基线；
  csv/json 解析、时间戳比较、结论装配全部独立实现；
* 对比口径与产品固定一致（task 6 要求）：同一批核查项、同一套阈值、
  同一份结论口径（达标 / 不达标 / 待补证据 / 阈值未配置）；
* 「待补证据」项在人工口径下**不出结论**，只挂起并列出原因
  （快照缺失 / 空表无可解析时间戳 / checksum 缺生产侧基准）——
  与产品判定内核的口径一致，不得静默判达标；
* 人工耗时基线：spec §1 现场现状「单次跨库比对约 40 分钟」为**经验推断 / 待实测**，
  按同批条数折算到每条；本脚本只测**机器耗时**作为次要参考，不得冒充人工耗时。
"""

from __future__ import annotations

import csv
import json
import time
from datetime import datetime
from pathlib import Path

# 人工口径结论词表（与产品六类结论中本样本会用到的四类一致）
PASS = "达标"
FAIL = "不达标"
MISSING = "待补证据"
NO_THRESHOLD = "阈值未配置"

# 院内导出常见时间戳格式（独立实现：人工看表时同样按这些格式读）
TS_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d")

# spec §1 现场现状：单次跨库比对约 40 分钟（经验推断 / 待实测，非实测数字）
HUMAN_BATCH_MINUTES = 40.0
HUMAN_BATCH_MINUTES_NOTE = "经验推断 / 待实测（来源：spec §1 现场现状「跨库比对一次约 40 分钟」）"


def _read_text(path: Path) -> str:
    """独立编码探测（utf-8 → gbk → gb18030），与人工「打开文件能读出中文」的口径一致。"""
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gbk", "gb18030"):
        if enc == "utf-8-sig":
            if raw.startswith(b"\xef\xbb\xbf"):
                return raw.decode("utf-8-sig")
            continue
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    raise ValueError(f"文件编码不可识别：{path}")


def _parse_ts(text: str) -> datetime | None:
    raw = (text or "").strip()
    if not raw:
        return None
    for fmt in TS_FORMATS:
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    return None


class ManualBaseline:
    """人工口径基线：逐表打开快照、看最大时间戳、人工比阈值。"""

    def __init__(self, sample_dir: Path) -> None:
        self.sample_dir = Path(sample_dir)
        self.tables_opened = 0        # 人工动作计数：打开快照次数
        self.max_ts_checked = 0       # 人工动作计数：看最大时间戳次数
        self.thresholds_compared = 0  # 人工动作计数：比阈值次数

    # ---- 读材料（独立解析，不经 drcheck.ingest） ----

    def _read_checklist(self) -> list[dict]:
        text = _read_text(self.sample_dir / "checklist.csv")
        rows = [row for row in csv.reader(text.splitlines()) if any(cell.strip() for cell in row)]
        header = [cell.strip() for cell in rows[0]]
        return [dict(zip(header, row)) for row in rows[1:]]

    def _read_thresholds(self) -> dict:
        return json.loads(_read_text(self.sample_dir / "thresholds.json"))

    def _open_snapshot(self, table: str) -> list[dict] | None:
        """人工动作：打开一张表快照。文件缺失返回 None（挂起，不猜）。"""
        path = self.sample_dir / "snapshots" / f"{table}.csv"
        if not path.exists():
            return None
        self.tables_opened += 1
        text = _read_text(path)
        rows = [row for row in csv.reader(text.splitlines())]
        header = [cell.strip() for cell in rows[0]]
        records: list[dict] = []
        for row in rows[1:]:
            if not any(cell.strip() for cell in row):
                continue  # 空行跳过（与人工翻页时跳过空行一致）
            records.append({header[i]: row[i] if i < len(row) else "" for i in range(len(header))})
        return records

    # ---- 单条判定（人工比阈值的口径，与产品判定规则同口径独立实现） ----

    def judge(self, item: dict, cutoff: datetime) -> dict:
        """对一条核查项出人工口径结论。"""
        metric = (item.get("metric") or "").strip().lower()
        table = (item.get("table_name") or "").strip()
        column = (item.get("biz_ts_column") or "").strip()
        threshold_raw = (item.get("threshold_value") or "").strip()
        result = {
            "check_item_id": item.get("check_item_id", ""),
            "manual_item_no": item.get("manual_item_no", ""),
            "verdict": MISSING,
            "observed_value": "",
            "threshold": threshold_raw,
            "reason": "",
        }

        if metric in ("max_ts", "checksum") and not column:
            result["reason"] = "清单缺业务时间戳列，人工无法绑定取数列，挂起待补"
            return result
        if metric not in ("max_ts", "row_count", "checksum", "exists"):
            result["reason"] = f"指标 {metric} 人工口径不认识，挂起待补"
            return result

        if metric != "checksum" and not threshold_raw:
            # exists 的阈值是「存在且非空」，不要求数值
            result["verdict"] = NO_THRESHOLD
            result["reason"] = "阈值未给出，人工不判达标，挂起"
            return result

        records = self._open_snapshot(table)
        if records is None:
            result["reason"] = f"快照 {table}.csv 未找到（单侧库缺表），人工挂起待补证据"
            return result

        if metric == "exists":
            self.thresholds_compared += 1
            # 实测值口径与产品判定一致：存在/空表 + 行数
            result["observed_value"] = f"{'存在' if records else '空表'}（{len(records)} 行）"
            if records:
                result["verdict"] = PASS
                result["reason"] = f"表 {table} 存在且非空"
            else:
                result["verdict"] = FAIL
                result["reason"] = f"表 {table} 存在但为空表"
            return result

        if metric == "row_count":
            self.thresholds_compared += 1
            count = len(records)
            try:
                threshold = float(threshold_raw)
            except ValueError:
                result["verdict"] = NO_THRESHOLD
                result["reason"] = "阈值不是数值，人工不判达标，挂起"
                return result
            result["observed_value"] = str(count)
            if count >= threshold:
                result["verdict"] = PASS
                result["reason"] = f"表 {table} 共 {count} 行，达到阈值 {threshold:g} 行"
            else:
                result["verdict"] = FAIL
                result["reason"] = f"表 {table} 共 {count} 行，缺口 {int(threshold) - count} 行"
            return result

        if metric == "checksum":
            # 人工口径：没有生产侧基准摘要可比，一律挂起待补证据（与产品一致）
            result["reason"] = f"checksum 缺生产侧基准（expected_checksum），人工挂起待补证据"
            return result

        # max_ts：人工动作 = 看该列最大时间戳 → 与业务截止时间比 → 人工比阈值
        self.max_ts_checked += 1
        values = [record.get(column, "") for record in records]
        best: datetime | None = None
        for value in values:
            parsed = _parse_ts(value)
            if parsed is not None and (best is None or parsed > best):
                best = parsed
        if best is None:
            result["reason"] = f"表 {table} 列 {column} 无可解析时间戳（空表或脏行），人工挂起待补证据"
            return result
        try:
            threshold = float(threshold_raw)
        except ValueError:
            result["verdict"] = NO_THRESHOLD
            result["reason"] = "阈值不是数值，人工不判达标，挂起"
            return result
        self.thresholds_compared += 1
        lag_minutes = max(0.0, (cutoff - best).total_seconds()) / 60.0
        result["observed_value"] = best.strftime("%Y-%m-%d %H:%M:%S")
        if lag_minutes <= threshold:
            result["verdict"] = PASS
            result["reason"] = f"最大时间戳较业务截止时间滞后 {lag_minutes:.2f} 分钟，不超过 {threshold:g} 分钟"
        else:
            result["verdict"] = FAIL
            result["reason"] = f"最大时间戳较业务截止时间滞后 {lag_minutes:.2f} 分钟，超过 {threshold:g} 分钟"
        return result

    # ---- 整批跑 ----

    def run(self) -> tuple[list[dict], float]:
        """逐条出人工口径结论；返回 (结果列表, 机器耗时秒)。"""
        started = time.perf_counter()
        thresholds = self._read_thresholds()
        cutoff = datetime.strptime(thresholds["business_cutoff_at"], "%Y-%m-%d %H:%M:%S")
        results = [self.judge(item, cutoff) for item in self._read_checklist()]
        elapsed_s = time.perf_counter() - started
        return results, elapsed_s

    def human_estimate(self, n_items: int) -> dict:
        """人工耗时基线折算：40 分钟/批（经验推断）按同批条数折算到每条。

        折算口径：spec §1 的「单次跨库比对约 40 分钟」对应一次完整跨库比对，
        与本基准样本同范围（3 库 9 表 12 时间戳列的一批核查项），故批次折算系数为 1，
        每条折算 = 40 分钟 / 条数。**经验推断 / 待实测**，不得写成已实测数字。
        """
        return {
            "batch_minutes": HUMAN_BATCH_MINUTES,  # 同批折算系数 1（见 docstring 口径）
            "per_item_seconds": HUMAN_BATCH_MINUTES * 60.0 / n_items if n_items else 0.0,
            "note": HUMAN_BATCH_MINUTES_NOTE,
            "basis": "spec §1 单次跨库比对约 40 分钟，按同批条数折算；非实测",
        }