# 灾备切换核查

> 把季度灾备切换演练的《切换手册》和《关键业务清单》投进来，当场拿到逐条「达标 / 不达标 / 待补证据」结论，每条带实测值、证据行和手册条目号；人工逐条勾选确认后一次幂等写回院内 ITSM 生成不达标项整改工单，当天导出《灾备切换演练结论》交检查组。

灾备切换演练最耗时间的往往不是切换本身，而是切换之后「凭什么说数据是新的」——开几个客户端逐表敲 SQL、人工比对、再把截图贴进说明文档。本工具接管这一段：结论、实测值、证据行和手册条目号一次算齐，演练负责人当场就能对着检查组把每一条结论的来路讲清楚。

## 适用场景 / 目标岗位

| 岗位 | 什么时候用 | 得到什么 |
|------|------------|----------|
| 信息科运维岗 / 灾备负责人 | 季度灾备切换演练当天，切换完成后逐条核对数据新鲜度与完整性 | 逐条结论 + 实测值 + 证据行 + 手册条目号，一份当场可核对的结论表 |
| 信息科运维岗 / 灾备负责人 | 上级检查组要求出具《灾难恢复能力说明》 | 带依据出处与签署位的《灾备切换演练结论》报告 |
| 业务科室联络人 | 演练当天旁站确认业务影响面 | 受影响的业务系统清单，以及不达标项的归属科室 |
| 信息科运维岗 | 演练前 24 小时预检 | 缺凭据 / 缺阈值 / 缺投送材料的一次性清单（doctor 自检） |

## 能力要点

- **一条手册条目对应一条结论**，结论旁挂着实测值、证据行和手册条目号，检查组追问「这条怎么来的」时当场翻得回原始行。
- **阈值没给就判「阈值未配置」**，绝不按缺省值算达标——没给阈值的项不会被悄悄放过。
- **跨库实体按「系统 + 环境 + 表 + 列」四元组显式绑定**，遇到同名表宁可停下来请人指定，也不并轨猜测。
- **编码按 utf-8-sig → utf-8 → gbk → gb18030 逐个试**，老厂商导出的 GB18030 文件里带生僻字的表名原样保留，不转问号。
- **同一批次重复提交不产生第二张工单**，演练当天断网重投也不会重复建单（幂等键保护）。
- **整场演练每一步都能回放**：这一步查了什么、用什么参数、返回第一行什么、耗时多久、谁点的。

## 快速开始

### 打开桌面窗口（日常主路径）

```bash
python3 -m drcheck.app
```

首屏就是**核查项表工作台**：点「导入演练批次」选择投送目录（手册 xlsx / 清单 csv / thresholds.json / snapshots/，放 `inbox/<批次号>/` 下亦可），跑批完成后逐条结论当场可见——状态圆点 + 结论 + 实测值 + 手册条目号；右侧步骤回放抽屉、底部运行摘要条与唯一主按钮「确认并生成整改工单」（未勾选时禁用）就位；托盘常驻，关窗不退出进程。当天主路径：导入 → 逐条勾选确认 → 生成工单 → 导出结论报告。真实截图见 [`docs/screenshots/01-main-full.png`](docs/screenshots/01-main-full.png)。

### 构建与验证（命令行运维通道）

```bash
# 跑一次全量回归（锁住「判得对」的最小链条 + 金标准 + 一致性 + 状态层 + 写回层 + 界面）
python3 -m pytest tests/ bench/ -q

# 演练前部署自检（凭据/端点/依赖/磁盘一次列清；退出码 0 就绪 / 1 有缺项 / 2 有错误）
python3 -m drcheck.cli doctor

# 用脱敏样例跑一个批次，落一份真实结论表
python3 -m drcheck.cli batch --sample tests/samples --out out/
```

### 主命令速查

```bash
python3 -m drcheck.app                                          # 桌面窗口（主形态）
python3 -m drcheck.cli batch --sample inbox/SAMPLE-BATCH --out out/   # 跑批（只出结论不写回）
python3 -m drcheck.cli replay --batch-no SAMPLE-BATCH           # 整场回放（纯读取零出站）
python3 -m drcheck.cli export --batch-no SAMPLE-BATCH --format xlsx --out out/conclusion.xlsx
python3 scripts/make_samples.py                                 # 重新生成测试样例（确定性可重跑）
```

