# -*- coding: utf-8 -*-
"""存储层测试（任务 id 11）。

锁住四条主路径：

* 关进程重开后批次与核查项结论仍在（子进程 + 重建实例双路径）；
* 并发开同一批次时第二个打开者报「批次被占用」且首批次数据未被覆盖
  （同进程双实例 + 真子进程跨实例双路径）；
* bundle 导出 → 新库导入 → 核查项与证据逐条一致；
* 迁移版本可查、模块导入不改表结构、死锁文件可被存活探测清理。
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from conftest_state import new_store, seed_batch
from drcheck.core.errors import DrcheckError
from drcheck.state.migrations import MIGRATIONS, SCHEMA_VERSION
from drcheck.state.store import Store

ROOT = Path(__file__).resolve().parent.parent

# 子进程脚本：写入批次（验证「关进程重开」跨真实进程边界）。
_CHILD_WRITE = """
import sys
sys.path.insert(0, sys.argv[1])
from drcheck.state.store import Store
s = Store(sys.argv[2])
s.create_batch("B-CHILD")
s.add_check_item("B-CHILD", "CK-C1", verdict="达标")
s.close()
print("WROTE")
"""

# 子进程脚本：尝试打开批次（验证第二个进程报「批次被占用」）。
_CHILD_OPEN = """
import sys
sys.path.insert(0, sys.argv[1])
from drcheck.core.errors import DrcheckError
from drcheck.state.store import Store
s = Store(sys.argv[2])
try:
    with s.batch_session(sys.argv[3], timeout=1.0):
        print("ACQUIRED")
except DrcheckError as e:
    print("OCCUPIED:" + e.code)
