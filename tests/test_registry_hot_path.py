"""
注册表热路径：取消认领协议与句柄回填

每个任务的执行路径上有三次注册表操作：出队时 ``claim``、结束时 ``release``、
完成后 ``resolve``。这里断言三件事：

1. 热路径不依赖注册表的锁——锁被别的线程持有时，这三次操作仍然立即返回
2. 取消协议的每一步都是单个原子操作：用条目表的替身把另一侧的操作精确
   插进"先查再写"的两步之间（确定性——真实线程在 GIL 下撞不上这个窗口）
3. 不变量在真实线程并发下成立：返回 True 的取消与"任务被执行"从不并存
"""

import itertools
import threading
import time

import pytest

from fish_async_task import TaskManager
from fish_async_task.task_manager import TaskManager as TaskManagerClass
from fish_async_task.task_status import FutureRegistry, PendingCancelRegistry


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


def _run_while_lock_held(registry, action):
    """在测试线程持有注册表锁期间，从另一个线程执行 action（须在 2 秒内返回）"""
    thread = threading.Thread(target=action)
    with registry._lock:  # 模拟稀有侧操作（try_cancel / clear）正在进行
        thread.start()
        thread.join(timeout=2.0)
        assert not thread.is_alive(), "操作阻塞在注册表锁上"
    thread.join(timeout=2.0)


class TestHotPathDoesNotWaitForLock:
    def test_claim_does_not_wait_for_the_registry_lock(self):
        """worker 出队认领：注册表锁被持有时也必须立即返回"""
        registry = PendingCancelRegistry()
        results = []
        _run_while_lock_held(registry, lambda: results.append(registry.claim("t1")))
        assert results == [False]
        assert registry._entries == {"t1": registry._CLAIMED}

    def test_release_does_not_wait_for_the_registry_lock(self):
        """任务结束释放认领：注册表锁被持有时也必须立即返回"""
        registry = PendingCancelRegistry()
        assert registry.claim("t1") is False
        _run_while_lock_held(registry, lambda: registry.release("t1"))
        assert registry._entries == {}

    @pytest.mark.parametrize(
        "resolve",
        ["resolve", "resolve_exception", "resolve_cancelled"],
    )
    def test_resolve_without_waiters_does_not_wait_for_the_registry_lock(self, resolve):
        """没有登记句柄时，回填不取锁、不 pop——锁被持有时也必须立即返回"""
        registry = FutureRegistry()
        args = {
            "resolve": ("t1", 1),
            "resolve_exception": ("t1", "boom"),
            "resolve_cancelled": ("t1",),
        }[resolve]
        _run_while_lock_held(registry, lambda: getattr(registry, resolve)(*args))
        assert registry._futures == {}


class TestCancelProtocolOrders:
    """两侧的原子操作在各个先后次序下的结果（单个任务 id）"""

    def test_cancel_then_claim_discards(self):
        registry = PendingCancelRegistry()
        assert registry.try_cancel("t1") is True
        assert registry.claim("t1") is True  # 命中墓碑：worker 丢弃
        assert registry._entries == {}

    def test_claim_then_cancel_refuses(self):
        registry = PendingCancelRegistry()
        assert registry.claim("t1") is False  # 认领成功：worker 执行
        assert registry.try_cancel("t1") is False
        registry.release("t1")
        assert registry._entries == {}

    def test_cancel_after_release_writes_tombstone_for_status_recheck(self):
        """任务已结束后的取消：注册表层返回 True，由 cancel_task 的状态复查撤回"""
        registry = PendingCancelRegistry()
        assert registry.claim("t1") is False
        registry.release("t1")
        assert registry.try_cancel("t1") is True
        registry.revert("t1")
        assert registry._entries == {}

    def test_duplicate_cancel_refused(self):
        registry = PendingCancelRegistry()
        assert registry.try_cancel("t1") is True
        assert registry.try_cancel("t1") is False

    def test_claim_after_revert_executes(self):
        registry = PendingCancelRegistry()
        assert registry.try_cancel("t1") is True
        registry.revert("t1")
        assert registry.claim("t1") is False
        registry.release("t1")
        assert registry._entries == {}


class _Probed(dict):
    """条目表的替身："预查"（in）返回之后立刻执行一次回调

    把另一侧的操作精确插进"先查再写"的两步之间。真实线程在 GIL 下
    撞不上这个窗口（只有两条字节码宽），靠并发碰运气测不到。
    """

    def __init__(self, after_probe):
        super().__init__()
        self._after_probe = after_probe

    def __contains__(self, key):
        found = super().__contains__(key)
        self._after_probe(key)
        return found


