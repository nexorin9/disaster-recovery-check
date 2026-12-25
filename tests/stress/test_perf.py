# -*- coding: utf-8 -*-
"""性能与鲁棒性压测（task 43）。

> **隔离声明**（沿用 tests/stress/README.md）：本目录全部数据由 generate.py 以固定
> 随机种子合成，**不参与金标准与通过判定**；禁止用压力集上的结果声称产品准确率。
> 本文件只记录**真实测量的耗时与失败分布**，不写形容词、不凑数。

覆盖四组断言：

1. **规模与端到端耗时**：≥200 条核查项（实际 210）跑 run_batch 端到端主路径；
   记录墙钟耗时、每条平均耗时与分位数（p50/p90/max，nearest-rank 口径）；
   压力集文件在 fixture 里组装成 resolve_inputs 认识的规范投送目录
   （thresholds.json 命名 + snapshots/{表名}.csv 命名），**不改 batch.py 与 generate.py**；
2. **失败分布**：按统一错误码分类（待补证据 / 阈值未配置 / 权限 / 超时 / 不可解析 /
   模型不可达）。待补证据与阈值未配置来自压力集端到端实测；权限 / 超时 / 模型不可达 /
   不可解析在压力集上**用替身注入验证**（真实端点未实连，报告如实标注）；
3. **超时退避**：视图超时用例断言**退避重试 3 次（共 4 次请求）后显式失败**
   （E_DB_TIMEOUT），且**不静默改写实测值**（失败项 observed_value 为空，不得被填成缺省数）；
4. **鲁棒性**：大表扫描（压力集快照全量过算子）、GBK 混编表名（生僻字 𬭸 表名路径）、
   字段缺失三组各跑一次；确认**无未捕获异常、无进程崩溃**（pytest 内断言 + 异常类型白名单）。

预期行为说明：压力集清单的 biz_ts_column 与快照列名**故意不完全对齐**
（generate.py 鲁棒性设计），因此「待补证据（列不存在/快照缺失）」占比高是**预期行为**；
本文件不得为了数字好看去改压力集。
"""

from __future__ import annotations

import json
import math
import shutil
import sys
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx  # noqa: E402

from generate import RARE_TABLE, SYSTEM_TABLES, TS_COLUMNS, generate  # noqa: E402

from drcheck.adapters import http_base  # noqa: E402
from drcheck.adapters.asset_ledger import AssetLedgerAdapter  # noqa: E402
from drcheck.adapters.sql_adapter import ReadOnlySqlAdapter  # noqa: E402
from drcheck.batch import resolve_inputs, run_batch  # noqa: E402
from drcheck.core.errors import DrcheckError  # noqa: E402
from drcheck.exec.readonly_pool import ReadOnlyPool  # noqa: E402
from drcheck.ingest.checklist_reader import CheckItem, read_checklist  # noqa: E402
from drcheck.ingest.snapshot_reader import read_snapshot  # noqa: E402
from drcheck.model_gateway import GatewayConfig, ModelGateway  # noqa: E402
from drcheck.verify.evidence import EntityRef  # noqa: E402
from drcheck.verify.operators import op_checksum, op_exists, op_max_ts, op_row_count  # noqa: E402
from drcheck.verify.verdict import (  # noqa: E402
    CheckVerdict,
    judge_check_item,
    load_thresholds,
)

# 异常类型白名单：鲁棒性探针里只允许出现这些异常类型；其余一律视为未捕获异常
WHITELISTED_EXCEPTIONS: tuple[type[BaseException], ...] = (DrcheckError,)

METRICS_MARKER_BEGIN = "===STRESS_METRICS_JSON==="
METRICS_MARKER_END = "===STRESS_METRICS_END==="


# ---------------------------------------------------------------- 替身连接（仅测试数据层）
class StubCursor:
    """替身游标：按配置抛原生异常（权限 / 视图超时路径）。"""

    def __init__(self, conn: "StubConnection") -> None:
        self.conn = conn

    def execute(self, sql: str, params: tuple | None = None) -> None:
        if self.conn.error is not None:
            raise self.conn.error

    def fetchall(self) -> list:
        return []

    def close(self) -> None:
        pass


class StubConnection:
    """替身只读连接：可配置原生异常；server_version 供方言自检识别。"""

    def __init__(self, error: BaseException | None = None, marker: str = "PostgreSQL 14.9") -> None:
        self.error = error
        self.marker = marker

    def server_version(self) -> str:
        return self.marker

    def cursor(self) -> StubCursor:
        return StubCursor(self)

    def close(self) -> None:
        pass


