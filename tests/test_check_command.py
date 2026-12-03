"""lra check 质量门控（issue #5 问题3）。

lra.md 的「Constitution 质量门控」章节写着 `lra check <id>`，但 CLI 里没有这个子命令，
Ralph Loop 第 7 步直接卡住。

这里守住两件事：
- 门控没过时退出码非 0（agent 靠退出码判断能不能标 completed）
- 判定口径与 `lra set <id> completed` 实际强制的完全一致（不能各说各话）
"""

import json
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
            {"project_name": "check-test", "created_at": "2024-01-01T00:00:00", "tasks": []},
        )
        yield tmp_path


def run_cli(*args):
    """跑当前源码的 CLI（不依赖 PATH 上的 lra）"""
    result = subprocess.run(
        [sys.executable, "-m", "lra", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return result.returncode, result.stdout, result.stderr


def enable_enforcement(project):
    """打开 Constitution 强制执行——默认是 disabled，此时 set completed 不拦"""
    SafeJson.write(
        Config.get_config_path(),
        {"project_name": "check-test", "default_template": "task",
         "constitution": {"enforcement": "enabled"}},
    )


def make_task(description, variables=None):
    tm = TaskManager()
    ok, task = tm.create(description=description, skip_system_check=True, variables=variables)
    assert ok, task
    return task


def test_check_fails_with_nonzero_exit_when_gate_fails(project):
    """门控没过 → 退出码非 0，并说清是哪一项、为什么"""
    enable_enforcement(project)
    task = make_task("交付物缺失的任务", variables={"deliverables": ["out/missing.md"]})

    rc, out, err = run_cli("check", task["id"])

    assert rc != 0, f"门控没过应该失败退出: out={out!r} err={err!r}"
    assert "deliverables_exist" in out
    assert "out/missing.md" in out
    assert "未通过" in out


def test_check_passes_when_gate_passes(project):
    """门控过了 → 退出码 0"""
    enable_enforcement(project)
    task = make_task("交付物齐全的任务", variables={"deliverables": ["out/present.md"]})
    (project / "out").mkdir(exist_ok=True)
    (project / "out" / "present.md").write_text("交付内容", encoding="utf-8")

    rc, out, err = run_cli("check", task["id"])

    assert rc == 0, f"门控通过应该成功退出: out={out!r} err={err!r}"
    assert "通过" in out


def test_check_verdict_matches_set_completed(project):
    """口径一致：check 的结论必须和 set completed 拦不拦得住对得上。

    这条是本命令的核心契约——agent 用 check 的退出码决定要不要标 completed，
    两边判定不一致，agent 就会来回横跳。
    """
    enable_enforcement(project)

    missing = make_task("交付物缺失的任务", variables={"deliverables": ["out/missing.md"]})
    present = make_task("交付物齐全的任务", variables={"deliverables": ["out/present.md"]})
    (project / "out").mkdir(exist_ok=True)
    (project / "out" / "present.md").write_text("交付内容", encoding="utf-8")

    # 交付物缺失：check 失败，set completed 也被拦
    rc, _, _ = run_cli("check", missing["id"])
    assert rc != 0
    run_cli("set", missing["id"], "in_progress")
    rc, _, _ = run_cli("set", missing["id"], "completed")
    assert rc != 0, "门控没过时 set completed 不该放行"

    # 交付物齐全：check 通过，set completed 也放行
    rc, _, _ = run_cli("check", present["id"])
    assert rc == 0
    run_cli("set", present["id"], "in_progress")
    rc, _, _ = run_cli("set", present["id"], "completed")
    assert rc == 0, "门控通过时 set completed 不该被拦"


def test_check_is_advisory_when_enforcement_disabled(project):
    """enforcement 关闭时 set completed 不拦，check 也不该判失败"""
    task = make_task("交付物缺失的任务", variables={"deliverables": ["out/missing.md"]})

    rc, out, err = run_cli("check", task["id"])

    assert rc == 0, f"enforcement 关闭时不该失败退出: out={out!r} err={err!r}"
    assert "强制执行未开启" in out

    run_cli("set", task["id"], "in_progress")
    rc, _, _ = run_cli("set", task["id"], "completed")
    assert rc == 0, "enforcement 关闭时 set completed 应该放行"


def test_check_unknown_task_exits_nonzero(project):
    rc, out, err = run_cli("check", "task_999")

    assert rc != 0
    assert "不存在" in (out + err)


def test_check_json_output_contains_gate_details(project):
    """JSON 模式要给出门控明细，agent 才能自己判断"""
    enable_enforcement(project)
    task = make_task("交付物缺失的任务", variables={"deliverables": ["out/missing.md"]})

    rc, out, err = run_cli("--json", "check", task["id"])

    assert rc != 0
    payload = json.loads(out)
    assert payload["task_id"] == task["id"]
    assert payload["passed"] is False
    assert payload["constitution"]["enforced"] is True
    assert payload["constitution"]["gates"]
    assert payload["constitution"]["gates"][0]["gate_name"] == "deliverables_exist"
