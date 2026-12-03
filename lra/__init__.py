"""
LRA - AI Agent Task Manager with Quality Assurance v5.6.0
"""

__version__ = "5.6.0"
__author__ = "LRA Contributors"

from lra.config import CURRENT_VERSION, Config, GitHelper, SafeJson
from lra.locks_manager import LocksManager, LockStatus
from lra.records_manager import RecordsManager
from lra.task_manager import TaskManager


def __getattr__(name):
    if name == "TemplateManager":
        from lra.template_manager import TemplateManager

        return TemplateManager
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "__version__",
    "Config",
    "SafeJson",
    "GitHelper",
    "CURRENT_VERSION",
    "TaskManager",
    "TemplateManager",
    "RecordsManager",
    "LocksManager",
    "LockStatus",
]
