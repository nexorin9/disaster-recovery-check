# 本机安装说明（install.md）

> 适用：信息科运维机**本地安装**（Windows 为主，macOS / Linux 兼容）；
> 本机运行、**不对外开端口**（等保语境下最小暴露面）。
> 子命令参数与退出码口径见 `docs/cli.md`。

## 1. 环境要求

* Python ≥ 3.10（本轮验证环境：3.10.11）；
* Windows 10 / 11（主形态，桌面窗口 PySide6）；macOS 12+ 与主流 Linux 发行版兼容。

## 2. 在线安装（Windows 优先）

```bat
cd disaster-recovery-check
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

macOS / Linux：

```sh
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

**兼容差异**：

* PySide6：无显示环境（服务器 / CI）跑界面测试用 `QT_QPA_PLATFORM=offscreen`
  （`tests/conftest.py` 已默认注入）；
* psycopg：`psycopg[binary]` 的 wheel 覆盖 Windows / macOS / 主流 Linux；
  个别无 wheel 的架构需源码编译（先装 libpq 开发包）；
* 路径约定：状态库默认 `~/.dr-check/state.db`，三平台语义一致；
* 清单 csv 编码：读取时自动探测 GB18030 / GBK / UTF-8，CRLF / LF 换行均兼容。

## 3. 离线安装（内网 / 演练当天隔离网）

**办法一：wheel 目录（`pip download` 预打包）**。在有外网的机器上：

```bat
pip download -r requirements.txt -d wheels\
```

把 `wheels\` 目录拷进内网目标机后：

```bat
.venv\Scripts\activate
pip install --no-index --find-links wheels\ -r requirements.txt
```

**办法二：内网私有 PyPI 镜像**（Nexus / Artifactory 等）：

```bat
pip config set global.index-url <内网镜像地址>
pip install -r requirements.txt
```

**缺驱动不阻塞自检**：`pymysql` / `psycopg` 未装时，`doctor` 把「驱动缺失」
列为**缺项**并给出安装建议——不崩溃、**不静默降级为本地替身**；补装后
重跑 `doctor` 直至全绿。

## 4. 目录与权限

| 目录 / 文件 | 用途 | 说明 |
|-------------|------|------|
| `~/.dr-check/` | 状态库 `state.db` + 批次锁文件 | 环境变量 `DRCHECK_HOME` 可覆盖；演练当天换盘时指向可写目录 |
| `inbox/<批次号>/` | 投送材料（手册 xlsx、清单 csv、`thresholds.json`、`snapshots/`） | 界面「导入演练批次」与 `batch --sample` 的取料目录 |
| `out/` | 跑批结论 `verdicts.csv` + `summary.json` | `doctor` 探测其可写性 |
| `logs/` | 结构化日志（JSON 行、凭据已掩码） | 发布前清理 |
| `.env` | 凭据填写（复制 `.env.example`） | 已被 `.gitignore` 排除，不入仓库 |

**凭据**：一律从环境变量读（十二个变量见 `.env.example`）；任何命令输出与
落盘文件不含凭据明文（`doctor` 输出中 DSN 口令段 / Token / API Key 掩码为 `***`）。

**只读账号权限申请入口**：核查项因无权限跑不起来时（`E_DB_NO_PERMISSION` /
`E_SCHEMA_NO_PERMISSION`），用权限申请清单导出功能
（`drcheck/adapters/permission_export.py`，界面「导出权限申请清单」入口）
生成 csv + 纯文本申请清单，递交信息科补授权后重跑——不越权取数、不静默跳过。

## 5. 演练当天 checklist

1. [ ] 跑 `python -m drcheck.cli doctor`，**全绿（退出码 0）**；有缺项按
       修复建议补齐后重跑，有错误（退出码 2）先修硬错误；
2. [ ] 投送材料：切换手册 xlsx、关键业务清单 csv、`thresholds.json`、
       备用库快照放入 `inbox/<批次号>/`；
3. [ ] 跑批：界面主路径导入批次并核查，或无人值守
       `python -m drcheck.cli batch --sample inbox\<批次号> --out out`
       （batch 只出结论不写回）；
4. [ ] **逐条确认**：界面对每条结论人工勾选确认——未确认项一律不外发；
5. [ ] 生成工单：确认后点「确认并生成整改工单」（ITSM 幂等写回，回执可反查）；
6. [ ] 导出报告：`python -m drcheck.cli export --batch-no <批次号> --format xlsx --out reports\`；
7. [ ] 导出审计包：`python -m drcheck.cli replay --batch-no <批次号> --audit-package audit\<批次号>\`；
8. [ ] 把六分节结论报告与审计包交检查组；演练负责人在签署位人工签署
       （演练总评由人签署，报告只含实测值与证据）。

## 6. 自检与排障

* 子命令参数、doctor 自检项清单与退出码口径：`docs/cli.md`；
* `doctor` 退出码 2（连接失败等硬错误）：核对 `DR_DB_DSN` / `HIS_DB_DSN`
  的主机端口与演练机到库网络后重跑；
* 跑批失败：看 stderr 的 `[错误码]` 与处置建议（错误码单一事实来源
  `drcheck/core/errors.py`）；明细日志在 `logs/drcheck.log`（已掩码）。