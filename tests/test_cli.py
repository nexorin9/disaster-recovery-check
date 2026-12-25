# -*- coding: utf-8 -*-
"""CLI 四个子命令测试（task id 44）。

锁住的主路径：

* doctor 三态退出码：全就绪 0 / 有缺项 1（列出缺失变量名）/ 有错误 2
  （连接失败等硬错误；错误优先于缺项）；
* doctor 凭据掩码：输出文本不含 DSN 口令 / Token / API Key 明文；
* doctor 缺驱动列缺项不崩溃、不静默降级本地替身（pymysql 未装的环境事实）；
* 无 DSN / 无 LLM_BASE_URL 不触发探测（只列缺项）；
* batch 跑 tests/samples 退出码 0 且 out/verdicts.csv 生成（既有行为不回归），
  摘要含「只出结论不写回」边界声明；
* replay / export 对不存在批次报 E_BATCH_NOT_FOUND 且退出码非 0；
* replay 对已播种批次点名链路断点，审计包三件套齐全且 JSONL 条数与库内一致；
* export 对已播种批次导出六分节报告（xlsx / csv、默认输出路径）；
* docs/cli.md 与 install.md 存在且含关键节（文件内容断言）。
"""

from __future__ import annotations

import csv
import importlib.util
from pathlib import Path

import httpx
import pytest

from drcheck.cli import (
    REQUIRED_ENV_VARS,
    STATUS_ERROR,
    STATUS_MISSING,
    STATUS_OK,
    DoctorItem,
    _probe_db_dsn,
    _probe_model_endpoint,
    build_parser,
    format_doctor_report,
    main,
    run_doctor,
)
from drcheck.state.store import Store
from drcheck.writeback.report_export import ALL_SECTIONS

ROOT = Path(__file__).resolve().parent.parent
SAMPLES = Path(__file__).resolve().parent / "samples"
BATCH_NO = "B-CLI"

#: 一份「全部配置齐备」的环境变量（DSN 指向不存在的本地端口；连通性探测由替身注入）。
FULL_ENV: dict[str, str] = {
    "DR_DB_DSN": "postgresql://ro:***@127.0.0.1:5432/his_dr",
    "HIS_DB_DSN": "mysql://ro:***@127.0.0.1:3306/his_prod",
    "ITSM_BASE_URL": "http://itsm.internal.example/api",
    "ITSM_API_TOKEN": "t-itsm-doctor",
    "ASSET_LEDGER_BASE_URL": "http://ledger.internal.example",
    "ASSET_LEDGER_TOKEN": "t-ledger-doctor",
    "INTERFACE_MONITOR_BASE_URL": "http://monitor.internal.example",
    "INTERFACE_MONITOR_TOKEN": "t-monitor-doctor",
    "LLM_BASE_URL": "http://llm.internal.example/v1",
    "LLM_API_KEY": "k-llm-doctor",
    "LLM_MODEL": "dr-llm-72b",
    "LLM_TIMEOUT": "60",
}

PYMYSQL_INSTALLED = importlib.util.find_spec("pymysql") is not None
PSYCOPG_INSTALLED = importlib.util.find_spec("psycopg") is not None


def _forbid_probe(*args: object, **kwargs: object) -> DoctorItem:
    """未配置时不应触发探测：替身被调到即测试失败。"""
    raise AssertionError("无 DSN / 无 LLM_BASE_URL 时不应触发连通性探测")


def _ok_probe(name: str) -> DoctorItem:
    return DoctorItem(name, STATUS_OK, "替身：连通")


# ---------------------------------------------------------------------------
# doctor：三态退出码
# ---------------------------------------------------------------------------


def test_doctor_all_ready_exit_0(tmp_path):
    """全部就绪（依赖齐 / 变量齐 / 探测全通 / 磁盘可写）→ 退出码 0。"""
    report = run_doctor(
        environ=dict(FULL_ENV, DRCHECK_HOME=str(tmp_path / "state")),
        module_available=lambda name: True,
        db_probe=lambda var, dsn: _ok_probe(f"数据库连通性 · {var}"),
        model_probe=lambda base_url, api_key, model, timeout_s: _ok_probe("模型端点可达性"),
        base_dir=tmp_path,
    )
    assert report.exit_code == 0
    assert not report.missing
    assert not report.errors
    assert "全部就绪" in report.verdict_text()


