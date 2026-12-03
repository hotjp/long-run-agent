# publish 命令行为说明

> 本文按源码核对过（`lra/locks_manager.py` / `lra/cli.py`）。
> 旧版描述与实现不符，issue #5 记录了这个困惑 —— 下面每条行为都标了源码位置。

## 命令用途

`lra publish <parent_task_id>` —— **放行父任务的子任务，让它们可以被认领**。

**publish 是锁操作，不是状态流转**：子任务的状态保持 `pending`（`pending` 本身就是「待认领」）。它做两件事：

1. 释放父任务对子任务的 `LOCKED_BY_PARENT` 锁（只释放 `locked_by == 父任务` 的那些）；
2. 在父任务的锁上打 `children_published = True`，**打开子任务的认领闸门**。

源码：`locks_manager.publish_children()`（`lra/locks_manager.py:138-160`）。

## 真实工作原理

### 1. 子任务的父锁是**认领父任务时**才上的，不是 split 时

`lra split` 只建任务文件与 task_list 记录，**不碰锁**。
子任务被 `LOCKED_BY_PARENT` 锁住发生在 `lra claim <父任务>` 成功的那一刻 —— 那次认领会把该父任务的**全部子任务**逐个上锁。

源码：`locks_manager.claim()`（`lra/locks_manager.py:119-129`）。

### 2. 闸门在哪：父任务被认领且没 publish 时，子任务**认领不了**

`lra claim <子任务>` 时会先看父任务的锁：父任务处于 `CLAIMED` 且 `children_published` 为假 ⇒ 直接返回 `{"error": "parent_locked", "parent": <父任务id>}`，子任务拿不到锁。

源码：`locks_manager.claim()`（`lra/locks_manager.py:92-96`）。

### 3. publish 之后，闸门**打开** —— 任何 agent 都能认领子任务

`publish_children()` 把子任务的 `LOCKED_BY_PARENT` 锁清成 `FREE`，并在父锁上置 `children_published = True`。
此后 `lra claim <子任务>` 不再被父任务的闸门拦住。

**所以「publish 之后子任务仍受父任务锁控制」是错的 —— publish 恰恰是解除这层控制的那一步。**

### 4. 前置条件：父任务必须处于 `CLAIMED`

父任务没被认领时，publish 没有可释放的父锁，命令返回 `not_claimed`（并给出可执行提示：先 `lra claim <父任务>`）。

源码：`locks_manager.publish_children()`（`lra/locks_manager.py:142-143`）。

## 输出说明

`lra publish` 会逐个子任务报告真实状态，而不是只报一个计数：

| 字段 | 含义 |
|---|---|
| `released` | 本次真正从 `LOCKED_BY_PARENT` 释放的子任务数 |
| `newly_claimable` | 本次从「父锁挡着」变成「可认领」的子任务数 |
| `already_claimable` | 本来就可认领、这次没变化的子任务数 |
| `children[]` | 每个子任务的 `status` / `lock_status` / `claimable` / `reason` |

`--json` 输出同一份信息（`lra publish <id> --json`）。

## 状态流转速查

```
lra split <父>            → 子任务建好，无锁，父任务 pending
lra claim <父>            → 父任务 CLAIMED；子任务全部 LOCKED_BY_PARENT（闸门关）
lra claim <子>            → ❌ parent_locked（闸门关着）
lra publish <父>          → 子任务父锁释放 + 父锁 children_published=True（闸门开）
lra claim <子>            → ✅ 成功（任何 agent 都行）
```

## 使用场景

### 场景1：单 agent 顺序处理子任务

```bash
lra create "Web应用开发"
lra split task_001 --count 3

lra claim task_001        # 认领父任务（子任务被父锁住，闸门关）
lra publish task_001      # 放行子任务
lra claim task_001_01     # 可认领
lra set task_001_01 in_progress
# ... 工作中 ...
lra set task_001_01 completed
```

### 场景2：多 agent 并行（推荐）

**方式1**：每个 agent 认领不同的父任务，各管各的子树。

```bash
# Agent A
lra claim task_001
lra publish task_001
lra claim task_001_01

# Agent B
lra claim task_002
lra publish task_002
lra claim task_002_01
```

**方式2**：一个 agent 备料、publish 后交由多个 agent 认领。

```bash
# Agent A：认领父任务 → 拆 → publish（闸门打开）
lra claim task_001
lra split task_001 --count 3
lra publish task_001

# Agent B / Agent C：直接认领子任务（闸门已开，无需父锁）
lra claim task_001_01
lra claim task_001_02
```

## 设计原因

1. **任务完整性**：默认让同一组子任务由一个 agent 协调处理
2. **避免冲突**：publish 前子任务锁在父任务名下，防止多个 agent 同时抢同一棵子树
3. **责任明确**：父任务拥有者对整体进度负责；publish 是一次显式的交棒动作

## 常见问题

### Q：为什么 publish 之前我认领不了子任务？

A：父任务被认领时给子任务上了父锁，认领闸门关着（`lra claim <子任务>` 返回 `parent_locked`）。先 publish 放行。

### Q：publish 之后别的 agent 能认领我的子任务吗？

A：**能**。publish 的作用就是打开闸门 —— 这正是它存在的意义。想让某个子树只由自己处理，就别 publish。

### Q：为什么 publish 说「released 0 children」？

A：说明子任务**本来就没被父锁锁住**（典型情况：子任务是在认领父任务**之后**才 split 出来的）。
但 publish 仍然会打开闸门，子任务的可认领性变了（`parent_locked` → `ok`）—— 新版输出会分别报 `released` / `newly_claimable` / `already_claimable`，并逐个列出子任务的可认领状态，不会再让你对着「0 children」猜发生了什么。

### Q：publish 会改子任务的状态吗？

A：不会。状态始终是 `pending`（待认领）。publish 只动锁。

## 相关命令

- `lra claim` - 认领任务
- `lra split` - 拆分任务
- `lra heartbeat` - 心跳续期
- `lra set` - 更新任务状态
- `lra ready` - 列出可认领的任务（publish 后子任务才会出现在这里）

## 版本信息

- 文档版本: v5.1
- 最后更新: 2026-12-03（按 issue #5 核对源码重写；旧版三处描述与实现不符）