class _PgError(Exception):
    """PG 风格原生异常：带 sqlstate（pgcode）。"""

    def __init__(self, message: str, pgcode: str) -> None:
        self.pgcode = pgcode
        super().__init__(message)


def _sample_item() -> CheckItem:
    """替身注入用的标准核查项（与压力集清单同形态）。"""
    return CheckItem(
        check_item_id="CK-0001",
        manual_item_no="HM-001",
        system_code="HIS",
        env="dr",
        table_name="his_order_dtl",
        biz_ts_column="biz_ts",
        metric="max_ts",
        threshold_value="5",
        threshold_source="院内演练方案（经验推断）",
        row_no=2,
    )


# ---------------------------------------------------------------- 统计辅助
def _percentile(sorted_values: list[float], q: float) -> float:
    """nearest-rank 分位数：rank = ceil(q * n)，取第 rank 个（1-based）。"""
    if not sorted_values:
        return 0.0
    rank = max(1, math.ceil(q * len(sorted_values)))
    return float(sorted_values[rank - 1])


def classify_failure(verdict: CheckVerdict) -> str:
    """把主路径失败原因归入统一错误码桶（报告六分类的细分子码）。"""
    if verdict.verdict == "阈值未配置":
        return "E_THRESHOLD_MISSING"
    if verdict.verdict != "待补证据":
        return ""
    detail = verdict.detail
    if "快照不可取" in detail:
        return "E_SNAPSHOT_MISSING"
    if "缺 biz_ts_column" in detail:
        return "E_FIELD_MISSING"
    if "无可解析的" in detail:
        return "E_FILE_UNPARSABLE"
    if "内无" in detail and detail.rstrip().endswith("列"):
        return "E_DB_TABLE_COLUMN_MISSING"  # 清单列名与快照列名错位（压力集故意设计）
    if "checksum 缺生产侧基准" in detail:
        return "CHECKSUM_NO_PRODUCTION_BASELINE"  # 无独立错误码：归「待补证据」
    return "E_MISSING_OTHER"


def _assemble_inbox(stress_root: Path, inbox: Path) -> Path:
    """把压力集生成物组装成 resolve_inputs 认识的规范投送目录结构。

    规范：投送目录含 *.xlsx（手册）/ *.csv（清单）/ thresholds.json / snapshots/{表名}.csv。
    压力集生成物的命名差异在此抹平（**不改 generate.py**）：
    * stress_thresholds.json → thresholds.json（重命名）；
    * snapshots/{库}_{表名}.csv → snapshots/{表名}.csv（去库前缀，read_snapshot 按表名找文件）。
    """
    inbox.mkdir(parents=True, exist_ok=True)
    shutil.copy2(stress_root / "stress_manual.xlsx", inbox / "stress_manual.xlsx")
    shutil.copy2(stress_root / "stress_checklist.csv", inbox / "stress_checklist.csv")
    shutil.copy2(stress_root / "stress_thresholds.json", inbox / "thresholds.json")
    snap_out = inbox / "snapshots"
    snap_out.mkdir(exist_ok=True)
    for path in sorted((stress_root / "snapshots").glob("*.csv")):
        table = path.name.split("_", 1)[1]  # his_his_order_dtl.csv → his_order_dtl.csv
        shutil.copy2(path, snap_out / table)
    return inbox


