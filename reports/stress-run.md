# reports/stress-run.md · 性能与鲁棒性压测结果（task 43）

> **隔离声明**（沿用 `tests/stress/README.md`）：压力集全部数据由 `tests/stress/generate.py`
> 以固定随机种子（20261124）合成，**不参与金标准与通过判定**；本报告**不声称产品准确率**，
> 只记录真实测量的耗时、失败分布与鲁棒性结果。耗时数字均为实测值，不写形容词。
>
> 复现命令（产品根目录）：
> `python -m pytest tests/stress/test_perf.py -q -p no:cacheprovider -s`
> （指标 JSON 在 `===STRESS_METRICS_JSON===` 标记块内打印；本报告数字取自该次真实运行。）

## 1. 规模

| 维度 | 数值 |
|---|---|
| 核查项 | **210 条**（≥200 达标） |
| 库 / 表 / 时间戳列 | 3 库 × 9 表 × 12 个时间戳列（快照实有 8 表，`lis_qc_result` 单侧缺表） |
| 清单编码 | gb18030（含生僻字 𬭸 表名 7 条） |
| 投送目录组装 | fixture 内把 `stress_thresholds.json` 重命名为 `thresholds.json`、`snapshots/{库}_{表}.csv` 去前缀为 `snapshots/{表}.csv`，以符合 `resolve_inputs` 规范；**未改 batch.py 与 generate.py** |

## 2. 端到端耗时（真实测量）

主路径 = `drcheck.batch.run_batch` 全路径（手册/清单解析 → 文件投递取数 → 确定性判定 → 落 `verdicts.csv` + `summary.json`）。

| 指标 | 数值 | 口径 |
|---|---|---|
| 端到端墙钟耗时 | **181.195 ms**（RunSummary.elapsed_ms = 179 ms） | `time.perf_counter` 包住 run_batch 调用 |
| 每条平均耗时 | **0.862835 ms/条** | 墙钟 ÷ 210 条 |
| 每条 p50 | **0.292 ms** | 逐条 `judge_check_item`（与 run_batch 主路径同一调用）实测，210 样本，nearest-rank |
| 每条 p90 | **0.414 ms** | 同上 |
| 每条 max | **0.6584 ms** | 同上 |

## 3. 失败分布（按统一错误码分类）

核查项级（210 条）结论分布：**达标 94 / 不达标 15 / 待补证据 75 / 阈值未配置 26**。
手册条目级（run_batch 归并，一条手册条目下取最需人工处理的结论）：达标 0 / 不达标 9 / 待补证据 181 / 阈值未配置 18——压力集故意错位导致多数手册条目下挂有待补证据核查项，属预期。

| 统一分类 | 错误码 / 子码 | 条数 | 占比（/210） | 来源 |
|---|---|---|---|---|
| 待补证据 | `CHECKSUM_NO_PRODUCTION_BASELINE`（checksum 缺生产侧基准，无独立错误码） | 50 | 23.8% | 端到端实测 |
| 待补证据 | `E_DB_TABLE_COLUMN_MISSING`（快照内无该列：清单 biz_ts_column 与快照列名故意错位） | 15 | 7.1% | 端到端实测 |
| 待补证据 | `E_SNAPSHOT_MISSING`（快照缺失：生僻字 𬭸 表名 5 条走快照读取路径） | 5 | 2.4% | 端到端实测 |
| 待补证据 | `E_FIELD_MISSING`（清单缺 biz_ts_column） | 5 | 2.4% | 端到端实测 |
| 阈值未配置 | `E_THRESHOLD_MISSING` | 26 | 12.4% | 端到端实测 |
| 权限 | `E_DB_NO_PERMISSION` | 替身注入验证 | — | **替身注入**（真实端点未实连） |
| 超时 | `E_DB_TIMEOUT` | 替身注入验证 | — | **替身注入**（真实端点未实连） |
| 不可解析 | `E_FILE_UNDECODABLE` | 替身注入验证 | — | **替身注入**（真实端点未实连） |
| 模型不可达 | `E_MODEL_UNREACHABLE` | 替身注入验证 | — | **替身注入**（真实端点未实连） |

