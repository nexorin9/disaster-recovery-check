# -*- coding: utf-8 -*-
"""写回失败恢复测试（task id 34）。

覆盖 spec §5 幂等与重试、§7 正式接口写失败路径：

* 500 / 超时 / 断网 → 指数退避**重试 3 次**（共 4 次尝试）后显式标
  「失败（已重试 3 次）」（E_WRITEBACK_NON_2XX，用例断言重试计数与退避序列）；
* 4xx **不重试**：400 标配置错误并列出缺失项（重试计数 0）；401 列凭据变量名；
* 非 2xx 处置：不推进批次状态（BatchStateMachine 不动）、保留幂等键
  ``pending`` 可重投（探活分支见 test_itsm_client）、失败原因落步骤账
  （LedgerStep + 库内行）与失败清单；
* 断网重投（**跨进程**，test_store.py 的子进程写法）：子进程提交失败留
  pending，父进程重投命中同键，工单数不增加；
* 失败项清单导出（csv / 文本：核查项 id + 失败原因 + 重试次数 + 幂等键）。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from drcheck.core.errors import DrcheckError
from drcheck.exec.step_ledger import StepLedger
from drcheck.state.idempotency import IDEMPOTENCY_PENDING, IdempotencyRegistry, make_idempotency_key
from drcheck.state.store import Store
from drcheck.writeback.itsm_client import ITSMClient, build_ticket
from drcheck.writeback.retry_policy import (
    E_WRITEBACK_NON_2XX,
    KIND_TIMEOUT,
    MAX_RETRIES,
    RetryPolicy,
    WritebackFailureList,
    execute_post,
)

ROOT = Path(__file__).resolve().parent.parent
TOKEN = "tok-retry-secret-77"
BASE_URL = "http://itsm.test"

# 子进程脚本：断网（连接失败）提交写回 → 显式失败、幂等键留 pending。
# 跨进程验证用（test_store.py 的子进程写法）：父进程随后重投命中同键。
_CHILD_WRITEBACK_FAIL = """
import sys
sys.path.insert(0, sys.argv[1])
import httpx
from drcheck.core.errors import DrcheckError
from drcheck.state.idempotency import IdempotencyRegistry
from drcheck.state.store import Store
from drcheck.writeback.itsm_client import ITSMClient, build_ticket
from drcheck.writeback.retry_policy import RetryPolicy

def handler(request):
    raise httpx.ConnectError("network down (simulated)")

db_path, batch_no, check_item_id = sys.argv[2], sys.argv[3], sys.argv[4]
store = Store(db_path)
registry = IdempotencyRegistry(store)
client = ITSMClient(registry=registry, store=store,
                    transport=httpx.MockTransport(handler),
                    policy=RetryPolicy(backoff_base_s=0.0),
                    operator="child-process")
ticket = build_ticket(system_name="HIS", severity="高", observed_value="850",
                      evidence_lines=["HIS.dr.t1.biz_ts@5"], owner_dept="信息科",
                      drill_batch_no=batch_no, check_item_id=check_item_id, item_no="HM-02")
try:
    client.create_ticket(batch_no, check_item_id, ticket)
    print("UNEXPECTED_SUCCESS")
except DrcheckError as exc:
    print("FAILED:" + exc.code)