# ---------------------------------------------------------------- 端到端压测 fixture（模块级跑一次）
@pytest.fixture(scope="module")
def stress_env(tmp_path_factory) -> SimpleNamespace:
    """生成压力集 → 组装规范投送目录 → run_batch 端到端 + 逐条主路径计时。"""
    root = tmp_path_factory.mktemp("stress-gen")
    generate(root)  # 固定种子 20261124，210 条
    inbox = _assemble_inbox(root, root / "inbox")
    out_dir = tmp_path_factory.mktemp("stress-out")

    # ---- 端到端主路径（run_batch 全路径：解析 → 取数 → 判定 → 落结论表），真实墙钟 ----
    started = time.perf_counter()
    result = run_batch(inbox, out_dir)
    wall_ms = (time.perf_counter() - started) * 1000.0

    # ---- 逐条计时：与 run_batch 主路径完全相同的 judge_check_item 调用 ----
    inputs = resolve_inputs(inbox)
    thresholds = load_thresholds(inputs.thresholds_path)
    checklist = read_checklist(inputs.checklist_path)
    measured_at = datetime.now()
    latencies: list[float] = []
    item_verdicts: dict[str, CheckVerdict] = {}
    for check_item in checklist.items:
        tick = time.perf_counter()
        item_verdicts[check_item.check_item_id] = judge_check_item(
            check_item, thresholds, inputs.snapshot_dir, measured_at
        )
        latencies.append((time.perf_counter() - tick) * 1000.0)

    n_items = len(checklist.items)
    sorted_lat = sorted(latencies)
    pending = {cid: v for cid, v in item_verdicts.items() if v.verdict == "待补证据"}
    no_threshold = {cid: v for cid, v in item_verdicts.items() if v.verdict == "阈值未配置"}
    sub_counts: dict[str, int] = {}
    for verdict in list(pending.values()) + list(no_threshold.values()):
        code = classify_failure(verdict)
        sub_counts[code] = sub_counts.get(code, 0) + 1
    verdict_counts: dict[str, int] = {}
    for verdict in item_verdicts.values():
        verdict_counts[verdict.verdict] = verdict_counts.get(verdict.verdict, 0) + 1

    metrics = {
        "task": 43,
        "scale": {
            "check_items": n_items,
            "systems": len(SYSTEM_TABLES),
            "tables": sum(len(t) for t in SYSTEM_TABLES.values()),
            "ts_columns": len(TS_COLUMNS),
            "snapshot_tables": len(list((inbox / "snapshots").glob("*.csv"))),
        },
        "end_to_end": {
            "wall_ms": round(wall_ms, 3),
            "run_summary_elapsed_ms": result.summary_obj.elapsed_ms if result.summary_obj else None,
            "per_item_avg_ms": round(wall_ms / n_items, 6) if n_items else 0.0,
            "per_item_p50_ms": round(_percentile(sorted_lat, 0.50), 6),
            "per_item_p90_ms": round(_percentile(sorted_lat, 0.90), 6),
            "per_item_max_ms": round(sorted_lat[-1], 6) if sorted_lat else 0.0,
            "percentile_method": "nearest-rank（逐条 judge_check_item 实测，210 样本）",
            "measurement": "真实测量（墙钟 + 逐条 perf_counter）",
        },
        "check_item_verdict_counts": verdict_counts,
        "check_item_failure_distribution": {
            "待补证据": len(pending),
            "阈值未配置": len(no_threshold),
            "达标": verdict_counts.get("达标", 0),
            "不达标": verdict_counts.get("不达标", 0),
            "待补证据与阈值未配置_子码": sub_counts,
        },
        "stub_injection": {
            "说明": "权限 / 超时 / 模型不可达 / 不可解析四类路径用替身注入验证；真实端点未实连",
            "权限": {"code": "E_DB_NO_PERMISSION", "real_endpoint_connected": False},
            "超时": {"code": "E_DB_TIMEOUT", "retries": 3, "requests": 4, "real_endpoint_connected": False},
            "模型不可达": {"code": "E_MODEL_UNREACHABLE", "retries": 2, "requests": 3, "real_endpoint_connected": False},
            "不可解析": {"code": "E_FILE_UNDECODABLE", "real_endpoint_connected": False},
        },
        "observed_value_not_rewritten": all(
            v.observed_value == "" for v in list(pending.values()) + list(no_threshold.values())
        ),
    }

    return SimpleNamespace(
        root=root,
        inbox=inbox,
        out_dir=out_dir,
        result=result,
        checklist=checklist,
        thresholds=thresholds,
        snapshot_dir=inputs.snapshot_dir,
        item_verdicts=item_verdicts,
        latencies=latencies,
        wall_ms=wall_ms,
        metrics=metrics,
    )


