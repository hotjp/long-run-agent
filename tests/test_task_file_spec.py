"""任务书规格渲染（issue #5 问题4）。

交付物 / 验收标准以前只落在 task_list.json 的 variables 里，
人读任务书、agent 读任务书都看不到规格。这里守住渲染口径：

- 内置模板：deliverables 渲染进"交付物"段，acceptance 渲染进"验证证据"的勾选项
- 自定义模板：模板没渲染规格时由 LRA 兜底补上，且不破坏模板自己的结构
"""

import sys
from pathlib import Path

import pytest
import yaml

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
            {"project_name": "spec-test", "created_at": "2024-01-01T00:00:00", "tasks": []},
        )
        yield tmp_path


def read_task_file(project, task_id):
    path = Path(Config.get_tasks_dir()) / f"{task_id}.md"
    return path.read_text(encoding="utf-8")


def write_template(project, name, template):
    path = Path(Config.get_templates_dir()) / f"{name}.yaml"
    path.write_text(
        yaml.dump(template, allow_unicode=True, default_flow_style=False), encoding="utf-8"
    )


def make_task(**kwargs):
    """建任务时跳过系统预检：测试只关心任务书渲染，不关心预检报告"""
    tm = TaskManager()
    ok, task = tm.create(skip_system_check=True, **kwargs)
    assert ok, task
    return task


def test_deliverables_are_rendered_into_task_file(project):
    task = make_task(
        description="带规格的任务",
        template="task",
        variables={"deliverables": ["docs/a.md", "src/b.py"]},
    )

    content = read_task_file(project, task["id"])

    assert "docs/a.md" in content
    assert "src/b.py" in content


def test_acceptance_becomes_checklist_in_evidence_section(project):
    task = make_task(
        description="带验收标准的任务",
        template="task",
        variables={"acceptance": ["测试通过", "文档齐全"]},
    )

    content = read_task_file(project, task["id"])

    evidence = content.split("## 验证证据", 1)[1]
    assert "- [ ] 测试通过" in evidence
    assert "- [ ] 文档齐全" in evidence


def test_custom_template_placeholder_is_replaced_by_deliverables(project):
    """自定义模板里的静态占位要被真实交付物顶掉（issue #5 的原始场景）"""
    write_template(
        project,
        "mine",
        {
            "name": "mine",
            "description": "自定义模板",
            "version": "1.0",
            "template_engine": "jinja2",
            "structure": (
                "# {{ id }}\n\n## 描述\n{{ description }}\n\n"
                "## 交付物\n<!-- 请列出交付物 -->\n\n"
                "## 验证证据（完成前必填）\n\n- [ ] **实现证明**: 简要说明如何实现\n"
            ),
            "states": ["pending", "in_progress", "completed"],
            "transitions": {
                "pending": ["in_progress"],
                "in_progress": ["completed"],
                "completed": [],
            },
        },
    )

    task = make_task(
        description="自定义模板任务",
        template="mine",
        variables={"deliverables": ["out/x.md"], "acceptance": ["能跑通"]},
    )

    content = read_task_file(project, task["id"])

    assert "out/x.md" in content
    assert "<!-- 请列出交付物 -->" not in content
    evidence = content.split("## 验证证据", 1)[1]
    assert "- [ ] 能跑通" in evidence
    # 模板自己的内容不能被吃掉
    assert "**实现证明**" in evidence


def test_custom_template_rendering_own_deliverables_is_not_duplicated(project):
    """模板自己渲染了 deliverables，就不再兜底补一遍"""
    write_template(
        project,
        "mine",
        {
            "name": "mine",
            "description": "自定义模板",
            "version": "1.0",
            "template_engine": "jinja2",
            "structure": (
                "# {{ id }}\n\n## 描述\n{{ description }}\n\n"
                "## 交付物\n{% for item in deliverables %}- {{ item }}\n{% endfor %}\n"
            ),
            "states": ["pending", "in_progress", "completed"],
            "transitions": {
                "pending": ["in_progress"],
                "in_progress": ["completed"],
                "completed": [],
            },
        },
    )

    task = make_task(
        description="自定义模板任务",
        template="mine",
        variables={"deliverables": ["out/x.md"]},
    )

    content = read_task_file(project, task["id"])

    assert content.count("out/x.md") == 1


def test_string_deliverable_is_not_split_into_characters(project):
    """deliverables 传字符串时不能被 Jinja 的 for 拆成一个个字符"""
    task = make_task(
        description="字符串交付物",
        template="task",
        variables={"deliverables": "src/single.py"},
    )

    content = read_task_file(project, task["id"])

    assert "- src/single.py" in content
    assert "- s\n" not in content


def test_task_without_spec_keeps_template_placeholder(project):
    """没有规格时保持模板原样，不渲染出空的怪东西"""
    task = make_task(description="没有规格的任务", template="task")

    content = read_task_file(project, task["id"])

    assert "<!-- 在此填写交付物文件路径 -->" in content
    assert "<!-- 在此填写验收标准，每行一个条件 -->" in content
