高级用法
========

多实例管理
-----------

FishAsyncTask 支持通过 ``instance_key`` 创建多个独立的任务管理器实例：

.. code-block:: python

    from fish_async_task import TaskManager

    # 创建不同业务模块的独立管理器
    order_manager = TaskManager(instance_key="order")
    payment_manager = TaskManager(instance_key="payment")
    notification_manager = TaskManager(instance_key="notification")

    # 每个管理器独立运行，互不干扰
    order_task = order_manager.submit_task(process_order)
    payment_task = payment_manager.submit_task(process_payment)
    notify_task = notification_manager.submit_task(send_notification)

    # 分别关闭
    order_manager.shutdown()
    payment_manager.shutdown()
    notification_manager.shutdown()

任务优先级
-----------

TaskManager 内置优先级队列，通过 ``priority`` 关键字参数提交：

.. code-block:: python

    # 数字越小越先执行（默认优先级为 5）
    manager.submit_task(critical_task, priority=1)    # 紧急任务
    manager.submit_task(normal_task, priority=5)      # 普通任务
    manager.submit_task(background_task, priority=10) # 后台任务

``priority`` 是保留关键字参数，不会透传给任务函数。

独立的优先级队列组件
~~~~~~~~~~~~~~~~~~~~

如果只需要队列本身（不含线程池），可以使用
``fish_async_task.performance`` 中的 ``PriorityTaskManager``：

.. code-block:: python

    from fish_async_task.performance import PriorityTaskManager

    # maxsize：队列最大长度，默认 1000
    pq = PriorityTaskManager(maxsize=1000)

    # 提交任务：返回任务 ID；priority 数字越小越先出队
    task_id = pq.submit_task(my_func, "arg1", priority=1)

    # 消费任务：取出优先级最高的任务（PrioritizedTask 对象）
    task = pq.get_task(timeout=1.0)

动态伸缩
--------

TaskManager 会根据负载自动调整工作线程数量，无需手动配置：

* 空闲时保持最少 1 个工作线程
* 队列积压时自动扩容，上限为 ``max(4, CPU 核心数 × 4)``
* 空闲线程超过 60 秒后自动回收

.. code-block:: python

    from fish_async_task import TaskManager

    manager = TaskManager()

    # 批量提交任务，管理器会自动扩展工作线程
    for i in range(100):
        manager.submit_task(some_task)

    # 任务完成后，空闲线程会在 60 秒后自动退出

任务状态管理
------------

获取任务详情
~~~~~~~~~~~~

.. code-block:: python

    status = manager.get_task_status(task_id)

    # 任务存在时，状态字典包含以下字段：
    {
        "status": "completed",   # pending / running / completed / failed
        "submit_time": 1234567890.0,   # 提交时间（Unix 时间戳）
        "start_time": 1234567891.0,    # 开始执行时间
        "end_time": 1234567892.0,      # 结束时间
        "result": ...,           # 仅 status == "completed" 时存在
        "error": ...,            # 仅 status == "failed" 时存在
    }

    # 任务不存在或状态已被清理时返回 None
    if status is None:
        print("任务不存在或状态已被清理")

.. note::

    任务状态默认保留 1 小时（环境变量 ``TASK_STATUS_TTL`` 可调），
    之后会被自动清理。需要长期保存结果，请在任务完成后及时取出。

清除状态
~~~~~~~~

.. code-block:: python

    manager.clear_task_status(task_id)   # 清除单条
    manager.clear_task_status()          # 清除全部（不影响正在执行的任务）

Rust 核心实现
--------------

FishAsyncTask 默认使用 Rust 核心实现：

.. code-block:: python

    from fish_async_task._rust import is_rust_available

    # 检查 Rust 核心是否已启用
    if is_rust_available():
        print("Rust 核心已启用，获得最佳性能")
    else:
        print("使用纯 Python 实现")

性能优势：

* **状态存储** - 使用 Rust 的 DashMap 实现并发安全的状态存储
* **优先级队列** - 基于 Rust 的二叉堆实现，支持高效的入队出队
* **任务依赖** - 使用 Petgraph 图库处理复杂的任务依赖关系
* **批量 API** - 减少跨语言调用开销，提升批量操作性能

性能组件
--------

``fish_async_task.performance`` 提供可选的性能优化组件。

