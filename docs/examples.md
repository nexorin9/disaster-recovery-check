# 输出样例与终端回显（docs/examples.md）

> 本文全部回显取自**真实运行**（Python 3.10 / Windows，脱敏样例 `tests/samples/`），
> 不是手敲示意。批次跑批、部署自检、回放与报告导出的完整片段如下；
> 界面截图见 [`../docs/screenshots/`](../docs/screenshots/)。

## 1. 命令行跑批（`python -m drcheck.cli batch`）

```text
灾备切换核查 · 批次运行摘要
  批次号        ：SAMPLE-BATCH
  手册条目      ：5 条（判定 3 条）
  清单核查项    ：4 条
  不适用条目    ：1 条
  缺条目号脏行  ：1 行
  跳过的空行    ：1 行
  清单编码探测  ：gb18030
  结论分布      ：达标 1  不达标 1  待补证据 1
  解析提示：
    - 手册第 8 行缺条目号，已保留为待补证据行
    - 手册第 10 行标记为不适用，未参与判定
    - 清单第 4 行缺 biz_ts_column，该项将判「待补证据（字段缺失）」
    - 清单第 5 行缺 threshold_value，该项将判「阈值未配置」
  结论表        ：out\verdicts.csv
  写回边界      ：本命令只出结论不写回——工单生成只经界面主按钮或显式确认流程，未确认项一律不外发
```

同时落盘运行摘要 `out/summary.json`（明细进 `logs/drcheck.log`，发布前清理）：

```json
{
  "batch_no": "SAMPLE-BATCH",
  "started_at": "2026-12-24 17:10:38",
  "ended_at": "2026-12-24 17:10:38",
  "elapsed_ms": 11,
  "total_check_items": 4,
  "verdict_counts": {"达标": 1, "不达标": 1, "待补证据": 1, "不适用": 0, "阈值未配置": 0, "未核验": 0},
  "pending_evidence_count": 1,
  "threshold_unset_count": 0,
  "regression_count": 0,
  "ticket_count": 0,
  "failure_distribution": {},
  "issues": ["手册第 8 行缺条目号，已保留为待补证据行", "..."]
}
```

## 2. 部署自检（`python -m drcheck.cli doctor`，演练前一天跑）

无凭据环境实跑（退出码 1 = 有缺项；缺项显式报缺，不静默降级为本地替身）：

```text
灾备切换核查 · 部署自检（doctor，演练前一天跑）
  [就绪] 依赖 openpyxl：可导入
  [就绪] 依赖 pypdf：可导入
  [就绪] 依赖 httpx：可导入
  [就绪] 依赖 sqlparse：可导入
  [就绪] 依赖 psycopg：可导入
  [缺项] 依赖 pymysql：未安装（不可导入）
  [缺项] 环境变量 DR_DB_DSN：未配置
  [缺项] 环境变量 HIS_DB_DSN：未配置
  [缺项] 环境变量 ITSM_BASE_URL：未配置
  [缺项] 环境变量 ITSM_API_TOKEN：未配置
  [缺项] 环境变量 ASSET_LEDGER_BASE_URL：未配置
  [缺项] 环境变量 ASSET_LEDGER_TOKEN：未配置
  [缺项] 环境变量 INTERFACE_MONITOR_BASE_URL：未配置
  [缺项] 环境变量 INTERFACE_MONITOR_TOKEN：未配置
  [缺项] 环境变量 LLM_BASE_URL：未配置
  [缺项] 环境变量 LLM_API_KEY：未配置
  [缺项] 环境变量 LLM_MODEL：未配置
  [缺项] 环境变量 LLM_TIMEOUT：未配置
  [缺项] 数据库连通性 · DR_DB_DSN：未配置 DSN（未探测）
  [缺项] 数据库连通性 · HIS_DB_DSN：未配置 DSN（未探测）
  [缺项] 模型端点可达性：未配置 LLM_BASE_URL（未探测）
  [就绪] 磁盘可写 · 批次输出目录 out/：… 可写
  [就绪] 磁盘可写 · 日志目录 logs/：… 可写
  [就绪] 磁盘可写 · 状态库目录：… 可写
== 缺失清单与修复建议 ==
  1. [缺项] 依赖 pymysql —— 未安装（不可导入）
     修复建议：pip install PyMySQL（生产侧 MySQL 只读连接）；缺驱动只列缺项，不静默降级为本地替身
  2. [缺项] 环境变量 DR_DB_DSN —— 未配置
     修复建议：复制 .env.example 为 .env 并填写 DR_DB_DSN（…缺凭据时不静默改连本地替身。）
  …（每项缺件各给一条修复建议）
自检结论：有缺项（退出码 1）——缺项 16 项；按修复建议补齐后重跑
说明：凭据一律从环境变量读取，自检输出中 DSN / Token / API Key 均已掩码；缺项显式报缺，不静默降级为本地替身。
```

