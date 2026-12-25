# bench · 人工基线基准对比（task 6）

> 本目录为基准对比专用：**样本对齐、口径固定、基线独立实现**。
> 与压力集（`tests/stress/`，故意错位、不参与通过判定）不同，
> 基准样本要能跑出**有意义的判定分布**（达标 / 不达标 / 待补证据混合）。
> 人工基线 40 分钟/批为 spec §1 现场现状取值，**经验推断 / 待实测**，不是实测数字。

## 复现命令

```bash
# 产品根目录执行；退出码 0，报告落 reports/benchmark.json
python -m bench.benchmark --out reports/benchmark.json

# 样本缺失时按固定种子（20260601）确定性重新生成
python -m bench.make_samples --out bench/samples
```

`bench/` 是带 `__init__.py` 的包，`python -m bench.benchmark` 直接可跑（已验证）。

## 文件

| 文件 | 用途 |
|---|---|
| `make_samples.py` | 基准样本确定性生成（固定种子，可重跑；xlsx 属性与 zip 时间戳归一） |
| `samples/` | 生成物：`checklist.csv`（48 条，utf-8）、`manual_bench.xlsx`、`thresholds.json`、`snapshots/*.csv`（8 张；`lis_qc_result` 刻意缺快照） |
| `manual_baseline.py` | 人工口径基线：逐表打开快照 → 看最大时间戳 → 人工比阈值；**独立实现，不 import drcheck** |
| `benchmark.py` | 对比入口：产品端到端（run_batch，真实测量）vs 人工基线（40 分钟折算 + 机器耗时次要参考），逐条比对差异，落 report.json |
| `test_benchmark.py` | 可复现性守门：退出码 0；两次运行判定结论字段一致（耗时允许波动）；基线模块无 drcheck import |

## 样本设计（48 条 · 3 库 9 表 · 12 时间戳列）

- **对齐**：清单四元组（system_code/env/table_name/biz_ts_column）与快照列名完全对齐；
  system_code 按表归属库派生，防误标；阈值齐全（每条都有 threshold_value）。
- **结论分布（预期 = 产品实测，已验证一致）**：达标 22 / 不达标 9 / 待补证据 17。
- **待补证据三个来源**（都是真实边界，不是错位）：
  1. 单侧库缺快照：`lis_qc_result` 灾备侧未导出（4 条）；
  2. 空表无可解析时间戳：`his_settle_main` 0 行（1 条 max_ts）；
  3. checksum 缺生产侧基准：与判定内核口径一致，一律挂起（12 条）。
- **不达标来源**：时间戳滞后超阈（4 条 max_ts）、行数缺口（4 条 row_count）、空表（1 条 exists）。
- 时间戳列覆盖：9 表 × 2 列轮转取 12 列词表，12 个时间戳列全覆盖。

## 对比口径（固定）

同一批核查项（48 条）、同一套阈值（`samples/thresholds.json`）、同一份结论口径
（达标 / 不达标 / 待补证据 / 阈值未配置）。逐条比对两侧**结论与实测值**：

- 产品侧 = `drcheck.batch.run_batch` 全路径真实测量；
- 人工侧 = `manual_baseline.py` 独立实现（csv/json 解析、时间戳比较、结论装配都不经 drcheck）；
- 「待补证据」项两侧一致：**不出结论、挂起列原因**，不得静默判达标。

## 耗时口径

| 侧 | 取值 | 性质 |
|---|---|---|
| 人工基线 | 40 分钟/批 → 每条 50 秒（48 条折算） | **经验推断 / 待实测**（spec §1「跨库比对一次约 40 分钟」，按同批条数折算，折算系数 1：一次完整跨库比对 = 本样本一批） |
| 人工基线脚本机器耗时 | report.json `manual_baseline.machine_elapsed_ms` | 次要参考（机器时间 ≠ 人工时间，不得冒充） |
| 本产品端到端 | report.json `product_end_to_end.wall_ms` | **真实测量**（墙钟） |

spec §3 验收承诺为「3 分钟内拿到逐条结论」；实测远快于该上限时**如实写实测值并解释，不凑数**。