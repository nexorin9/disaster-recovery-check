# -*- coding: utf-8 -*-
"""M4 批次状态与幂等层。

本子包承载演练批次的持久化与闭环治理，分四块：

* :mod:`drcheck.state.store`          —— SQLite 存储（批次/条目/核查项/实测值/证据/步骤账/回执）+ 并发占用保护 + bundle 导出迁移；
* :mod:`drcheck.state.batch_state`    —— 批次状态机（五主态 + 「待补证据」挂起态）与归档前置；
* :mod:`drcheck.state.idempotency`    —— Idempotency-Key 两阶段登记与写回回执；
* :mod:`drcheck.state.entity_binding` —— 跨库实体四元组绑定与歧义拒绝。

设计底线：状态只落 SQLite（进程退出再开仍在）；凭据 / DSN 一律不落盘，
store 只存业务数据；所有非法情形都抛带错误码的 :class:`DrcheckError`。
"""

from __future__ import annotations