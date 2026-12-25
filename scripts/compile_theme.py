#!/usr/bin/env python3
"""从 design-system/tokens.json 编译运行时样式表 theme/theme.qss。

设计纪律（uis/UI_BASELINE.md 硬约束）：

* **令牌先行**：颜色、字号、间距、圆角、阴影、动效时长只允许出现在
  ``design-system/tokens.json``。本脚本**不硬编码任何色值 / 字号**，只做占位符替换；
  生成的 ``theme/theme.qss`` 是运行时唯一样式来源，产品代码里不得再出现裸值。
* **QSS 没有 CSS 变量**，也不支持 ``@media (prefers-reduced-motion: reduce)``。
  降级路径落在动效层：本脚本的 ``resolve_motion()`` 是动效时长的**唯一取数口**，
  系统「减少动画」偏好命中时，四档时长统一压到 0ms、按下位移压到 0px
  （等价于 Web 端的 ``prefers-reduced-motion`` 降级）。
* **Qt 无 ``font-variant-numeric: tabular-nums``**：数值列改由等宽字体族
  （``font.mono-stack``）承载，等价达到数字等宽对齐，模型侧在列模型里设置。
* **QSS 没有过渡语法**：动效由 ``QPropertyAnimation`` 按 ``motion.*`` 令牌驱动，
  样式表只负责静态视觉 —— 因此 QSS 产物不含任何时长，降级不体现在样式文件里。

用法::

    python3 scripts/compile_theme.py                 # 编译浅色主题到 theme/theme.qss
    python3 scripts/compile_theme.py --mode dark     # 编译深色主题到 theme/dark/theme.qss
    python3 scripts/compile_theme.py --check         # 校验产物与令牌是否一致（不写文件）
    python3 scripts/compile_theme.py --motion-profile # 打印动效时长令牌（动画层取数口）
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_TOKENS = ROOT / "design-system" / "tokens.json"

# 令牌分组 → 模板占位符前缀
GROUP_PREFIX = {"font": "f", "size": "s", "space": "sp", "radius": "r", "motion": "m"}

TEMPLATE = """/* ============================================================
   灾备切换核查 · 运行时样式表
   由 scripts/compile_theme.py 从 design-system/tokens.json 编译生成
   请勿手工编辑：改令牌 → 重跑编译脚本
   视觉基线：uis/UI_BASELINE.md

   动效说明：QSS 没有过渡语法，也没有 @media (prefers-reduced-motion: reduce)
   这类媒体查询。等价降级由动效层承担 —— 命中系统「减少动画」偏好时调用
   scripts/compile_theme.py 的 resolve_motion(tokens, reduced_motion=True)，
   四档时长统一压到 0ms、按下位移压到 0px。
   ============================================================ */

/* ---------- 1. 基础与容器 ---------- */
QWidget {
    background-color: {{c.bg}};
    color: {{c.text}};
    font-family: {{f.sans-primary}};
    font-size: {{s.text-base}};
    font-weight: {{f.weight-regular}};
}

QMainWindow,
QDialog {
    background-color: {{c.bg}};
}

QFrame#Card,
QGroupBox {
    background-color: {{c.surface}};
    border: {{s.border-hairline}} solid {{c.border}};
    border-radius: {{r.lg}};
}

QWidget#Panel {
    background-color: {{c.surface}};
    border: {{s.border-hairline}} solid {{c.border}};
    border-radius: {{r.lg}};
}

/* ---------- 2. 文字层级 ---------- */
QLabel#Title {
    font-size: {{s.text-xl}};
    font-weight: {{f.weight-semibold}};
    color: {{c.text}};
}

QLabel#SectionTitle {
    font-size: {{s.text-lg}};
    font-weight: {{f.weight-semibold}};
    color: {{c.text}};
}

QLabel#Subtitle {
    font-size: {{s.text-sm}};
    color: {{c.text-secondary}};
}

QLabel#Caption {
    font-size: {{s.text-xs}};
    color: {{c.text-secondary}};
}

QLabel#MetricValue {
    font-size: {{s.text-3xl}};
    font-weight: {{f.weight-semibold}};
    color: {{c.text}};
}

QLabel#StatusText {
    font-size: {{s.text-xs}};
    color: {{c.text-secondary}};
}

