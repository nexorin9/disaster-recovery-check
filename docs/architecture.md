# 架构与数据流（docs/architecture.md）

> README 只留速查表；批次状态机、步骤账、审计链与模块细节以本文档为准。
> 视觉基线与令牌表见 [`DESIGN.md`](DESIGN.md)；CLI 参数见 [`cli.md`](cli.md)；终端回显与导出片段见 [`examples.md`](examples.md)。

## 1. 模块地图

```
drcheck/
├── app.py                  # 桌面入口：Store + BatchController + MainWindow + TrayController 接线
├── cli.py                  # 运维排障通道：batch / doctor / replay / export（GUI 优先，CLI 非主形态）
├── model_gateway.py        # 单一 OpenAI-compatible 网关（httpx 直连；4xx 不重试、5xx/超时退避 2 次后降级；审计元数据）
├── ingest/                 # M1 文件投递取数：编码探测 / 手册多级表头+合并单元格 / 清单四元组绑定 / 快照行号回指
├── exec/                   # M2 受限只读执行层【核心差异化】
│   ├── sql_guard.py        #   SQL 只读白名单（sqlparse 分词 + 语句边界判定；多语句/写/DDL/注释绕过/注入/危险函数全拦截）
│   ├── output_contract.py  #   模型六字段输出契约（结论词扫描 + 表列交叉校验 + 违规重写 ≤2 次转降级）
│   ├── schema_probe.py     #   表列/类型预检 + LIMIT 1 试跑 + 批次内缓存（键含环境）+ guard_then_probe 串联
│   ├── readonly_pool.py    #   只读连接池（凭据池内持有；显式 SQL 置会话只读；按环境隔离；驱动懒导入）
│   ├── prompt_builder.py   #   手册条目+清单+阈值摘要 → 提示词对象（落盘只落摘要+sha256）
│   ├── tool_catalog.py     #   院内只读工具目录（类型化入参 + 出参校验 + 可见范围过滤 + 进模型前门禁）
│   ├── degrade.py          #   模型不可达降级（人工勾选模板；三不原则：不出结论/不推进状态/不写回）
│   ├── agent_loop.py       #   模型取数主循环（写码→校验→预检→只读连接真跑→回喂，≤3 轮）
│   └── step_ledger.py      #   步骤级执行账（六项留痕；凭据不入账；JSONL 持久化 + 回放 + 审计包导出）
├── verify/                 # M3 判定与证据层【核心差异化】
│   ├── operators.py        #   确定性算子：max_ts / row_count / checksum / exists（只出实测值+证据行，不下结论）
│   ├── verdict.py          #   六类结论装配（达标/不达标/待补证据/不适用/阈值未配置/未核验）+ 阈值语义
│   ├── kernel.py           #   金标准入口 judge_gold_case + 混淆矩阵 evaluate_gold_matrix
│   ├── thresholds.py       #   运行时阈值解析（Δ/ρ/超时/重试；逐项覆盖；来源留痕；越界拒绝）
│   ├── rules/              #   专用规则器：R1 三合取 / R3 双口径 / R4 步骤账完整性
│   ├── conflicts.py        #   口径冲突检测与挂起（不取平均、不任选其一；裁定回写不复发）
│   ├── baseline.py         #   基线对比五态 + 退步报警 + 跨轮误判清单
│   └── evidence.py         #   证据行回指 system.env.table.column@行号（parse/lookup 反查原始行）
├── adapters/               # M5 院内适配层
│   ├── file_delivery.py    #   文件投递 → Measurement
│   ├── sql_adapter.py      #   跨库只读 SQL → Measurement（六类失败路径统一错误码）
│   ├── asset_ledger.py     #   资产台账只读 HTTP（环境归属/责任科室；部分成功显式标注）
│   ├── interface_monitor.py#   接口监测只读 HTTP（回执错误码非成功判失败而非未知）
│   ├── dialects.py         #   PG/MySQL/ODBC 方言隔离（分页/时间函数/标识符引用/统一错误码映射）
│   ├── permission_export.py#   无权限项 → 可递交的权限申请清单（csv/文本）
│   └── http_base.py        #   读侧统一重试与错误语义
├── state/                  # M4 批次状态与幂等
│   ├── store.py            #   SQLite 十一张表；按核查项一次取全；批次文件锁；bundle 导出/导入
│   ├── migrations.py       #   显式迁移脚本（user_version 跟踪；导入零副作用）
│   ├── batch_state.py      #   批次状态机（五主态 + 待补证据挂起态；归档前置三项）
│   ├── idempotency.py      #   Idempotency-Key 两阶段登记（pending→done）+ 探活重投 + 键冲突拒绝
│   ├── entity_binding.py   #   四元组校验 + 三类歧义拒绝（候选清单；人工指定落库）
│   └── replay.py           #   整场批次回放（纯读取零出站）+ ChainBreak 断点定位 + 审计包导出
├── writeback/              # M6 写回层【核心差异化】
│   ├── itsm_client.py      #   ITSM 工单客户端（八字段严格有序 + Bearer + 幂等键 + 确认门禁 + 内容边界）
│   ├── retry_policy.py     #   退避重试 3 次后显式失败；4xx 不重试；失败清单导出
│   └── report_export.py    #   《灾备切换演练结论》xlsx/csv 六分节导出（含签署位）
├── core/                   # 共享底座
│   ├── errors.py           #   统一错误码表（64 枚，各带处置建议）+ 错误码常量单一来源
│   ├── logging_setup.py    #   结构化日志（JSON 行 + 批次上下文 + 凭据掩码）
│   ├── measurement.py      #   统一内部结构 Measurement（三形态 conformance 契约）
│   └── run_summary.py      #   单批运行摘要（落盘 out/summary.json + CLI 打印）
└── ui/                     # M7 PySide6 桌面层
    ├── main_window.py      #   主屏：顶栏 + 六列核查项表 + 详情 dock + 三态 + 快捷键 + 响应式
    ├── controller.py       #   BatchController：导入→跑批→落库→确认→写回→导出（纯业务，不 import Qt 控件）
    ├── models.py           #   核查项表模型（分页 >200 行；结论筛选；勾选列子类承载）
    ├── delegates.py        #   状态圆点+文字、等宽数值、自绘复选框
    ├── states.py           #   空/错/加载态 + SummaryBar + ConfirmDialog + CheckDetailPanel
    ├── replay_drawer.py    #   步骤回放抽屉（只读步骤账；load_batch 唯一回源，零出站）
    ├── tray.py             #   托盘常驻 + 三类提醒（预检/挂起/回执）+ 事件键去重 + 不可用降级
    ├── theme.py            #   令牌取数口（颜色/字号/间距/圆角/字体栈唯一入口）
    └── icons.py            #   Lucide SVG → QIcon（emoji 不得作图标）
```

