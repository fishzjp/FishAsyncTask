"""
G1 Future 句柄与事件驱动完成通知功能测试

验收基线：rsi/EXPERIMENTS/R2c-completion-notification.md（预注册，不得放宽）
1. get_future 返回 Future；完成后 result() 正确；add_done_callback 触发一次
2. 事件驱动证明：完成→唤醒差值 < 0.02s（轮询时代可达 poll_interval=0.05s）
3. 失败任务：原始异常保真；str error 回退 RuntimeError
4. cancel_task 取消待命任务 → 已注册 Future cancelled()==True
5. TaskFuture.cancel() 委托：待命→True+不执行；running→False+正常完成
6. get_task_result 行为保持：内建 TimeoutError、unknown ID ValueError、
   任务自身 TimeoutError 原样重抛、并发等待者共享结果
"""

import threading
import time
from concurrent.futures import CancelledError

import pytest

from fish_async_task import TaskFuture, TaskManager
from fish_async_task.task_manager import TaskManager as TaskManagerClass
from fish_async_task.task_status import FutureRegistry


@pytest.fixture(autouse=True)
def cleanup_instances():
    """每个测试前后清理单例实例"""
    TaskManagerClass._instances.clear()
    yield
    TaskManagerClass._instances.clear()


@pytest.fixture
def bounded_pool(monkeypatch):
    """固定 worker 池为 4（min=max，无扩容）

    消除 pending→running 扩容竞态：默认池上限为核数×4（本机 40+），
    发现待命受害任务与 cancel_task 之间调度器随时可能将其派发，
    cancel 竞态失败率为套件负载的函数。固定池 + 测试内先等饱和
    （4 个 blocker 同时 running，证明池已占满），此后到 barrier
    释放前不可能有 worker 空出，pending 受害任务状态稳定。
    """
    monkeypatch.setattr(TaskManagerClass, "CPU_MULTIPLIER", 0)
    monkeypatch.setattr(TaskManagerClass, "DEFAULT_MIN_WORKERS", 4)
    yield


def _wait_for_status(manager, task_id, expected, timeout=5.0):
    """轮询等待任务进入指定状态（批量刷新可见性有 ~0.1s 滞后）"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = manager.get_task_status(task_id)
        if status is not None and status["status"] == expected:
            return status
        time.sleep(0.02)
    current = manager.get_task_status(task_id)
    pytest.fail(
        f"任务 {task_id} 在 {timeout}s 内未进入 {expected} 状态，"
        f"当前: {current['status'] if current else None}"
    )


def _wait_pool_saturated(manager, task_ids, expected_running=4, timeout=10.0):
    """等待池饱和：expected_running 个 blocker 同时 running

    池饱和（全部 worker 忙）后、barrier 释放前不可能有空闲 worker，
    队列中的 pending 任务不可再被派发——此后选定的受害任务状态稳定，
    cancel_task 竞态窗口闭合。必须与 bounded_pool fixture（min=max=4）
    配合使用。
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        running = 0
        for tid in task_ids:
            status = manager.get_task_status(tid)
            if status is not None and status["status"] == "running":
                running += 1
        if running >= expected_running:
            return
        time.sleep(0.02)
    pytest.fail(
        f"{timeout}s 内未达到池饱和（需 {expected_running} 个 running）"
    )


