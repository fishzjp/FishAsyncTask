"""
G3 批量等待（wait / as_completed）功能测试

验收基线：rsi/EXPERIMENTS/R2d-batch-wait.md（预注册，不得放宽）
1. wait ALL_COMPLETED 全部终态（含 failed/cancelled）
2. wait FIRST_COMPLETED 任一完成即返回
3. wait FIRST_EXCEPTION failed 触发早返回
4. wait timeout 返回部分集
5. as_completed 产出顺序 = 完成顺序
6. as_completed timeout 抛 TimeoutError
7. 空 list：wait 空集 / as_completed 不产出
8. 未知 ID ValueError
9. 事件驱动唤醒 < 0.02s
10. 重复 ID 去重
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


@pytest.fixture
def bounded_pool(monkeypatch):
    """固定 worker 池为 4（min=max，无扩容）——取消路径测试用"""
    monkeypatch.setattr(TaskManagerClass, "CPU_MULTIPLIER", 0)
    monkeypatch.setattr(TaskManagerClass, "DEFAULT_MIN_WORKERS", 4)
    yield


def _wait_pool_saturated(manager, task_ids, expected_running=4, timeout=10.0):
    """等待池饱和：expected_running 个 blocker 同时 running（无空闲 worker）"""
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


class TestWait:
    """验收 1/2/3/4：wait 语义对齐 concurrent.futures.wait"""

    def test_wait_all_completed_includes_failed(self):
        manager = TaskManager()
        try:
            ids = [manager.submit_task(lambda i=i: i) for i in range(4)]
            failed_id = manager.submit_task(self._raise_value_error)
            ids.append(failed_id)

            done, not_done = manager.wait(ids, timeout=10)

            assert set(done) == set(ids)
            assert not_done == set()
            # failed 任务在 done 里，异常经 get_task_result 可取（G4 口径）
            with pytest.raises(ValueError):
                manager.get_task_result(failed_id, timeout=5)
        finally:
            manager.shutdown()

    @staticmethod
    def _raise_value_error():
        raise ValueError("boom")

    def test_wait_first_completed(self, bounded_pool):
        manager = TaskManager()
        try:
            barrier = threading.Event()
            fast_id = manager.submit_task(lambda: 42)

            def blocked():
                barrier.wait(timeout=10)

            slow_ids = [manager.submit_task(blocked) for _ in range(4)]

            # 等 4 个慢任务占满池（fast 最先提交，早已完成或至多已启动——
            # min=4 池从一开始就有 4 个 worker，fast 不会被慢任务压在队里）
            _wait_pool_saturated(manager, slow_ids)

            done, not_done = manager.wait(
                [fast_id] + slow_ids, return_when="FIRST_COMPLETED", timeout=10
            )

            assert fast_id in done
            assert fast_id not in not_done
            assert set(not_done) == set(slow_ids)
        finally:
            barrier.set()
            manager.shutdown()

    def test_wait_first_exception_returns_early(self):
        manager = TaskManager()
        try:
            barrier = threading.Event()

            def blocked():
                barrier.wait(timeout=10)

            failed_id = manager.submit_task(self._raise_value_error)
            slow_ids = [manager.submit_task(blocked) for _ in range(3)]

            start = time.monotonic()
            done, not_done = manager.wait(
                [failed_id] + slow_ids, return_when="FIRST_EXCEPTION", timeout=10
            )
            elapsed = time.monotonic() - start

            # failed 触发早返回：failed 在 done，阻塞任务仍在 not_done
            assert failed_id in done
            assert set(not_done) == set(slow_ids)
            # barrier 尚未放行即返回——等的是异常事件而非其余任务完成
            assert barrier.is_set() is False
            assert elapsed < 10
            with pytest.raises(ValueError):
                manager.get_task_result(failed_id, timeout=5)
        finally:
            barrier.set()
            manager.shutdown()

    def test_wait_timeout_returns_partial(self, bounded_pool):
        manager = TaskManager()
        try:
            barrier = threading.Event()

            def blocked():
                barrier.wait(timeout=10)

            ids = [manager.submit_task(blocked) for _ in range(3)]
            _wait_pool_saturated(manager, ids, expected_running=3)

            done, not_done = manager.wait(ids, timeout=0.2)

            # 全部阻塞未完成：done 空，部分集语义成立
            assert done == set()
            assert set(not_done) == set(ids)
            assert set(done) | set(not_done) == set(ids)
        finally:
            barrier.set()
            manager.shutdown()

    def test_wait_duplicate_ids_dedup(self):
        manager = TaskManager()
        try:
            a = manager.submit_task(lambda: 1)
            b = manager.submit_task(lambda: 2)
            manager.wait([a, b], timeout=10)

            done, not_done = manager.wait([a, a, b], timeout=10)
            assert set(done) == {a, b}
            assert not_done == set()
        finally:
            manager.shutdown()

    def test_wait_empty_input(self):
        manager = TaskManager()
        try:
            done, not_done = manager.wait([], timeout=1)
            assert done == set()
            assert not_done == set()
        finally:
            manager.shutdown()

    def test_wait_unknown_id_value_error(self):
        manager = TaskManager()
        try:
            with pytest.raises(ValueError):
                manager.wait(["nonexistent-task-id-xyz"], timeout=1)
        finally:
            manager.shutdown()

    def test_wait_includes_cancelled(self, bounded_pool):
        manager = TaskManager()
        try:
            barrier = threading.Event()
            ids = [
                manager.submit_task(lambda i=i: barrier.wait(timeout=10), i)
                for i in range(8)
            ]
            _wait_pool_saturated(manager, ids)

            # 找待命任务并取消（G2 确定性模式）
            victim = None
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline and victim is None:
                for tid in ids:
                    status = manager.get_task_status(tid)
                    if status is not None and status["status"] == "pending":
                        victim = tid
                        break
                if victim is None:
                    time.sleep(0.02)
            assert victim is not None, "10s 内未出现待命任务"
            assert manager.cancel_task(victim) is True

            # cancelled 计入 done：立即返回（不等其余阻塞任务）
            done, not_done = manager.wait([victim], timeout=1)
            assert set(done) == {victim}
            assert not_done == set()

            with pytest.raises(CancelledError):
                manager.get_task_result(victim, timeout=5)
        finally:
            barrier.set()
            manager.shutdown()


class TestAsCompleted:
    """验收 5/6/7/8/9：as_completed 语义对齐 concurrent.futures.as_completed"""

    def test_yields_in_completion_order(self):
        manager = TaskManager()
        try:
            # 事件链式错峰（负载免疫）：t1 完成放行 t2，t2 完成放行 t3，
            # 各留 0.05s 间隔——顺序由事件保证，不依赖 sleep 时长差距
            e1 = threading.Event()
            e2 = threading.Event()

            def first():
                e1.set()
                return "a"

            def second():
                assert e1.wait(timeout=10)
                time.sleep(0.05)
                e2.set()
                return "b"

            def third():
                assert e2.wait(timeout=10)
                time.sleep(0.05)
                return "c"

            id1 = manager.submit_task(first)
            id2 = manager.submit_task(second)
            id3 = manager.submit_task(third)

            yielded = list(manager.as_completed([id1, id2, id3], timeout=15))

            assert sorted(yielded) == sorted([id1, id2, id3])
            # 产出顺序 = 实际完成顺序（链式事件保证）
            assert yielded == [id1, id2, id3]
        finally:
            manager.shutdown()

    def test_timeout_raises(self, bounded_pool):
        manager = TaskManager()
        try:
            barrier = threading.Event()

            def blocked():
                barrier.wait(timeout=10)

            ids = [manager.submit_task(blocked) for _ in range(4)]
            _wait_pool_saturated(manager, ids)

            with pytest.raises(TimeoutError):
                list(manager.as_completed(ids, timeout=0.3))
        finally:
            barrier.set()
            manager.shutdown()

    def test_empty_input_yields_nothing(self):
        manager = TaskManager()
        try:
            assert list(manager.as_completed([], timeout=1)) == []
        finally:
            manager.shutdown()

    def test_unknown_id_value_error(self):
        manager = TaskManager()
        try:
            with pytest.raises(ValueError):
                list(manager.as_completed(["nonexistent-task-id-xyz"], timeout=1))
        finally:
            manager.shutdown()

    def test_event_driven_wake_latency(self):
        """验收 9（R2d 条款 9）：产出时刻距任务完成 < 0.02s（同 R2c 条款 2 口径）"""
        manager = TaskManager()
        try:
            t_done = {}

            def brief_task():
                time.sleep(0.1)
                t_done["t"] = time.monotonic()
                return "ok"

            task_id = manager.submit_task(brief_task)
            for tid in manager.as_completed([task_id], timeout=10):
                t_yield = time.monotonic()
                assert tid == task_id

            assert t_yield - t_done["t"] < 0.02, (
                f"唤醒延迟 {t_yield - t_done['t']:.4f}s 超出事件驱动门槛 0.02s"
            )
        finally:
            manager.shutdown()
