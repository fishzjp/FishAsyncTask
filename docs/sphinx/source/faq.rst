常见问题
========

安装问题
---------

Q: 安装时提示编译错误？
~~~~~~~~~~~~~~~~~~~~~~~

A: FishAsyncTask 默认包含预编译的 Rust 核心模块，支持主流平台。如果遇到编译错误，可能是你的平台不在支持列表中。解决方案::

    # 使用纯 Python 版本（性能较低）
    pip install fish-async-task --no-binary fish-async-task

Q: 如何确认 Rust 核心已启用？
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

A: 运行以下命令::

    python -c "from fish_async_task._rust import is_rust_available; print(f'Rust 核心: {is_rust_available()}')"

    应该输出：Rust 核心: True

Q: 如何确认安装成功？
~~~~~~~~~~~~~~~~~~~~~

A: 运行以下命令::

    python -c "import fish_async_task; print(fish_async_task.__version__)"

    应该输出当前版本号，如 0.3.1

使用问题
---------

Q: 如何选择合适的工作线程数？
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

A: 不需要选择——TaskManager 自动管理工作线程数：

* 空闲时保持最少 1 个工作线程
* 队列积压时自动扩容，上限为 ``max(4, CPU 核心数 × 4)``
* 空闲线程超过 60 秒后自动回收

线程数无法手动指定。如果你的场景确实需要自定义线程池策略，
可以参考 ``fish_async_task.performance`` 中的 ``AdaptiveWorkerManager``
自行搭建调度逻辑（见 :doc:`advanced`）。

Q: 任务提交失败，提示队列已满？
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

A: 队列长度固定为 1000。队列满说明生产速度超过了消费能力，
推荐使用阻塞提交，等待队列有空位::

    task_id = manager.submit_task(
        func,
        block=True,      # 等待队列有空位
        timeout=30,      # 最多等待 30 秒；超时抛出 queue.Full
    )

非阻塞模式下队列满会立即抛出 ``queue.Full``，
调用方可据此实现自己的限流策略。

Q: 如何处理长时间运行的任务？
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

A: 有几种策略：

1. **设置全局任务超时** （环境变量，进程级生效）::

    export TASK_TIMEOUT=3600  # 单任务默认超时 1 小时

2. **阻塞等待结果并设置超时**::

    result = manager.get_task_result(task_id, timeout=3600)

3. **定期检查状态** （不阻塞调用线程）::

    task_id = manager.submit_task(long_running_task)
    # ...
    status = manager.get_task_status(task_id)
    if status is not None and status["status"] == "completed":
        result = status["result"]

注意：任务状态默认保留 1 小时（``TASK_STATUS_TTL`` 可调），
超时后查询返回 ``None``。

Q: 能否取消正在运行的任务？
~~~~~~~~~~~~~~~~~~~~~~~~~~~

A: 可以，但取消是**协作式**的。TaskManager 自身没有 ``cancel_task``
方法；使用 ``TaskCancellationManager`` 注册取消事件，
任务函数在执行过程中定期检查事件并自行退出：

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

    cancel_event = cancel_mgr.register_task("job-1", long_running_task, args=(10**7,))
    task_id = manager.submit_task(long_running_task, 10**7, cancel_event=cancel_event)

    # 发起取消；任务函数在下次检查时退出
    cancel_mgr.cancel_task("job-1")

如果任务函数不检查取消事件，取消请求不会中断执行。
已提交但尚未开始的任务也无法从队列中移除。

Q: 多个 TaskManager 实例会互相影响吗？
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

A: 使用不同的 instance_key 创建的实例是完全独立的：

.. code-block:: python

    manager1 = TaskManager(instance_key="A")
    manager2 = TaskManager(instance_key="B")
    # 两个实例完全独立，互不影响

相同 instance_key 的实例是同一个单例。

性能问题
---------

Q: 内存占用过高怎么办？
~~~~~~~~~~~~~~~~~~~~~~~~~

A: 最常见的原因是任务状态积累。任务状态默认保留 1 小时、
最多 10000 条，可通过环境变量收紧::

    export TASK_STATUS_TTL=1800        # 30 分钟后清理
    export MAX_TASK_STATUS_COUNT=5000  # 最多保留 5000 条

