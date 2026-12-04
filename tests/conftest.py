"""测试会话级安全网：兜底关闭遗留的后台线程。

背景：daemon 工作线程可能阻塞在 Rust 扩展的原生等待（``py.detach`` 内的
``recv_timeout``）。若某个测试未调用 ``shutdown()``，这些线程会存活到解释器
退出；在 ``Py_Finalize`` 阶段从原生等待中唤醒并重新 attach 会触发
``FATAL: exception not rethrown``（SIGABRT，exit 134）——测试本身已全部
通过但进程崩溃，CI 随机翻红（复现率约 1/13）。

此 conftest 通过 weakref 登记测试期间创建的所有 ``TaskManager`` 与
``TaskResourceManager``，在会话结束时对仍然运行中的实例执行兜底关闭，
确保进入解释器关闭期之前已无 daemon 线程阻塞在原生代码里。
"""

import weakref

from fish_async_task import TaskManager
from fish_async_task.performance.resource_manager import TaskResourceManager

# 弱引用集合：测试自身持有强引用，这里只观察，不延长对象生命周期
_managers = weakref.WeakSet()
_resource_managers = weakref.WeakSet()


def _wrap_init(original_init, registry):
    def init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        registry.add(self)

    return init


TaskManager.__init__ = _wrap_init(TaskManager.__init__, _managers)  # type: ignore[method-assign]
TaskResourceManager.__init__ = _wrap_init(  # type: ignore[method-assign]
    TaskResourceManager.__init__, _resource_managers
)


def pytest_sessionfinish(session, exitstatus):  # noqa: ARG001
    """会话结束：兜底关闭仍未 shutdown 的管理器，消除退出期 abort 竞态。"""
    for manager in list(_managers):
        try:
            # shutdown() 自带幂等守卫（已关闭则直接返回）
            manager.shutdown()
        except Exception:  # noqa: BLE001  # 兜底路径不允许抛异常
            pass

    for manager in list(_resource_managers):
        try:
            manager.stop()
        except Exception:  # noqa: BLE001
            pass
