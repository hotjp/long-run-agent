#!/usr/bin/env python3
"""
issue #5 的 CLI 表面修复（show 规格 / ready 子任务 / publish 语义 / 版本号）。

覆盖四条实测缺口：
1. lra show 输出任务规格（variables）—— JSON 加 key，文本加可读块
2. lra ready 列出可以认领的子任务（原来只列顶层任务）
3. lra publish 说清楚自己干了什么（不再只报 "released 0 children"）
4. lra --help 与 lra version 版本号一致（原来一个 5.4.0 一个 5.5.0）
"""

import json
import os
import re
import subprocess
import sys

import pytest

from lra.config import CURRENT_VERSION

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# show --json 一直有的 key（issue #5 实测记录），一个都不能少、不能改名
SHOW_JSON_KEYS = [
    "id",
    "status",
    "priority",
    "template",
    "desc",
    "output_req",
    "parent_id",
    "task_file",
    "created_at",
    "updated_at",
    "available_transitions",
    "ralph_state",
]


def _run(args, cwd):
    """在指定目录里跑 lra CLI。

    用 sys.executable -m lra 而不是 PATH 上的 lra：CI 里装的是发行包，
    本地是 editable 安装，两种情况下都要保证跑的是仓库里这份代码。
    """
    env = dict(os.environ)
    env["PYTHONPATH"] = REPO_ROOT + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [sys.executable, "-m", "lra"] + list(args),
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.returncode, proc.stdout, proc.stderr


def _json_out(args, cwd):
    rc, out, err = _run(list(args) + ["--json"], cwd)
    assert rc == 0, f"{args} failed: rc={rc} out={out!r} err={err!r}"
    return json.loads(out.strip().splitlines()[-1])


@pytest.fixture
def project(tmp_path):
    """一个初始化好的空项目。"""
    rc, out, err = _run(["init", "--name", "t"], tmp_path)
    assert rc == 0, f"init failed: rc={rc} out={out!r} err={err!r}"
    return tmp_path


def _create_task(cwd, desc="做一个登录页", variables=None):
    args = ["create", desc]
    if variables:
        args += ["--variables", json.dumps(variables, ensure_ascii=False)]
    rc, out, err = _run(args, cwd)
    assert rc == 0, f"create failed: rc={rc} out={out!r} err={err!r}"
    # create 的稳定输出锚点是末行 "Created: task_001"
    match = re.search(r"Created:\s*(task_[0-9]+)", out)
    assert match, f"create 输出里没找到任务 ID: {out!r}"
    return match.group(1)


def _split(cwd, task_id, n=2):
    plan = [
        {
            "desc": f"子任务{i}",
            "requirements": f"子任务{i}的需求",
            "acceptance": [f"子任务{i}验收通过"],
            "deliverables": [f"src/part{i}.py"],
        }
        for i in range(1, n + 1)
    ]
    rc, out, err = _run(["split", task_id, "--plan", json.dumps(plan, ensure_ascii=False)], cwd)
    assert rc == 0, f"split failed: rc={rc} out={out!r} err={err!r}"
    return [f"{task_id}_{i:02d}" for i in range(1, n + 1)]


# ---------- ① show 输出任务规格 ----------
def test_show_json_includes_variables(project):
    """规格写进了 tasks[].variables，show --json 必须能拿到。"""
    variables = {
        "requirements": "表单+校验",
        "acceptance": ["能登录", "能登出"],
        "deliverables": ["src/LoginForm.tsx"],
    }
    task_id = _create_task(project, variables=variables)

    data = _json_out(["show", task_id], project)

    assert data["variables"] == variables


def test_show_json_keeps_existing_keys(project):
    """加 variables 不能动老 key：agent 脚本按 key 取值。"""
    task_id = _create_task(project)

    data = _json_out(["show", task_id], project)

    for key in SHOW_JSON_KEYS:
        assert key in data, f"show --json 丢了 key: {key}"


def test_show_json_omits_variables_when_task_has_none(project):
    """没有规格就不加这个 key，不塞空对象。"""
    task_id = _create_task(project)

    data = _json_out(["show", task_id], project)

    assert "variables" not in data


def test_show_text_prints_task_spec(project):
    """文本模式也要看得见规格，否则 agent 只能拿到一句 desc。"""
    task_id = _create_task(
        project,
        variables={
            "requirements": "表单+校验",
            "acceptance": ["能登录"],
            "deliverables": ["src/LoginForm.tsx"],
        },
    )

    rc, out, err = _run(["show", task_id], project)

    assert rc == 0, err
    assert "任务规格" in out
    assert "requirements" in out and "表单+校验" in out
    assert "acceptance" in out and "能登录" in out
    assert "deliverables" in out and "src/LoginForm.tsx" in out


