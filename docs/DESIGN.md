# 灾备切换核查 · 视觉基线与设计令牌

> 运行时唯一样式来源是 `theme/theme.qss`；它的唯一真源是 `design-system/tokens.json`。
> 改样式只改令牌 → 重跑 `python3 scripts/compile_theme.py`，**不要**手改 QSS。

---

## 0. 选型包改写说明

`design-system/selection/` 是选型工具生成的**原始选型包**（仅作改写基准，不是运行时令牌源）。
按 `uis/UI_BASELINE.md` 做了三处改写：

| 选型包原值 | 问题 | 改写后 |
|---|---|---|
| 正文 `Playfair Display` 衬线体 + `@import` 联网加载 Google Fonts | 院内网出不去，衬线体不适合核查类密排表格 | 中文系统字体栈，不联网加载（见 §5） |
| 语义色 `#DC2626` / `#16A34A` / `#2563EB` | 对比度不足，且与「达标 / 不达标 / 待补证据 / 未核验」不对口 | UI_BASELINE 语义四色（见 §2） |
| 只有品牌色与基础间距 | 缺字号阶梯、间距栅格、圆角三级、阴影三级、动效四档 | 按 UI_BASELINE 补齐（见 §2、§6） |

---

## 1. 令牌源与编译链

```
design-system/tokens.json          # 唯一真源：颜色/字号/间距/圆角/阴影/动效
        │  scripts/compile_theme.py
        ├──► theme/theme.qss        # 浅色，运行时加载
        ├──► theme/dark/theme.qss   # 深色，跟随系统配色偏好
        └──► resolve_motion()       # 动效时长令牌（动画层取数口，含「减少动画」降级）
```

| 命令 | 作用 |
|---|---|
| `python3 scripts/compile_theme.py` | 编译浅色主题到 `theme/theme.qss` |
| `python3 scripts/compile_theme.py --mode dark` | 编译深色主题到 `theme/dark/theme.qss` |
| `python3 scripts/compile_theme.py --check` | 校验产物与令牌一致（CI 守门，不写文件） |
| `python3 scripts/compile_theme.py --motion-profile [--reduced-motion]` | 打印动效时长令牌 |

守门测试：`pytest tests/test_theme.py`（12 条），锁住「色值 / 字号 / 像素长度全部来自令牌」「控件与七态齐备」「编译可重复」。

---

## 2. 令牌表

### 2.1 色彩（`palette.light`，深色见 `palette.dark`）

| 角色 | 浅色 | 用途 |
|---|---|---|
| `primary` | `#1E3A5F` | 信任藏青：主按钮、选中态、焦点环 |
| `primary-hover` / `primary-pressed` | `#162C49` / `#0F2138` | 主按钮悬停 / 按下 |
| `primary-subtle` | `#E8EDF3` | 选中行底色、菜单悬停底色 |
| `on-primary` | `#FFFFFF` | 主色上的文字（对比度 11.5:1） |
| `bg` | `#F7F8F8` | 页面背景（比纯白柔和） |
| `surface` | `#FFFFFF` | 卡片、表格底 |
| `surface-muted` | `#EFF2F4` | 表头底、次级面板 |
| `surface-sunken` | `#F1F4F6` | 斑马行底、SQL 代码视图底 |
| `border` / `border-strong` | `#E3E7EA` / `#C9D2D9` | 分隔线 / 控件描边 |
| `text` | `#1A1F24` | 主文字（不用纯黑） |
| `text-secondary` | `#5B6670` | 说明、时间、来源、耗时 |
| `text-placeholder` | `#98A2AC` | 仅占位与禁用态 |
| `ring` | `#1E3A5F` | 焦点环 |

### 2.2 语义四色（状态专用，不得挪作装饰）

| 语义 | 色值 | 底色 | 对应产品结论 |
|---|---|---|---|
| `success` | `#067647` | `#E7F5EE` | **达标** |
| `danger` | `#B42318` | `#FCEDEA` | **不达标**（必须处理） |
| `warning` | `#B54708` | `#FDF3E7` | **待补证据** / **阈值未配置** |
| `info` | `#175CD3` | `#EAF1FD` | **未核验** / 说明 |
| `muted-status` | `#5B6670` | `#EFF2F4` | **不适用** / 尚未判定（灰阶，不占语义位） |