record = registry.record_of(batch_no, check_item_id)
print("KEY_STATUS:" + (record.status if record else "none"))
store.close()
"""


def _run_child(db_path: Path, batch_no: str, check_item_id: str) -> subprocess.CompletedProcess:
    script = db_path.parent / "_child_writeback.py"
    script.write_text(_CHILD_WRITEBACK_FAIL, encoding="utf-8")
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    return subprocess.run(
        [sys.executable, str(script), str(ROOT), str(db_path), batch_no, check_item_id],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=env, timeout=120,
    )


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """状态库（批次停在「核验中」）+ 登记处 + 失败清单 + 两个已确认核查项。"""
    monkeypatch.setenv("ITSM_BASE_URL", BASE_URL)
    monkeypatch.setenv("ITSM_API_TOKEN", TOKEN)
    store = Store(tmp_path / "state.db")
    store.create_batch("B1", owner="演练负责人", status="核验中")
    for cid in ("CK-01", "CK-02"):
        store.add_check_item("B1", cid, manual_item_no="HM-02", system_code="HIS",
                             env="dr", table_name="t1", metric="row_count",
                             verdict="不达标", issues="缺口 150 行")
        store.set_check_confirmed("B1", cid, True, operator="zhang")
    registry = IdempotencyRegistry(store)
    yield store, registry, tmp_path
    store.close()


def _ticket(cid: str = "CK-01"):
    return build_ticket(
        system_name="HIS", severity="高", observed_value="850",
        evidence_lines=["HIS.dr.t1.biz_ts@5"], owner_dept="信息科",
        drill_batch_no="B1", check_item_id=cid, item_no="HM-02",
    )


def _client(env, **kwargs) -> ITSMClient:
    store, registry, _ = env
    kwargs.setdefault("policy", RetryPolicy(backoff_base_s=0.0))
    return ITSMClient(registry=registry, store=store, **kwargs)


# ---------------------------------------------------------------------------
# 500：重试 3 次后显式标「失败（已重试 3 次）」
# ---------------------------------------------------------------------------


def test_500_retries_three_then_explicit_failure(env):
    """5xx 场景：共 4 次尝试（重试 3 次），退避 0.5/1.0/2.0 秒，最终显式失败。"""
    calls: list[httpx.Request] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(503, json={"detail": "service unavailable"})

    failures = WritebackFailureList()
    with _client(env, transport=httpx.MockTransport(handler), failures=failures,
                 policy=RetryPolicy(max_retries=MAX_RETRIES, backoff_base_s=0.5,
                                    sleeper=sleeps.append)) as client:
        with pytest.raises(DrcheckError) as exc_info:
            client.create_ticket("B1", "CK-01", _ticket())

    assert exc_info.value.code == E_WRITEBACK_NON_2XX
    assert "失败（已重试 3 次）" in str(exc_info.value)
    assert len(calls) == 4, "超时/5xx 须重试 3 次（共 4 次请求）后显式失败"
    assert sleeps == [0.5, 1.0, 2.0], "指数退避序列：base × 2^n"
    assert len(failures.failures) == 1
    assert failures.failures[0].retry_count == 3
    assert failures.failures[0].attempts == 4
    assert failures.failures[0].idempotency_key == make_idempotency_key("B1", "CK-01")


def test_timeout_retries_three_then_failure(env):
    """超时同样按重试 3 次处理，耗尽后显式失败（分类为 timeout）。"""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        raise httpx.ConnectTimeout("simulated timeout")

    with _client(env, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(DrcheckError) as exc_info:
            client.create_ticket("B1", "CK-01", _ticket())
    assert exc_info.value.code == E_WRITEBACK_NON_2XX
    assert "失败（已重试 3 次）" in str(exc_info.value)
    assert len(calls) == 4


def test_retry_policy_delay_shape():
    """RetryPolicy.delay_for 的指数形态：base × 2^retry_index。"""
    policy = RetryPolicy(backoff_base_s=0.25)
    assert [policy.delay_for(i) for i in range(3)] == [0.25, 0.5, 1.0]


def test_execute_post_success_no_retry(env):
    """execute_post 单元口径：2xx 一次成功，零重试、零退避。"""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(201, json={"ticket_id": "T-1"})

    sleeps: list[float] = []
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        execution = execute_post(
            client, "http://itsm.test/api/v1/tickets",
            headers={}, json_body={"a": 1},
            policy=RetryPolicy(backoff_base_s=1.0, sleeper=sleeps.append),
        )
    assert execution.ok and execution.kind == "success"
    assert execution.attempts == 1 and execution.retries == 0
    assert sleeps == []
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# 4xx：不重试，标配置错误并列出缺失项
# ---------------------------------------------------------------------------


def test_400_no_retry_marks_config_error_with_missing_items(env):
    """400 场景：重试计数为 0，标配置错误并列出缺失项（severity）。"""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(400, json={"missing_fields": ["severity"]})

    failures = WritebackFailureList()
    with _client(env, transport=httpx.MockTransport(handler), failures=failures) as client:
        with pytest.raises(DrcheckError) as exc_info:
            client.create_ticket("B1", "CK-01", _ticket())

    assert exc_info.value.code == E_WRITEBACK_NON_2XX
    text = f"{exc_info.value} {exc_info.value.detail}"
    assert "配置错误" in text
    assert "不重试" in text
    assert "severity" in text, "4xx 必须列出缺失项"
    assert len(calls) == 1, "4xx 不重试"
    assert failures.failures[0].retry_count == 0
    assert failures.failures[0].attempts == 1


def test_401_no_retry_lists_env_names(env):
    """401：不重试，报 E_PERMISSION_MISSING 并列出凭据环境变量名。"""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(401, json={"detail": "unauthorized"})

    with _client(env, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(DrcheckError) as exc_info:
            client.create_ticket("B1", "CK-01", _ticket())
    assert exc_info.value.code == "E_PERMISSION_MISSING"
    text = f"{exc_info.value} {exc_info.value.detail}"
    assert "ITSM_BASE_URL" in text and "ITSM_API_TOKEN" in text
    assert TOKEN not in text
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# 非 2xx 处置：不推进批次状态、保留幂等键 pending、失败原因落步骤账
# ---------------------------------------------------------------------------


def test_failure_keeps_pending_key_and_batch_state(env):
    """写回失败：批次状态不动（仍「核验中」）、无回执、幂等键保留 pending 可重投。"""
    store, registry, _ = env

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"detail": "boom"})

    with _client(env, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(DrcheckError):
            client.create_ticket("B1", "CK-01", _ticket())

    # 批次状态未被推进（客户端从不触碰 BatchStateMachine）。
    assert store.get_batch("B1").status == "核验中"
    assert store.list_transition_events("B1") == [], "失败不得产生状态迁移事件"
    # 幂等键保留 pending（未 confirm），可重投。
    record = registry.record_of("B1", "CK-01")
    assert record is not None and record.status == IDEMPOTENCY_PENDING
    # 无回执登记。
    assert store.find_receipt_by_check("B1", "CK-01") is None


def test_failure_reason_in_step_ledger(env):
    """失败原因写进步骤账：内存 LedgerStep + 库内 step_ledger 行，凭据不入账。"""
    store, _, _ = env
    ledger = StepLedger(batch_no="B1")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"detail": f"boom token={TOKEN}"})

    with _client(env, transport=httpx.MockTransport(handler), ledger=ledger,
                 operator="zhang") as client:
        with pytest.raises(DrcheckError):
            client.create_ticket("B1", "CK-01", _ticket())

    steps = ledger.steps_for("CK-01")
    assert steps, "写回失败必须落步骤账"
    last = steps[-1]
    assert last.sql_text.startswith("<ITSM写回>")
    assert last.first_row["error_code"] == E_WRITEBACK_NON_2XX
    assert "失败（已重试 3 次）" in str(last.first_row.get("message", ""))
    # 对端回显的凭据形态内容被掩码，token 明文不入账。
    ledger_text = ledger.to_jsonl_text()
    assert TOKEN not in ledger_text
    assert "token=***" in ledger_text
    # 库内行同步落账。
    db_steps = store.list_steps("B1", "CK-01")
    assert db_steps and db_steps[-1].sql_text.startswith("<ITSM写回>")
    assert "失败" in db_steps[-1].result_first_row


# ---------------------------------------------------------------------------
# 断网重投（跨进程）：命中已登记幂等键，工单数不增加
# ---------------------------------------------------------------------------


def test_cross_process_resubmit_zero_extra_tickets(env):
    """子进程断网提交失败留 pending → 父进程重投命中同键，工单数不增加。"""
    store, registry, tmp_path = env
    db_path = tmp_path / "state.db"

    # 第一进程（子进程）：断网 → 显式失败，键留 pending。
    result = _run_child(db_path, "B1", "CK-01")
    assert result.returncode == 0, result.stderr
    assert "FAILED:" + E_WRITEBACK_NON_2XX in result.stdout
    assert "KEY_STATUS:" + IDEMPOTENCY_PENDING in result.stdout

    # 第二进程（父进程）：网络恢复后重投——探活未发现回执 → 允许重发。
    store.close()  # 模拟进程边界：父进程重建实例（子进程已关闭其连接）。
    parent_store = Store(db_path)
    try:
        parent_registry = IdempotencyRegistry(parent_store)
        # 重投前父进程库内确认位仍在（子进程写入的是同一库）。
        assert parent_store.get_check_item("B1", "CK-01").confirmed is True
        records = parent_store.list_idempotency_keys("B1")
        assert any(r.status == IDEMPOTENCY_PENDING for r in records)

        tickets: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            tickets.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"ticket_id": "T-PARENT-1"})

        with ITSMClient(registry=parent_registry, store=parent_store,
                        transport=httpx.MockTransport(handler),
                        policy=RetryPolicy(backoff_base_s=0.0)) as client:
            outcome = client.create_ticket("B1", "CK-01", _ticket(), probe=lambda k: None)
            assert outcome.status == "success"
            assert outcome.ticket_id == "T-PARENT-1"
            # 工单数不增加：整个断网-恢复过程只有重投这一次真正建单。
            assert len(tickets) == 1
            # 再投一次：命中已登记键（done），仍零新增。
            again = client.create_ticket("B1", "CK-01", _ticket())
            assert again.status == "duplicate"
            assert len(tickets) == 1
        record = parent_registry.record_of("B1", "CK-01")
        assert record is not None and record.status == "done"
        receipt = parent_store.find_receipt_by_check("B1", "CK-01")
        assert receipt is not None and receipt.ticket_id == "T-PARENT-1"
    finally:
        parent_store.close()


# ---------------------------------------------------------------------------
# 失败项清单导出（csv / 文本）
# ---------------------------------------------------------------------------


def test_failure_list_export_csv_and_text(env):
    """失败清单可导出：核查项 id + 失败原因 + 重试次数 + 幂等键（csv 与文本）。"""
    store, _, tmp_path = env
    failures = WritebackFailureList()

    def handler_500(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"detail": "boom"})

    def handler_400(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"missing_fields": ["owner_dept"]})

    with _client(env, transport=httpx.MockTransport(handler_500), failures=failures) as client:
        with pytest.raises(DrcheckError):
            client.create_ticket("B1", "CK-01", _ticket("CK-01"))
    with _client(env, transport=httpx.MockTransport(handler_400), failures=failures) as client:
        with pytest.raises(DrcheckError):
            client.create_ticket("B1", "CK-02", _ticket("CK-02"))

    assert len(failures.failures) == 2
    csv_path = failures.export_csv(tmp_path / "failures.csv")
    txt_path = failures.export_text(tmp_path / "failures.txt")

    csv_text = csv_path.read_text(encoding="utf-8-sig")
    header = csv_text.splitlines()[0]
    for column in ("核查项id", "失败原因", "重试次数", "幂等键"):
        assert column in header
    assert "CK-01" in csv_text and "失败（已重试 3 次）" in csv_text
    assert make_idempotency_key("B1", "CK-01") in csv_text
    assert "CK-02" in csv_text and "配置错误" in csv_text
    assert "owner_dept" in csv_text

    txt_text = txt_path.read_text(encoding="utf-8")
    assert "失败条数：2" in txt_text
    assert "核查项id：CK-01" in txt_text
    assert "重试次数：3" in txt_text
    assert "核查项id：CK-02" in txt_text
    assert "重试次数：0" in txt_text
    assert TOKEN not in txt_text