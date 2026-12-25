# -*- coding: utf-8 -*-
"""令牌取数口：颜色 / 字号 / 间距 / 圆角 / 字体栈的唯一来源。

``theme/theme.qss`` 负责控件自绘部分（静态样式）；但表格 delegate 要画状态圆点、
数值列要换等宽字体，这两处必须在代码里取色取字体 —— 取数口只有本模块，
**代码里不得出现裸色值与裸字号**（见 docs/DESIGN.md §2、§5）。

真源是 ``design-system/tokens.json``；QSS 是它编译出来的运行时产物。
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from PySide6.QtGui import QColor, QFont

ROOT = Path(__file__).resolve().parents[2]
TOKENS_PATH = ROOT / "design-system" / "tokens.json"
QSS_PATH = ROOT / "theme" / "theme.qss"
DARK_QSS_PATH = ROOT / "theme" / "dark" / "theme.qss"


def _unwrap(node):
    """取 DTCG 节点的 ``$value``；普通标量原样返回。"""
    if isinstance(node, dict) and "$value" in node:
        return node["$value"]
    return node


@lru_cache(maxsize=1)
def load_tokens() -> dict:
    """读取令牌源（进程内缓存一次）。"""
    return json.loads(TOKENS_PATH.read_text(encoding="utf-8"))


def color(role: str, mode: str = "light") -> QColor:
    """按角色取色，例如 ``color("success")``、``color("text-secondary")``。"""
    palette = load_tokens()["palette"][mode]
    if role not in palette:
        raise KeyError("令牌里没有这个颜色角色：{}".format(role))
    return QColor(str(_unwrap(palette[role])))


def color_hex(role: str, mode: str = "light") -> str:
    """按角色取色值（供 SVG 渲染时替换 ``currentColor``）。"""
    return color(role, mode).name()


def _px(group: str, name: str) -> int:
    raw = str(_unwrap(load_tokens()[group][name]))
    return int(round(float(raw.rstrip("px"))))


def size_px(name: str) -> int:
    """尺寸令牌取值（px → int），如 ``size_px("row-h")``。"""
    return _px("size", name)


def space_px(name: str) -> int:
    """间距令牌取值（px → int）。"""
    return _px("space", name)


def radius_px(name: str) -> int:
    """圆角令牌取值（px → int）。"""
    return _px("radius", name)


def font_stack(group: str) -> list[str]:
    """字体栈拆分：``font_stack("mono-stack")`` → 字体族列表。"""
    raw = str(_unwrap(load_tokens()["font"][group]))
    return [part.strip().strip('"') for part in raw.split(",") if part.strip()]


def mono_font(base: QFont | None = None) -> QFont:
    """等宽字体。

    Qt 没有 ``font-variant-numeric: tabular-nums``，数字等宽改由等宽字体族承载
    （见 docs/DESIGN.md §5）；字号沿用基底字体，不另写裸字号。
    """
    font = QFont(base) if base is not None else QFont()
    font.setFamilies(font_stack("mono-stack"))
    font.setStyleHint(QFont.StyleHint.Monospace, QFont.StyleStrategy.PreferAntialias)
    return font


def sans_font(base: QFont | None = None) -> QFont:
    """中文系统字体栈（不联网加载）。"""
    font = QFont(base) if base is not None else QFont()
    font.setFamilies(font_stack("sans-stack"))
    font.setStyleHint(QFont.StyleHint.SansSerif, QFont.StyleStrategy.PreferAntialias)
    return font


def apply_stylesheet(app, mode: str = "light") -> None:
    """装载运行时唯一样式文件 ``theme/theme.qss``（深色变体在 theme/dark/）。"""
    path = DARK_QSS_PATH if mode == "dark" else QSS_PATH
    app.setStyleSheet(path.read_text(encoding="utf-8"))
