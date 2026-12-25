# -*- coding: utf-8 -*-
"""文件投递取数适配（task 33 · 取数形态一「文件投递」）。

读表快照（snapshot csv）+ CheckItem → 统一 Measurement（九字段齐全）。
实测值与证据行一律由 verify/operators 的确定性算子产出（与判定路径
verify/verdict.py 的口径完全一致：max_ts 回指最大值所在行、row_count 回指末行、
checksum 取列摘要、exists 判存在且非空）；本适配**不改 ingest 任何既有行为**，
竖切回归（tests/test_vertical_slice.py）保持绿。

tool_name 固定为 ``file_delivery``——三形态一致性比对（tests/test_conformance.py）
中唯一允许因路径不同的字段即为此而存在。sql_text 缺省为空串（measurement.py 约定：
文件/接口路径为空串）；一致性测试可注入同一份只读 SQL 基准，保证 comparison_key
逐字段可比（口径在测试内注明）。
"""

from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path
from typing import Any

from ..core.errors import DrcheckError
from ..core.logging_setup import get_logger
from ..core.measurement import Measurement
from ..exec.step_ledger import StepLedger, mask_secret
from ..ingest.checklist_reader import CheckItem
from ..ingest.snapshot_reader import read_snapshot
from ..verify.evidence import EntityRef
from ..verify.operators import op_checksum, op_exists, op_max_ts, op_row_count
from .sql_adapter import E_METRIC_UNKNOWN, METRIC_CHECKSUM, METRIC_EXISTS, METRIC_MAX_TS, METRIC_ROW_COUNT

TOOL_NAME = "file_delivery"
"""文件投递路径的 tool_name。"""


class FileDeliveryAdapter:
    """文件投递取数适配：快照目录 + 清单行 → 统一 Measurement。"""

    def __init__(
        self,
        snapshot_dir: Path,
        *,
        measured_at: str | None = None,
        latency_ms: int | None = None,
        ledger: StepLedger | None = None,
    ) -> None:
        """
        :param snapshot_dir: 投送目录下的快照子目录（snapshots/，表名命名 csv）。
        :param measured_at: 注入的实测时刻；缺省取当前时刻。
        :param latency_ms: 注入的耗时（毫秒）；缺省实测（不足 1ms 记 1ms）。
        :param ledger: 可选步骤账：每步落 SQL 原文（缺省空）/ 入参 / 首行 / 耗时 / 证据行。
        """
        self._snapshot_dir = Path(snapshot_dir)
        self._measured_at = measured_at
        self._latency_ms = latency_ms
        self._ledger = ledger
        self._logger = get_logger("file_delivery")

    # ---- 单条取数 ----

    def measure(
        self,
        item: CheckItem,
        *,
        sql_text: str = "",
        measured_at: str | None = None,
        latency_ms: int | None = None,
    ) -> Measurement:
        """对一条 CheckItem 从快照取数并产出统一 Measurement。

        :param sql_text: 该事实对应的只读 SQL 基准（缺省空串，见模块 docstring）。
        :raises DrcheckError: 快照缺失 E_SNAPSHOT_MISSING；指标未登记 E_METRIC_UNKNOWN；
            max_ts / checksum 缺列 E_FIELD_MISSING（不猜列、不补默认值）。
        """
        metric = (item.metric or "").strip().lower()
        if metric not in (METRIC_MAX_TS, METRIC_ROW_COUNT, METRIC_CHECKSUM, METRIC_EXISTS):
            raise DrcheckError(
                E_METRIC_UNKNOWN,
                f"核查项 {item.check_item_id} 的取数指标未登记：{item.metric!r}",
                detail="仅支持 max_ts / row_count / checksum / exists；在关键业务清单补齐指标后重跑。",
            )
        table = read_snapshot(self._snapshot_dir, item.table_name)
        column = (item.biz_ts_column or "").strip()
        # row_count / exists 针对整张表，证据行列位记 *（与 verdict.py 口径一致）
        evidence_column = column if metric in (METRIC_MAX_TS, METRIC_CHECKSUM) else "*"
        ref = EntityRef(item.system_code, item.env, item.table_name, evidence_column)

        started = time.perf_counter()
        if metric == METRIC_MAX_TS:
            if not column:
                raise DrcheckError(
                    "E_FIELD_MISSING",
                    f"清单第 {item.row_no} 行缺 biz_ts_column，指标 max_ts 无法绑定取数列",
                    detail="在关键业务清单补齐业务时间戳列后重跑；补齐前该项只判「待补证据」，不得判达标。",
                )
            result = op_max_ts(table, column, ref)
            observed = result.value.strftime("%Y-%m-%d %H:%M:%S") if result.value is not None else ""
        elif metric == METRIC_ROW_COUNT:
            result = op_row_count(table, ref)
            observed = str(int(result.value))
        elif metric == METRIC_CHECKSUM:
            if not column:
                raise DrcheckError(
                    "E_FIELD_MISSING",
                    f"清单第 {item.row_no} 行缺 biz_ts_column，指标 checksum 无法绑定取数列",
                    detail="在关键业务清单补齐业务时间戳列后重跑；补齐前该项只判「待补证据」，不得判达标。",
                )
            result = op_checksum(table, column, ref)
            observed = "" if result.value is None else str(result.value)
        else:  # METRIC_EXISTS
            result = op_exists(table, ref)
            observed = "存在" if bool(result.value) else "空表"
        elapsed_ms = (time.perf_counter() - started) * 1000.0

        stamp = measured_at or self._measured_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if latency_ms is not None:
            resolved_latency = int(latency_ms)
        elif self._latency_ms is not None:
            resolved_latency = int(self._latency_ms)
        else:
            resolved_latency = max(1, int(round(elapsed_ms)))

        measurement = Measurement(
            item_no=item.manual_item_no,
            check_item_id=item.check_item_id,
            observed_value=observed,
            measured_at=stamp,
            source=f"{item.system_code}.{item.env}.{item.table_name}.{evidence_column}",
            evidence_lines=[result.evidence],
            sql_text=sql_text or "",
            latency_ms=resolved_latency,
            tool_name=TOOL_NAME,
            env=item.env,
        )
        self._record(item, measurement, result, resolved_latency)
        return measurement

    # ---- 批量取数（顺序稳定、结果可复现） ----

    def measure_batch(
        self,
        items: list[CheckItem],
        **kwargs: Any,
    ) -> list[Measurement]:
        """批量取数：按 check_item_id 排序后逐条取数（与只读 SQL 路径同口径）。"""
        ordered = sorted(items, key=lambda it: it.check_item_id)
        return [self.measure(it, **kwargs) for it in ordered]

    # ---- 内部 ----

    def _record(self, item: CheckItem, measurement: Measurement, result: Any, latency_ms: int) -> None:
        """步骤账留痕（R4 可追溯）：文件路径无 SQL 原文，sql_text 记空串（约定）。"""
        if self._ledger is None:
            return
        self._ledger.record(
            check_item_id=item.check_item_id,
            sql_text=measurement.sql_text,
            params={"env": measurement.env, "metric": item.metric, "table": item.table_name},
            first_row=result.value if isinstance(result.value, (str, int, float, bool)) else str(result.value),
            elapsed_ms=float(latency_ms),
            operator=TOOL_NAME,
            evidence_lines=measurement.evidence_lines,
        )
        # 日志只落掩码后的定位信息，不落凭据与患者可识别明细
        self._logger.debug(
            "文件投递取数完成：核查项 %s，指标 %s，证据行 %s",
            mask_secret(item.check_item_id),
            item.metric,
            mask_secret(";".join(measurement.evidence_lines)),
        )