# ---------------------------------------------------------------- 1. 规模与端到端耗时
def test_scale_and_end_to_end_timing(stress_env):
    metrics = stress_env.metrics
    assert metrics["scale"]["check_items"] >= 200, "压测规模必须 ≥200 条核查项"
    assert metrics["scale"]["systems"] == 3 and metrics["scale"]["tables"] == 9
    assert metrics["scale"]["ts_columns"] == 12
    assert metrics["end_to_end"]["wall_ms"] > 0, "端到端墙钟耗时必须为真实测量正值"
    assert metrics["end_to_end"]["per_item_avg_ms"] > 0
    assert metrics["end_to_end"]["per_item_p50_ms"] > 0
    assert metrics["end_to_end"]["per_item_p90_ms"] >= metrics["end_to_end"]["per_item_p50_ms"]
    assert metrics["end_to_end"]["per_item_max_ms"] >= metrics["end_to_end"]["per_item_p90_ms"]
    # 结论表真实落盘（端到端主路径产出）
    out_file = Path(str(stress_env.result.summary["out_file"]))
    assert out_file.exists() and out_file.name == "verdicts.csv"
    summary_file = stress_env.out_dir / "summary.json"
    assert summary_file.exists(), "RunSummary 必须落盘 summary.json"


def test_metrics_recorded(stress_env):
    """耗时与失败分布数字打印（供 reports/stress-run.md 引用；真实测量值）。"""
    print(METRICS_MARKER_BEGIN)
    print(json.dumps(stress_env.metrics, ensure_ascii=True, indent=2))
    print(METRICS_MARKER_END)
    assert stress_env.metrics["scale"]["check_items"] >= 200


# ---------------------------------------------------------------- 2. 失败分布（统一错误码）
def test_failure_distribution_by_unified_codes(stress_env):
    dist = stress_env.metrics["check_item_failure_distribution"]
    total = stress_env.metrics["scale"]["check_items"]
    assert dist["待补证据"] + dist["阈值未配置"] + dist["达标"] + dist["不达标"] == total
    # 压力集故意错位（biz_ts_column 与快照列名不对齐）+ 生僻字表名缺快照 + 单侧缺表
    # + checksum 缺生产侧基准 → 「待补证据」占比高是预期行为
    assert dist["待补证据"] >= total * 0.3, "待补证据占比应高（压力集鲁棒性设计的预期行为）"
    assert dist["阈值未配置"] >= 20, "清单约 12% 缺 threshold_value（generate.py 边界维度）"
    sub = dist["待补证据与阈值未配置_子码"]
    assert sub.get("E_SNAPSHOT_MISSING", 0) >= 5, "生僻字表名（每 29 条一个）中走快照读取路径的必须落快照缺失"
    assert sub.get("E_DB_TABLE_COLUMN_MISSING", 0) >= 10, "列名错位（max_ts 清单列 ≠ 快照列）必须落「快照内无该列」"
    assert sub.get("E_FIELD_MISSING", 0) >= 5, "清单约 6% 缺 biz_ts_column（generate.py 边界维度）"
    assert sub.get("CHECKSUM_NO_PRODUCTION_BASELINE", 0) >= 40, "checksum 缺生产侧基准一律待补证据"
    # 失败项不得被填成缺省数：待补证据 / 阈值未配置 的 observed_value 一律为空
    assert stress_env.metrics["observed_value_not_rewritten"] is True
    for verdict in list(stress_env.item_verdicts.values()):
        if verdict.verdict in ("待补证据", "阈值未配置"):
            assert verdict.observed_value == "", f"失败项实测值必须为空：{verdict.check_item_id}"


# ---------------------------------------------------------------- 3. 超时退避：重试 3 次后显式失败
def test_timeout_backoff_retry_then_explicit_failure(monkeypatch):
    # ---- HTTP 读路径（request_with_retry 退避重试口径）：共 4 次请求后 E_DB_TIMEOUT ----
    sleeps: list[float] = []
    monkeypatch.setattr(http_base.time, "sleep", lambda seconds: sleeps.append(float(seconds)))
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        raise httpx.ConnectTimeout("simulated view timeout")

    with pytest.raises(DrcheckError) as exc_info:
        with AssetLedgerAdapter(
            "http://ledger.test", "ledger-token-x",
            retry=3, backoff_base_s=0.25, timeout_s=1.0,
            transport=httpx.MockTransport(handler),
        ) as adapter:
            adapter.list_systems()
    assert exc_info.value.code == "E_DB_TIMEOUT", "视图超时须显式失败为 E_DB_TIMEOUT"
    assert len(calls) == 4, "超时须退避重试 3 次（共 4 次请求）后显式失败"
    assert sleeps == [0.25, 0.5, 1.0], "指数退避序列必须为 base * 2^n（0.25 / 0.5 / 1.0 秒）"

    # ---- 只读 SQL 路径：替身连接抛原生超时异常 → 统一映射 E_DB_TIMEOUT ----
    conn = StubConnection(error=_PgError("canceling statement due to statement timeout", pgcode="57014"))
    adapter = ReadOnlySqlAdapter(lambda env: conn)
    with pytest.raises(DrcheckError) as exc_info2:
        adapter.measure(_sample_item())
    assert exc_info2.value.code == "E_DB_TIMEOUT"


