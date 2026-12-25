# -*- coding: utf-8 -*-
"""ITSM 写回客户端测试（task id 12）。

覆盖 spec §2 / §5 / §8 的写回契约（本地接收器 = MockTransport 捕获请求，
替身只在测试数据层，不是最终对接面）：

* 请求体八字段齐全且**顺序与规范一致**（用例断言键序）；
* 头 Authorization: Bearer $ITSM_API_TOKEN + Idempotency-Key
  （sha256(batch_no:check_item_id)，与 state/idempotency.py 同口径）；
* 未确认项出站 POST 次数为 0（store 确认位与注入确认查询双路径）；
* 请求体与日志均不含 token 明文；凭据只从环境变量读；
* 缺字段客户端侧拒发（E_FIELD_MISSING），不靠对端报错兜底；
* 内容边界：工单文本无诊断 / 治疗建议字样，含禁用词即拒发；
* 提交成功 → confirm 落回执号，可反查结论 ↔ 工单；重复提交零新增工单；
* 401 报配置错误并列出变量名（不重试）。
"""

from __future__ import annotations

import json
import logging

import httpx
import pytest

from drcheck.core.errors import DrcheckError
from drcheck.exec.step_ledger import StepLedger
from drcheck.state.idempotency import (
    IDEMPOTENCY_DONE,
    IDEMPOTENCY_PENDING,
    IdempotencyRegistry,
    ProbeReceipt,
    make_idempotency_key,
)
from drcheck.state.store import Store
from drcheck.writeback.itsm_client import (
    ENV_API_TOKEN,
    ENV_BASE_URL,
    E_WRITEBACK_CONTENT_FORBIDDEN,
    E_WRITEBACK_UNCONFIRMED,
    TICKET_FIELD_ORDER,
    WRITEBACK_DUPLICATE,
    WRITEBACK_NEED_PROBE,
    WRITEBACK_RESOLVED_IN_FLIGHT,
    WRITEBACK_SUCCESS,
    ITSMClient,
    build_ticket,
)
from drcheck.writeback.retry_policy import RetryPolicy, WritebackFailureList

TOKEN = "tok-super-secret-9f3a"
BASE_URL = "http://itsm.test"


def _ticket(batch_no: str = "B1", check_item_id: str = "CK-01", **overrides):
    fields = dict(
        system_name="HIS",
        severity="高",
        observed_value="850",
        evidence_lines=["HIS.dr.med_ins_settle_dtl.biz_ts@5"],
        owner_dept="信息科",
        drill_batch_no=batch_no,
        check_item_id=check_item_id,
    )
    fields.update(overrides)
    return build_ticket(item_no="HM-02", **fields)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """状态库 + 幂等登记处 + 已确认/未确认两个核查项；凭据只走环境变量。"""
    monkeypatch.setenv(ENV_BASE_URL, BASE_URL)
    monkeypatch.setenv(ENV_API_TOKEN, TOKEN)
    store = Store(tmp_path / "state.db")
    store.create_batch("B1", owner="演练负责人")
    store.add_check_item("B1", "CK-01", manual_item_no="HM-02", system_code="HIS",
                         env="dr", table_name="med_ins_settle_dtl", metric="row_count",
                         verdict="不达标", issues="缺口 150 行")
    store.add_check_item("B1", "CK-02", manual_item_no="HM-01", system_code="HIS",
                         env="dr", table_name="his_order_dtl", metric="max_ts",
                         verdict="不达标")
    registry = IdempotencyRegistry(store)
    yield store, registry
    store.close()


def _client(env, **kwargs) -> ITSMClient:
    store, registry = env
    kwargs.setdefault("policy", RetryPolicy(backoff_base_s=0.0))
    return ITSMClient(registry=registry, store=store, **kwargs)


# ---------------------------------------------------------------------------
# 八字段契约：齐全 + 键序 + 头规范
# ---------------------------------------------------------------------------