退出码三态：`0` 全部就绪 / `1` 有缺项 / `2` 有错误（连接失败等硬错误，错误优先于缺项）。

## 3. 整场批次回放（`python -m drcheck.cli replay`，纯读取零出站）

样例批次存在「待补证据」项——批次按状态机停在「核验中」（挂起），不得进入「已判定」：

```text
灾备切换核查 · 批次回放（replay，纯读取零出站）
  批次号        ：EXAMPLE-BATCH
  批次状态      ：核验中
  核查项链路    ：4 条
  链路断点      ：0 处
  重放一致率    ：4/4（100.00%）
  回放时刻      ：2026-12-24 18:49:01
  审计包        ：未导出（加 --audit-package <目录> 导出 txt+csv+JSONL）
```

加 `--audit-package build/audit/` 后落盘三件：结构化文本 `audit.txt` + `audit.csv` + 步骤账 `step_ledger.jsonl`（条数与库内记录一致，可回填双源核对）。链路缺环时（如有实测值无判定依据）`ChainBreak` 会点名断在哪一步。

## 4. 结论报告导出（`python -m drcheck.cli export`）

《灾备切换演练结论》xlsx / csv，固定六分节；待补证据项与未决阈值**单列成节并计数**，不与达标项混排：

```text
  核查项        ：4 条（结论行 3 条）
  待补证据      ：1 条（单列成节，不与达标项混排）
  口径冲突      ：0 条
  未决阈值      ：1 条
  导出文件      ：build\examples-report.xlsx
```

六分节：演练批次信息 / 逐条核查结论 / 待补证据项 / 口径冲突项 / 未决阈值清单 / 签署位（演练负责人 + 复核人 + 日期）。报告只写实测值与证据行，不含模型推断的定性结论；导出前经禁用词预检（无「诊断」「治疗建议」字样，违者报 `E_WRITEBACK_CONTENT_FORBIDDEN`）。

## 5. 结论表片段（`out/verdicts.csv`，UTF-8 with BOM，Excel 双击不乱码）

```csv
手册条目号,条目内容,结论,实测值,阈值,说明,证据行,证据来源文件,依据出处,实测时刻
HM-01,切换后备用环境关键业务表数据须与生产环境同步，且新鲜度在允许延迟内,达标,2026-03-18 09:50:03,5 分钟,CK-01：最大时间戳 2026-03-18 09:50:03，较业务截止时间 2026-03-18 09:53:00 滞后 2.95 分钟（允许 5 分钟）,HIS.dr.his_order_dtl.biz_ts@3,his_order_dtl.csv,院内演练方案 2026 年一季度 §3.2（手册第 4 行）,2026-11-24 17:03:52
HM-02,切换后备用环境医保结算清单须完整，行数缺口不得超过阈值,不达标,850,1000 行,CK-02：表 med_ins_settle_dtl 共 850 行，阈值 1000 行，缺口 150 行,INSURANCE.dr.med_ins_settle_dtl.*@851,med_ins_settle_dtl.csv,院内演练方案 2026 年一季度 §3.4（手册第 5 行）,2026-11-24 17:03:52
HM-03,切换后医保前置机须与医保信息系统保持有效对接，回执可查且逐字段校验,待补证据,,3,CK-03：清单第 4 行缺 biz_ts_column，无法取数；CK-04：清单第 5 行未给出 threshold_value，未取数，不参与判定,INSURANCE.dr.医保前置机回执𬭸表.<未登记列>@4 | HIS.dr.his_patient_idx.biz_ts@5,checklist.csv,院内演练方案 2026 年一季度 §4.1（手册第 6 行）,2026-11-24 17:03:52
```

证据行 `系统.环境.表.列@行号` 可反查原始行：HM-03 的 `医保前置机回执𬭸表` 是 GB18030 生僻字表名，原样保留不转问号。

## 6. 界面主路径（桌面窗口）

打开 `python -m drcheck.app` → 导入投送目录 → 核查项表逐条出结论（状态圆点 + 结论 + 实测值 + 手册条目号）→ 人工逐条勾选 → 「确认并生成整改工单」（唯一主按钮，未勾选禁用）→ 导出结论。托盘常驻：关窗不退出，演练日预检 / 挂起待补证据 / 工单回执三类提醒走状态条计数（不弹模态框）。完整截图与四档宽度见 [`../docs/screenshots/`](../docs/screenshots/)。
