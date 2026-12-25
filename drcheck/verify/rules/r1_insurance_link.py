# -*- coding: utf-8 -*-
"""R1 三合取判定器（task 18 · 医保信息系统对接在切换后仍有效）。

依据：国家医疗保障局令第 2 号**第二十四条**——「保持信息系统技术接口标准与
医保信息系统有效对接，并按规定及时全面准确传送医保结算和审核所需的有关数据」。

装配语义与 verify/kernel.py 第 10 步（r1_conjunction）一致，不得另起同义说法：

    ① 对接通道可达 ∧ ② 回执报文校验通过 ∧ ③ 切换后首次结算清单传送成功

* 三者全真 = 达标；
* 任一子项不可取数（无凭据 / 无回执 / 未发生传送）→ **待补证据**，并写明缺
  哪一项，不得降级为部分达标；
* 存在不真项 → 不达标；
* 回执报文校验按接口监测平台的字段规范逐字段比对（错误码 / 报文号 / 时间戳 /
  数据条数）；**错误码非成功一律判失败而非未知**——口径与
  adapters/interface_monitor.py 的 ReceiptStatus（成功 | 失败 | 部分成功 | 未知）
  对齐。本模块不 import adapters（该目录由另一代理并行开发），而是以同名字段
  与同一状态词表自含 ReceiptEvidence，成功错误码集合与
  adapters/http_base.SUCCESS_ERROR_CODES 一致。
* 判定结果落步骤账：三路子项各记一次取数动作与耗时（满足 R4 步骤账完整性）。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime

from ...exec.step_ledger import StepLedger
from ..evidence import EntityRef
from ..verdict import VERDICT_FAIL, VERDICT_MISSING, VERDICT_PASS

R1_BASIS = "国家医疗保障局令第 2 号第二十四条（医保系统有效对接）"

# 三合取子项键 → 展示标签（与 kernel 第 10 步 conjunct_labels 一致）
SUB_CHANNEL = "channel_reachable"
SUB_RECEIPT = "receipt_valid"
SUB_SETTLE = "settle_sent"
SUBITEM_LABELS: dict[str, str] = {
    SUB_CHANNEL: "①对接通道可达",
    SUB_RECEIPT: "②回执报文校验通过",
    SUB_SETTLE: "③切换后首次结算清单传送成功",
}

# 子项三态：真 / 假 / 不可取数（None 语义的显式化）
STATE_TRUE = "真"
STATE_FALSE = "假"
STATE_UNAVAILABLE = "不可取数"

# 回执成功错误码：与 adapters/http_base.SUCCESS_ERROR_CODES 口径一致
RECEIPT_SUCCESS_ERROR_CODES = frozenset({"0", "SUCCESS", "success", "Ok", "OK"})

# 接口监测平台回执字段规范中必须逐字段比对的四项
RECEIPT_SPEC_FIELDS: tuple[str, ...] = ("error_code", "message_no", "timestamp", "row_count")

# 回执状态词表：与 adapters/interface_monitor.ReceiptStatus.status 一致
RECEIPT_STATUS_SUCCESS = "成功"
RECEIPT_STATUS_FAIL = "失败"
RECEIPT_STATUS_PARTIAL = "部分成功"
RECEIPT_STATUS_UNKNOWN = "未知"

# 步骤账中 R1 取数步骤的 sql_text 前缀
R1_LEDGER_PREFIX = "<R1取数>"


@dataclass
class ChannelEvidence:
    """① 对接通道可达性探针结果。reachable=None 即不可取数（无凭据 / 未探针）。"""

    reachable: bool | None
    probe_target: str = ""
    detail: str = ""


@dataclass
class ReceiptEvidence:
    """② 回执报文读取结果（字段与状态词表对齐 adapters.interface_monitor.ReceiptStatus）。"""

    error_code: str
    message_no: str
    timestamp: str
    row_count: int
    status: str
    missing_parts: list[str] = field(default_factory=list)
    front_machine: str = ""


@dataclass
class SettleEvidence:
    """③ 切换后首次结算清单传送结果。sent=None 即未发生传送 / 无传送记录。"""

    sent: bool | None
    rows: int | None = None
    detail: str = ""


@dataclass
class SubItemStatus:
    """一个子项的判定状态：三态 + 说明。"""

    key: str
    label: str
    state: str
    detail: str = ""


@dataclass
class R1Result:
    """R1 判定输出：结论 + 三项分项状态 + 缺失项清单 + 依据出处。"""

    check_item_id: str
    verdict: str
    sub_items: list[SubItemStatus]
    missing_items: list[str]
    observed_value: str
    detail: str
    basis: str
    evidence_lines: list[str]
    measured_at: str
    error_code: str | None = None

    def sub_state(self, key: str) -> str:
        for item in self.sub_items:
            if item.key == key:
                return item.state
        return STATE_UNAVAILABLE


def _judge_channel(channel: ChannelEvidence | None) -> SubItemStatus:
    label = SUBITEM_LABELS[SUB_CHANNEL]
    if channel is None or channel.reachable is None:
        return SubItemStatus(SUB_CHANNEL, label, STATE_UNAVAILABLE, "无凭据或未执行探针，通道可达性不可取数")
    if channel.reachable:
        return SubItemStatus(SUB_CHANNEL, label, STATE_TRUE, channel.detail or f"探针目标 {channel.probe_target or '未记'} 可达")
    return SubItemStatus(SUB_CHANNEL, label, STATE_FALSE, channel.detail or "探针不可达")


def _compare_receipt_fields(receipt: ReceiptEvidence, spec: dict) -> list[str]:
    """按接口监测平台字段规范逐字段比对，返回不一致字段清单。"""
    observed = {
        "error_code": str(receipt.error_code),
        "message_no": str(receipt.message_no),
        "timestamp": str(receipt.timestamp),
        "row_count": int(receipt.row_count),
    }
    mismatches: list[str] = []
    for name in RECEIPT_SPEC_FIELDS:
        if name not in spec:
            continue  # 规范未给出的字段不比对、不猜
        expected = spec[name]
        actual = observed[name]
        if isinstance(expected, (int, float)) and not isinstance(expected, bool):
            same = float(actual) == float(expected)
        else:
            same = str(expected) == str(actual)
        if not same:
            mismatches.append(f"{name}：实测 {actual!r} ≠ 规范 {expected!r}")
    return mismatches


def _judge_receipt(receipt: ReceiptEvidence | None, spec: dict | None) -> SubItemStatus:
    label = SUBITEM_LABELS[SUB_RECEIPT]
    if receipt is None:
        return SubItemStatus(SUB_RECEIPT, label, STATE_UNAVAILABLE, "无回执（监测平台未取到回执记录），不可取数")
    if receipt.status == RECEIPT_STATUS_UNKNOWN:
        # 「未知」仅在监测平台无记录时出现 → 属不可取数，不是失败也不是成功
        return SubItemStatus(SUB_RECEIPT, label, STATE_UNAVAILABLE, "监测平台无该前置机回执记录，未知不判成败")
    if receipt.status == RECEIPT_STATUS_FAIL or receipt.error_code not in RECEIPT_SUCCESS_ERROR_CODES:
        # 错误码非成功一律判失败而非未知（与 interface_monitor 口径一致）
        return SubItemStatus(
            SUB_RECEIPT, label, STATE_FALSE,
            f"回执错误码 {receipt.error_code or '（空）'} 非成功，判失败（{receipt.status}）",
        )
    if receipt.status == RECEIPT_STATUS_PARTIAL:
        return SubItemStatus(
            SUB_RECEIPT, label, STATE_FALSE,
            f"回执部分成功，缺报文部分：{'、'.join(receipt.missing_parts) or '未记'}，不得当作完整成功",
        )
    mismatches = _compare_receipt_fields(receipt, spec or {})
    if mismatches:
        return SubItemStatus(
            SUB_RECEIPT, label, STATE_FALSE,
            "回执字段与接口监测平台规范比对不一致：" + "；".join(mismatches),
        )
    return SubItemStatus(
        SUB_RECEIPT, label, STATE_TRUE,
        f"回执错误码 {receipt.error_code} 成功，字段规范逐项比对一致（报文 {receipt.message_no}）",
    )


def _judge_settle(settle: SettleEvidence | None) -> SubItemStatus:
    label = SUBITEM_LABELS[SUB_SETTLE]
    if settle is None or settle.sent is None:
        return SubItemStatus(SUB_SETTLE, label, STATE_UNAVAILABLE, "切换后未发生结算清单传送或无传送记录，不可取数")
    if settle.sent:
        rows_text = f"，传送 {settle.rows} 条" if settle.rows is not None else ""
        return SubItemStatus(SUB_SETTLE, label, STATE_TRUE, settle.detail or f"首次结算清单传送成功{rows_text}")
    return SubItemStatus(SUB_SETTLE, label, STATE_FALSE, settle.detail or "切换后首次结算清单传送失败")


def _record_sub_step(
    ledger: StepLedger,
    check_item_id: str,
    sub: SubItemStatus,
    entity_ref: EntityRef,
    operator: str,
    elapsed_ms: float,
    recorded_at: str,
) -> None:
    """三路子项各记一次取数动作与耗时（R4 步骤账完整性要求）。"""
    ledger.record(
        check_item_id=check_item_id,
        sql_text=f"{R1_LEDGER_PREFIX} {sub.label}",
        params={"state": sub.state, "sub_key": sub.key},
        first_row={"state": sub.state, "detail": sub.detail},
        elapsed_ms=elapsed_ms,
        operator=operator,
        evidence_lines=[entity_ref.evidence(0)],
        recorded_at=recorded_at,
    )


def judge_r1(
    *,
    check_item_id: str,
    entity_ref: EntityRef,
    channel: ChannelEvidence | None = None,
    receipt: ReceiptEvidence | None = None,
    receipt_spec: dict | None = None,
    settle: SettleEvidence | None = None,
    ledger: StepLedger | None = None,
    operator: str = "",
    measured_at: str | None = None,
) -> R1Result:
    """R1 三合取判定：输入三路证据，输出结论 + 分项状态 + 缺失项清单。"""
    stamp = measured_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    judges = (
        (SUB_CHANNEL, lambda: _judge_channel(channel)),
        (SUB_RECEIPT, lambda: _judge_receipt(receipt, receipt_spec)),
        (SUB_SETTLE, lambda: _judge_settle(settle)),
    )
    sub_items: list[SubItemStatus] = []
    for key, run in judges:
        started = time.perf_counter()
        sub = run()
        elapsed_ms = max(0.0, (time.perf_counter() - started) * 1000.0)
        sub_items.append(sub)
        if ledger is not None:
            _record_sub_step(ledger, check_item_id, sub, entity_ref, operator, elapsed_ms, stamp)

    missing = [sub.label for sub in sub_items if sub.state == STATE_UNAVAILABLE]
    observed = " ∧ ".join(f"{sub.label}={sub.state}" for sub in sub_items)
    evidence = [entity_ref.evidence(0)]

    if missing:
        # 任一子项不可取数 → 待补证据，写明缺哪一项，不得降级为部分达标
        missing_detail = "；".join(f"{sub.label}：{sub.detail}" for sub in sub_items if sub.state == STATE_UNAVAILABLE)
        return R1Result(
            check_item_id=check_item_id,
            verdict=VERDICT_MISSING,
            sub_items=sub_items,
            missing_items=missing,
            observed_value=observed,
            detail=f"R1 三合取存在不可取数项（{'、'.join(missing)}），证据不全不判达标；{missing_detail}",
            basis=R1_BASIS,
            evidence_lines=evidence,
            measured_at=stamp,
        )
    if all(sub.state == STATE_TRUE for sub in sub_items):
        return R1Result(
            check_item_id=check_item_id,
            verdict=VERDICT_PASS,
            sub_items=sub_items,
            missing_items=[],
            observed_value=observed,
            detail=f"R1 三合取全真：{observed}（{R1_BASIS}）",
            basis=R1_BASIS,
            evidence_lines=evidence,
            measured_at=stamp,
        )
    false_items = [sub.label for sub in sub_items if sub.state == STATE_FALSE]
    false_detail = "；".join(f"{sub.label}：{sub.detail}" for sub in sub_items if sub.state == STATE_FALSE)
    return R1Result(
        check_item_id=check_item_id,
        verdict=VERDICT_FAIL,
        sub_items=sub_items,
        missing_items=[],
        observed_value=observed,
        detail=f"R1 三合取存在不真项（{'、'.join(false_items)}）：{false_detail}",
        basis=R1_BASIS,
        evidence_lines=evidence,
        measured_at=stamp,
    )