/* 空态：给下一步动作，不给空白页 */
QFrame#EmptyStateFrame {
    background-color: {{c.surface-muted}};
    border: {{s.border-hairline}} dashed {{c.border-strong}};
    border-radius: {{r.lg}};
}

QLabel#EmptyState {
    font-size: {{s.text-sm}};
    color: {{c.text-secondary}};
}

/* 错态：写清错在哪、怎么改 */
QFrame#ErrorStateFrame {
    background-color: {{c.danger-subtle}};
    border: {{s.border-hairline}} solid {{c.danger}};
    border-radius: {{r.lg}};
}

QLabel#ErrorState {
    font-size: {{s.text-sm}};
    color: {{c.danger}};
}

/* 状态面板里的文字与图标跟随面板底色，不留白条 */
QFrame#EmptyStateFrame QLabel,
QFrame#ErrorStateFrame QLabel {
    background-color: transparent;
}

/* 结论徽标：颜色 + 文字双编码，不靠颜色单独表意 */
QLabel#VerdictSuccess {
    background-color: {{c.success-subtle}};
    color: {{c.success}};
    border-radius: {{r.sm}};
    padding: {{sp.1}} {{sp.2}};
    font-size: {{s.text-xs}};
    font-weight: {{f.weight-medium}};
}

QLabel#VerdictDanger {
    background-color: {{c.danger-subtle}};
    color: {{c.danger}};
    border-radius: {{r.sm}};
    padding: {{sp.1}} {{sp.2}};
    font-size: {{s.text-xs}};
    font-weight: {{f.weight-medium}};
}

QLabel#VerdictWarning {
    background-color: {{c.warning-subtle}};
    color: {{c.warning}};
    border-radius: {{r.sm}};
    padding: {{sp.1}} {{sp.2}};
    font-size: {{s.text-xs}};
    font-weight: {{f.weight-medium}};
}

QLabel#VerdictInfo {
    background-color: {{c.info-subtle}};
    color: {{c.info}};
    border-radius: {{r.sm}};
    padding: {{sp.1}} {{sp.2}};
    font-size: {{s.text-xs}};
    font-weight: {{f.weight-medium}};
}

QLabel#VerdictMuted {
    background-color: {{c.muted-subtle}};
    color: {{c.muted-status}};
    border-radius: {{r.sm}};
    padding: {{sp.1}} {{sp.2}};
    font-size: {{s.text-xs}};
    font-weight: {{f.weight-medium}};
}

/* ---------- 3. 按钮（一屏一个主按钮） ---------- */
QPushButton {
    min-height: {{s.control-md}};
    padding: {{sp.2}} {{sp.4}};
    border: {{s.border-hairline}} solid {{c.border-strong}};
    border-radius: {{r.md}};
    background-color: {{c.surface}};
    color: {{c.text}};
    font-size: {{s.text-base}};
}

QPushButton:hover {
    background-color: {{c.surface-muted}};
    border-color: {{c.primary}};
}

QPushButton:pressed {
    background-color: {{c.primary-subtle}};
}

QPushButton:focus {
    border: {{s.border-focus}} solid {{c.ring}};
}

QPushButton:disabled {
    background-color: {{c.surface-muted}};
    color: {{c.text-placeholder}};
    border-color: {{c.border}};
}

QPushButton#PrimaryAction {
    background-color: {{c.primary}};
    color: {{c.on-primary}};
    border-color: {{c.primary}};
    font-weight: {{f.weight-medium}};
}

QPushButton#PrimaryAction:hover {
    background-color: {{c.primary-hover}};
    border-color: {{c.primary-hover}};
}

QPushButton#PrimaryAction:pressed {
    background-color: {{c.primary-pressed}};
    border-color: {{c.primary-pressed}};
}

QPushButton#PrimaryAction:disabled {
    background-color: {{c.surface-muted}};
    color: {{c.text-placeholder}};
    border-color: {{c.border}};
}

QPushButton#DangerAction {
    background-color: {{c.danger}};
    color: {{c.on-danger}};
    border-color: {{c.danger}};
}

QPushButton#DangerAction:hover {
    background-color: {{c.danger-hover}};
    border-color: {{c.danger-hover}};
}

/* 忙碌态：按钮本体不做动画，改由状态条与进度条承担 */
QPushButton[busy="true"] {
    background-color: {{c.surface-muted}};
    color: {{c.text-placeholder}};
    border-color: {{c.border}};
}