四色在白底上的对比度均 ≥ 5.4:1（正文 4.5:1、图形 3:1 均达标）。
**颜色不单独承载含义**：每个状态同时给「圆点 + 文字」，色觉障碍用户靠文字也能读懂。

### 2.3 字号阶梯（基数 14，界面密度高于内容站）

| 令牌 | 值 | 用途 |
|---|---|---|
| `size.text-2xs` | 11px | 辅助标记、单位 |
| `size.text-xs` | 12px | 表头、标签、状态条 |
| `size.text-sm` | 13px | 表格正文、紧凑列表 |
| `size.text-base` | 14px | 正文、表单、按钮 |
| `size.text-lg` | 16px | 区块标题 |
| `size.text-xl` | 20px | 页面内小节标题 |
| `size.text-2xl` | 26px | 页面主标题 |
| `size.text-3xl` | 32px | 概览数字（不达标项计数） |

行高：标题 1.25、正文 1.5、表格 1.35；字重只用 400 / 500 / 600（700 以上中文会糊）。

### 2.4 间距、圆角、阴影

| 组 | 令牌 | 值 |
|---|---|---|
| 间距（4 为基数，8 为主格） | `space.1` … `space.10` | 4 / 8 / 12 / 16 / 20 / 24 / 32 / 40 px |
| 圆角（三级） | `radius.sm` / `md` / `lg` / `xl` / `pill` | 4 / 6 / 8 / 12 / 999 px |
| 阴影（三级） | `shadow-1` / `2` / `3` | 卡片 / 浮层 / 模态 |
| 结构尺寸 | `row-h` 36 / `header-h` 40 / `control-md` 36 / `cell-pad-x` 12 | px |
| 核查项表列宽 | `col-item-no` 110 / `col-observed` 200 / `col-evidence` 330 / `col-verdict` 130 | px |
| 状态圆点 | `dot` 10 | px |
| 抽屉与状态面板 | `drawer-w` 320 / `state-w` 560 / `state-min-w` 420 | px |

> 列宽、圆点直径、面板宽度同样走令牌：界面代码里除 `0` / `1px` / `100%` 外不出现裸值。

### 2.5 代码侧取数口（`drcheck/ui/theme.py`）

QSS 负责控件自绘部分，但两处必须在代码里取色取字体：

| 场景 | 取数口 | 说明 |
|---|---|---|
| 表格状态圆点 | `theme.color("success" / "danger" / "warning" / "muted-status" / "info")` | 结论 → 语义色的映射在 `drcheck/ui/delegates.py` 的 `VERDICT_ROLE` |
| 等宽数值列 | `theme.mono_font()` | 装配 `font.mono-stack` 全链（QSS 只写首选族 `Consolas`） |
| 字号 / 间距 / 圆角 | `theme.size_px()` / `theme.space_px()` / `theme.radius_px()` | 代码里不写裸 px |

**取数口只有一个**：`design-system/tokens.json`。`theme/theme.qss` 是它编译出的运行时产物，
`drcheck/ui/theme.py` 是它在 Python 侧的同一个入口 —— 改样式只改令牌，重跑
`python3 scripts/compile_theme.py`，不要手改 QSS，也不要在 Python 里写死色值。

图标同理：`drcheck/ui/icons.py` 把 `icons/*.svg` 里的 `currentColor` 替换成令牌色值后渲染成 `QIcon`，
**emoji 不得作图标**。

---

## 3. 控件基线

