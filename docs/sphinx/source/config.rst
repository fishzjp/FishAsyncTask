配置参考
========

TaskManager 配置
----------------

构造函数
~~~~~~~~

.. code-block:: python

    TaskManager(instance_key: str = "default")

``instance_key`` : str
    实例键名，用于创建多个独立的单例实例。默认为 ``"default"``。

TaskManager 是单例：相同 ``instance_key`` 的多次 ``TaskManager()``
调用返回同一实例。任务管理器的其余参数在内部固定或通过环境变量调整（见下文）。

内置默认值
~~~~~~~~~~

以下参数为内部默认值，不通过构造函数配置：

.. list-table::
   :header-rows: 1

   * - 参数
     - 默认值
     - 说明
   * - min_workers
     - 1
     - 空闲时保持的最小工作线程数
   * - max_workers
     - 自动
     - ``max(4, CPU 核心数 × 4)``
   * - queue_size
     - 1000
     - 任务队列最大长度（队列满且非阻塞提交时抛出 ``queue.Full``）
   * - idle_timeout
     - 60
     - 空闲线程回收时间（秒）
   * - shutdown 线程等待超时
     - 2
     - 关闭时等待工作线程退出的秒数
   * - 默认任务优先级
     - 5
     - 数字越小优先级越高

环境变量
--------

TaskManager 在初始化时读取以下环境变量（均为可选，未设置时使用默认值）：

``TASK_STATUS_TTL``
    任务状态的生存时间（秒）。超过此时间的已完成/失败任务状态会被自动清理。
    默认 ``3600``，允许范围 1 - 86400（1 天）。

``MAX_TASK_STATUS_COUNT``
    最多保留的任务状态数量，超出时触发清理。默认 ``10000``，
    允许范围 1 - 1000000。

``TASK_CLEANUP_INTERVAL``
    状态清理线程的执行间隔（秒）。默认 ``300``，允许范围 1 - 3600。

``TASK_TIMEOUT``
    任务的默认超时时间（秒），支持小数。默认不启用（``None``）。
    设置为 ``0`` 或负值时禁用超时。最大 86400。

.. code-block:: bash

    export TASK_STATUS_TTL=7200        # 状态保留 2 小时
    export MAX_TASK_STATUS_COUNT=50000
    export TASK_CLEANUP_INTERVAL=60
    export TASK_TIMEOUT=30             # 单任务默认超时 30 秒

.. note::

    环境变量在 ``TaskManager()`` 初始化时读取一次。
    无效值（非数字、超出范围）会被记录警告日志并回退到默认值，
    不会导致启动失败。

性能模块配置
------------

``fish_async_task.performance`` 中的组件（分片状态存储、批量更新等）
通过 ``ConfigLoader.load_performance_config()`` 读取以下环境变量：

.. list-table::
   :header-rows: 1

   * - 环境变量
     - 默认值
     - 范围
     - 说明
   * - ``SHARD_COUNT``
     - 16
     - 1 - 1024
     - 分片状态存储的分片数
   * - ``BATCH_UPDATE_BUFFER_SIZE``
     - 100
     - 1 - 10000
     - 批量更新缓冲区大小
   * - ``BATCH_UPDATE_INTERVAL``
     - 0.1
     - 0.01 - 60
     - 批量更新刷新间隔（秒）
   * - ``ENABLE_AUTO_CLEANUP``
     - True
     - True / False
     - 自动清理开关
   * - ``ENABLE_BATCH_UPDATES``
     - False
     - True / False
     - 批量更新开关
   * - ``ENABLE_ADAPTIVE_SCALING``
     - False
     - True / False
     - 自适应扩展开关

配置热重载
~~~~~~~~~~

``HotReloadConfig`` 提供带缓存和热重载的配置管理，
适合需要在运行时动态调整参数的场景：

.. code-block:: python

    import os
    from fish_async_task.config import HotReloadConfig

    config = HotReloadConfig(reload_interval=60)

    # 注册配置项：parser 在每次 get（缓存过期）或 reload 时被调用
    config.register_config(
        "max_retries",
        parser=lambda: int(os.getenv("MAX_RETRIES", "3")),
        default=3,
    )

    value = config.get("max_retries")  # 读取（带缓存）
    changed = config.reload()          # 手动触发重载，返回变化的配置数量

PriorityTaskManager 配置
------------------------

``PriorityTaskManager`` 是独立于 TaskManager 的优先级队列组件，
提供队列级的任务提交与消费：

.. code-block:: python

    from fish_async_task.performance import PriorityTaskManager

    # maxsize：队列最大长度，默认 1000
    pq = PriorityTaskManager(maxsize=1000)

    # 提交任务：返回任务 ID，priority 数字越小越先出队（默认 5）
    task_id = pq.submit_task(my_func, "arg1", priority=1, key="value")

    # 消费任务：取出优先级最高的任务（PrioritizedTask 对象）
    task = pq.get_task(timeout=1.0)

    # 其他操作
    pq.cancel_task(task_id)
    size = pq.get_queue_size()

优先级说明
~~~~~~~~~~

* 优先级为整数，数字越小优先级越高
* 默认优先级为 5
* 相同优先级的任务按提交顺序出队（近似 FIFO，同一时钟刻度内不保证顺序）

配置建议
--------

开发环境
~~~~~~~~

.. code-block:: bash

    # 更快回收任务状态，缩短清理周期，便于观察与调试
    export TASK_STATUS_TTL=600
    export TASK_CLEANUP_INTERVAL=60

生产环境
~~~~~~~~

.. code-block:: bash

    # 状态保留更久、容量更大，减少清理频率
    export TASK_STATUS_TTL=7200
    export MAX_TASK_STATUS_COUNT=50000
    export TASK_CLEANUP_INTERVAL=600
    export TASK_TIMEOUT=300

.. note::

    工作线程数由 ``TaskManager`` 根据 CPU 核心数自动伸缩
    （1 到 ``max(4, CPU 核心数 × 4)``），无需手动配置。
