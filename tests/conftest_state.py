# -*- coding: utf-8 -*-
"""state 层测试的共享 helper。

刻意不叫 ``conftest.py``（那是全局 conftest，改它会波及界面用例）；
各 state 测试文件以 ``from conftest_state import ...`` 显式引入。
pytest 在 rootdir 无 ``__init__.py`` 时会把 ``tests/`` prepend 进 sys.path，
故本模块可直接被同目录测试导入。
"""

from __future__ import annotations

from drcheck.state.store import Store
from drcheck.verify.verdict import VERDICT_MISSING, VERDICT_PASS

# 演示批次的缺省结论分布（CK-02 留给挂起用例改判）。
DEMO_VERDICTS = {
    "CK-01": VERDICT_PASS,
    "CK-02": VERDICT_PASS,
    "CK-03": VERDICT_PASS,
    "CK-04": VERDICT_PASS,
}


def new_store(tmp_path) -> Store:
    """每个用例一个独立 Store：库与锁文件都落在 tmp_path 下，互不污染。"""
    return Store(tmp_path / "state.db")


def seed_batch(store: Store, batch_no: str = "B-DEMO", owner: str = "演练负责人", verdicts: dict | None = None) -> list[str]:
    """灌入演示批次：3 条手册条目 + 4 条核查项（带结论），返回核查项 id 列表。

    ``verdicts`` 可覆盖个别核查项的结论（如把 CK-03 设为「待补证据」造挂起）。
    """
    store.create_batch(batch_no, owner=owner)
    for i in range(1, 4):
        store.add_manual_item(batch_no, f"HM-{i:02d}", item_text=f"手册条目 {i}", row_no=i + 1)
    merged = dict(DEMO_VERDICTS)
    if verdicts:
        merged.update(verdicts)
    ids: list[str] = []
    for i in range(1, 5):
        cid = f"CK-{i:02d}"
        store.add_check_item(
            batch_no,
            cid,
            manual_item_no=f"HM-{min(i, 3):02d}",
            system_code="HIS",
            env="备",
            table_name=f"t{i}",
            biz_ts_column="biz_ts",
            metric="max_ts",
            threshold_value="5",
            row_no=i + 1,
            verdict=merged[cid],
        )
        ids.append(cid)
    return ids


__all__ = ["new_store", "seed_batch", "DEMO_VERDICTS", "VERDICT_MISSING", "VERDICT_PASS"]