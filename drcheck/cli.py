# -*- coding: utf-8 -*-
"""灾备切换核查 · 命令行入口（task id 44 · 运维排障通道）。

命令行只作运维与排障通道：桌面窗口是主形态，四个子命令不扩成第二套完整入口。

* ``batch``   —— 无界面跑批（供无人值守）：读投送材料 → 出逐条结论 → 写结论表。
                **只出结论不写回**：工单生成只经界面主按钮或显式确认流程，
                未确认项一律不外发（写回门禁在 writeback/itsm_client.py）。
* ``doctor``  —— 部署自检（演练前一天跑）：依赖可导入 / 环境变量齐备 /
                两端数据库连通性 / 模型端点可达性 / 磁盘可写与批次目录可用；
                输出缺失清单与修复建议；退出码三态 0=全部就绪 / 1=有缺项 /
                2=有错误（连接失败等硬错误）。凭据只读环境变量，输出全部掩码；
                缺项显式报缺，不静默降级为本地替身。
* ``replay``  —— 批次回放（纯读取、零出站）：还原取数链路并点名断点
                （ChainBreak）；``--audit-package`` 导出审计包（txt+csv+JSONL）。
* ``export``  —— 导出《灾备切换演练结论》六分节报告（xlsx / csv）。

错误码退出码口径（既有，不改）：业务异常 :class:`~drcheck.core.errors.DrcheckError`
一律打印 ``[错误码] 标题：消息`` 与处置建议并以退出码 2 结束。
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from .batch import run_batch
from .core.errors import DrcheckError, describe
from .exec.readonly_pool import (
    DRIVER_PSYCOPG,
    _driver_for_dsn,  # 复用连接池的 DSN scheme → 驱动映射单一事实来源，不另起同义说法
    make_psycopg_factory,
    make_pymysql_factory,
    mask_dsn,
)
from .state.replay import export_audit_bundle, replay_batch
from .state.store import Store
from .verify.verdict import VERDICT_MISSING
from .writeback.report_export import export_conclusion_report, report_input_from_store

# ---------------------------------------------------------------------------
# batch
# ---------------------------------------------------------------------------


def cmd_batch(args: argparse.Namespace) -> int:
    """无界面跑批：跑一次批次并打印运行摘要（只出结论，不写回）。"""
    result = run_batch(Path(args.sample), Path(args.out), args.batch_no)
    summary = result.summary

    print("灾备切换核查 · 批次运行摘要")
    print(f"  批次号        ：{summary['batch_no']}")
    print(f"  手册条目      ：{summary['manual_items']} 条（判定 {summary['judged_items']} 条）")
    print(f"  清单核查项    ：{summary['checklist_items']} 条")
    print(f"  不适用条目    ：{summary['not_applicable_items']} 条")
    print(f"  缺条目号脏行  ：{summary['missing_anchor_rows']} 行")
    print(f"  跳过的空行    ：{summary['skipped_empty_rows']} 行")
    print(f"  清单编码探测  ：{summary['checklist_encoding']}")
    counts = summary["verdict_counts"]
    print("  结论分布      ：" + "  ".join(f"{name} {value}" for name, value in counts.items() if value))
    if result.issues:
        print("  解析提示：")
        for issue in result.issues:
            print(f"    - {issue}")
    print(f"  结论表        ：{summary['out_file']}")
    print("  写回边界      ：本命令只出结论不写回——工单生成只经界面主按钮或显式确认流程，未确认项一律不外发")
    return 0


# ---------------------------------------------------------------------------
# doctor（部署自检）
# ---------------------------------------------------------------------------

#: 自检三态（退出码口径：0=全部就绪 / 1=有缺项 / 2=有错误）。
STATUS_OK = "就绪"
STATUS_MISSING = "缺项"
STATUS_ERROR = "错误"

#: 依赖逐项自检清单（缺驱动列缺项，不静默降级为本地替身）。
DEPENDENCY_MODULES: tuple[str, ...] = (
    "openpyxl",
    "pypdf",
    "httpx",
    "sqlparse",
    "psycopg",
    "pymysql",
)

#: 每个依赖的修复建议（缺项输出用）。
DEPENDENCY_FIX_HINTS: dict[str, str] = {
    "openpyxl": "pip install openpyxl（读切换手册 xlsx 与导出结论报告）",
    "pypdf": "pip install pypdf（PDF 材料解析）",
    "httpx": "pip install httpx（正式接口调用与模型端点探测）",
    "sqlparse": "pip install sqlparse（SQL 只读白名单解析）",
    "psycopg": "pip install \"psycopg[binary]\"（灾备侧 PostgreSQL 只读连接）",
    "pymysql": "pip install PyMySQL（生产侧 MySQL 只读连接）",
}

#: 必需环境变量（对照 .env.example 十二项；DRCHECK_HOME 可选，不参与缺项判定）。
REQUIRED_ENV_VARS: tuple[str, ...] = (
    "DR_DB_DSN",
    "HIS_DB_DSN",
    "ITSM_BASE_URL",
    "ITSM_API_TOKEN",
    "ASSET_LEDGER_BASE_URL",
    "ASSET_LEDGER_TOKEN",
    "INTERFACE_MONITOR_BASE_URL",
    "INTERFACE_MONITOR_TOKEN",
    "LLM_BASE_URL",
    "LLM_API_KEY",
    "LLM_MODEL",
    "LLM_TIMEOUT",
)

#: 两端数据库的 DSN 变量（按环境顺序自检）。
DSN_VARS: tuple[tuple[str, str], ...] = (("DR_DB_DSN", "dr"), ("HIS_DB_DSN", "prod"))


@dataclass
class DoctorItem:
    """一条自检结果（detail 中出现的 DSN / Token / API Key 一律已掩码）。"""

    name: str
    status: str
    detail: str = ""
    suggestion: str = ""

    def render(self) -> str:
        return f"[{self.status}] {self.name}：{self.detail}"


@dataclass
class DoctorReport:
    """自检汇总：逐项结果 + 三态退出码。"""

    items: list[DoctorItem] = field(default_factory=list)

    @property
    def missing(self) -> list[DoctorItem]:
        return [item for item in self.items if item.status == STATUS_MISSING]

    @property
    def errors(self) -> list[DoctorItem]:
        return [item for item in self.items if item.status == STATUS_ERROR]

    @property
    def exit_code(self) -> int:
        """三态退出码：2=有错误（连接失败等硬错误）优先于 1=有缺项，全就绪为 0。"""
        if self.errors:
            return 2
        if self.missing:
            return 1
        return 0

    def verdict_text(self) -> str:
        if self.errors:
            return (
                f"自检结论：有错误（退出码 2）——硬错误 {len(self.errors)} 项、"
                f"缺项 {len(self.missing)} 项；先修硬错误再补缺项，修完重跑"
            )
        if self.missing:
            return f"自检结论：有缺项（退出码 1）——缺项 {len(self.missing)} 项；按修复建议补齐后重跑"
        return "自检结论：全部就绪（退出码 0）"


def _module_available(name: str) -> bool:
    """依赖可导入性探测（find_spec 只看装没装，不真正 import 触发副作用）。"""
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _check_dependencies(module_available: Callable[[str], bool]) -> list[DoctorItem]:
    """自检项①：依赖逐项可导入；缺驱动列缺项并给安装建议（不静默降级本地替身）。"""
    items: list[DoctorItem] = []
    for name in DEPENDENCY_MODULES:
        if module_available(name):
            items.append(DoctorItem(f"依赖 {name}", STATUS_OK, "可导入"))
            continue
        hint = DEPENDENCY_FIX_HINTS.get(name, f"pip install {name}")
        if name in (DRIVER_PSYCOPG, "pymysql"):
            hint += "；缺驱动只列缺项，不静默降级为本地替身"
        items.append(DoctorItem(f"依赖 {name}", STATUS_MISSING, "未安装（不可导入）", hint))
    return items


def _check_env_vars(environ: Mapping[str, str]) -> list[DoctorItem]:
    """自检项②：环境变量齐备（对照 .env.example）；缺项逐个列出变量名。"""
    items: list[DoctorItem] = []
    missing: list[str] = []
    for name in REQUIRED_ENV_VARS:
        if (environ.get(name) or "").strip():
            continue
        missing.append(name)
        items.append(
            DoctorItem(
                f"环境变量 {name}",
                STATUS_MISSING,
                "未配置",
                f"复制 .env.example 为 .env 并填写 {name}（{describe('E_PERMISSION_MISSING')}）",
            )
        )
    if not missing:
        items.insert(0, DoctorItem("环境变量", STATUS_OK, f"{len(REQUIRED_ENV_VARS)} 个必需变量均已配置（对照 .env.example）"))
    return items


def _probe_db_dsn(var: str, dsn: str) -> DoctorItem:
    """探测一端数据库连通性（复用连接池工厂：建连即置会话只读）。

    口径：DSN 无法识别驱动 / 连接失败 → 错误（硬错误）；缺驱动 → 缺项
    （显式报缺，不静默降级本地替身）；连通 → 就绪。展示文本全程掩码 DSN。
    """
    name = f"数据库连通性 · {var}"
    try:
        driver = _driver_for_dsn(dsn)
    except DrcheckError as exc:
        return DoctorItem(
            name, STATUS_ERROR, f"DSN 无法识别驱动（目标 {mask_dsn(dsn)}）", f"{exc.hint}（{describe(exc.code)}）"
        )
    try:
        factory = (
            make_psycopg_factory(dsn)
            if driver == DRIVER_PSYCOPG
            else make_pymysql_factory(dsn)
        )
    except DrcheckError as exc:
        # 缺驱动：E_PERMISSION_MISSING → 缺项（列出驱动名，不崩溃、不降级替身）。
        return DoctorItem(name, STATUS_MISSING, str(exc), describe("E_PERMISSION_MISSING"))

    conn = None
    try:
        conn = factory()
        cursor = conn.cursor()
        cursor.execute("SELECT 1")
        cursor.fetchone()
        cursor.close()
    except Exception as exc:  # 探不通显式报错（硬错误）：异常文本先掩码再入账。
        return DoctorItem(
            name,
            STATUS_ERROR,
            f"连接失败（目标 {mask_dsn(dsn)}）：{mask_dsn(f'{type(exc).__name__}: {exc}')}",
            describe("E_DB_UNREACHABLE"),
        )
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return DoctorItem(name, STATUS_OK, f"连接成功（目标 {mask_dsn(dsn)}，会话已置只读）")


def _check_db_connectivity(
    environ: Mapping[str, str],
    db_probe: Callable[[str, str], DoctorItem],
) -> list[DoctorItem]:
    """自检项③：两端数据库连通性——有 DSN 才探；无 DSN 列缺项不静默跳过。"""
    items: list[DoctorItem] = []
    for var, env_name in DSN_VARS:
        dsn = (environ.get(var) or "").strip()
        if not dsn:
            items.append(
                DoctorItem(
                    f"数据库连通性 · {var}",
                    STATUS_MISSING,
                    "未配置 DSN（未探测）",
                    f"配置 {env_name} 环境只读账号 DSN 后重跑（{describe('E_PERMISSION_MISSING')}）",
                )
            )
            continue
        items.append(db_probe(var, dsn))
    return items


def _probe_model_endpoint(
    base_url: str,
    api_key: str,
    model: str,
    timeout_s: float,
    *,
    client: httpx.Client | None = None,
) -> DoctorItem:
    """探测模型端点可达性：POST ``/chat/completions``，按 401/200 语义分类。

    口径：2xx → 就绪；401/403 → 缺项「端点可达但凭据问题」；其他 4xx →
    缺项（路径/模型配置问题）；连接失败 / 超时 / 5xx → 错误（不可达，硬错误）。
    请求头携带 LLM_API_KEY，但**任何输出文本都不回显凭据**。
    """
    name = "模型端点可达性"
    url = base_url.rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    body = {
        "model": model or "drcheck-doctor",
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 1,
    }
    owned = client is None
    client = client if client is not None else httpx.Client(timeout=timeout_s)
    try:
        response = client.post(url, headers=headers, json=body)
    except (httpx.TimeoutException, httpx.ConnectError, httpx.NetworkError) as exc:
        return DoctorItem(
            name, STATUS_ERROR, f"连接失败（{url}）：{type(exc).__name__}", describe("E_MODEL_UNREACHABLE")
        )
    finally:
        if owned:
            try:
                client.close()
            except Exception:
                pass
    code = response.status_code
    if 200 <= code < 300:
        return DoctorItem(name, STATUS_OK, f"端点可达且鉴权通过（HTTP {code}）")
    if code in (401, 403):
        return DoctorItem(
            name,
            STATUS_MISSING,
            f"端点可达但凭据问题（HTTP {code}）",
            f"核对 LLM_API_KEY 后重跑（{describe('E_LLM_CONFIG_INVALID')}）",
        )
    if 400 <= code < 500:
        return DoctorItem(
            name,
            STATUS_MISSING,
            f"端点可达但返回 HTTP {code}",
            f"核对 LLM_BASE_URL 路径与 LLM_MODEL（{describe('E_LLM_CONFIG_INVALID')}）",
        )
    return DoctorItem(name, STATUS_ERROR, f"端点返回 HTTP {code}", describe("E_MODEL_UNREACHABLE"))


def _check_model_endpoint(
    environ: Mapping[str, str],
    model_probe: Callable[..., DoctorItem],
) -> list[DoctorItem]:
    """自检项④：模型端点可达性——有 LLM_BASE_URL 才探；无配置列缺项。"""
    base_url = (environ.get("LLM_BASE_URL") or "").strip()
    if not base_url:
        return [
            DoctorItem(
                "模型端点可达性",
                STATUS_MISSING,
                "未配置 LLM_BASE_URL（未探测）",
                f"配置模型端点后重跑（{describe('E_PERMISSION_MISSING')}）",
            )
        ]
    api_key = (environ.get("LLM_API_KEY") or "").strip()
    model = (environ.get("LLM_MODEL") or "").strip()
    try:
        timeout_s = float((environ.get("LLM_TIMEOUT") or "").strip())
    except ValueError:
        timeout_s = 10.0
    if timeout_s <= 0:
        timeout_s = 10.0
    return [model_probe(base_url, api_key, model, timeout_s)]


def _check_disk_and_dirs(environ: Mapping[str, str], base_dir: Path) -> list[DoctorItem]:
    """自检项⑤：磁盘可写与批次目录可用（out/、logs/、状态库目录）。

    目录不存在时先创建（与跑批/日志/状态库自身的落盘行为一致），再以临时
    文件写入探测可写性；创建或写入失败 → 错误（硬错误：权限/磁盘问题）。
    """
    home_override = (environ.get("DRCHECK_HOME") or "").strip()
    state_dir = Path(home_override) if home_override else Path.home() / ".dr-check"
    targets = (
        ("批次输出目录 out/", Path(base_dir) / "out"),
        ("日志目录 logs/", Path(base_dir) / "logs"),
        ("状态库目录", state_dir),
    )
    items: list[DoctorItem] = []
    for name, path in targets:
        try:
            path.mkdir(parents=True, exist_ok=True)
            probe = path / ".drcheck_write_probe.tmp"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
        except OSError as exc:
            items.append(
                DoctorItem(
                    f"磁盘可写 · {name}",
                    STATUS_ERROR,
                    f"{path} 不可用：{type(exc).__name__}: {exc}",
                    "检查磁盘空间与目录权限；演练当天换盘时先确认 DRCHECK_HOME 指向可写目录",
                )
            )
            continue
        items.append(DoctorItem(f"磁盘可写 · {name}", STATUS_OK, f"{path} 可写"))
    return items


def _run_guarded(fn: Callable[[], list[DoctorItem]], check_name: str) -> list[DoctorItem]:
    """自检不得自炸：单项检查的未预期异常转错误项（异常文本掩码后入账）。"""
    try:
        return fn()
    except Exception as exc:
        return [
            DoctorItem(
                check_name,
                STATUS_ERROR,
                f"检查内部异常：{mask_dsn(f'{type(exc).__name__}: {exc}')}",
                "复跑 doctor；仍复现时带 logs/drcheck.log 排查",
            )
        ]


def run_doctor(
    *,
    environ: Mapping[str, str] | None = None,
    module_available: Callable[[str], bool] | None = None,
    db_probe: Callable[[str, str], DoctorItem] | None = None,
    model_probe: Callable[..., DoctorItem] | None = None,
    base_dir: str | Path | None = None,
) -> DoctorReport:
    """跑完整自检，返回逐项结果报告（退出码由 :attr:`DoctorReport.exit_code` 给出）。

    注入点（测试用替身）：``module_available`` / ``db_probe`` / ``model_probe`` /
    ``base_dir`` / ``environ``；生产路径全部走默认（真实环境 + 真实探测）。
    """
    env: Mapping[str, str] = os.environ if environ is None else environ
    avail = module_available or _module_available
    dbp = db_probe or _probe_db_dsn
    mlp = model_probe or _probe_model_endpoint
    root = Path(base_dir) if base_dir is not None else Path.cwd()

    report = DoctorReport()
    report.items.extend(_run_guarded(lambda: _check_dependencies(avail), "依赖自检"))
    report.items.extend(_run_guarded(lambda: _check_env_vars(env), "环境变量自检"))
    report.items.extend(_run_guarded(lambda: _check_db_connectivity(env, dbp), "数据库连通性自检"))
    report.items.extend(_run_guarded(lambda: _check_model_endpoint(env, mlp), "模型端点自检"))
    report.items.extend(_run_guarded(lambda: _check_disk_and_dirs(env, root), "磁盘与批次目录自检"))
    return report


def format_doctor_report(report: DoctorReport) -> str:
    """把自检报告渲染为终端文本（缺失清单与修复建议；凭据已掩码）。"""
    lines = ["灾备切换核查 · 部署自检（doctor，演练前一天跑）"]
    for item in report.items:
        lines.append(f"  {item.render()}")
    if report.errors or report.missing:
        lines.append("== 缺失清单与修复建议 ==")
        index = 0
        for item in report.errors + report.missing:
            index += 1
            lines.append(f"  {index}. [{item.status}] {item.name} —— {item.detail}")
            if item.suggestion:
                lines.append(f"     修复建议：{item.suggestion}")
    lines.append(report.verdict_text())
    lines.append(
        "说明：凭据一律从环境变量读取，自检输出中 DSN / Token / API Key 均已掩码；"
        "缺项显式报缺，不静默降级为本地替身。"
    )
    return "\n".join(lines)


def cmd_doctor(args: argparse.Namespace) -> int:
    """部署自检子命令：跑完整自检、打印报告，返回三态退出码（0/1/2）。"""
    report = run_doctor()
    print(format_doctor_report(report))
    return report.exit_code


# ---------------------------------------------------------------------------
# replay（批次回放，纯读取零出站）
# ---------------------------------------------------------------------------


def cmd_replay(args: argparse.Namespace) -> int:
    """批次回放：还原取数链路并点名断点；可选导出审计包（txt+csv+JSONL）。"""
    with Store() as store:
        replay = replay_batch(store, args.batch_no)
        print("灾备切换核查 · 批次回放（replay，纯读取零出站）")
        print(f"  批次号        ：{replay.batch_no}")
        print(f"  批次状态      ：{replay.batch_status or '（未登记）'}")
        print(f"  核查项链路    ：{len(replay.chains)} 条")
        print(f"  链路断点      ：{len(replay.breaks)} 处")
        for brk in replay.breaks:
            print(f"    {brk.describe()}")
        consistency = replay.consistency
        rate = f"{consistency.rate:.2%}" if consistency.total else "（无可比步骤）"
        print(f"  重放一致率    ：{consistency.matched}/{consistency.total}（{rate}）")
        if replay.model_calls_unassigned:
            print(f"  未挂钩模型调用：{len(replay.model_calls_unassigned)} 条（明细见审计包）")
        print(f"  回放时刻      ：{replay.replayed_at}")
        if args.audit_package:
            bundle = export_audit_bundle(store, args.batch_no, args.audit_package)
            counts = bundle["counts"]
            print("  审计包        ：")
            print(f"    - {bundle['audit_txt']}")
            print(f"    - {bundle['audit_csv']}")
            print(f"    - {bundle['step_ledger_jsonl']}")
            print(
                f"    步骤账 {counts['steps']} 条、链路 {counts['chains']} 条、"
                f"断点 {counts['breaks']} 处、一致率 {counts['consistency_rate']:.2%}"
            )
        else:
            print("  审计包        ：未导出（加 --audit-package <目录> 导出 txt+csv+JSONL）")
    return 0


# ---------------------------------------------------------------------------
# export（结论报告导出）
# ---------------------------------------------------------------------------


def cmd_export(args: argparse.Namespace) -> int:
    """导出《灾备切换演练结论》六分节报告（xlsx / csv，输入取自状态库）。"""
    out_path = (
        Path(args.out)
        if args.out
        else Path("out") / f"结论报告-{args.batch_no}.{args.format}"
    )
    with Store() as store:
        report = report_input_from_store(store, args.batch_no)
        path = export_conclusion_report(report, out_path, fmt=args.format)
    pending = sum(1 for row in report.check_rows if row.verdict == VERDICT_MISSING)
    print("灾备切换核查 · 结论报告导出（export）")
    print(f"  批次号        ：{report.batch_no}")
    print(f"  批次状态      ：{report.batch_status or '（未登记）'}")
    print(f"  核查项        ：{len(report.check_rows)} 条（结论行 {len(report.verdict_rows)} 条）")
    print(f"  待补证据      ：{pending} 条（单列成节，不与达标项混排）")
    print(f"  口径冲突      ：{len(report.conflict_findings)} 条")
    print(f"  未决阈值      ：{len(report.threshold_rows)} 条")
    print(f"  导出文件      ：{path}")
    return 0


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m drcheck.cli",
        description=(
            "灾备切换核查 —— 季度灾备切换演练的逐条核查与结论工具"
            "（命令行只作运维与排障通道；桌面窗口是主形态）"
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    batch = sub.add_parser(
        "batch",
        help="无界面跑批：读投送材料 → 出逐条结论 → 写结论表（只出结论不写回）",
        description=(
            "无界面跑批（供无人值守场景）。写回仍受人工确认约束：本命令只出结论，"
            "工单生成只经界面主按钮或显式确认流程，未确认项一律不外发。"
        ),
    )
    batch.add_argument("--sample", required=True, help="投送目录（含手册 xlsx、清单 csv、thresholds.json、snapshots/）")
    batch.add_argument("--out", default="out", help="结论输出目录（默认 out/）")
    batch.add_argument("--batch-no", default=None, help="批次号（默认取阈值输入文件里的批次号）")

    sub.add_parser(
        "doctor",
        help="部署自检（演练前一天跑）：依赖 / 环境变量 / 数据库连通 / 模型端点 / 磁盘与批次目录",
        description=(
            "部署自检：输出缺失清单与修复建议。退出码三态：0=全部就绪 / 1=有缺项 / "
            "2=有错误（连接失败等硬错误）。凭据只读环境变量，输出中一律掩码；"
            "缺项显式报缺，不静默降级为本地替身。"
        ),
    )

    replay_p = sub.add_parser(
        "replay",
        help="批次回放（纯读取零出站）：还原取数链路并点名断点；可导出审计包",
        description=(
            "按批次号回放一场批次：还原每核查项的完整链路（步骤账 / 实测值 / 证据行 / "
            "结论 / 写回回执 / 迁移事件账），纯读取、零出站；链路断点（ChainBreak）点名输出。"
        ),
    )
    replay_p.add_argument("--batch-no", required=True, help="批次号")
    replay_p.add_argument(
        "--audit-package",
        default=None,
        metavar="目录",
        help="审计包导出目录（audit.txt + audit.csv + step_ledger.jsonl）",
    )

    export_p = sub.add_parser(
        "export",
        help="导出《灾备切换演练结论》六分节报告（xlsx / csv）",
        description=(
            "从状态库导出《灾备切换演练结论》报告：固定六分节（批次信息 / 逐条结论 / "
            "待补证据 / 口径冲突 / 未决阈值 / 签署位），导出前做禁用词内容预检。"
        ),
    )
    export_p.add_argument("--batch-no", required=True, help="批次号")
    export_p.add_argument("--format", required=True, choices=("xlsx", "csv"), help="报告格式")
    export_p.add_argument("--out", default=None, help="输出路径（默认 out/结论报告-<批次号>.<格式>）")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "batch":
            return cmd_batch(args)
        if args.command == "doctor":
            return cmd_doctor(args)
        if args.command == "replay":
            return cmd_replay(args)
        if args.command == "export":
            return cmd_export(args)
    except DrcheckError as exc:
        print(f"[{exc.code}] {exc.title}：{exc}", file=sys.stderr)
        if exc.detail:
            print(f"  处置建议：{exc.hint}（{exc.detail}）", file=sys.stderr)
        else:
            print(f"  处置建议：{exc.hint}", file=sys.stderr)
        return 2
    parser.error(f"未知子命令：{args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())