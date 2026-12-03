# TaskManager 状态机审查与修复清单

审查对象：`lra/task_manager.py`  
审查角色：状态机修复员  
审查范围：模板状态、Ralph Loop、依赖阻塞、skip/cancel/recall/reset 生命周期，以及这些状态在 ready/context 中的一致性。

## 结论

当前实现不是一套统一状态机，而是模板转换、Ralph 特例、生命周期特例和多套终态/依赖判断的叠加。已确认存在主流程不可达、非法状态改写、下游解锁不一致和“返回成功但未持久化”等问题。

建议先修 P0，再统一状态定义和持久化边界；不要只在各个 CLI 调用点继续加特例。

## 本次实际修复（2026-12-03）

本次在 `fix/review-state` 分支实际修改了 `lra/task_manager.py`，并新增 `tests/test_state_machine_repairs.py`。范围限定为任务指定的 P1-1、P1-3、P2-3，没有修改依赖管理代码。

### P1-1：打通 Ralph 转换并统一可执行转换查询

- `completed → optimizing` 在质量检查未通过时直接由 Ralph 分支完成，不再调用内置 `task` 模板中 `completed: []` 的转换表，因此不会再被错误拒绝。
- 普通转换验证改为仅在 `force=False` 时执行。`force=True` 现在与既有文档一致，完整跳过状态转换验证；`completed → optimizing/truly_completed` 不会再跳过 Ralph 分支后又落入空模板出边。
- `get_available_transitions()` 对 `completed` 增加与执行路径一致的质量门控：质量未通过时返回 `["optimizing"]`，全部通过时不再宣称可进入优化。
- 非强制且质量全部通过时，`completed → optimizing` 仍返回 `invalid_transition`，保留质量门控语义。

### P1-3：Completed 返工时重置下游阻塞状态

- 新增 `_reblock_dependents()`。通过 `update_status(task_id, "pending", force=True)` 将 `completed` 上游返工到模板初始状态后，直接依赖它且尚未开始的下游会重新写为 `blocked`，并更新 `updated_at`。
- 是否阻塞重新使用 `_check_dependencies_satisfied()` 判断，遵守 `all`/`any`：`any` 仍有其他已完成依赖时，下游保持 ready。
- 只处理处于模板初始状态的下游，不改写已经开始或已经完成的下游。上游再次完成后，现有 `_unblock_dependents()` 会把这些 `blocked` 下游恢复为初始状态，因此可以重新进入 ready。

### P2-3：Completed 不可被 Recall/Reset 改写

- `recall_task()` 在检查 skipped/cancelled 前先检查正向终态；`completed`、`truly_completed`、`force_completed` 和模板终态统一返回 `invalid_state:<status>`，状态不变。
- `reset_task()` 原有终态保护保留不变，并新增 `force=False/True` 两种回归覆盖，确认 `force` 只绕过 worker 锁保护，不允许抹掉已完成成果。
- skipped/cancelled 的正常召回行为不受影响。

### 验证结果

新增 9 项测试覆盖：默认模板下非强制进入优化、质量通过时拒绝优化、强制进入两种 Ralph 状态、可用转换与质量门控一致、Completed 强制返工后的下游重新阻塞与再次解锁、`any` 依赖不误阻塞，以及 Completed 的 Recall/Reset/强制 Reset 拒绝。

新增测试修复前实际运行为 `7 failed, 2 passed`，修复后为：

```text
$ /home/hotjp/Work/long-run-agent/.venv/bin/python -m pytest tests/test_state_machine_repairs.py -q
.........                                                                [100%]
9 passed in 0.28s
```

状态机及相关生命周期回归：

```text
$ /home/hotjp/Work/long-run-agent/.venv/bin/python -m pytest tests/test_state_machine_repairs.py tests/test_reset.py tests/test_skip_cancel.py tests/test_ready.py tests/test_v5_fixes.py -q
...................................................................      [100%]
67 passed in 5.33s
```

完整测试在修复前后均为相同的 3 项既有失败；本次新增 9 项全部通过，通过数由 216 增至 225：