参数全表见 [`docs/cli.md`](docs/cli.md)；终端回显与导出片段见 [`docs/examples.md`](docs/examples.md)；本机安装与演练当天 checklist 见 [`install.md`](install.md)。

## 命令 / API / 配置说明

### 关键配置项

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `DR_DB_DSN` / `HIS_DB_DSN` | 空 | 灾备侧 / 生产侧 HIS 库只读连接串；口令由连接池持有，不进模型上下文、不进步骤账 |
| `ASSET_LEDGER_BASE_URL` / `ASSET_LEDGER_TOKEN` | 空 | 资产台账只读接口（系统属于哪套灾备、落在哪个环境、责任科室） |
| `INTERFACE_MONITOR_BASE_URL` / `INTERFACE_MONITOR_TOKEN` | 空 | 接口监测只读接口（医保前置机最近一次回执时间、错误码与报文条数） |
| `ITSM_BASE_URL` / `ITSM_API_TOKEN` | 空 | ITSM 工单系统；写回路径固定 `POST {ITSM_BASE_URL}/api/v1/tickets` |
| `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL` / `LLM_TIMEOUT` | 空 / 空 / 空 / 60 | 模型端点（单一 OpenAI-compatible 协议）；超时与 5xx 退避重试 2 次后降级 |
| `DRCHECK_HOME` | `~/.dr-check` | 批次状态库目录，可覆盖以便演练当天换盘 |

凭据一律从**环境变量**读，仓库里只留 `.env.example` 写变量名与用途；`.env` 已被 `.gitignore` 排除。缺凭据时 doctor 与界面错误态显式列变量名，**不静默降级为本地替身**。

### CLI 子命令 / 接口端点

| 命令或路径 | 用途 | 关键参数 / 契约 |
|------------|------|----------|
| `python3 -m drcheck.cli batch` | 跑批：读投送材料 → 逐条结论 → `out/verdicts.csv` + `summary.json` | `--sample` / `--out` / `--batch-no`；**只出结论不写回** |
| `python3 -m drcheck.cli doctor` | 演练前部署自检 | 退出码 `0` 就绪 / `1` 缺项 / `2` 错误；缺项带变量名与修复建议 |
| `python3 -m drcheck.cli replay` | 整场批次回放（纯读取零出站） | `--batch-no`；`--audit-package <目录>` 导出 txt+csv+步骤账 JSONL |
| `python3 -m drcheck.cli export` | 《灾备切换演练结论》六分节导出 | `--batch-no`；`--format xlsx\|csv`；`--out` |
| `POST {ITSM_BASE_URL}/api/v1/tickets` | 生成整改工单（唯一写入侧） | 头 `Authorization: Bearer` + `Idempotency-Key`；体八字段固定有序 `title`/`system_name`/`severity`/`observed_value`/`evidence_lines`/`owner_dept`/`drill_batch_no`/`check_item_id` |
| `GET {ASSET_LEDGER_BASE_URL}/…` · `GET {INTERFACE_MONITOR_BASE_URL}/…` | 只读接口 | 头 `Authorization: Bearer $…_TOKEN`；超时/5xx 退避重试，401/403 不重试 |

### 错误与降级

| 场景 | 表现 | 处理方式 |
|------|------|----------|
| 投送材料缺失（手册 / 清单 / 阈值） | 退出码 2，错误信息指出缺哪一份 | 补投后重跑；不静默跳过，也不以缺省值兜底 |
| 文件编码不可解析 | 退出码 2，错误码 `E_FILE_UNDECODABLE` | 确认是否为 UTF-8 / GBK / GB18030；仍不可解析时转人工录入并记「人工录入」 |
| 清单缺 `biz_ts_column` | 该项判「待补证据（字段缺失）」，不取数 | 在清单补齐该列后重跑；未补齐前不得判达标 |
| 清单缺 `threshold_value` | 该项判「阈值未配置」，不取数 | 由院内演练方案给出允许值后重跑 |
| 手册条目缺条目号 | 该行保留为待补证据行并记行号 | 补齐条目号后重跑；条目号是权威锚，不补就没有锚点 |
| 表快照缺失 / 只读账号无权限 | 该项判「待补证据」 | 补快照，或用权限申请清单导出（`adapters/permission_export.py`）递交信息科补授权 |
| 模型端点不可达 | 降级为人工勾选模板，只给方向不给结论 | 演练继续进行；不出结论、不推进批次状态、不写回工单（降级三不原则，写回门禁强制拒绝） |
| ITSM 返回非 2xx | 不推进批次状态，保留幂等键可重投 | 指数退避重试 3 次后显式标「失败（已重试 3 次）」，不静默改数据；失败项清单可导出 |
| 两份手册阈值口径冲突 | 该核查项挂起、批次停「核验中」 | 冲突清单列两方取值与来源行号，交演练负责人当场裁定；不取平均、不任选其一 |