class TestFutureHandle:
    """验收 1：句柄基本行为与 done callback"""

    def test_result_and_done_callback(self):
        manager = TaskManager()
        try:
            callbacks = []

            task_id = manager.submit_task(lambda: 42)
            future = manager.get_future(task_id)
            assert isinstance(future, TaskFuture)
            assert isinstance(future, __import__("concurrent.futures", fromlist=["Future"]).Future)
            assert future.task_id == task_id

            future.add_done_callback(callbacks.append)
            assert future.result(timeout=10) == 42
            assert future.done() is True

            # 回调恰好一次，且收到同一句柄
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not callbacks:
                time.sleep(0.01)
            assert len(callbacks) == 1
            assert callbacks[0] is future
        finally:
            manager.shutdown()

    def test_event_driven_wakeup_latency(self):
        """验收 2：完成→唤醒差值 < 0.02s（事件驱动，非轮询）"""
        manager = TaskManager()
        try:
            timestamps = {}

            def slow_task():
                time.sleep(0.3)
                timestamps["done"] = time.monotonic()
                return "ok"

            task_id = manager.submit_task(slow_task)
            future = manager.get_future(task_id)
            assert future.result(timeout=10) == "ok"
            wake = time.monotonic()
            assert wake - timestamps["done"] < 0.02, (
                f"完成→唤醒差值 {wake - timestamps['done']:.4f}s，疑似轮询"
            )
        finally:
            manager.shutdown()

    def test_pending_wait_resolved_by_worker(self):
        """提交即等待（任务未完成时注册），worker 完成路径即时回填"""
        manager = TaskManager()
        try:
            task_id = manager.submit_task(lambda: "late")
            future = manager.get_future(task_id)
            assert future.result(timeout=10) == "late"
            assert manager.get_task_status(task_id)["status"] == "completed"
        finally:
            manager.shutdown()


class TestFutureFailure:
    """验收 3：失败任务的异常保真"""

    def test_original_exception_preserved(self):
        manager = TaskManager()
        try:
            def failing_task():
                raise ValueError("boom")

            task_id = manager.submit_task(failing_task)
            future = manager.get_future(task_id)

            with pytest.raises(ValueError, match="boom"):
                future.result(timeout=10)

            exc = future.exception(timeout=10)
            assert isinstance(exc, ValueError)
            assert str(exc) == "boom"
            assert future.done() is True
        finally:
            manager.shutdown()

    def test_task_raising_timeouterror_rethrown_as_is(self):
        """任务自身抛出的 TimeoutError 不与等待超时混淆"""
        manager = TaskManager()
        try:
            def timeout_task():
                raise TimeoutError("inner-timeout")

            task_id = manager.submit_task(timeout_task)
            # 任务失败 → 原始 TimeoutError 原样重抛（非等待超时语义）
            with pytest.raises(TimeoutError, match="inner-timeout"):
                manager.get_task_result(task_id, timeout=10)
            with pytest.raises(TimeoutError, match="inner-timeout"):
                manager.get_future(task_id).result(timeout=10)
        finally:
            manager.shutdown()

    def test_str_error_resolves_runtimeerror(self):
        """仅字符串错误（如任务被中断）→ Future 回填 RuntimeError 回退"""
        registry = FutureRegistry()
        future = registry.register("task-str")
        registry.resolve_exception("task-str", "任务被中断")
        with pytest.raises(RuntimeError, match="任务被中断"):
            future.result(timeout=1)

    def test_registry_resolve_str_error_format(self):
        """RuntimeError 消息格式与 get_task_result 回退口径一致"""
        registry = FutureRegistry()
        future = registry.register("task-x")
        registry.resolve_exception("task-x", "some-error")
        with pytest.raises(RuntimeError) as exc_info:
            future.result(timeout=1)
        assert str(exc_info.value) == "任务 task-x 执行失败: some-error"

    def test_registry_double_resolve_is_noop(self):
        """双路回填防御：对已决句柄再次回填不抛不覆盖"""
        registry = FutureRegistry()
        future = registry.register("task-y")
        registry.resolve("task-y", "first")
        registry.resolve("task-y", "second")  # pop 落空，无害
        registry.resolve_exception("task-y", "ignored")  # 同上
        assert future.result(timeout=1) == "first"


