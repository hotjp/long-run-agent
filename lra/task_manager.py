#!/usr/bin/env python3
"""
任务管理器
v3.5 - 支持 Ralph Loop 状态跟踪
"""

import functools
import json
import os
import re
import subprocess
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from lra.config import Config, SafeJson, get_agent_id

# 公开 API 只接受这两种依赖聚合方式。
# 其他值过去会同时跳过 get_ready_tasks 的 all/any 分支 → 依赖过滤被直接绕过。
VALID_DEPENDENCY_TYPES = frozenset({"all", "any"})

# 作为依赖时算"已了结"的状态。
# cancelled 视为依赖已了结（取消解锁下游）；skipped 不算。
DEP_SATISFIED_STATUSES = frozenset(
    {"completed", "truly_completed", "force_completed", "success", "finalized", "done", "cancelled"}
)

# task_list 的跨进程锁。
#
# 同一个进程里可能有多个 TaskManager 实例（CLI 内部、LocksManager、测试），
# 它们必须复用同一个 FileLock 对象，否则同进程内会自己把自己锁死。
# 跨进程则交给 filelock（POSIX 下是 flock）负责。
_TASK_LIST_LOCKS: Dict[str, Any] = {}
_TASK_LIST_LOCKS_GUARD = threading.Lock()


def _get_task_list_lock(path: str):
    key = os.path.abspath(path)
    with _TASK_LIST_LOCKS_GUARD:
        lock = _TASK_LIST_LOCKS.get(key)
        if lock is None:
            from lra.config import _import_filelock

            os.makedirs(os.path.dirname(key) or ".", exist_ok=True)
            lock = _import_filelock()(key + ".lock")
            _TASK_LIST_LOCKS[key] = lock
        return lock


def _write_transaction(method=None, *, allow_lock_import_failure=False):
    """把整个读-改-写过程放进同一把跨进程文件锁。

    只给 _save 加锁不够：读发生在锁外时，两个进程会各自基于旧快照写入，
    后写者覆盖前者（丢更新 / 丢依赖 / 分配重复 ID）。这里锁住方法全程，
    并复用进程内锁对象保证嵌套调用可重入。仅初始化和创建允许在锁依赖
    被环境遮蔽时回落，其它写操作仍必须取得文件锁。
    """

    def decorate(func):
        @functools.wraps(func)
        def wrapper(self, *args, **kwargs):
            try:
                lock = _get_task_list_lock(self.task_list_path)
            except ImportError:
                if not allow_lock_import_failure:
                    raise
                return func(self, *args, **kwargs)

            lock.acquire()
            try:
                return func(self, *args, **kwargs)
            finally:
                lock.release()

        return wrapper

    if method is None:
        return decorate
    return decorate(method)


