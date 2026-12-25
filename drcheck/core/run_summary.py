# -*- coding: utf-8 -*-
"""单批运行摘要。

让演练负责人在窗口关掉之后仍能说清「这批查了什么、成了几条、挂了几条、为什么挂」：
* 明细（每一步 SQL、每次模型调用）进结构化日志文件（logs/，发布前清理）；
* 摘要进数据库与报告（本模块产出 RunSummary，落盘 out/summary.json 并可由 CLI 打印）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class RunSummary:
    """一批次跑完后的运行摘要。"""

    batch_no: str
    started_at: str
    ended_at: str
    elapsed_ms: int
    total_check_items: int
    verdict_counts: dict[str, int] = field(default_factory=dict)
    pending_evidence_count: int = 0
    threshold_unset_count: int = 0
    regression_count: int = 0
    ticket_count: int = 0
    failure_distribution: dict[str, int] = field(default_factory=dict)
    issues: list[str] = field(default_factory=list)
    out_file: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "batch_no": self.batch_no,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "elapsed_ms": self.elapsed_ms,
            "total_check_items": self.total_check_items,
            "verdict_counts": dict(self.verdict_counts),
            "pending_evidence_count": self.pending_evidence_count,
            "threshold_unset_count": self.threshold_unset_count,
            "regression_count": self.regression_count,
            "ticket_count": self.ticket_count,
            "failure_distribution": dict(self.failure_distribution),
            "issues": list(self.issues),
            "out_file": self.out_file,
        }

    def save_json(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return path

    def render_text(self) -> str:
        """CLI 打印口径：与 `drcheck.cli batch` 的运行摘要一致。"""
        lines = [
            "灾备切换核查 · 批次运行摘要",
            f"  批次号        ：{self.batch_no}",
            f"  核查项总数    ：{self.total_check_items}",
            f"  端到端耗时    ：{self.elapsed_ms / 1000.0:.2f} 秒",
            "  结论分布      ："
            + "  ".join(f"{name} {value}" for name, value in self.verdict_counts.items() if value),
            f"  挂起（待补证据）：{self.pending_evidence_count} 项",
            f"  阈值未配置    ：{self.threshold_unset_count} 项",
            f"  退步项        ：{self.regression_count} 项",
            f"  工单数        ：{self.ticket_count} 张",
        ]
        if self.failure_distribution:
            lines.append(
                "  失败分布      ："
                + "  ".join(f"{code} {count}" for code, count in self.failure_distribution.items())
            )
        if self.issues:
            lines.append("  解析提示：")
            for issue in self.issues:
                lines.append(f"    - {issue}")
        lines.append(f"  结论表        ：{self.out_file}")
        return "\n".join(lines)