def test_ticket_body_eight_fields_strict_order(env):
    """本地接收器收到的请求体八字段齐全且顺序与规范一致（断言键序）。"""
    store, _ = env
    store.set_check_confirmed("B1", "CK-01", True, operator="zhang")
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"ticket_id": "T-0001"})

    with _client(env, transport=httpx.MockTransport(handler)) as client:
        outcome = client.create_ticket("B1", "CK-01", _ticket())

    assert outcome.status == WRITEBACK_SUCCESS
    assert len(captured) == 1
    request = captured[0]
    assert request.method == "POST"
    assert str(request.url) == f"{BASE_URL}/api/v1/tickets"
    # 头规范：Bearer + Idempotency-Key（与 state/idempotency.py 同口径）。
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert request.headers["Idempotency-Key"] == make_idempotency_key("B1", "CK-01")
    # body 八字段齐全且严格按序（json.loads 保留文档键序）。
    body = json.loads(request.content.decode("utf-8"))
    assert list(body.keys()) == list(TICKET_FIELD_ORDER)
    assert set(body.keys()) == set(TICKET_FIELD_ORDER)
    assert body["evidence_lines"] == ["HIS.dr.med_ins_settle_dtl.biz_ts@5"]
    # 成功 → confirm 落回执号，可反查结论 ↔ 工单。
    receipt = store.find_receipt_by_check("B1", "CK-01")
    assert receipt is not None
    assert receipt.ticket_id == "T-0001"
    assert receipt.idempotency_key == make_idempotency_key("B1", "CK-01")
    assert _client(env).registry.record_of("B1", "CK-01").status == IDEMPOTENCY_DONE


# ---------------------------------------------------------------------------
# 确认门禁：未确认项出站 POST 次数为 0
# ---------------------------------------------------------------------------


def test_unconfirmed_item_zero_outbound_posts(env):
    """未经 store.set_check_confirmed 的核查项：拒发且出站 POST 次数为 0。"""
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"ticket_id": "T-NEVER"})

    # 路径一：store 确认位（CK-02 未确认）。
    with _client(env, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(DrcheckError) as exc_info:
            client.create_ticket("B1", "CK-02", _ticket(check_item_id="CK-02"))
    assert exc_info.value.code == E_WRITEBACK_UNCONFIRMED
    assert len(captured) == 0, "未确认项的出站 POST 次数必须为 0"

    # 路径二：注入的确认查询返回 False → 同样零外发。
    with _client(env, confirmation=lambda b, c: False,
                 transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(DrcheckError) as exc_info:
            client.create_ticket("B1", "CK-01", _ticket())
    assert exc_info.value.code == E_WRITEBACK_UNCONFIRMED
    assert len(captured) == 0

    # 无确认来源（既无 store 也无 confirmation）→ 拒发，不猜测确认状态。
    _, registry = env
    with ITSMClient(registry=registry, confirmation=None, store=None,
                    policy=RetryPolicy(backoff_base_s=0.0),
                    transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(DrcheckError) as exc_info:
            client.create_ticket("B1", "CK-01", _ticket())
    assert exc_info.value.code == E_WRITEBACK_UNCONFIRMED
    assert len(captured) == 0


def test_confirmation_query_true_allows_post(env):
    """注入确认查询返回 True（核查项在库但未确认）→ 允许外发一次。"""
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"ticket_id": "T-OK"})

    with _client(env, confirmation=lambda b, c: True,
                 transport=httpx.MockTransport(handler)) as client:
        outcome = client.create_ticket("B1", "CK-02", _ticket(check_item_id="CK-02"))
    assert outcome.status == WRITEBACK_SUCCESS
    assert len(captured) == 1


# ---------------------------------------------------------------------------
# 凭据安全：不入请求体 / 日志 / 异常
# ---------------------------------------------------------------------------


def test_token_never_in_body_log_or_exception(env):
    """请求体、日志、异常文本均不含 token 明文（头里正常使用不算泄漏）。"""
    store, _ = env
    store.set_check_confirmed("B1", "CK-01", True, operator="zhang")
    captured: list[httpx.Request] = []
    log_lines: list[str] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            log_lines.append(self.format(record))

    handler_logger = logging.getLogger("drcheck.writeback.itsm")
    capture = _Capture()
    capture.setFormatter(logging.Formatter("%(message)s"))
    handler_logger.addHandler(capture)
    handler_logger.setLevel(logging.DEBUG)

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        # 对端回显里即使带 token 形态文本，也必须在入账 / 入日志前被清洗。
        return httpx.Response(500, json={"detail": f"internal error token={TOKEN}"})

    try:
        with _client(env, transport=httpx.MockTransport(handler),
                     ledger=StepLedger(batch_no="B1"), failures=WritebackFailureList()) as client:
            with pytest.raises(DrcheckError):
                client.create_ticket("B1", "CK-01", _ticket())
    finally:
        handler_logger.removeHandler(capture)

    # 1) 请求头正常使用凭据（唯一合法位置）。
    assert captured[0].headers["Authorization"] == f"Bearer {TOKEN}"
    # 2) 请求体不含 token。
    assert TOKEN.encode("utf-8") not in captured[0].content
    # 3) 日志不含 token（含异常路径的 error 日志）。
    assert log_lines, "失败路径应有日志留痕"
    for line in log_lines:
        assert TOKEN not in line
    # 4) 异常文本不含 token；对端回显经 mask_secret 清洗（token=***）。
    # （换一个已确认核查项 CK-02 重放一次取异常文本——CK-01 的键已停在 pending。）
    store.set_check_confirmed("B1", "CK-02", True, operator="zhang")

    def handler401(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": f"unauthorized token={TOKEN}"})

    with _client(env, transport=httpx.MockTransport(handler401)) as client:
        with pytest.raises(DrcheckError) as exc_info:
            client.create_ticket("B1", "CK-02", _ticket(check_item_id="CK-02"))
    text = f"{exc_info.value} {exc_info.value.detail}"
    assert TOKEN not in text
    assert "token=***" in exc_info.value.detail, "对端回显的凭据形态内容应被掩码"


def test_credentials_only_from_env(monkeypatch, env):
    """凭据只从环境变量读：缺项报「缺凭据」并列出变量名，不静默降级。"""
    monkeypatch.delenv(ENV_BASE_URL, raising=False)
    monkeypatch.delenv(ENV_API_TOKEN, raising=False)
    with pytest.raises(DrcheckError) as exc_info:
        ITSMClient(registry=None, store=None)
    assert exc_info.value.code == "E_PERMISSION_MISSING"
    message = f"{exc_info.value} {exc_info.value.detail}"
    assert ENV_BASE_URL in message
    assert ENV_API_TOKEN in message


# ---------------------------------------------------------------------------
# 缺字段拒发（客户端侧，不靠对端兜底）
# ---------------------------------------------------------------------------


def test_missing_field_rejected_before_post(env):
    """八字段缺 / 空 → 客户端侧拒发并报字段缺失（E_FIELD_MISSING），零外发。"""
    store, _ = env
    store.set_check_confirmed("B1", "CK-01", True, operator="zhang")
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"ticket_id": "T-NEVER"})

    with _client(env, transport=httpx.MockTransport(handler)) as client:
        # 缺 severity。
        with pytest.raises(DrcheckError) as exc_info:
            client.create_ticket("B1", "CK-01", _ticket(severity=""))
        assert exc_info.value.code == "E_FIELD_MISSING"
        assert "severity" in str(exc_info.value)
        # 缺证据行（空数组）。
        with pytest.raises(DrcheckError) as exc_info:
            client.create_ticket("B1", "CK-01", _ticket(evidence_lines=[]))
        assert exc_info.value.code == "E_FIELD_MISSING"
        assert "evidence_lines" in str(exc_info.value)
    assert len(captured) == 0, "缺字段必须在客户端侧拒发，不得产生出站 POST"


