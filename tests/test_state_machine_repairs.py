import pytest
from conftest import chdir_to

from lra.config import Config, SafeJson
from lra.task_manager import TaskManager


def _make_task(task_id, status="pending", dependencies=None, dependency_type="all", quality=False):
    return {
        "id": task_id,
        "description": f"task {task_id}",
        "template": "task",
        "priority": "P1",
        "status": status,
        "parent_id": None,
        "dependencies": dependencies or [],
        "dependency_type": dependency_type,
        "created_at": "2024-01-01T00:00:00",
        "updated_at": "2024-01-01T00:00:00",
        "ralph": {
            "iteration": 1,
            "max_iterations": 7,
            "quality_checks": {
                "tests_passed": quality,
                "lint_passed": quality,
                "acceptance_met": quality,
            },
            "issues": [],
            "optimization_history": [],
        },
    }


@pytest.fixture
def tm(tmp_path):
    with chdir_to(tmp_path):
        Config.METADATA_DIR = ".long-run-agent"
        Config.ensure_dirs()
        SafeJson.write(
            Config.get_task_list_path(),
            {"project_name": "test", "created_at": "2024-01-01T00:00:00", "tasks": []},
        )
        yield TaskManager()


def _write_tasks(tm, tasks):
    data = tm._load()
    data["tasks"] = tasks
    assert tm._save(data)


def _ready_ids(tm):
    return {task["id"] for task in tm.get_ready_tasks()}


def test_completed_to_optimizing_does_not_use_empty_template_transition(tm):
    _write_tasks(tm, [_make_task("task_001", "completed")])

    assert tm.get_available_transitions("task_001") == ["optimizing"]
    assert tm.update_status("task_001", "optimizing") == (True, "optimizing")
    assert tm.get("task_001")["status"] == "optimizing"


def test_completed_to_optimizing_respects_quality_gate_and_matches_available(tm):
    _write_tasks(tm, [_make_task("task_001", "completed", quality=True)])

    assert tm.get_available_transitions("task_001") == []
    ok, message = tm.update_status("task_001", "optimizing")
    assert not ok
    assert message == "invalid_transition:completed->optimizing"
    assert tm.get("task_001")["status"] == "completed"


@pytest.mark.parametrize("target", ["optimizing", "truly_completed"])
def test_force_completed_ralph_transition_skips_template_validation(tm, target):
    _write_tasks(tm, [_make_task("task_001", "completed", quality=True)])

    assert tm.update_status("task_001", target, force=True) == (True, target)
    assert tm.get("task_001")["status"] == target


def test_force_reopen_completed_reblocks_then_releases_dependents(tm):
    _write_tasks(
        tm,
        [
            _make_task("task_001", "completed"),
            _make_task("task_002", "pending", dependencies=["task_001"]),
        ],
    )
    assert "task_002" in _ready_ids(tm)

    ok, message = tm.update_status("task_001", "pending")
    assert not ok
    assert message == "invalid_transition:completed->pending"
    assert "task_002" in _ready_ids(tm)

    assert tm.update_status("task_001", "pending", force=True) == (True, "pending")
    assert tm.get("task_002")["status"] == "blocked"
    assert "task_002" not in _ready_ids(tm)

    assert tm.update_status("task_001", "in_progress") == (True, "in_progress")
    assert tm.update_status("task_001", "completed") == (True, "completed")
    assert tm.get("task_002")["status"] == "pending"
    assert "task_002" in _ready_ids(tm)


def test_force_reopen_keeps_any_dependency_ready_when_alternative_is_completed(tm):
    _write_tasks(
        tm,
        [
            _make_task("task_001", "completed"),
            _make_task("task_002", "completed"),
            _make_task(
                "task_003",
                "pending",
                dependencies=["task_001", "task_002"],
                dependency_type="any",
            ),
        ],
    )

    assert tm.update_status("task_001", "pending", force=True) == (True, "pending")
    assert tm.get("task_003")["status"] == "pending"
    assert "task_003" in _ready_ids(tm)


@pytest.mark.parametrize("operation", ["recall", "reset", "forced_reset"])
def test_completed_cannot_be_rewritten_by_recall_or_reset(tm, operation):
    _write_tasks(tm, [_make_task("task_001", "completed")])

    if operation == "recall":
        ok, message = tm.recall_task("task_001")
    else:
        ok, message = tm.reset_task("task_001", force=operation == "forced_reset")

    assert not ok
    assert message == "invalid_state:completed"
    assert tm.get("task_001")["status"] == "completed"