| 控件 | 基线 | 关键状态 |
|---|---|---|
| 按钮 `QPushButton` | 高 36px、圆角 6px、水平内边距 16px | 默认 / 悬停 / 按下 / 焦点 / 禁用 / 忙碌（`[busy="true"]`） |
| 主按钮 `#PrimaryAction` | 藏青底、白字、字重 500 | **一屏只允许一个**；禁用时退化为灰底灰字 |
| 危险按钮 `#DangerAction` | `danger` 底 | 仅用于「清空批次 / 删除批次」等破坏性动作 |
| 输入框 `QLineEdit` | 高 36px、圆角 6px、描边 `border-strong` | 焦点 2px 藏青环；`[invalid="true"]` 2px `danger` 环；禁用灰底 |
| 下拉 `QComboBox` | 同输入框 | 弹出列表选中行用 `primary-subtle` |
| 表格 `QTableView` | 行高 36px、表头 40px、`text-sm` 正文、斑马行 | 表头粘性固定（由 `QHeaderView` 实现）、行悬停 `surface-muted`、选中行 `primary-subtle`、焦点 2px 环 |
| 表头 `QHeaderView::section` | `surface-muted` 底、`text-secondary` 字、12px、字重 600 | 悬停转 `text` |
| 状态圆点 + 文字 | 12px 徽标（`#VerdictSuccess` 等），圆角 4px，内边距 4×8px | 颜色 + 文字双编码 |
| 空态 `#EmptyStateFrame` | 虚线描边、`surface-muted` 底、圆角 8px | 必须给下一步动作文案 |
| 错态 `#ErrorStateFrame` | `danger-subtle` 底、`danger` 描边 | 必须写清错在哪、怎么改 |
| 进度 `QProgressBar` | 高 32px、圆角 4px、`primary` 填充 | `[busy="true"]` 换 `info` 色 |
| 滚动条 `QScrollBar` | 宽 32px、handle `border-strong`、悬停 `text-placeholder` | — |
| 抽屉 `QDockWidget` | 标题条 `surface-muted` 底、13px 半粗 | 步骤回放抽屉用 |
| 状态条 `QStatusBar` | `surface` 底、上边框 hairline、12px 次要文字 | 批次计数与耗时 |

**表格是本产品的主角**：中间核查项表占最大视觉权重；左侧手册条目树为次级灰；右侧步骤回放抽屉默认收起。底部只留**一个**主按钮「确认并生成整改工单」。

---

## 4. 焦点可见与禁用态规则

1. **焦点必须可见**：所有可交互控件的 `:focus` 用 2px `ring` 描边（等价 `outline: 2px solid var(--ring); outline-offset: 2px`）。Qt 不区分 `:focus-visible`，由代码在键盘导航时提升，鼠标点击不额外描边。
2. **禁写 `outline: none`**：QSS 全文无 `outline: none`；任何控件缺焦点样式视为未完成。
3. **禁用态不靠变灰了事**：禁用态同时降饱和（`surface-muted` 底 + `text-placeholder` 字）与去描边强调（`border` 而非 `border-strong`）。
4. **忙碌态不冒充可点**：`[busy="true"]` 的按钮与进度条走灰底，且主按钮在忙碌期间禁用。
5. **七态清单**：默认 / 悬停 / 按下 / 焦点可见 / 禁用 / 加载（忙碌）/ 空与错，逐控件对照 §3 实现。

---

## 5. 中文字体栈与数字等宽

| 用途 | 字体族 | 说明 |
|---|---|---|
| 界面正文 | `-apple-system, BlinkMacSystemFont, "PingFang SC", "HarmonyOS Sans SC", "Source Han Sans SC", "Microsoft YaHei", system-ui, sans-serif` | **不联网加载**；Windows 落到微软雅黑 / 等线，Mac 落到苹方 |
| SQL 原文 / 实测值 / 批次号 | `ui-monospace, "SF Mono", "JetBrains Mono", Menlo, Consolas, "Noto Sans Mono CJK SC", monospace` | 等宽，SQL 可对齐 |

