"""清除状态记录与取消的交互

取消成功之后、worker 出队之前清除状态记录（单个或全部），不得让尚未出队的
任务复活：墓碑必须留到 worker 出队认领时清除。
"""

import threading
import time

import pytest

from fish_async_task import TaskManager
from fish_async_task.task_manager import TaskManager as TaskManagerClass
from fish_async_task.task_status import PendingCancelRegistry


@pytest.fixture(autouse=True)
def cleanup_instances():
    """每个测试前后清理单例实例"""
    TaskManagerClass._instances.clear()
    yield
    TaskManagerClass._instances.clear()


@pytest.fixture
def bounded_pool(monkeypatch):
    """固定 worker 池为 4（min=max，无扩容），须在创建 manager 前生效"""
    monkeypatch.setattr(TaskManagerClass, "CPU_MULTIPLIER", 0)
    monkeypatch.setattr(TaskManagerClass, "DEFAULT_MIN_WORKERS", 4)
    yield


POOL_SIZE = 4


def _saturate(manager, blockers):
    """等 4 个 blocker 都进入 running：之后的提交稳定处于待命"""
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        running = [
            tid
            for tid in blockers
            if (manager.get_task_status(tid) or {}).get("status") == "running"
        ]
        if len(running) == POOL_SIZE:
            return
        time.sleep(0.02)
    pytest.fail("10s 内池未饱和")


def _drain(manager, finished):
    """等队列排空：4 个 blocker 结束，且其后提交的哨兵任务完成"""
    deadline = time.monotonic() + 30
    while len(finished) < POOL_SIZE and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(finished) == POOL_SIZE, "30s 内 blocker 没有全部结束"
    sentinel = manager.submit_task(lambda: None)
    manager.get_task_result(sentinel, timeout=30)


class TestRegistryKeepsTombstones:
    def test_discard_claimed_keeps_tombstones(self):
        """清除全部状态时只清认领标记：墓碑留给出队认领去清"""
        registry = PendingCancelRegistry()
        assert registry.claim("running-1") is False
        assert registry.claim("running-2") is False
        assert registry.try_cancel("cancelled") is True

        registry.discard_claimed()

        assert registry._entries == {"cancelled": registry._CANCELLED}
        assert registry.claim("cancelled") is True  # 出队：命中墓碑，丢弃
        assert registry._entries == {}


class TestCancelSurvivesStatusClear:
    @pytest.mark.parametrize("clear_all", [False, True], ids=["clear_one", "clear_all"])
    def test_clearing_status_does_not_revive_cancelled_pending_task(self, bounded_pool, clear_all):
        """取消成功 → 清除状态记录 → worker 才出队：任务必须仍然不执行"""
        gate = threading.Event()
        finished = []
        executed = []
        manager = TaskManager()
        try:
            blockers = [manager.submit_task(_blocker, gate, finished) for _ in range(POOL_SIZE)]
            _saturate(manager, blockers)
            task_id = manager.submit_task(executed.append, "victim")
            assert manager.cancel_task(task_id) is True

            if clear_all:
                manager.clear_task_status()
            else:
                manager.clear_task_status(task_id)
            assert manager.get_task_status(task_id) is None

            registry = manager.status_manager.pending_cancel_registry
            # 墓碑必须留着；清除全部状态时，运行中任务的认领标记照常清掉
            assert registry._entries.get(task_id) == registry._CANCELLED
            if clear_all:
                assert set(registry._entries) == {task_id}

            gate.set()
            _drain(manager, finished)
            # victim 已被出队处理：墓碑由出队认领清除，认领标记随任务结束释放
            assert registry._entries == {}
        finally:
            gate.set()
            manager.shutdown()

        assert executed == [], "清除状态记录让已取消的任务复活了"

    def test_clear_all_keeps_every_cancelled_pending_task_cancelled(self, bounded_pool):
        """清除全部状态时，队列里所有已取消的待命任务都不得复活，未取消的照常执行"""
        gate = threading.Event()
        finished = []
        executed = []
        manager = TaskManager()
        try:
            blockers = [manager.submit_task(_blocker, gate, finished) for _ in range(POOL_SIZE)]
            _saturate(manager, blockers)
            victims = [manager.submit_task(executed.append, i) for i in range(50)]
            keep = manager.submit_task(executed.append, "keep")
            assert all(manager.cancel_task(tid) for tid in victims)

            manager.clear_task_status()

            gate.set()
            _drain(manager, finished)
        finally:
            gate.set()
            manager.shutdown()

        assert executed == ["keep"]


def _blocker(gate, finished):
    """阻塞直到放行，然后记一笔"已结束"（状态记录可能已被清掉，不能靠状态等它）"""
    gate.wait(10)
    finished.append(1)


class TestShutdownClearsRegistry:
    def test_shutdown_leaves_no_cancel_entries(self, bounded_pool):
        """shutdown 清空队列后，取消注册表不残留"""
        gate = threading.Event()
        manager = TaskManager()
        try:
            blockers = [manager.submit_task(gate.wait, 10) for _ in range(POOL_SIZE)]
            _saturate(manager, blockers)
            victim = manager.submit_task(lambda: None)
            assert manager.cancel_task(victim) is True
            registry = manager.status_manager.pending_cancel_registry
            assert registry._entries.get(victim) == registry._CANCELLED
        finally:
            gate.set()
            manager.shutdown()

        assert registry._entries == {}
