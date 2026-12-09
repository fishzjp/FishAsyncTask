"""A submission is accepted at insertion, not at the start or end of the call."""

import concurrent.futures
import threading
import uuid

import pytest

import fish_async_task._adapters as adapters
import fish_async_task.task_channel as task_channel
from fish_async_task import TaskManager
from fish_async_task._adapters import (
    _PythonPriorityTaskQueueAdapter,
    _RustPriorityTaskQueueAdapter,
    is_rust_available,
)


class SingleWorker(TaskManager):
    """Keep the only worker occupied when testing already accepted work."""

    DEFAULT_MIN_WORKERS = 1
    DEFAULT_MIN_MAX_WORKERS = 1
    CPU_MULTIPLIER = 0
    DEFAULT_THREAD_JOIN_TIMEOUT = 0.1


@pytest.mark.parametrize(
    "adapter",
    [
        _PythonPriorityTaskQueueAdapter,
        pytest.param(
            _RustPriorityTaskQueueAdapter,
            marks=pytest.mark.skipif(not is_rust_available(), reason="Rust 扩展不可用"),
        ),
    ],
)
@pytest.mark.parametrize("already_inserted", [False, True], ids=["close-first", "insert-first"])
def test_shutdown_admission_order(monkeypatch, adapter, already_inserted):
    """Make shutdown cross the real put boundary in either order."""
    monkeypatch.setattr(task_channel, "get_priority_queue", adapter)
    key = f"shutdown-admission-{uuid.uuid4()}"
    pool = SingleWorker(key)
    occupied = threading.Event()
    release_worker = threading.Event()
    paused = threading.Event()
    resume = threading.Event()
    executed = threading.Event()
    ids = []

    def hold_worker():
        occupied.set()
        release_worker.wait(5)

    try:
        pool.submit_task(hold_worker)
        assert occupied.wait(3)
        workers = list(pool.worker_threads)
        put = pool.task_queue.put_task

        def pause_put(task, *args, **kwargs):
            ids.append(task[0])
            if already_inserted:
                put(task, *args, **kwargs)
            paused.set()
            assert resume.wait(3)
            if not already_inserted:
                put(task, *args, **kwargs)

        monkeypatch.setattr(pool.task_queue, "put_task", pause_put)
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as submitter:
            submitted = submitter.submit(pool.submit_task, executed.set)
            try:
                assert paused.wait(3)
                pool.shutdown()
            finally:
                resume.set()
            if already_inserted:
                assert submitted.result(timeout=3) == ids[0]
            else:
                with pytest.raises(RuntimeError, match="cannot submit tasks after shutdown"):
                    submitted.result(timeout=3)

        assert not executed.is_set()
        assert pool.get_task_status(ids[0]) is None
        with pytest.raises(ValueError):
            pool.get_task_result(ids[0], timeout=0.1)
        assert pool.task_queue.qsize() == 0
        assert ids[0] not in pool.task_queue._payloads
    finally:
        resume.set()
        release_worker.set()
        SingleWorker.destroy_instance(key)
        for thread in locals().get("workers", []):
            thread.join(timeout=3)
            assert not thread.is_alive()


def test_manager_falls_back_when_native_queue_cannot_close(monkeypatch):
    """升级了 Python 源码但没重建扩展时，原生队列不能用于新任务池。"""

    class OldQueue:
        def __init__(self, maxsize):
            self.inner = _PythonPriorityTaskQueueAdapter(maxsize)

        def put(self, priority, task_id, submit_time, block, timeout):
            self.inner.put(task_id, priority, block, timeout)
            return True

        def get(self, block, timeout):
            return self.inner.get(block, timeout)

    monkeypatch.setattr(adapters, "_rust_available", lambda: True)
    monkeypatch.setattr(adapters, "PyPriorityTaskQueue", OldQueue)
    channel = task_channel.TaskChannel(maxsize=1)
    task = ("sent", str, (42,), {})
    channel.put_task(task)
    assert channel.get(block=False) == task
    assert channel.close_admission()
