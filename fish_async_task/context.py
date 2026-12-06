"""
任务内上下文标识

协作式检查点配方的一半：任务函数经 ``current_task_id.get()`` 取自身任务
ID，再配合 ``TaskManager.get_cancel_event`` 查协作取消事件，实现超时
场景下的尽早退出（Python 线程不可强杀，超时=停止等待+协作信号）。

仅在 task_timeout 配置路径的任务执行线程内被 set；默认路径不 set、
``get()`` 恒返回 None，快路径零成本。线程启动时天然持有空 context，
set 不跨任务泄漏。
"""

from contextvars import ContextVar
from typing import Optional

current_task_id: ContextVar[Optional[str]] = ContextVar("current_task_id", default=None)

__all__ = ["current_task_id"]