**「待补证据」占比高（75/210 = 35.7%）是预期行为**，原因全部来自压力集的鲁棒性设计，
不得为了数字好看去改压力集：

1. `generate.py` 故意让清单 `biz_ts_column`（`TS_COLUMNS[(idx*5)%12]`）与快照列名
   （`TS_COLUMNS[t_idx%12]`）**不完全对齐** → 列不存在类待补证据；
2. 每 29 条一个生僻字 𬭸 表名，快照侧**刻意无此表** → 快照缺失类待补证据；
3. checksum 指标缺生产侧基准（expected_checksum），判定内核口径一律挂起 → 待补证据；
4. 约 12% 条目缺 `threshold_value` → 阈值未配置（不判达标）；约 6% 条目缺 `biz_ts_column` → 字段缺失。

### 替身注入路径明细（真实端点未实连，如实标注）

| 路径 | 注入方式 | 断言结果 |
|---|---|---|
| 权限 | 替身连接抛原生异常 pgcode `42501` | `ReadOnlySqlAdapter.measure` → `E_DB_NO_PERMISSION`；连接池探活同码失败且**只作废 dr 环境连接，prod 不受污染** |
| 超时（HTTP 读） | `httpx.MockTransport` 恒抛 `ConnectTimeout`，`retry=3` | **退避重试 3 次（共 4 次请求）后显式失败** `E_DB_TIMEOUT`；退避序列实测 `[0.25, 0.5, 1.0]` 秒（base 0.25 × 2^n） |
| 超时（只读 SQL 视图） | 替身连接抛原生异常 pgcode `57014` | `E_DB_TIMEOUT`（dialects.map_db_error 统一映射） |
| 不可解析 | 投送目录放入 utf-8/gbk/gb18030 均解不出的字节文件 | `read_snapshot` → `E_FILE_UNDECODABLE`，不猜编码、不静默跳过 |
| 模型不可达 | `ModelGateway` 注入 MockTransport 恒抛 `ConnectTimeout` | 重试 2 次（共 3 次请求，退避 `[0.5, 1.0]` 秒）后**降级**：`degraded=True`、`error_code=E_MODEL_UNREACHABLE`、`payload=None`，不出结论（spec §8 口径） |

**不静默改写实测值**：全部 75 条待补证据 + 26 条阈值未配置项的 `observed_value` 一律为空串
（测试逐条断言，`observed_value_not_rewritten: true`），没有任何失败项被填成缺省数。

## 4. 鲁棒性验证（三组 + 大表扫描，无未捕获异常、无进程崩溃）

异常类型白名单：探针内只允许 `DrcheckError`；其余类型一律判失败（pytest 内断言）。

| 组 | 内容 | 结果 |
|---|---|---|
| 大表扫描 | 压力集 **8 张快照全量**过四个确定性算子（`op_row_count` / `op_exists` / `op_max_ts` / `op_checksum`），共扫描 **844 数据行** | 无白名单外异常，批次未崩溃 |
| GBK 混编表名 | 生僻字 𬭸 表名路径：清单 gb18030 字节含 `𬭸` 原样；7 条核查项全部走「快照缺失 → 待补证据」；证据行携带表名**原样保留**（未被替换成 `?` 或转义码） | 无白名单外异常 |
| 字段缺失三组 | ① max_ts 缺 `biz_ts_column` ② checksum 缺 `biz_ts_column` ③ `biz_ts_column` 指向快照内不存在的列——各跑一次 | 三组全部判**待补证据**且 `observed_value` 为空，无白名单外异常 |

## 5. 测试结论

`tests/stress/test_perf.py` 共 **10 个用例全绿**（规模/耗时记录、失败分布、超时退避 3 次、
权限/模型不可达/不可解析替身注入、鲁棒性三组），退出码 0。
收尾回归命令与结果见主 Agent 汇报；本报告数字与 `===STRESS_METRICS_JSON===` 输出一致。