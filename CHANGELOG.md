# Changelog

All notable changes to this project will be documented in this file.

## [5.6.0] - 2026-12-03

回应 issue #5：LRA 自己生成的 `lra.md` 里承诺了几条命令/行为，但 CLI 里对不上——
agent 按 Ralph Loop 七步走会卡在第 7 步，或者拿到一句 desc 就去干活、规格看不到。

### 🔍 `lra show` 现在会吐出任务规格

`create --requirements/--acceptance/--design` 和 `split --plan-file` 写的规格
以前只落在 `task_list.json` 的 `tasks[].variables` 里，`lra show` 一个字都不输出——
agent 拿到一个 task id 只能去刨 json。

- `--json` 输出加 `variables`（没有就整个 key 省略，不塞空对象）。
- 文本模式加一段「任务规格」，requirements / acceptance / deliverables 逐条列出。
- 既有 12 个 key 一个没动。

### 📋 `lra ready` 列出可认领的子任务

`lra split` 拆出来的子单以前只在 `lra list` 里可见，`lra ready` 一律不列——
而子单往往才是真正该干的活，agent 按 ready 找活正好会漏掉。

- ready 现在合并顶层任务与子任务后统一排序取 limit。
- 父锁闸门保留：父任务被认领但没 publish 时，子任务仍然不出现（放行靠 publish）。
- `tests/test_ready.py` 一行没改（它测的是 API 层，不含「ready 不含子任务」的断言）。

### 🔗 `lra deps add / remove` 增删任务依赖

`lra.md` 命令参考里写了 `lra deps add <child> <parent>`，CLI 里却只有只读的
`lra deps <id>`。

- `TaskManager.add_dependency / remove_dependency`：存在性/自依赖/重复校验 +
  环检测（复用 `_detect_cycle` 的 DFS 口径，把还没落盘的边也算进去），
  落盘走 SafeJson 原子写。
- 依赖不满足时子任务置 `blocked`（与 `lra create` 一致），父任务完成后自动解锁。
- 旧的 `lra deps <id>` 与 `--dependents` 形态原样保留。

### ✅ 新增 `lra check <task_id>`：Ralph Loop 第 7 步不再卡住

`lra.md` 的「Constitution 质量门控」章节写了 `lra check <id>`，CLI 里没有这个子命令。

- Constitution 门控复用 `set completed` 同一份 `_validate_constitution`；
  模板质量门控复用 `set completed` 之后紧接着跑的 `check_quality_by_template`。
- **退出码非 0 = 现在标 completed 过不去**——agent 靠退出码决定是修还是标。
- `enforcement=disabled` 时只报告不判失败，与 `set completed` 的实际行为一致。
- 补回 quality_checker 里被覆盖掉的门控 type（报告里不再全是 unknown）。

### 📄 任务书里的交付物与验收清单不再永远是占位

- deliverables 渲染进「交付物」段，acceptance 渲染进「验证证据」的勾选项清单。
- 模板没渲染时由 LRA 兜底补上；静态 HTML 注释占位被真实清单顶掉。
- 自定义模板里已经渲染了的就绝不插手，且不会触发内置模板覆盖用户改过的 task.yaml。
- deliverables/acceptance 传字符串时按行归一化，避免 Jinja 的 for 拆成一个个字符。

### 🔓 `publish` 说清语义，并如实报告结果

`lra publish <parent>` 以前只报一句 `released N children`，N=0 时完全看不出发生了什么。

- **publish 是锁操作，不是状态流转**：子任务状态保持 pending（pending 就是待认领）。
- 真正生效的两件事：释放子任务的 LOCKED_BY_PARENT 锁 + 在父锁上打
  `children_published`，打开子任务的认领闸门。
- 逐个子任务报告 status / lock_status / claimable / reason，外加
  released / newly_claimable / already_claimable 计数。
- 父任务没认领就 `not_claimed` + 可执行 hint，不再报 ok。
- `docs/PUBLISH_BEHAVIOR.md` 按源码重写：旧版三处描述与实现不符
  （子任务锁是认领父任务时才上的、publish 恰恰是解除父锁控制的那一步、
  publish 之后任何 agent 都能认领子任务）。

### 🔢 版本号统一从包元数据取

- `lra --help` banner / argparse description / `lra version` 三处口径一致。
- `importlib.metadata.version("long-run-agent")` 优先，取不到回落到
  `config.CURRENT_VERSION`（= pyproject 的 version，有测试守着这条不变量）。