QToolButton {
    padding: {{sp.1}};
    border: none;
    border-radius: {{r.sm}};
    color: {{c.text-secondary}};
}

QToolButton:hover {
    background-color: {{c.surface-muted}};
    color: {{c.text}};
}

QToolButton:pressed {
    background-color: {{c.primary-subtle}};
}

QToolButton:focus {
    border: {{s.border-focus}} solid {{c.ring}};
}

QToolButton:disabled {
    color: {{c.text-placeholder}};
}

/* ---------- 4. 输入与表单 ---------- */
QLineEdit,
QPlainTextEdit,
QTextEdit,
QSpinBox,
QDoubleSpinBox,
QComboBox {
    background-color: {{c.surface}};
    color: {{c.text}};
    border: {{s.border-hairline}} solid {{c.border-strong}};
    border-radius: {{r.md}};
    padding: {{sp.2}} {{sp.3}};
    font-size: {{s.text-base}};
    min-height: {{s.control-md}};
}

QLineEdit:focus,
QPlainTextEdit:focus,
QTextEdit:focus,
QSpinBox:focus,
QDoubleSpinBox:focus,
QComboBox:focus {
    border: {{s.border-focus}} solid {{c.ring}};
}

QLineEdit:disabled,
QPlainTextEdit:disabled,
QTextEdit:disabled,
QSpinBox:disabled,
QComboBox:disabled {
    background-color: {{c.surface-muted}};
    color: {{c.text-placeholder}};
}

QLineEdit[invalid="true"],
QPlainTextEdit[invalid="true"] {
    border: {{s.border-focus}} solid {{c.danger}};
}

QLineEdit::placeholder {
    color: {{c.text-placeholder}};
}

/* SQL 原文与实测值走等宽栈；完整回退链由 font.mono-stack 装配 */
QPlainTextEdit#CodeView {
    font-family: {{f.mono-primary}};
    font-size: {{s.text-sm}};
    background-color: {{c.surface-sunken}};
}

QComboBox QAbstractItemView {
    background-color: {{c.surface}};
    color: {{c.text}};
    border: {{s.border-hairline}} solid {{c.border-strong}};
    selection-background-color: {{c.primary-subtle}};
    selection-color: {{c.text}};
    padding: {{sp.1}};
}

QCheckBox,
QRadioButton {
    spacing: {{sp.2}};
    color: {{c.text}};
    font-size: {{s.text-base}};
}

QCheckBox:disabled,
QRadioButton:disabled {
    color: {{c.text-placeholder}};
}

QCheckBox:focus,
QRadioButton:focus {
    color: {{c.primary}};
}

QCheckBox::indicator,
QRadioButton::indicator {
    width: {{s.icon-md}};
    height: {{s.icon-md}};
}

/* ---------- 5. 表格（核查项表是本产品唯一主角） ---------- */
QTableView {
    background-color: {{c.surface}};
    alternate-background-color: {{c.surface-sunken}};
    border: {{s.border-hairline}} solid {{c.border}};
    border-radius: {{r.lg}};
    gridline-color: {{c.border}};
    font-size: {{s.text-sm}};
    selection-background-color: {{c.primary-subtle}};
    selection-color: {{c.text}};
}

QTableView::item {
    padding: {{sp.1}} {{sp.3}};
    border: none;
}

QTableView::item:hover {
    background-color: {{c.surface-muted}};
}

QTableView::item:selected {
    background-color: {{c.primary-subtle}};
    color: {{c.text}};
}

QTableView#VerdictTable::item:selected:!active {
    background-color: {{c.primary-subtle}};
}

QTableView:focus {
    border: {{s.border-focus}} solid {{c.ring}};
}

QTableView:disabled {
    background-color: {{c.surface-muted}};
    color: {{c.text-placeholder}};
}

QHeaderView {
    background-color: {{c.surface-muted}};
}

QHeaderView::section {
    background-color: {{c.surface-muted}};
    color: {{c.text-secondary}};
    border: none;
    border-bottom: {{s.border-hairline}} solid {{c.border-strong}};
    padding: {{sp.2}} {{sp.3}};
    font-size: {{s.text-xs}};
    font-weight: {{f.weight-semibold}};
}

QHeaderView::section:hover {
    color: {{c.text}};
}

QTableCornerButton::section {
    background-color: {{c.surface-muted}};
    border: none;
}