def test_ticket_batch_mismatch_rejected(env):
    """工单内批次 / 核查项与调用参数不一致 → 拒发（防结论与工单错挂）。"""
    store, _ = env
    store.set_check_confirmed("B1", "CK-01", True, operator="zhang")
    with _client(env) as client:
        with pytest.raises(DrcheckError) as exc_info:
            client.create_ticket("B1", "CK-01", _ticket(check_item_id="CK-99"))
    assert exc_info.value.code == "E_FIELD_MISSING"


# ---------------------------------------------------------------------------
# 内容边界：无诊断 / 治疗建议字样
# ---------------------------------------------------------------------------


def test_content_boundary_rejects_forbidden_words(env):
    """工单文本含「诊断」「治疗建议」禁用词 → 拒发；正常工单文本无此类字样。"""
    store, _ = env
    store.set_check_confirmed("B1", "CK-01", True, operator="zhang")
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"ticket_id": "T-NEVER"})

    normal = _ticket()
    assert "诊断" not in normal.content_text()
    assert "治疗建议" not in normal.content_text()
    assert "诊断" not in normal.title and "治疗建议" not in normal.title

    with _client(env, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(DrcheckError) as exc_info:
            client.create_ticket("B1", "CK-01", _ticket(observed_value="疑似诊断异常"))
        assert exc_info.value.code == E_WRITEBACK_CONTENT_FORBIDDEN
        with pytest.raises(DrcheckError) as exc_info:
            client.create_ticket("B1", "CK-01", _ticket(evidence_lines=["治疗建议：复查"]))
        assert exc_info.value.code == E_WRITEBACK_CONTENT_FORBIDDEN
    assert len(captured) == 0


# ---------------------------------------------------------------------------
# 重复提交零新增工单 + pending 探活分支
# ---------------------------------------------------------------------------


def test_duplicate_submit_zero_new_tickets(env):
    """提交成功 → 回执登记；同批次重复提交命中回执，零新增工单。"""
    store, _ = env
    store.set_check_confirmed("B1", "CK-01", True, operator="zhang")
    tickets: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        tickets.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"ticket_id": f"T-{len(tickets):04d}"})

    with _client(env, transport=httpx.MockTransport(handler)) as client:
        first = client.create_ticket("B1", "CK-01", _ticket())
        second = client.create_ticket("B1", "CK-01", _ticket())
    assert first.status == WRITEBACK_SUCCESS and first.ticket_id == "T-0001"
    assert second.status == WRITEBACK_DUPLICATE and second.ticket_id == "T-0001"
    assert len(tickets) == 1, "重复提交不得产生第二张工单"
    assert len(store.list_receipts("B1")) == 1


