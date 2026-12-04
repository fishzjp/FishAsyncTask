最佳实践
========

资源管理
--------

使用上下文管理器
~~~~~~~~~~~~~~~~

**推荐**：使用 ``with`` 语句确保资源正确释放：

.. code-block:: python

    # 推荐
    with TaskManager() as manager:
        task_id = manager.submit_task(some_task)
        result = manager.get_task_result(task_id)
    # 退出 with 块时自动调用 shutdown()

    # 不推荐
    manager = TaskManager()
    task_id = manager.submit_task(some_task)
    # 如果忘记调用 shutdown()，工作线程不会退出

.. note::

    TaskManager 是按 ``instance_key`` 区分的单例。
    退出 ``with`` 块会关闭该实例；不同业务模块请使用不同的
    ``instance_key`` （详见 :doc:`quickstart`）。

理解线程伸缩策略
~~~~~~~~~~~~~~~~

TaskManager 的工作线程数是自动管理的，无法手动指定：

* 空闲时保持最少 1 个工作线程
* 负载升高时自动扩容，上限为 ``max(4, CPU 核心数 × 4)``
* 空闲线程超过 60 秒后自动回收

如果提交遇到队列满（``queue.Full``），说明生产速度超过了消费能力，
优先考虑增加消费者并发（多个任务在 ``get_task_result`` 处汇合是自然的做法），
或使用阻塞提交平滑生产速度：

.. code-block:: python

    # 队列满时最多等待 10 秒，而不是立即失败
    task_id = manager.submit_task(
        process_item,
        item,
        block=True,
        timeout=10,
    )

超时与失败处理
~~~~~~~~~~~~~~

.. code-block:: python

    try:
        result = manager.get_task_result(task_id, timeout=30)
    except TimeoutError:
        print("任务超时，可稍后用 get_task_status 继续查询")
    except RuntimeError as e:
        print(f"任务执行失败: {e}")

任务状态的默认保留时间为 1 小时（可用环境变量 ``TASK_STATUS_TTL`` 调整），
长时间运行的服务如果依赖状态查询，请确认 TTL 覆盖查询窗口。

任务设计
--------

任务函数幂等性
~~~~~~~~~~~~~~

**重要**：确保任务函数可以安全地重试：

.. code-block:: python

    # 好的：幂等操作
    def process_user(user_id):
        user = get_user(user_id)
        if user.status != "processed":
            user.status = "processed"
            user.save()

    # 不好的：非幂等操作
    def process_user_bad(user_id):
        user = get_user(user_id)
        user.process_count += 1  # 重复执行会累加
        user.save()

避免共享状态
~~~~~~~~~~~~

.. code-block:: python

    # 好的：任务独立
    def process_item(item):
        result = item.value * 2
        return result

    # 不好的：共享可变状态
    counter = 0
    def process_item_bad(item):
        global counter
        counter += 1  # 线程不安全
        return item.value * counter

    # 如果需要共享状态，使用线程安全的方式
    from threading import Lock
    counter_lock = Lock()
    counter = 0

    def process_item_safe(item):
        with counter_lock:
            nonlocal counter
            counter += 1
        return item.value * counter

错误处理
--------

任务内部错误处理
~~~~~~~~~~~~~~~~

.. code-block:: python

    # 好的：任务内部处理预期错误
    def fetch_data(url):
        try:
            response = requests.get(url, timeout=10)
            response.raise_for_status()
            return response.json()
        except requests.RequestException as e:
            logger.error(f"获取数据失败: {url}, 错误: {e}")
            return None  # 返回默认值

    # 不好的：所有错误都抛出
    def fetch_data_bad(url):
        response = requests.get(url)  # 可能超时
        return response.json()

重试策略
~~~~~~~~

.. code-block:: python

    from functools import wraps
    import time

    def retry(max_attempts=3, delay=1):
        def decorator(func):
            @wraps(func)
            def wrapper(*args, **kwargs):
                for attempt in range(max_attempts):
                    try:
                        return func(*args, **kwargs)
                    except Exception as e:
                        if attempt == max_attempts - 1:
                            raise
                        time.sleep(delay * (attempt + 1))
            return wrapper
        return decorator

    @retry(max_attempts=3, delay=2)
    def unstable_task():
        # 可能失败的任务
        pass

