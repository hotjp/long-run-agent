# merge/review-fixes 集成报告

## 集成范围

- 基线：`main`，`bc3e9ef56ad43a0661aae3495dbf2fe459f2ab4a`
- 集成分支：`merge/review-fixes`
- 第一父系：`fix/review-state`，`1f0932702b65968a150c9978aca903299470c634`
- 第二父系：`fix/review-deps`，`f97add39f6acdbd9e1a53ea4b595317035253367`
- 合并顺序：先 `fix/review-state`（fast-forward），再 `fix/review-deps`
- 唯一冲突文件：`lra/task_manager.py`
- 未 push，未修改 `main`

## 冲突点与解决方式

### 1. `update_status()`：返工重阻塞与单次持久化冲突

状态机分支新增：`completed` 被强制返工到模板初始状态时，调用 `_reblock_dependents()` 重新阻塞尚未开始的下游；依赖分支则将主状态和下游解锁改为同一快照、一次 `_save()`，并检查保存失败。

解决方式：两边都保留。

- 保留 `completed -> 初始状态` 时的 `_reblock_dependents()`，并使用 `elif` 保持返工与终态解锁互斥。
- `_reblock_dependents(task_id, data)` 与 `_unblock_dependents(task_id, data)` 都接收 `update_status()` 当前快照。
- 主状态与下游状态只调用一次 `_save(data)`；保存失败返回 `(False, "save_failed")`，不报告假成功。
- 终态解锁仍使用依赖分支的快照事务实现。

### 2. `_reblock_dependents()` / `_unblock_dependents()`：辅助函数定义冲突

状态机分支的 `_reblock_dependents()` 原先独立读盘、独立保存；依赖分支的 `_unblock_dependents()` 已改为支持调用方快照和跨进程可重入锁。

解决方式：让两个辅助函数采用一致的事务接口。

- 两者均使用 `@_write_transaction`，保证独立调用时也有读-改-写锁。
- 两者均接受可选 `data`；传入快照时只修改内存，由调用方统一保存，未传时独立加载并保存。
- `_reblock_dependents()` 在同一 `tasks` 快照上调用 `_check_dependencies_satisfied(..., tasks)`，避免读取另一份磁盘状态。
- 保留 `all`/`any` 语义：`any` 仍有其他已满足依赖时，下游不会因一个上游返工而被阻塞。
- 只重阻塞处于模板初始状态的下游，不改写已开始或已完成的下游。

## 两条不变量核对

- **依赖不满足就不能就绪**：保留缺失依赖、读盘异常、非法 `dependency_type` 的 fail-closed 行为；ready/context/blocked 使用统一依赖判断，recall/reset 在依赖未满足时回到 `blocked`。
- **终态不可被绕过**：保留状态机分支对 `recall_task()` 的终态保护，以及 `reset_task()` 在 `force=False/True` 下都拒绝终态复位的保护。

## 测试真实输出

### 定向回归

命令：

```bash
/home/hotjp/Work/long-run-agent/.venv/bin/python -m pytest -q tests/test_state_machine_repairs.py tests/test_dependency_integrity.py
```

输出：

```text
.............................                                            [100%]
29 passed in 1.04s
```

### 全量回归

工作目录：`/home/hotjp/Work/lra-integration`

命令：

```bash
/home/hotjp/Work/long-run-agent/.venv/bin/python -m pytest -q
```

原始输出：

```text
.................F...............................................FF..... [ 28%]
.......................................s................................ [ 57%]
........................................................................ [ 86%]
.................................                                        [100%]
=================================== FAILURES ===================================
_______________________ test_gate_evaluator_command_gate _______________________

    def test_gate_evaluator_command_gate():
        """测试命令门禁评估"""
        evaluator = GateEvaluator()

        # 命令必须在 GateEvaluator.ALLOWED_COMMANDS 白名单内（安全约束）
        gate_config = {"type": "command", "name": "test_cmd", "command": "pytest --version"}

        result = evaluator.evaluate_gate(gate_config, "test_task", {})
>       assert result.passed is True
E       AssertionError: assert False is True
E        +  where False = GateResult(passed=False, gate_name='test_cmd', message='命令执行失败', output='/bin/sh: line 1: pytest: command not found\n', exit_code=127, weight=1.0, required=True).passed

tests/test_constitution.py:157: AssertionError
_________ test_shadowed_env_create_reports_culprit_not_install_command _________

    def test_shadowed_env_create_reports_culprit_not_install_command():
        """被同名文件遮蔽时，create 必须点名那个文件，且不能让人去装包。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            proj = os.path.join(tmpdir, "proj")
            os.makedirs(proj)
            # 用一个会失败的同名文件遮蔽标准库 inspect（dataclasses/jinja2 都会 import 它）
            with open(os.path.join(proj, "inspect.py"), "w", encoding="utf-8") as f:
                f.write("raise ModuleNotFoundError(\"No module named 'bpy'\")\n")

            rc, _, _ = _run(["init", "--name", "t"], proj)
>           assert rc == 0
E           assert 1 == 0

tests/test_deps.py:320: AssertionError
_________________ test_shadowed_env_doctor_points_at_the_file _________________

    def test_shadowed_env_doctor_points_at_the_file():
        with tempfile.TemporaryDirectory() as tmpdir:
            proj = os.path.join(tmpdir, "proj")
            os.makedirs(proj)
            with open(os.path.join(proj, "inspect.py"), "w", encoding="utf-8") as f:
                f.write("raise ModuleNotFoundError(\"No module named 'bpy'\")\n")

            rc, out, _ = _run(["doctor", "--check", "runtime_dependencies"], proj)
>           assert rc == 0
E           assert 1 == 0

tests/test_deps.py:340: AssertionError
=============================== warnings summary ===============================
tests/test_issue2_integrity.py::TestCliOutputContract::test_anchor_survives_dependency_ids_in_output
  /home/hotjp/Work/lra-integration/lra/cli.py:1136: DeprecationWarning: Comma-separated --dependencies is deprecated. Use JSON array instead: --dependencies '["task_001", "task_002"]'
    deps = parse_dependencies(dependencies) or []

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
=========================== short test summary info ============================
FAILED tests/test_constitution.py::test_gate_evaluator_command_gate - Asserti...
FAILED tests/test_deps.py::test_shadowed_env_create_reports_culprit_not_install_command
FAILED tests/test_deps.py::test_shadowed_env_doctor_points_at_the_file - asse...
3 failed, 245 passed, 1 skipped, 1 warning in 21.59s
```

验收结论：失败项恰好是任务给定的 3 条基线失败，没有新增失败。

## 剩余风险

- 上述 3 条基线失败仍存在，本次未扩大范围修复：命令门禁环境找不到 `pytest`，以及两条 `shadowed_env` 用例返回码仍为 1。
- `REVIEW-FIXES.md` 中不属于这两个修复分支提交范围的其他审查建议，不应视为已在本次集成中全部解决。
- 全量测试仍有一条既有弃用警告：逗号分隔的 `--dependencies` 已弃用，建议调用方改用 JSON 数组。