def test_doctor_missing_env_exit_1_lists_var_names(tmp_path):
    """缺 LLM_API_KEY 等变量 → 退出码 1，缺失清单逐个列出变量名；未配置不探测。"""
    env = {name: "" for name in REQUIRED_ENV_VARS}
    report = run_doctor(
        environ=env,
        module_available=lambda name: True,
        db_probe=_forbid_probe,
        model_probe=_forbid_probe,
        base_dir=tmp_path,
    )
    assert report.exit_code == 1
    assert not report.errors
    text = format_doctor_report(report)
    for name in REQUIRED_ENV_VARS:
        assert name in text, f"缺失清单必须列出变量名：{name}"
    assert "LLM_API_KEY" in text


def test_doctor_hard_error_exit_2(tmp_path):
    """连接失败等硬错误 → 退出码 2（错误优先于缺项）。"""
    report = run_doctor(
        environ=dict(FULL_ENV, DRCHECK_HOME=str(tmp_path / "state")),
        module_available=lambda name: True,
        db_probe=lambda var, dsn: DoctorItem(
            f"数据库连通性 · {var}", STATUS_ERROR, "替身：连接失败", "核对主机与端口"
        ),
        model_probe=lambda base_url, api_key, model, timeout_s: DoctorItem(
            "模型端点可达性", STATUS_ERROR, "替身：连接失败", "核对 LLM_BASE_URL"
        ),
        base_dir=tmp_path,
    )
    assert report.exit_code == 2
    assert len(report.errors) == 3  # dr + prod + 模型端点
    assert "有错误" in report.verdict_text()


@pytest.mark.skipif(PYMYSQL_INSTALLED, reason="锁定「缺驱动列缺项」语义；本机已装 pymysql 时跳过")
def test_doctor_missing_driver_is_missing_item_not_crash(tmp_path):
    """真实依赖自检：pymysql 未装 → 列缺项（不崩溃、不静默降级本地替身）。"""
    report = run_doctor(
        environ={name: "" for name in REQUIRED_ENV_VARS},
        db_probe=_forbid_probe,
        model_probe=_forbid_probe,
        base_dir=tmp_path,
    )
    pymysql_items = [item for item in report.items if item.name == "依赖 pymysql"]
    assert len(pymysql_items) == 1
    assert pymysql_items[0].status == STATUS_MISSING
    assert "本地替身" in pymysql_items[0].suggestion
    assert report.exit_code == 1  # 有缺项、无硬错误


@pytest.mark.skipif(not PSYCOPG_INSTALLED, reason="真实连通性探测需要 psycopg；未装时跳过")
def test_doctor_real_db_probe_refused_port_is_error_and_masks_password():
    """真实探测：DSN 指向拒绝端口 → 错误项；口令段掩码，异常文本不含凭据明文。

    DSN 带 ``connect_timeout=2``：把拒绝端口的探测耗时框死在秒级（回归套件不等待）。
    """
    item = _probe_db_dsn("DR_DB_DSN", "postgresql://ops:s3cr3t-pass@127.0.0.1:1/his_dr?connect_timeout=2")
    assert item.status == STATUS_ERROR
    assert "s3cr3t-pass" not in item.detail
    assert "***" in item.detail


def test_doctor_model_probe_semantics_401_200_and_unreachable():
    """模型端点探测口径：401=可达但凭据问题（缺项）；2xx=就绪；连接失败=错误。"""

    def client_with(status: int) -> httpx.Client:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status, json={"ok": True})

        return httpx.Client(transport=httpx.MockTransport(handler))

    ok = _probe_model_endpoint("http://llm.example/v1", "k", "m", 5.0, client=client_with(200))
    assert ok.status == STATUS_OK

    denied = _probe_model_endpoint("http://llm.example/v1", "k", "m", 5.0, client=client_with(401))
    assert denied.status == STATUS_MISSING
    assert "凭据问题" in denied.detail

    def refusing_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    unreachable = _probe_model_endpoint(
        "http://llm.example/v1", "k", "m", 5.0,
        client=httpx.Client(transport=httpx.MockTransport(refusing_handler)),
    )
    assert unreachable.status == STATUS_ERROR