- 该 import 改为**函数内惰性 import**：3.12 下顶层 import 会把 inspect 拉进
  import 链，而环境里若有同名文件遮蔽标准库，所有命令都会挂掉。

### 🚦 失败命令现在以非 0 退出

`lra publish` / `lra claim` 失败时以前也返回 0——agent 看到「成功」的退出码
就往下走，实际什么都没发生（例如任务书没填满时 claim 会拒绝，但退出码是 0）。
现在与新增的 deps add / check 口径一致，失败即非 0。
老的 `lra set` 仍保持 exit 0 的历史行为（改它要评估既有脚本）。

### ✅ 验证

- 测试：基线 3 failed / 177 passed → 现在 3 failed / 216 passed（3 条为既有失败）。
- 新增 39 例：test_issue5_cli_surface.py / test_task_file_spec.py /
  test_deps_commands.py / test_check_command.py，全部走真实 CLI 子进程。
- CI 矩阵（ubuntu/windows × Python 3.10/3.11/3.12）全绿。
- 手工走查：create → show → split → ready → deps add/remove → check → publish → 版本号。

## [5.5.0] - 2026-11-03

回应 issue #4：环境缺依赖时，`lra create` 静默回滚，报错被"任务已回滚"的话术盖住，
用户既不知道缺什么、也不知道该敲哪条命令——而 LRA 给出的那条命令
（`pip install -U long-run-agent` / `lra doctor`）在真实环境里**根本跑不通**。

### 🔍 依赖自检：`lra doctor --check runtime_dependencies`

- **新增 `lra/deps.py`**：jinja2 / pyyaml / filelock 的探测与修复集中在一处，
  `lra create` 和 `lra doctor` 给出**同一个结论、同一个修复动作**。
- **区分三种坏法**（修法完全不同，不能笼统说"缺依赖"）：
  | 坏法 | 症状 | 正确修法 |
  |------|------|----------|
  | missing | 真没装 | 装上 |
  | shadowed | 装了，但被同名文件顶替（当前目录有 `inspect.py`） | **把那个文件挪走**（装包无用） |
  | broken | 装了但 import 报错 | 强制重装 |
- **`lra doctor --fix` 真的会装**：新增 `fix_missing_dependencies`，
  作为修复流程的**第一步**（任务书重建本身就需要 jinja2，顺序不能反）。
- **doctor 在坏环境里自己也活得下来**：`doctor.py` / `deps.py` 改用 `__slots__` 普通类
  而非 dataclass——dataclasses 自己 `import inspect`，而 inspect 恰恰是最常被同名文件
  遮蔽的那个标准库模块，用 dataclass 会让 doctor 在它本该诊断的环境里先死掉。

### 💊 修复命令必须真的能修好

- **PEP 668 适配**：homebrew / 系统 Python 上 `pip install` 会被直接拒绝。
  现在所有安装命令都走 `sys.executable -m pip`，并按环境自动补
  `--user --break-system-packages`：
  ```
  /opt/homebrew/opt/python@3.12/bin/python3.12 -m pip install --user --break-system-packages jinja2
  ```
  用 `sys.executable` 而不是裸 `pip`：PATH 上有多个 Python 时，裸 pip 经常装到
  **另一个解释器**里——装完 `lra` 还是报缺依赖。
- **遮蔽时不再把人引去装包**：被同名文件顶替时，修复动作直接说
  "把上面点名的文件改名或移出工作目录（装包无用）"，并点名是哪个文件。
- **`lra init` 不再因依赖问题崩掉**：constitution 用了 dataclasses，环境里有个
  `inspect.py` 就会崩。以前是裸 traceback，现在给出可执行的修复指引。

### 🔍 原始错误透传（issue 建议 2）

- `lra create` 失败时不再只说"任务已回滚"——原始异常（`ModuleNotFoundError: No module
  named 'bpy' —— 被 /path/inspect.py 遮蔽了标准库 inspect`）一并透传。
- 新增错误码 `jinja2_import_failed`，与 `jinja2_not_installed` 区分：
  前者是"装了但导入失败"，后者是"压根没装"。
- **错误文案格式化不再有裸占位符**：`_safe_format` 兜底，缺字段时
  渲染成「（未提供 xxx）」而不是 `{xxx}`——报错路径本身再抛异常等于把问题藏得更深。

### 📚 文档补依赖声明（issue 建议 3）

- `README.md` / `README-EN.md` 补**运行时依赖表**（依赖 / 用途 / 缺失时的症状）、
  `lra doctor` 用法、**PEP 668 排查指引**（含"用 `python3 -m pip` 而不是裸 pip"的坑）。
