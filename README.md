# LRA — Long-Running Task Framework for AI Coding Agents

**Spec-driven task DAG · resumable relay runs · quality gates · self-healing — so your AI coding agent can work for hours without losing the plot.**

[![PyPI](https://img.shields.io/pypi/v/long-run-agent)](https://pypi.org/project/long-run-agent/)
[![Python](https://img.shields.io/pypi/pyversions/long-run-agent)](https://pypi.org/project/long-run-agent/)
[![CI](https://github.com/hotjp/long-run-agent/actions/workflows/test.yml/badge.svg)](https://github.com/hotjp/long-run-agent/actions/workflows/test.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Docs](https://img.shields.io/badge/docs-homepage-blue)](https://hotjp.github.io/long-run-agent/)

简体中文文档见 [README.zh-CN.md](README.zh-CN.md)。

<!-- TODO: first-screen demo GIF — `lra init` → agent picks up tasks → relay resumes after interruption. Tracked in #8 -->

## Why LRA?

AI coding agents are great at 10-minute tasks and terrible at 3-hour ones: they drift, lose context after compaction, skip verification, and die mid-run with no way to resume. LRA turns "a pile of prompts" into a **spec-driven task queue with a lifecycle**:

- **7-state task lifecycle** — draft → spec'd → claimed → done, with skip / cancel / recall exits and a `lra reset` for killed workers. No more hand-editing `task_list.json`.
- **DAG dependencies** — tasks unlock automatically when upstream completes; complex tasks auto-split into claimable subtasks.
- **Relay runs** — `lra relay` executes the queue end-to-end, resuming from breakpoints, chaining multiple tasks unattended.
- **Constitution quality gates** — non-negotiable principles + gate checks enforced on task completion; failures loop back with fix guidance instead of passing silently.
- **Self-healing** — `lra doctor` detects missing / shadowed / broken dependencies and fixes them (PEP 668-aware); task ID collisions and failed creations roll back automatically.
- **Output-limit aware** — tasks sized to the model's actual output capacity, with split recommendations.

## Quick Start

```bash
# 1. Install
pip install long-run-agent

# 2. Initialize your project (creates constitution + agent onboarding files)
cd /your/project
lra init --name "My Project"

# 3. Create your first task (auto-claims it)
lra new "Implement login flow"
```

Then just work with your agent as usual — **Claude Code, OpenClaw, OpenCode, Cursor, Trea** all pick LRA up automatically via the generated `CLAUDE.md` / `AGENTS.md` / `lra.md` onboarding files.

Commands your agent uses while working:

```bash
lra context --output-limit 8k   # fetch task context within an output budget
lra orientation                 # rebuild context after compaction (recommended)
lra status                      # project progress at a glance
lra relay --dry-run             # preview an unattended full run
```

If installation fails on Homebrew/system Python (PEP 668 externally-managed), `lra doctor --fix` or `pip install --user` sorts it out — see the [中文安装指南](README.zh-CN.md#安装).

## How It Fits Together

```text
lra new "big feature" --auto-split
        │
        ▼
 spec'd tasks (DAG) ──▶ agent claims ready task ──▶ works ──▶ constitution gates check
        │                                                        │ pass → done, downstream unlocks
        └────────────── relay executes queue unattended ◀────────┘ fail → optimizing loop with fix hints
                          (resumes after crash/kill via lra reset)
```

## Feature Map

| Area | What you get |
|------|--------------|
| Task model | Universal tasks (code / writing / data), Jinja2 templates, P0–P3 priority, DAG auto-unlock |
| Multi-agent | Hierarchical locks — strong model splits, cheap models execute in parallel |
| Lifecycle | Skip / cancel / recall (v5.3), reset stuck tasks (v5.4), dependency self-heal (v5.5) |
| Unattended | Relay relay runs with breakpoint resume and multi-task chaining (v5.1) |
| Quality | Constitution principles + 3 gate types enforced at completion (v5.0) |
| Ops | `lra doctor` runtime checkup + `--fix` self-repair, 7-stage iterative guidance (v4.1) |

## Documentation

- [Homepage & guides](https://hotjp.github.io/long-run-agent/)
- [中文文档（完整）](README.zh-CN.md)
- Constitution guide: `lra constitution --help`, or the [design doc](docs/CONSTITUTION_DESIGN.md)

## Requirements

Python 3.8+ · works on Linux / macOS / Windows. Runtime deps (`jinja2`, `pyyaml`, `filelock`) install automatically.

## Contributing

Issues and PRs welcome — pick anything labeled `good first issue`. `pip install long-run-agent[dev]` gives you the test suite (`pytest tests/ -q`).

## License

[MIT](LICENSE)