class _ProbedAfterGet(dict):
    """条目表的替身："预查"（get）返回之后立刻执行一次回调"""

    def __init__(self, after_get):
        super().__init__()
        self._after_get = after_get

    def get(self, key, default=None):
        value = super().get(key, default)
        self._after_get(key)
        return value


class _Traced(dict):
    """条目表的替身：记录注册表对它的每一步访问"""

    def __init__(self):
        super().__init__()
        self.trace = []

    def __contains__(self, key):
        self.trace.append("read")
        return super().__contains__(key)

    def get(self, key, default=None):
        self.trace.append("read")
        return super().get(key, default)

    def __getitem__(self, key):
        self.trace.append("read")
        return super().__getitem__(key)

    def setdefault(self, key, default=None):
        self.trace.append("setdefault")
        return super().setdefault(key, default)

    def __setitem__(self, key, value):
        self.trace.append("assign")
        super().__setitem__(key, value)

    def pop(self, *args):
        self.trace.append("pop")
        return super().pop(*args)

    def __delitem__(self, key):
        self.trace.append("delete")
        super().__delitem__(key)


class TestCancelProtocolIsAtomic:
    """两侧的每个操作都必须是单个原子操作（确定性，不靠线程碰撞）"""

    def test_cancel_write_does_not_overwrite_a_claim_made_after_its_probe(self):
        """预查时还没有认领，写入前 worker 认领了：取消必须失败"""
        registry = PendingCancelRegistry()
        claims = []
        registry._entries = _Probed(lambda key: claims.append(registry.claim(key)))

        assert registry.try_cancel("t1") is False
        assert claims == [False]
        assert registry._entries == {"t1": registry._CLAIMED}

    def test_claim_has_no_read_before_its_write(self):
        """认领不能拆成"先查再写"：读与写之间取消可以插进来写下墓碑，
        随后的无条件写入会把墓碑盖掉——取消返回 True 而任务照常执行"""
        registry = PendingCancelRegistry()
        traced = _Traced()
        registry._entries = traced

        assert registry.claim("fresh") is False
        assert traced.trace == ["setdefault"]

        traced.trace.clear()
        assert registry.try_cancel("doomed") is True
        traced.trace.clear()
        assert registry.claim("doomed") is True
        assert traced.trace == ["setdefault", "pop"]  # 条件写入命中墓碑 → 清除

    def test_release_has_no_read_before_its_delete(self):
        """释放不能拆成"先查再删"：读与删之间条目可能已被清掉，删除会抛错，
        而 release 在 worker 的 finally 里"""
        registry = PendingCancelRegistry()
        traced = _Traced()
        registry._entries = traced
        assert registry.claim("t1") is False

        traced.trace.clear()
        registry.release("t1")
        assert traced.trace == ["pop"]
        assert dict(traced) == {}

    def test_revert_tolerates_a_claim_landing_between_its_check_and_its_delete(self):
        """撤回墓碑：预查到墓碑之后、删除之前，worker 可能已认领并清掉它

        那时删除必须落空而不是抛错——revert 在 cancel_task 的调用栈里，
        claim 不取锁，锁挡不住这个交错。
        """
        registry = PendingCancelRegistry()
        assert registry.try_cancel("t1") is True
        claims = []
        probed = _ProbedAfterGet(lambda key: claims.append(registry.claim(key)))
        probed.update(registry._entries)
        registry._entries = probed

        registry.revert("t1")

        assert claims == [True]
        assert dict(probed) == {}