```text
$ /home/hotjp/Work/long-run-agent/.venv/bin/python -m pytest
tests/test_state_machine_repairs.py .........                            [ 92%]
FAILED tests/test_constitution.py::test_gate_evaluator_command_gate - Asserti...
FAILED tests/test_deps.py::test_shadowed_env_create_reports_culprit_not_install_command
FAILED tests/test_deps.py::test_shadowed_env_doctor_points_at_the_file - asse...
============= 3 failed, 225 passed, 1 skipped, 1 warning in 19.65s =============
```

其中 `test_gate_evaluator_command_gate` 的子进程 PATH 中没有 `pytest`；另外两项是依赖遮蔽诊断失败。它们均在修改前的基线中出现，不属于本次状态机改动，本次未修改对应模块。

`git diff --check` 通过；新测试文件通过 Ruff。`lra/task_manager.py` 的 Ruff 全文件检查仍报告修改前已有的长行、bare except 和未使用变量，本次未做无关清理。

## P0：主流程或数据一致性错误

### 1. `completed → optimizing` 实际不可达，`force=True` 也无法进入 Ralph 状态

**位置**

- `lra/task_manager.py:617-631`
- `lra/task_manager.py:654-682`
- `lra/task_manager.py:684-686`
- 调用方：`lra/cli.py:1846`、`lra/cli.py:1893`、`lra/cli.py:1904`、`lra/relay/agent_runner.py:288`

**问题**

`completed → optimizing` 的 Ralph 分支又调用模板 `validate_transition("task", "completed", "optimizing")`。内置模板中 `completed` 的出边为空，因此该转换总返回 `invalid_transition`。质量检查已通过时也会落到末尾的模板验证，结果相同。

`force=True` 只是跳过 Ralph 特例，最后仍执行模板验证，所以既不能进入 `optimizing`，也不能从 `completed` 自动进入 `truly_completed`。这与 `docs/ralph/RALPH_LOOP_USAGE.md:151-163` 和 `docs/ralph/RALPH_LOOP_COMPLETION.md:40-55` 声明的流程及 force 语义不符。

**已复现**

- `completed → optimizing`：`(False, "invalid_transition:completed->optimizing")`
- 同上并传 `force=True`：结果相同。
- 质量全通过时 `completed → truly_completed, force=True`：同样失败。

**影响**

CLI 自动质量检查失败后无法进入优化循环；relay 的阶段推进会递增 iteration，却把状态留在原处，造成计数与状态不一致。

**修复建议**

建立一张统一的 Ralph 转换表，并在通用模板验证前完整处理 Ralph 转换；每个已处理分支都必须明确返回。明确 `force` 是跳过质量门控、跳过转换验证，还是两者都跳过，不要保留“跳过一半”的语义。内部自动流程与手动命令必须调用同一入口。

---

### 2. 存储状态、“真实状态”和可执行转换互相矛盾

**位置**

- `lra/task_manager.py:1577-1611`
- `lra/task_manager.py:1779-1806`

**问题**

`get_real_status()` 会在存储状态仍为 `completed` 时，根据 iteration 和质量字段返回 `truly_completed`，但不会持久化这个状态。`get_available_transitions()` 则读取存储状态，仍返回 `["optimizing"]`。因此同一任务可同时表现为“真正完成”和“仍可进入优化”。

此外，`optimizing` 的可用转换被无条件列为 `in_progress/truly_completed/force_completed`，没有反映质量检查和 iteration 上限；执行时却可能拒绝，且拒绝原因通常退化为通用的 `invalid_transition`。

**已复现**

质量全通过、iteration=1 时：

- `get_real_status()` 返回 `truly_completed`
- 存储状态仍为 `completed`
- `get_available_transitions()` 返回 `["optimizing"]`

**影响**

CLI、调度器和调用方对任务是否完成得出不同结论；先展示可用转换、再执行转换的接口契约失效。

**修复建议**

存储状态应是唯一权威状态，质量字段只作为转换守卫，不应临时合成另一个生命周期状态。用同一个纯函数计算“目标状态是否允许及拒绝原因”，同时供查询和执行使用；查询结果只列当前真正可执行的转换。