## 2. 主数据流（四种取数形态 → 同一 Measurement → 判定 → 写回 → 回放）

```
  院内投送目录 inbox/<批次号>/          只读 SQL（DR_DB_DSN/HIS_DB_DSN）
        │                                │
        ├─ manual.xlsx（多级表头）        ├─ sql_guard 白名单（多语句/写/DDL/注释绕过/注入全拦截）
        ├─ checklist.csv（四元组绑定）    ├─ schema_probe 预检 + LIMIT 1 试跑（错列→待补证据）
        ├─ thresholds.json（Δ/ρ/超时）    ├─ readonly_pool 真跑（凭据池内持有，会话只读）
        └─ snapshots/*.csv               │
        │                                │
        ▼                                ▼
  资产台账 GET / 接口监测 GET（Bearer + 部分成功显式标注）
        │                                │
        └────────────┬───────────────────┘
                     ▼
        统一内部结构 Measurement（九字段；三形态 conformance 逐字段相等，仅 tool_name 不同）
                     ▼
        verify/ 确定性算子（max_ts/row_count/checksum/exists）+ 规则器（R1 三合取/R3 双口径/R4 步骤账）
                     ▼
        六类结论：达标 / 不达标 / 待补证据 / 不适用 / 阈值未配置 / 未核验
        （阈值未配置或证据不全 ⇒ 一律不判达标；模型只贡献取数方向，不下结论）
                     ▼
        state/store.py 落库（批次/条目/核查项/实测值/证据/步骤账）+ 状态机（待补证据项 ⇒ 停「核验中」）
                     ▼
        人工逐条勾选确认 → writeback/itsm_client.py POST /api/v1/tickets
        （八字段严格有序 + Idempotency-Key=sha256(批次号:核查项) + 退避重试 3 次 + 非 2xx 不推进状态）
                     ▼
        回执号落 receipts 表（可反查结论↔工单）→ report_export.py 六分节结论报告（签署位）
                     ▼
        state/replay.py 整场回放（纯读取零出站）+ 审计包（txt+csv+步骤账 JSONL）交检查组/内审
```