class TaskManager:
    def __init__(self):
        self.task_list_path = Config.get_task_list_path()
        self._template_manager = None
        self._last_decomposition_suggestion = None  # 存储最后一次分解建议
        self.system_check_report = None

    @property
    def template_manager(self):
        if self._template_manager is None:
            from lra.template_manager import TemplateManager

            self._template_manager = TemplateManager()
        return self._template_manager

    def _load(self) -> Optional[Dict[str, Any]]:
        return SafeJson.read(self.task_list_path)

    def _save(self, data: Dict[str, Any]) -> bool:
        return SafeJson.write(self.task_list_path, data)

    @_write_transaction(allow_lock_import_failure=True)
    def init_project(self, name: str, template: str) -> Tuple[bool, str]:
        Config.ensure_dirs()

        config = {
            "project_name": name,
            "created_at": datetime.now().isoformat(),
            "version": "3.4.0",
            "default_template": template,
        }
        if not SafeJson.write(Config.get_config_path(), config):
            return False, "save_failed"

        task_list = {
            "project_name": name,
            "created_at": datetime.now().isoformat(),
            "tasks": [],
        }
        if not self._save(task_list):
            return False, "save_failed"
        return True, "initialized"

    def get_default_template(self) -> str:
        """获取项目默认模板"""
        config = SafeJson.read(Config.get_config_path())
        if not config:
            return "task"
        return config.get("default_template", "task")

    @_write_transaction(allow_lock_import_failure=True)
    def create(
        self,
        description: str,
        template: str = "task",
        priority: str = "P1",
        parent_id: Optional[str] = None,
        output_req: str = "8k",
        dependencies: Optional[List[str]] = None,
        deadline: Optional[str] = None,
        dependency_type: str = "all",
        variables: Optional[Dict[str, Any]] = None,
        skip_system_check: bool = False,
    ) -> Tuple[bool, Dict[str, Any]]:
        data = self._load()
        if not data:
            return False, {"error": "not_initialized"}

        # 入参校验必须发生在任何副作用（系统预检、建任务书）之前。
        # 非法 dependency_type 会让 get_ready_tasks 的两个分支都不命中 → 依赖被绕过。
        if dependency_type not in VALID_DEPENDENCY_TYPES:
            return False, {
                "error": "invalid_dependency_type",
                "dependency_type": dependency_type,
                "allowed": sorted(VALID_DEPENDENCY_TYPES),
            }

        # 依赖必须指向真实存在的任务；过去缺失依赖在创建时被当成"已满足"，
        # 而 get_ready_tasks 又把它当阻塞，两个入口给出相反结论。
        if dependencies:
            missing = self._find_missing_dependencies(dependencies, data.get("tasks", []))
            if missing:
                return False, {"error": "dependency_not_found", "missing": missing}

        # v3.3.0: 检查系统预检（除非跳过）
        if not skip_system_check:
            # 如果没有预检报告，自动创建
            if not self.has_system_check():
                self._auto_create_system_check()

            # v3.3.3: 增量模式自动降级 - 永不失败原则
            if self.is_incremental_mode():
                if not self._is_module_task(description) and not parent_id:
                    # 自动添加"-模块"后缀，而不是报错
                    adjusted_desc = f"{description}-模块"
                    # 返回调整后的描述，让 CLI 显示提示
                    return self._create_with_adjusted_desc(
                        data,
                        adjusted_desc,
                        template,
                        priority,
                        parent_id,
                        output_req,
                        dependencies,
                        deadline,
                        dependency_type,
                        variables,
                    )

        # 循环依赖检测（严重错误，保留）- 必须在创建前检测
        if dependencies:
            has_cycle, cycle_path = self._detect_cycle(dependencies)
            if has_cycle:
                return False, {"error": "cycle_dependency", "path": cycle_path}

        return self._do_create(
            data,
            description,
            template,
            priority,
            parent_id,
            output_req,
            dependencies,
            deadline,
            dependency_type,
            variables,
        )

    def _auto_create_doc_task(self, task: Dict[str, Any], variables: Dict[str, Any] = None):
        # 检查配置是否启用文档约束
        config = self._load_config()
        doc_enforcement = config.get("system_check", {}).get("doc_enforcement", "strict")

        if doc_enforcement == "disabled":
            return

        # 提取模块名
        module = self._extract_module_from_description(task["description"])
        if not module:
            return  # 无法提取模块名，不创建文档任务

        # 根据任务描述推断任务类型
        task_type = self._infer_task_type(task["description"])

        # 生成文档任务描述
        doc_templates = {
            "feat": f"更新{module}模块 README + 接口文档（需求：{task['description'][:50]}...）",
            "fix": f"更新{module}模块问题排查文档 + 修复说明（需求：{task['description'][:50]}...）",
            "refactor": f"更新{module}模块架构文档 + 依赖说明（需求：{task['description'][:50]}...）",
        }
        doc_desc = doc_templates.get(
            task_type, f"更新{module}模块文档（需求：{task['description'][:50]}...）"
        )

        # 创建文档任务
        doc_task_id = f"doc_update_{task['id'].split('_')[1]}"

        doc_task_vars = {
            "module": module,
            "update_scope": "auto",
            "user_demand": task["description"],
            **(variables or {}),
        }

        # 使用内部 create 方法，跳过系统检查
        self.create(
            description=doc_desc,
            template="doc-update",
            priority=task["priority"],
            dependencies=[task["id"]],
            dependency_type="all",
            variables=doc_task_vars,
            skip_system_check=True,
        )

    def _infer_task_type(self, description: str) -> str:
        """从任务描述推断任务类型"""
        desc_lower = description.lower()

        if any(kw in desc_lower for kw in ["bug", "修复", "fix", "错误", "问题"]):
            return "fix"
        elif any(kw in desc_lower for kw in ["重构", "refactor", "优化", "优化"]):
            return "refactor"
        elif any(kw in desc_lower for kw in ["功能", "feat", "新增", "开发", "实现"]):
            return "feat"

        return "feat"  # 默认

    def _load_config(self) -> Dict[str, Any]:
        """加载项目配置"""
        # 优先尝试读取 config.json（旧格式）
        try:
            config_path = Config.get_config_path()
            if os.path.exists(config_path):
                return SafeJson.read(config_path) or {}
        except:
            pass

        # 尝试读取 config.yaml（新格式）
        try:
            from lra.system_check import ConfigManager

            project_path = os.path.dirname(os.path.dirname(self.task_list_path))
            return ConfigManager.load_config(project_path)
        except:
            return {}

    def _get_initial_status(self, template: str) -> str:
        states = self.template_manager.get_states_for_template(template)
        return states[0] if states else "pending"

    def _detect_cycle(self, dependencies: List[str]) -> Tuple[bool, List[str]]:
        """DFS 检测循环依赖"""
        return self._detect_cycle_with(dependencies, None)

    def _detect_cycle_with(
        self, dependencies: List[str], extra_edges: Optional[Dict[str, List[str]]] = None
    ) -> Tuple[bool, List[str]]:
        """DFS 检测循环依赖。

        extra_edges: 额外的依赖边（节点 → 依赖列表），用于检测"还没落盘"的边。
        extra_edges 里的节点用给定的依赖列表，覆盖 task_list 里记录的依赖——
        lra deps add 必须在写入前就判断"加上这条边会不会成环"。
        """
        visited = set()
        rec_stack = set()
        path = []

        def dfs(node: str) -> bool:
            visited.add(node)
            rec_stack.add(node)
            path.append(node)

            for dep in self._deps_of(node, extra_edges):
                if dep not in visited:
                    if dfs(dep):
                        return True
                elif dep in rec_stack:
                    path.append(dep)
                    return True

            path.pop()
            rec_stack.remove(node)
            return False

        for dep in dependencies:
            if dep not in visited:
                if dfs(dep):
                    return True, path
        return False, []

    def _deps_of(self, node: str, extra_edges: Optional[Dict[str, List[str]]] = None) -> List[str]:
        """取节点的依赖列表：extra_edges 优先（用于检测尚未落盘的边）"""
        if extra_edges and node in extra_edges:
            return extra_edges[node]
        task = self.get(node)
        return task.get("dependencies", []) if task else []

    @staticmethod
    def _find_task(tasks: List[Dict[str, Any]], task_id: str) -> Optional[Dict[str, Any]]:
        """在已加载的任务列表里找任务（改一条依赖不用反复读盘）"""
        for t in tasks:
            if t.get("id") == task_id:
                return t
        return None

    @classmethod
    def _find_missing_dependencies(
        cls, dependencies: List[str], tasks: List[Dict[str, Any]]
    ) -> List[str]:
        """返回 dependencies 中不存在于任务列表里的 ID（保持原顺序）"""
        missing = []
        for dep_id in dependencies:
            if cls._find_task(tasks, dep_id) is None:
                missing.append(dep_id)
        return missing

    @staticmethod
    def _blocking_dependencies(
        task: Dict[str, Any], tasks: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """返回真正阻塞 task 的依赖列表。

        与 get_ready_tasks / get_blocked_tasks / get_context 共用同一口径：
        - 缺失的依赖一定阻塞（fail-closed），不能被当成已满足；
        - cancelled 视为已了结，skipped 不算；
        - 非法 dependency_type 按 "all" 处理（宁可挡住，不被绕过）。
        """
        dependencies = task.get("dependencies") or []
        if not dependencies:
            return []

        dependency_type = task.get("dependency_type", "all")
        if dependency_type not in VALID_DEPENDENCY_TYPES:
            dependency_type = "all"

        blocking: List[Dict[str, Any]] = []
        for dep_id in dependencies:
            dep_task = TaskManager._find_task(tasks, dep_id)
            if not dep_task:
                blocking.append({"id": dep_id, "reason": "task_not_found"})
                continue

            dep_status = dep_task.get("status", "pending")
            if dep_status not in DEP_SATISFIED_STATUSES:
                blocking.append(
                    {
                        "id": dep_id,
                        "status": dep_status,
                        "description": dep_task.get("description", "")[:50],
                    }
                )

        # "any"：只要有一条已满足就不再阻塞；全部未满足才阻塞。
        if dependency_type == "any" and len(blocking) < len(dependencies):
            return []
        return blocking

    @_write_transaction
    def add_dependency(
        self, child_id: str, parent_id: str, dependency_type: Optional[str] = None
    ) -> Tuple[bool, str]:
        """给子任务增加一条依赖：child 依赖 parent。

        依赖方向与 lra create --dependencies 一致（dependencies 存"我要等谁"）。
        dependency_type 为空时沿用 child 现有设置；显式传入时必须合法。
        返回 (是否成功, 错误码或 "added")。
        """
        data = self._load()
        if not data:
            return False, "not_initialized"

        tasks = data.get("tasks", [])
        child = self._find_task(tasks, child_id)
        if not child:
            return False, "child_not_found"
        if not self._find_task(tasks, parent_id):
            return False, "parent_not_found"
        if child_id == parent_id:
            return False, "self_dependency"

        if dependency_type is None:
            dependency_type = child.get("dependency_type", "all")
        if dependency_type not in VALID_DEPENDENCY_TYPES:
            return False, f"invalid_dependency_type:{dependency_type}"

        dependencies = list(child.get("dependencies", []))
        if parent_id in dependencies:
            return False, "dependency_exists"

        new_dependencies = dependencies + [parent_id]

        # 环检测：把"即将写入"的边一起算进去，口径与创建任务时一致
        has_cycle, path = self._detect_cycle_with(
            [child_id], extra_edges={child_id: new_dependencies}
        )
        if has_cycle:
            return False, "cycle_dependency:" + " -> ".join(path)

        child["dependencies"] = new_dependencies
        child["dependency_type"] = dependency_type
        child["updated_at"] = datetime.now().isoformat()

        # 依赖没满足就不能被认领：与 lra create 时置为 blocked 的口径一致
        if not self._check_dependencies_satisfied(new_dependencies, dependency_type, tasks):
            initial_status = self._get_initial_status(child.get("template", "task"))
            if child.get("status") == initial_status:
                child["status"] = "blocked"

        # 写盘走 SafeJson（临时文件 + fsync + rename），中途崩溃不会写坏 task_list
        if not self._save(data):
            return False, "save_failed"

        return True, "added"

    @_write_transaction
    def remove_dependency(self, child_id: str, parent_id: str) -> Tuple[bool, str]:
        """删除一条依赖：child 不再依赖 parent。

        返回 (是否成功, 错误码或 "removed")。
        """
        data = self._load()
        if not data:
            return False, "not_initialized"

        tasks = data.get("tasks", [])
        child = self._find_task(tasks, child_id)
        if not child:
            return False, "child_not_found"

        dependencies = list(child.get("dependencies", []))
        if parent_id not in dependencies:
            return False, "dependency_not_found"

        new_dependencies = [d for d in dependencies if d != parent_id]
        child["dependencies"] = new_dependencies
        child["updated_at"] = datetime.now().isoformat()

        # 依赖都满足了就把 blocked 的任务放回初始状态（重新可认领）
        dependency_type = child.get("dependency_type", "all")
        if child.get("status") == "blocked" and self._check_dependencies_satisfied(
            new_dependencies, dependency_type, tasks
        ):
            child["status"] = self._get_initial_status(child.get("template", "task"))

        if not self._save(data):
            return False, "save_failed"

        return True, "removed"

    def _existing_task_ids(self, data: Dict[str, Any]) -> set:
        """task_list 中已被占用的任务 ID"""
        return {t.get("id") for t in data.get("tasks", []) if t.get("id")}

    def _reserved_task_ids(self, data: Dict[str, Any]) -> set:
        """
        已被占用的 ID 集合。

        除 task_list 中的记录外，tasks/ 目录下已存在的 md 文件同样占位——
        否则新任务会覆盖历史任务书（这正是 issue #2 "ID 撞号" 的放大机制）。
        """
        used = set(self._existing_task_ids(data))
        try:
            tasks_dir = Config.get_tasks_dir()
            if os.path.isdir(tasks_dir):
                for filename in os.listdir(tasks_dir):
                    if filename.endswith(".md"):
                        used.add(filename[:-3])
        except OSError:
            pass
        return used

    def _allocate_task_id(self, data: Dict[str, Any], parent_id: Optional[str]) -> str:
        """
        分配一个不与任何存量冲突的任务 ID。

        规则：取存量中的最大序号 +1（而非"任务数量 +1"）。
        后者会在历史任务被删除后回退，导致新任务与存量撞号；
        撞号后 task_list 出现重复 ID，读取时会拿到旧任务的任务书。
        """
        used = self._reserved_task_ids(data)

        if parent_id:
            prefix = f"{parent_id}_"
            max_suffix = 0
            for t in data.get("tasks", []):
                tid = t.get("id") or ""
                if t.get("parent_id") != parent_id or not tid.startswith(prefix):
                    continue
                m = re.match(rf"^{re.escape(prefix)}(\d+)$", tid)
                if m:
                    max_suffix = max(max_suffix, int(m.group(1)))
            n = max_suffix + 1
            while f"{prefix}{n:02d}" in used:
                n += 1
            return f"{prefix}{n:02d}"

        max_num = 0
        for tid in used:
            m = re.match(r"^task_(\d+)$", tid or "")
            if m:
                max_num = max(max_num, int(m.group(1)))
        num = max_num + 1
        while f"task_{num:03d}" in used:
            num += 1
        return f"task_{num:03d}"

    def _do_create(
        self,
        data: Dict[str, Any],
        description: str,
        template: str,
        priority: str,
        parent_id: Optional[str],
        output_req: str,
        dependencies: Optional[List[str]],
        deadline: Optional[str],
        dependency_type: str,
        variables: Optional[Dict[str, Any]],
    ) -> Tuple[bool, Dict[str, Any]]:
        """执行实际的任务创建"""
        task_id = self._allocate_task_id(data, parent_id)

        # 检查依赖是否满足（用当前快照，避免读盘拿到别处的旧状态）
        initial_status = self._get_initial_status(template)
        if dependencies and not self._check_dependencies_satisfied(
            dependencies, dependency_type, data.get("tasks", [])
        ):
            initial_status = "blocked"

        task = {
            "id": task_id,
            "description": description,
            "template": template,
            "priority": priority,
            "status": initial_status,
            "parent_id": parent_id,
            "output_req": output_req,  # Deprecated: use context_hint instead
            "context_hint": output_req,  # v6.0: canonical field name
            "task_file": f"tasks/{task_id}.md",
            "created_at": datetime.now().isoformat(),
            "updated_at": datetime.now().isoformat(),
            "dependencies": dependencies or [],
            "dependency_type": dependency_type,
            "deadline": deadline,
            "ralph": {
                "iteration": 0,
                "max_iterations": 7,
                "quality_checks": {
                    "tests_passed": False,
                    "lint_passed": False,
                    "acceptance_met": False,
                },
                "issues": [],
                "optimization_history": [],
            },
        }
        # 记录创建时用的变量（requirements/acceptance/design 等），
        # 这样任务书丢失后还能原样重建（lra doctor --fix）
        if variables:
            task["variables"] = variables

        data["tasks"].append(task)
        if not self._save(data):
            data["tasks"].pop()
            return False, {"error": "save_failed", "task_id": task_id}

        # 任务书必须落盘才算创建成功。
        # 此前 create_task_file 的返回值被丢弃：模板损坏时任务留在 task_list 里却没有 md，
        # 下游只能读到别的任务的内容（issue #2 问题1）。
        try:
            ok, detail = self.template_manager.create_task_file(
                task_id, template, description, variables
            )
        except Exception as e:
            # 连 TemplateManager 初始化失败（如模板目录不可写）也要回滚，
            # 否则会留下"有元数据、无任务书"的僵尸任务
            ok, detail = False, f"template_manager_error:{type(e).__name__}: {e}"
        if not ok:
            # 回滚：不留下"有元数据、无任务书"的僵尸任务
            data["tasks"].pop()
            rollback_ok = self._save(data)
            # 缺依赖和模板损坏是两回事：前者要装包，后者要修模板，
            # 报同一个错会让用户查错方向。
            # detail 形如 "jinja2_not_installed:No module named 'jinja2'"——
            # 冒号前是错误码，冒号后是原始错误（透传，不被回滚话术掩盖）。
            error_code, _, raw_detail = detail.partition(":")
            if error_code not in ("jinja2_not_installed", "jinja2_import_failed"):
                error_code = "task_file_create_failed"
                raw_detail = detail
            result = {
                "error": error_code,
                "detail": raw_detail or detail,
                "task_id": task_id,
            }
            if not rollback_ok:
                # 回滚也没写进去：如实告知，残留需要人工/doctor 处理
                result["rollback_failed"] = True
            return False, result

        # v3.3.0: 文档任务自动绑定
        if template != "doc-update":
            self._auto_create_doc_task(task, variables)

        return True, task

    def _create_with_adjusted_desc(
        self,
        data: Dict[str, Any],
        adjusted_desc: str,
        template: str,
        priority: str,
        parent_id: Optional[str],
        output_req: str,
        dependencies: Optional[List[str]],
        deadline: Optional[str],
        dependency_type: str,
        variables: Optional[Dict[str, Any]],
    ) -> Tuple[bool, Dict[str, Any]]:
        """增量模式自动降级 - 创建调整后的任务并标记需要提示"""
        success, task = self._do_create(
            data,
            adjusted_desc,
            template,
            priority,
            parent_id,
            output_req,
            dependencies,
            deadline,
            dependency_type,
            variables,
        )

        if success:
            task["_auto_adjusted"] = True
            task["_original_desc"] = adjusted_desc[:-3]  # 移除"-模块"

        return success, task

    def get(self, task_id: str) -> Optional[Dict[str, Any]]:
        data = self._load()
        if not data:
            return None
        for t in data.get("tasks", []):
            if t.get("id") == task_id:
                return t
        return None

    def find_duplicates(self) -> Dict[str, List[Dict[str, Any]]]:
        """
        找出 task_list 中 ID 重复的记录组。

        重复 ID 是 issue #2 的核心故障模式：读取时只能命中其中一条，
        worker 因此可能拿到错误的任务书。此处只做检测，不做修改。
        """
        data = self._load()
        if not data:
            return {}
        groups: Dict[str, List[Dict[str, Any]]] = {}
        for t in data.get("tasks", []):
            tid = t.get("id")
            if tid:
                groups.setdefault(tid, []).append(t)
        return {tid: recs for tid, recs in groups.items() if len(recs) > 1}

    def get_unique(self, task_id: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """
        安全获取任务：ID 重复时返回错误，而不是静默命中其中一条。

        Returns:
            (task, None) 正常
            (None, "duplicate_task_id:<count>") ID 重复
            (None, None) 任务不存在（与"重复"区分开，由调用方按 not_found 处理）
        """
        dups = self.find_duplicates()
        if task_id in dups:
            return None, f"duplicate_task_id:{len(dups[task_id])}"
        return self.get(task_id), None

    @_write_transaction
    def update_status(self, task_id: str, status: str, force: bool = False) -> Tuple[bool, str]:
        data = self._load()
        if not data:
            return False, "not_initialized"

        for t in data.get("tasks", []):
            if t.get("id") == task_id:
                # blocked 状态只能转移到初始状态
                if t.get("status") == "blocked":
                    template = t.get("template", "task")
                    initial_state = self._get_initial_status(template)
                    if status != initial_state:
                        return False, f"blocked_can_only_go_to_{initial_state}"

                # 原有状态流转验证
                template = t.get("template", "task")
                current = t.get("status", "pending")

                # 🆕 Constitution强制验证 - 在completed状态时自动检查
                # 检查配置：enforcement 为 disabled 时跳过验证
                config = self._load_config()
                constitution_enforcement = config.get("constitution", {}).get("enforcement", "disabled")

                if status in ["completed", "truly_completed"] and not force and constitution_enforcement == "enabled":
                    constitution_result = self._validate_constitution(task_id, t, template)
                    if not constitution_result["passed"]:
                        # Constitution验证失败，自动进入optimizing状态
                        if status == "completed":
                            t["status"] = "optimizing"
                            t["updated_at"] = datetime.now().isoformat()

                            # 初始化Ralph Loop状态
                            if "ralph" not in t:
                                t["ralph"] = {
                                    "iteration": 0,
                                    "max_iterations": 7,
                                    "quality_checks": {},
                                    "issues": constitution_result.get("failures", []),
                                    "optimization_history": [],
                                }
                            else:
                                t["ralph"]["issues"] = constitution_result.get("failures", [])

                            if not self._save(data):
                                return False, "save_failed"

                            return (
                                False,
                                f"constitution_failed:{'; '.join(constitution_result.get('failures', []))}",
                            )

                # Ralph Loop 状态转换逻辑
                if not force:
                    current_real_status = self.get_real_status(task_id)

                    # completed -> optimizing (质量检查不通过)
                    if current_real_status == "completed" and status == "optimizing":
                        if not self._validate_quality_passed(t):
                            t["status"] = status
                            t["updated_at"] = datetime.now().isoformat()
                            if not self._save(data):
                                return False, "save_failed"
                            return True, status

                    # optimizing -> truly_completed (质量检查通过 + Constitution验证)
                    elif current_real_status == "optimizing" and status == "truly_completed":
                        # 🆕 先验证Constitution (如果启用)
                        if constitution_enforcement == "enabled":
                            constitution_result = self._validate_constitution(task_id, t, template)
                            if not constitution_result["passed"]:
                                # Constitution验证失败，继续迭代
                                return (
                                    False,
                                    f"constitution_failed:{'; '.join(constitution_result.get('failures', []))}",
                                )

                        # 质量检查通过
                        if self._validate_quality_passed(t):
                            t["status"] = status
                            t["updated_at"] = datetime.now().isoformat()
                            # 状态与本任务的解锁结果同一次落盘，避免"主状态成功、
                            # 下游解锁丢失"的半截事务。
                            if self._is_final_status(t, status):
                                self._unblock_dependents(task_id, data)
                            if not self._save(data):
                                return False, "save_failed"
                            return True, status

                    # optimizing -> force_completed (达到优化上限)
                    elif current_real_status == "optimizing" and status == "force_completed":
                        ralph_state = t.get("ralph", {})
                        if ralph_state.get("iteration", 0) >= ralph_state.get("max_iterations", 7):
                            # 🆕 即使强制完成，也要检查NON_NEGOTIABLE原则（如果启用）
                            if constitution_enforcement == "enabled":
                                constitution_result = self._validate_constitution(
                                    task_id, t, template, check_non_negotiable_only=True
                                )
                                if not constitution_result["passed"]:
                                    # NON_NEGOTIABLE原则不能违反
                                    return (
                                        False,
                                        f"constitution_non_negotiable_violation:{'; '.join(constitution_result.get('failures', []))}",
                                    )

                            t["status"] = status
                            t["updated_at"] = datetime.now().isoformat()
                            if self._is_final_status(t, status):
                                self._unblock_dependents(task_id, data)
                            if not self._save(data):
                                return False, "save_failed"
                            return True, status

                    # optimizing -> in_progress (修复后继续工作)
                    elif current_real_status == "optimizing" and status == "in_progress":
                        t["status"] = status
                        t["updated_at"] = datetime.now().isoformat()
                        if not self._save(data):
                            return False, "save_failed"
                        return True, status

                # 正常状态流转
                if not force and not self.template_manager.validate_transition(
                    template, current, status
                ):
                    return False, f"invalid_transition:{current}->{status}"

                t["status"] = status
                t["updated_at"] = datetime.now().isoformat()

                # 如果状态是 blocked，清理锁信息
                if status == "blocked":
                    try:
                        from lra.locks_manager import LocksManager

                        lm = LocksManager()
                        lm.release(task_id)
                    except:
                        pass  # 忽略释放锁失败的情况

                # 依赖满足检查 - 更新依赖此任务的其他任务
                # 与主状态写进同一份快照，一次落盘。
                if current == "completed" and status == self._get_initial_status(template):
                    self._reblock_dependents(task_id, data)
                elif self._is_final_status(t, status):
                    self._unblock_dependents(task_id, data)

                if not self._save(data):
                    return False, "save_failed"

                return True, status
        return False, "not_found"

    @_write_transaction
    def skip_task(self, task_id: str, reason: str = "") -> Tuple[bool, str]:
        """跳过任务：暂时不做，隐藏出 ready，但可 recall 召回。不解锁下游依赖。"""
        data = self._load()
        if not data:
            return False, "not_initialized"
        for t in data.get("tasks", []):
            if t.get("id") == task_id:
                current = t.get("status", "pending")
                if current in ("skipped", "cancelled"):
                    return False, f"already_lifecycle_state:{current}"
                t["lifecycle"] = {
                    "action": "skipped",
                    "reason": reason,
                    "at": datetime.now().isoformat(),
                    "previous_status": current,
                }
                t["status"] = "skipped"
                t["updated_at"] = datetime.now().isoformat()
                if not self._save(data):
                    return False, "save_failed"
                return True, "skipped"
        return False, "not_found"

    @_write_transaction
    def cancel_task(self, task_id: str, reason: str = "") -> Tuple[bool, str]:
        """取消任务：作废（创建错/与目标无关）。视为依赖已了结，解锁下游。仍可 recall 召回。"""
        data = self._load()
        if not data:
            return False, "not_initialized"
        tasks = data.get("tasks", [])
        for t in tasks:
            if t.get("id") == task_id:
                current = t.get("status", "pending")
                if current in ("skipped", "cancelled"):
                    return False, f"already_lifecycle_state:{current}"
                t["lifecycle"] = {
                    "action": "cancelled",
                    "reason": reason,
                    "at": datetime.now().isoformat(),
                    "previous_status": current,
                }
                t["status"] = "cancelled"
                t["updated_at"] = datetime.now().isoformat()
                # cancelled 视为依赖已了结 → 解锁依赖此任务的 blocked 任务
                # 与主状态写进同一份快照，一次落盘。
                self._unblock_dependents(task_id, data)
                if not self._save(data):
                    return False, "save_failed"
                return True, "cancelled"
        return False, "not_found"

    @_write_transaction
    def recall_task(self, task_id: str) -> Tuple[bool, str]:
        """召回：把 skipped/cancelled 任务恢复到初始状态，重新进入正常流程。

        依赖未满足时必须回到 blocked：只把存储状态改回 pending，会让
        get_context 把任务提前放进 can_take。get_ready_tasks 虽然会动态重算，
        但两条入口不能给出相反结论。
        """
        data = self._load()
        if not data:
            return False, "not_initialized"
        tasks = data.get("tasks", [])
        for t in tasks:
            if t.get("id") == task_id:
                current = t.get("status", "pending")
                if current in ("truly_completed", "force_completed") or self._is_final_status(
                    t, current
                ):
                    return False, f"invalid_state:{current}"
                if current not in ("skipped", "cancelled"):
                    return False, f"not_lifecycle_state:{current}"
                template = t.get("template", "task")
                initial = self._get_initial_status(template)
                target = initial
                if not self._check_dependencies_satisfied(
                    t.get("dependencies", []), t.get("dependency_type", "all"), tasks
                ):
                    target = "blocked"
                t["lifecycle"] = {
                    "action": "recalled",
                    "reason": "",
                    "at": datetime.now().isoformat(),
                    "previous_status": current,
                }
                t["status"] = target
                t["updated_at"] = datetime.now().isoformat()
                if not self._save(data):
                    return False, "save_failed"
                return True, target
        return False, "not_found"

    @_write_transaction
    def reset_task(self, task_id: str, reason: str = "", force: bool = False) -> Tuple[bool, str]:
        """复位任务：把卡住的任务打回初始状态，等派重做。

        专治"worker 超时被 kill，任务卡在 in_progress"——`lra set <id> pending`
        会被状态机拒绝（in_progress → pending 不是合法流转），唯一的旧办法是
        手改 task_list.json，而那在多 worker 并发写时会丢更新。

        与 update_status 的区别：
        - 绕过状态机（这是唯一允许 in_progress → pending 的入口）
        - 写审计记录（谁、何时、从什么状态、为什么）
        - 清零 Ralph 迭代上下文（新 worker 不继承死掉的 iteration 计数）
        """
        data = self._load()
        if not data:
            return False, "not_initialized"
        tasks = data.get("tasks", [])
        for t in tasks:
            if t.get("id") != task_id:
                continue

            current = t.get("status", "pending")
            if current in ("skipped", "cancelled"):
                return False, f"lifecycle_state:{current}"
            if current in ("pending", "drafting"):
                return False, "already_pending"

            template = t.get("template", "task")
            if current in ("truly_completed", "force_completed") or self._is_final_status(
                t, current
            ):
                # 已完成的任务复位=抹掉工作成果，不允许
                return False, f"invalid_state:{current}"

            initial = self._get_initial_status(template)
            # 依赖未满足就复位到 blocked，否则 get_context 会提前放行。
            target = initial
            if not self._check_dependencies_satisfied(
                t.get("dependencies", []), t.get("dependency_type", "all"), tasks
            ):
                target = "blocked"
            now = datetime.now().isoformat()

            entry = {
                "at": now,
                "previous_status": current,
                "status": target,
                "reason": reason,
                "agent": get_agent_id(),
                "forced": bool(force),
            }
            history = t.get("reset_history")
            if not isinstance(history, list):
                history = []
            history.append(entry)
            t["reset_history"] = history

            # 新 worker 不该继承死掉的迭代上下文：iteration/quality_checks 归零，
            # optimization_history 保留（那是审计痕迹，不是运行时状态）
            ralph = t.get("ralph")
            if isinstance(ralph, dict):
                ralph["iteration"] = 0
                ralph["quality_checks"] = {}
                ralph["issues"] = []

            t["status"] = target
            t["updated_at"] = now
            if not self._save(data):
                return False, "save_failed"
            return True, target
        return False, "not_found"

    def _validate_constitution(
        self,
        task_id: str,
        task: Dict[str, Any],
        template: str,
        check_non_negotiable_only: bool = False,
    ) -> Dict[str, Any]:
        """验证Constitution原则"""
        try:
            from lra.constitution import ConstitutionManager, PrincipleValidator

            manager = ConstitutionManager()
            validator = PrincipleValidator(manager)

            # 如果只检查NON_NEGOTIABLE原则
            if check_non_negotiable_only:
                principles = manager.get_non_negotiable_principles()
                all_failures = []

                for principle in principles:
                    result = validator.validate_principle(principle, task_id, task)
                    if not result.passed:
                        all_failures.extend(result.failures)

                return {"passed": len(all_failures) == 0, "failures": all_failures}

            # 完整验证
            result = validator.validate_all_principles(task_id, task, template)

            return {
                "passed": result.passed,
                "failures": result.failures,
                "warnings": result.warnings,
                "gate_results": result.gate_results,
            }

        except Exception as e:
            # Constitution验证异常，默认通过（避免阻塞）
            print(f"⚠️  Constitution验证异常: {e}")
            return {"passed": True, "failures": [], "warnings": [f"Constitution验证异常: {e}"]}

    def evaluate_constitution_gate(
        self, task_id: str, check_non_negotiable_only: bool = False
    ) -> Dict[str, Any]:
        """公开的 Constitution 门控求值入口。

        lra set <id> completed 与 lra check <id> 必须走同一套求值，
        否则 agent 会撞上"check 说过了、set 却拦下来"的自相矛盾。
        enforcement=disabled 时 set completed 根本不拦，这里也只报告不判失败。
        """
        task = self.get(task_id)
        if not task:
            return {
                "passed": False,
                "failures": ["task_not_found"],
                "warnings": [],
                "gate_results": [],
                "enforcement": "disabled",
                "enforced": False,
            }

        config = self._load_config()
        enforcement = config.get("constitution", {}).get("enforcement", "disabled")

        result = self._validate_constitution(
            task_id, task, task.get("template", "task"), check_non_negotiable_only
        )
        result["enforcement"] = enforcement
        result["enforced"] = enforcement == "enabled"
        return result

    def _is_final_status(self, task: Dict[str, Any], status: str) -> bool:
        """判断是否为终态"""
        template = task.get("template", "task")
        final_states = self._get_final_states(template)
        return status in final_states

    def _get_final_states(self, template: str) -> List[str]:
        """获取模板的终态列表"""
        try:
            transitions = self.template_manager.get_transitions_for_template(template)
            all_states = self.template_manager.get_states_for_template(template)
            return [s for s in all_states if not transitions.get(s)]
        except Exception:
            return ["completed", "success", "finalized"]

    def _check_dependencies_satisfied(
        self,
        dependencies: List[str],
        dependency_type: str = "all",
        tasks: Optional[List[Dict[str, Any]]] = None,
    ) -> bool:
        """检查依赖是否满足（fail-closed）。

        - 缺失的依赖不算已满足（过去会直接塞进 completed）；
        - 读盘异常/非法 dependency_type 一律返回 False，绝不因异常而放行；
        - tasks 可传入已加载快照，保证读-改-写事务内看到的是同一份数据。
        """
        if not dependencies:
            return True

        if dependency_type not in VALID_DEPENDENCY_TYPES:
            return False

        try:
            if tasks is None:
                data = self._load()
                if not data:
                    return False
                tasks = data.get("tasks", [])

            satisfied = 0
            for dep_id in dependencies:
                dep_task = self._find_task(tasks, dep_id)
                if not dep_task:
                    # 缺失依赖 = 未满足；不能 fail-open
                    continue

                status = dep_task.get("status", "pending")
                if status in DEP_SATISFIED_STATUSES:
                    satisfied += 1

            if dependency_type == "all":
                return satisfied == len(dependencies)
            return satisfied > 0
        except Exception:
            return False

    @_write_transaction
    def _reblock_dependents(
        self, task_id: str, data: Optional[Dict[str, Any]] = None
    ) -> bool:
        """上游返工时，重新阻塞尚未开始且依赖不再满足的任务。

        data 传入时只修改这份快照、不落盘，由调用方与主状态一起保存。
        """
        persist = data is None
        if data is None:
            data = self._load()
            if not data:
                return False

        updated = False
        tasks = data.get("tasks", [])
        for task in tasks:
            dependencies = task.get("dependencies", [])
            if task_id not in dependencies:
                continue

            template = task.get("template", "task")
            initial_state = self._get_initial_status(template)
            if task.get("status") != initial_state:
                continue

            dependency_type = task.get("dependency_type", "all")
            if not self._check_dependencies_satisfied(dependencies, dependency_type, tasks):
                task["status"] = "blocked"
                task["updated_at"] = datetime.now().isoformat()
                updated = True

        if updated and persist:
            return self._save(data)
        return True

    @_write_transaction
    def _unblock_dependents(
        self, task_id: str, data: Optional[Dict[str, Any]] = None
    ) -> bool:
        """解锁依赖此任务的其他任务。

        data 传入时只修改这份快照、不落盘，由调用方与主状态一起保存，
        避免"主状态保存成功、下游解锁保存失败"的半截事务。
        """
        try:
            persist = data is None
            if data is None:
                data = self._load()
                if not data:
                    return False

            tasks = data.get("tasks", [])
            updated = False

            for task in tasks:
                if task.get("status") != "blocked":
                    continue

                dependencies = task.get("dependencies", [])
                if task_id not in dependencies:
                    continue

                # 快照里的 task_id 状态已经被调用方改过，这里能与其它依赖一起重算
                if not self._blocking_dependencies(task, tasks):
                    template = task.get("template", "task")
                    initial_state = self._get_initial_status(template)
                    task["status"] = initial_state
                    task["updated_at"] = datetime.now().isoformat()
                    updated = True

            if updated and persist:
                if not self._save(data):
                    return False
            return True
        except Exception:
            return False

    @_write_transaction
    def check_blocked_tasks(self) -> List[str]:
        """检查并解锁所有满足条件的blocked任务"""
        unblocked: List[str] = []
        try:
            data = self._load()
            if not data:
                return []

            tasks = data.get("tasks", [])
            for task in tasks:
                if task.get("status") != "blocked":
                    continue

                if not self._blocking_dependencies(task, tasks):
                    template = task.get("template", "task")
                    initial_state = self._get_initial_status(template)
                    task["status"] = initial_state
                    task["updated_at"] = datetime.now().isoformat()
                    unblocked.append(task["id"])

            if unblocked and not self._save(data):
                # 没写进去就不能报告"已解锁"
                return []
        except Exception:
            return []

        return unblocked

    def list_all(
        self,
        status: Optional[str] = None,
        parent_id: Optional[str] = None,
        template: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        data = self._load()
        if not data:
            return []

        tasks = data.get("tasks", [])

        if status:
            tasks = [t for t in tasks if t.get("status") == status]
        if parent_id is not None:
            tasks = [t for t in tasks if t.get("parent_id") == parent_id]
        if template:
            tasks = [t for t in tasks if t.get("template") == template]

        return tasks

    def get_context(
        self, output_limit: str = "8k", include_full_desc: bool = False
    ) -> Dict[str, Any]:
        data = self._load()
        if not data:
            return {"error": "not_initialized"}

        tasks = data.get("tasks", [])
        limit_map = {"4k": 4, "8k": 8, "16k": 16, "32k": 32, "128k": 128}
        limit_num = limit_map.get(output_limit, 8)

        stats = self._calc_stats(tasks)

        can_take = []
        blocked_tasks = []
        in_progress_tasks = []

        for t in tasks:
            task_status = t.get("status", "pending")

            desc_limit = None if include_full_desc else 50
            desc = t.get("description", "")
            if desc_limit:
                desc = desc[:desc_limit]

            # blocked 状态不可领取
            if task_status == "blocked":
                blocked_tasks.append(
                    {
                        "id": t["id"],
                        "desc": desc,
                        "dependencies": t.get("dependencies", []),
                        "dependency_type": t.get("dependency_type", "all"),
                    }
                )
                continue

            states = self.template_manager.get_states_for_template(t.get("template", "task"))
            initial_state = states[0] if states else "pending"

            if task_status == initial_state:
                # 状态是初始态不代表依赖已满足：recall/reset 或旧数据可能留下
                # "pending 但依赖未完成"的记录，这里必须与 get_ready_tasks 同口径。
                blocking = self._blocking_dependencies(t, tasks)
                if blocking:
                    blocked_tasks.append(
                        {
                            "id": t["id"],
                            "desc": desc,
                            "dependencies": t.get("dependencies", []),
                            "dependency_type": t.get("dependency_type", "all"),
                            "blocked_by": blocking,
                        }
                    )
                    continue

                req = t.get("output_req", "8k")
                req_num = limit_map.get(req, 8)

                if req_num <= limit_num:
                    can_take.append(
                        {
                            "id": t["id"],
                            "desc": desc,
                            "template": t.get("template", "task"),
                            "output_req": req,
                            "priority": t.get("priority", "P1"),
                            "deadline": t.get("deadline"),
                            "dependencies": t.get("dependencies", []),
                        }
                    )
            elif task_status == "in_progress":
                in_progress_tasks.append(
                    {
                        "id": t["id"],
                        "desc": desc,
                        "template": t.get("template", "task"),
                        "priority": t.get("priority", "P1"),
                    }
                )

        # 按优先级排序
        priority_order = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
        can_take.sort(key=lambda x: priority_order.get(x.get("priority", "P1"), 1))

        result = {
            "project": data.get("project_name", ""),
            "stats": stats,
            "can_take": can_take,
        }

        if in_progress_tasks:
            result["in_progress"] = in_progress_tasks

        if blocked_tasks:
            result["blocked"] = blocked_tasks

        if can_take:
            result["next"] = can_take[0]["id"]

        return result

    def _calc_stats(self, tasks: List[Dict]) -> Dict[str, int]:
        stats = {"total": len(tasks)}

        for t in tasks:
            status = t.get("status", "pending")
            stats[status] = stats.get(status, 0) + 1

        return stats

    def split_task(
        self, task_id: str, split_plan: List[Dict[str, Any]] = None
    ) -> Tuple[bool, Dict[str, Any]]:
        parent = self.get(task_id)
        if not parent:
            return False, {"error": "not_found"}

        if not split_plan:
            return False, {"error": "no_split_plan", "hint": "provide split_plan"}

        created = []
        for i, item in enumerate(split_plan):
            if isinstance(item, str):
                desc = item
                output_req = "8k"
                details = {}
            elif isinstance(item, dict):
                desc = item.get("desc", f"Part {i + 1}")
                output_req = item.get("output_req", "8k")
                details = {
                    "requirements": item.get("requirements", ""),
                    "acceptance": item.get("acceptance", []),
                    "deliverables": item.get("deliverables", []),
                }
                details = {k: v for k, v in details.items() if v}
            else:
                desc = f"Part {i + 1}"
                output_req = "8k"
                details = {}

            success, result = self.create(
                description=desc,
                template=parent.get("template", "task"),
                priority=parent.get("priority", "P1"),
                parent_id=task_id,
                output_req=output_req,
                variables=details if details else None,
            )
            if success:
                created.append(result)

        return True, {"parent": task_id, "created": len(created), "tasks": created}

    def get_summary(self, task_id: str) -> Optional[Dict[str, Any]]:
        task = self.get(task_id)
        if not task:
            return None

        return {
            "id": task["id"],
            "status": task.get("status", "pending"),
            "priority": task.get("priority", "P1"),
            "template": task.get("template", "task"),
            "desc": task.get("description", "")[:100],
            "output_req": task.get("output_req", "8k"),
            "task_file": task.get("task_file", ""),
            "parent_id": task.get("parent_id"),
        }

    def show(self, task_id: str) -> Optional[Dict[str, Any]]:
        task = self.get(task_id)
        if not task:
            return None

        return {
            "id": task["id"],
            "status": task.get("status", "pending"),
            "priority": task.get("priority", "P1"),
            "template": task.get("template", "task"),
            "desc": task.get("description", ""),
            "output_req": task.get("output_req", "8k"),
            "parent_id": task.get("parent_id"),
            "task_file": task.get("task_file", ""),
            "created_at": task.get("created_at", ""),
            "updated_at": task.get("updated_at", ""),
        }

    @_write_transaction
    def delete(self, task_id: str) -> bool:
        data = self._load()
        if not data:
            return False

        tasks = data.get("tasks", [])
        for i, t in enumerate(tasks):
            if t.get("id") == task_id:
                tasks.pop(i)
                return self._save(data)
        return False

    def get_children(self, task_id: str) -> List[Dict[str, Any]]:
        return self.list_all(parent_id=task_id)

    def get_parent(self, task_id: str) -> Optional[Dict[str, Any]]:
        task = self.get(task_id)
        if not task or not task.get("parent_id"):
            return None
        return self.get(task["parent_id"])

    # ========== v3.3.0 新增方法：系统预检集成 ==========

    def _load_system_check_report(self) -> Optional[Dict[str, Any]]:
        """加载系统预检报告"""
        if self.system_check_report:
            return self.system_check_report

        report_path = os.path.join(
            os.path.dirname(self.task_list_path), "reports", "sys_check_001.json"
        )

        if os.path.exists(report_path):
            try:
                import json

                with open(report_path, encoding="utf-8") as f:
                    self.system_check_report = json.load(f)
                return self.system_check_report
            except:
                pass
        return None

    def has_system_check(self) -> bool:
        """检查是否有预检报告"""
        return self._load_system_check_report() is not None

    def is_incremental_mode(self) -> bool:
        """检查是否为增量模式"""
        report = self._load_system_check_report()
        if not report:
            return False
        return report.get("decision") == "incremental"

    def get_system_check_report(self) -> Optional[Dict[str, Any]]:
        """获取预检报告"""
        return self._load_system_check_report()

    def _extract_module_from_description(self, description: str) -> Optional[str]:
        """从任务描述中提取模块名（简单实现）"""
        # 简单匹配：查找"模块"、"module"等关键词
        import re

        patterns = [
            r"([a-zA-Z_]+) 模块",
            r"模块 ([a-zA-Z_]+)",
            r"([a-zA-Z_]+) module",
            r"module ([a-zA-Z_]+)",
        ]

        for pattern in patterns:
            match = re.search(pattern, description, re.IGNORECASE)
            if match:
                return match.group(1)
        return None

    def _is_module_task(self, description: str) -> bool:
        """检查是否是模块级任务"""
        module = self._extract_module_from_description(description)
        return module is not None

    def _auto_create_system_check(self):
        """自动创建系统预检任务"""
        try:
            from lra.system_check import SystemCheckTask

            project_path = os.path.dirname(os.path.dirname(self.task_list_path))
            checker = SystemCheckTask(project_path=project_path)
            checker.run()

            self.system_check_report = checker.get_report()
        except Exception as e:
            # 如果失败，创建一个默认的全量模式报告
            self.system_check_report = {
                "decision": "full",
                "reason": f"预检失败：{str(e)}",
            }

    @_write_transaction
    def recover_task_list(self) -> Tuple[bool, Dict[str, Any]]:
        """从 tasks/目录恢复任务列表"""
        import re

        tasks_dir = Config.get_tasks_dir()
        if not os.path.exists(tasks_dir):
            return False, {"error": "tasks_dir_not_found"}

        task_files = [f for f in os.listdir(tasks_dir) if f.endswith(".md")]
        if not task_files:
            return False, {"error": "no_task_files_found"}

        data = self._load()
        if not data:
            # 尝试从多个来源推断项目名称
            project_name = "unknown"

            # 1. 尝试从配置文件中读取
            try:
                config = self._load_config()
                if config:
                    project_name = config.get("project_name", "unknown")
            except:
                pass

            # 2. 如果配置文件中没有，尝试从 git 仓库推断
            if project_name == "unknown":
                try:
                    result = subprocess.run(
                        ["git", "remote", "get-url", "origin"],
                        capture_output=True,
                        text=True, encoding="utf-8", errors="replace",
                        timeout=2,
                    )
                    if result.returncode == 0 and result.stdout.strip():
                        # 从 git URL 中提取项目名
                        git_url = result.stdout.strip()
                        # 支持 https://github.com/user/repo.git 和 git@github.com:user/repo.git
                        parts = git_url.replace(":", "/").replace(".git", "").split("/")
                        if len(parts) >= 2:
                            project_name = parts[-1]
                except:
                    pass

            # 3. 尝试从 package.json 读取
            if project_name == "unknown":
                try:
                    package_json = os.path.join(os.getcwd(), "package.json")
                    if os.path.exists(package_json):
                        with open(package_json, encoding="utf-8") as f:
                            pkg = json.load(f)
                            project_name = pkg.get("name", "unknown")
                except:
                    pass

            # 4. 尝试从 pyproject.toml 读取
            if project_name == "unknown":
                try:
                    pyproject_toml = os.path.join(os.getcwd(), "pyproject.toml")
                    if os.path.exists(pyproject_toml):
                        # 简单解析 TOML（避免依赖 toml 库）
                        with open(pyproject_toml, encoding="utf-8") as f:
                            content = f.read()
                            # 查找 name = "xxx" 或 name = 'xxx'
                            import re

                            match = re.search(r'name\s*=\s*["\']([^"\']+)["\']', content)
                            if match:
                                project_name = match.group(1)
                except:
                    pass

            # 5. 最后从目录名推断
            if project_name == "unknown":
                try:
                    project_name = os.path.basename(os.getcwd()) or "unknown"
                except:
                    pass

            data = {
                "project_name": project_name,
                "created_at": datetime.now().isoformat(),
                "tasks": [],
            }

        existing_ids = {t.get("id") for t in data.get("tasks", [])}
        recovered = []

        for filename in sorted(task_files):
            task_id = filename[:-3]
            if task_id in existing_ids:
                continue

            task_path = os.path.join(tasks_dir, filename)
            try:
                file_stat = os.stat(task_path)
                created_time = datetime.fromtimestamp(file_stat.st_ctime).isoformat()
                modified_time = datetime.fromtimestamp(file_stat.st_mtime).isoformat()

                with open(task_path, encoding="utf-8") as f:
                    content = f.read()

                description = self._extract_description_from_file(content)
                template = self._extract_template_from_file(content) or "task"

                task = {
                    "id": task_id,
                    "description": description or f"Recovered task: {task_id}",
                    "template": template,
                    "priority": "P1",
                    "status": "pending",
                    "parent_id": None,
                    "output_req": "8k",
                    "task_file": f"tasks/{task_id}.md",
                    "created_at": created_time,
                    "updated_at": modified_time,
                    "dependencies": [],
                    "dependency_type": "all",
                    "deadline": None,
                }

                data["tasks"].append(task)
                recovered.append(task_id)

            except Exception as e:
                recovered.append(f"{task_id}: {str(e)}")

        if not self._save(data):
            return False, {"error": "save_failed", "recovered_tasks": recovered}
        return True, {
            "recovered_count": len(recovered),
            "recovered_tasks": recovered,
        }

    def _extract_description_from_file(self, content: str) -> Optional[str]:
        """从任务文件中提取描述"""
        import re

        match = re.search(r"## 描述\s*\n\s*\n(.+?)(?=\n\n##|\Z)", content, re.MULTILINE)
        if match:
            return match.group(1).strip()
        return None

    def _extract_template_from_file(self, content: str) -> Optional[str]:
        """从任务文件中提取模板类型"""
        import re

        match = re.search(r"## 模板\s*\n\s*\n(.+?)(?=\n\n##|\Z)", content, re.MULTILINE)
        if match:
            return match.group(1).strip()
        return None

    def detect_project_state(self) -> Dict[str, Any]:
        """检测项目当前状态"""
        result = {
            "initialized": False,
            "has_task_list": False,
            "has_task_files": False,
            "task_count": 0,
            "pending_count": 0,
            "in_progress_count": 0,
            "needs_recovery": False,
            "state": "unknown",
        }

        # 检测 1: 是否已初始化
        if os.path.exists(Config.get_metadata_dir()):
            result["initialized"] = True

        # 检测 2: task_list.json 是否存在且有效
        task_list_path = Config.get_task_list_path()
        if os.path.exists(task_list_path):
            task_list = self._load()
            if task_list and task_list.get("tasks"):
                result["has_task_list"] = True
                result["task_count"] = len(task_list["tasks"])

                # 统计状态
                for t in task_list["tasks"]:
                    status = t.get("status", "pending")
                    if status == "pending":
                        result["pending_count"] += 1
                    elif status == "in_progress":
                        result["in_progress_count"] += 1
            elif task_list:
                # task_list.json 存在但 tasks 为空
                result["has_task_list"] = True
                result["task_count"] = 0
        else:
            # task_list.json 不存在
            result["has_task_list"] = False

        # 检测 3: tasks/ 目录是否有文件
        tasks_dir = Config.get_tasks_dir()
        if os.path.exists(tasks_dir):
            try:
                task_files = [f for f in os.listdir(tasks_dir) if f.endswith(".md")]
                if task_files:
                    result["has_task_files"] = True

                    # 需要恢复：有任务文件但 task_list 为空
                    if not result["has_task_list"]:
                        result["needs_recovery"] = True
            except:
                pass

        # 判断状态
        if not result["initialized"]:
            result["state"] = "new_project"
        elif not result["has_task_list"]:
            # .long-run-agent 存在但 task_list.json 不存在
            if result["has_task_files"]:
                result["state"] = "needs_recovery"
                result["needs_recovery"] = True
            else:
                # 部分初始化，需要重新 init
                result["state"] = "partial_init"
        elif result["needs_recovery"]:
            result["state"] = "needs_recovery"
        elif result["pending_count"] > 0:
            result["state"] = "has_pending_tasks"
        elif result["has_task_list"]:
            result["state"] = "initialized"

        return result

    # ========== v3.5 Ralph Loop 状态管理方法 ==========

    def get_ralph_state(self, task_id: str) -> Optional[Dict[str, Any]]:
        """获取任务的 Ralph 状态"""
        task = self.get(task_id)
        if not task:
            return None

        return task.get(
            "ralph",
            {
                "iteration": 0,
                "max_iterations": 7,
                "quality_checks": {
                    "tests_passed": False,
                    "lint_passed": False,
                    "acceptance_met": False,
                },
                "issues": [],
                "optimization_history": [],
            },
        )

    @_write_transaction
    def update_ralph_state(self, task_id: str, ralph_state: Dict[str, Any]) -> Tuple[bool, str]:
        """更新任务的 Ralph 状态"""
        data = self._load()
        if not data:
            return False, "not_initialized"

        for t in data.get("tasks", []):
            if t.get("id") == task_id:
                existing_ralph = t.get("ralph", {})
                existing_ralph.update(ralph_state)
                t["ralph"] = existing_ralph
                t["updated_at"] = datetime.now().isoformat()
                if not self._save(data):
                    return False, "save_failed"
                return True, "updated"

        return False, "not_found"

    def get_available_transitions(self, task_id: str) -> List[str]:
        """
        获取任务的所有可用状态转换。

        统一返回模板状态转换和 Ralph Loop 状态转换。
        这是 CLI 和其他组件获取转换规则的标准入口。

        Returns:
            可用目标状态列表，如 ["in_progress", "completed"]
        """
        task = self.get(task_id)
        if not task:
            return []

        template = task.get("template", "task")
        current_status = task.get("status", "pending")

        # Ralph Loop 状态有特殊转换规则
        ralph_states = {"optimizing", "truly_completed", "force_completed"}

        if current_status in ralph_states:
            # 从 Ralph Loop 状态只能转换到特定目标
            if current_status == "optimizing":
                return ["in_progress", "truly_completed", "force_completed"]
            else:
                # truly_completed 和 force_completed 是终态
                return []

        # Ralph Loop: 仅质量检查未通过时可以进入 optimizing
        if current_status == "completed":
            return [] if self._validate_quality_passed(task) else ["optimizing"]

        # 正常模板状态转换
        transitions = self.template_manager.get_transitions_for_template(template)
        return transitions.get(current_status, [])

    @_write_transaction
    def increment_iteration(self, task_id: str) -> Tuple[bool, int]:
        """增加迭代计数，返回新的迭代次数，并自动更新当前阶段"""
        data = self._load()
        if not data:
            return False, 0

        for t in data.get("tasks", []):
            if t.get("id") == task_id:
                ralph = t.get("ralph", {})
                current_iteration = ralph.get("iteration", 0)
                max_iterations = ralph.get("max_iterations", 7)

                if current_iteration >= max_iterations:
                    return False, current_iteration

                new_iteration = current_iteration + 1
                ralph["iteration"] = new_iteration
                t["ralph"] = ralph
                t["updated_at"] = datetime.now().isoformat()
                if not self._save(data):
                    return False, current_iteration

                self.update_iteration_stage(task_id)

                return True, new_iteration

        return False, 0

    def run_iteration_gates(self, task_id: str, iteration: int) -> Dict[str, Any]:
        """运行迭代阶段门禁，返回检查结果"""
        from lra.constitution import ConstitutionManager, GateEvaluator

        task = self.get(task_id)
        if not task:
            return {"passed": True, "gates": []}

        # 检查Constitution enforcement设置 - 如果禁用则跳过迭代门禁
        config = self._load_config()
        constitution_enforcement = config.get("constitution", {}).get("enforcement", "disabled")
        if constitution_enforcement == "disabled":
            return {"passed": True, "gates": []}

        manager = ConstitutionManager()
        evaluator = GateEvaluator()

        gates = manager.get_iteration_gates(iteration)
        if not gates:
            return {"passed": True, "gates": []}

        gate_results = []
        all_passed = True

        for gate in gates:
            result = evaluator.evaluate_gate(gate, task_id, task)
            gate_results.append(
                {
                    "name": gate.get("name", "unnamed"),
                    "passed": result.passed,
                    "description": gate.get("description", ""),
                    "output": result.output,
                }
            )
            if not result.passed and gate.get("required", False):
                all_passed = False

        return {"passed": all_passed, "gates": gate_results}

    @_write_transaction
    def record_quality_check(self, task_id: str, checks: Dict[str, bool]) -> Tuple[bool, str]:
        """记录质量检查结果"""
        data = self._load()
        if not data:
            return False, "not_initialized"

        for t in data.get("tasks", []):
            if t.get("id") == task_id:
                ralph = t.get("ralph", {})
                quality_checks = ralph.get("quality_checks", {})
                quality_checks.update(checks)
                ralph["quality_checks"] = quality_checks
                t["ralph"] = ralph
                t["updated_at"] = datetime.now().isoformat()
                if not self._save(data):
                    return False, "save_failed"
                return True, "updated"

        return False, "not_found"

    @_write_transaction
    def add_optimization_history(self, task_id: str, entry: Dict[str, Any]) -> Tuple[bool, str]:
        """添加优化历史记录"""
        data = self._load()
        if not data:
            return False, "not_initialized"

        for t in data.get("tasks", []):
            if t.get("id") == task_id:
                ralph = t.get("ralph", {})
                optimization_history = ralph.get("optimization_history", [])

                if "timestamp" not in entry:
                    entry["timestamp"] = datetime.now().isoformat()

                optimization_history.append(entry)
                ralph["optimization_history"] = optimization_history
                t["ralph"] = ralph
                t["updated_at"] = datetime.now().isoformat()
                if not self._save(data):
                    return False, "save_failed"
                return True, "added"

        return False, "not_found"

    @_write_transaction
    def record_gate_results(self, task_id: str, stage: int, gate_result: Dict[str, Any]) -> Tuple[bool, str]:
        """Record Constitution gate results for a stage."""
        data = self._load()
        if not data:
            return False, "not_initialized"

        for t in data.get("tasks", []):
            if t.get("id") == task_id:
                ralph = t.get("ralph", {})
                gate_results = ralph.get("gate_results", [])
                gate_results.append(
                    {
                        "stage": stage,
                        "passed": gate_result.get("passed", False),
                        "gates": gate_result.get("gates", []),
                        "timestamp": datetime.now().isoformat(),
                    }
                )
                ralph["gate_results"] = gate_results
                t["ralph"] = ralph
                t["updated_at"] = datetime.now().isoformat()
                if not self._save(data):
                    return False, "save_failed"
                return True, "recorded"

        return False, "not_found"

    @_write_transaction
    def add_ralph_issue(
        self, task_id: str, issue_type: str, message: str, round_num: int = None
    ) -> Tuple[bool, str]:
        """添加 Ralph 问题记录"""
        data = self._load()
        if not data:
            return False, "not_initialized"

        for t in data.get("tasks", []):
            if t.get("id") == task_id:
                ralph = t.get("ralph", {})
                issues = ralph.get("issues", [])

                if round_num is None:
                    round_num = ralph.get("iteration", 1)

                issue_entry = {
                    "round": round_num,
                    "type": issue_type,
                    "message": message,
                    "timestamp": datetime.now().isoformat(),
                }

                issues.append(issue_entry)
                ralph["issues"] = issues
                t["ralph"] = ralph
                t["updated_at"] = datetime.now().isoformat()
                if not self._save(data):
                    return False, "save_failed"
                return True, "added"

        return False, "not_found"

    def get_real_status(self, task_id: str) -> str:
        """
        获取任务的真实状态

        状态分类：
        - pending/in_progress: 正常状态
        - completed: 第一次完成（待质量检查）
        - optimizing: 优化循环中
        - truly_completed: 质量检查通过
        - force_completed: 达到优化上限强制完成
        """
        task = self.get(task_id)
        if not task:
            return "not_found"

        status = task.get("status", "pending")

        if status == "completed":
            ralph = task.get("ralph", {})
            iteration = ralph.get("iteration", 0)

            if iteration > 0:
                if self._validate_quality_passed(task):
                    return "truly_completed"
                else:
                    return "completed"

        return status

    def _validate_quality_passed(self, task: Dict[str, Any]) -> bool:
        """验证质量检查是否全部通过"""
        ralph = task.get("ralph", {})
        quality_checks = ralph.get("quality_checks", {})

        tests_passed = quality_checks.get("tests_passed", False)
        lint_passed = quality_checks.get("lint_passed", False)
        acceptance_met = quality_checks.get("acceptance_met", False)

        return tests_passed and lint_passed and acceptance_met

    @_write_transaction
    def set_max_iterations(self, task_id: str, max_iterations: int) -> Tuple[bool, str]:
        """设置最大迭代次数"""
        data = self._load()
        if not data:
            return False, "not_initialized"

        for t in data.get("tasks", []):
            if t.get("id") == task_id:
                ralph = t.get("ralph", {})
                ralph["max_iterations"] = max_iterations
                t["ralph"] = ralph
                t["updated_at"] = datetime.now().isoformat()
                if not self._save(data):
                    return False, "save_failed"
                return True, "updated"

        return False, "not_found"

    def can_continue_optimization(self, task_id: str) -> bool:
        """检查任务是否可以继续优化"""
        task = self.get(task_id)
        if not task:
            return False

        ralph = task.get("ralph", {})
        iteration = ralph.get("iteration", 0)
        max_iterations = ralph.get("max_iterations", 7)

        return iteration < max_iterations

    def get_optimization_summary(self, task_id: str) -> Optional[Dict[str, Any]]:
        """获取优化摘要"""
        task = self.get(task_id)
        if not task:
            return None

        ralph = task.get("ralph", {})
        quality_checks = ralph.get("quality_checks", {})
        issues = ralph.get("issues", [])
        optimization_history = ralph.get("optimization_history", [])

        issue_types = {}
        for issue in issues:
            issue_type = issue.get("type", "unknown")
            issue_types[issue_type] = issue_types.get(issue_type, 0) + 1

        return {
            "iteration": ralph.get("iteration", 0),
            "max_iterations": ralph.get("max_iterations", 7),
            "total_issues": len(issues),
            "issue_types": issue_types,
            "optimization_count": len(optimization_history),
            "quality_status": {
                "tests": "passed" if quality_checks.get("tests_passed") else "failed",
                "lint": "passed" if quality_checks.get("lint_passed") else "failed",
                "acceptance": "met" if quality_checks.get("acceptance_met") else "not_met",
            },
            "can_continue": self.can_continue_optimization(task_id),
            "real_status": self.get_real_status(task_id),
        }

    def get_iteration_stage(self, task_id: str, iteration: int = None) -> Optional[Dict[str, Any]]:
        """
        获取任务的当前迭代阶段配置

        参数:
            task_id: 任务ID
            iteration: 迭代次数（可选，默认使用任务的当前迭代）

        返回:
            迭代阶段配置字典，包含:
            - iteration: 迭代次数
            - name: 阶段名称
            - focus: 重点列表
            - priority_checks: 优先检查项
            - ignore_checks: 忽略检查项
            - suggestion: 阶段建议
            - safety_checks: 安全检查（可选）
        """
        task = self.get(task_id)
        if not task:
            return None

        if iteration is None:
            ralph = task.get("ralph", {})
            iteration = ralph.get("iteration", 1)

        template_name = task.get("template", "task")

        stages = self.template_manager.load_iteration_stages(template_name)

        for stage in stages:
            if stage.get("iteration") == iteration:
                return stage

        return stages[-1] if stages else None

    @_write_transaction
    def update_iteration_stage(self, task_id: str) -> Tuple[bool, str]:
        """
        更新任务的当前迭代阶段到 ralph.current_stage 字段

        参数:
            task_id: 任务ID

        返回:
            (是否成功, 消息)
        """
        task = self.get(task_id)
        if not task:
            return False, "task_not_found"

        ralph = task.get("ralph", {})
        iteration = ralph.get("iteration", 1)

        stage = self.get_iteration_stage(task_id, iteration)
        if not stage:
            return False, "stage_not_found"

        ralph["current_stage"] = stage

        data = self._load()
        if not data:
            return False, "not_initialized"
        for t in data.get("tasks", []):
            if t.get("id") == task_id:
                t["ralph"] = ralph
                t["updated_at"] = datetime.now().isoformat()
                if not self._save(data):
                    return False, "save_failed"
                return True, "updated"

        return False, "not_found"

    def get_stage_suggestion(self, task_id: str) -> str:
        """
        获取当前阶段建议文本（格式化后）

        返回格式化的建议文本，包含:
        - 阶段名称
        - 迭代进度
        - 重点列表
        - 详细建议
        """
        task = self.get(task_id)
        if not task:
            return ""

        ralph = task.get("ralph", {})
        iteration = ralph.get("iteration", 1)
        max_iterations = ralph.get("max_iterations", 7)

        stage = ralph.get("current_stage") or self.get_iteration_stage(task_id)
        if not stage:
            return ""

        output = []
        output.append(f"\n📌 当前迭代: {iteration}/{max_iterations}")
        output.append(f"阶段: {stage.get('name', '未知阶段')}\n")

        focus_list = stage.get("focus", [])
        if focus_list:
            output.append("🎯 本次重点:")
            for item in focus_list:
                output.append(f"   • {item}")

        suggestion = stage.get("suggestion", "")
        if suggestion:
            output.append(f"\n{suggestion}")

        return "\n".join(output)

    def check_stage_stuck(self, task_id: str, threshold: int = 3) -> Tuple[bool, int]:
        """
        检查任务是否在当前阶段卡住

        参数:
            task_id: 任务ID
            threshold: 阈值（同一阶段超过多少次算卡住）

        返回:
            (是否卡住, 在当前阶段停留次数)

        逻辑:
        - 检查 optimization_history 中最近几次的 iteration 值
        - 如果连续 threshold 次迭代 iteration 值相同，则认为卡住
        """
        task = self.get(task_id)
        if not task:
            return False, 0

        ralph = task.get("ralph", {})
        history = ralph.get("optimization_history", [])

        if len(history) < threshold:
            return False, len(history)

        recent = history[-threshold:]

        iterations = [h.get("iteration") for h in recent]

        if len(set(iterations)) == 1:
            return True, threshold

        return False, 0

    def can_complete_early(self, task_id: str) -> Tuple[bool, Dict[str, Any]]:
        """
        检查任务是否可以提前完成

        参数:
            task_id: 任务ID

        返回:
            (是否可以提前完成, 详情)

        判断逻辑:
            1. 检查所有 required 的质量检查是否通过
            2. 如果全部通过，返回 True
            3. 否则返回 False 和未通过的检查项
        """
        task = self.get(task_id)
        if not task:
            return False, {"error": "task_not_found"}

        ralph = task.get("ralph", {})
        quality_checks = ralph.get("quality_checks", {})

        template_name = task.get("template", "task")
        stages = self.template_manager.load_iteration_stages(template_name)

        iteration = ralph.get("iteration", 1)
        max_iterations = ralph.get("max_iterations", 7)

        current_stage = self.get_iteration_stage(task_id, iteration)
        if not current_stage:
            return False, {"error": "stage_not_found"}

        priority_checks = current_stage.get("priority_checks", [])

        check_mapping = {
            "test": "tests_passed",
            "test_pass": "tests_passed",
            "tests_passed": "tests_passed",
            "lint": "lint_passed",
            "lint_pass": "lint_passed",
            "lint_passed": "lint_passed",
            "acceptance": "acceptance_met",
            "acceptance_met": "acceptance_met",
            "syntax_valid": "tests_passed",
            "goal_understood": "acceptance_met",
            "criteria_defined": "acceptance_met",
            "plan_created": "acceptance_met",
            "core_functional": "tests_passed",
            "basic_usable": "tests_passed",
            "correctness_verified": "tests_passed",
            "features_complete": "acceptance_met",
            "edge_cases_handled": "tests_passed",
            "completeness": "acceptance_met",
            "quality_improved": "lint_passed",
            "issues_resolved": "tests_passed",
            "performance_optimized": "tests_passed",
            "structure_improved": "lint_passed",
            "details_polished": "lint_passed",
            "fully_tested": "tests_passed",
            "reliability_verified": "tests_passed",
            "completeness_confirmed": "acceptance_met",
            "documentation_complete": "acceptance_met",
            "final_check_passed": "tests_passed",
            "delivery_ready": "acceptance_met",
            "test_coverage": "tests_passed",
            "edge_cases": "tests_passed",
            "type_check": "lint_passed",
            "performance": "tests_passed",
            "memory_usage": "tests_passed",
            "code_duplication": "lint_passed",
            "design_pattern": "lint_passed",
            "integration_test": "tests_passed",
            "performance_test": "tests_passed",
            "edge_case_test": "tests_passed",
            "documentation": "acceptance_met",
            "code_review": "lint_passed",
        }

        failed_required = []
        passed_required = []

        for check_type in priority_checks:
            quality_key = check_mapping.get(check_type, check_type)
            if not quality_checks.get(quality_key, False):
                failed_required.append(check_type)
            else:
                passed_required.append(check_type)

        can_complete = len(failed_required) == 0

        return can_complete, {
            "can_complete": can_complete,
            "failed_required": failed_required,
            "passed_required": passed_required,
            "all_quality_checks": quality_checks,
            "iteration": iteration,
            "max_iterations": max_iterations,
            "priority_checks": priority_checks,
        }

    @_write_transaction
    def suggest_decomposition(self, task_id: str) -> Tuple[bool, Dict[str, Any]]:
        """
        分析任务并建议如何拆分成子任务

        Returns:
            (success, {
                "task_id": ...,
                "description": ...,
                "requirements_tokens": ...,
                "estimated_complexity": "low"|"medium"|"high",
                "suggested_count": N,
                "subtasks": [
                    {"desc": "...", "output_req": "...", "requirements": "...", "acceptance": [], "deliverables": []},
                    ...
                ]
            })
        """
        task = self.get(task_id)
        if not task:
            return False, {"error": "not_found"}

        # 读取任务文件获取详细信息
        task_dir = Config.get_tasks_dir()
        task_path = os.path.join(task_dir, f"{task_id}.md")

        requirements_text = ""
        acceptance_criteria = []
        deliverables = []

        if os.path.exists(task_path):
            try:
                with open(task_path, encoding="utf-8") as f:
                    content = f.read()

                # 提取 requirements
                req_match = (
                    content.split("## 需求 (requirements)")[1].split("##")[0]
                    if "## 需求" in content
                    else ""
                )
                if not req_match:
                    req_match = (
                        content.split("## requirements")[1].split("##")[0]
                        if "## requirements" in content.lower()
                        else ""
                    )
                requirements_text = req_match.strip()

                # 提取 acceptance
                acc_match = (
                    content.split("## 验收标准 (acceptance)")[1].split("##")[0]
                    if "## 验收标准" in content
                    else ""
                )
                if not acc_match:
                    acc_match = (
                        content.split("## acceptance")[1].split("##")[0]
                        if "## acceptance" in content.lower()
                        else ""
                    )
                acceptance_criteria = [
                    line.strip() for line in acc_match.split("\n") if line.strip().startswith("- ")
                ]
            except:
                pass

        # 分析复杂度
        desc = task.get("description", "")
        template = task.get("template", "task")
        output_req = task.get("output_req", "8k")

        # 粗略估算 tokens (约4字符/token)
        req_tokens = len(requirements_text) // 4 if requirements_text else len(desc) // 4

        # 复杂度关键词
        complexity_keywords = {
            "high": [
                "api",
                "数据库",
                "auth",
                "登录",
                "支付",
                "webhook",
                "中间件",
                "缓存",
                "队列",
                "并发",
                "分布式",
                "微服务",
            ],
            "medium": [
                "crud",
                "表单",
                "列表",
                "搜索",
                "导出",
                "导入",
                "验证",
                "配置",
                "上传",
                "下载",
            ],
        }

        complexity = "low"
        for kw in complexity_keywords["high"]:
            if kw.lower() in (requirements_text + desc).lower():
                complexity = "high"
                break
        if complexity == "low":
            for kw in complexity_keywords["medium"]:
                if kw.lower() in (requirements_text + desc).lower():
                    complexity = "medium"
                    break

        # 基于复杂度估算拆分数量
        # low: 1-2, medium: 2-3, high: 3-5
        if complexity == "high":
            suggested_count = 4
        elif complexity == "medium":
            suggested_count = 3
        else:
            suggested_count = 2

        # 生成子任务建议
        subtasks = self._generate_subtask_plan(
            desc, requirements_text, acceptance_criteria, suggested_count, output_req
        )

        suggestion = {
            "task_id": task_id,
            "description": desc,
            "template": template,
            "requirements_tokens": req_tokens,
            "complexity": complexity,
            "suggested_count": suggested_count,
            "subtasks": subtasks,
        }

        # 存储建议供 --auto 使用 (保存到 task_list.json)
        data = self._load()
        if data:
            for t in data.get("tasks", []):
                if t.get("id") == task_id:
                    t["_decomposition_suggestion"] = suggestion
                    break
            if not self._save(data):
                return False, {"error": "save_failed"}

        return True, suggestion

    def _generate_subtask_plan(
        self,
        parent_desc: str,
        requirements: str,
        acceptance: List[str],
        count: int,
        output_req: str,
    ) -> List[Dict[str, Any]]:
        """生成子任务拆分计划"""
        # 基于关键词分析可能的技术层面
        desc_lower = (parent_desc + " " + requirements).lower()

        subtask_patterns = []

        # 分析可能涉及的技术组件
        has_api = any(k in desc_lower for k in ["api", "接口", "endpoint", "rest", "grpc"])
        has_db = any(k in desc_lower for k in ["数据库", "db", "存储", "model", "schema", "表"])
        has_auth = any(
            k in desc_lower for k in ["认证", "auth", "登录", "权限", "permission", "角色"]
        )
        has_ui = any(k in desc_lower for k in ["界面", "ui", "前端", "页面", "组件", "表单"])
        has_logic = any(k in desc_lower for k in ["业务", "逻辑", "service", "处理"])

        # 如果有明确的模块名，提取
        module_name = ""
        words = parent_desc.split()
        for i, w in enumerate(words):
            if w in ["模块", "功能", "系统", "组件"]:
                if i > 0:
                    module_name = words[i - 1]
                break

        # 根据识别的组件生成拆分
        components = []
        if has_api:
            components.append(("接口定义", "API 接口设计与定义"))
        if has_db:
            components.append(("数据模型", "数据库模型与表结构"))
        if has_logic:
            components.append(("业务逻辑", "核心业务逻辑实现"))
        if has_auth:
            components.append(("权限管理", "用户认证与权限控制"))
        if has_ui:
            components.append(("界面开发", "前端界面实现"))

        # 如果没有识别出组件，按通用开发流程拆分
        if not components:
            generic_stages = [
                ("需求分析", "完成需求分析和功能定义"),
                ("方案设计", "完成技术方案和架构设计"),
                ("编码实现", "完成核心代码编写"),
                ("测试验证", "完成单元测试和集成测试"),
                ("文档编写", "完成使用文档和API文档"),
                ("代码审查", "完成代码 review 和优化"),
            ]
            for i in range(count):
                stage_name, stage_req = (
                    generic_stages[i]
                    if i < len(generic_stages)
                    else (f"阶段{i + 1}", f"完成第 {i + 1} 部分工作")
                )
                subtask_patterns.append(
                    {
                        "desc": stage_name,
                        "requirements": stage_req,
                        "acceptance": [f"{stage_name}完成"],
                        "deliverables": [f"src/{stage_name.lower().replace(' ', '_')}.py"],
                    }
                )
        else:
            # 使用识别的组件进行拆分
            for i, (name, req) in enumerate(components[:count]):
                full_name = f"{module_name}{name}" if module_name else name
                subtask_patterns.append(
                    {
                        "desc": full_name,
                        "requirements": f"{req}",
                        "acceptance": [f"{name}实现完成"],
                        "deliverables": [f"src/{name.lower().replace(' ', '_')}.py"],
                    }
                )

        # 确保返回 count 个子任务
        while len(subtask_patterns) < count:
            i = len(subtask_patterns)
            stage_names = ["收尾工作", "集成测试", "性能优化", "部署准备"]
            stage_name = stage_names[i] if i < len(stage_names) else f"补充任务{i + 1}"
            subtask_patterns.append(
                {
                    "desc": stage_name,
                    "requirements": f"完成 {parent_desc} 的补充任务",
                    "acceptance": ["补充任务完成"],
                    "deliverables": [f"src/{stage_name.lower().replace(' ', '_')}.py"],
                }
            )

        return subtask_patterns[:count]

    def get_last_decomposition(self, task_id: str = None) -> Optional[Dict[str, Any]]:
        """获取指定任务的分解建议（供 --auto 使用）"""
        if task_id:
            task = self.get(task_id)
            if task:
                return task.get("_decomposition_suggestion")
        return None

    def get_ready_tasks(
        self,
        locks_manager=None,
        sort: str = "priority",
        limit: Optional[int] = None,
        priority_filter: Optional[str] = None,
        assignee_filter: Optional[str] = None,
        unassigned_only: bool = False,
    ) -> List[Dict[str, Any]]:
        """
        Get tasks that are ready to work on.

        A task is "ready" if:
        - Status is NOT in (completed, truly_completed, force_completed)
        - NOT locked by others
        - NOT blocked by dependencies
        - All parent dependencies are completed

        Args:
            locks_manager: Optional LocksManager instance to check locks
            sort: "priority" (default) or "oldest"
            limit: Maximum number of tasks to return
            priority_filter: Only return tasks with this priority (e.g., "P1")
            assignee_filter: Only return tasks assigned to this agent
            unassigned_only: If True, only return unassigned tasks

        Returns:
            List of task dicts with id, title, priority, status, parent_id, blocked_by, assignee
        """
        from lra.locks_manager import LockStatus

        data = self._load()
        if not data:
            return []

        # Load locks if manager provided
        locks = {}
        if locks_manager:
            locks = locks_manager.get_all_locks()

        # done_statuses: 正向终态
        # hidden_from_ready: 任务自身从 ready 隐藏（含横向生命周期退出 skipped/cancelled）
        done_statuses = {"completed", "truly_completed", "force_completed"}
        hidden_from_ready = done_statuses | {"skipped", "cancelled"}
        ready_tasks = []

        for task in data.get("tasks", []):
            task_id = task.get("id", "")

            # Skip completed / skipped / cancelled tasks
            if task.get("status") in hidden_from_ready:
                continue

            # Check if locked by others
            lock = locks.get(task_id)
            if lock:
                lock_status = lock.get("status")
                if lock_status == LockStatus.CLAIMED:
                    # Check if it's not an orphan (orphaned locks can be claimed)
                    if locks_manager and not locks_manager._check_orphan(lock):
                        # Locked by someone else, skip unless assignee_filter matches
                        if assignee_filter:
                            session_id = lock.get("session_id", "")
                            if assignee_filter not in session_id:
                                continue
                        elif unassigned_only:
                            continue
                    elif lock_status == LockStatus.LOCKED_BY_PARENT:
                        continue

            # Check if blocked by dependencies.
            # 缺失依赖阻塞，非法 dependency_type 按 all 处理（fail-closed）。
            blocked_by = self._blocking_dependencies(task, data.get("tasks", []))
            if blocked_by:
                continue

            # Check parent task dependencies (for parent tasks, ensure parent is completed)
            parent_id = task.get("parent_id")
            if parent_id:
                parent_task = self.get(parent_id)
                # 只有正向终态的 parent 才释放子任务；skipped/cancelled 的 parent 其子任务保持隐藏
                if parent_task and parent_task.get("status") not in done_statuses:
                    continue

            # Apply priority filter
            if priority_filter and task.get("priority") != priority_filter:
                continue

            # Build task info dict
            task_info = {
                "id": task_id,
                "title": task.get("description", ""),
                "priority": task.get("priority", "P1"),
                "status": task.get("status", "pending"),
                "parent_id": parent_id,
                "blocked_by": blocked_by if blocked_by else None,
                "assignee": None,
            }

            # Get assignee from lock
            if lock and lock.get("status") == LockStatus.CLAIMED:
                session_id = lock.get("session_id", "")
                # Extract agent id from session_id (format: task_id_timestamp_uuid)
                if "_" in session_id:
                    task_part = session_id.split("_")[0]
                    if task_part == task_id:
                        # Full session_id is task_id_timestamp_uuid
                        parts = session_id.split("_")
                        if len(parts) >= 3:
                            task_info["assignee"] = "_".join(parts[1:3])
                        else:
                            task_info["assignee"] = session_id
                    else:
                        task_info["assignee"] = session_id

            # Apply assignee filters
            if assignee_filter and task_info.get("assignee") != assignee_filter:
                continue
            if unassigned_only and task_info.get("assignee") is not None:
                continue

            ready_tasks.append(task_info)

        # Sort
        if sort == "oldest":
            # Sort by created_at (oldest first)
            ready_tasks.sort(key=lambda x: x.get("id", ""))

            # Actually sort by task number for consistency
            def task_sort_key(t):
                task_id = t.get("id", "task_999")
                # Extract number from task_id like "task_001" -> 1
                parts = task_id.split("_")
                if len(parts) >= 2:
                    try:
                        return int(parts[-1])
                    except ValueError:
                        pass
                return 999

            ready_tasks.sort(key=task_sort_key)
        else:
            # Sort by priority (P0 > P1 > P2 > P3)
            priority_order = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
            ready_tasks.sort(
                key=lambda x: (priority_order.get(x.get("priority", "P1"), 1), x.get("id", ""))
            )

        # Apply limit
        if limit:
            ready_tasks = ready_tasks[:limit]

        return ready_tasks

    def get_blocked_tasks(self) -> List[Dict[str, Any]]:
        """
        Get all tasks that are blocked with reasons.

        Returns:
            List of blocked task dicts with id, description, blocked_by info
        """
        data = self._load()
        if not data:
            return []

        blocked_tasks = []
        tasks = data.get("tasks", [])

        for task in tasks:
            task_id = task.get("id", "")

            # 与 get_ready_tasks 共用同一套依赖口径：
            # 缺失依赖阻塞，cancelled 视为已了结，非法 dependency_type 按 all。
            blocking_deps = self._blocking_dependencies(task, tasks)
            if blocking_deps:
                blocked_tasks.append(
                    {
                        "id": task_id,
                        "description": task.get("description", ""),
                        "priority": task.get("priority", "P1"),
                        "blocked_by": blocking_deps,
                    }
                )

        return blocked_tasks
