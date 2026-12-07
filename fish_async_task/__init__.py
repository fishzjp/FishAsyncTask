"""
异步任务管理器

进程内异步任务管理器：Python 编排 + Rust 核心，
线程池动态伸缩、优先级调度、低往返延迟。
"""

from ._adapters import is_rust_available
from .context import current_task_id
from .task_manager import TaskManager, TaskQueueFullError
from .task_status import TaskFuture

__version__ = "0.3.1"
__all__ = [
    "TaskManager",
    "TaskFuture",
    "TaskQueueFullError",
    "current_task_id",
    "is_rust_available",
]