class TestFutureCancellation:
    """验收 4/5：取消与句柄联动"""

    def _find_pending_victim(self, manager, task_ids, timeout=10.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for tid in task_ids:
                status = manager.get_task_status(tid)
                if status is not None and status["status"] == "pending":
                    return tid
            time.sleep(0.02)
        pytest.fail("10s 内未出现待命任务")

    def test_cancel_resolves_registered_future(self, bounded_pool):
        manager = TaskManager()
        try:
            barrier = threading.Event()
            counter = {}

            def blocking_task(key):
                barrier.wait(timeout=10)
                counter[key] = counter.get(key, 0) + 1

            task_ids = [
                manager.submit_task(blocking_task, f"task-{i}") for i in range(8)
            ]
            _wait_pool_saturated(manager, task_ids)
            victim = self._find_pending_victim(manager, task_ids)

            future = manager.get_future(victim)
            assert manager.cancel_task(victim) is True

            # 已注册句柄即时终结
            assert future.cancelled() is True
            with pytest.raises(CancelledError):
                future.result(timeout=5)

            barrier.set()
            for tid in task_ids:
                if tid != victim:
                    manager.get_task_result(tid, timeout=15)
            assert counter.get(victim, 0) == 0
        finally:
            barrier.set()
            manager.shutdown()

    def test_taskfuture_cancel_pending_delegates(self, bounded_pool):
        """验收 5：句柄 cancel 委托 cancel_task（待命 → True + 不执行）"""
        manager = TaskManager()
        try:
            barrier = threading.Event()
            counter = {}

            def blocking_task(key):
                barrier.wait(timeout=10)
                counter[key] = counter.get(key, 0) + 1

            task_ids = [
                manager.submit_task(blocking_task, f"task-{i}") for i in range(8)
            ]
            _wait_pool_saturated(manager, task_ids)
            victim = self._find_pending_victim(manager, task_ids)

            future = manager.get_future(victim)
            assert future.cancel() is True
            assert future.cancelled() is True
            assert manager.get_task_status(victim)["status"] == "cancelled"
            # 任务已被取消，再经 cancel_task 返回 False
            assert manager.cancel_task(victim) is False

            barrier.set()
            for tid in task_ids:
                if tid != victim:
                    manager.get_task_result(tid, timeout=15)
            assert counter.get(victim, 0) == 0
        finally:
            barrier.set()
            manager.shutdown()

    def test_taskfuture_cancel_running_returns_false(self):
        """验收 5：running 任务句柄 cancel → False + 正常完成"""
        manager = TaskManager()
        try:
            def slow_task():
                time.sleep(0.3)
                return "done"

            task_id = manager.submit_task(slow_task)
            future = manager.get_future(task_id)
            _wait_for_status(manager, task_id, "running")

            assert future.cancel() is False
            assert future.result(timeout=10) == "done"
            assert future.cancelled() is False
            assert manager.get_task_status(task_id)["status"] == "completed"
        finally:
            manager.shutdown()


class TestTerminalTaskFuture:
    """已终态任务的 get_future（直接构造已回填句柄，不入注册表）"""

    def test_completed_task_future(self):
        manager = TaskManager()
        try:
            task_id = manager.submit_task(lambda: "cached")
            manager.get_task_result(task_id, timeout=10)

            future = manager.get_future(task_id)
            assert future.done() is True
            assert future.result(timeout=1) == "cached"
        finally:
            manager.shutdown()

    def test_failed_task_future(self):
        manager = TaskManager()
        try:
            def failing_task():
                raise KeyError("missing")

            task_id = manager.submit_task(failing_task)
            with pytest.raises(KeyError):
                manager.get_task_result(task_id, timeout=10)

            future = manager.get_future(task_id)
            with pytest.raises(KeyError, match="missing"):
                future.result(timeout=1)
        finally:
            manager.shutdown()

    def test_cancelled_task_future(self, bounded_pool):
        manager = TaskManager()
        try:
            barrier = threading.Event()

            def blocking_task():
                barrier.wait(timeout=10)

            blockers = [manager.submit_task(blocking_task) for _ in range(8)]
            _wait_pool_saturated(manager, blockers)
            deadline = time.monotonic() + 10
            victim = None
            while time.monotonic() < deadline and victim is None:
                for tid in blockers:
                    status = manager.get_task_status(tid)
                    if status is not None and status["status"] == "pending":
                        victim = tid
                        break
                if victim is None:
                    time.sleep(0.02)
            assert victim is not None

            assert manager.cancel_task(victim) is True

            future = manager.get_future(victim)
            assert future.cancelled() is True
            with pytest.raises(CancelledError):
                future.result(timeout=1)
        finally:
            barrier.set()
            manager.shutdown()


class TestGetTaskResultParity:
    """验收 6：get_task_result 行为全面保持"""

    def test_unknown_id_valueerror(self):
        manager = TaskManager()
        try:
            with pytest.raises(ValueError, match="不存在"):
                manager.get_task_result("nonexistent-id", timeout=1)
            with pytest.raises(ValueError, match="不存在"):
                manager.get_future("nonexistent-id")
            with pytest.raises(ValueError, match="poll_interval"):
                manager.get_task_result("x", poll_interval=0)
        finally:
            manager.shutdown()

    def test_timeout_builtin_timeouterror(self):
        """等待超时抛内建 TimeoutError（3.9 上非 concurrent 别名），消息格式保持"""
        manager = TaskManager()
        try:
            barrier = threading.Event()

            def blocking_task():
                barrier.wait(timeout=10)

            blockers = [manager.submit_task(blocking_task) for _ in range(8)]
            start = time.monotonic()
            with pytest.raises(TimeoutError) as exc_info:
                manager.get_task_result(blockers[0], timeout=0.3)
            elapsed = time.monotonic() - start
            assert "超时" in str(exc_info.value)
            assert 0.25 <= elapsed < 2.0
        finally:
            barrier.set()
            manager.shutdown()

    def test_concurrent_waiters_share_result(self):
        """并发等待者（get_task_result ×2 + get_future ×1）全部拿到结果"""
        manager = TaskManager()
        try:
            task_id = manager.submit_task(lambda: "shared")
            future = manager.get_future(task_id)
            results = []

            def waiter():
                results.append(manager.get_task_result(task_id, timeout=10))

            threads = [threading.Thread(target=waiter) for _ in range(2)]
            for t in threads:
                t.start()
            assert future.result(timeout=10) == "shared"
            for t in threads:
                t.join(timeout=10)
            assert results == ["shared", "shared"]
        finally:
            manager.shutdown()

    def test_fast_path_microtask_zero_registration(self):
        """首查快路径：已终态任务不产生注册表条目（B P50 路径零新增）"""
        manager = TaskManager()
        try:
            task_id = manager.submit_task(lambda: 1)
            assert manager.get_task_result(task_id, timeout=10) == 1
            assert len(manager.status_manager.future_registry._futures) == 0
        finally:
            manager.shutdown()

    def test_waiting_path_terminal_status_visible_on_return(self):
        """历史不变量：等待路径返回 ⇒ 终态已在存储可见

        worker 在状态入批量缓冲后即时 resolve Future，等待者可能早于
        状态落库返回；get_task_result 返回前排空管道（轮询时代每次
        轮询隐式 flush，本测试锁定该行为不随事件驱动改造回退）。
        """
        manager = TaskManager()
        try:
            def brief_task():
                time.sleep(0.2)
                return "ok"

            task_id = manager.submit_task(brief_task)
            assert manager.get_task_result(task_id, timeout=10) == "ok"
            # 返回即终态可见（首次读取，无等待/重试；批量刷新间隔 0.1s，
            # 若不排空此处大概率读到 pending 或 running）
            status = manager.get_task_status(task_id)
            assert status is not None and status["status"] == "completed"
        finally:
            manager.shutdown()
