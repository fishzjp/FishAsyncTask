快速开始
========

安装
----

从 PyPI 安装（推荐）::

    pip install fish-async-task

或从源码安装::

    git clone https://github.com/fishzjp/FishAsyncTask.git
    cd FishAsyncTask
    pip install .

基础用法
--------

创建任务管理器
~~~~~~~~~~~~~~

.. code-block:: python

    from fish_async_task import TaskManager

    # 使用默认实例
    manager = TaskManager()

    # 不同业务模块可使用独立实例（单例模式，按 instance_key 区分）
    order_manager = TaskManager(instance_key="order")

TaskManager 是线程池任务管理器：工作线程数自动伸缩，
空闲时保持最少 1 个线程，负载升高时最多扩展到 ``max(4, CPU 核心数 × 4)`` 个。

提交任务
~~~~~~~~

.. code-block:: python

    def process_data(data):
        # 处理数据
        return data * 2

    # 位置参数和关键字参数直接透传给任务函数
    task_id = manager.submit_task(process_data, 42)
    task_id = manager.submit_task(process_data, data=42)

``submit_task`` 的完整签名::

    submit_task(func, *args, block=False, timeout=None, priority=None, **kwargs)

- ``block`` / ``timeout``：队列满时的提交行为。默认非阻塞，
  队列满立即抛出 ``queue.Full``；``block=True`` 时等待队列有空位，
  ``timeout`` 为最长等待秒数
- ``priority``：任务优先级，数字越小优先级越高，默认为 5。
  它是保留关键字参数，不会透传给任务函数

.. note::

    TaskManager 基于线程池执行同步函数。
    协程函数（``async def``）不会被自动 await，
    请传入普通同步函数。

获取结果
~~~~~~~~

阻塞等待结果
^^^^^^^^^^^^

.. code-block:: python

    # 等待任务完成并获取结果（默认一直等待）
    result = manager.get_task_result(task_id)

    # 带超时的等待
    try:
        result = manager.get_task_result(task_id, timeout=10)
    except TimeoutError:
        print("任务超时")

``get_task_result`` 的行为：

- 任务成功：返回任务函数的返回值
- 任务失败：抛出 ``RuntimeError``，消息中携带任务错误信息
- 任务不存在（未提交或状态已被清理）：抛出 ``ValueError``
- 超时：抛出 ``TimeoutError``

非阻塞查询
^^^^^^^^^^

.. code-block:: python

    # 查询任务状态（不阻塞）
    status = manager.get_task_status(task_id)
    if status is None:
        print("任务不存在或状态已被清理")
    elif status["status"] == "completed":
        result = status["result"]
    elif status["status"] == "failed":
        error = status["error"]
    else:
        print(f"任务状态: {status['status']}")  # pending / running

批量提交与收集结果
~~~~~~~~~~~~~~~~~~

.. code-block:: python

    task_ids = [manager.submit_task(process_data, i) for i in range(100)]

    results = [manager.get_task_result(task_id, timeout=60) for task_id in task_ids]

使用优先级
~~~~~~~~~~

.. code-block:: python

    # 数字越小越先执行（默认优先级为 5）
    manager.submit_task(urgent_task, priority=1)
    manager.submit_task(normal_task, priority=5)
    manager.submit_task(batch_task, priority=10)

任务取消
--------

任务取消是协作式的：任务函数需要自行检查取消事件并退出。

.. code-block:: python

    from fish_async_task import TaskManager
    from fish_async_task.performance.task_cancellation import (
        TaskCancellationManager,
    )

    manager = TaskManager()
    cancel_mgr = TaskCancellationManager()

    def long_job(n, cancel_event):
        # 通过 register_task 注册后，cancel_event 会关联到任务 ID
        for i in range(n):
            if cancel_event.is_cancelled():
                return None  # 协作式退出
            # ... 处理逻辑 ...
        return "done"

    # 注册可取消任务，拿到取消事件
    cancel_event = cancel_mgr.register_task("job-1", long_job, args=(10_000_000,))

    # 提交到任务管理器（cancel_event 透传给任务函数）
    task_id = manager.submit_task(long_job, 10_000_000, cancel_event=cancel_event)

    # 需要时发起取消，任务函数在下次检查时退出
    cancel_mgr.cancel_task("job-1")

资源清理
--------

优雅关闭
~~~~~~~~

.. code-block:: python

    # 关闭管理器：停止接收新任务，等待工作线程退出（最多 2 秒），
    # 并清空队列与任务状态。重复调用是安全的（幂等）。
    manager.shutdown()

上下文管理器
~~~~~~~~~~~~

.. code-block:: python

    # 推荐：退出 with 块时自动调用 shutdown()
    with TaskManager() as manager:
        task_id = manager.submit_task(some_task)
        result = manager.get_task_result(task_id)

    # 注意：TaskManager 是单例，退出 with 块会关闭该 instance_key
    # 对应的共享实例；之后需重新创建实例才能继续使用

完整示例
--------

Web 后台任务
~~~~~~~~~~~~

.. code-block:: python

    from fish_async_task import TaskManager
    import time

    # 全局任务管理器
    task_manager = TaskManager()

    def process_order(order_id):
        """处理订单"""
        time.sleep(2)  # 模拟耗时操作
        return {"order_id": order_id, "status": "completed"}

    # 提交任务
    task_id = task_manager.submit_task(process_order, "ORDER-12345")

    # 阻塞等待处理结果
    result = task_manager.get_task_result(task_id, timeout=30)
    print(f"处理结果: {result}")

数据批量处理
~~~~~~~~~~~~

.. code-block:: python

    from fish_async_task import TaskManager

    def process_row(row):
        """处理单行数据"""
        return row * 2

    with TaskManager() as manager:
        # 批量提交任务
        task_ids = [manager.submit_task(process_row, row) for row in range(1000)]

        # 收集结果
        results = [manager.get_task_result(task_id, timeout=60) for task_id in task_ids]

    print(f"处理完成，共 {len(results)} 条记录")
