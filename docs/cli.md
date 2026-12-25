# 命令行速查（docs/cli.md）

> **定位**：GUI 优先。命令行只作**运维与排障通道**（无人值守跑批、演练前自检、
> 演练后回放与导出），四个子命令不构成第二套完整入口，也不新增其他子命令。
>
> 统一入口：`python -m drcheck.cli <子命令> [参数]`

## 子命令与参数速查表

| 子命令 | 用途 | 关键参数 | 退出码 |
|--------|------|----------|--------|
| `batch` | 无界面跑批：读投送材料 → 出逐条结论 → 写结论表 | `--sample`（必填，投送目录）；`--out`（默认 `out/`）；`--batch-no`（可选，默认取阈值输入文件） | 0=成功；2=业务错误（带错误码与处置建议） |
| `doctor` | 部署自检（**演练前一天跑**） | 无参数 | **三态**：0=全部就绪 / 1=有缺项 / 2=有错误（连接失败等硬错误） |
| `replay` | 批次回放（纯读取、零出站）+ 审计包导出 | `--batch-no`（必填）；`--audit-package <目录>`（可选） | 0=成功；2=业务错误（如 `E_BATCH_NOT_FOUND`） |
| `export` | 导出《灾备切换演练结论》六分节报告 | `--batch-no`（必填）；`--format xlsx\|csv`（必填）；`--out`（默认 `out/结论报告-<批次号>.<格式>`） | 0=成功；2=业务错误 |

## batch —— 无界面跑批

```bat
python -m drcheck.cli batch --sample inbox\B-2026Q1 --out out
```

* 投送目录须含：切换手册 xlsx、关键业务清单 csv、`thresholds.json`、`snapshots/`；
  缺件报 `E_FILE_MISSING` / `E_THRESHOLD_MISSING`（退出码 2）。
* 产物：`<out>/verdicts.csv`（逐条结论，utf-8-sig）+ `<out>/summary.json`（运行摘要）。
* **不写回边界（硬规则）**：batch 子命令**只出结论不写回**。工单生成只经界面
  主按钮（「确认并生成整改工单」）或显式确认流程；**未确认项一律不外发**——
  写回门禁在 `drcheck/writeback/itsm_client.py`（未经人工确认外发报
  `E_WRITEBACK_UNCONFIRMED`）。CLI 不提供任何工单外发入口，无人值守跑批
  也不会触发 ITSM 出站。

## doctor —— 部署自检

```bat
python -m drcheck.cli doctor
```

**自检项清单**（五类）：

1. **依赖可导入**：`openpyxl` / `pypdf` / `httpx` / `sqlparse` / `psycopg` / `pymysql`
   逐项检查；**缺驱动列缺项**并给出安装建议，不崩溃、**不静默降级为本地替身**；
2. **环境变量齐备**：对照 `.env.example` 的十二个必需变量——`DR_DB_DSN` /
   `HIS_DB_DSN` / `ITSM_BASE_URL` / `ITSM_API_TOKEN` / `ASSET_LEDGER_BASE_URL` /
   `ASSET_LEDGER_TOKEN` / `INTERFACE_MONITOR_BASE_URL` / `INTERFACE_MONITOR_TOKEN` /
   `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL` / `LLM_TIMEOUT`；
   **缺项逐个列出变量名**（`DRCHECK_HOME` 可选，不参与缺项判定）；
3. **两端数据库连通性**：**有 DSN 才探**（建连即置会话只读 + `SELECT 1`）；
   探不通显式报错（硬错误）；无 DSN 列缺项，**不静默跳过**；
4. **模型端点可达性**：**有 `LLM_BASE_URL` 才探** `/chat/completions` 的
   401/200 语义——**401/403 算「端点可达但凭据问题」（缺项）**；连接失败 /
   超时 / 5xx 算不可达（硬错误）；无配置列缺项；
5. **磁盘可写与批次目录可用**：`out/`、`logs/`、状态库目录（`DRCHECK_HOME`
   或 `~/.dr-check`）——目录不存在先创建（与跑批/日志/状态库自身落盘行为一致），
   再以临时文件写入探测可写性；创建或写入失败算硬错误。

**退出码三态**：`0`=全部就绪 / `1`=有缺项 / `2`=有错误（连接失败等硬错误；
错误优先于缺项）。输出含**缺失清单与修复建议**（每项带 `errors.describe()`
处置建议或自定义建议）。

**凭据纪律**：凭据只读环境变量；自检输出中 DSN / Token / API Key **一律掩码**
（口令段 → `***`），不落明文。

## replay —— 批次回放

```bat
python -m drcheck.cli replay --batch-no B-2026Q1 --audit-package audit\B-2026Q1
```

* 调 `drcheck/state/replay.py:replay_batch` 按批次顺序还原取数链路：
  步骤账 / 实测值 / 证据行 / 判定结论 / 写回回执 / 迁移事件账；
* **纯读取、零出站**：不重新执行任何查询与模型调用、不写库、不推进状态；
* **链路断点（ChainBreak）点名输出**：哪个核查项、断在哪一步
  （核查项登记 / 步骤账 / 实测值 / 证据行 / 判定结论 / 人工确认 / 写回回执）；
* `--audit-package <目录>` 导出单批次审计包：`audit.txt`（结构化文本）+
  `audit.csv`（平铺行）+ `step_ledger.jsonl`（步骤账，条数与库内记录一致，
  可回填做双源核对）；导出内容已脱敏，凭据明文不入任何文件；
* 批次不存在报 `E_BATCH_NOT_FOUND`（退出码 2）。

## export —— 结论报告导出

```bat
python -m drcheck.cli export --batch-no B-2026Q1 --format xlsx --out reports\结论.xlsx
```

* 调 `drcheck/writeback/report_export.py:export_conclusion_report` 导出
  《灾备切换演练结论》，**固定六分节**：一、演练批次信息 / 二、逐条核查结论 /
  三、待补证据项 / 四、口径冲突项 / 五、未决阈值清单 / 六、签署位；
* 待补证据项与未决阈值**单列成节并计数**，不与达标项混排；签署位三要素
  （演练负责人 + 复核人 + 日期）；
* 导出前全文做禁用词内容预检（「诊断」「治疗建议」），命中即拒
  （`E_WRITEBACK_CONTENT_FORBIDDEN`）；
* `--out` 缺省为 `out/结论报告-<批次号>.<格式>`；批次不存在报
  `E_BATCH_NOT_FOUND`（退出码 2）。

## 退出码口径（汇总）

| 退出码 | 含义 |
|--------|------|
| 0 | 成功 / 全部就绪 |
| 1 | `doctor`：有缺项（依赖 / 环境变量 / DSN / 端点配置缺失，或端点可达但凭据问题） |
| 2 | 业务错误（`DrcheckError`，stderr 打印 `[错误码] 标题：消息` 与处置建议），或 `doctor` 有硬错误（连接失败等） |

错误码与处置建议的单一事实来源：`drcheck/core/errors.py`（64 枚错误码，
`describe()` 返回一句话处置建议）。

## 排障提示

* 状态库位置：`DRCHECK_HOME` 环境变量 > 默认 `~/.dr-check/state.db`；
  `E_BATCH_NOT_FOUND` 时先核对批次号与 `DRCHECK_HOME` 指向；
* 日志：`logs/drcheck.log`（JSON 行、已掩码）；运行摘要：`out/summary.json`；
* 本机安装、离线依赖与演练当天 checklist 见仓库根 `install.md`。