---

### 3. Ralph 终态没有进入统一终态/依赖集合，下游无法可靠解锁

**位置**

- `lra/task_manager.py:646-675`
- `lra/task_manager.py:703-705`
- `lra/task_manager.py:915-953`
- `lra/task_manager.py:955-1017`
- `lra/task_manager.py:2416-2422`
- `lra/task_manager.py:2563-2567`

**问题**

至少存在三套不同的完成定义：

1. `_get_final_states()` 只从模板 states 推导，通常不包含 `truly_completed/force_completed`。
2. `_check_dependencies_satisfied()` 的硬编码集合不包含这两个 Ralph 终态。
3. `get_ready_tasks()` 和 `get_blocked_tasks()` 又显式包含它们。

所以 `optimizing → truly_completed/force_completed` 成功后，`_is_final_status()` 为 false，不会触发下游解锁；之后 `check_blocked_tasks()` 也仍认为依赖未满足。但 `get_ready_tasks()` 又会把同一下游任务列为 ready。

另外，普通 `completed` 会在 Ralph 质量检查前触发 `_unblock_dependents()`，与文档中的“首次完成，待质量检查”语义存在冲突。需要明确 Ralph 启用时是否允许 `completed` 释放下游。

**已复现**

上游转为 `truly_completed` 后，下游存储状态仍为 `blocked`；`check_blocked_tasks()` 返回空列表，但 `get_ready_tasks()` 已包含下游，`get_context()` 仍把它留在 blocked。

**影响**

同一任务在不同命令下同时处于 blocked 和 ready；依赖调度结果取决于调用入口。

**修复建议**

定义唯一的任务状态分类函数，例如 `is_positive_terminal()`、`is_dependency_satisfied()`、`is_hidden_from_ready()`，所有路径复用。Ralph 终态必须纳入终态和依赖满足判断；任务状态变更及所有下游变更应在同一次持久化事务中完成。明确并测试 Ralph 开关下 `completed` 的依赖语义。

---

### 4. Constitution 失败路径先于转换校验，可把非法源状态直接改为 `optimizing`

**位置**

- `lra/task_manager.py:590-615`
- 正常转换校验直到 `lra/task_manager.py:684-686` 才执行

**问题**

请求目标为 `completed` 且 Constitution 失败时，代码直接写入 `optimizing`，此前没有验证当前状态是否允许进入 `completed`。因此 `pending → completed` 这种非法请求，反而能借助门控失败得到 `pending → optimizing` 的状态改写。

**已复现**

将 Constitution 配置为 enabled、验证结果设为失败后，对 `pending` 任务调用 `update_status(id, "completed")`：返回失败，但存储状态已变成 `optimizing`。

**影响**

质量门控失败成为绕过状态机的入口；失败 API 还伴随未声明的副作用。

**修复建议**

先验证“当前状态 → 请求目标”是否合法，再运行门控。只有合法的完成请求才允许按产品语义转入 `optimizing`；其他源状态必须原样保留并返回转换错误。为所有失败路径增加“存储状态不变”的断言，明确 Constitution 自动转优化这一例外。

## P1：生命周期边界和调度一致性错误

### 5. `blocked → 初始状态` 的特例最终仍被模板验证拒绝

**位置**

- `lra/task_manager.py:574-579`
- `lra/task_manager.py:684-686`
- `lra/task_manager.py:1609-1611`

**问题**

前面的 blocked 特例只允许目标为初始状态，但没有直接完成转换；后面仍用模板验证 `blocked → pending/drafting`。模板没有 blocked 出边，所以始终失败。`get_available_transitions()` 对 blocked 也返回空列表。

**已复现**

`update_status("task_001", "pending")` 对 blocked 任务返回 `invalid_transition:blocked->pending`，可用转换列表为 `[]`。

**修复建议**

把 blocked 纳入统一转换图，或在依赖满足时由专门分支直接完成转换并返回。解锁前必须重新检查依赖，不能仅因目标是初始状态就放行。自动解锁和手动解锁应共用同一守卫。