### 对接现有系统

| 方向 | 对端系统 | 协议 | 读 / 写 | 凭据位 | 状态 |
|------|----------|------|---------|--------|------|
| 入 | 灾备侧备用库 / 生产侧 HIS 库 | 只读 SQL（PG / MySQL / ODBC 方言隔离） | 读 | `DR_DB_DSN` / `HIS_DB_DSN` | **客户端已落地**（连接池 + SQL 白名单 + schema 预检 + LIMIT 1 试跑）；真实端点未实连 |
| 入 | 院内资产台账 / 接口监测平台 | HTTP `GET` | 读 | `ASSET_LEDGER_*` / `INTERFACE_MONITOR_*` | **客户端已落地**（Bearer + 退避重试 + 部分成功显式标注）；真实端点未实连 |
| 入 | 院内投送目录 | 文件投递（xlsx / csv / pdf） | 读 | 无 | **已落地**：多级表头 + 合并单元格 + 脏行计数；扫描 PDF 无文本层转人工录入 |
| 出 | 院内 ITSM 工单系统 | HTTP `POST /api/v1/tickets` | 写 | `ITSM_BASE_URL` + `ITSM_API_TOKEN` | **客户端已落地**（八字段严格有序 + 幂等键 + 确认门禁）；真实端点未实连 |

> 四种取数形态与写入侧均保留真实协议边界（出站客户端 + 凭据位 + 固定字段规范）；院内真实库、资产台账、接口监测与 ITSM 端点在本轮环境不可得，用脱敏快照、替身连接与本地接收器验证协议与字段规范——**替身不是最终对接面**，接入时改环境变量指向真实端点即可。

## 典型场景

### 场景 1：季度切换演练当天，逐条核对数据新鲜度

演练负责人切换完成后，在桌面窗口点「导入演练批次」选投送目录，跑批完成当场看逐条结论；等价命令行：

```bash
python3 -m drcheck.cli batch --sample inbox/SAMPLE-BATCH --out out/
# 输出：结论分布（达标 1  不达标 1  待补证据 1）与结论表路径
```

得到的是一张 `out/verdicts.csv`：每行一条手册条目，带结论、实测值、阈值、证据行（`系统.环境.表.列@行号`）与依据出处。

### 场景 2：检查组追问「这条结论凭什么」

在窗口里点该行，结论详情面板当场摊开实测值、证据行回指与依据出处；右侧抽屉展示这一步的 SQL 原文、入参、结果首行、耗时与操作者（只读回放，不重新执行查询）。等价命令行：

```bash
cut -d, -f1,3,7,9 out/verdicts.csv        # 结论表里的证据行与依据出处
python3 -m drcheck.cli replay --batch-no SAMPLE-BATCH --audit-package out/audit/
```

### 场景 3：演练前 24 小时预检

前一天跑部署自检，把缺凭据、缺阈值、缺投送件、端点不通一次列清；演练当天托盘会自动提醒「预检到期 / 挂起待补证据 / 工单回执」。等价命令行：

```bash
python3 -m drcheck.cli doctor             # 退出码 0 全部就绪 / 1 有缺项 / 2 有错误
```

## 输出样例

### 结论表（`out/verdicts.csv`）

UTF-8 with BOM 落盘，Excel 双击直接打开不乱码。十列：手册条目号 / 条目内容 / 结论 / 实测值 / 阈值 / 说明 / 证据行 / 证据来源文件 / 依据出处 / 实测时刻。

