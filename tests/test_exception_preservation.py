"""
G4 失败任务保留原始异常测试

验收基线：rsi/EXPERIMENTS/R2a-exception-preservation.md（预注册，不得放宽）
1. 原始异常类型与消息保真重抛
2. 自定义异常类（含自定义属性）类型保真
3. 注册表清空后 RuntimeError 回退；clear_task_status 后任务不存在 ValueError
4. 注册表剥离 __traceback__，失败帧局部变量可回收（weakref）
5. get_task_result 重复调用稳定重抛（peek 语义）
"""

import gc
import weakref

import pytest

from fish_async_task import TaskManager
from fish_async_task.task_manager import TaskManager as TaskManagerClass
from fish_async_task.task_status import ExceptionRegistry


@pytest.fixture(autouse=True)
def cleanup_instances():
    """每个测试前后清理单例实例"""
    TaskManagerClass._instances.clear()
    yield
    TaskManagerClass._instances.clear()


def failing_task():
    """会失败的任务"""
    raise ValueError("任务执行失败")


class CustomPipelineError(Exception):
    """带自定义属性的业务异常"""

    def __init__(self, code: int, payload=None):
        super().__init__(f"pipeline error code={code}")
        self.code = code
        self.payload = payload


def failing_custom_task():
    """抛出带自定义属性异常的任务"""
    raise CustomPipelineError(42, payload={"stage": "transform"})


class TestOriginalExceptionPreservation:
    """原始异常保真"""

    def test_reraises_original_exception_type_and_message(self):
        manager = TaskManager()
        try:
            task_id = manager.submit_task(failing_task)
            with pytest.raises(ValueError, match="任务执行失败"):
                manager.get_task_result(task_id, timeout=10)
        finally:
            manager.shutdown()

    def test_custom_exception_attribute_fidelity(self):
        manager = TaskManager()
        try:
            task_id = manager.submit_task(failing_custom_task)
            with pytest.raises(CustomPipelineError) as exc_info:
                manager.get_task_result(task_id, timeout=10)
            assert exc_info.value.code == 42
            assert exc_info.value.payload == {"stage": "transform"}
            assert "code=42" in str(exc_info.value)
        finally:
            manager.shutdown()


class TestFallbackBehavior:
    """清理后的回退路径（与历史版本行为一致）"""

    def test_runtime_error_fallback_after_registry_cleared(self):
        manager = TaskManager()
        try:
            task_id = manager.submit_task(failing_task)
            with pytest.raises(ValueError):
                manager.get_task_result(task_id, timeout=10)
            # 仅清空注册表（状态仍在）→ 回退 RuntimeError，错误信息附在消息中
            manager.status_manager.exception_registry.clear(task_id)
            with pytest.raises(RuntimeError, match="执行失败"):
                manager.get_task_result(task_id, timeout=10)
        finally:
            manager.shutdown()

    def test_value_error_after_clear_task_status(self):
        manager = TaskManager()
        try:
            task_id = manager.submit_task(failing_task)
            with pytest.raises(ValueError):
                manager.get_task_result(task_id, timeout=10)
            # clear_task_status 同步清理注册表与状态 → 任务不存在路径
            manager.clear_task_status(task_id)
            assert manager.get_task_status(task_id) is None
            with pytest.raises(ValueError, match="不存在"):
                manager.get_task_result(task_id)
        finally:
            manager.shutdown()


class TestRegistryMemorySafety:
    """注册表内存安全"""

    def test_registry_strips_traceback_frames(self):
        registry = ExceptionRegistry(max_capacity=10)
        holder = {}

        class Marker:
            """仅存在于失败帧局部变量中的对象"""

        def fail_with_local():
            marker = Marker()
            try:
                raise ValueError("boom")
            except ValueError as exc:
                registry.put("weak-task", exc)
                holder["ref"] = weakref.ref(marker)

        fail_with_local()
        gc.collect()
        # __traceback__ 已剥离：帧链不再钉住局部变量，marker 应可回收
        assert holder["ref"]() is None


class TestRepeatedRetrieval:
    """重复取结果的语义稳定性"""

    def test_repeated_get_task_result_stable_reraise(self):
        manager = TaskManager()
        try:
            task_id = manager.submit_task(failing_task)
            # peek 语义：不消费注册表条目，重复调用稳定重抛同一异常
            for _ in range(2):
                with pytest.raises(ValueError, match="任务执行失败"):
                    manager.get_task_result(task_id, timeout=10)
        finally:
            manager.shutdown()
