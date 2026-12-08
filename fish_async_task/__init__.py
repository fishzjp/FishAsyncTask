"""
让函数在后台运行的 Python 库

把一个函数交给 ``TaskManager``，它马上还给你一个任务 ID，函数在后台去跑；
之后凭这个 ID 查进度、取结果、取消任务，在程序的任何地方都行。

记录任务状态和安排任务先后这两部分用 Rust 写；装不上 Rust 扩展时自动换成
纯 Python 的实现，用法完全一样。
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