```csv
手册条目号,条目内容,结论,实测值,阈值,说明,证据行,证据来源文件,依据出处,实测时刻
HM-01,切换后备用环境关键业务表数据须与生产环境同步，且新鲜度在允许延迟内,达标,2026-03-18 09:50:03,5 分钟,CK-01：最大时间戳 2026-03-18 09:50:03，较业务截止时间 2026-03-18 09:53:00 滞后 2.95 分钟（允许 5 分钟）,HIS.dr.his_order_dtl.biz_ts@3,his_order_dtl.csv,院内演练方案 2026 年一季度 §3.2（手册第 4 行）,2026-11-24 17:03:52
HM-02,切换后备用环境医保结算清单须完整，行数缺口不得超过阈值,不达标,850,1000 行,CK-02：表 med_ins_settle_dtl 共 850 行，阈值 1000 行，缺口 150 行,INSURANCE.dr.med_ins_settle_dtl.*@851,med_ins_settle_dtl.csv,院内演练方案 2026 年一季度 §3.4（手册第 5 行）,2026-11-24 17:03:52
HM-03,切换后医保前置机须与医保信息系统保持有效对接，回执可查且逐字段校验,待补证据,,3,CK-03：清单第 4 行缺 biz_ts_column，无法取数；CK-04：清单第 5 行未给出 threshold_value，未取数，不参与判定,INSURANCE.dr.医保前置机回执𬭸表.<未登记列>@4 | HIS.dr.his_patient_idx.biz_ts@5,checklist.csv,院内演练方案 2026 年一季度 §4.1（手册第 6 行）,2026-11-24 17:03:52
```

终端运行摘要、doctor 回显、回放与报告导出片段见 [`docs/examples.md`](docs/examples.md)。

## 概念 / 实测对照

### 视觉目标

结构化视觉目标卡见 [`docs/concepts/visual-goal.md`](docs/concepts/visual-goal.md)：三个状态（起始态 / 首个可用瞬间 / 成形态）、画面类型（PySide6 桌面窗口 + 系统托盘常驻）、配色（主色信任藏青、语义四色：达标 / 不达标 / 待补证据 / 未核验）、字体层级与必须可达的约束。

**本项目当前运行环境不具备图像生成能力，因此不产出概念图，也不放占位图**——视觉目标以结构化卡片形式留存，与下方实测截图并排对照。

### 实测证据

以下为真实运行截图（真实应用接线 + 真实样例/压力批次，`scripts/capture_screenshots.py` 可重跑）：

| 画面 | 截图 |
|------|------|
| 主屏满数据（压力批次 210 条 / 3 页：状态圆点表 + 摘要条 + 抽屉） | ![主屏满数据](docs/screenshots/01-main-full.png) |
| 空态（未导入批次，给导入入口） | ![空态](docs/screenshots/02-empty.png) |
| 错态（ITSM 凭据缺失：列变量名 + 重试入口，不静默降级） | ![错态](docs/screenshots/03-error.png) |
| 加载态（跑批进行中：当前步骤 + 已用时） | ![加载态](docs/screenshots/04-loading.png) |
| 步骤回放抽屉展开态（步骤账只读回放，零出站） | ![步骤回放](docs/screenshots/05-replay-drawer.png) |
| 托盘常驻态（挂起 + 预检两条真实提醒 → 状态条计数；菜单渲染件） | ![托盘提醒](docs/screenshots/06-tray-statusbar.png) |

四档窗口宽度布局不塌：[1440](docs/screenshots/01-main-full.png) / [1024](docs/screenshots/07-main-1024.png) / [768](docs/screenshots/08-main-768.png) / [390](docs/screenshots/09-main-390.png)。

> **诚实标注**：视觉目标是结构化卡片（无概念图），与实测的差距主要在像素级布局、信息密度与交互反馈细节——目标卡的「信任藏青主色 + 语义四色 + 中文字体栈 + 八像素栅格」已经令牌层落地（`design-system/tokens.json` → `theme/theme.qss`），实测以上方截图为准；托盘气泡在离屏采集环境不可见，以状态条计数与菜单渲染件作托盘态证据（真实桌面会话下气泡正常）。

## 架构与数据流