## 3. 批次状态机

```
  未导入 ──► 切换中 ──► 核验中 ──► 已判定 ──► 已归档
              ▲          │  ▲
              │          ▼  │
              │      待补证据（挂起态，由核查项结论派生，非第六主态）
              │          │
              └──────────┘
  规则：任一核查项「待补证据」⇒ 核验中→已判定 被拒（E_INVALID_TRANSITION）；补齐后自动放行。
  归档前置三项：核查项全部有结论 ∧ 无挂起项 ∧ 写回回执齐全——缺一被拒（E_ARCHIVE_PRECONDITION）。
  迁移表落盘（表名+允许源态+目标态+触发者），UI 状态条与结论报告引用；非法跃迁记错误码进事件账。
```

## 4. 步骤账与审计链

- **六项留痕**：SQL 原文 / 入参（脱敏）/ 结果首行 / 耗时 / 操作者 / 证据行 + 步骤序号 + 核查项 id + 时刻；阈值解析、R1 三路取数、模型写码执行、写回动作各落一条。
- **凭据不入账**：连接串与口令只存在于连接池内部；入参只记参数名与脱敏值；提示词只存 sha256 + 掩码摘要。
- **回放**：按批次顺序重放步骤账 + 模型调用元数据 + 判定事件 + 写回事件；纯读取（数据库与模型出站调用计数为 0）；一致率 100% 有用例锁住。
- **断点定位**：ChainBreak 标出缺环（如有实测值无判定依据、有判定无证据行、有结论无回执）。
- **审计包**：结构化文本 + csv + 步骤账 JSONL（条数与库内一致，可回填双源核对），交检查组与内审留档。

## 5. 关键不变量（与 README 一致，此处给代码落点）

| 不变量 | 代码落点 | 守门测试 |
|--------|----------|----------|
| 阈值未配置 ⇒ 不判达标 | `verify/verdict.py` / `verify/thresholds.py` | `tests/test_thresholds.py` / `tests/test_verify_gold.py` |
| 证据行必带锚点可反查 | `verify/evidence.py`（EntityRef/parse/lookup） | `tests/test_verify_gold.py` |
| 三形态产出同一 Measurement | `core/measurement.py` + 三 adapter | `tests/test_conformance.py` |
| 模型不下结论（结论词即违规） | `exec/output_contract.py` / `exec/agent_loop.py` | `tests/test_output_contract.py` / `tests/test_agent_loop.py` |
| 写回唯一且幂等 | `state/idempotency.py` + `writeback/itsm_client.py` | `tests/test_idempotency.py` / `tests/test_itsm_client.py` |
| 非 2xx 不推进状态 | `writeback/retry_policy.py` + `state/batch_state.py` | `tests/test_writeback_retry.py` |
| 凭据不进产物 | `core/logging_setup.py` / `exec/step_ledger.py` | `tests/test_logging.py` / `tests/test_step_ledger.py` |
| 待补证据 ⇒ 批次挂起 | `state/batch_state.py`（effective_state） | `tests/test_state_machine.py` |
| 歧义拒绝不猜库 | `state/entity_binding.py` | `tests/test_entity_binding.py` |
| 降级三不原则 | `exec/degrade.py` | `tests/test_degrade.py` |
