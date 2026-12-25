# -*- coding: utf-8 -*-
"""M6 写回层：ITSM 工单客户端 / 失败恢复 / 结论报告导出。

本子包承载产品唯一的外发写入侧（spec §1 边界、§5 确认回写与幂等重试、§8 内容边界）：

* :mod:`drcheck.writeback.itsm_client`   —— ITSM 写回客户端（八字段契约 + 确认门禁 + 回执登记）；
* :mod:`drcheck.writeback.retry_policy`  —— 写回失败恢复（重试分类 / 指数退避 / 失败清单导出）；
* :mod:`drcheck.writeback.report_export` —— 《灾备切换演练结论》报告导出（xlsx / csv 六分节）。

设计底线：未人工确认的核查项一律不外发；凭据只从环境变量读且不入请求体 /
日志 / 异常 / 步骤账；失败一律显式（错误码 + 步骤账 + 失败清单），不静默改数据、
不推进批次状态；工单与报告只含实测值与证据，不含模型推断的定性结论，
不含任何临床诊断或治疗建议。
"""

from __future__ import annotations