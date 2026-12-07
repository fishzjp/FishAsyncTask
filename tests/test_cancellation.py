"""
G2 任务取消（cancel_task）功能测试

验收基线：rsi/EXPERIMENTS/R2b-cancellation.md（预注册，不得放宽）
1. cancel 待命任务 → True + cancelled 终态 + 未执行 + CancelledError
2. cancel running 任务 → False + 正常完成
3. cancel 已终态任务 → False
4. cancel 未知 ID → False
5. 满载 runner 下 cancel 后出队 → 墓碑命中被丢弃（副作用计数为 0）
"""

import threading
import time
from concurrent.futures import CancelledError

import pytest

from fish_async_task import TaskManager
from fish_async_task.task_manager import TaskManager as TaskManagerClass


@pytest.fixture(autouse=True)
def cleanup_instances():
    """每个测试前后清理单例实例"""
    TaskManagerClass._instances.clear()
    yield
    TaskManagerClass._instances.clear()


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


@pytest.fixture
def bounded_pool(monkeypatch):
    """固定 worker 池为 4（min=max，无扩容）

    默认池 min=1、max≈核数×4：仅发现 pending 受害任务并不能保证它仍待命——
    自适应扩容可能在发现与 cancel 之间把它派发出去（间歇翻红根因）。
    固定池后 pending 状态不可逆（无空闲 worker 就不会派发），
    使 cancel 待命任务的断言确定性成立。必须在创建 manager 前生效。
    """
    monkeypatch.setattr(TaskManagerClass, "CPU_MULTIPLIER", 0)
    monkeypatch.setattr(TaskManagerClass, "DEFAULT_MIN_WORKERS", 4)
    yield