---

### 6. 缺失依赖被 `_check_dependencies_satisfied()` 当成已满足，ready/context 判断相反

**位置**

- `lra/task_manager.py:930-953`
- `lra/task_manager.py:1040-1125`
- `lra/task_manager.py:2448-2473`
- `lra/task_manager.py:756-778`
- `lra/task_manager.py:781-841`

**问题**

缺失依赖 ID 会 append 到 `completed`，异常时整个函数还返回 True，属于 fail-open。`get_ready_tasks()` 和 `get_blocked_tasks()` 则把缺失依赖视为阻塞。

`get_context()` 对初始状态只检查状态，不检查依赖；recall/reset 又直接把任务写回初始状态。因此即使存储状态不是 blocked，不同调度接口仍会给出相反结论。

**已复现**

一个依赖不存在、存储状态为 `pending` 的任务：

- `_check_dependencies_satisfied()` 返回 True
- `get_ready_tasks()` 不包含它
- `get_blocked_tasks()` 包含它
- `get_context()["can_take"]` 包含它

**修复建议**

创建时校验依赖 ID；缺失依赖和读取异常一律不得视为满足。抽取唯一的依赖求值与 readiness 计算，供 ready/context/blocked/unblock 共用。recall/reset 后要么写回正确的 blocked 状态，要么保证所有调度入口都只依赖同一个动态判定。

---

### 7. 终态仍可被 skip/cancel，Ralph 迭代 API 也不检查生命周期状态

**位置**

- `lra/task_manager.py:710-754`
- `lra/task_manager.py:1613-1638`
- `lra/task_manager.py:1836-1846`

**问题**

skip/cancel 只排除 `skipped/cancelled`，所以 `completed`、`truly_completed`、`force_completed` 以及模板自身的 `success/finalized` 都能被覆盖。`can_continue_optimization()` 只比较计数；`increment_iteration()` 也只检查计数，不检查当前状态。

这与 `reset_task()` 明确拒绝终态的保护不一致。

**已复现**

对 `truly_completed` 且 iteration=1/7 的任务：

- `can_continue_optimization()` 返回 True
- `increment_iteration()` 成功并改为 2
- `skip_task()` 成功并把状态改为 `skipped`

**影响**

已完成成果可被普通生命周期命令覆盖；终态摘要仍显示可继续优化，取消/召回还可能改变下游依赖结果。

**修复建议**

为 skip/cancel/recall/reset 和 Ralph 操作分别定义允许的源状态集合。正向终态默认不可被这些操作改写；确需返工时增加独立、可审计的 reopen 流程。`increment_iteration()` 与 `can_continue_optimization()` 必须同时检查状态和计数。

---

### 8. 初始 iteration=0 被映射到最后阶段；空检查列表导致“提前完成”恒真

**位置**

- `lra/task_manager.py:1879-1913`
- `lra/task_manager.py:2020-2118`
- `lra/template_manager.py:864-913`

**问题**

新任务的 ralph.iteration 明确初始化为 0。`get_iteration_stage()` 使用 `ralph.get("iteration", 1)`，键存在时不会采用默认值 1；找不到 iteration=0 的阶段后返回 `stages[-1]`，即第 7 阶段。

`can_complete_early()` 只遍历当前阶段的 `priority_checks`。内置默认阶段没有该字段，因此列表为空，`len(failed_required) == 0` 使所有质量检查均为 false 时仍返回可完成。

**已复现**

新任务初始阶段返回“最终验证”（iteration=7）；三个质量检查均为 false 时，`can_complete_early()` 返回 `(True, ...)`。

**影响**

新任务获得错误的阶段引导；CLI 可能错误报告“质量检查全部通过”，再尝试一个当前又无法完成的 `truly_completed` 转换。

**修复建议**

区分“尚未开始”和具体迭代阶段；展示阶段时将 0 规范化为第 1 阶段，不要回退到末阶段。提前完成必须至少通过统一的基础质量门控；阶段未声明 required checks 时回退到全局检查，不允许空集合产生 vacuous success。

---