批量状态更新
~~~~~~~~~~~~

.. code-block:: python

    from fish_async_task.performance import BatchedStatusUpdater

    # 将状态更新先写入缓冲区，批量刷入底层存储，减少锁竞争
    updater = BatchedStatusUpdater(
        buffer_size=100,      # 缓冲区满时自动刷新
        flush_interval=1.0,   # 每 1 秒定时刷新
    )

分片状态存储
~~~~~~~~~~~~

.. code-block:: python

    from fish_async_task.performance import ShardedTaskStatus

    # 按任务 ID 哈希分片，降低高并发下的锁竞争
    status_store = ShardedTaskStatus(shard_count=16)

    status_store.update_status(task_id, {"status": "running"})
    status_store.get_status(task_id)

性能监控
--------

.. code-block:: python

    from fish_async_task.performance import (
        PerformanceMetrics,
        SystemHealthMonitor,
    )

    # 记录任务指标，查看分位数
    metrics = PerformanceMetrics(max_history=1000)
    metrics.record_task_completed(execution_time=0.12, queue_wait_time=0.01)
    metrics.record_task_failed(execution_time=0.05)

    print(metrics.get_metrics())
    print(metrics.get_percentiles(percentiles=[50, 95, 99]))

    # 系统健康检查：value_func 从指标字典计算检查值，配合阈值判定状态
    monitor = SystemHealthMonitor()
    monitor.register_health_check(
        "queue_size",
        value_func=lambda metrics: metrics.get("queue_size", 0),
        threshold=900,
    )
    print(monitor.get_health_status())

自适应伸缩
----------

``AdaptiveWorkerManager`` 是伸缩决策组件：根据队列大小、CPU 使用率
和任务耗时给出扩缩容建议，供自建线程池参考。

.. code-block:: python

    from fish_async_task.performance import AdaptiveWorkerManager

    scaler = AdaptiveWorkerManager(
        min_workers=2,
        max_workers=10,
        cpu_threshold=0.8,          # CPU 使用率阈值（0-1）
        queue_threshold=100,        # 队列大小阈值
        scale_up_cooldown=30.0,     # 扩容冷却期（秒）
        scale_down_cooldown=60.0,   # 缩容冷却期（秒）
    )

    # 伸缩决策
    should, reason = scaler.should_scale_up(
        current_workers=5, queue_size=120, cpu_usage=0.9
    )
    should, reason = scaler.should_scale_down(current_workers=5, queue_size=2)

    print(scaler.get_scaling_metrics(current_workers=5, queue_size=120))

.. note::

    TaskManager 内置了线程自动伸缩；``AdaptiveWorkerManager``
    面向需要自建调度逻辑的场景。

任务取消
--------

TaskManager 本身不提供 ``cancel_task``；取消是协作式的，
由 ``fish_async_task.performance`` 中的 ``TaskCancellationManager``
配合任务函数完成：任务函数需要定期检查取消事件并自行退出。

.. code-block:: python

    from fish_async_task import TaskManager
    from fish_async_task.performance.task_cancellation import (
        TaskCancellationManager,
    )

    manager = TaskManager()
    cancel_mgr = TaskCancellationManager()

    def long_running_task(n, cancel_event):
        for i in range(n):
            if cancel_event.is_cancelled():
                return None  # 协作式退出
            # ... 处理逻辑 ...
        return "done"

    # 注册可取消任务，拿到取消事件
    cancel_event = cancel_mgr.register_task("job-1", long_running_task, args=(10**7,))

    # 提交到任务管理器（cancel_event 透传给任务函数）
    task_id = manager.submit_task(long_running_task, 10**7, cancel_event=cancel_event)

    # 需要时发起取消；任务函数在下次检查时退出
    cancelled = cancel_mgr.cancel_task("job-1")

.. note::

    如果任务函数不检查取消事件，取消请求不会中断它的执行——
    这是协作式取消的固有语义。批量取消可用 ``cancel_mgr.cancel_all()``。

监控与日志
----------

自定义日志
~~~~~~~~~~

.. code-block:: python

    import logging

    # 配置日志
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
    )

    # TaskManager 会自动使用配置的日志
    manager = TaskManager()

    # 也可以为特定模块配置日志
    task_logger = logging.getLogger("fish_async_task.task_manager")
    task_logger.setLevel(logging.DEBUG)