- 顺手修了 `README-EN.md` 的陈旧内容：安装章节还停在 `git clone`，
  Quick Start 用的还是 v4 时代已经不存在的 `lra project create` / `lra feature create`。

### ✅ 验证

- 新增 `tests/test_deps.py`：**24 个用例**——PEP 668 命令生成、虚拟环境判定、
  shadowed/broken/missing 三态探测、`fix_hint_for` 的动作分诊、pip 失败上报、
  错误文案无裸占位符、**遮蔽环境下 `lra create` / `lra doctor` 的端到端行为**。
- 扩展 `tests/test_doctor_dependencies.py`（6 → 6，语义随新文案更新）。
- 全量 **180 测试通过**，ruff **120** 条（低于此前 121 的基线，无新增）。

---

## [5.4.1] - 2026-11-03

修一个"报错文案指向错误方向"的问题：运行环境缺依赖（或依赖被同名文件遮蔽）时，
LRA 报的是"任务文件创建失败 → 检查模板是否损坏 → lra doctor"，而真正的原因是环境。
`lra doctor` 也查不出来——因为它压根没检查依赖。

### 🐛 缺依赖时，报错指向模板而不是环境

现场：任务书渲染不出来，报错 `ModuleNotFoundError: No module named 'bpy'`——
看着像"jinja2 没装"，实际是**当前目录下有个 `inspect.py` 遮蔽了 Python 标准库**
（`import inspect` 被劫持 → jinja2 和 filelock 一起炸）。而 LRA 的提示却是
"检查模板是否损坏"，给的修复命令 `lra doctor` 也修不好。

改动：

- **新增 `lra doctor` 的 `runtime_dependencies` 检查**（category: environment）：
  逐个探测 jinja2 / pyyaml / filelock，区分三种情况——
  - 真的没装 → "缺少依赖: jinja2（渲染任务书模板）"
  - 被同名文件遮蔽 → "依赖被同名文件遮蔽: jinja2 → 缺 bpy"，并指出实际加载路径
  - 加载的不是 site-packages 里的那份 → 同样报被遮蔽
  修复建议统一指向 `pip install -U long-run-agent`（它会带上全部依赖）。
- **新增 `jinja2_not_installed` 错误码**：缺 jinja2 时 `lra create` 报
  "缺少 Jinja2 依赖，无法渲染任务书" + `pip install -U long-run-agent`，
  不再伪装成"模板损坏"。任务照旧回滚，不留僵尸任务。
- **缺 filelock 时给一句话而不是裸 traceback**：LRA 直接起不来时，
  提示 `pip install -U long-run-agent`。
- **doctor 校验 constitution 时缺 PyYAML 不再让 doctor 自己崩掉**。

### ✅ 验证

- 新增 `tests/test_doctor_dependencies.py`：6 个用例（依赖齐全 / 缺失 / 被遮蔽 /
  错误文案可执行 / 文案里不能有裸花括号（会被 `.format()` 炸掉）/ 缺 jinja2 时
  create 回滚）。
- 全量 **156 测试通过**，ruff 无新增告警。

---

## [5.4.0] - 2026-11-03

补齐 issue #2 剩下的问题3（缺少 `lra reset`），并给问题4（被取代的任务滞留）
一个现成的答案。

### 🆕 `lra reset`：把卡住的任务复位，等派重做

worker 超时被 kill，任务卡在 `in_progress`——`lra set <id> pending` 会被状态机拒绝
（in_progress → pending 不是合法流转），旧办法是手改 `task_list.json`，而 tasks 是 list
结构、多 worker 并发写时会丢更新，对自动化调度器非常不友好。

```bash
lra reset <id> [--reason "worker 超时被 kill"] [--force] [--json]
```

- **绕过状态机**：这是唯一允许 `in_progress → pending` 的入口（`blocked` / `pending_test` 同样可复位）。
- **锁保护**：心跳正常的 worker 持有锁时拒绝复位（确认对方已死再复位，或加 `--force`）；
  孤儿锁（心跳过期，worker 已被 kill）不算活着——那正是要复位的那种锁。复位成功后
  死 worker 留下的锁被一并清掉，否则新 worker `claim` 不到。
- **审计记录**：写入任务的 `reset_history`（何时 / 从什么状态 / 复到哪 / 为什么 / 哪个 agent / 是否强制）。
- **迭代上下文归零**：Ralph 的 `iteration` / `quality_checks` / `issues` 清零（新 worker 不继承
  死掉的迭代计数），`optimization_history` 保留（那是审计痕迹，不是运行时状态）。
