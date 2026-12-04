"""
get_task_result 与上下文管理器测试
"""

import threading
import time

import pytest

from fish_async_task import TaskManager
from fish_async_task.task_manager import TaskManager as TaskManagerClass


@pytest.fixture(autouse=True)
def cleanup_instances():
    """每个测试前后清理单例实例并关闭管理器"""
    TaskManagerClass._instances.clear()
    yield
    TaskManagerClass._instances.clear()


def simple_task(value: int):
    """简单的测试任务"""
    time.sleep(0.05)
    return value * 2


def failing_task():
    """会失败的任务"""
    raise ValueError("任务执行失败")


def slow_task(duration: float):
    """耗时可控的任务"""
    time.sleep(duration)
    return "done"


class TestGetTaskResult:
    """get_task_result 基本行为"""

    def test_returns_result_on_completed(self):
        manager = TaskManager()
        try:
            task_id = manager.submit_task(simple_task, 21)
            result = manager.get_task_result(task_id, timeout=10)
            assert result == 42
        finally:
            manager.shutdown()

    def test_reraises_original_exception_on_failed(self):
        manager = TaskManager()
        try:
            task_id = manager.submit_task(failing_task)
            # 失败时重抛任务函数的原始异常（类型保真），不再统一包装 RuntimeError
            with pytest.raises(ValueError, match="任务执行失败"):
                manager.get_task_result(task_id, timeout=10)
        finally:
            manager.shutdown()

    def test_raises_value_error_on_unknown_task(self):
        manager = TaskManager()
        try:
            with pytest.raises(ValueError, match="不存在"):
                manager.get_task_result("no-such-task-id")
        finally:
            manager.shutdown()

    def test_raises_value_error_after_status_cleared(self):
        manager = TaskManager()
        try:
            task_id = manager.submit_task(simple_task, 1)
            assert manager.get_task_result(task_id, timeout=10) == 2
            # 任务终态后清除状态记录，再次取结果应报任务不存在
            manager.clear_task_status(task_id)
            with pytest.raises(ValueError, match="不存在"):
                manager.get_task_result(task_id)
        finally:
            manager.shutdown()

    def test_timeout_on_slow_task(self):
        manager = TaskManager()
        try:
            task_id = manager.submit_task(slow_task, 5.0)
            start = time.monotonic()
            with pytest.raises(TimeoutError):
                manager.get_task_result(task_id, timeout=0.3, poll_interval=0.02)
            elapsed = time.monotonic() - start
            # 超时应大致发生在 timeout 附近，而不是等到任务真正完成
            assert elapsed < 2.0
        finally:
            manager.shutdown()

    def test_invalid_poll_interval(self):
        manager = TaskManager()
        try:
            task_id = manager.submit_task(simple_task, 1)
            with pytest.raises(ValueError, match="poll_interval"):
                manager.get_task_result(task_id, poll_interval=0)
        finally:
            manager.shutdown()

    def test_none_timeout_waits_for_completion(self):
        manager = TaskManager()
        try:
            task_id = manager.submit_task(slow_task, 0.2)
            # timeout=None（默认）应一直等待到任务完成
            assert manager.get_task_result(task_id) == "done"
        finally:
            manager.shutdown()

    def test_concurrent_waiters(self):
        manager = TaskManager()
        try:
            task_id = manager.submit_task(slow_task, 0.3)
            results = []

            def waiter():
                results.append(manager.get_task_result(task_id, timeout=10))

            threads = [threading.Thread(target=waiter) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=15)
            assert results == ["done"] * 4
        finally:
            manager.shutdown()


class TestContextManager:
    """with 语句支持"""

    def test_enter_returns_self_and_exit_shuts_down(self):
        with TaskManager() as manager:
            task_id = manager.submit_task(simple_task, 5)
            assert manager.get_task_result(task_id, timeout=10) == 10
        # 退出 with 块后管理器应已关闭
        assert not manager._running_event.is_set()

    def test_shutdown_called_on_exception(self):
        manager_ref = None
        with pytest.raises(RuntimeError, match="boom"):
            with TaskManager() as manager:
                manager_ref = manager
                raise RuntimeError("boom")
        # 即使代码块抛异常，也应完成关闭
        assert not manager_ref._running_event.is_set()

    def test_double_shutdown_is_safe(self):
        with TaskManager() as manager:
            pass
        # shutdown 幂等：退出 with 后手动再关一次不应报错
        manager.shutdown()

    def test_result_retrieval_inside_context(self):
        with TaskManager() as manager:
            task_id = manager.submit_task(simple_task, 3)
            assert manager.get_task_status(task_id) is not None
            assert manager.get_task_result(task_id, timeout=10) == 6
