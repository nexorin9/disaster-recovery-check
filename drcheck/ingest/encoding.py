# -*- coding: utf-8 -*-
"""文本编码探测与读取。

顺序固定为 utf-8-sig → utf-8 → gbk → gb18030，且可由调用方覆盖。
现场真实文件以 GBK / GB18030 居多（老厂商导出的清单与快照），
GB18030 必须排在最后兜底：GBK 解不出的四字节序列只有它能还原。
"""

from __future__ import annotations

import codecs
from pathlib import Path

from ..core.errors import DrcheckError

ENCODING_CANDIDATES: tuple[str, ...] = ("utf-8-sig", "utf-8", "gbk", "gb18030")


def detect_encoding(raw: bytes, candidates: tuple[str, ...] = ENCODING_CANDIDATES) -> str:
    """按候选顺序返回第一个能严格解码的编码名。"""
    if raw.startswith(codecs.BOM_UTF8):
        return "utf-8-sig"
    for enc in candidates:
        if enc == "utf-8-sig":
            continue
        try:
            raw.decode(enc)
        except UnicodeDecodeError:
            continue
        return enc
    raise DrcheckError(
        "E_FILE_UNDECODABLE",
        "文件编码不在可识别范围内",
        detail=f"候选编码：{' / '.join(candidates)}",
    )


def read_text(path: Path, candidates: tuple[str, ...] = ENCODING_CANDIDATES) -> tuple[str, str]:
    """读取文本并返回 (文本, 实际使用的编码)。"""
    if not path.exists():
        raise DrcheckError("E_FILE_MISSING", f"文件不存在：{path}")
    raw = path.read_bytes()
    encoding = detect_encoding(raw, candidates)
    return raw.decode(encoding), encoding
