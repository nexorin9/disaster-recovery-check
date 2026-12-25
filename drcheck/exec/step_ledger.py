# -*- coding: utf-8 -*-
"""步骤级执行账（M2/M4 审计链）。

演练结论要交给检查组，必须能逐条回放「这一步查了什么、用什么参数、返回了第一行
什么、耗时多久、谁操作的、证据行在哪」。本模块是 R4 可追溯判定的数据底座，也是
工单证据行的来源。

硬规则：
* **凭据不入账**：入参只记参数名与脱敏值，连接串与口令一律不入账；
  提示词只存哈希与结构摘要（摘要经掩码与不透明串清洗，原文不落盘）；
* **可回放**：按批次顺序重放步骤账，能还原每一核查项的取数链路；
* **可导出**：支持导出单批次审计包（结构化文本 + csv）；
* 数据结构与后续 state/store.py 的 step_ledger 表对齐（STEP_FIELDS 常量 +
  dataclass），存储对接由主 Agent 后续完成，本模块不改 state/ 目录。

持久化为文件级 JSONL（每步一行 JSON），可加载重放。
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

# 步骤账字段契约（与 state/store.py 的 step_ledger 表对齐；id 20 完整性判定、
# id 46 整场回放均复用本常量）：六项留痕 + 步骤序号 + 核查项 id + 时刻 + 提示词摘要
STEP_FIELDS = (
    "step_no",            # 步骤序号（批次内单调递增）
    "check_item_id",      # 关联核查项 id
    "sql_text",           # SQL 原文（经白名单校验的只读语句）
    "params",             # 入参：只记参数名与脱敏值
    "first_row",          # 结果首行
    "elapsed_ms",         # 耗时（毫秒）
    "operator",           # 操作者
    "evidence_lines",     # 证据行（system_code.env.table.column@行号）
    "recorded_at",        # 时刻
    "prompt_sha256",      # 提示词哈希（原文不落盘）
    "prompt_summary",     # 提示词结构摘要（掩码后）
)

# 视为凭据的参数名关键字（命中即整值掩码为 ***）
_SECRET_KEY_PARTS = (
    "password", "passwd", "pwd", "secret", "token", "credential",
    "dsn", "conn", "api_key", "apikey", "private",
)

# DSN 中的 user:password@ 段
_DSN_PASSWORD_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.\-]*)://([^:/\s@]+):([^@\s]+)@")
# key=value / key: value 形式的口令赋值
_SECRET_ASSIGN_RE = re.compile(
    r"(?i)\b(password|passwd|pwd|secret|token|api[_\-]?key|access[_\-]?key|credential|dsn|connection[_\-]?string|conn[_\-]?str)\b(\s*[:=]\s*)(\S+)"
)
# 不透明长串（长度 ≥12 的字母数字/符号串）：提示词摘要中一律视为疑似凭据
_OPAQUE_TOKEN_RE = re.compile(r"[A-Za-z0-9_\-/+=]{12,}")


def mask_secret(text: str) -> str:
    """把文本中的口令 / DSN 凭据段 / token 掩码为 ***。

    覆盖三种形态：
    * ``postgresql://user:pass@host/db`` → ``postgresql://user:***@host/db``；
    * ``password=xxx`` / ``token: xxx`` 等赋值 → ``password=***``；
    * 其余原样返回。
    """
    if not text:
        return text or ""
    masked = _DSN_PASSWORD_RE.sub(lambda m: f"{m.group(1)}://{m.group(2)}:***@", text)
    masked = _SECRET_ASSIGN_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}***", masked)
    return masked


def mask_param_value(key: str, value: object) -> str:
    """入参脱敏：凭据类参数名整值掩码；其余值做掩码清洗后入账。"""
    k = str(key).lower().replace("-", "_")
    if any(part in k for part in _SECRET_KEY_PARTS):
        return "***"
    return mask_secret(str(value))


def scrub_prompt_summary(prompt: str, limit: int = 160) -> str:
    """提示词结构摘要：先掩码凭据赋值，再把不透明长串清洗为 ***，最后截断。

    摘要只用于审计定位，不复述提示词原文中的任何凭据形态内容。
    """
    if not prompt:
        return ""
    cleaned = mask_secret(prompt)
    cleaned = _OPAQUE_TOKEN_RE.sub("***", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:limit]


@dataclass
class LedgerStep:
    """一步执行账。字段与 STEP_FIELDS 一一对应，可 JSON 序列化、可比较（重放核对）。"""

    step_no: int
    check_item_id: str
    sql_text: str
    params: dict[str, str]
    first_row: object  # dict / str / None，JSON 可序列化
    elapsed_ms: float
    operator: str
    evidence_lines: list[str]
    recorded_at: str
    prompt_sha256: str = ""
    prompt_summary: str = ""

    def to_dict(self) -> dict:
        return {name: getattr(self, name) for name in STEP_FIELDS}

    @classmethod
    def from_dict(cls, data: dict) -> "LedgerStep":
        known = {name: data.get(name) for name in STEP_FIELDS}
        return cls(
            step_no=int(known["step_no"] or 0),
            check_item_id=str(known["check_item_id"] or ""),
            sql_text=str(known["sql_text"] or ""),
            params=dict(known["params"] or {}),
            first_row=known["first_row"],
            elapsed_ms=float(known["elapsed_ms"] or 0.0),
            operator=str(known["operator"] or ""),
            evidence_lines=list(known["evidence_lines"] or []),
            recorded_at=str(known["recorded_at"] or ""),
            prompt_sha256=str(known["prompt_sha256"] or ""),
            prompt_summary=str(known["prompt_summary"] or ""),
        )


class StepLedger:
    """批次步骤账：内存记录 + JSONL 持久化 + 审计包导出 + 顺序回放。"""

    def __init__(self, batch_no: str = "", env: str = "") -> None:
        self.batch_no = batch_no
        self.env = env
        self._steps: list[LedgerStep] = []

    # ---- 写入 ----

    def record(
        self,
        *,
        check_item_id: str,
        sql_text: str,
        params: dict | None = None,
        first_row: object = None,
        elapsed_ms: float,
        operator: str,
        evidence_lines: list[str] | None = None,
        prompt: str = "",
        recorded_at: str | None = None,
    ) -> LedgerStep:
        """记一步。入参经 mask_param_value 脱敏、提示词只存哈希与摘要后才入账。"""
        stamp = recorded_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        masked_params = {str(k): mask_param_value(k, v) for k, v in (params or {}).items()}
        step = LedgerStep(
            step_no=len(self._steps) + 1,
            check_item_id=check_item_id,
            sql_text=sql_text,
            params=masked_params,
            first_row=first_row,
            elapsed_ms=float(elapsed_ms),
            operator=operator,
            evidence_lines=list(evidence_lines or []),
            recorded_at=stamp,
            prompt_sha256=hashlib.sha256((prompt or "").encode("utf-8")).hexdigest(),
            prompt_summary=scrub_prompt_summary(prompt or ""),
        )
        self._steps.append(step)
        return step

    # ---- 读取与回放 ----

    @property
    def steps(self) -> list[LedgerStep]:
        return list(self._steps)

    def steps_for(self, check_item_id: str) -> list[LedgerStep]:
        return [s for s in self._steps if s.check_item_id == check_item_id]

    def replay(self) -> list[LedgerStep]:
        """按批次顺序重放：返回按 step_no 升序的步骤列表（id 46 整场回放据此装配）。"""
        return sorted(self._steps, key=lambda s: s.step_no)

    def fetch_chains(self) -> dict[str, list[LedgerStep]]:
        """还原每一核查项的取数链路：check_item_id → 有序步骤列表。"""
        chains: dict[str, list[LedgerStep]] = {}
        for step in self.replay():
            chains.setdefault(step.check_item_id, []).append(step)
        return chains

    # ---- 持久化（JSONL） ----

    def to_jsonl_text(self) -> str:
        return "".join(
            json.dumps(step.to_dict(), ensure_ascii=False, sort_keys=True) + "\n" for step in self._steps
        )

    def save_jsonl(self, path: Path) -> int:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.to_jsonl_text(), encoding="utf-8")
        return len(self._steps)

    @classmethod
    def load_jsonl(cls, path: Path, batch_no: str = "", env: str = "") -> "StepLedger":
        ledger = cls(batch_no=batch_no, env=env)
        text = Path(path).read_text(encoding="utf-8")
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            ledger._steps.append(LedgerStep.from_dict(json.loads(line)))
        return ledger

    # ---- 审计包导出（结构化文本 + csv） ----

    def export_audit_package(self, out_dir: Path, batch_no: str | None = None) -> tuple[Path, Path]:
        """导出单批次审计包：audit.txt（结构化文本）+ audit.csv。

        导出内容只来自已脱敏的步骤账，凭据明文不入任何导出文件。
        """
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        batch = batch_no if batch_no is not None else self.batch_no
        txt_path = out_dir / "audit.txt"
        csv_path = out_dir / "audit.csv"

        lines = [
            "# 灾备切换核查 批次审计包",
            f"batch_no: {batch}",
            f"env: {self.env}",
            f"generated_at: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            f"step_count: {len(self._steps)}",
            "",
        ]
        for step in self.replay():
            lines.append(f"--- STEP {step.step_no} ---")
            lines.append(f"check_item_id: {step.check_item_id}")
            lines.append(f"sql: {step.sql_text}")
            lines.append(f"params: {json.dumps(step.params, ensure_ascii=False)}")
            lines.append(f"first_row: {json.dumps(step.first_row, ensure_ascii=False, default=str)}")
            lines.append(f"elapsed_ms: {step.elapsed_ms}")
            lines.append(f"operator: {step.operator}")
            lines.append(f"evidence_lines: {';'.join(step.evidence_lines)}")
            lines.append(f"recorded_at: {step.recorded_at}")
            lines.append(f"prompt_sha256: {step.prompt_sha256}")
            lines.append(f"prompt_summary: {step.prompt_summary}")
            lines.append("")
        txt_path.write_text("\n".join(lines), encoding="utf-8")

        with open(csv_path, "w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(list(STEP_FIELDS))
            for step in self.replay():
                row = []
                for name in STEP_FIELDS:
                    value = step.to_dict()[name]
                    if isinstance(value, (dict, list)):
                        value = json.dumps(value, ensure_ascii=False)
                    row.append(value)
                writer.writerow(row)
        return txt_path, csv_path