- **拒绝复位**：`pending`（本来就不用复位）、`completed` / `truly_completed`（复位=抹掉工作成果）、
  `skipped` / `cancelled`（用 `lra recall` 召回）。失败一律以非零退出码结束。
- **输出契约**：stdout 末行固定为 `Reset: <id>`；`--json` 输出 `ok` / `task_id` / `status` /
  `previous_status` / `reason` / `forced`。

### 📌 问题4 的答案：被取代的任务用 `lra cancel`

issue #2 问题4 建议加 `lra archive`。v5.3.0 的 `lra cancel` 已经覆盖这个场景：
被合并取代的任务 `lra cancel <id> --reason "已被 task_XXX 取代"` 即从 `ready` 移除，
同时**解锁依赖它的任务**（不再阻塞下游），且带原因可审计、需要时 `lra recall` 召回。
因此不再新增 archive 命令——避免两套语义重叠的生命周期。

### 🛠 顺带

- `LocksManager.is_lock_active()`：判断锁是否被"还活着"的 worker 持有（心跳新鲜），
  孤儿锁返回 False。

### ✅ 验证

- 新增 `tests/test_reset.py`：22 个用例（复位语义 / 拒绝复位的情况 / 审计记录 / 迭代归零 /
  锁保护 / CLI 端到端）。
- 全量 **151 测试通过**，ruff 无新增告警。

---

## [5.3.1] - 2026-11-03

修复 GitHub issue #2 报告的 4 个缺陷，并补上 agent 依赖的输出契约。自愈能力全部内置在
`lra doctor` / `lra doctor --fix` 里——**发现问题的命令和修复它的命令是同一条路径**，
错误信息里给出的 `lra doctor --fix` 确实能修好。

### 🐛 ID 分配：用最大序号 +1，而不是"任务数量 +1"

删除历史任务后计数回退 → 新任务撞号 → `task_list.json` 出现重复 ID。重复 ID 使读取只能
首命中旧记录，而创建任务书时又按 ID 覆盖同名 md，于是新旧两个任务的"任务书"互相串台。

- `TaskManager._allocate_task_id`：取存量最大序号 +1，并把 `tasks/` 下已存在的 md 文件名
  一并计入占位集合，杜绝覆盖历史任务书；子任务在父任务前缀下顺延。

### 🐛 创建失败不回滚 → 僵尸任务

模板损坏时（YAML 语法错被裸 `except` 伪装成"模板不存在"）任务仍写进 `task_list`，
却没有 md → 产生"有元数据、无任务书"的僵尸任务（issue 现场：17 个）。

- `_do_create`：任务书创建失败即回滚 `task_list`（不再产生僵尸任务）；save 失败同样回滚。
- `TemplateManager.load_template_detailed`：区分 `template_not_found` /
  `template_parse_error` / `template_empty`；渲染异常显式返回原因；写文件失败清理半截文件；
  移除静默回退到 task 模板（曾写出与元数据 `template` 字段不一致的任务书）。

### 🐛 重复 ID 静默命中

`show`/`set` 直接取首条记录，worker 会拿到另一个任务的任务书，且无任何提示。

- `TaskManager.find_duplicates` / `get_unique`：重复 ID 显式报错。
- `lra doctor` 新增 `duplicate_task_ids` 检查；`lra doctor --fix` 内置去重——按**任务书正文
  归属**把冲突记录拆成独立 ID（持有任务书的那条保留原 ID，其余解绑并分配新 ID），
  修复前自动备份 `task_list.json`。

### 🛠 doctor --fix：重建缺失的任务书

issue #2 问题1 的遗留现场——记录在 `task_list` 里，但 `tasks/{id}.md` 从没落盘。

- `doctor.check_task_files` 同时报两类问题：`task_file` 指向的文件不存在、记录里根本没有
  `task_file`（撞号去重时被解绑的那条）。
- `doctor.fix_missing_task_files` 用模板 + 描述重建任务书，**已有文件一律不覆盖**；
  重建前给 `task_list` 留快照。
- `task_manager` 创建任务时记录 `variables`（requirements/acceptance/design），
  这样任务书丢失后能原样重建。
- `doctor --fix` 接上这一步，并提示"重建的任务书只有描述，需求/验收/设计需人工补充"。

### 📜 输出契约（脚本可消费）

