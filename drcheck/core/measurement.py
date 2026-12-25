# -*- coding: utf-8 -*-
"""统一内部结构 Measurement（spec §2）。

三种取数形态（文件投递 / 只读 SQL / 正式接口读）必须产出同一个 Measurement：
逐字段相等的 conformance 测试（task 33）锁住这条契约；
仅 `tool_name` 允许因路径不同而不同（该字段即为此而存在）。
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Measurement:
    """一次取数动作的产出：实测值 + 证据行 + 来源四元组 + 调用元数据。"""

    item_no: str
    """手册条目号（权威锚）。"""

    check_item_id: str
    """关键业务清单的核查项编号。"""

    observed_value: str
    """实测值（时间戳 / 行数 / 校验和 / 状态文本）。"""

    measured_at: str
    """实测时刻，格式 %Y-%m-%d %H:%M:%S。"""

    source: str
    """来源四元组：system.env.table.column。"""

    evidence_lines: list[str] = field(default_factory=list)
    """证据行：system.env.table.column@行号，可反查原始行。"""

    sql_text: str = ""
    """取数 SQL 原文（文件/接口路径为空串）。"""

    latency_ms: int = 0
    """本次取数耗时（毫秒）。"""

    tool_name: str = ""
    """取数工具/适配名：三形态 conformance 比对中唯一允许不同的字段。"""

    env: str = ""
    """环境标识（dr / prod）：DR 与 HIS 两侧不跨环境混用。"""

    def comparison_key(self) -> tuple:
        """conformance 比对键：除 tool_name 外全部字段。"""
        return (
            self.item_no,
            self.check_item_id,
            self.observed_value,
            self.measured_at,
            self.source,
            tuple(self.evidence_lines),
            self.sql_text,
            self.latency_ms,
            self.env,
        )
