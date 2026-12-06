"""R2e 协作式检查点测试（预注册验收 1-4）

验收口径冻结于 rsi/EXPERIMENTS/R2e-cooperative-timeout.md，不得放宽：
1. task_timeout 配置 + 长任务循环查事件：观察到 is_set() 协作信号
   （任务侧时间戳证据），最终状态 failed/TimeoutError
2. get_cancel_event：超时模式同任务多次调用同一对象；未配置返回 None
3. current_task_id：超时分支任务内可取自身 task_id；默认路径 get() 返回 None
4. 未超时任务：事件不置位，正常完成路径清理注册表
"""

import threading
import time

import pytest

from fish_async_task import TaskManager, current_task_id


def _wait_status(manager: TaskManager, task_id: str, expected: str, timeout: float) -> dict:
    """轮询直至任务进入期望状态（沿用 test_cancellation 惯法）"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = manager.get_task_status(task_id)
        if status is not None and status["status"] == expected:
            return status
        time.sleep(0.02)
    current = manager.get_task_status(task_id)
    pytest.fail(f"任务 {task_id} 在 {timeout}s 内未进入 {expected} 状态，实际: {current}")


class TestCooperativeCancelSignal:
    """验收 1：超时模式协作信号可被任务函数观察到"""

    def test_cooperative_early_exit_on_timeout(self):
        """长任务循环查事件：超时到点观察到 is_set() 并尽早退出"""
        manager = TaskManager(instance_key="r2e_coop_exit")
        try:
            manager.task_timeout = 0.5
            evidence: dict = {}

            def cooperative_task() -> str:
                evidence["start"] = time.monotonic()
                tid = current_task_id.get()
                assert tid is not None, "超时分支任务内 current_task_id 应已 set"
                ev = manager.get_cancel_event(tid)
                assert ev is not None, "超时模式任务内应能取到取消事件"
                while time.monotonic() - evidence["start"] < 10.0:
                    if ev.is_set():
                        evidence["observed_at"] = time.monotonic()
                        return "cooperative-exit"
                    time.sleep(0.02)
                return "ran-to-completion"

            task_id = manager.submit_task(cooperative_task)
            status = _wait_status(manager, task_id, "failed", timeout=10)
            # 超时语义：停止等待 + 协作信号，任务状态 failed(TimeoutError)
            assert "超时" in status["error"]
            # 任务侧时间戳证据：观察到信号并早退，未跑满 10s
            # （留任务线程调度宽限——外部高负载下观察可能晚于状态落库数百 ms）
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and "observed_at" not in evidence:
                time.sleep(0.02)
            assert evidence.get("observed_at") is not None, "任务未观察到协作信号"
            elapsed = evidence["observed_at"] - evidence["start"]
            assert 0.3 <= elapsed <= 5.0, f"协作退出时点异常: {elapsed:.2f}s"
        finally:
            manager.shutdown()


class TestGetCancelEvent:
    """验收 2：事件对象身份与未配置语义"""

    def test_same_event_object_across_calls(self):
        """超时模式：同一任务多次调用返回同一事件对象"""
        manager = TaskManager(instance_key="r2e_event_identity")
        try:
            manager.task_timeout = 0.5
            release = threading.Event()
            task_id = manager.submit_task(lambda: (release.wait(), None)[1])

            ev = None
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                ev = manager.get_cancel_event(task_id)
                if ev is not None:
                    break
                time.sleep(0.01)
            assert ev is not None, "超时模式下事件应在任务启动时注册"
            assert manager.get_cancel_event(task_id) is ev
            release.set()
        finally:
            manager.shutdown()

    def test_none_without_timeout_config(self):
        """未配置 task_timeout：运行中与完成后均不注册事件"""
        manager = TaskManager(instance_key="r2e_event_none")
        try:
            assert manager.task_timeout is None
            task_id = manager.submit_task(lambda: 1)
            _wait_status(manager, task_id, "completed", timeout=5)
            assert manager.get_cancel_event(task_id) is None

            running_id = manager.submit_task(lambda: time.sleep(0.3))
            assert manager.get_cancel_event(running_id) is None, "默认路径不应注册事件"
            _wait_status(manager, running_id, "completed", timeout=5)
            assert manager.get_cancel_event("nonexistent-task") is None
        finally:
            manager.shutdown()


class TestCurrentTaskId:
    """验收 3：任务内自身标识"""

    def test_visible_in_timeout_branch(self):
        """超时分支任务内可取到自身 task_id"""
        manager = TaskManager(instance_key="r2e_ctx_timeout")
        try:
            manager.task_timeout = 5.0
            seen: dict = {}

            def capture() -> int:
                seen["tid"] = current_task_id.get()
                return 1

            task_id = manager.submit_task(capture)
            _wait_status(manager, task_id, "completed", timeout=5)
            assert seen["tid"] == task_id
        finally:
            manager.shutdown()

    def test_none_on_default_path(self):
        """默认路径（无 task_timeout）不 set，get() 返回 None"""
        manager = TaskManager(instance_key="r2e_ctx_default")
        try:
            seen: dict = {}

            def capture() -> int:
                seen["tid"] = current_task_id.get()
                return 1

            task_id = manager.submit_task(capture)
            _wait_status(manager, task_id, "completed", timeout=5)
            assert seen["tid"] is None
        finally:
            manager.shutdown()


class TestNormalCompletionCleanup:
    """验收 4：未超时任务事件不置位且完成路径清理"""

    def test_event_untouched_and_cleaned(self):
        manager = TaskManager(instance_key="r2e_cleanup")
        try:
            manager.task_timeout = 5.0
            ev_box: dict = {}

            def probe() -> int:
                ev_box["ev"] = manager.get_cancel_event(current_task_id.get())
                return 7

            task_id = manager.submit_task(probe)
            status = _wait_status(manager, task_id, "completed", timeout=5)
            assert status["result"] == 7
            assert ev_box["ev"] is not None
            assert not ev_box["ev"].is_set(), "未超时任务事件不应置位"

            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if manager.get_cancel_event(task_id) is None:
                    break
                time.sleep(0.01)
            assert manager.get_cancel_event(task_id) is None, "完成路径应清理事件注册"
        finally:
            manager.shutdown()