```
  投送目录 inbox/<批次号>/            只读 SQL / 资产台账 / 接口监测（凭据环境变量）
        │                                │
        ▼                                ▼
  ingest/ 编码探测·合并单元格·四元组   exec/ 白名单·预检·只读连接池·模型主循环
        │                                │
        └────────────┬───────────────────┘
                     ▼
     统一 Measurement（三形态 conformance 逐字段相等，仅 tool_name 不同）
                     ▼
     verify/ 确定性算子 + R1/R3/R4 规则器 → 六类结论（阈值未配置/证据不全 ⇒ 不判达标）
                     ▼
     state/ 落库 + 批次状态机（有待补证据项 ⇒ 停「核验中」）
                     ▼
     人工逐条勾选 → writeback/ 幂等写回 ITSM → 回执 → 结论报告 + 整场回放审计包
```

完整模块地图、状态机迁移表、步骤账六项与审计链结构见 [`docs/architecture.md`](docs/architecture.md)。

### 关键不变量

- **阈值未配置 ⇒ 不判达标**：没有阈值就不取数，实测值不参与判定，缺省值不得顶替院内允许值。
- **证据行必带锚点**：每条结论都挂 `系统.环境.表.列@行号`，结论可反查原始行；手册条目号是唯一权威锚。
- **缺件不静默**：缺列、缺阈值、缺条目号、缺快照一律转成显式结论并记行号，不丢线索、不猜值。
- **编码不降级**：GB18030 生僻字原样保留，不转问号；探测顺序固定可覆盖，探测结果随结论留痕。
- **凭据不进产物**：连接串与口令只存在于连接池内部，不进模型上下文、不进步骤账、不进导出报告。
- **写入侧唯一且幂等**：唯一写入是 ITSM 工单，幂等键 `sha256(批次号 + ":" + 核查项编号)`，同批次重复提交不产生第二张工单。

## 安全与合规边界

- 本工具只做**数据新鲜度与完整性的核查**，不产出任何临床诊断、治疗建议或病情判断。
- 对院内系统一律**只读**；唯一写入侧是 ITSM 工单，且必须经人工逐条勾选确认后才外发。
- 工单与结论报告只写**实测值与证据行**，不写模型推断的定性结论（导出前经禁用词预检）。
- RPO / RTO 具体分钟数属院内自定，运行时输入并标注「经验推断 / 待确认」；演练总评是否合格由人签字，本工具只出逐项结论。

## 验收与自检

| 验收项 | 命令 | 期望结果 |
|--------|------|----------|
| 全量回归全绿 | `python3 -m pytest tests/ bench/ -q` | 全部通过（实测 590+ passed） |
| 金标准混淆矩阵三数达门槛 | `python3 scripts/gold_matrix.py` | precision ≥0.90 / recall ≥0.85 / 拒判率 ≥0.85（实测 1.0000 / 1.0000 / 1.0000） |
| 跑一个批次并落结论表 | `python3 -m drcheck.cli batch --sample tests/samples --out out/` | 退出码 0，`out/verdicts.csv` 含表头 + 3 行结论 |
| 三类结论齐备 | `cut -d, -f3 out/verdicts.csv` | 出现「达标」「不达标」「待补证据」各一行 |
| 证据行可回指 | `cut -d, -f7 out/verdicts.csv` | 每行形如 `HIS.dr.his_order_dtl.biz_ts@3` |
| GB18030 生僻字原样保留 | `python3 -c "from drcheck.ingest.encoding import detect_encoding;print(detect_encoding(open('tests/samples/checklist.csv','rb').read()))"` | 输出 `gb18030` |
| 部署自检三态退出码 | `python3 -m drcheck.cli doctor` | 无凭据环境退出码 1 且列出缺失变量名 |
| UI 体检零错误 | `python3 ../cf_ui_ref.py --audit .` | 0 error |
| 发布前可重复验证 | `bash scripts/verify_release.sh` | 退出码 0 且打印结论表前 3 行 |

## 项目结构

