# 金标准夹具（tests/gold）

> 用途：判定内核的**可证伪评测**。在判定内核实现之前冻结人工标注用例，跑混淆矩阵，证明「判得对」。
> 本夹具是 spec §6 的首版：院内真实签批结论表在本轮环境不可得，故**人工按「手册条目对照表」结构逐条撰写并标注**；真实结论表到位后逐条替换，替换前**不得**对外宣称「院内真实金标准」。

## 1. 标注流程（每例须走完三级）

1. **信息科运维岗初标**：按 spec §4 判定规则表（R1–R6 及依据文号），从 `input` 的结构化事实（核查项四元组 + 阈值 + 实测事实/证据）逐条人工推演 `expected_verdict`；`expected_basis` 从三个文号出处或「经验推断」四者中择一写明；`expected_source` 写数据事实来源（文件投递快照 / 只读 SQL / 正式接口）。
2. **灾备负责人复核**：逐条复核初标结果，重点核对边界值（滞后恰等于 Δ、行数比恰等于 ρ、行数恰等于阈值）、脏行跳过口径、以及六类负例的触发条件是否唯一。
3. **第三人裁定分歧**：初标与复核不一致的用例，由未参与前两级的第三人（演练负责人）终裁；裁定结论记入本 README 第 6 节「裁定记录」，并同步更新第 3 节 sha256。

本轮首版中，第 1、2 级由开发代理分别以运维岗 / 灾备负责人角色执行，每例推演仅依据 spec §4 规则表人工完成；第 3 级裁定通道保留（见第 6 节）。

## 2. 防泄漏声明

- 夹具**不由规则生成器产出**：`expected_verdict` 全部为人工按规则表推演，**严禁**用产品判定代码（`drcheck/verify/**`）批量生成 `expected_verdict`（自证循环）。
- 夹具中 `expected_checksum` 的两个 sha256 常量（GOLD-006/042/051）由标注者对自撰快照行值用 `python -c "import hashlib;..."` 实算得出，仅作参照数据，不参与结论生成。
- 生成数据（如有）只进 `tests/stress/`，不参与通过判定；本轮未产出任何生成数据。
- 夹具在判定内核（`drcheck/verify/kernel.py`）实现之前冻结；`tests/gold/test_gold_schema.py` 校验 sha256 与 README 记录一致，防事后篡改。

## 3. 冻结时间与校验值

- 冻结时间：**2026-12-24 17:07（+08:00）**（早于判定内核实现）
- SHA256(tests/gold/cases.jsonl) = `9de10206680f64b53bf4c3cf8ab88f241c814fc9114f42b9a689b6aa3b6e6c9d`
- 校验命令：`python -c "import hashlib; print(hashlib.sha256(open('tests/gold/cases.jsonl','rb').read()).hexdigest())"`

## 4. 规模与构成

- 总例数 **57**：正样本 26 条，负样本 **31** 条（占比 **54.4% ≥ 50%**）。
- 六类负例分布（每类 ≥ 3）：应判不出 **6** / 应拒绝 **5** / 应判错 **6** / 字段缺失 **5** / 口径冲突 **4** / 模型幻觉 **5**。
- `expected_verdict` 分布：达标 12 / 不达标 8 / 待补证据 25 / 不适用 4 / 阈值未配置 5 / 未核验 3。
  - 其中「不达标 8」= 直白不达标 2（GOLD-013/014，正样本）+ 应判错陷阱 6（负样本）。
- 场景覆盖：`system_code` ∈ {HIS, INSURANCE, LIS, EMR, PACS, ASSET}；`env` ∈ {dr, prod}；指标 ∈ {max_ts, row_count, checksum, exists, r1_conjunction, r3_dual}；三个季度演练批次（截止时刻、Δ、ρ 组合各不相同）。
- 六类负例语义：① 应判不出＝关键业务清单未登记该表；② 应拒绝＝只读账号无该 schema 权限；③ 应判错＝时间戳达标但行数缺口超阈（只看时间戳会误判）；④ 字段缺失＝清单缺 `biz_ts_column`；⑤ 口径冲突＝两份手册阈值不同；⑥ 模型幻觉＝模型引用不存在的列名/表名。

## 5. input 字段结构

| 字段 | 含义 |
|---|---|
| `input.check_item` | 手册条目要求的核查项绑定（意图）：九字段同关键业务清单（含 `row_no`）。`facts.registered=false` 时表示清单**未实际登记**该行。 |
| `input.manual_item` | 手册条目：`item_no`（权威锚）/ `item_text` / `applicable`。 |
| `input.thresholds` | 院内运行时阈值输入：`business_cutoff_at`（业务截止时间）等。 |
| `input.facts.source` | 数据事实来源：文件投递快照 / 只读 SQL / 正式接口。 |
| `input.facts.registered` | 关键业务清单是否登记该表（false → 应判不出）。 |
| `input.facts.permission` | 只读账号权限：granted / denied（denied → 应拒绝）。 |
| `input.facts.measured` | 本轮是否已执行取数（false → 未核验）。 |
| `input.facts.model_unreachable` | 模型是否不可达（true → 降级未核验）。 |
| `input.facts.snapshot` | 表快照事实：`file` / `header` / `rows`（行序即文件行序，表头为第 1 行）。null 表示未取到。 |
| `input.facts.expected_checksum` | checksum 指标的生产侧基准摘要（sha256）。 |
| `input.facts.r1` | R1 三合取事实：`channel_reachable` / `receipt_valid` / `settle_sent`（true/false/null）。 |
| `input.facts.r3` | R3 双口径事实：`delta_minutes` / `rho` / `dr_rows` / `prod_rows`。 |
| `input.facts.threshold_conflict` | 口径冲突事实：`field` / `value_a` / `value_b` / `source_a` / `source_b`。 |
| `input.facts.model_referenced_column` | 模型写码引用的列名（快照表头中不存在 → 模型幻觉）。 |
| `input.facts.model_referenced_table` | 模型写码引用的表名（与清单登记不一致 → 模型幻觉）。 |

顶层六字段：`case_id` / `input` / `expected_verdict` / `expected_basis` / `expected_source` / `is_negative`，另加 `negative_class`（非负样本为 null）。

## 6. 裁定记录（第三人裁定）

- 暂无。首版冻结后若发现夹具标注确有错误，按第 1 节流程由第三人裁定修正，并在本节留痕（用例号 / 原标注 / 裁定结论 / 理由），同时更新第 3 节 sha256。