也可以在拿到结果后立即清除单条状态::

    result = manager.get_task_result(task_id)
    manager.clear_task_status(task_id)

队列长度（1000）与工作线程数为内部管理，不产生无界内存增长。

Q: 如何提升性能？
~~~~~~~~~~~~~~~~~~~

A: 根据瓶颈选择方案：

1. **确认 Rust 核心已启用** （默认启用）::

    python -c "from fish_async_task._rust import is_rust_available; print(is_rust_available())"

2. **启用批量状态更新** （性能模块，减少锁竞争）::

    from fish_async_task.performance import BatchedStatusUpdater

    updater = BatchedStatusUpdater(buffer_size=100, flush_interval=1.0)

3. **启用分片状态存储**::

    from fish_async_task.performance import ShardedTaskStatus

    status_store = ShardedTaskStatus(shard_count=16)

4. **合并小任务**：任务提交与状态记录有固定开销，
   把大量微秒级操作合并为一个批次任务提交，吞吐量提升显著::

    # 不推荐：每个元素一个任务
    for item in items:
        manager.submit_task(process_one, item)

    # 推荐：一批元素一个任务
    manager.submit_task(process_batch, items)

Q: 任务执行速度很慢？
~~~~~~~~~~~~~~~~~~~~~~~

A: 排查步骤：

1. **确认任务确实在并行执行**：多个 ``submit_task`` 之后
   状态应较快变为 ``running``；如果长期 ``pending``，说明工作线程已满，
   任务在排队。

2. **检查是否受 GIL 限制**：TaskManager 是线程池，
   CPU 密集型任务无法利用多核（GIL 瓶颈），适合 I/O 密集型场景。
   CPU 密集型任务建议使用 ``multiprocessing``。

3. **检查单个任务是否持锁过久**：任务内部的全局锁会把并行退化成串行。

错误处理
---------

Q: 任务失败后如何重试？
~~~~~~~~~~~~~~~~~~~~~~~~~

A: FishAsyncTask 不内置重试机制，建议在任务函数中实现：

.. code-block:: python

    from functools import wraps
    import time

    def retry(max_attempts=3, delay=1):
        def decorator(func):
            @wraps(func)
            def wrapper(*args, **kwargs):
                last_error = None
                for attempt in range(max_attempts):
                    try:
                        return func(*args, **kwargs)
                    except Exception as e:
                        last_error = e
                        if attempt < max_attempts - 1:
                            time.sleep(delay * (2 ** attempt))
                raise last_error
            return wrapper
        return decorator

    @retry(max_attempts=3)
    def unreliable_task():
        # 可能失败的任务
        pass

    task_id = manager.submit_task(unreliable_task)

Q: 如何获取任务的错误信息？
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

A: 通过任务状态获取：

.. code-block:: python

    status = manager.get_task_status(task_id)
    if status is not None and status["status"] == "failed":
        error = status["error"]
        print(f"任务失败: {error}")

使用 ``get_task_result`` 时，任务失败会直接抛出 ``RuntimeError``，
消息中携带错误信息。

最佳实践
----------

Q: 在 Web 应用中如何使用？
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

A: 推荐模式：

.. code-block:: python

    # app.py
    from fish_async_task import TaskManager

    # 创建全局单例
    task_manager = TaskManager()

    # 提交后台任务
    @app.post("/process")
    def start_process():
        task_id = task_manager.submit_task(background_job, data)
        return {"task_id": task_id}

    # 查询结果
    @app.get("/result/{task_id}")
    def get_result(task_id: str):
        return task_manager.get_task_status(task_id)

    # 应用关闭时清理
    @app.on_event("shutdown")
    def shutdown():
        task_manager.shutdown()

Q: 如何处理大量短任务？
~~~~~~~~~~~~~~~~~~~~~~~~~

A: 推荐批量处理：

.. code-block:: python

    def process_batch(items):
        # 批量处理
        return [process_item(item) for item in items]

    # 分批提交
    batch_size = 100
    for i in range(0, len(items), batch_size):
        batch = items[i:i + batch_size]
        manager.submit_task(process_batch, batch)