### 9. 状态写入忽略 `_save()` 失败，且多步变更没有事务边界

**位置**

- `lra/task_manager.py:567-707`
- `lra/task_manager.py:710-841`
- `lra/task_manager.py:955-1017`
- Ralph 更新方法同样普遍存在，例如 `lra/task_manager.py:1560-1575`

**问题**

大量方法调用 `_save(data)` 后不检查返回值，仍返回成功。`SafeJson.write()` 的原子 rename 只能避免半文件，不能保证这次业务操作成功。

任务完成与下游解锁还是两次独立的 load/save；并发调用也没有在 TaskManager 内形成统一的“读取—验证当前状态—写入”锁区间，可能发生丢失更新或基于旧状态的转换。

**已复现**

将 `_save` 模拟为返回 False 后，`update_status(pending → in_progress)` 返回 `(True, "in_progress")`，重新读取仍是 `pending`。

**影响**

调用方认为状态已推进，实际磁盘未变；多 worker 下可能重复认领、覆盖 Ralph 进度或丢失下游更新。

**修复建议**

所有写方法检查并传播 `save_failed`，成功返回前重新确认持久化结果。用 `FileLock` 覆盖完整的读改写过程，在锁内重新读取和校验状态；任务与下游解锁尽量组装成一次写入。重构 `_unblock_dependents()` 等内部方法，避免外层加锁后再次加载/保存造成死锁或覆盖。必要时增加版本号做 compare-and-swap。

## P2：ready 锁状态判断错误

### 10. `LOCKED_BY_PARENT` 分支不可达，父锁任务仍会进入 ready

**位置**

- `lra/task_manager.py:2431-2446`

**问题**

`elif lock_status == LockStatus.LOCKED_BY_PARENT` 嵌套在 `if lock_status == LockStatus.CLAIMED` 内，两个条件不可能同时成立，因此该分支永远不会执行。

**已复现**

 pending 任务持有 `locked_by_parent` 锁时，`get_ready_tasks(locks_manager=...)` 仍返回该任务。

**修复建议**

将 `LOCKED_BY_PARENT` 判断移到与 `CLAIMED` 同级的位置，并补充父锁未发布、发布后、孤儿父锁三类测试。

## 建议修复顺序

1. 统一状态常量、终态集合和转换判定，先打通并约束 Ralph 主流程（问题 1-4）。
2. 统一依赖满足和 readiness 计算，修复 blocked、recall/reset 与 context 的分歧（问题 5-6）。
3. 给生命周期和迭代 API 增加源状态守卫，修复初始阶段与提前完成判断（问题 7-8）。
4. 最后调整持久化事务和并发锁，确保上述转换原子生效（问题 9-10）。

## 最小回归测试矩阵

现有测试覆盖了 reset、skip/cancel/recall 和 ready 的部分正常路径，但没有覆盖上述关键交叉路径。至少补充：

- `completed → optimizing`：质量失败可进入；质量成功时按约定拒绝；force 语义明确。
- `completed/optimizing → truly_completed`：质量通过与失败各一例；存储状态、真实状态、可用转换一致。
- `optimizing → force_completed`：达到与未达到上限各一例。
- 每种正向终态对 all/any 下游的解锁，以及 ready/context/blocked 结果一致。
- 非法 `pending → completed` 在 Constitution 通过、失败、异常时都不得改成 optimizing。
- blocked 在依赖满足/未满足时的手动和自动解锁。
- 缺失依赖、依赖读取异常时不得 ready，不得被自动解锁。
- 所有终态执行 skip/cancel/increment_iteration 均被拒绝。
- 新任务阶段为初始阶段；质量全 false 时不得提前完成；空 required checks 有安全回退。
- `_save()` 失败时返回失败且状态不变；两个并发转换不能丢失更新。
- `LOCKED_BY_PARENT` 任务不出现在 ready。

## 本次验证说明

以上标记“已复现”的项目均通过隔离临时目录中的 TaskManager 实际调用确认，未修改项目任务数据。初次审查只交付了文档；本次实际代码修复与验证结果见文首“本次实际修复”。