- QSS 只写首选族（`PingFang SC` / `Consolas`），**完整回退链由 `font.sans-stack` / `font.mono-stack` 经 `QFont.setFamilies()` 装配**（QSS 不支持字体栈列表）。
- **数字等宽**：Qt 无 `font-variant-numeric: tabular-nums`，改由等宽字体族承载 —— 核查项表的「实测值」「行数比」「耗时」列一律用 `font.mono-stack`，右对齐，位数变化不跳字。判定列、条目号列同样等宽（条目号如 `HM-01` 需对齐）。
- 正文不小于 12px（表头允许 12px），数字列不小于 13px。

---

## 6. 动效四档

| 令牌 | 时长 | 用在哪（三处，不多不少） |
|---|---|---|
| `motion.dur-1` | 120ms | 按钮按下位移 1px、勾选切换 |
| `motion.dur-2` | 180ms | 悬停、tooltip 展开、批次状态条颜色过渡（核验中 → 已判定） |
| `motion.dur-3` | 240ms | 右侧步骤回放抽屉进出、面板显隐 |
| `motion.dur-4` | 320ms | 视图切换（本产品暂无路由，保留给批次视图切换） |

- 缓动：入场 `cubic-bezier(.2,.8,.2,1)`、出场 `cubic-bezier(.4,0,1,1)`、位移 `ease-in-out`；位移幅度 ≤ 24px，且配合透明度变化。
- **QSS 没有过渡语法**：动效由 `QPropertyAnimation` 按 `motion.*` 令牌驱动，时长**只能**从 `scripts/compile_theme.py` 的 `resolve_motion()` 取，禁止在业务代码里写死毫秒数。
- **降级**：QSS 无 `@media (prefers-reduced-motion)`，等价降级由动效层承担 —— 命中系统「减少动画」偏好时调用 `resolve_motion(tokens, reduced_motion=True)`，四档时长统一压到 `0ms`、按下位移压到 `0px`（等价 Web 端 `prefers-reduced-motion: reduce`）。
- 禁止：无限循环装饰动画、用动效掩盖加载慢、动 `width/height/top/left`（只动 `transform` / `opacity`）。

---

## 7. 图标清单（Lucide SVG，禁 emoji）

图标一律内联 SVG 资源，存 `icons/`，**emoji 不得作图标**（emoji 是「像 demo」的最强信号）。图标与文字并排留 4px，尺寸跟字号走（14 / 16 / 20px）。

| 位置 | 图标 | 用途 |
|---|---|---|
| 顶栏 | `folder-open` | 导入演练批次（读 `inbox/<批次号>/`） |
| 顶栏 | `play` | 开始核验 |
| 顶栏 | `refresh-cw` | 重跑当前批次 |
| 核查项表 | `circle-check` | 达标 |
| 核查项表 | `circle-x` | 不达标 |
| 核查项表 | `circle-alert` | 待补证据 |
| 核查项表 | `circle-minus` | 不适用 / 未判定 |
| 核查项表 | `file-search` | 证据行可点回原始行 |
| 右侧抽屉 | `copy` | 复制 SQL 原文与入参 |
| 右侧抽屉 | `clock` | 单步耗时 |
| 右侧抽屉 | `user` | 操作者 |
| 底部 | `ticket-plus` | 生成整改工单（唯一主按钮） |
| 底部 | `file-down` | 导出《灾备切换演练结论》 |
| 托盘 | `shield-check` | 批次待确认 |
| 托盘 | `bell` | 演练日预检 / 挂起项 / 工单回执提醒 |

---

## 8. 七态与空错文案口径

| 状态 | 呈现 | 文案口径 |
|---|---|---|
| 空态 | 虚线框 + 引导 | 「把切换手册和关键业务清单放进 `inbox/<批次号>/` 或直接拖进来」 |
| 错态 | 红底红框 | 「第 3 行第 2 列：GB18030 解码失败」——写清错在哪、怎么改 |
| 加载态 | 进度条 + 当前步骤 | 「正在核验 HM-04 · 已用 8.4s」（超过 400ms 给反馈，超过 2s 给进度条） |
| 忙碌按钮 | 灰底不可点 | 与状态条进度同步 |
| 禁用主按钮 | 灰底灰字 | 未勾选任何核查项时，「确认并生成整改工单」不可点 |
