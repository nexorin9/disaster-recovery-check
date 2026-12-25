# -*- coding: utf-8 -*-
"""整场批次回放与审计链导出测试（task id 46）。

锁住四条主路径：

* 重放一致率 100%：逐步比对原批次记录（装配保真 + JSONL 双源核对）；
* 重放是纯读取：数据库写调用次数与模型出站调用次数均为 0（替身计数）；
* 审计包导出：结构化文本 + csv + 步骤账 JSONL，JSONL 条数与库内记录条数一致；
* 断点定位：有实测值无判定依据 / 有判定无证据行 / 已确认无回执 / 无步骤账 /
  手册锚缺失，都能点名断在哪一步。
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from drcheck.core.errors import DrcheckError
from drcheck.exec.step_ledger import LedgerStep
from drcheck.state.idempotency import make_idempotency_key
from drcheck.state.replay import (
    STAGE_EVIDENCE,
    STAGE_JUDGE,
    STAGE_LEDGER,
    STAGE_MEASURE,
    STAGE_REGISTER,
    STAGE_WRITEBACK,
    AUDIT_CSV_NAME,
    AUDIT_JSONL_NAME,
    AUDIT_TXT_NAME,
    ModelCallRecord,
    export_audit_bundle,
    import_model_call_records,
    replay_batch,
)
from drcheck.state.store import Store

# 注意导入顺序：drcheck.exec 先于 drcheck.model_gateway 加载（两者当前存在
# 循环导入，exec 先加载时链路可解析）——replay 模块已在上面完成加载。
from drcheck.model_gateway import AuditRecord, ModelGateway, GatewayConfig

BATCH = "B-RP"


# ---------------------------------------------------------------------------
# 替身：计数写入的 Store 子类（重放纯读取断言用）
# ---------------------------------------------------------------------------

_WRITE_METHODS = (
    "create_batch", "set_batch_status", "add_manual_item", "add_check_item",
    "set_check_verdict", "set_check_confirmed", "add_measurement", "add_evidence",
    "add_step", "add_receipt", "seed_transition_rules", "add_transition_event",
    "add_binding", "add_idempotency_key", "set_idempotency_status", "migrate",
)


def _spy_store_class():
    class SpyStore(Store):
        write_calls = 0

    for name in _WRITE_METHODS:
        def make(method_name):
            def wrapper(self, *args, **kwargs):
                self.write_calls += 1
                return getattr(Store, method_name)(self, *args, **kwargs)
            return wrapper

        setattr(SpyStore, name, make(name))
    return SpyStore


def _seed_store(store: Store) -> None:
    """灌入一个覆盖各种链路形态的批次（CK-01 完整、CK-03 缺判定、CK-04 缺证据…）。"""
    store.create_batch(BATCH, owner="演练负责人", drill_date="2026-03-18", status="核验中")
    for i in (1, 2, 3):
        store.add_manual_item(BATCH, f"HM-{i:02d}", item_text=f"手册条目 {i}", row_no=i + 1)

    def add(cid, manual_no, verdict, *, row_no, issues=""):
        store.add_check_item(BATCH, cid, manual_item_no=manual_no, system_code="HIS",
                             env="dr", table_name=f"t{cid[-1]}", biz_ts_column="biz_ts",
                             metric="max_ts", threshold_value="5", row_no=row_no,
                             verdict=verdict, issues=issues)

    def full_chain(cid, seq, observed="2026-03-18 09:50:03"):
        store.add_measurement(BATCH, cid, observed_value=observed,
                              source=f"HIS.dr.t1.biz_ts", tool_name="file")
        store.add_evidence(BATCH, cid, "HIS.dr.t1.biz_ts@3", source_file="t1.csv", row_no=3)
        store.add_step(BATCH, cid, seq=seq, sql_text=f"SELECT max(biz_ts) FROM t_{cid[-1]}",
                       params="{}", result_first_row=observed, latency_ms=5,
                       operator="zhang", evidence_line="HIS.dr.t1.biz_ts@3")

    # CK-01：完整链路（达标 + 已确认 + 回执）。
    add("CK-01", "HM-01", "达标", row_no=2)
    full_chain("CK-01", 1)
    store.set_check_confirmed(BATCH, "CK-01", True, operator="zhang")
    key = make_idempotency_key(BATCH, "CK-01")
    store.add_idempotency_key(key, BATCH, "CK-01", "fp-01", status="done")
    store.add_receipt(BATCH, "CK-01", idempotency_key=key, ticket_id="T-01",
                      status="done", http_status=200)

    # CK-02：不达标、未确认、无回执（未确认不外发，不算断点）。
    add("CK-02", "HM-02", "不达标", row_no=3, issues="缺口 150 行")
    full_chain("CK-02", 2, observed="850")

    # CK-03：有实测值无判定依据（断在「判定结论」）。
    add("CK-03", "HM-03", "", row_no=4)
    full_chain("CK-03", 3)

    # CK-04：有判定无实测值、无证据行（断在「实测值」与「证据行」）。
    add("CK-04", "HM-01", "达标", row_no=5)
    store.add_step(BATCH, "CK-04", seq=4, sql_text="SELECT count(*) FROM t4", params="{}",
                   result_first_row="100", latency_ms=3, operator="zhang")

    # CK-05：完整链路但已确认无回执（断在「写回回执」）。
    add("CK-05", "HM-02", "达标", row_no=6)
    full_chain("CK-05", 5)
    store.set_check_confirmed(BATCH, "CK-05", True, operator="li")

    # CK-06：待补证据（拒判类结论合法，不算断点）。
    add("CK-06", "HM-03", "待补证据", row_no=7, issues="缺 biz_ts_column")
    store.add_evidence(BATCH, "CK-06", "HIS.dr.t6.<未登记列>@0", source_file="checklist.csv")
    store.add_step(BATCH, "CK-06", seq=6, sql_text="", params="{}", result_first_row="",
                   latency_ms=0, operator="zhang")

    # CK-07：手册锚缺失（HM-99 未登记，断在「核查项登记」）。
    add("CK-07", "HM-99", "达标", row_no=8)
    full_chain("CK-07", 7)

    # 迁移事件账：一好一坏（拒绝带错误码）。
    store.add_transition_event(BATCH, "切换中", "核验中", trigger="switch_complete",
                               actor="演练负责人", result="ok")
    store.add_transition_event(BATCH, "核验中", "已判定", trigger="verify_complete",
                               actor="演练负责人", result="rejected",
                               error_code="E_INVALID_TRANSITION")


@pytest.fixture()
def env(tmp_path):
    store = Store(tmp_path / "state.db")
    _seed_store(store)
    yield store, tmp_path
    store.close()


def _db_step_count(store: Store) -> int:
    return sum(len(store.list_steps(BATCH, item.check_item_id)) for item in store.list_check_items(BATCH))


# ---------------------------------------------------------------------------
# 重放一致率 100%
# ---------------------------------------------------------------------------


def test_replay_consistency_100(env):
    store, _ = env
    replay = replay_batch(store, BATCH)

    expected = _db_step_count(store)
    assert expected == 7
    assert replay.consistency.total == expected
    assert replay.consistency.matched == expected
    assert replay.consistency.rate == 1.0
    assert replay.consistency.mismatches == []

    # 逐步比对：每条链路的步骤与库内原记录逐字段一致（含顺序）。
    for chain in replay.chains:
        rows = store.list_steps(BATCH, chain.check_item_id)
        assert [s["step_no"] for s in chain.steps] == [int(r.seq) for r in rows]
        for step, row in zip(chain.steps, rows):
            assert step["sql_text"] == row.sql_text
            assert step["operator"] == row.operator
            assert step["recorded_at"] == row.at


def test_replay_unknown_batch_raises(env):
    store, _ = env
    with pytest.raises(DrcheckError) as exc_info:
        replay_batch(store, "B-NOT-EXIST")
    assert exc_info.value.code == "E_BATCH_NOT_FOUND"


# ---------------------------------------------------------------------------
# 重放纯读取：数据库写调用与模型出站调用均为 0
# ---------------------------------------------------------------------------


def test_replay_zero_outbound_calls(env, tmp_path, monkeypatch):
    """重放期间：Store 写方法调用次数 0；模型网关出站调用次数 0（替身计数）。"""
    store, _ = env

    # 模型侧：真调一次网关产生审计元数据（替身计数），随后重放不得再出站。
    monkeypatch.setenv("LLM_BASE_URL", "http://llm.test/v1")
    monkeypatch.setenv("LLM_API_KEY", "llm-key-secret")
    monkeypatch.setenv("LLM_MODEL", "test-model")
    outbound = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        outbound["count"] += 1
        return httpx.Response(200, json={
            "choices": [{"message": {"content": json.dumps({
                "thought": "查备用库最大时间戳",
                "sql": "SELECT max(biz_ts) FROM t1",
                "tables": ["t1"],
                "columns": ["biz_ts"],
                "expected_metric": "max_ts",
                "notes": "",
            }, ensure_ascii=False)}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20},
        })

    gateway = ModelGateway(
        config=GatewayConfig(
            base_url="http://llm.test/v1", api_key="llm-key-secret", model="test-model",
        ),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    try:
        gateway.complete([{"role": "user", "content": "核查 CK-01"}], check_item_id="CK-01")
        assert outbound["count"] == 1
        records = import_model_call_records(gateway.audit_log)
        assert len(records) == 1
        outbound["count"] = 0  # 复位：重放期间的新出站计数必须保持 0。

        # 数据库侧：计数写入的 Store 替身。
        spy = _spy_store_class()(tmp_path / "state.db")
        spy.write_calls = 0  # 构造期 migrate 不计入重放断言。
        replay = replay_batch(spy, BATCH, model_calls=records)
        assert spy.write_calls == 0, "重放不得写库"
        assert outbound["count"] == 0, "重放不得发起模型出站调用"
        # 重放产物完整：链路齐全、CK-01 挂上模型调用。
        assert len(replay.chains) == 7
        chain = replay.chain_of("CK-01")
        assert chain is not None and len(chain.model_calls) == 1
        assert chain.model_calls[0].check_item_id == "CK-01"
        spy.close()
    finally:
        gateway.close()


def test_replay_does_not_modify_rows(env):
    store, _ = env
    before = {
        item.check_item_id: (item.verdict, item.confirmed) for item in store.list_check_items(BATCH)
    }
    steps_before = _db_step_count(store)
    replay_batch(store, BATCH)
    after = {
        item.check_item_id: (item.verdict, item.confirmed) for item in store.list_check_items(BATCH)
    }
    assert before == after
    assert _db_step_count(store) == steps_before


# ---------------------------------------------------------------------------
# 审计包导出：JSONL 条数与库内记录条数一致
# ---------------------------------------------------------------------------


def test_audit_package_jsonl_count_matches_db(env):
    store, tmp_path = env
    out_dir = tmp_path / "audit"
    result = export_audit_bundle(store, BATCH, out_dir)

    txt_path, csv_path, jsonl_path = result["audit_txt"], result["audit_csv"], result["step_ledger_jsonl"]
    assert txt_path.name == AUDIT_TXT_NAME and txt_path.exists()
    assert csv_path.name == AUDIT_CSV_NAME and csv_path.exists()
    assert jsonl_path.name == AUDIT_JSONL_NAME and jsonl_path.exists()

    # JSONL 条数与库内步骤账记录条数一致（用例断言）。
    lines = [line for line in jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == _db_step_count(store) == result["counts"]["steps"]
    for line in lines:
        payload = json.loads(line)
        assert payload["batch_no"] == BATCH
        assert payload["check_item_id"].startswith("CK-")

    # 结构化文本：批次号 + 断点摘要 + 逐链路段 + 迁移事件账。
    text = txt_path.read_text(encoding="utf-8")
    assert f"batch_no: {BATCH}" in text
    assert "== 链路断点摘要 ==" in text
    assert "CK-03" in text and "判定结论" in text
    assert "== 批次状态迁移事件账 ==" in text
    assert "E_INVALID_TRANSITION" in text

    # csv：平铺行含 step / break / transition 等记录类型。
    csv_text = csv_path.read_text(encoding="utf-8-sig")
    assert "step" in csv_text and "break" in csv_text and "transition" in csv_text

    # 导出的 JSONL 可回填重放做双源核对（一致率仍 100%）。
    replay = replay_batch(store, BATCH, ledger_jsonl=jsonl_path)
    assert replay.consistency.rate == 1.0


# ---------------------------------------------------------------------------
# 断点定位
# ---------------------------------------------------------------------------


def test_chain_break_locates_missing_stage(env):
    store, _ = env
    replay = replay_batch(store, BATCH)

    breaks_by_item: dict[str, set[str]] = {}
    for brk in replay.breaks:
        breaks_by_item.setdefault(brk.check_item_id, set()).add(brk.missing_stage)

    assert breaks_by_item == {
        "CK-03": {STAGE_JUDGE},        # 有实测值无判定依据
        "CK-04": {STAGE_MEASURE, STAGE_EVIDENCE},  # 有判定无实测值、无证据行
        "CK-05": {STAGE_WRITEBACK},    # 已确认但缺写回回执
        "CK-07": {STAGE_REGISTER},     # 手册条目锚缺失
    }
    # 完整链路 / 合法拒判 / 未确认不外发：无断点。
    for cid in ("CK-01", "CK-02", "CK-06"):
        assert cid not in breaks_by_item

    detail_map = {(brk.check_item_id, brk.missing_stage): brk.detail for brk in replay.breaks}
    assert "有实测值无判定依据" in detail_map[("CK-03", STAGE_JUDGE)]
    assert "有判定无证据行" in detail_map[("CK-04", STAGE_EVIDENCE)]
    assert "缺写回回执" in detail_map[("CK-05", STAGE_WRITEBACK)]
    assert "HM-99" in detail_map[("CK-07", STAGE_REGISTER)]
    # 汇总断言：BatchReplay.breaks 与各链路 breaks 一致。
    assert len(replay.breaks) == sum(len(chain.breaks) for chain in replay.chains)


def test_chain_break_ledger_stage(env, tmp_path):
    """无步骤账的核查项：断在「步骤账」（R4 可追溯不满足）。"""
    store, _ = env
    store.add_check_item(BATCH, "CK-08", manual_item_no="HM-01", system_code="HIS",
                         env="dr", table_name="t8", metric="row_count",
                         threshold_value="10", verdict="不达标")
    store.add_measurement(BATCH, "CK-08", observed_value="9", source="HIS.dr.t8.*")
    store.add_evidence(BATCH, "CK-08", "HIS.dr.t8.*@0")
    replay = replay_batch(store, BATCH)
    chain = replay.chain_of("CK-08")
    assert chain is not None
    stages = {brk.missing_stage for brk in chain.breaks}
    assert STAGE_LEDGER in stages
    assert any("无步骤账" in brk.detail for brk in chain.breaks)


# ---------------------------------------------------------------------------
# 模型调用元数据：从 gateway 审计结构导入
# ---------------------------------------------------------------------------


def test_import_model_call_records_from_gateway_audit():
    """AuditRecord → ModelCallRecord 逐字段导入；凭据字段永不携带。"""
    audit = AuditRecord(
        request_id="req-1", model="test-model", base_url_host="llm.test",
        prompt_tokens=100, completion_tokens=20, latency_ms=35.5,
        schema_valid=True, attempts=1, degraded=False, error_code="",
        check_item_id="CK-01", prompt_sha256="ab" * 32, prompt_summary="摘要",
        sql_text="SELECT max(biz_ts) FROM t1",
    )
    records = import_model_call_records([audit])
    assert len(records) == 1
    record = records[0]
    assert isinstance(record, ModelCallRecord)
    assert record.request_id == "req-1"
    assert record.base_url_host == "llm.test"
    assert record.prompt_tokens == 100 and record.completion_tokens == 20
    assert record.schema_valid is True and record.attempts == 1
    assert record.check_item_id == "CK-01"
    assert record.sql_text == "SELECT max(biz_ts) FROM t1"
    # 凭据不入内：没有 api_key / token 字段。
    assert "api_key" not in record.to_dict()
    assert "token" not in {k for k in record.to_dict() if k not in ("prompt_tokens", "completion_tokens")}

    # 空输入 / 鸭子类型替身均可消费。
    assert import_model_call_records(None) == []
    assert import_model_call_records([]) == []

    class DuckAudit:
        request_id = "req-2"
        model = "m"
        base_url_host = "h"
        prompt_tokens = 1
        completion_tokens = 2
        latency_ms = 3.0
        schema_valid = False
        attempts = 2
        degraded = True
        error_code = "E_MODEL_UNREACHABLE"
        check_item_id = ""
        prompt_sha256 = ""
        prompt_summary = ""
        sql_text = ""

    duck = import_model_call_records([DuckAudit()])[0]
    assert duck.degraded is True and duck.error_code == "E_MODEL_UNREACHABLE"


def test_replay_groups_model_calls(env):
    """模型调用按 check_item_id 挂链路；未挂钩的进 unassigned。"""
    store, _ = env
    calls = [
        ModelCallRecord(request_id="r1", check_item_id="CK-01", model="m"),
        ModelCallRecord(request_id="r2", check_item_id="CK-02", model="m"),
        ModelCallRecord(request_id="r3", check_item_id="", model="m"),
    ]
    replay = replay_batch(store, BATCH, model_calls=calls)
    assert len(replay.chain_of("CK-01").model_calls) == 1
    assert len(replay.chain_of("CK-02").model_calls) == 1
    assert len(replay.model_calls_unassigned) == 1
    assert replay.model_calls_unassigned[0].request_id == "r3"


# ---------------------------------------------------------------------------
# JSONL 双源核对：一致 100%，篡改后点名
# ---------------------------------------------------------------------------


def _write_ledger_jsonl(store: Store, path: Path, *, tamper: str = "") -> None:
    """把库内步骤账写成执行层 LedgerStep 的 JSONL（step_no 与 seq 同口径）。"""
    steps: list[LedgerStep] = []
    for item in store.list_check_items(BATCH):
        for row in store.list_steps(BATCH, item.check_item_id):
            try:
                params = json.loads(row.params or "{}")
            except ValueError:
                params = {}
            try:
                first_row = json.loads(row.result_first_row) if row.result_first_row else ""
            except ValueError:
                first_row = row.result_first_row
            sql_text = row.sql_text
            if tamper and row.check_item_id == tamper:
                sql_text = "SELECT tampered FROM nowhere"
            evidence_line = str(row.evidence_line or "")
            steps.append(LedgerStep(
                step_no=int(row.seq),
                check_item_id=str(row.check_item_id),
                sql_text=sql_text,
                params=dict(params) if isinstance(params, dict) else {},
                first_row=first_row,
                elapsed_ms=float(row.latency_ms),
                operator=str(row.operator),
                evidence_lines=[line for line in evidence_line.split(";") if line] if evidence_line else [],
                recorded_at=str(row.at),
            ))
    text = "".join(json.dumps(step.to_dict(), ensure_ascii=False, sort_keys=True) + "\n" for step in steps)
    path.write_text(text, encoding="utf-8")


def test_jsonl_cross_check_match_and_tamper(env, tmp_path):
    store, _ = env
    good_path = tmp_path / "ledger_good.jsonl"
    _write_ledger_jsonl(store, good_path)
    replay = replay_batch(store, BATCH, ledger_jsonl=good_path)
    assert replay.consistency.rate == 1.0
    assert replay.consistency.mismatches == []

    bad_path = tmp_path / "ledger_bad.jsonl"
    _write_ledger_jsonl(store, bad_path, tamper="CK-03")
    replay_bad = replay_batch(store, BATCH, ledger_jsonl=bad_path)
    assert replay_bad.consistency.rate < 1.0
    assert any("CK-03" in mismatch for mismatch in replay_bad.consistency.mismatches)