"""


def _run_child(script_body: str, tmp_path: Path, *args: str) -> subprocess.CompletedProcess:
    script = tmp_path / "_child.py"
    script.write_text(script_body, encoding="utf-8")
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    return subprocess.run(
        [sys.executable, str(script), str(ROOT), *args],
        capture_output=True, text=True, env=env, timeout=120,
    )


# ---------------------------------------------------------------------------
# 持久化：关进程重开仍在
# ---------------------------------------------------------------------------


def test_reopen_instance_keeps_batch_and_verdicts(tmp_path):
    """重建 Store 实例（模拟进程重启）后批次与结论仍在。"""
    db = tmp_path / "state.db"
    s1 = Store(db)
    seed_batch(s1, "B1", owner="zhang", verdicts={"CK-03": "待补证据"})
    s1.set_check_verdict("B1", "CK-01", "不达标")
    s1.close()

    s2 = Store(db)
    batch = s2.get_batch("B1")
    assert batch is not None
    assert batch.owner == "zhang"
    assert batch.status == "未导入"
    verdicts = {item.check_item_id: item.verdict for item in s2.list_check_items("B1")}
    assert verdicts == {"CK-01": "不达标", "CK-02": "达标", "CK-03": "待补证据", "CK-04": "达标"}
    detail = s2.get_check_detail("CK-03", "B1")
    assert detail.check_item.verdict == "待补证据"
    assert detail.manual_item is not None and detail.manual_item.item_no == "HM-03"
    s2.close()


def test_reopen_subprocess_persists(tmp_path):
    """子进程写入 → 父进程重开读取：跨真实进程边界状态仍在。"""
    db = tmp_path / "state.db"
    result = _run_child(_CHILD_WRITE, tmp_path, str(db))
    assert result.returncode == 0, result.stderr
    assert "WROTE" in result.stdout

    s = Store(db)
    assert s.get_batch("B-CHILD") is not None
    assert s.get_check_detail("CK-C1", "B-CHILD").check_item.verdict == "达标"
    s.close()


# ---------------------------------------------------------------------------
# 并发保护：批次被占用
# ---------------------------------------------------------------------------


def test_second_opener_reports_occupied_and_data_intact(tmp_path):
    """同库双实例：第一个持有批次锁时，第二个报 E_BATCH_OCCUPIED 且数据未被覆盖。"""
    s1 = new_store(tmp_path)
    seed_batch(s1, "B1")
    s1.acquire_batch("B1", timeout=1.0)

    s2 = Store(tmp_path / "state.db")
    with pytest.raises(DrcheckError) as excinfo:
        s2.acquire_batch("B1", timeout=0.3)
    assert excinfo.value.code == "E_BATCH_OCCUPIED"
    assert "B1" in str(excinfo.value)

    # 首批次数据未被覆盖：s2 只能读，读到的仍是 s1 写入的内容。
    assert [item.check_item_id for item in s2.list_check_items("B1")] == [
        "CK-01", "CK-02", "CK-03", "CK-04",
    ]

    # 释放后第二个打开者可以进入。
    s1.release_batch("B1")
    s2.acquire_batch("B1", timeout=0.3)
    s2.release_batch("B1")
    s1.close()
    s2.close()


def test_subprocess_opens_same_batch_reports_occupied(tmp_path):
    """真子进程跨实例：父进程持有批次锁时，子进程打开同一批次报「批次被占用」。"""
    db = tmp_path / "state.db"
    s1 = Store(db)
    seed_batch(s1, "B1")
    s1.acquire_batch("B1", timeout=1.0)

    result = _run_child(_CHILD_OPEN, tmp_path, str(db), "B1")
    assert result.returncode == 0, result.stderr
    assert "OCCUPIED:E_BATCH_OCCUPIED" in result.stdout

    # 首批次数据未被覆盖。
    assert len(s1.list_check_items("B1")) == 4
    s1.release_batch("B1")
    s1.close()

    # 锁释放后子进程可以正常打开。
    result2 = _run_child(_CHILD_OPEN, tmp_path, str(db), "B1")
    assert result2.returncode == 0, result2.stderr
    assert "ACQUIRED" in result2.stdout


def test_stale_lock_is_recovered(tmp_path):
    """崩溃遗留的锁文件（持有进程已死）能被存活探测清理，不永久卡死批次。"""
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    s = new_store(tmp_path)
    lock_path = s._lock_path("B1")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text(
        json.dumps({"pid": dead.pid, "host": "DEADHOST", "acquired_at": "2020-01-01 00:00:00"}),
        encoding="utf-8",
    )
    s.acquire_batch("B1", timeout=1.0)  # 应清掉死锁并成功持有
    s.release_batch("B1")
    s.close()


# ---------------------------------------------------------------------------
# bundle 导出 / 导入
# ---------------------------------------------------------------------------


def test_bundle_export_import_roundtrip(tmp_path):
    """批次导出为 bundle → 新库导入 → 核查项与证据逐条一致。"""
    s1 = new_store(tmp_path)
    seed_batch(s1, "B1")
    s1.set_check_confirmed("B1", "CK-02", True, operator="li")
    s1.add_receipt("B1", "CK-02", idempotency_key="k" * 64, ticket_id="T-77")
    s1.add_measurement(
        "B1", "CK-01", observed_value="2026-03-18 09:50:03",
        source="HIS.备.t1.biz_ts", tool_name="file", item_no="HM-01",
    )
    s1.add_evidence("B1", "CK-01", "HIS.备.t1.biz_ts@3", source_file="t1.csv", row_no=3)
    s1.add_step(
        "B1", "CK-01", seq=1, sql_text="SELECT max(biz_ts) FROM t1", params="{}",
        result_first_row="2026-03-18 09:50:03", latency_ms=5, operator="zhang",
        evidence_line="HIS.备.t1.biz_ts@3",
    )
    bundle = s1.export_batch("B1")
    assert bundle.exists() and bundle.stat().st_size > 0

    s2 = Store(tmp_path / "migrated" / "state.db")
    result = s2.import_bundle(bundle)
    assert result["batch_no"] == "B1"
    assert result["counts"]["check_items"] == 4
    assert result["counts"]["receipts"] == 1

    # 批次行一致。
    assert s2.get_batch("B1").status == s1.get_batch("B1").status
    # 手册条目逐条一致。
    assert [(m.item_no, m.item_text) for m in s2.list_manual_items("B1")] == [
        (m.item_no, m.item_text) for m in s1.list_manual_items("B1")
    ]
    # 核查项与结论逐条一致。
    assert {i.check_item_id: i.verdict for i in s2.list_check_items("B1")} == {
        i.check_item_id: i.verdict for i in s1.list_check_items("B1")
    }
    assert s2.get_check_item("B1", "CK-02").confirmed is True
    # 实测值 / 证据 / 步骤账 / 回执逐条一致。
    assert [(m.observed_value, m.source, m.tool_name) for m in s2.list_measurements("B1", "CK-01")] == [
        (m.observed_value, m.source, m.tool_name) for m in s1.list_measurements("B1", "CK-01")
    ]
    assert [e.evidence_line for e in s2.list_evidence("B1", "CK-01")] == [
        e.evidence_line for e in s1.list_evidence("B1", "CK-01")
    ]
    assert [(st.seq, st.sql_text, st.operator) for st in s2.list_steps("B1", "CK-01")] == [
        (st.seq, st.sql_text, st.operator) for st in s1.list_steps("B1", "CK-01")
    ]
    assert [(r.ticket_id, r.idempotency_key) for r in s2.list_receipts("B1")] == [
        (r.ticket_id, r.idempotency_key) for r in s1.list_receipts("B1")
    ]
    s1.close()
    s2.close()


def test_import_existing_batch_raises(tmp_path):
    """导入已存在批次的 bundle 报 E_BATCH_EXISTS，不覆盖。"""
    s1 = new_store(tmp_path)
    seed_batch(s1, "B1")
    bundle = s1.export_batch("B1")

    s2 = Store(tmp_path / "other.db")
    s2.import_bundle(bundle)
    with pytest.raises(DrcheckError) as excinfo:
        s2.import_bundle(bundle)
    assert excinfo.value.code == "E_BATCH_EXISTS"
    assert len(s2.list_check_items("B1")) == 4  # 原数据未被二次导入破坏
    s1.close()
    s2.close()


# ---------------------------------------------------------------------------
# 迁移版本
# ---------------------------------------------------------------------------


def test_schema_version_queryable(tmp_path):
    s = new_store(tmp_path)
    assert s.schema_version() == SCHEMA_VERSION
    assert SCHEMA_VERSION == len(MIGRATIONS)  # 版本号 1..N 与迁移项数一致
    s.close()


def test_old_db_upgraded_on_open(tmp_path):
    """只灌了 v1 的旧库，打开时被显式推进到最新版本（迁移不靠导入触发）。"""
    old_db = tmp_path / "old.db"
    conn = sqlite3.connect(old_db)
    conn.executescript(MIGRATIONS[0][1])
    conn.execute(f"PRAGMA user_version={MIGRATIONS[0][0]}")
    conn.commit()
    conn.close()

    s = Store(old_db)
    assert s.schema_version() == SCHEMA_VERSION
    tables = {
        row[0]
        for row in sqlite3.connect(old_db).execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    assert {"state_transitions", "batch_transitions", "entity_bindings", "idempotency_keys"} <= tables
    s.close()


def test_module_import_does_not_touch_schema(tmp_path):
    """导入 state 模块不创建库、不改表结构（显式迁移之外的零副作用）。"""
    env = {
        **os.environ,
        "DRCHECK_HOME": str(tmp_path),
        "PYTHONIOENCODING": "utf-8",
        "PYTHONPATH": str(ROOT),
    }
    result = subprocess.run(
        [sys.executable, "-c", "import drcheck.state.store, drcheck.state.migrations; print('IMPORTED')"],
        capture_output=True, text=True, env=env, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert "IMPORTED" in result.stdout
    assert not (tmp_path / "state.db").exists()


def test_default_path_resolution(monkeypatch, tmp_path):
    """默认路径 ~/.dr-check/state.db，DRCHECK_HOME 可覆盖；显式路径优先。"""
    monkeypatch.setenv("DRCHECK_HOME", str(tmp_path))
    assert Store._resolve_path(None) == tmp_path / "state.db"
    monkeypatch.delenv("DRCHECK_HOME", raising=False)
    assert Store._resolve_path(None) == Path.home() / ".dr-check" / "state.db"
    assert Store._resolve_path(tmp_path / "custom.db") == tmp_path / "custom.db"


# ---------------------------------------------------------------------------
# 聚合查询：按核查项 id 一次取全
# ---------------------------------------------------------------------------


def test_get_check_detail_fetches_everything_in_one_call(tmp_path):
    s = new_store(tmp_path)
    seed_batch(s, "B1")
    s.add_measurement("B1", "CK-01", observed_value="v", source="src", tool_name="tool")
    s.add_evidence("B1", "CK-01", "HIS.备.t1.biz_ts@2", source_file="t1.csv")
    s.add_step("B1", "CK-01", seq=1, sql_text="SELECT 1", operator="zhang")
    detail = s.get_check_detail("CK-01", "B1")
    assert detail.check_item.check_item_id == "CK-01"
    assert detail.manual_item.item_no == "HM-01"
    assert len(detail.measurements) == 1
    assert len(detail.evidence) == 1
    assert len(detail.steps) == 1
    s.close()


def test_get_check_detail_ambiguous_without_batch(tmp_path):
    """同一核查项编号落在多个批次且不指定 batch_no 时拒绝猜测。"""
    s = new_store(tmp_path)
    s.create_batch("BA")
    s.create_batch("BB")
    s.add_check_item("BA", "CK-X", verdict="达标")
    s.add_check_item("BB", "CK-X", verdict="不达标")
    with pytest.raises(DrcheckError) as excinfo:
        s.get_check_detail("CK-X")
    assert excinfo.value.code == "E_ENTITY_AMBIGUOUS"
    assert s.get_check_detail("CK-X", "BA").check_item.verdict == "达标"
    assert s.get_check_detail("CK-X", "BB").check_item.verdict == "不达标"
    s.close()