def test_show_text_of_split_child_prints_spec(project):
    """split 出来的子任务同样带规格，show 要能看到。"""
    task_id = _create_task(project)
    child_ids = _split(project, task_id)

    data = _json_out(["show", child_ids[0]], project)

    assert data["variables"]["requirements"] == "子任务1的需求"
    assert data["parent_id"] == task_id


# ---------- ② ready 列出子任务 ----------
def test_ready_includes_split_children(project):
    """split 出来的子任务才是真正该干的活，ready 必须列出来。"""
    task_id = _create_task(project)
    child_ids = _split(project, task_id)

    rc, out, err = _run(["ready"], project)
    assert rc == 0, err

    for child_id in child_ids:
        assert child_id in out, f"ready 里没有子任务 {child_id}"


def test_ready_json_includes_children(project):
    task_id = _create_task(project)
    child_ids = _split(project, task_id)

    data = _json_out(["ready"], project)

    ids = [t["id"] for t in data["tasks"]]
    assert task_id in ids
    for child_id in child_ids:
        assert child_id in ids
    assert data["count"] == len(data["tasks"])


def test_ready_hides_children_until_parent_publishes(project):
    """父任务被认领后，子任务被父锁住：先 publish 才该出现在 ready。"""
    task_id = _create_task(
        project,
        variables={
            "requirements": "整体需求",
            "acceptance": ["整体验收"],
            "deliverables": ["src/app.tsx"],
        },
    )
    child_ids = _split(project, task_id)

    rc, out, err = _run(["claim", task_id], project)
    assert rc == 0, err

    rc, out, err = _run(["ready"], project)
    assert rc == 0, err
    for child_id in child_ids:
        assert child_id not in out, "父任务没 publish，子任务还锁着，不该出现在 ready"

    rc, out, err = _run(["publish", task_id], project)
    assert rc == 0, err

    rc, out, err = _run(["ready"], project)
    assert rc == 0, err
    for child_id in child_ids:
        assert child_id in out, "publish 之后子任务应该出现在 ready"


def test_ready_respects_limit_with_children(project):
    """--limit 作用在合并后的列表上，不能把子任务挤没了。"""
    task_id = _create_task(project)
    _split(project, task_id)

    data = _json_out(["ready", "--limit", "1"], project)

    assert data["count"] == 1
    assert len(data["tasks"]) == 1


# ---------- ③ publish 的语义 ----------
def test_publish_reports_what_it_did(project):
    """publish 必须说清楚：放了什么、子任务现在能不能认领。"""
    task_id = _create_task(
        project,
        variables={
            "requirements": "整体需求",
            "acceptance": ["整体验收"],
            "deliverables": ["src/app.tsx"],
        },
    )
    child_ids = _split(project, task_id)
    rc, out, err = _run(["claim", task_id], project)
    assert rc == 0, err

    data = _json_out(["publish", task_id], project)

    assert data["ok"] is True
    assert data["task_id"] == task_id
    assert data["released"] == len(child_ids)
    assert data["newly_claimable"] == len(child_ids)
    assert [c["id"] for c in data["children"]] == child_ids
    for child in data["children"]:
        # publish 不改任务状态：pending 就是待认领
        assert child["status"] == "pending"
        assert child["claimable"] is True


def test_publish_makes_children_claimable(project):
    """publish 之后子任务真的能认领（原来只能看到一句 released N）。"""
    task_id = _create_task(
        project,
        variables={
            "requirements": "整体需求",
            "acceptance": ["整体验收"],
            "deliverables": ["src/app.tsx"],
        },
    )
    child_ids = _split(project, task_id)
    rc, out, err = _run(["claim", task_id], project)
    assert rc == 0, err

    # publish 之前：父任务锁着子任务，认领不了
    rc, out, err = _run(["claim", child_ids[0]], project)
    assert "parent_locked" in out or "cannot_claim" in out

    rc, out, err = _run(["publish", task_id], project)
    assert rc == 0, err

    rc, out, err = _run(["claim", child_ids[0]], project)
    assert rc == 0, f"publish 之后子任务应该能认领: out={out!r} err={err!r}"
    assert child_ids[0] in out