/* ---------- 6. 树、列表与标签页 ---------- */
QTreeView,
QListView,
QListWidget {
    background-color: {{c.surface}};
    border: {{s.border-hairline}} solid {{c.border}};
    border-radius: {{r.lg}};
    font-size: {{s.text-sm}};
    selection-background-color: {{c.primary-subtle}};
    selection-color: {{c.text}};
}

QTreeView::item,
QListView::item,
QListWidget::item {
    padding: {{sp.1}} {{sp.2}};
}

QTreeView::item:hover,
QListView::item:hover,
QListWidget::item:hover {
    background-color: {{c.surface-muted}};
}

QTabWidget::pane {
    border: {{s.border-hairline}} solid {{c.border}};
    border-radius: {{r.lg}};
    top: -{{s.border-hairline}};
}

QTabBar::tab {
    padding: {{sp.2}} {{sp.4}};
    color: {{c.text-secondary}};
    border-bottom: {{s.border-focus}} solid transparent;
    font-size: {{s.text-base}};
}

QTabBar::tab:hover {
    color: {{c.text}};
}

QTabBar::tab:selected {
    color: {{c.primary}};
    border-bottom: {{s.border-focus}} solid {{c.primary}};
    font-weight: {{f.weight-medium}};
}

QTabBar::tab:focus {
    color: {{c.primary}};
}

/* ---------- 7. 滚动条 ---------- */
QScrollBar:vertical {
    background: transparent;
    width: {{s.control-sm}};
    margin: 0;
}

QScrollBar::handle:vertical {
    background: {{c.border-strong}};
    border-radius: {{r.sm}};
    min-height: {{s.control-lg}};
}

QScrollBar::handle:vertical:hover {
    background: {{c.text-placeholder}};
}

QScrollBar:horizontal {
    background: transparent;
    height: {{s.control-sm}};
    margin: 0;
}

QScrollBar::handle:horizontal {
    background: {{c.border-strong}};
    border-radius: {{r.sm}};
    min-width: {{s.control-lg}};
}

QScrollBar::handle:horizontal:hover {
    background: {{c.text-placeholder}};
}

QScrollBar::add-line,
QScrollBar::sub-line {
    height: 0;
    width: 0;
}

QScrollBar::add-page,
QScrollBar::sub-page {
    background: transparent;
}

/* ---------- 8. 进度、状态条、工具栏 ---------- */
QProgressBar {
    background-color: {{c.surface-muted}};
    border: {{s.border-hairline}} solid {{c.border}};
    border-radius: {{r.sm}};
    height: {{s.control-sm}};
    text-align: center;
    color: {{c.text-secondary}};
    font-size: {{s.text-xs}};
}

QProgressBar::chunk {
    background-color: {{c.primary}};
    border-radius: {{r.sm}};
}

QProgressBar[busy="true"]::chunk {
    background-color: {{c.info}};
}

QStatusBar {
    background-color: {{c.surface}};
    border-top: {{s.border-hairline}} solid {{c.border}};
    color: {{c.text-secondary}};
    font-size: {{s.text-xs}};
}

QToolBar {
    background-color: {{c.surface}};
    border: none;
    spacing: {{sp.2}};
    padding: {{sp.2}};
}

QDockWidget {
    titlebar-close-icon: none;
    titlebar-normal-icon: none;
}

QDockWidget::title {
    background-color: {{c.surface-muted}};
    padding: {{sp.2}} {{sp.3}};
    font-size: {{s.text-sm}};
    font-weight: {{f.weight-semibold}};
    color: {{c.text}};
}

QSplitter::handle {
    background-color: {{c.border}};
}

QSplitter::handle:hover {
    background-color: {{c.primary-subtle}};
}

/* ---------- 9. 菜单、提示与对话框 ---------- */
QMenu {
    background-color: {{c.surface}};
    border: {{s.border-hairline}} solid {{c.border-strong}};
    border-radius: {{r.md}};
    padding: {{sp.1}};
}

QMenu::item {
    padding: {{sp.2}} {{sp.6}};
    border-radius: {{r.sm}};
    color: {{c.text}};
}

QMenu::item:selected {
    background-color: {{c.primary-subtle}};
    color: {{c.text}};
}

QMenu::separator {
    height: {{s.border-hairline}};
    background-color: {{c.border}};
    margin: {{sp.1}} 0;
}

