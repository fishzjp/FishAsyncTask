"""关闭时，还没开始的任务的等待者要拿到明确结局。"""

import threading
import uuid
from concurrent.futures import CancelledError

import pytest

from fish_async_task import TaskManager


class FixedPool(TaskManager):
    """固定一个工作线程，关闭时只等一小会儿，便于构造确定性的关闭交错。"""

    DEFAULT_MIN_WORKERS = 1
    DEFAULT_MIN_MAX_WORKERS = 1
    CPU_MULTIPLIER = 0
    DEFAULT_THREAD_JOIN_TIMEOUT = 0.1


def make_pool():
    key = f"shutdown-settlement-{uuid.uuid4()}"
    return FixedPool(key), key


def occupy_worker(pool):
    """占住唯一的线程，返回（任务已开始的信号，允许结束的信号）和线程快照。"""
    started = threading.Event()
    release = threading.Event()

    def hold():
        started.set()
        release.wait(5)

    pool.submit_task(hold)
    assert started.wait(3)
    return release, list(pool.worker_threads)


def track_registration(pool):
    """在等待者登记时发出信号；供热路径不依赖轮询私有结构。"""
    registered = threading.Event()
    original = pool.get_future

    def tracked(task_id):
        future = original(task_id)
        registered.set()
        return future

    pool.get_future = tracked
    return registered


def cleanup(pool, key, release, workers):
    release.set()
    for worker in workers:
        worker.join(2)
    FixedPool.destroy_instance(key)


@pytest.mark.parametrize("api", ["get_task_result", "wait", "future"])
def test_queued_task_waiters_are_cancelled_on_shutdown(api):
    """三个等待入口在任务未开始就被关闭时都要返回，不能一直挂住。"""
    pool, key = make_pool()
    release = threading.Event()
    workers = []
    thread = None
    try:
        release, workers = occupy_worker(pool)
        ran = threading.Event()
        task_id = pool.submit_task(ran.set)
        registered = track_registration(pool)
        handle = pool.get_future(task_id) if api == "future" else None
        outcome = {}

        def waiter():
            try:
                if api == "get_task_result":
                    outcome["value"] = pool.get_task_result(task_id)
                elif api == "wait":
                    outcome["value"] = pool.wait([task_id])
                else:
                    outcome["value"] = handle.result()
            except BaseException as exc:  # noqa: BLE001 - 记录实际类型
                outcome["error"] = exc

        thread = threading.Thread(target=waiter, daemon=True)
        thread.start()
        assert registered.wait(2)

        pool.shutdown()
        thread.join(2)
        assert not thread.is_alive(), "关闭后等待者仍在阻塞"
        if api == "wait":
            done, not_done = outcome["value"]
            assert done == {task_id}
            assert not_done == set()
        else:
            assert isinstance(outcome.get("error"), CancelledError)
        assert not ran.is_set()
        assert pool.get_task_status(task_id) is None
        assert task_id not in pool.task_queue._payloads
    finally:
        if thread is not None:
            thread.join(2)
        cleanup(pool, key, release, workers)


def test_running_task_keeps_resolving_after_shutdown():
    """已经在跑的任务不受影响：它的等待者仍会拿到结果。"""
    pool, key = make_pool()
    started = threading.Event()
    release = threading.Event()
    workers = []
    try:
        def work():
            started.set()
            release.wait(5)
            return "done"

        task_id = pool.submit_task(work)
        assert started.wait(3)
        workers = list(pool.worker_threads)
        future = pool.get_future(task_id)
        pool.shutdown()
        assert not future.done()
        release.set()
        assert future.result(timeout=3) == "done"
    finally:
        cleanup(pool, key, release, workers)


def test_multiple_waiters_all_return_on_shutdown():
    """同一个未开始任务上的多个等待者都要被唤醒。"""
    pool, key = make_pool()
    release = threading.Event()
    workers = []
    threads = []
    try:
        release, workers = occupy_worker(pool)
        task_id = pool.submit_task(lambda: None)
        future = pool.get_future(task_id)
        errors = []

        def waiter():
            try:
                future.result()
            except BaseException as exc:  # noqa: BLE001 - 记录实际类型
                errors.append(exc)

        threads = [threading.Thread(target=waiter, daemon=True) for _ in range(3)]
        for thread in threads:
            thread.start()
        pool.shutdown()
        for thread in threads:
            thread.join(2)
            assert not thread.is_alive()
        assert len(errors) == 3
        assert all(isinstance(exc, CancelledError) for exc in errors)
    finally:
        for thread in threads:
            thread.join(2)
        cleanup(pool, key, release, workers)


def test_normal_completion_before_shutdown_is_unchanged():
    """关闭前已经拿到结果的任务不受新行为影响。"""
    pool, key = make_pool()
    try:
        task_id = pool.submit_task(lambda: 42)
        assert pool.get_task_result(task_id, timeout=3) == 42
        pool.shutdown()
        assert pool.get_task_status(task_id) is None
    finally:
        FixedPool.destroy_instance(key)


def test_queued_tasks_without_waiters_do_not_block_shutdown():
    """没有等待者时，关闭照常清空状态，不额外报错。"""
    pool, key = make_pool()
    release = threading.Event()
    workers = []
    try:
        release, workers = occupy_worker(pool)
        task_ids = [pool.submit_task(lambda: None) for _ in range(3)]
        pool.shutdown()
        for task_id in task_ids:
            assert pool.get_task_status(task_id) is None
    finally:
        cleanup(pool, key, release, workers)
