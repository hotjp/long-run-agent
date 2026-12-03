"""任务依赖的增删（issue #5 问题2）。

lra.md 的命令参考里写着 `lra deps add <child> <parent>`，但 CLI 里没有这个子命令。
这里守住三件事：

- 加依赖后子任务真的被挡住（父任务没完成就不能认领），父任务完成后自动放行
- 成环的依赖必须在写入前被拒
- 旧的只读形态 `lra deps <id>` / `lra deps <id> --dependents` 照旧能用
"""

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from conftest import chdir_to  # noqa: E402

from lra.config import Config, SafeJson  # noqa: E402
from lra.task_manager import TaskManager  # noqa: E402


@pytest.fixture
def project(tmp_path):
    """在 tmp_path 里造一个最小的 .long-run-agent 项目"""
    with chdir_to(str(tmp_path)):
        Config.ensure_dirs()
        SafeJson.write(
            Config.get_task_list_path(),
            {"project_name": "deps-test", "created_at": "2024-01-01T00:00:00", "tasks": []},
        )
        yield tmp_path


def run_cli(*args):
    """跑当前源码的 CLI。

    用 sys.executable -m lra 而不是 PATH 上的 lra：CI 里未必装了 lra，
    而且 PATH 上的可能是旧版本，测不到本次改动。
    """
    result = subprocess.run(
        [sys.executable, "-m", "lra", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return result.returncode, result.stdout, result.stderr


def make_task(description):
    tm = TaskManager()
    ok, task = tm.create(description=description, skip_system_check=True)
    assert ok, task
    return task


def test_add_dependency_blocks_child_until_parent_completes(project):
    """加依赖后子任务被挡住；父任务完成后子任务重新可认领"""
    parent = make_task("父任务")
    child = make_task("子任务")

    tm = TaskManager()
    ok, msg = tm.add_dependency(child["id"], parent["id"])
    assert ok, msg

    child_now = tm.get(child["id"])
    assert child_now["dependencies"] == [parent["id"]]
    assert child_now["status"] == "blocked"

    # 父任务没完成 → 子任务不在 ready 里
    ready_ids = [t["id"] for t in tm.get_ready_tasks()]
    assert child["id"] not in ready_ids

    # 父任务完成 → 子任务自动解锁，重新可认领
    tm.update_status(parent["id"], "in_progress")
    tm.update_status(parent["id"], "completed")

    assert tm.get(child["id"])["status"] != "blocked"
    ready_ids = [t["id"] for t in tm.get_ready_tasks()]
    assert child["id"] in ready_ids


def test_add_dependency_rejects_cycle(project):
    """成环的依赖必须被拒，且不能写进 task_list"""
    first = make_task("任务一")
    second = make_task("任务二")

    tm = TaskManager()
    ok, _ = tm.add_dependency(second["id"], first["id"])
    assert ok

    # 再加反向依赖就成环了
    ok, msg = tm.add_dependency(first["id"], second["id"])
    assert not ok
    assert msg.startswith("cycle_dependency:")

    # 被拒的依赖不能落盘
    assert tm.get(first["id"])["dependencies"] == []
    assert tm.get(second["id"])["dependencies"] == [first["id"]]


def test_add_dependency_rejects_self_dependency(project):
    task = make_task("任务")

    tm = TaskManager()
    ok, msg = tm.add_dependency(task["id"], task["id"])
    assert not ok
    assert msg == "self_dependency"


def test_remove_dependency_unblocks_child(project):
    """删掉依赖后，被挡住的任务重新可认领"""
    parent = make_task("父任务")
    child = make_task("子任务")

    tm = TaskManager()
    ok, _ = tm.add_dependency(child["id"], parent["id"])
    assert ok
    assert tm.get(child["id"])["status"] == "blocked"

    ok, msg = tm.remove_dependency(child["id"], parent["id"])
    assert ok, msg

    child_now = tm.get(child["id"])
    assert child_now["dependencies"] == []
    assert child_now["status"] != "blocked"
    ready_ids = [t["id"] for t in tm.get_ready_tasks()]
    assert child["id"] in ready_ids


def test_cli_deps_add_and_remove(project):
    """CLI 端到端：deps add / deps remove"""
    parent = make_task("父任务")
    child = make_task("子任务")

    rc, out, err = run_cli("deps", "add", child["id"], parent["id"])
    assert rc == 0, f"deps add 失败: rc={rc} out={out!r} err={err!r}"
    assert parent["id"] in out

    rc, out, err = run_cli("deps", child["id"])
    assert rc == 0, f"deps 查看失败: rc={rc} out={out!r} err={err!r}"
    assert parent["id"] in out

    rc, out, err = run_cli("deps", "remove", child["id"], parent["id"])
    assert rc == 0, f"deps remove 失败: rc={rc} out={out!r} err={err!r}"


def test_cli_deps_add_rejects_cycle_with_nonzero_exit(project):
    """成环时必须以非零退出码结束，否则 agent 会以为加成功了"""
    first = make_task("任务一")
    second = make_task("任务二")

    rc, _, _ = run_cli("deps", "add", second["id"], first["id"])
    assert rc == 0

    rc, out, err = run_cli("deps", "add", first["id"], second["id"])
    assert rc != 0, f"成环应该失败退出: out={out!r} err={err!r}"
    assert "循环依赖" in (out + err)


def test_cli_deps_view_and_dependents_still_work(project):
    """旧的只读形态不能被新子命令吃掉"""
    parent = make_task("父任务")
    child = make_task("子任务")

    tm = TaskManager()
    ok, _ = tm.add_dependency(child["id"], parent["id"])
    assert ok

    rc, out, err = run_cli("deps", child["id"])
    assert rc == 0, f"lra deps <id> 失效: rc={rc} out={out!r} err={err!r}"
    assert parent["id"] in out

    rc, out, err = run_cli("deps", parent["id"], "--dependents")
    assert rc == 0, f"lra deps <id> --dependents 失效: rc={rc} out={out!r} err={err!r}"
    assert child["id"] in out