def test_doctor_output_masks_credentials(tmp_path):
    """自检输出不得含凭据明文：DSN 口令段掩码为 ***。"""
    env = {name: "" for name in REQUIRED_ENV_VARS}
    env["DR_DB_DSN"] = "mysql://ops:s3cr3t-pass@127.0.0.1:3306/his"
    report = run_doctor(environ=env, base_dir=tmp_path)
    text = format_doctor_report(report)
    assert "s3cr3t-pass" not in text
    assert "***" in text
    assert report.exit_code == 1


def test_doctor_disk_check_reports_state_dir(tmp_path):
    """磁盘自检覆盖 out/、logs/ 与状态库目录（DRCHECK_HOME 指向处）。"""
    state_dir = tmp_path / "custom-state"
    report = run_doctor(
        environ=dict(FULL_ENV, DRCHECK_HOME=str(state_dir)),
        module_available=lambda name: True,
        db_probe=lambda var, dsn: _ok_probe(f"数据库连通性 · {var}"),
        model_probe=lambda base_url, api_key, model, timeout_s: _ok_probe("模型端点可达性"),
        base_dir=tmp_path,
    )
    disk_items = [item for item in report.items if item.name.startswith("磁盘可写")]
    assert len(disk_items) == 3
    assert all(item.status == STATUS_OK for item in disk_items)
    assert any(str(state_dir) in item.detail for item in disk_items)


# ---------------------------------------------------------------------------
# batch：既有行为不回归
# ---------------------------------------------------------------------------


def test_batch_runs_samples_exit_0_and_writes_verdicts(tmp_path, capsys):
    code = main(["batch", "--sample", str(SAMPLES), "--out", str(tmp_path)])
    assert code == 0
    out_csv = tmp_path / "verdicts.csv"
    assert out_csv.exists(), "batch 必须生成 out/verdicts.csv"
    with out_csv.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.reader(handle))
    assert len(rows) == 4
    assert [row[2] for row in rows[1:]] == ["达标", "不达标", "待补证据"]
    assert (tmp_path / "summary.json").exists()
    captured = capsys.readouterr().out
    assert "只出结论不写回" in captured, "摘要必须声明写回边界"


def test_batch_missing_sample_exit_2(tmp_path, capsys):
    code = main(["batch", "--sample", str(tmp_path / "nope"), "--out", str(tmp_path / "out")])
    assert code == 2
    assert "E_FILE_MISSING" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# replay / export：不存在批次与已播种批次
# ---------------------------------------------------------------------------


@pytest.fixture()
def state_home(tmp_path, monkeypatch):
    """DRCHECK_HOME 指向临时目录：状态库与产品目录隔离。"""
    home = tmp_path / "state-home"
    monkeypatch.setenv("DRCHECK_HOME", str(home))
    return home


def _seed_cli_batch(store: Store) -> None:
    """灌入一个最小批次：CK-01 完整链路、CK-02 无步骤账（断点在「步骤账」）。"""
    store.create_batch(BATCH_NO, owner="演练负责人", drill_date="2026-03-18", status="核验中")
    store.add_manual_item(BATCH_NO, "HM-01", item_text="手册条目 1", row_no=2)
    store.add_check_item(
        BATCH_NO, "CK-01", manual_item_no="HM-01", system_code="HIS", env="dr",
        table_name="t1", biz_ts_column="biz_ts", metric="max_ts",
        threshold_value="5", row_no=2, verdict="达标",
    )
    store.add_measurement(BATCH_NO, "CK-01", observed_value="2026-03-18 09:50:03",
                          source="HIS.dr.t1.biz_ts", tool_name="file")
    store.add_evidence(BATCH_NO, "CK-01", "HIS.dr.t1.biz_ts@3", source_file="t1.csv", row_no=3)
    store.add_step(BATCH_NO, "CK-01", seq=1, sql_text="SELECT max(biz_ts) FROM t1",
                   params="{}", result_first_row="2026-03-18 09:50:03", latency_ms=5,
                   operator="zhang", evidence_line="HIS.dr.t1.biz_ts@3")
    store.add_check_item(
        BATCH_NO, "CK-02", manual_item_no="HM-01", system_code="HIS", env="dr",
        table_name="t2", biz_ts_column="biz_ts", metric="max_ts",
        threshold_value="5", row_no=3, verdict="",
    )