def test_pending_resubmit_probe_branches(env):
    """pending 重投：无探活回调 → need_probe（零外发）；探到在途 → 补登记不重发。"""
    store, registry = env
    store.set_check_confirmed("B1", "CK-01", True, operator="zhang")
    ticket = _ticket()
    # 仅占位 pending（不经客户端外发）。
    registry.submit("B1", "CK-01", ticket.to_body())
    assert registry.record_of("B1", "CK-01").status == IDEMPOTENCY_PENDING

    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"ticket_id": "T-NEVER"})

    with _client(env, transport=httpx.MockTransport(handler)) as client:
        # 无探活回调：不得盲目二次 POST。
        outcome = client.create_ticket("B1", "CK-01", ticket, probe=None)
        assert outcome.status == WRITEBACK_NEED_PROBE
        assert len(captured) == 0
        # 探活发现在途工单已送达：补登记回执转 done，不重发。
        resolved = client.create_ticket(
            "B1", "CK-01", ticket, probe=lambda k: ProbeReceipt(ticket_id="T-INFLIGHT")
        )
        assert resolved.status == WRITEBACK_RESOLVED_IN_FLIGHT
        assert resolved.ticket_id == "T-INFLIGHT"
        assert len(captured) == 0
    assert registry.record_of("B1", "CK-01").status == IDEMPOTENCY_DONE
    assert store.find_receipt_by_check("B1", "CK-01").ticket_id == "T-INFLIGHT"


# ---------------------------------------------------------------------------
# 401：报配置错误并列出变量名，不重试
# ---------------------------------------------------------------------------


def test_401_reports_config_error_listing_env_names(env):
    """401 鉴权失败 → E_PERMISSION_MISSING + 列出 ITSM_BASE_URL / ITSM_API_TOKEN，不重试。"""
    store, _ = env
    store.set_check_confirmed("B1", "CK-01", True, operator="zhang")
    calls: list[httpx.Request] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(401, json={"detail": "unauthorized"})

    with _client(
        env, transport=httpx.MockTransport(handler),
        policy=RetryPolicy(backoff_base_s=0.5, sleeper=sleeps.append),
    ) as client:
        with pytest.raises(DrcheckError) as exc_info:
            client.create_ticket("B1", "CK-01", _ticket())
    assert exc_info.value.code == "E_PERMISSION_MISSING"
    text = f"{exc_info.value} {exc_info.value.detail}"
    assert ENV_BASE_URL in text
    assert ENV_API_TOKEN in text
    assert len(calls) == 1, "401 属 4xx 配置错误，不得重试"
    assert sleeps == [], "不重试即不退避"


# ---------------------------------------------------------------------------
# 写回动作落步骤账（凭据不入账）
# ---------------------------------------------------------------------------


def test_writeback_step_landed_in_ledger_and_store(env):
    """写回动作落步骤账：内存 LedgerStep 与库内 step_ledger 行均有写回留痕。"""
    store, _ = env
    store.set_check_confirmed("B1", "CK-01", True, operator="zhang")
    ledger = StepLedger(batch_no="B1")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ticket_id": "T-0009"})

    with _client(env, transport=httpx.MockTransport(handler), ledger=ledger,
                 operator="zhang") as client:
        client.create_ticket("B1", "CK-01", _ticket())

    steps = ledger.steps_for("CK-01")
    assert steps and steps[-1].sql_text.startswith("<ITSM写回>")
    assert steps[-1].first_row["ticket_id"] == "T-0009"
    assert TOKEN not in ledger.to_jsonl_text(), "凭据不得入步骤账"
    db_steps = store.list_steps("B1", "CK-01")
    assert db_steps and db_steps[-1].sql_text.startswith("<ITSM写回>")