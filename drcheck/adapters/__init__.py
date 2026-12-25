# -*- coding: utf-8 -*-
"""院内只读适配层（M5）。

asset_ledger  —— 资产台账只读 HTTP：系统属于哪套灾备、落在哪个环境、责任科室；
interface_monitor —— 接口监测只读 HTTP：医保前置机最近一次回执时间、错误码与报文条数；
sql_adapter   —— 跨库只读 SQL（task 31）：CheckItem → 统一 Measurement；
file_delivery —— 文件投递只读适配（task 33）：快照 csv + CheckItem → 统一 Measurement；
permission_export —— 无权限项的申请清单导出（task 30）；
dialects      —— PG / MySQL / ODBC 方言差异隔离（task 26）。

三种取数形态（文件投递 / 只读 SQL / 正式接口读）必须产出同一个 Measurement
（core/measurement.py），逐字段一致性由 tests/test_conformance.py 锁住；
仅 tool_name 允许因路径不同而不同。

凭据一律从环境变量读（ASSET_LEDGER_TOKEN / INTERFACE_MONITOR_TOKEN /
DR_DB_DSN / HIS_DB_DSN 等，连接池见 exec/readonly_pool.py），
缺项报「缺凭据」并列出变量名，不静默改连本地替身；替身只出现在测试数据层。
"""

from __future__ import annotations

from .file_delivery import TOOL_NAME as FILE_DELIVERY_TOOL_NAME
from .file_delivery import FileDeliveryAdapter
from .sql_adapter import E_METRIC_UNKNOWN
from .sql_adapter import TOOL_NAME as SQL_READONLY_TOOL_NAME
from .sql_adapter import ReadOnlySqlAdapter
from .sql_adapter import generate_readonly_sql

__all__ = [
    "E_METRIC_UNKNOWN",
    "FILE_DELIVERY_TOOL_NAME",
    "FileDeliveryAdapter",
    "ReadOnlySqlAdapter",
    "SQL_READONLY_TOOL_NAME",
    "generate_readonly_sql",
]