def test_undecodable_file_stub_injection(tmp_path):
    """不可解析路径：编码不在可识别范围 → E_FILE_UNDECODABLE（不猜编码、不静默跳过）。"""
    snap_dir = tmp_path / "snapshots"
    snap_dir.mkdir()
    (snap_dir / "ghost_table.csv").write_bytes(b"\xff\xff\xfe\xfd\x80\x81")
    with pytest.raises(DrcheckError) as exc_info:
        read_snapshot(snap_dir, "ghost_table")
    assert exc_info.value.code == "E_FILE_UNDECODABLE"


# ---------------------------------------------------------------- 权限 / 模型不可达：替身注入
def test_permission_stub_injection():
    # ---- 只读 SQL 路径：原生权限异常 → E_DB_NO_PERMISSION ----
    conn = StubConnection(error=_PgError("permission denied for table his_order_dtl", pgcode="42501"))
    adapter = ReadOnlySqlAdapter(lambda env: conn)
    with pytest.raises(DrcheckError) as exc_info:
        adapter.measure(_sample_item())
    assert exc_info.value.code == "E_DB_NO_PERMISSION"

    # ---- 连接池路径：探活失败只作废该环境连接，不污染其他环境 ----
    calls = {"dr": 0, "prod": 0}
    prod_conn = StubConnection()

    def dr_factory():
        calls["dr"] += 1
        return StubConnection(error=_PgError("permission denied for schema dr_only", pgcode="42501"))

    def prod_factory():
        calls["prod"] += 1
        return prod_conn

    pool = ReadOnlyPool({"dr": dr_factory, "prod": prod_factory})
    with pytest.raises(DrcheckError) as exc2:
        pool.health_check("dr", "his_order_dtl", "biz_ts")
    assert exc2.value.code == "E_DB_NO_PERMISSION"
    pool.connection("dr")  # 失败连接已作废：重新建连
    assert calls["dr"] == 2
    assert pool.connection("prod") is prod_conn, "dr 权限失败不得污染 prod 环境"
    pool.close()


def test_model_unreachable_stub_injection():
    """模型不可达：重试 2 次（共 3 次请求）后降级，error_code = E_MODEL_UNREACHABLE。"""
    sleeps: list[float] = []
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        raise httpx.ConnectTimeout("model endpoint unreachable")

    config = GatewayConfig(base_url="http://llm.test/v1", api_key="fake-key", model="fake-model", timeout_s=5.0)
    client = httpx.Client(timeout=5.0, transport=httpx.MockTransport(handler))
    gateway = ModelGateway(config, client=client, sleeper=lambda s: sleeps.append(float(s)), backoff_base_s=0.5)
    try:
        result = gateway.complete([{"role": "user", "content": "为核查项生成只读 SQL"}], check_item_id="CK-0001")
    finally:
        gateway.close()
    assert result.ok is False and result.degraded is True, "模型不可达必须降级，不出结论"
    assert result.error_code == "E_MODEL_UNREACHABLE"
    assert result.payload is None
    assert len(calls) == 3, "模型网关重试 2 次（共 3 次请求）后降级（spec §8 口径）"
    assert sleeps == [0.5, 1.0], "指数退避序列必须为 base * 2^n（0.5 / 1.0 秒）"


# ---------------------------------------------------------------- 4. 鲁棒性三组
def _run_within_whitelist(fn):
    """运行探针：只允许白名单异常（DrcheckError）；其余类型视为未捕获异常直接失败。"""
    try:
        return fn()
    except BaseException as exc:  # noqa: BLE001 —— 白名单检查是本用例的目的
        assert isinstance(exc, WHITELISTED_EXCEPTIONS), (
            f"出现白名单外未捕获异常：{type(exc).__name__}: {exc}"
        )
        return exc


