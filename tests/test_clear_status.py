"""清除状态记录与批量缓冲的交互

执行器把任务的 running / completed 更新先放进批量缓冲，没有后台定时刷新，
要到下一次更新或有人读取状态时才落库。清除状态记录之前必须先排空缓冲：
否则这些更新会在清除之后才落库，把清掉的记录写回来。
"""

import threading
import time

import pytest

from fish_async_task import TaskManager
from fish_async_task.task_manager import TaskManager as TaskManagerClass


@pytest.fixture(autouse=True)
def cleanup_instances():
    """每个测试前后清理单例实例"""
    TaskManagerClass._instances.clear()
    yield
    TaskManagerClass._instances.clear()


@pytest.mark.parametrize("clear_all", [False, True], ids=["clear_one", "clear_all"])
def test_clear_status_drains_buffered_updates_first(monkeypatch, clear_all):
    """清除状态记录后，还在缓冲里的状态更新不能把记录写回来"""
    manager = TaskManager(instance_key="clear-drain")
    try:
        # 让执行器的批量刷新不到期：任务结束后的状态更新留在缓冲里，
        # 直到下一次读取状态才落库
        monkeypatch.setattr(manager.task_executor, "_batch_flush_interval", 3600.0)

        finished = threading.Event()
        task_id = manager.submit_task(finished.set)  # 不用 wait：它可能顺带把缓冲排空
        assert finished.wait(5)

        deadline = time.monotonic() + 5
        while manager.task_executor.get_pending_update_count() < 2 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert manager.task_executor.get_pending_update_count() == 2, "前提：两条状态更新还在缓冲里"

        if clear_all:
            manager.clear_task_status()
        else:
            manager.clear_task_status(task_id)

        assert manager.get_task_status(task_id) is None
    finally:
        manager.shutdown()