- `lra create/show/set` 支持子命令级 `--json`（默认 `SUPPRESS`，不覆盖全局 `--json`）。
- `lra create` 成功时 stdout 末行固定为 `Created: <id>`，JSON 里 `id` 为顶层字段。
- create/show/set 失败一律以**非零退出码**结束，错误信息自带可执行修复命令。
- `lra start` 内部创建失败不中断引导流程。

### ✅ 验证

- 新增 `tests/test_issue2_integrity.py`：35 个回归用例覆盖上述全部行为
  （ID 分配 / 回滚 / 重复 ID 检测 / 去重 / 重建任务书 / 输出契约）。
- 全量 **129 测试通过**，ruff 无新增告警。

---

## [5.3.0] - 2026-07-17

### ♻️ 任务生命周期：跳过 / 取消 / 召回（新功能）

此前任务状态机只有一个正向终态（completed→optimizing→truly_completed），无法表达"暂时不做"、"作废"这类横向退出。本版新增两种与正向状态机正交的生命周期状态及专用命令：

- **`lra skip <id> [--reason]`**：跳过——暂时不做，移出 `lra ready`，但可召回。依赖它的任务**继续等待**（不解锁）。
- **`lra cancel <id> [--reason]`**：取消——作废（创建错误/与目标无关），移出 `lra ready`，依赖它的任务**被解锁**（视为依赖已了结）。
- **`lra recall <id>`**：召回——把 `skipped`/`cancelled` 任务恢复到初始状态，重新进入正常流程；依赖关系由 `ready` 动态重算。

实现要点：

- 把 `get_ready_tasks` / `_check_dependencies_satisfied` 原本混用的 `completed_statuses` 拆成三个语义集合：`done_statuses`（正向终态）、`hidden_from_ready`（+skipped/cancelled，自身移出 ready）、`dep_satisfied`（+cancelled，作依赖算满足）。"取消解锁下游、跳过不解锁"由此自然成立。
- `cancelled` 因可召回而非硬终态，故 `cancel` 时**显式**调用 `_unblock_dependents` 触发解锁，而非依赖终态判定。
- skip/cancel 写入 `lifecycle` 元数据（action/reason/at/previous_status），`lra list` 带原因展示，供审计。

### 🐛 Agent 提示自相矛盾修复

修复一套让工作 agent 产生困扰的指令矛盾（实测中 agent 为此消耗大量推理）：

- **claim 死结**：`lra claim` 要求任务 `.md` 的需求/验收/交付物字段已填，但角色模板却写"❌ 不要编辑 task 文件"——而 `lra` 又没有填字段的命令，agent 无路可走。现把过宽规则改为"状态用 `lra set` 改；内容字段（需求/验收/交付物/证据）可以且应当编辑"，三处指令文档（agent_prompt / lra-full / lra-minimal）统一。
- **claim 失败提示**：补充歧义消除说明（"这些是内容字段，编辑允许；只有状态才用 lra set"），并修复畸形的文件路径（`f".{metadata_dir}/..."` 拼出 `./Users/...`）→ 用 `os.path.join` 生成干净的相对路径。

### ✅ 验证

- 新增 `tests/test_skip_cancel.py`（12 个测试：ready 隐藏、cancel 解锁下游、skip 不解锁、recall 恢复与动态重阻塞、非法转换、lifecycle 元数据、CLI 端到端）。
- 全量 **93 测试通过**（原 81 + 新 12）。
- 端到端冒烟：skip/cancel/recall 经 CLI 验证；依赖阻塞经改动的 `get_ready_tasks` 回归确认正常。

---

## [5.2.2] - 2026-07-02

### 🐛 Windows 兼容性（续 5.2.1）

5.2.1 之后的补充修复，让 Windows 支持真正完整（由新增的 `windows-latest` CI 揭示）：

- **subprocess 输出解码**：全部 15 处 `subprocess.run(..., text=True)` 加 `encoding="utf-8", errors="replace"`。此前 Windows 用 cp1252/charmap 解码子进程 stdout，遇到中文（git 中文 commit、pytest 中文输出、`lra` 自身输出）即 `UnicodeDecodeError` 且 stdout 变 None。
  - 涉及：`config.py`、`cli_extensions.py`、`constitution.py`、`quality_checker.py`、`task_manager.py`、`relay/git_utils.py`、`relay/claude_adapter.py`

### 🧪 测试基础设施（Windows）

