# -*- coding: utf-8 -*-
"""结构化日志（JSON 行）。

口径（task 45）：
* 每条日志一行 JSON，字段含：时刻 ts / 级别 level / 模块 module / 批次号 batch_no /
  核查项 id check_item_id / 错误码 error_code / 耗时 elapsed_ms / 消息 msg；
* **日志不落凭据与患者可识别明细**：已知凭据环境变量的值、
  `password=xxx` / `token: xxx` 一类模式在落盘前一律掩码为 ***；
* 明细进日志文件（logs/，发布前清理），摘要进数据库与报告（见 run_summary.py）。
"""

from __future__ import annotations

import json
import logging
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

# 批次上下文：由 batch_context() 注入，日志格式化时自动带出
_BATCH_CONTEXT: ContextVar[dict[str, Any]] = ContextVar("drcheck_batch_context", default={})

# 凭据类环境变量名：其值一旦出现在日志文本中即掩码（不落明文）
SECRET_ENV_NAMES: tuple[str, ...] = (
    "DR_DB_DSN",
    "HIS_DB_DSN",
    "ITSM_API_TOKEN",
    "LLM_API_KEY",
    "ASSET_LEDGER_TOKEN",
    "INTERFACE_MONITOR_TOKEN",
)

# 通用口令模式：password=xxx / token: xxx / secret：xxx 等
_SECRET_PATTERN_RE = re.compile(
    r"(?i)\b(password|passwd|pwd|token|api[_-]?key|secret)\b(\s*[:=]\s*)(\S+)"
)
# DSN 里的口令段：scheme://user:password@host —— 只掩口令段，保留主机便于排障
_DSN_PASSWORD_RE = re.compile(r"(?i)(://[^:/\s]+:)([^@\s]+)(@)")


def mask_secret(text: str) -> str:
    """把文本中可能出现凭据明文的部分掩码为 ***。"""
    if not text:
        return text
    masked = text
    # 1) 当前进程环境里真实凭据的值，逐字替换
    for name in SECRET_ENV_NAMES:
        value = os.environ.get(name, "")
        if len(value) >= 4 and value in masked:
            masked = masked.replace(value, "***")
    # 2) DSN 口令段
    masked = _DSN_PASSWORD_RE.sub(r"\1***\3", masked)
    # 3) 通用口令模式
    masked = _SECRET_PATTERN_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}***", masked)
    return masked


@contextmanager
def batch_context(**fields: Any) -> Iterator[None]:
    """在一批取数/判定动作外包裹批次上下文（batch_no / check_item_id / error_code / elapsed_ms）。"""
    token = _BATCH_CONTEXT.set({**_BATCH_CONTEXT.get(), **{k: v for k, v in fields.items() if v is not None}})
    try:
        yield
    finally:
        _BATCH_CONTEXT.reset(token)


class JsonLineFormatter(logging.Formatter):
    """把日志记录渲染为一行 JSON（时刻/级别/模块/批次上下文/掩码后的消息）。"""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created).strftime("%Y-%m-%d %H:%M:%S"),
            "level": record.levelname,
            "module": record.name,
            "msg": mask_secret(record.getMessage()),
        }
        for key, value in _BATCH_CONTEXT.get().items():
            payload[key] = value
        if record.exc_info:
            payload["exc"] = mask_secret(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False)


def setup_logging(log_dir: Path | None = None, *, level: int = logging.INFO) -> logging.Logger:
    """初始化 drcheck 日志器：文件走 JSON 行，终端走人类可读单行。

    log_dir 缺省为当前工作目录下 logs/；发布前清理由 task 16 负责。
    """
    logger = logging.getLogger("drcheck")
    logger.setLevel(level)
    logger.propagate = False
    # 重复调用（测试里常见）不叠加 handler
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()

    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(log_dir / "drcheck.log", encoding="utf-8")
        file_handler.setFormatter(JsonLineFormatter())
        logger.addHandler(file_handler)

    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(logging.Formatter("[%(levelname)s] %(name)s: %(message)s"))
    logger.addHandler(stream_handler)
    return logger


def get_logger(component: str) -> logging.Logger:
    """取子日志器：drcheck.<component>。未 setup 时也有兜底 handler，不炸调用方。"""
    logger = logging.getLogger(f"drcheck.{component}")
    if not logger.handlers and not logging.getLogger("drcheck").handlers:
        setup_logging(None)
    return logger
