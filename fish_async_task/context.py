"""
任务函数里取“自己是哪个任务”的地方

任务函数用 ``current_task_id.get()`` 拿到自己的任务 ID，再配合
``TaskManager.get_cancel_event`` 拿到“该停了”的信号，到了时间就能自己
退出。Python 的线程没法从外面强行停掉，所以超时只能这样做：等的一方
先走，任务自己看到信号后退出。

只有设置了 ``TASK_TIMEOUT``，它才会在执行任务的线程里被赋值；没设置时
``get()`` 一直是 None。
"""

from contextvars import ContextVar
from typing import Optional

current_task_id: ContextVar[Optional[str]] = ContextVar("current_task_id", default=None)
"""
任务函数里用它拿到自己的任务 ID，配合 ``TaskManager.get_cancel_event`` 在超时后退出

只有设置了 ``TASK_TIMEOUT``、并且在任务函数里调用，``current_task_id.get()``
才有值，它等于 ``submit_task`` 返回的那个 ID。没设置超时，或者在任务外面
（包括任务结束之后）调用，得到的是 None。
"""

__all__ = ["current_task_id"]