```
disaster-recovery-check/
├── drcheck/
│   ├── app.py                  # 桌面入口：Store + BatchController + MainWindow + TrayController 接线
│   ├── cli.py                  # 运维排障通道：batch / doctor / replay / export（GUI 优先）
│   ├── model_gateway.py        # 单一 OpenAI-compatible 模型网关（审计元数据 + 退避降级）
│   ├── batch.py                # 批次编排：定位投送材料 → 判定 → 结论表 + 运行摘要
│   ├── core/                   # errors.py 统一错误码（64 枚）/ logging_setup 结构化日志 / measurement 统一结构 / run_summary 摘要
│   ├── ingest/                 # 文件投递：encoding 编码探测 / manual_reader 手册 / checklist_reader 清单 / snapshot_reader 快照
│   ├── exec/                   # 受限只读执行层：sql_guard 白名单 / output_contract 输出契约 / schema_probe 预检 /
│   │                           #   readonly_pool 只读连接池 / prompt_builder 提示词 / tool_catalog 工具目录 /
│   │                           #   degrade 降级 / agent_loop 主循环 / step_ledger 步骤账
│   ├── verify/                 # 判定与证据层：operators 算子 / verdict 结论装配 / kernel 金标准入口 / thresholds 阈值 /
│   │                           #   rules/ R1·R3·R4 规则器 / conflicts 口径冲突 / baseline 基线对比 / evidence 证据回指
│   ├── adapters/               # 院内适配：file_delivery / sql_adapter / asset_ledger / interface_monitor /
│   │                           #   dialects 方言隔离 / permission_export 权限申请清单 / http_base 重试语义
│   ├── state/                  # 批次状态与幂等：store（SQLite 十一表 + 文件锁 + bundle）/ migrations / batch_state /
│   │                           #   idempotency / entity_binding / replay 整场回放与审计包
│   ├── writeback/              # 写回层：itsm_client 工单客户端 / retry_policy 退避重试 / report_export 结论报告
│   └── ui/                     # PySide6 界面：main_window / controller / models / delegates / states /
│                               #   replay_drawer / tray / theme 令牌取数口 / icons
├── icons/                      # Lucide SVG 图标源文件（emoji 不得作图标）
├── scripts/                    # compile_theme 主题编译 / make_samples 样例生成 / gold_matrix 混淆矩阵 / capture_screenshots 截图采集
├── bench/                      # 基准对比：benchmark / manual_baseline 人工口径基线（独立实现）/ make_samples / samples
├── design-system/              # tokens.json 设计令牌唯一真源（selection/ 为选型原始产出）
├── theme/                      # theme.qss 运行时唯一样式（dark/ 深色变体）
├── tests/
│   ├── gold/                   # 金标准夹具（57 例人工标注，负样本 54.4%，判定内核实现前冻结 + sha256 防篡改）
│   ├── stress/                 # 压力集（生成器造，≥200 条，不参与通过判定）
│   ├── samples/                # 脱敏样例输入（手册 / 清单 / 阈值 / 快照）
│   ├── ui/                     # 界面测试（离屏渲染：骨架 / 主屏接线 / 三态 / 抽屉 / 托盘）
│   └── test_*.py               # 竖切 / 主题 / 日志 / 网关 / 契约 / 白名单 / 预检 / 步骤账 / 规则器 / 冲突 / 基线 /
│                               #   连接池 / 方言 / 适配 / 一致性 / 存储 / 状态机 / 幂等 / 绑定 / 工单 / 重试 / 报告 / 回放 / CLI
├── docs/                       # DESIGN 视觉基线 / cli 参数速查 / examples 终端回显 / architecture 架构 / concepts 视觉目标卡 /
│                               #   screenshots 真实运行截图（10 张）
├── install.md                  # 本机安装说明（Windows 优先 / 离线依赖 / 演练当天 checklist）
├── .env.example                # 环境变量清单（只写变量名与用途，不写凭据）
├── .gitignore                  # 排除凭据、缓存、构建产物与运行期数据（不排除 qrcode.jpg）
├── requirements.txt            # 运行期依赖（PySide6 / httpx / openpyxl / pypdf / psycopg / PyMySQL / sqlparse / pytest*）
├── qrcode.jpg                  # README 关注区块素材
└── README.md                   # 本文件
```

## License

MIT

---

## 关注我们

欢迎扫码关注公众号，获取项目更新与交流加群：

![关注我们](qrcode.jpg)