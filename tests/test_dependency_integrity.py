"""依赖一致性与持久化修复的回归测试。

覆盖：
- P1-2 创建入口对缺失依赖 / 读盘异常 fail-closed
- P1-4 recall/reset 与 get_context 不会提前放行依赖未满足的任务
- P2-2 非法 dependency_type 不再绕过 ready 过滤
- P1-5 跨进程读-改-写有文件锁，不丢任务、不分配重复 ID
- P2-1 _save 失败必须如实上报，不能返回假成功
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from conftest import chdir_to  # noqa: E402

from lra.config import Config, SafeJson  # noqa: E402
from lra.task_manager import TaskManager  # noqa: E402

REPO_ROOT = str(Path(__file__).parent.parent)


@pytest.fixture
def project(tmp_path):
    with chdir_to(str(tmp_path)):
        Config.METADATA_DIR = ".long-run-agent"
        Config.ensure_dirs()
        SafeJson.write(
            Config.get_task_list_path(),
            {"project_name": "t", "created_at": "2024-01-01T00:00:00", "tasks": []},
        )
        yield tmp_path


def _make_task(tid, status="pending", dependencies=None, dependency_type="all"):
    return {
        "id": tid,
        "description": f"task {tid}",
        "template": "task",
        "priority": "P1",
        "status": status,
        "parent_id": None,
        "dependencies": dependencies or [],
        "dependency_type": dependency_type,
        "created_at": "2024-01-01T00:00:00",
        "updated_at": "2024-01-01T00:00:00",
    }


def _write_tasks(tasks):
    SafeJson.write(
        Config.get_task_list_path(),
        {"project_name": "t", "created_at": "2024-01-01T00:00:00", "tasks": tasks},
    )


def _create(tm, description, **kwargs):
    kwargs.setdefault("skip_system_check", True)
    ok, result = tm.create(description, **kwargs)
    assert ok, result
    return result


# ---------- P1-2：缺失依赖 / 读盘异常 fail-closed ----------


def test_create_rejects_missing_dependency(project):
    tm = TaskManager()
    ok, result = tm.create(
        "依赖不存在的任务",
        dependencies=["task_999"],
        skip_system_check=True,
    )
    assert not ok
    assert result["error"] == "dependency_not_found"
    assert result["missing"] == ["task_999"]
    # 不能留下半截任务
    assert tm.list_all() == []


def test_create_accepts_existing_dependency_but_blocks(project):
    tm = TaskManager()
    parent = _create(tm, "parent")
    child = _create(tm, "child", dependencies=[parent["id"]])
    assert child["status"] == "blocked"


def test_missing_dependency_is_not_satisfied(project):
    tm = TaskManager()
    parent = _create(tm, "parent")
    assert tm._check_dependencies_satisfied(["task_999"], "all") is False
    assert tm._check_dependencies_satisfied([parent["id"]], "all") is False


def test_dependency_read_error_is_not_satisfied(project, monkeypatch):
    tm = TaskManager()

    def boom():
        raise RuntimeError("task_list unreadable")

    monkeypatch.setattr(tm, "_load", boom)
    assert tm._check_dependencies_satisfied(["task_001"], "all") is False


# ---------- P1-4：recall / reset / get_context ----------


def test_recall_with_unmet_dependencies_returns_blocked(project):
    tm = TaskManager()
    parent = _create(tm, "parent")
    child = _create(tm, "child", dependencies=[parent["id"]])
    assert tm.skip_task(child["id"]) == (True, "skipped")

    ok, status = tm.recall_task(child["id"])
    assert ok and status == "blocked"
    assert tm.get(child["id"])["status"] == "blocked"

    ctx = tm.get_context()
    assert child["id"] not in [t["id"] for t in ctx["can_take"]]
    assert child["id"] in [t["id"] for t in ctx.get("blocked", [])]


def test_reset_with_unmet_dependencies_returns_blocked(project):
    _write_tasks(
        [
            _make_task("task_001", "pending"),
            _make_task("task_002", "in_progress", dependencies=["task_001"]),
        ]
    )
    tm = TaskManager()
    ok, status = tm.reset_task("task_002")
    assert ok and status == "blocked"
    assert tm.get("task_002")["status"] == "blocked"


def test_get_context_does_not_release_stale_pending_with_unmet_deps(project):
    """旧数据/手工写入可能留下 pending 但依赖未满足的记录，也不能放行。"""
    _write_tasks(
        [
            _make_task("task_001", "pending"),
            _make_task("task_002", "pending", dependencies=["task_001"]),
        ]
    )
    tm = TaskManager()

    ctx = tm.get_context()
    assert "task_002" not in [t["id"] for t in ctx["can_take"]]
    blocked = {t["id"]: t for t in ctx.get("blocked", [])}
    assert "task_002" in blocked
    assert blocked["task_002"]["blocked_by"][0]["id"] == "task_001"
    assert ctx.get("next") != "task_002"


def test_get_context_releases_task_after_dependency_completes(project):
    _write_tasks(
        [
            _make_task("task_001", "completed"),
            _make_task("task_002", "pending", dependencies=["task_001"]),
        ]
    )
    tm = TaskManager()

    ctx = tm.get_context()
    assert "task_002" in [t["id"] for t in ctx["can_take"]]


# ---------- P2-2：非法 dependency_type ----------


def test_create_rejects_invalid_dependency_type(project):
    tm = TaskManager()
    ok, result = tm.create(
        "非法依赖类型",
        dependency_type="whatever",
        skip_system_check=True,
    )
    assert not ok
    assert result["error"] == "invalid_dependency_type"
    assert result["dependency_type"] == "whatever"
    assert tm.list_all() == []


def test_add_dependency_rejects_invalid_dependency_type(project):
    _write_tasks(
        [
            _make_task("task_001", "pending", dependency_type="bogus"),
            _make_task("task_002", "pending"),
        ]
    )
    tm = TaskManager()
    ok, msg = tm.add_dependency("task_001", "task_002")
    assert not ok
    assert msg == "invalid_dependency_type:bogus"
    assert tm.get("task_001")["dependencies"] == []


def test_add_dependency_accepts_explicit_valid_type(project):
    tm = TaskManager()
    parent = _create(tm, "parent")
    child = _create(tm, "child")

    ok, msg = tm.add_dependency(child["id"], parent["id"], dependency_type="any")
    assert ok, msg
    assert tm.get(child["id"])["dependency_type"] == "any"


def test_invalid_dependency_type_does_not_bypass_ready(project):
    _write_tasks(
        [
            _make_task("task_001", "pending"),
            _make_task("task_002", "pending", dependencies=["task_001"], dependency_type="bogus"),
        ]
    )
    tm = TaskManager()

    assert "task_002" not in [t["id"] for t in tm.get_ready_tasks()]
    assert "task_002" in [t["id"] for t in tm.get_blocked_tasks()]


# ---------- P1-5：跨进程读-改-写不丢更新 ----------


def test_concurrent_create_from_multiple_processes_keeps_all_tasks(project):
    workers = 4
    per_worker = 3

    script = (
        "import sys\n"
        "from lra.task_manager import TaskManager\n"
        "idx = sys.argv[1]\n"
        "tm = TaskManager()\n"
        f"for i in range({per_worker}):\n"
        "    ok, result = tm.create(\n"
        "        f'worker-{idx}-task-{i}', template='doc-update', skip_system_check=True\n"
        "    )\n"
        "    if not ok:\n"
        "        print(result)\n"
        "        sys.exit(1)\n"
    )

    env = dict(os.environ)
    env["PYTHONPATH"] = REPO_ROOT + os.pathsep + env.get("PYTHONPATH", "")

    procs = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(idx)],
            cwd=str(project),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for idx in range(workers)
    ]
    for proc in procs:
        out, err = proc.communicate(timeout=60)
        assert proc.returncode == 0, f"worker failed: {out}\n{err}"

    data = SafeJson.read(Config.get_task_list_path())
    ids = [t["id"] for t in data["tasks"]]
    assert len(ids) == workers * per_worker
    assert len(ids) == len(set(ids)), f"并发创建产生了重复 ID: {ids}"


# ---------- P2-1：_save 失败不能假成功 ----------


def test_create_reports_save_failure(project, monkeypatch):
    tm = TaskManager()
    monkeypatch.setattr(tm, "_save", lambda data: False)

    ok, result = tm.create("会保存失败的任务", skip_system_check=True)
    assert not ok
    assert result["error"] == "save_failed"
    assert tm.list_all() == []


def test_update_status_reports_save_failure(project, monkeypatch):
    tm = TaskManager()
    task = _create(tm, "task")
    monkeypatch.setattr(tm, "_save", lambda data: False)

    ok, msg = tm.update_status(task["id"], "in_progress")
    assert not ok
    assert msg == "save_failed"
    # 磁盘状态未被改写
    assert tm.get(task["id"])["status"] == "pending"


def test_skip_cancel_report_save_failure(project, monkeypatch):
    tm = TaskManager()
    task = _create(tm, "task")
    monkeypatch.setattr(tm, "_save", lambda data: False)

    assert tm.skip_task(task["id"]) == (False, "save_failed")
    assert tm.cancel_task(task["id"]) == (False, "save_failed")
    assert tm.get(task["id"])["status"] == "pending"


def test_recall_reports_save_failure(project, monkeypatch):
    tm = TaskManager()
    task = _create(tm, "task")
    assert tm.skip_task(task["id"]) == (True, "skipped")
    monkeypatch.setattr(tm, "_save", lambda data: False)

    ok, msg = tm.recall_task(task["id"])
    assert not ok and msg == "save_failed"
    assert tm.get(task["id"])["status"] == "skipped"


def test_reset_reports_save_failure(project, monkeypatch):
    tm = TaskManager()
    task = _create(tm, "task")
    assert tm.update_status(task["id"], "in_progress") == (True, "in_progress")
    monkeypatch.setattr(tm, "_save", lambda data: False)

    ok, msg = tm.reset_task(task["id"])
    assert not ok and msg == "save_failed"
    assert tm.get(task["id"])["status"] == "in_progress"


def test_add_dependency_reports_save_failure(project, monkeypatch):
    tm = TaskManager()
    parent = _create(tm, "parent")
    child = _create(tm, "child")
    monkeypatch.setattr(tm, "_save", lambda data: False)

    ok, msg = tm.add_dependency(child["id"], parent["id"])
    assert not ok and msg == "save_failed"
    assert tm.get(child["id"])["dependencies"] == []


def test_completing_parent_with_failed_save_does_not_fake_success(project, monkeypatch):
    tm = TaskManager()
    parent = _create(tm, "parent")
    child = _create(tm, "child", dependencies=[parent["id"]])
    assert tm.update_status(parent["id"], "in_progress") == (True, "in_progress")

    monkeypatch.setattr(tm, "_save", lambda data: False)
    ok, msg = tm.update_status(parent["id"], "completed")

    assert not ok and msg == "save_failed"
    assert tm.get(parent["id"])["status"] == "in_progress"
    assert tm.get(child["id"])["status"] == "blocked"