def test_replay_missing_batch_exit_2(state_home, capsys):
    code = main(["replay", "--batch-no", "NO-SUCH-BATCH"])
    assert code == 2
    assert "E_BATCH_NOT_FOUND" in capsys.readouterr().err


def test_export_missing_batch_exit_2(state_home, capsys):
    code = main(["export", "--batch-no", "NO-SUCH-BATCH", "--format", "csv"])
    assert code == 2
    assert "E_BATCH_NOT_FOUND" in capsys.readouterr().err


def test_replay_seeded_batch_names_chain_breaks(state_home, capsys):
    with Store() as store:
        _seed_cli_batch(store)
    code = main(["replay", "--batch-no", BATCH_NO])
    assert code == 0
    out = capsys.readouterr().out
    assert BATCH_NO in out
    assert "断点" in out
    assert "CK-02" in out and "步骤账" in out, "链路断点必须点名到核查项与阶段"


def test_replay_audit_package_writes_three_files(state_home, tmp_path):
    with Store() as store:
        _seed_cli_batch(store)
    pkg_dir = tmp_path / "audit"
    code = main(["replay", "--batch-no", BATCH_NO, "--audit-package", str(pkg_dir)])
    assert code == 0
    txt = pkg_dir / "audit.txt"
    csv_path = pkg_dir / "audit.csv"
    jsonl = pkg_dir / "step_ledger.jsonl"
    assert txt.exists() and csv_path.exists() and jsonl.exists(), "审计包三件套（txt+csv+JSONL）齐全"
    with Store() as store:
        db_steps = sum(
            len(store.list_steps(BATCH_NO, item.check_item_id))
            for item in store.list_check_items(BATCH_NO)
        )
    jsonl_lines = [line for line in jsonl.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(jsonl_lines) == db_steps, "JSONL 条数必须与库内步骤账记录条数一致"


def test_export_seeded_batch_six_sections_csv(state_home, tmp_path):
    with Store() as store:
        _seed_cli_batch(store)
    out_path = tmp_path / "report.csv"
    code = main(["export", "--batch-no", BATCH_NO, "--format", "csv", "--out", str(out_path)])
    assert code == 0
    text = out_path.read_text(encoding="utf-8-sig")
    for section in ALL_SECTIONS:
        assert section in text, f"报告缺少规定分节：{section}"
    assert "演练负责人" in text and "复核人" in text, "签署位三要素齐全"


def test_export_default_out_path_uses_batch_no(state_home, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with Store() as store:
        _seed_cli_batch(store)
    code = main(["export", "--batch-no", BATCH_NO, "--format", "xlsx"])
    assert code == 0
    assert (tmp_path / "out" / f"结论报告-{BATCH_NO}.xlsx").exists()


# ---------------------------------------------------------------------------
# 参数面与文档
# ---------------------------------------------------------------------------


def test_parser_lists_exactly_four_subcommands():
    text = build_parser().format_help()
    for name in ("batch", "doctor", "replay", "export"):
        assert name in text
    # CLI 只作运维与排障通道：不扩成第二套完整入口（不加新子命令）。
    assert "serve" not in text and "gui" not in text


def test_docs_cli_md_exists_with_key_sections():
    path = ROOT / "docs" / "cli.md"
    assert path.exists(), "docs/cli.md 必须存在"
    text = path.read_text(encoding="utf-8")
    for keyword in (
        "python -m drcheck.cli",
        "batch",
        "doctor",
        "replay",
        "export",
        "退出码",
        "只出结论不写回",
        "自检项",
        "三态",
        "审计包",
        "六分节",
        "E_BATCH_NOT_FOUND",
    ):
        assert keyword in text, f"docs/cli.md 缺少关键节：{keyword}"


def test_install_md_exists_with_key_sections():
    path = ROOT / "install.md"
    assert path.exists(), "install.md 必须存在"
    text = path.read_text(encoding="utf-8")
    for keyword in (
        "venv",
        "requirements.txt",
        "离线",
        "wheel",
        "DRCHECK_HOME",
        ".dr-check",
        "permission_export",
        "演练当天",
        "checklist",
        "doctor",
    ):
        assert keyword in text, f"install.md 缺少关键节：{keyword}"