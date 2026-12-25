# -*- coding: utf-8 -*-
"""主题令牌守门测试（对应 task 2：令牌先行 · 编译产物与令牌一致）。

锁住的是「样式不会悄悄跑偏」这件事：
* 令牌源必备角色齐全（主色 / 中性层 / 语义四色 / 焦点环 / 阴影三级 /
  字号阶梯 / 间距栅格 / 圆角 / 动效四档）；
* ``theme/theme.qss`` 里的每一个色值、每一个字号、每一个像素长度都来自令牌
  （除 0 / 1px / 100%），不允许裸值；
* 样式表覆盖主要控件，焦点态与禁用态齐备，空态 / 错态 / 忙碌态都有对应样式；
* 编译可重复：同一份令牌编译两次产物逐字节一致。
"""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
THEME = ROOT / "theme" / "theme.qss"
TOKENS = ROOT / "design-system" / "tokens.json"

HEX_RE = re.compile(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b")
PX_RE = re.compile(r"(\d+)px")
FONT_SIZE_RE = re.compile(r"font-size:\s*(\d+px)")
EMOJI_RE = re.compile("[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF\U00002B00-\U00002BFF]")

# UI_BASELINE §8.1 要求 theme.qss 覆盖的控件（这里取的是本产品真用到的）
REQUIRED_CONTROLS = [
    "QWidget",
    "QMainWindow",
    "QDialog",
    "QLabel",
    "QPushButton",
    "QToolButton",
    "QLineEdit",
    "QPlainTextEdit",
    "QComboBox",
    "QSpinBox",
    "QCheckBox",
    "QRadioButton",
    "QTableView",
    "QHeaderView",
    "QTreeView",
    "QListWidget",
    "QTabBar",
    "QTabWidget",
    "QScrollBar",
    "QToolTip",
    "QProgressBar",
    "QStatusBar",
    "QToolBar",
    "QDockWidget",
    "QSplitter",
    "QMenu",
    "QMessageBox",
    "QGroupBox",
]

# 需要同时具备焦点态与禁用态的可交互控件
FOCUS_DISABLED = [
    "QPushButton",
    "QToolButton",
    "QLineEdit",
    "QComboBox",
    "QCheckBox",
    "QTableView",
]


def _load_compile_theme():
    spec = importlib.util.spec_from_file_location(
        "compile_theme", ROOT / "scripts" / "compile_theme.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


compile_theme = _load_compile_theme()


@pytest.fixture(scope="module")
def tokens():
    return compile_theme.load_tokens(TOKENS)


@pytest.fixture(scope="module")
def qss():
    return THEME.read_text(encoding="utf-8")


def _token_values(tokens, group):
    return {compile_theme.unwrap(v) for v in tokens[group].values()}


def _palette_values(tokens, mode):
    return {compile_theme.unwrap(v) for v in tokens["palette"][mode].values()}


def test_tokens_cover_required_roles(tokens):
    palette = tokens["palette"]["light"]
    for role in (
        "primary",
        "on-primary",
        "bg",
        "surface",
        "surface-muted",
        "border",
        "text",
        "text-secondary",
        "text-placeholder",
        "success",
        "danger",
        "warning",
        "info",
        "muted-status",
        "ring",
        "shadow-1",
        "shadow-2",
        "shadow-3",
    ):
        assert role in palette, "缺少令牌角色：{}".format(role)
    assert set(tokens["palette"]) == {"light", "dark"}
    assert len(_token_values(tokens, "size")) >= 15
    assert len(_token_values(tokens, "space")) >= 8
    assert len(_token_values(tokens, "radius")) >= 4
    durations = {k for k in tokens["motion"] if k.startswith("dur-")}
    assert durations == {"dur-1", "dur-2", "dur-3", "dur-4"}


def test_qss_has_no_bare_colors(qss, tokens):
    allowed = _palette_values(tokens, "light") | _palette_values(tokens, "dark")
    bare = {h for h in HEX_RE.findall(qss) if h not in allowed}
    assert not bare, "样式表里出现不属于令牌的裸色值：{}".format(sorted(bare))


def test_qss_font_sizes_come_from_tokens(qss, tokens):
    allowed = _token_values(tokens, "size")
    sizes = set(FONT_SIZE_RE.findall(qss))
    assert sizes, "样式表里没有字号声明"
    assert sizes <= allowed, "出现令牌之外的字号：{}".format(sorted(sizes - allowed))


def test_qss_lengths_come_from_tokens(qss, tokens):
    allowed = (
        _token_values(tokens, "size")
        | _token_values(tokens, "space")
        | _token_values(tokens, "radius")
    ) | {"0px", "1px"}  # UI_BASELINE：只允许 0 / 1px / 100% 三类例外
    lengths = {px + "px" for px in PX_RE.findall(qss)}
    assert lengths <= allowed, "出现令牌之外的像素长度：{}".format(sorted(lengths - allowed))


def test_qss_covers_required_controls(qss):
    missing = [
        c
        for c in REQUIRED_CONTROLS
        if not re.search(re.escape(c) + r"(?![A-Za-z0-9_])", qss)
    ]
    assert not missing, "theme.qss 未覆盖控件：{}".format(missing)


def test_qss_has_focus_and_disabled_states(qss):
    for selector in FOCUS_DISABLED:
        assert selector + ":focus" in qss, "缺少焦点态：{}".format(selector)
        assert selector + ":disabled" in qss, "缺少禁用态：{}".format(selector)


def test_qss_has_empty_error_and_busy_states(qss):
    assert "#EmptyStateFrame" in qss
    assert "#ErrorStateFrame" in qss
    assert '[busy="true"]' in qss


def test_qss_has_no_emoji(qss):
    assert not EMOJI_RE.findall(qss)


def test_compile_is_reproducible(tokens):
    first = compile_theme.render(tokens, "light")
    second = compile_theme.render(tokens, "light")
    assert first == second
    assert compile_theme.render(tokens, "light") == THEME.read_text(encoding="utf-8")


def test_dark_mode_compiles_and_differs(tokens, qss):
    dark = compile_theme.render(tokens, "dark")
    assert dark != qss
    assert "{{" not in dark


def test_reduced_motion_profile_zeroes_durations(tokens):
    full = compile_theme.resolve_motion(tokens, False)
    reduced = compile_theme.resolve_motion(tokens, True)
    assert all(reduced[k] == "0ms" for k in reduced if k.startswith("dur-"))
    assert reduced["offset-press"] == "0px"
    assert full["dur-3"] != reduced["dur-3"]


def test_theme_check_command_passes():
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "compile_theme.py"), "--check"],
        capture_output=True,
        text=True,
        # 子进程统一 UTF-8 输出、父进程按 UTF-8 解码：
        # 避免 Windows 默认 GBK 解码子进程中文输出触发 reader 线程 UnicodeDecodeError
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"},
    )
    assert result.returncode == 0, result.stdout + result.stderr