def test_publish_twice_says_already_published(project):
    """重复 publish 不能只报一个让人困惑的 0。"""
    task_id = _create_task(
        project,
        variables={
            "requirements": "整体需求",
            "acceptance": ["整体验收"],
            "deliverables": ["src/app.tsx"],
        },
    )
    child_ids = _split(project, task_id)
    rc, out, err = _run(["claim", task_id], project)
    assert rc == 0, err

    first = _json_out(["publish", task_id], project)
    second = _json_out(["publish", task_id], project)

    assert first["released"] == len(child_ids)
    assert second["released"] == 0
    assert second["newly_claimable"] == 0
    assert second["already_claimable"] == len(child_ids)
    assert "没有新的释放" in second["message"]
    assert f"{len(child_ids)} 个可认领" in second["message"]


def test_publish_without_claim_reports_error(project):
    """父任务没被认领就没有子任务锁可释放，别再报 ok。"""
    task_id = _create_task(project)
    _split(project, task_id)

    # 出错要以非 0 退出（agent 靠退出码判断 publish 有没有生效，不能只读文本）
    rc, out, err = _run(["publish", task_id, "--json"], project)
    data = json.loads(out.strip().splitlines()[-1])

    assert rc != 0, f"publish 失败时应非 0 退出: rc={rc} out={out!r}"
    assert data["ok"] is False
    assert data["error"] == "not_claimed"
    assert "lra claim" in data["hint"]


def test_publish_unknown_task_exits_non_zero(project):
    """任务不存在也要非 0 退出 —— 否则 agent 会以为发布成功了。"""
    rc, out, err = _run(["publish", "no_such_task"], project)

    assert rc != 0, f"publish 不存在的任务时应非 0 退出: rc={rc} out={out!r}"


def test_publish_success_exits_zero(project):
    """成功路径保持 exit 0。"""
    # 带 variables 建任务：任务书才填得满（没填的任务按设计不可认领）
    task_id = _create_task(
        project,
        variables={
            "requirements": "整体需求",
            "acceptance": ["整体验收"],
            "deliverables": ["src/app.tsx"],
        },
    )
    _split(project, task_id)
    rc, out, err = _run(["claim", task_id], project)
    assert rc == 0, err

    rc, out, err = _run(["publish", task_id], project)

    assert rc == 0, f"publish 成功时应 exit 0: rc={rc} out={out!r}"


def test_publish_without_children_says_so(project):
    """没有子任务就明说，不留一句糊涂的 ok。"""
    task_id = _create_task(
        project,
        variables={
            "requirements": "整体需求",
            "acceptance": ["整体验收"],
            "deliverables": ["src/app.tsx"],
        },
    )
    rc, out, err = _run(["claim", task_id], project)
    assert rc == 0, err

    data = _json_out(["publish", task_id], project)

    assert data["ok"] is True
    assert data["children"] == []
    assert "没有子任务" in data["message"]


def test_publish_help_documents_semantics(project):
    """语义必须写在 --help 里，别让人猜。"""
    rc, out, err = _run(["publish", "--help"], project)

    assert rc == 0, err
    assert "children_published" in out
    assert "LOCKED_BY_PARENT" in out
    assert "pending" in out


# ---------- ④ 版本号 ----------
def test_version_matches_help_banner(project):
    """lra --help 与 lra version 必须说同一个版本号。"""
    rc, help_out, err = _run(["--help"], project)
    assert rc == 0, err
    rc, version_out, err = _run(["version"], project)
    assert rc == 0, err

    banner = re.search(r"LRA v([0-9][0-9A-Za-z.+-]*)", help_out)
    assert banner, f"--help 里没找到版本号: {help_out[:200]!r}"
    reported = re.search(r"version:\s*([0-9][0-9A-Za-z.+-]*)", version_out)
    assert reported, f"lra version 输出里没找到版本号: {version_out!r}"

    assert banner.group(1) == reported.group(1)


def test_pyproject_version_is_the_single_source_of_truth():
    """回落用的常量必须与 pyproject.toml 一致，否则源码直跑时会撒谎。"""
    with open(os.path.join(REPO_ROOT, "pyproject.toml"), encoding="utf-8") as f:
        content = f.read()
    match = re.search(r'^version\s*=\s*"([^"]+)"', content, re.M)

    assert match, "pyproject.toml 里找不到 version"
    assert CURRENT_VERSION == match.group(1)


def test_claim_unfilled_task_exits_non_zero(project):
    """任务书没填满就认领不了 —— 退出码必须非 0，agent 才知道要去填任务书。

    历史行为是 exit 0：agent 看到"成功"的退出码就往下走，任务却永远认领不到。
    """
    task_id = _create_task(project)  # 不带 variables ⇒ 任务书是空的

    rc, out, err = _run(["claim", task_id], project)

    assert rc != 0, f"任务未填充时 claim 应非 0 退出: rc={rc} out={out!r}"
    assert "尚未填充" in out or "无法认领" in out