性能优化
--------

批量处理
~~~~~~~~

.. code-block:: python

    # 好的：批量处理
    def process_batch(items):
        results = []
        for item in items:
            results.append(process_item(item))
        return results

    # 提交批量任务
    batch_size = 100
    for i in range(0, len(items), batch_size):
        batch = items[i:i + batch_size]
        manager.submit_task(process_batch, args=(batch,))

    # 不好的：逐个提交大量小任务
    for item in items:
        manager.submit_task(process_item, args=(item,))

避免阻塞操作
~~~~~~~~~~~~

.. code-block:: python

    # 如果任务中有长时间阻塞操作，考虑异步化
    import asyncio

    def async_task_wrapper():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        return loop.run_until_complete(async_operation())

    task_id = manager.submit_task(async_task_wrapper)

监控与调试
----------

任务追踪
~~~~~~~~

.. code-block:: python

    def trace_task(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            import time
            start = time.time()
            try:
                result = func(*args, **kwargs)
                logger.info(f"{func.__name__} 完成，耗时: {time.time() - start:.2f}s")
                return result
            except Exception as e:
                logger.error(f"{func.__name__} 失败: {e}")
                raise
        return wrapper

    @trace_task
    def my_task(data):
        # 任务逻辑
        pass

定期清理
~~~~~~~~

任务状态会被自动清理（默认每 5 分钟运行一次清理线程），
无需手动干预。清理策略通过环境变量调整：

.. code-block:: bash

    # 已完成/失败任务状态的保留时间（秒），默认 3600
    export TASK_STATUS_TTL=3600

    # 最多保留的任务状态条数，默认 10000
    export MAX_TASK_STATUS_COUNT=10000

    # 清理线程执行间隔（秒），默认 300
    export TASK_CLEANUP_INTERVAL=300

需要立即释放某条状态时也可以手动清除：

.. code-block:: python

    manager.clear_task_status(task_id)   # 清除单条
    manager.clear_task_status()          # 清除全部（不影响正在执行的任务）

测试
----

可测试性
~~~~~~~~

.. code-block:: python

    # 设计可测试的任务函数
    def process_order(order_id, payment_service=None):
        if payment_service is None:
            payment_service = PaymentService()

        # 业务逻辑
        result = payment_service.process(order_id)
        return result

    # 测试时可以注入 mock
    def test_process_order():
        mock_service = MockPaymentService()
        result = process_order("123", payment_service=mock_service)
        assert result["status"] == "success"

部署建议
--------

生产环境配置
~~~~~~~~~~~~

TaskManager 的线程数与队列长度由内部自动管理，生产环境主要调整
环境变量与使用方式：

.. code-block:: bash

    # 状态管理：按业务查询窗口保留状态
    export TASK_STATUS_TTL=7200           # 2 小时
    export MAX_TASK_STATUS_COUNT=50000    # 最多保留 5 万条
    export TASK_CLEANUP_INTERVAL=600      # 10 分钟清理一次

    # 任务超时：防止单个任务长期占用工作线程（按需启用）
    export TASK_TIMEOUT=300

.. code-block:: python

    # 提交侧使用阻塞模式 + 超时，避免队列满时无界堆积或立即失败
    task_id = manager.submit_task(
        process_item,
        item,
        block=True,
        timeout=10,
    )

    # 结果侧设置超时，避免调用方永久挂起
    result = manager.get_task_result(task_id, timeout=30)

多进程部署
~~~~~~~~~~

.. code-block:: python

    # 在多进程环境中使用不同的 instance_key
    from multiprocessing import Process

    def worker_process(worker_id):
        manager = TaskManager(instance_key=f"worker-{worker_id}")
        # 处理任务
        manager.shutdown()

    processes = []
    for i in range(4):
        p = Process(target=worker_process, args=(i,))
        p.start()
        processes.append(p)

    for p in processes:
        p.join()