class TestCancelProtocolConcurrent:
    def test_cancel_never_wins_inside_a_claim(self):
        """认领成功到释放之间，取消不可能成功；认领标记在此期间不被改写

        记录每个任务上各事件的先后（共享的自增序号在 GIL 下是原子的）：
        "认领成功 → 取消成功 → 释放" 这个次序一旦出现，就说明有一侧不是
        单个原子操作，另一侧插进了中间。
        """
        registry = PendingCancelRegistry()
        ids = [f"t{i}" for i in range(3000)]
        sequence = itertools.count()
        events = {}
        rewritten = []
        barrier = threading.Barrier(6)

        def record(task_id, name):
            events.setdefault(task_id, []).append((next(sequence), name))

        def canceller():
            barrier.wait()
            for task_id in ids:
                if registry.try_cancel(task_id):
                    record(task_id, "cancel_ok")

        def worker(share):
            barrier.wait()
            for task_id in share:
                if registry.claim(task_id):
                    record(task_id, "discard")  # 命中墓碑：丢弃，条目已由 claim 清除
                    continue
                record(task_id, "claim_ok")
                if registry._entries.get(task_id) != registry._CLAIMED:
                    rewritten.append(task_id)
                registry.release(task_id)
                record(task_id, "release")

        shares = [ids[i::4] for i in range(4)]
        threads = [threading.Thread(target=canceller) for _ in range(2)]
        threads += [threading.Thread(target=worker, args=(share,)) for share in shares]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
            assert not thread.is_alive()

        orders = {tid: [name for _, name in sorted(items)] for tid, items in events.items()}
        bad = [
            tid for tid, names in orders.items() if names == ["claim_ok", "cancel_ok", "release"]
        ]
        assert bad == [], f"取消成功落在了认领与释放之间: {bad[:10]}"
        assert rewritten == []
        # 残留的只能是墓碑（取消落在任务结束之后；真实流程里由 cancel_task
        # 的状态复查撤回）——认领标记不得残留
        assert set(registry._entries.values()) <= {registry._CANCELLED}
        # 两条路径都要真的走过，否则上面的断言是空转：有的任务被丢弃，
        # 有的任务被认领执行（取消落在它结束之后才成功）
        walked = {name for names in orders.values() for name in names}
        assert {"discard", "claim_ok", "release", "cancel_ok"} <= walked

    def test_cancel_true_implies_not_executed_under_race(self, bounded_pool):
        """取消与出队同时发生：cancel_task 返回 True 的任务一个都没有执行"""
        pool_size = 4
        release_blockers = threading.Event()
        first_executed = threading.Event()
        executed = []
        cancelled_true = []
        racer_errors = []

        manager = TaskManager()
        try:
            blockers = [manager.submit_task(release_blockers.wait, 10) for _ in range(pool_size)]
            # 先证池饱和（4 个 worker 全阻塞），之后的提交稳定处于待命
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                running = [
                    tid
                    for tid in blockers
                    if (manager.get_task_status(tid) or {}).get("status") == "running"
                ]
                if len(running) == pool_size:
                    break
                time.sleep(0.02)
            assert len(running) == pool_size, "10s 内池未饱和"

            def quick(task_id):
                """记录执行；停一小会儿，让取消线程跟得上出队的速度"""
                executed.append(task_id)
                first_executed.set()
                time.sleep(0.0001)

            task_ids = [manager.submit_task(quick, i) for i in range(300)]

            # 池饱和时先取消一批：它们确定待命，确定返回 True——
            # 保证下面的断言不是空转
            pre_cancelled = task_ids[:50]
            assert all(manager.cancel_task(tid) for tid in pre_cancelled)
            raced = task_ids[50:]

            def release_then_cancel():
                try:
                    release_blockers.set()
                    # 至少一个被竞速的任务已经执行，再开始取消：
                    # 两边都确实发生了，才是真的竞速
                    assert first_executed.wait(10), "10s 内没有任务被执行"
                    for task_id in raced:
                        if manager.cancel_task(task_id):
                            cancelled_true.append(task_id)
                except BaseException as exc:  # 转交主线程断言
                    racer_errors.append(exc)

            racer = threading.Thread(target=release_then_cancel)
            racer.start()
            racer.join(timeout=30)
            assert not racer.is_alive()
            assert racer_errors == []

            # 等全部任务落终态（completed / cancelled），再核对
            deadline = time.monotonic() + 30
            pending = set(task_ids)
            while pending and time.monotonic() < deadline:
                pending = {
                    tid
                    for tid in pending
                    if (manager.get_task_status(tid) or {}).get("status")
                    not in ("completed", "failed", "cancelled")
                }
                if pending:
                    time.sleep(0.01)
            assert not pending, f"30s 内仍有 {len(pending)} 个任务未落终态"
            statuses = {tid: manager.get_task_status(tid)["status"] for tid in task_ids}
        finally:
            release_blockers.set()
            manager.shutdown()

        overlap = set(executed) & set(cancelled_true)
        assert not overlap, f"取消返回 True 却被执行: {sorted(overlap)[:10]}"
        assert executed, "worker 没有执行任何任务，这场竞速没有发生"
        assert all(statuses[tid] == "cancelled" for tid in cancelled_true)
