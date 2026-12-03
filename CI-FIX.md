# PR #7 CI 修复报告

## 范围与基线

- 工作分支：`merge/review-fixes`
- 修复前 HEAD：`01787895025f1800f90a430099f8aa6b403ee305`
- main 基线：`bc3e9ef56ad43a0661aae3495dbf2fe459f2ab4a`
- 本机解释器：Python 3.14.8（`/home/hotjp/Work/long-run-agent/.venv/bin/python`）
- Ruff：0.17.6，与 PR #7 和 main 的 CI 日志一致
- main 通过 `git archive main` 导出到独立临时目录后运行；未切换分支，未操作主检出。

## 回归 1：遮蔽环境下 `lra init` 返回 1

### 根因

本次事务锁改动让 `TaskManager.init_project()` 在进入初始化逻辑前先经过 `_write_transaction`，并由 `_get_task_list_lock` 导入 `filelock`（修复前 `lra/task_manager.py:38-46`、`lra/task_manager.py:90-91`）。`filelock 4.3.2` 的导入链会加载标准库 `inspect`；项目目录中的恶意/损坏 `inspect.py` 因遮蔽标准库而抛出 `ModuleNotFoundError: No module named 'bpy'`，导致初始化在完成前退出。

本机 Python 3.14 还放大了同一类问题：

- `lra/cli.py`、`lra/task_manager.py` 和 `lra/__init__.py` 顶层加载 `TemplateManager`，其顶层 `logging` 导入会经过 `traceback -> _colorize -> dataclasses -> inspect`。
- Python 3.14 的 `argparse.HelpFormatter` 初始化也会加载 `_colorize -> dataclasses -> inspect`。

本机修复前的真实 traceback 末端为：

```text
File "/home/hotjp/Work/lra-integration/lra/task_manager.py", line 17, in <module>
  from lra.template_manager import TemplateManager
File "/home/hotjp/Work/lra-integration/lra/template_manager.py", line 7, in <module>
  import logging
...
File "/tmp/lra-shadow-init.F2QTRd/inspect.py", line 1, in <module>
  raise ModuleNotFoundError("No module named 'bpy'")
ModuleNotFoundError: No module named 'bpy'
init_rc=1
```

### 修法

- `lra/task_manager.py:50-80`：事务装饰器增加受限的锁导入失败回落；只有 `init_project` 和 `create` 开启（`lra/task_manager.py:103`、`lra/task_manager.py:132`）。正常环境仍使用 `filelock`，其他写事务在锁不可用时仍原样失败。`create` 继续进入模板依赖检查，从而保留既有的 Jinja2/遮蔽文件诊断，而不是在加锁阶段无提示退出。
- `lra/task_manager.py:90-95`、`lra/cli.py:148-153`：`TemplateManager` 改为属性首次使用时导入。
- `lra/__init__.py:14-20`：通过模块 `__getattr__` 延迟加载 `TemplateManager`，保持 `from lra import TemplateManager` 公共接口可用。
- `lra/template_manager.py:115-135`：`logging` 改为构造时导入；遮蔽环境下使用无操作日志回落，使既有 Jinja2 依赖探测能够报告真正的遮蔽文件。
- `lra/cli.py:32-50`：argparse 帮助格式化器仅在 `_colorize` 导入失败时使用无颜色主题；正常环境仍走标准实现。主解析器和显式指定 RawDescription formatter 的子命令均使用该回落。

### 验证

指定用例（最终代码）：

```text
$ /home/hotjp/Work/long-run-agent/.venv/bin/python -m pytest tests/test_deps.py::test_shadowed_env_create_reports_culprit_not_install_command -q
.                                                                        [100%]
1 passed in 0.31s
```

整个依赖测试文件：

```text
$ /home/hotjp/Work/long-run-agent/.venv/bin/python -m pytest tests/test_deps.py -q
........................                                                 [100%]
24 passed in 0.28s
```

## 回归 2：Ruff 显示 120 个错误

### 核查结论与根因

这不是本 PR 新增的 120 条 lint 错误。CI 的实际命令是 `ruff check lra/`，而 `.github/workflows/test.yml:35` 对该步骤设置了 `continue-on-error: true`，所以 main 即使发现相同错误，步骤和 job 仍显示绿色。

真实 CI 日志核对：

```text
# main，run 47032741184 / job 144001335965（ubuntu-latest, 3.11）
Found 120 errors.

# PR #7，run 47052055169 / job 144066164623（ubuntu-latest, 3.11）
Found 120 errors.
```

本地使用同一 Ruff 0.17.6 对 main 快照和修复后分支运行，结果同样没有新增：

```text
main CI-scoped diagnostics: 120
after CI-scoped diagnostics: 120
lra/__init__.py: main=0 after=0
lra/cli.py: main=33 after=33
lra/task_manager.py: main=24 after=24
lra/template_manager.py: main=7 after=7
```

按验收要求同时比较完整 `ruff check`：

```text
$ /home/hotjp/Work/long-run-agent/.venv/bin/python -m ruff check
# main: Found 286 errors.
# after: Found 286 errors.
```

### 修法与取舍

没有修改 Ruff 配置、没有增加全局 ignore，也没有把 120 条 main 历史债务误当成本次回归做无关清理。本次修改文件的错误数均不高于 main，满足“错误数不多于 main 基线”的验收条件。所谓 main lint 通过是 advisory 步骤的显示结果，不是零诊断。

## 全量回归对比

main 基线：

```text
$ /home/hotjp/Work/long-run-agent/.venv/bin/python -m pytest -q
FAILED tests/test_constitution.py::test_gate_evaluator_command_gate - Asserti...
FAILED tests/test_deps.py::test_shadowed_env_create_reports_culprit_not_install_command
FAILED tests/test_deps.py::test_shadowed_env_doctor_points_at_the_file - asse...
3 failed, 216 passed, 1 skipped, 1 warning in 19.93s
```

修复后集成分支：

```text
$ /home/hotjp/Work/long-run-agent/.venv/bin/python -m pytest -q
FAILED tests/test_constitution.py::test_gate_evaluator_command_gate - Asserti...
1 failed, 247 passed, 1 skipped, 1 warning in 21.52s
```

唯一剩余失败在 main 上同样存在，原因是测试启动的 `/bin/sh` 找不到 `pytest`：

```text
GateResult(... message='命令执行失败', output='/bin/sh: line 1: pytest: command not found\n', exit_code=127, ...)
```

因此全量测试没有新增失败；main 上两条 shadowed-env 环境差异失败也在修复后通过。`git diff --check` 无输出、返回 0。