- **tempdir 清理崩溃**（WinError 32）：3 个集成测试 `chdir` 进 `TemporaryDirectory` 不还原，Windows 无法删除进程当前目录。新增 `tests/conftest.py` 的 `chdir_to()` 上下文管理器。
- **CLI 测试输出解码**：测试用 `subprocess(text=True)` 解码 `lra` 中文输出失败，改用 UTF-8 + 诊断断言。

### 🎨 代码质量

- 应用 ruff 安全自动修复（156 处：import 排序、冗余 f-string、未用 import、冗余 open 模式等）
- CI 中 ruff 步骤设为 advisory（剩余 112 处既有 lint 债：行长、裸 except 等，后续清理）

### ✅ 验证

- Windows CI 全绿：`windows-latest` × Python 3.10/3.11/3.12，81 测试全过
- `ubuntu-latest` 同样全绿

---

## [5.2.1] - 2026-07-02

### 🐛 Windows 兼容性修复

修复在 Windows 上运行 LRA 的多个问题（此前在 Windows 上无法正常使用）：

- **relay 导入即崩**：`relay/orchestrator.py` 顶层 `import fcntl`（POSIX-only）改用跨平台 `filelock` 库
- **claude CLI 启动失败**：`claude_adapter.py` 用 `shutil.which` 解析二进制，让 Windows 找到 `claude.cmd`（npm 安装为 `.cmd`，`CreateProcess` 无法直接执行）
- **中文/emoji 崩溃**：约 12 处文本 I/O 显式指定 `encoding="utf-8"`（Windows 默认 cp1252/gbk）
- **非原子改名**：`SafeJson.write` 用 `os.replace` 替代 `shutil.move`（后者在 Windows 覆盖已存在文件时退化为 copy+delete）
- **打包缺失**：`pyproject.toml` 补全 `lra.relay` 子包（此前 `pip install` 不安装 relay）
- **工具调用稳健**：pytest/ruff 改用 `sys.executable -m` 调用，避免依赖 PATH 里的 `.bat`/`.cmd`
- **终端显示**：`main()` 在 Windows 重配置 stdout/stderr 为 UTF-8，让 emoji/中文在老 conhost 正常显示

### 🧪 测试修复

- `Config.get_metadata_dir` 支持 `LRA_CONFIG_DIR` 环境变量（测试隔离 + 自定义元数据目录）
- 新增 `tests/conftest.py` cwd 隔离 fixture，消除测试间状态污染（此前整体跑有 43 errors）
- 修复 3 个 `test_constitution` 失败

### 🔧 CI

- 新增多 OS 测试矩阵：`ubuntu-latest` + `windows-latest`，Python 3.10/3.11/3.12，跑 `ruff check` + `pytest`

---

## [5.2.0] - 2026-04-28

### 🎉 重大功能：LRA Relay — 全自主 Agent 中继

新增 `lra relay` 命令，实现完全自主的 Agent 任务执行循环：

#### 核心组件 (`lra/relay/`)

| 组件 | 功能 |
|------|------|
| `orchestrator.py` | 主循环，Git 分支隔离 + 失败回滚 |
| `agent_runner.py` | Ralph Loop 7 阶段迭代执行器 |
| `claude_adapter.py` | Claude CLI 子进程管理，JSONL 输出，15s 宽限期 |
| `git_utils.py` | 安全 Git 操作（subprocess.run list 参数，无 shell） |
| `task_queue.py` | mtime 缓存任务队列，基于 `TaskManager.get_ready_tasks()` |
| `structured_output.py` | JSON Schema 生成 + Python 验证 |
| `backoff.py` | 指数退避，硬错误/软错误分离 |
| `notes_store.py` | 追加写 JSONL 内存存储 |

#### CLI 接口

```bash
lra relay --dry-run      # 预览任务，不执行
lra relay --max-steps N  # 最多执行 N 个任务
lra relay                # 全自主执行
```

#### Constitution 变革

- `get_default_iteration_gates()` 现在返回 `{}`（无硬编码语言工具）
- Agent 完全自主 — 自动检测项目类型并选择工具
- 框架仅在 Agent 报告后验证 Constitution gates

### 🔄 重构

- **Relay 简化**：移除 relay 分支，改为 per-stage commits + 文件锁
- **Agent Prompt 重写**：改为 Ralph Loop 操作规程

### 📚 文档更新

- README 和 index.html 更新适配 Relay v5.1

## [5.0.1] - 2026-04-02

### 🔄 重构

