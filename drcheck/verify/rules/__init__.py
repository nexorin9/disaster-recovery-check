# -*- coding: utf-8 -*-
"""专用判定器包（task 18/19/20 · M3 判定与证据层深化）。

R1 三合取 / R3 双口径 / R4 步骤账完整性三个判定器在此装配。
装配语义与 verify/kernel.py、verify/verdict.py 完全一致（kernel 只读，不改）：

* 结论只有六类：达标 | 不达标 | 待补证据 | 不适用 | 阈值未配置 | 未核验；
* 任一子项不可取数 → 待补证据，不得降级为部分达标；
* 判定一律由确定性算子与规则装配，模型不参与下结论。
"""

from __future__ import annotations

from .r1_insurance_link import R1Result, judge_r1
from .r3_freshness import R3Result, judge_r3
from .r4_traceability import R4Result, check_step_completeness

__all__ = [
    "R1Result",
    "judge_r1",
    "R3Result",
    "judge_r3",
    "R4Result",
    "check_step_completeness",
]