def _wait_pool_saturated(manager, task_ids, expected_running=4, timeout=10.0):
    """等待池饱和：expected_running 个 blocker 同时 running（无空闲 worker）

    之后提交的任务稳定处于 pending，直到 barrier 放行。轮询读会排空
    状态管道，因此 running 计数读到的是已落库状态。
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
    pytest.fail(f"{timeout}s 内未达到池饱和（需 {expected_running} 个 running）")


class TestCancelPendingTask:
    """验收 1：取消待命任务"""

    def test_cancel_pending_returns_true_and_prevents_execution(self, bounded_pool):
        manager = TaskManager()
        try:
            barrier = threading.Event()
            counter = {}

            def blocking_task(key):
                """阻塞直到放行，然后记录执行副作用"""
                barrier.wait(timeout=10)
                counter[key] = counter.get(key, 0) + 1

            # 提交 8 个阻塞任务塞满 runner，保证队列中出现待命任务
            task_ids = [
                manager.submit_task(blocking_task, f"task-{i}") for i in range(8)
            ]

            # 先证池饱和（4 runner 全阻塞），再找待命任务——否则发现与
            # cancel 之间可能被扩容派发（间歇翻红根因）
            _wait_pool_saturated(manager, task_ids)

            # 等待至少一个任务处于待命状态（runner 全部阻塞）
            deadline = time.monotonic() + 10.0
            victim = None
            while time.monotonic() < deadline and victim is None:
                for tid in task_ids:
                    status = manager.get_task_status(tid)
                    if status is not None and status["status"] == "pending":
                        victim = tid
                        break
                if victim is None:
                    time.sleep(0.02)
            assert victim is not None, "10s 内未出现待命任务"

            # 取消待命任务 → True
            assert manager.cancel_task(victim) is True

            # 状态立即为 cancelled（同步直写，非批量缓冲）
            status = manager.get_task_status(victim)
            assert status is not None
            assert status["status"] == "cancelled"
            assert "end_time" in status

            # 放行其余任务并等待全部完成
            barrier.set()
            for tid in task_ids:
                if tid != victim:
                    manager.get_task_result(tid, timeout=15)

            # 取消任务未被执行：无副作用
            assert counter.get(victim, 0) == 0

            # get_task_result 抛 CancelledError（BaseException 子类）
            with pytest.raises(CancelledError):
                manager.get_task_result(victim, timeout=5)
        finally:
            barrier.set()
            manager.shutdown()

    def test_cancel_pending_keeps_submit_time(self, bounded_pool):
        """取消待命任务后，状态记录保留提交时间"""
        manager = TaskManager()
        try:
            gate = threading.Event()
            blockers = [manager.submit_task(gate.wait) for _ in range(4)]
            _wait_pool_saturated(manager, blockers)

            victim = manager.submit_task(abs, -1)
            before = manager.get_task_status(victim)
            assert before["status"] == "pending"
            assert "submit_time" in before

            assert manager.cancel_task(victim) is True

            after = manager.get_task_status(victim)
            assert after["status"] == "cancelled"
            assert after["submit_time"] == before["submit_time"]
            assert after["end_time"] >= before["submit_time"]
        finally:
            gate.set()
            manager.shutdown()


class TestCancelRunningTask:
    """验收 2：取消运行中任务"""

    def test_cancel_running_returns_false_and_task_completes(self):
        manager = TaskManager()
        try:
            def slow_task():
                time.sleep(0.3)
                return "done"

            task_id = manager.submit_task(slow_task)
            _wait_for_status(manager, task_id, "running")

            assert manager.cancel_task(task_id) is False

            # 任务正常完成，结果可取
            result = manager.get_task_result(task_id, timeout=10)
            assert result == "done"
            assert manager.get_task_status(task_id)["status"] == "completed"
        finally:
            manager.shutdown()


class TestCancelTerminalAndUnknown:
    """验收 3/4：取消终态与未知 ID 任务"""

    def test_cancel_completed_task_returns_false(self):
        manager = TaskManager()
        try:
            task_id = manager.submit_task(lambda: 42)
            assert manager.get_task_result(task_id, timeout=10) == 42

            assert manager.cancel_task(task_id) is False
            # 终态不被污染
            assert manager.get_task_status(task_id)["status"] == "completed"
        finally:
            manager.shutdown()

    def test_cancel_unknown_id_returns_false(self):
        manager = TaskManager()
        try:
            assert manager.cancel_task("nonexistent-task-id-xyz") is False
        finally:
            manager.shutdown()


class TestCancelDequeueRace:
    """验收 5：满载 runner 下 cancel 后出队 → 墓碑命中被丢弃"""

    def test_cancelled_task_discarded_on_dequeue(self, bounded_pool):
        manager = TaskManager()
        try:
            barrier = threading.Event()
            executed = []
            executed_lock = threading.Lock()

            def blocking_task(key):
                """阻塞直到放行，然后记录执行"""
                barrier.wait(timeout=10)
                with executed_lock:
                    executed.append(key)

            task_ids = [
                manager.submit_task(blocking_task, f"task-{i}") for i in range(10)
            ]

            # 先证池饱和（4 runner 全阻塞），再找待命任务——否则发现与
            # cancel 之间可能被扩容派发（间歇翻红根因）
            _wait_pool_saturated(manager, task_ids)

            # 等待出现待命任务（runner 全部阻塞）
            deadline = time.monotonic() + 10.0
            victim = None
            while time.monotonic() < deadline and victim is None:
                for tid in task_ids:
                    status = manager.get_task_status(tid)
                    if status is not None and status["status"] == "pending":
                        victim = tid
                        break
                if victim is None:
                    time.sleep(0.02)
            assert victim is not None, "10s 内未出现待命任务"

            assert manager.cancel_task(victim) is True

            # 放行，worker 会继续出队（含被取消的 victim）——墓碑命中应丢弃
            barrier.set()
            for tid in task_ids:
                if tid != victim:
                    manager.get_task_result(tid, timeout=15)

            # victim 从未被任何 runner 执行
            assert victim not in executed
            assert manager.get_task_status(victim)["status"] == "cancelled"
        finally:
            barrier.set()
            manager.shutdown()
