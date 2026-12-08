"""稳定性回归测试

锁定生命周期缺陷的修复，逐项独立验收：
- 任务函数抛 SystemExit 等异常：按普通任务失败处理（落 failed 终态、
  get_task_result 重抛原始异常、worker 存活、池不瘫痪）；
  KeyboardInterrupt 记为失败（"任务被中断"），执行它的 worker 不退出
- shutdown 后状态表稳定：in-flight 任务迟到的终态写入被丢弃，不会
  出现"幽灵复活"，其等待者仍能拿到结果
- shutdown 后 submit 拒收（与 ThreadPoolExecutor 对齐）：RuntimeError，
  with 块退出路径同样拒收，双次 shutdown 幂等
- 句柄注册表有界：登记过等待句柄的任务全部了结后注册表清空

注意：TaskManager 是单例注册表，每个测试必须使用独立 instance_key。
"""

import threading
import time
from concurrent.futures import wait

import pytest

from fish_async_task import TaskManager
from fish_async_task.task_status import FutureRegistry

_TERMINAL = ("completed", "failed", "cancelled")


def _wait_terminal(manager: TaskManager, task_id: str, timeout: float = 10.0) -> dict:
    """轮询直至任务进入终态（completed/failed/cancelled）"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = manager.get_task_status(task_id)
        if status is not None and status["status"] in _TERMINAL:
            return status
        time.sleep(0.02)
    current = manager.get_task_status(task_id)
    pytest.fail(f"任务 {task_id} 在 {timeout}s 内未达终态，实际: {current}")


# ---- 任务函数（模块级，无闭包引用）----


class _AbortTask(BaseException):
    """任务函数自定义的控制流异常：BaseException 子类，不被 except Exception 捕获"""


def _raise_sysexit(code: int) -> None:
    raise SystemExit(code)


def _raise_custom_base_exception() -> None:
    raise _AbortTask("abort-42")


def _raise_keyboard_interrupt() -> None:
    raise KeyboardInterrupt()


def _slow_task(seconds: float, result: str) -> str:
    time.sleep(seconds)
    return result


class TestTaskBaseException:
    """任务函数抛 SystemExit 等 BaseException：普通任务失败，worker 存活"""

    def test_sysexit_fails_and_reraises_original(self):
        """SystemExit 任务落 failed 终态，get_task_result 重抛原始异常"""
        manager = TaskManager(instance_key="stab_sysexit_result")
        try:
            task_id = manager.submit_task(_raise_sysexit, 3)
            status = _wait_terminal(manager, task_id)
            assert status["status"] == "failed"
            assert status["error"] == "3"  # str(SystemExit(3))
            # 原始异常保真：类型与退出码重抛
            with pytest.raises(SystemExit) as exc_info:
                manager.get_task_result(task_id, timeout=5)
            assert exc_info.value.code == 3
        finally:
            manager.shutdown()

    def test_pool_survives_sysexit(self):
        """SystemExit 后池不瘫痪：后续任务成功完成，worker 无静默减员

        新实例初始池 = DEFAULT_MIN_WORKERS = 1：修复前唯一 worker 静默
        死亡，后续任务永驻 pending（池瘫痪）。
        """
        manager = TaskManager(instance_key="stab_sysexit_pool")
        try:
            assert manager.min_workers == 1
            sysexit_id = manager.submit_task(_raise_sysexit, 1)
            _wait_terminal(manager, sysexit_id)

            # 池存活证据 1：后续正常任务成功完成
            follow_id = manager.submit_task(lambda: "pool-alive")
            assert manager.get_task_result(follow_id, timeout=10) == "pool-alive"

            # 池存活证据 2：worker_threads 无静默减员（列表成员全部存活）
            threads = list(manager.worker_threads)
            assert len(threads) >= 1
            assert all(t.is_alive() for t in threads), "worker 线程静默死亡"
        finally:
            manager.shutdown()

    def test_sysexit_with_task_timeout_configured(self, monkeypatch):
        """task_timeout 模式（任务跑在独立线程）下同样落 failed

        修复前任务线程静默退出，任务被记为 completed 且结果为 None
        （失败被吞）。
        """
        monkeypatch.setenv("TASK_TIMEOUT", "30")
        manager = TaskManager(instance_key="stab_sysexit_timeout")
        try:
            task_id = manager.submit_task(_raise_sysexit, 3)
            status = _wait_terminal(manager, task_id)
            assert status["status"] == "failed"
            with pytest.raises(SystemExit) as exc_info:
                manager.get_task_result(task_id, timeout=5)
            assert exc_info.value.code == 3
        finally:
            manager.shutdown()

    def test_other_base_exception_subclass_fails_and_reraises(self):
        """自定义 BaseException 子类同样落 failed；在飞句柄以原始异常回填；
        worker 存活（后续任务正常完成）"""
        manager = TaskManager(instance_key="stab_baseexc")
        try:
            task_id = manager.submit_task(_raise_custom_base_exception)
            future = manager.get_future(task_id)
            with pytest.raises(_AbortTask, match="abort-42"):
                future.result(timeout=5)
            assert _wait_terminal(manager, task_id)["status"] == "failed"

            follow_id = manager.submit_task(lambda: "pool-alive")
            assert manager.get_task_result(follow_id, timeout=10) == "pool-alive"
        finally:
            manager.shutdown()

    def test_keyboardinterrupt_records_failure(self):
        """KeyboardInterrupt：任务记为失败（"任务被中断"），异常不再从线程里穿出"""
        manager = TaskManager(instance_key="stab_keyboardinterrupt")
        try:
            task_id = manager.submit_task(_raise_keyboard_interrupt)
            status = _wait_terminal(manager, task_id)
            assert status["status"] == "failed"
            assert status["error"] == "任务被中断"
        finally:
            manager.shutdown()

    def test_keyboardinterrupt_keeps_worker_alive(self, monkeypatch):
        """任务抛出 KeyboardInterrupt 后，同一个工作线程还能接着执行任务"""
        monkeypatch.delenv("TASK_TIMEOUT", raising=False)
        monkeypatch.setattr(TaskManager, "DEFAULT_MIN_WORKERS", 1)
        monkeypatch.setattr(TaskManager, "DEFAULT_MIN_MAX_WORKERS", 1)
        monkeypatch.setattr(TaskManager, "CPU_MULTIPLIER", 0)

        interrupted_on = []

        def interrupt():
            interrupted_on.append(threading.current_thread())
            raise KeyboardInterrupt()

        manager = TaskManager(instance_key="stab_ki_worker")
        try:
            interrupted = manager.submit_task(interrupt)
            with pytest.raises(RuntimeError, match="任务被中断"):
                manager.get_task_result(interrupted, timeout=5)

            follow = manager.submit_task(threading.current_thread)
            assert manager.get_task_result(follow, timeout=5) is interrupted_on[0]
        finally:
            manager.shutdown()


class TestShutdownStatusStability:
    """shutdown 后状态表稳定，无幽灵复活"""

    def test_status_stays_cleared_after_shutdown(self):
        """任务 sleep 超过 join 超时：shutdown 返回后无论任务何时完成，
        get_task_status 恒为 None；其等待者仍能拿到结果"""
        manager = TaskManager(instance_key="stab_shutdown_ghost")
        try:
            # 正常路径先验证：非 shutdown 状态写入正常
            done_id = manager.submit_task(lambda: "fast-ok")
            assert manager.get_task_result(done_id, timeout=5) == "fast-ok"
            assert manager.get_task_status(done_id)["status"] == "completed"

            # in-flight 任务：sleep 3.5s > join 超时 2s
            slow_id = manager.submit_task(_slow_task, 3.5, "slow-done")
            slow_future = manager.get_future(slow_id)  # 在飞登记等待句柄
            time.sleep(0.5)  # 确保已被 worker 认领
            assert manager.get_task_status(slow_id)["status"] == "running"

            t0 = time.monotonic()
            manager.shutdown()  # 有界 join（2s）超时返回，任务仍在后台
            elapsed = time.monotonic() - t0
            assert elapsed < 3.0, f"shutdown 应有界返回，实际耗时 {elapsed:.2f}s"

            # 等任务在后台完成（3.5s）并越过其迟到的状态写入时点
            time.sleep(4.0)
            assert (
                manager.get_task_status(slow_id) is None
            ), "幽灵复活：shutdown 清空后状态被迟到写入复活"
            # 正常完成的任务状态同样不复活
            assert manager.get_task_status(done_id) is None
            # 迟到的是状态写入，不是结果：句柄回填走 worker 完成路径
            assert slow_future.result(timeout=0) == "slow-done"
        finally:
            # shutdown 已在断言前调用；重复调用幂等
            manager.shutdown()


class TestSubmitAfterShutdown:
    """shutdown 后 submit 拒收（与 ThreadPoolExecutor 对齐），with 块路径同语义"""

    def test_submit_after_shutdown_raises(self):
        """shutdown 后 submit_task 抛 RuntimeError；双次 shutdown 幂等"""
        manager = TaskManager(instance_key="stab_submit_reject")
        # shutdown 前 submit 正常
        task_id = manager.submit_task(lambda: 1)
        assert manager.get_task_result(task_id, timeout=5) == 1

        manager.shutdown()
        manager.shutdown()  # 双次 shutdown 幂等（第二次 no-op）

        with pytest.raises(RuntimeError, match="cannot submit tasks after shutdown"):
            manager.submit_task(lambda: 2)

    def test_with_block_exit_rejects_submit(self):
        """with 块退出（__exit__ → shutdown）后同样拒收"""
        with TaskManager(instance_key="stab_submit_with_block") as manager:
            task_id = manager.submit_task(lambda: 1)
            assert manager.get_task_result(task_id, timeout=5) == 1

        with pytest.raises(RuntimeError, match="cannot submit tasks after shutdown"):
            manager.submit_task(lambda: 2)


class TestFutureRegistryBounded:
    """句柄注册表有界性：登记过等待句柄的任务全部了结后，注册表清空"""

    def test_registry_empty_after_all_waiters_resolved(self):
        """登记在飞句柄的任务全部了结后，注册表清空

        含一个 SystemExit 任务：修复前该路径永不回填，是注册表的泄漏入口。
        """
        release = threading.Event()
        manager = TaskManager(instance_key="stab_registry")
        try:
            registry = manager.status_manager.future_registry
            assert isinstance(registry, FutureRegistry)

            # 闸门任务占住唯一的 worker，并禁扩容：登记期间没有任何任务
            # 被消费，句柄必然在飞（不依赖机器快慢）。任务数保持在队列
            # 容量（1000）之内，否则阻塞式提交会等到死锁
            manager.worker_manager.max_workers = 1
            manager.submit_task(release.wait)
            futures = [
                manager.get_future(manager.submit_task(lambda i=i: i, block=True))
                for i in range(900)
            ]
            sysexit_future = manager.get_future(manager.submit_task(_raise_sysexit, 2))
            assert len(registry._futures) == 901, "登记期间句柄应全部在飞"

            release.set()  # 放开闸门，worker 开始消费
            _, not_done = wait(futures + [sysexit_future], timeout=60)
            assert not not_done, f"{len(not_done)} 个句柄在 60s 内未了结"
            assert [f.result(timeout=0) for f in futures] == list(range(900))
            assert isinstance(sysexit_future.exception(timeout=0), SystemExit)

            assert (
                len(registry._futures) == 0
            ), f"全部了结后注册表仍有 {len(registry._futures)} 个残留句柄"
        finally:
            release.set()  # 断言失败时也放开被闸门占住的 worker
            manager.shutdown()