- **CLI 命令精简**：合并 `batch-lock` 到 `batch lock`，合并 `analyze-module/analyze-project` 到 `analyze {module|project}`，合并 `quality-check/regression-test/browser-test` 到 `test {quality|regression|browser}`，简化 `record` 命令（移除 timeline/analyze），`index` 并入 `where --index`。命令总数从 35+ 减少到 ~25。

### ✨ 新增功能

- **lra new 变量支持**：新增 `requirements`、`acceptance`、`design` 等字段支持，子任务名称更有意义
- **统一解析器模块**：`lra/parsers.py` 提供统一的输入解析
- **错误目录**：`lra/errors.py` 提供错误目录和操作建议
- **统一状态转换**：使用统一的状态转换和可操作错误信息
- **分解建议**：`lra decompose <id>` 分析任务并建议如何拆分
- **自动拆分**：`lra split <id> --auto` 使用上一次 decompose 的建议自动拆分

### 🐛 Bug 修复

- 设置 `check_level=basic` 作为默认值，修复代码模式检测
- 移除 `--context-hint` 的误导性弃用警告
- 修复 `browser-test` 命令示例（添加缺失的 task_id 参数）
- 移除未使用的 `format_error_display` 导入

### 📚 文档更新

- 文档更新报告
- FOR_NEW_AGENT 更新
- 添加 constitution 和 quality check 文档

### 🔧 代码质量

- ruff lint 错误修复

## [5.0.0] - 2026-03-10

### 🎉 重大版本发布

- **Constitution 机制**：规范驱动开发 + 质量宪法 + 不可协商原则
- **质量保障系统**：验证机制 + 回归测试 + 浏览器测试 + 代码质量检查
- **Ralph Loop 迭代引导**：7 阶段渐进式优化 + 智能引导 + 安全检查
- **跨平台支持**：Windows / Linux / macOS 全平台兼容
- **进度可视化**：`lra status` 项目进度可视化
- **上下文重建**：`lra orientation` Agent 上下文重建协议

## [4.1.0] - 2026-03-05

### ✨ 新增功能

#### 迭代阶段引导机制

- **7阶段渐进式优化**：每个任务最多7次迭代，每次迭代有明确的目标和引导
  - 支持5种模板：code-module, novel-chapter, data-pipeline, doc-update, task
  - 每个阶段有明确的重点、优先检查项、忽略项和详细建议
  
- **提前完成机制**：所有必需检查通过即可提前退出（不必走完7次迭代）

- **阶段卡住检测**：同一阶段失败3次后提示强制进入下一阶段
  - 新增命令：`lra set <task_id> force_next_stage`

- **重构安全检查**：代码重构阶段提供测试覆盖率检查等安全提示

- **迭代进度可视化**：`lra show` 命令新增迭代进度条和阶段引导框

#### 模板配置扩展

- 所有模板新增 `ralph.iteration_stages` 字段
- 每个阶段包含：name, focus, priority_checks, ignore_checks, suggestion, safety_checks

#### TaskManager 扩展

新增方法：
- `get_iteration_stage()` - 获取当前迭代阶段配置
- `update_iteration_stage()` - 更新迭代阶段
- `get_stage_suggestion()` - 获取阶段建议文本
- `check_stage_stuck()` - 检查阶段卡住
- `can_complete_early()` - 检查是否可提前完成

#### TemplateManager 扩展

新增方法：
- `load_iteration_stages()` - 加载迭代阶段配置
- `_validate_stage()` - 验证阶段配置
- `_get_default_stages()` - 获取默认阶段
- `get_stage_by_iteration()` - 获取指定阶段

#### CLI 命令增强

- `lra show <id>` - 新增迭代进度条和阶段引导框显示
- `lra set <id> completed` - 新增提前完成检测和阶段卡住检测
- `lra set <id> force_next_stage` - 新增强制进入下一阶段命令

### 📚 文档更新

- 更新 README.md 添加迭代阶段引导说明
- 新增 ITERATION_GUIDANCE_FINAL_REPORT.md（详细实施报告）
- 新增 ITERATION_GUIDANCE_QUICK_START.md（快速使用指南）

### 🐛 Bug 修复

- 修复了 Ralph Loop 控制器不符合"无状态 CLI 工具"设计理念的问题
- 删除了不必要的全局状态管理（ralph_loop.py, ralph_config.py, memory/）

### 🔄 变更

- Ralph Loop 机制从"项目级循环"改为"任务级循环"
- 状态管理从全局改为仅存储在 task_list.json 的任务对象中
- 优化次数固定为7次

## [4.0.0] - 2026-03-03