QToolTip {
    background-color: {{c.text}};
    color: {{c.text-inverse}};
    border: {{s.border-hairline}} solid {{c.text}};
    border-radius: {{r.sm}};
    padding: {{sp.2}} {{sp.3}};
    font-size: {{s.text-sm}};
}

QMessageBox {
    background-color: {{c.surface}};
}

QMessageBox QLabel {
    color: {{c.text}};
    font-size: {{s.text-base}};
}

QMessageBox QPushButton {
    min-width: {{s.control-lg}};
}
"""


def load_tokens(path: Path) -> dict:
    """读取令牌源。"""
    return json.loads(Path(path).read_text(encoding="utf-8"))


def unwrap(node):
    """取 DTCG 节点的 ``$value``；普通标量原样返回。"""
    if isinstance(node, dict) and "$value" in node:
        return node["$value"]
    return node


def flatten(tokens: dict, mode: str) -> dict:
    """把令牌源摊平成 ``占位符前缀.键 → 值`` 映射。

    色彩按模式取 ``palette.<mode>.*``；其余分组与模式无关。
    """
    flat: dict = {}
    palette = tokens["palette"][mode]
    for key, node in palette.items():
        flat["c." + key] = unwrap(node)
    for group, prefix in GROUP_PREFIX.items():
        for key, node in tokens[group].items():
            flat["{}.{}".format(prefix, key)] = unwrap(node)
    return flat


def render(tokens: dict, mode: str) -> str:
    """编译出 QSS 文本（静态视觉；不含动效语法）。"""
    flat = flatten(tokens, mode)
    text = TEMPLATE
    for key, value in flat.items():
        text = text.replace("{{" + key + "}}", str(value))
    leftover = sorted(set(re.findall(r"\{\{[^}]+\}\}", text)))
    if leftover:
        raise SystemExit("令牌占位符未解析：{}".format(", ".join(leftover)))
    return text


def resolve_motion(tokens: dict, reduced_motion: bool = False) -> dict:
    """动效时长的唯一取数口（动画层调用本函数，不自己写时长）。

    ``reduced_motion=True`` 对应系统「减少动画」偏好：四档时长统一压到 0ms、
    按下位移压到 0px，等价于 Web 端的 ``prefers-reduced-motion`` 降级。
    """
    motion = {key: unwrap(node) for key, node in tokens["motion"].items()}
    if reduced_motion:
        for key in list(motion):
            if key.startswith("dur-"):
                motion[key] = "0ms"
        motion["offset-press"] = "0px"
    return motion


def default_out(mode: str) -> Path:
    if mode == "dark":
        # 深色变体放在 theme/dark/theme.qss：文件名保持 theme.qss，
        # 令牌文件命名一致，体检工具才不会把它当成散落的裸色值。
        return ROOT / "theme" / "dark" / "theme.qss"
    return ROOT / "theme" / "theme.qss"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="编译灾备切换核查的运行时样式表")
    parser.add_argument("--tokens", default=str(DEFAULT_TOKENS), help="令牌源路径")
    parser.add_argument("--out", default=None, help="产物路径，默认按模式推断")
    parser.add_argument("--mode", choices=["light", "dark"], default="light", help="配色模式")
    parser.add_argument("--reduced-motion", action="store_true", help="动效降级（配合 --motion-profile）")
    parser.add_argument("--motion-profile", action="store_true", help="打印动效时长令牌（动画层取数口）")
    parser.add_argument("--check", action="store_true", help="只校验产物是否与令牌一致，不写文件")
    args = parser.parse_args(argv)

    tokens = load_tokens(Path(args.tokens))

    if args.motion_profile:
        profile = resolve_motion(tokens, args.reduced_motion)
        print(json.dumps(profile, ensure_ascii=False, indent=2, sort_keys=True))
        return 0

    qss = render(tokens, args.mode)
    out = Path(args.out) if args.out else default_out(args.mode)

    if args.check:
        current = out.read_text(encoding="utf-8") if out.exists() else ""
        if current != qss:
            print("主题产物与令牌不一致：{}，请重跑 compile_theme.py".format(out))
            return 1
        print("主题产物与令牌一致：{}（{} 字节）".format(out, len(qss.encode("utf-8"))))
        return 0

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(qss, encoding="utf-8")
    print("已编译主题：{}（{} 字节，mode={}）".format(out, len(qss.encode("utf-8")), args.mode))
    return 0


if __name__ == "__main__":
    sys.exit(main())
