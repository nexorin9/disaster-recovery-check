# tests/stress · 压力集（合成数据）

> **隔离声明**：本目录全部数据由 `generate.py` 以固定随机种子合成，
> **不参与金标准与通过判定**；金标准只认 `tests/gold/`。
> 禁止用压力集上的结果声称产品准确率。

## 用途

- `test_perf.py` / 基准对比（task 43 / 6）：≥200 条核查项的端到端耗时、失败分布与超时退避统计；
- 鲁棒性验证：大表扫描、GBK/GB18030 混编表名、字段缺失、重复条目号、超长字段、单侧缺表、阈值冲突、模型幻觉 SQL。

## 重新生成

```bash
python tests/stress/generate.py --out tests/stress/
```

- 固定种子（默认 `20261124`），同一命令重复执行产出**字节一致**的数据集（xlsx 属性与 zip 时间戳已归一）；
- **不依赖网络**：生成器纯本地；断网环境直接使用本目录已生成集即可；
- 生成物清单：`stress_checklist.csv`（gb18030）、`stress_manual.xlsx` / `stress_manual_v2.xlsx`（口径冲突用）、
  `stress_thresholds.json` / `stress_thresholds_v2.json`、`snapshots/*.csv`、`stress_hallucination_sql.jsonl`、`generate-summary.json`。
