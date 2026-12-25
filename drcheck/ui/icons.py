# -*- coding: utf-8 -*-
"""Lucide SVG 图标：把 ``icons/`` 下的 SVG 渲染成 QIcon。

**emoji 不得作图标**（emoji 是「像 demo」的最强信号）：图标位一律走本模块。
SVG 里用 ``currentColor`` 占位，渲染时按令牌角色替换为具体色值，
因此图标颜色同样受令牌约束。
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import QByteArray, QSize, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

from . import theme

ICON_DIR = theme.ROOT / "icons"

# 高分屏倍率：图标按 2 倍渲染再按 1 倍交付，避免发虚
_DEVICE_PIXEL_RATIO = 2


@lru_cache(maxsize=256)
def icon(name: str, role: str = "text-secondary", size: int = 16) -> QIcon:
    """按名称取图标；``role`` 是令牌里的颜色角色名。"""
    path: Path = ICON_DIR / "{}.svg".format(name)
    if not path.exists():
        raise FileNotFoundError("缺少图标资源：{}".format(path))
    svg = path.read_text(encoding="utf-8").replace("currentColor", theme.color_hex(role))
    renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
    if not renderer.isValid():
        raise ValueError("图标 SVG 不可解析：{}".format(path.name))

    edge = size * _DEVICE_PIXEL_RATIO
    pixmap = QPixmap(QSize(edge, edge))
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    renderer.render(painter)
    painter.end()
    pixmap.setDevicePixelRatio(_DEVICE_PIXEL_RATIO)
    return QIcon(pixmap)


def icon_path(name: str) -> Path:
    """图标源文件路径（供测试与文档引用）。"""
    return ICON_DIR / "{}.svg".format(name)


def available_icons() -> list[str]:
    """列出已落盘的图标名（排序后返回）。"""
    return sorted(p.stem for p in ICON_DIR.glob("*.svg"))