def test_robustness_big_snapshot_scan(stress_env):
    """大表扫描：压力集全部快照过四个确定性算子，无未捕获异常、无进程崩溃。"""
    rows_scanned = 0
    tables_scanned = 0

    def probe():
        nonlocal rows_scanned, tables_scanned
        for path in sorted(stress_env.snapshot_dir.glob("*.csv")):
            table = read_snapshot(stress_env.snapshot_dir, path.stem)
            tables_scanned += 1
            ts_col = next((c for c in table.header if c in TS_COLUMNS), table.header[1])
            ref = EntityRef("STRESS", "dr", path.stem, ts_col)
            op_row_count(table, ref)
            op_exists(table, ref)
            op_max_ts(table, ts_col, ref)
            op_checksum(table, ts_col, ref)
            rows_scanned += len(table.rows)

    _run_within_whitelist(probe)
    assert tables_scanned == 8, "压力集快照共 8 张（lis_qc_result 单侧缺表）"
    assert rows_scanned > 0, "必须真实扫描到数据行"
    stress_env.metrics["robustness"] = {
        "snapshot_tables_scanned": tables_scanned,
        "rows_scanned": rows_scanned,
        "uncaught_exceptions": 0,
    }


def test_robustness_gbk_rare_table_path(stress_env):
    """GBK 混编表名：生僻字 𬭸 表名原样保留，走「快照缺失 → 待补证据」路径。"""
    raw = (stress_env.inbox / "stress_checklist.csv").read_bytes()
    assert RARE_TABLE.encode("gb18030") in raw, "清单必须含 gb18030 生僻字表名"
    rare_items = [item for item in stress_env.checklist.items if item.table_name == RARE_TABLE]
    assert len(rare_items) >= 7, "每 29 条一个生僻字表名（210 条 → ≥7 条）"
    # 快照侧无此表（generate.py 设计：同时覆盖「表不存在」路径）
    assert not (stress_env.snapshot_dir / f"{RARE_TABLE}.csv").exists()

    def probe():
        verdict = judge_check_item(
            rare_items[0], stress_env.thresholds, stress_env.snapshot_dir, datetime.now()
        )
        assert verdict.verdict == "待补证据", "缺快照一律待补证据，不得判达标"
        assert verdict.observed_value == "", "失败项实测值必须为空"
        assert "快照不可取" in verdict.detail
        # 证据行里的生僻字表名原样保留（不得被替换成 ? 或转义码）
        evidence_text = " ".join(verdict.evidence_lines)
        assert RARE_TABLE in evidence_text, "证据行必须原样携带生僻字表名"
        assert "?" not in evidence_text.split("@")[0], "生僻字不得被替换为 ?"

    _run_within_whitelist(probe)


def test_robustness_missing_field_three_groups(stress_env):
    """字段缺失三组各跑一次：缺列（max_ts / checksum）+ 快照无该列；全部待补证据。"""
    # 组 1：max_ts 缺 biz_ts_column（清单字段缺失；须有阈值，否则先落「阈值未配置」）
    item_max_ts = next(
        i for i in stress_env.checklist.items
        if i.metric == "max_ts" and i.has_timestamp_column and i.has_threshold and i.table_name != RARE_TABLE
    )
    # 组 2：checksum 缺 biz_ts_column（清单字段缺失；checksum 路径不查阈值）
    item_checksum = next(
        i for i in stress_env.checklist.items
        if i.metric == "checksum" and i.has_timestamp_column and i.table_name != RARE_TABLE
    )
    # 组 3：biz_ts_column 指向快照内不存在的列（列名错位，压力集故意设计；须有阈值且表有快照）
    item_ghost_col = replace(item_max_ts, biz_ts_column="biz_ts_ghost_col_9x")

    groups = {
        "max_ts 缺 biz_ts_column": replace(item_max_ts, biz_ts_column=""),
        "checksum 缺 biz_ts_column": replace(item_checksum, biz_ts_column=""),
        "快照无该列": item_ghost_col,
    }
    results: dict[str, CheckVerdict] = {}

    def probe():
        for name, item in groups.items():
            results[name] = judge_check_item(
                item, stress_env.thresholds, stress_env.snapshot_dir, datetime.now()
            )

    _run_within_whitelist(probe)
    assert len(results) == 3, "三组字段缺失各跑一次"
    for name, verdict in results.items():
        assert verdict.verdict == "待补证据", f"{name} 必须判待补证据，不得判达标"
        assert verdict.observed_value == "", f"{name} 失败项实测值必须为空"
        assert "缺 biz_ts_column" in verdict.detail or "内无" in verdict.detail, f"{name} 缺项原因必须写明"