### Added

- **Ralph Loop 机制** - 任务级循环优化
  - 任务完成后自动质量检查
  - 最多7次优化迭代
  - 支持提前完成
  - 错误处理和回滚机制

## [3.4.1] - 2026-03-02

### Added

- **Smart Start Command** - `lra start` 智能启动
  - 自动检测项目状态并引导
  - 支持 5 种场景：全新项目/部分初始化/需要恢复/有待执行任务/正常运营
  - `--auto` 模式：全自动处理，无需交互
  - `--task` 参数：直接创建第一个任务
  - `--name` 参数：指定项目名称

- **Recovery Command** - `lra recover` 数据恢复
  - 从 `tasks/` 目录扫描任务文件
  - 重建 `task_list.json` 索引
  - 提取任务描述和模板信息
  - 使用文件时间戳作为元数据

- **Enhanced List Output** - `lra list` 增强
  - 自动显示下一步建议
  - pending 任务：→ lra claim
  - in_progress 任务：→ lra set completed 或心跳提醒
  - 超时检测：>45 分钟自动提醒 heartbeat

- **Enhanced Show Output** - `lra show` 增强
  - 显示可用状态流转 `available_transitions`
  - 显示推荐命令 `_next_commands`
  - Agent 友好的结构化输出

- **Project State Detection** - 项目状态检测
  - `TaskManager.detect_project_state()` 新方法
  - 检测 8 种项目状态
  - 为智能引导提供决策依据

### Changed

- `_check_project()` 添加智能检测
  - 检测到任务文件但索引损坏时，提示 `lra recover`
  - 友好的错误提示和解决建议

- `lra guide` 更新
  - 添加 `lra start` 快速开始指南
  - 新增"容错功能"章节
  - 新增"增强功能"说明

- Version bump: 3.4.0 → 3.4.1

### Fixed

- `lra start` 在部分初始化项目中的处理逻辑
- 状态检测边界条件处理

### Documentation

- CHANGELOG.md 更新（本文件）
- `lra --help` 和 `lra guide` 输出更新
- 命令帮助文档自动同步

### Technical

- 新增代码：~565 行
  - `cli.py`: +305 行
  - `task_manager.py`: +260 行
- Token 开销：~8,500 tokens
- 遵循"永不崩溃"原则，所有异常都已捕获

### Usage Examples

```bash
# 智能启动（推荐）
lra start

# 全自动模式
lra start --auto

# 创建第一个任务
lra start --task "实现用户登录"

# 恢复损坏的索引
lra recover

# 查看下一步建议
lra list
lra show task_001
```

## [3.4.0] - 2026-03-02

### Added

- **Project Analyzer** - 多语言项目代码分析器
  - 支持 Python、JavaScript/TypeScript、Go
  - 分析模块结构、类/函数、依赖关系
  - 生成文档覆盖率报告
  - 输出 Mermaid 依赖关系图

- **Agent 快速索引**
  - `index.json` - O(1) 查找类/函数位置
  - 相对路径，便于移植

- **新命令**
  - `lra analyze-project` - 分析整个项目，生成文档和索引
  - `lra analyze-module <name>` - 分析指定模块
  - `lra where` - 显示所有关键文件位置
  - `lra index` - 输出 Agent 索引路径或内容

- **方法签名提取** - 显示 `add(a: int, b: int) -> int`

- **模块 docstring 提取** - 从 `__init__.py` 读取模块概述

### Changed

- `lra init --template` 默认值改为 `task`，不再必填
- `lra --help` 输出优化，添加 Agent 快速开始指引
- `lra init` 输出优化，提示执行 `analyze-project`
- `lra analyze-project` 输出优化，显示文档位置和 Agent 使用方式

### Fixed

- `analyze-module` 命令从简单搜索重构为真正的代码分析

### Documentation

- README.md 更新项目分析器说明
- 添加 Agent 索引使用示例

## [3.3.0] - 2026-02-25

### Added

- System check and preflight
- `lra system-check` command
- `lra analyze-module` command (basic implementation)
- Template-based status transitions
- Batch lock management

### Changed

- Improved task creation with auto system check
- Better error messages

## [3.2.0] - 2026-02-20

### Added

- Batch operations support
- Priority management (P0-P3)
- Dependency checking
- Record management for feature tracking

## [3.1.0] - 2026-02-15

### Added

- Initial release
- Task management with templates
- Lock mechanism for multi-agent coordination
- Context command for agent workflow
- Heartbeat and checkpoint support