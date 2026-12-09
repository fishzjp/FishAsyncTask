"""
异步任务管理器

进程内异步任务管理器（Python 编排 + Rust 核心），线程池动态伸缩。
适用于需要异步执行任务的场景，如后台任务处理、批量数据处理等。
"""

import logging
import os
import queue
import threading
import time
import uuid
from concurrent.futures import CancelledError, Future, InvalidStateError
from concurrent.futures import TimeoutError as _FutureTimeoutError
from concurrent.futures import as_completed as _as_completed
from concurrent.futures import wait as _wait
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Set, Tuple

from .cleanup import CleanupThreadManager
from .config import ConfigLoader
from .performance.priority_queue import _QueueClosed
from .task_channel import _SHUTDOWN_PRIORITY, TaskChannel
from .task_status import TaskFuture, TaskStatusManager
from .types import TaskStatusDict, TaskTuple
from .worker import TaskExecutor, WorkerManager


class TaskQueueFullError(Exception):
    """
    排队的位置满了、任务没能提交时，由 ``submit_task`` 抛出

    默认情况下队列满了立刻抛出；``block=True`` 时等到 ``timeout`` 还没等到
    位置，也抛出它。它不是 ``queue.Full`` 的子类。
    """

    pass


class TaskManager:
    """
    一个后台任务池

    把函数放进来，它马上还给你一个任务 ID，函数在后台去跑；之后凭这个 ID
    查进度、取结果、取消。记录任务状态和安排任务先后这两部分用 Rust 写，
    装不上时自动换成纯 Python 的实现，用法完全一样。

    后台线程从 1 个起步，忙了自动加，闲了自动减。``TaskManager()`` 按名字认
    任务池，见构造方法的说明。
    """

    # 默认配置常量，子类可以覆盖。其中带环境变量的四项以环境变量优先
    DEFAULT_QUEUE_SIZE = 1000
    """
    排队上限：最多排多少个任务
    """
    DEFAULT_MIN_WORKERS = 1
    """
    常驻的后台线程数，也是自动加减时的下限
    """
    DEFAULT_IDLE_TIMEOUT = 60
    """
    多开的后台线程，空闲多少秒后退出
    """
    DEFAULT_TASK_STATUS_TTL = 3600
    """
    任务结束后，它的状态信息保留多少秒（环境变量 TASK_STATUS_TTL 优先）
    """
    DEFAULT_MAX_TASK_STATUS_COUNT = 10000
    """
    状态信息最多保留多少条，超出了就清理最旧的（环境变量 MAX_TASK_STATUS_COUNT 优先）
    """
    DEFAULT_CLEANUP_INTERVAL = 300
    """
    每隔多少秒清理一次过期和超出的状态信息（环境变量 TASK_CLEANUP_INTERVAL 优先）
    """
    DEFAULT_THREAD_JOIN_TIMEOUT = 2
    """
    shutdown() 最多等后台线程、清理线程退出多少秒，两类各算一次
    """
    DEFAULT_TASK_TIMEOUT = None
    """
    任务跑了多少秒后算超时，不会强行停止任务。None 表示不设超时（环境变量 TASK_TIMEOUT 优先）
    """
    DEFAULT_TASK_PRIORITY = 5
    """
    ``submit_task`` 不传 ``priority`` 时用的优先级，数字越小越先执行
    """

    # 工作线程配置常量
    DEFAULT_MIN_MAX_WORKERS = 4
    """
    后台线程数上限的最小值
    """
    CPU_MULTIPLIER = 4
    """
    后台线程数上限 = max(DEFAULT_MIN_MAX_WORKERS, CPU 核数 × CPU_MULTIPLIER)
    """

    _instance_lock = threading.Lock()
    _instances: Dict[str, "TaskManager"] = {}

    # 实例属性类型声明
    _instance_key: str
    _timers: List["threading.Timer"]

    def __new__(cls, instance_key: str = "default") -> "TaskManager":
        """
        返回这个名字对应的任务池，还没有的话就创建

        每个 ``instance_key`` 对应一个任务池：名字相同，拿到的就是同一个，它们
        共用同一批后台线程和同一份任务状态。创建时会读取环境变量里的配置，并
        启动后台线程和清理线程。

        Args:
            instance_key: 任务池的名字，默认为 "default"

        Returns:
            TaskManager: 这个名字对应的任务池

        Example:
            ```python
            from fish_async_task import TaskManager

            manager = TaskManager()  # 默认名字的任务池
            orders = TaskManager(instance_key="orders")  # 另一个任务池
            print(manager is TaskManager())  # True：同一个名字取到的是同一个任务池
            print(manager is orders)  # False
            ```
        """
        if instance_key not in cls._instances:
            with cls._instance_lock:
                # 双重检查，避免多个线程同时创建实例
                if instance_key not in cls._instances:
                    # 先创建实例对象
                    instance = super().__new__(cls)
                    # 存储 instance_key，用于后续验证
                    instance._instance_key = instance_key
                    # 确保实例已创建后再初始化
                    # 注意：此时实例属性尚未初始化，_init_task_manager会初始化所有属性
                    instance._init_task_manager()
                    cls._instances[instance_key] = instance
        return cls._instances[instance_key]

    def __init__(self, instance_key: str = "default") -> None:
        """
        初始化方法（单例模式下此方法不会重复执行）

        注意：由于使用单例模式，实际的初始化在 __new__ 中通过
        _init_task_manager 完成。此方法存在是为了符合Python对象
        创建规范，主要用于验证 instance_key 的一致性。

        单例模式实现说明：
        - Python 的对象创建流程：__new__ -> __init__
        - 在单例模式中，__new__ 负责创建或返回已有实例
        - 如果实例已存在，Python 仍会调用 __init__，但此时实例已经初始化完成
        - 此方法会验证 instance_key 是否匹配，避免混淆

        Args:
            instance_key: 实例键名，应该与创建实例时使用的 key 一致
        """
        # 验证 instance_key 是否匹配（仅在实例已存在时）
        #
        # 注意：此检查存在 TOCTOU（Time-of-Check to Time-of-Use）窗口，
        # 但在当前实现中是安全的：
        # 1. _instance_key 在 __new__ 中设置，初始化后不会修改
        # 2. 线程安全由 _instance_lock 保证
        # 3. 此检查主要用于发现编程错误，不是关键安全检查
        if hasattr(self, "_instance_key") and self._instance_key != instance_key:
            # 安全访问 logger（可能在单例模式下尚未初始化）
            logger = getattr(self, "logger", logging.getLogger(__name__))
            logger.warning(
                f"警告：尝试使用 instance_key='{instance_key}' 访问实例，"
                f"但该实例的实际 instance_key 为 '{self._instance_key}'。"
                f"这可能是编程错误，建议检查代码。"
            )

    def _init_task_manager(self) -> None:
        """初始化任务管理器"""
        self.logger = logging.getLogger(__name__)

        # 按步骤初始化各个组件
        self._init_basic_structures()
        config_loader = ConfigLoader(self.logger)
        self._init_worker_config()
        self._load_configurations(config_loader)
        self._init_flags_and_tracking()
        self._init_managers()
        self._log_initialization_status()
        self._start_initial_threads()

    def _init_basic_structures(self) -> None:
        """初始化基础数据结构"""
        self.task_queue: TaskChannel = TaskChannel(
            maxsize=self.DEFAULT_QUEUE_SIZE,
            default_priority=self.DEFAULT_TASK_PRIORITY,
        )
        self.worker_threads: List[threading.Thread] = []
        self.threads_lock = threading.Lock()

    def _init_worker_config(self) -> None:
        """初始化工作线程配置"""
        self.min_workers = self.DEFAULT_MIN_WORKERS
        cpu_count = os.cpu_count() or 1
        self.max_workers = max(self.DEFAULT_MIN_MAX_WORKERS, cpu_count * self.CPU_MULTIPLIER)
        self.idle_timeout = self.DEFAULT_IDLE_TIMEOUT

    def _load_configurations(self, config_loader: ConfigLoader) -> None:
        """加载并验证配置"""
        self.task_status_ttl = config_loader.load_int_config(
            "TASK_STATUS_TTL",
            self.DEFAULT_TASK_STATUS_TTL,
            "TASK_STATUS_TTL",
            min_value=1,
            max_value=config_loader.MAX_TTL,
        )
        self.max_task_status_count = config_loader.load_int_config(
            "MAX_TASK_STATUS_COUNT",
            self.DEFAULT_MAX_TASK_STATUS_COUNT,
            "MAX_TASK_STATUS_COUNT",
            min_value=1,
            max_value=config_loader.MAX_TASK_STATUS_COUNT,
        )
        self.cleanup_interval = config_loader.load_int_config(
            "TASK_CLEANUP_INTERVAL",
            self.DEFAULT_CLEANUP_INTERVAL,
            "TASK_CLEANUP_INTERVAL",
            min_value=1,
            max_value=config_loader.MAX_CLEANUP_INTERVAL,
        )
        self.task_timeout = config_loader.load_timeout_config(self.DEFAULT_TASK_TIMEOUT)

    def _init_flags_and_tracking(self) -> None:
        """初始化运行标志和跟踪变量"""
        self._running_event = threading.Event()
        self._running_event.set()

        self._timers: List[threading.Timer] = []

        self._scale_scheduled = False
        self._scale_lock = threading.Lock()
        self._scale_check_interval = 0.1
        self._scale_scheduled_time = 0.0

    def _init_managers(self) -> None:
        """初始化各个管理器"""
        self.status_manager = TaskStatusManager(
            self.logger,
            self.task_status_ttl,
            self.max_task_status_count,
        )

        self.task_executor = TaskExecutor(
            self.logger,
            lambda: self.task_timeout,
            self.status_manager.update_task_status,
            exception_registry=self.status_manager.exception_registry,
            pending_cancel_registry=self.status_manager.pending_cancel_registry,
            future_registry=self.status_manager.future_registry,
        )
        # 句柄取消委托：TaskFuture.cancel → cancel_task（构造期一次性接线，
        # 早于任何 get_future 可调用时机）
        self.status_manager.future_registry.bind(self.cancel_task)

        self.worker_manager = WorkerManager(
            self.logger,
            self.task_queue,
            self.worker_threads,
            self.threads_lock,
            self._running_event,
            self.min_workers,
            self.max_workers,
            self.idle_timeout,
            self.task_timeout,
            self.task_executor.execute_task,
        )

        self.cleanup_manager = CleanupThreadManager(
            self.logger,
            self._running_event,
            self.cleanup_interval,
            self.status_manager.cleanup_old_task_status,
        )

    def _log_initialization_status(self) -> None:
        """记录初始化状态"""
        self.logger.info("任务管理器初始化完成")
        self.logger.debug(
            f"任务管理器配置 - TTL: {self.task_status_ttl}s, "
            f"最大状态数: {self.max_task_status_count}, "
            f"清理间隔: {self.cleanup_interval}s, "
            f"任务超时: {self.task_timeout or '无限制'}s"
        )

    def _start_initial_threads(self) -> None:
        """启动初始线程"""
        self.worker_manager.start_initial_workers()
        self.cleanup_manager.start()

    def _schedule_scale_check(self) -> None:
        """
        调度延迟的扩缩容检查

        使用Timer实现延迟检查，避免每次提交任务都触发扩缩容检查，
        减少锁竞争，提高高并发场景下的性能。

        包含安全机制：如果调度标志长时间未重置（可能由于Timer异常），
        会自动重置以防止后续检查被阻塞。
        """
        with self._scale_lock:
            # 检查是否需要重置过期的调度标志（安全机制）
            current_time = time.time()
            if self._scale_scheduled:
                # 如果调度时间超过 30 秒未重置，强制重置（可能Timer异常）
                if current_time - self._scale_scheduled_time > 30:
                    self.logger.warning(
                        f"检测到调度标志超时（{(current_time - self._scale_scheduled_time):.1f}秒），"
                        f"强制重置以防止扩缩容检查阻塞"
                    )
                    self._scale_scheduled = False

            # 如果已经有一个检查在等待中，跳过
            if self._scale_scheduled:
                return

            self._scale_scheduled = True
            self._scale_scheduled_time = current_time

        # 在后台线程中执行扩缩容检查
        def delayed_scale_check() -> None:
            """
            延迟执行的扩缩容检查函数

            此函数作为Timer回调执行，负责检查是否需要扩展工作线程。
            使用Timer延迟执行可以避免每次提交任务都触发扩缩容检查，
            减少锁竞争，提高高并发场景下的性能。

            内部异常会被捕获并记录日志，不会传播到外部。
            无论执行是否成功，都会在finally块中处理调度标志：
            积压仍超过高水位时自动续排下一次检查（此时提交线程可能
            正阻塞在满队列的 put 上，到不了 submit_task 尾部的调度点，
            不续排则突发期间扩容停滞）；否则重置调度标志。
            """
            check_ok = False
            recheck_interval: Optional[float] = None
            try:
                recheck_interval = self.worker_manager.scale_up_workers_if_needed()
                check_ok = True
            except (IOError, OSError, ConnectionError) as e:
                # I/O 相关异常，记录警告
                self.logger.warning(f"扩缩容检查遇到 I/O 异常 [{type(e).__name__}]: {e}")
            except (AttributeError, TypeError, ValueError) as e:
                # 编程错误，记录严重错误并重新抛出
                self.logger.critical(
                    f"扩缩容检查遇到编程错误 [{type(e).__name__}]: {e}，建议修复代码", exc_info=True
                )
                raise
            except Exception as e:
                # 其他未预期的异常
                self.logger.error(f"扩缩容检查失败 [{type(e).__name__}]: {e}", exc_info=True)
            finally:
                reschedule = False
                interval = self._scale_check_interval
                # 仅在检查本身成功时续排，避免检查异常时形成每 100ms
                # 一次的失败循环；续排条件复用扩容高水位阈值
                if check_ok:
                    try:
                        still_running = self._running_event.is_set()
                        backlog_persists = (
                            still_running
                            and self.worker_manager.task_queue.qsize()
                            > self.worker_manager.queue_threshold_high
                        )
                        # 探测进行中：即使积压已回落到高水位以下也要复查，
                        # 否则这次探测等不到评估；并按返回的间隔提前复查
                        probing = False
                        if isinstance(recheck_interval, (int, float)) and recheck_interval > 0:
                            probing = True
                            interval = recheck_interval
                        reschedule = still_running and (backlog_persists or probing)
                    except Exception:
                        reschedule = False

                with self._scale_lock:
                    if reschedule:
                        timer = threading.Timer(interval, delayed_scale_check)
                        timer.daemon = True
                        self._timers.append(timer)
                        timer.start()
                        # _scale_scheduled 保持 True：新的检查已在排队
                    else:
                        self._scale_scheduled = False

        scale_timer = threading.Timer(self._scale_check_interval, delayed_scale_check)
        scale_timer.daemon = True
        scale_timer.start()

        # 跟踪 Timer 以便后续清理
        with self._scale_lock:
            self._timers.append(scale_timer)

    def submit_task(
        self,
        func: Callable[..., Any],
        *args: Any,
        block: bool = False,
        timeout: Optional[float] = None,
        priority: Optional[int] = None,
        **kwargs: Any,
    ) -> str:
        """
        把一个函数放到后台去跑，马上返回任务 ID

        可以在多个线程里同时调用。任务先排队，由后台线程按优先级执行。

        Args:
            func: 要执行的函数
            *args: 传给任务函数的位置参数
            block: 排队的位置满了时，是等一等（True）还是立刻报错（False）。默认 False
            timeout: 最多等多久（秒），只在 ``block=True`` 时有用。None 表示一直
                等到有位置，默认 None
            priority: 优先级，数字越小越先执行。None 表示用默认值
                DEFAULT_TASK_PRIORITY（5）。有效范围 [0, 2**31 - 2]；优先级相同的
                任务，大致先提交的先执行
            **kwargs: 传给任务函数的关键字参数

        Returns:
            str: 任务 ID（一串字符串，当前实现生成 UUID），之后用它查进度、取结果
                或取消任务

        Raises:
            TaskQueueFullError: 排队的位置满了：``block=False`` 时立刻抛出；
                ``block=True`` 时等到 ``timeout`` 还没等到位置也抛出
            ValueError: ``priority`` 不是整数（bool 也不行），或者超出有效范围
            RuntimeError: 任务还没排进队列，任务池就开始关闭；等待排队位置的提交也会被拒绝

        Note:
            - 几个任务可能同时执行，共用的数据要自己加锁
            - ``block``、``timeout``、``priority`` 是 ``submit_task`` 自己要用的参数，
              不会传给任务函数；任务函数刚好需要同名的参数时，用
              ``functools.partial`` 包一层，或者给参数换个名字
            - 任务的状态从 pending（排队中）开始，开始执行时变成 running，结束时
              是 completed、failed 或 cancelled
            - 若任务先排进队列，提交仍可能在关闭后才返回 ID。这不保证任务会执行，
              也不保证关闭后还能查询它

        Example:
            ```python
            from fish_async_task import TaskManager

            manager = TaskManager(instance_key="demo")
            task_id = manager.submit_task(pow, 2, 10)
            manager.submit_task(print, "紧急", priority=1)  # 数字越小越先执行
            # 排队的位置满了时最多等 5 秒；等不到就抛 TaskQueueFullError
            manager.submit_task(pow, 3, 5, block=True, timeout=5)
            print(manager.get_task_result(task_id, timeout=5))  # 1024
            ```
        """
        # 快速拒绝已经关闭的任务池；真正入队时还会在队列锁内检查。
        if not self._running_event.is_set():
            raise RuntimeError("cannot submit tasks after shutdown")

        if priority is not None:
            if not isinstance(priority, int) or isinstance(priority, bool):
                raise ValueError(f"priority 必须是 int，实际: {type(priority).__name__}")
            # 上界排除关闭哨兵的保留优先级（i32 最大值）
            if not (0 <= priority < _SHUTDOWN_PRIORITY):
                raise ValueError(
                    f"priority 超出有效范围 [0, {_SHUTDOWN_PRIORITY - 1}]，实际: {priority}"
                )

        task_id = str(uuid.uuid4())

        # 先写 pending 状态，再入队：保证 pending → running → completed 的
        # 写入顺序。若先入队后写状态，微任务可能在提交线程写入 pending 前
        # 已被工作线程执行完毕，其 completed 更新反而先落地，迟到的 pending
        # 会覆盖 completed，任务将永久停留在 pending（高并发微任务压测下
        # 实测约 1/2000 概率触发）。
        self.status_manager.update_task_status(task_id, "pending", submit_time=time.time())

        try:
            self.task_queue.put_task(
                (task_id, func, args, kwargs),
                priority=priority,
                block=block,
                timeout=timeout,
            )
        except _QueueClosed:
            self.status_manager.discard_task_status(task_id)
            raise RuntimeError("cannot submit tasks after shutdown") from None
        except queue.Full:
            # 入队失败必须回滚状态（含批量缓冲区中的 pending），
            # 否则延迟刷新会留下一条永远不达终态的幽灵记录
            self.status_manager.discard_task_status(task_id)
            error_msg = f"任务队列已满，无法提交任务 {task_id}"
            self.logger.error(error_msg)
            raise TaskQueueFullError(error_msg)

        # 调度延迟的扩缩容检查，避免每次提交都触发检查
        self._schedule_scale_check()
        self.logger.debug("已提交任务 %s 到队列", task_id)
        return task_id

    def get_task_status(self, task_id: str) -> Optional[TaskStatusDict]:
        """
        查任务此刻的状态，不等待；查不到时返回 None

        返回的状态字典按任务所处的阶段带有不同的字段：排队中只有 ``status`` 和
        ``submit_time``，开始执行后多出 ``start_time``，结束后多出 ``end_time``；
        成功时有 ``result``（任务返回 ``None`` 时没有这个字段），出错时有
        ``error``。完整的字段说明见 ``TaskStatusDict``。

        可以在多个线程里同时调用。任务的状态不是每变一次就写一次，而是攒一小批
        一起写，所以“正在执行”要过一小会儿才查得到；很短的任务可能从
        ``pending`` 直接变成 ``completed``。

        Args:
            task_id: 任务 ID（``submit_task`` 返回的字符串）

        Returns:
            Optional[TaskStatusDict]: 状态字典；任务不存在（没提交过，或者状态信息
                已经被清掉）时返回 None

        Example:
            ```python
            from fish_async_task import TaskManager

            manager = TaskManager(instance_key="status-demo")
            task_id = manager.submit_task(sorted, [3, 1, 2], reverse=True)
            manager.get_task_result(task_id, timeout=5)  # 等任务跑完
            status = manager.get_task_status(task_id)
            print(status["status"])  # completed
            print(status["result"])  # [3, 2, 1]
            ```
        """
        # 刷新待处理的批量更新，确保返回最新状态
        self._flush_status_pipeline()
        return self.status_manager.get_task_status(task_id)

    def _flush_status_pipeline(self) -> None:
        """排空状态管道（executor 批量缓冲 + status_manager 批量缓冲）

        使所有已入缓冲的状态更新落库。get_task_status 每次读取前调用；
        事件驱动等待路径（get_task_result）在返回前调用，恢复轮询时代
        的历史不变量——等待返回 ⇒ 终态已落库（worker 在状态入缓冲后
        即时 resolve Future，等待者可能早于状态落库返回；不排空则缓冲
        中的终态更新会在 clear_task_status 之后迟到落库）。
        """
        if hasattr(self.task_executor, "flush_pending_updates"):
            self.task_executor.flush_pending_updates()
        if (
            hasattr(self.status_manager, "_batch_updater")
            and self.status_manager._batch_updater is not None
        ):
            self.status_manager._batch_updater.force_flush()

    def clear_task_status(self, task_id: Optional[str] = None) -> None:
        """
        清除任务的状态信息：一个任务的，或者全部的

        可以在多个线程里同时调用。清除只动状态信息，不影响任务本身：还在执行的
        任务照常执行；已经取消、还没开始执行的任务，之后也不会被执行。

        清除之后 ``get_task_status`` 查不到这个任务。已经结束的任务就此查不到，
        ``get_task_result``、``get_future``、``wait`` 传它的 ID 会抛 ``ValueError``。

        任务还在执行时清除，信息不会一直空着：任务结束时会重新写入一份状态
        信息（有状态和起止时间，没有提交时间）。想彻底清掉某个任务的，等它
        跑完再清除。

        Args:
            task_id: 要清除的任务 ID；``None`` 表示清除全部任务的状态信息

        Example:
            ```python
            from fish_async_task import TaskManager

            manager = TaskManager(instance_key="clear-demo")
            task_id = manager.submit_task(abs, -1)
            manager.get_task_result(task_id, timeout=5)

            manager.clear_task_status(task_id)
            print(manager.get_task_status(task_id))  # None
            ```
        """
        # 先排空状态缓冲再清除：任务刚结束时它的 running / completed 更新
        # 可能还在批量缓冲里。不排空的话，清除之后这些更新才落库，把刚清掉
        # 的记录写回来
        self._flush_status_pipeline()
        self.status_manager.clear_task_status(task_id)

    def _resolve_registered_future(self, task_id: str, status: TaskStatusDict) -> None:
        """按终态状态记录回填已登记句柄（registry pop 即唯一回填点，
        与 worker 完成路径的回填天然互斥；pop 落空即对方已回填）"""
        task_status = status["status"]
        if task_status == "completed":
            self.status_manager.future_registry.resolve(task_id, status.get("result"))
        elif task_status == "cancelled":
            self.status_manager.future_registry.resolve_cancelled(task_id)
        elif task_status == "failed":
            exc = self.status_manager.exception_registry.peek(task_id)
            if exc is None:
                error = status.get("error")
                self.status_manager.future_registry.resolve_exception(task_id, error)
            else:
                self.status_manager.future_registry.resolve_exception(task_id, exc)

    def get_cancel_event(self, task_id: str) -> Optional[threading.Event]:
        """
        取任务的“该停了”信号；没设置 ``TASK_TIMEOUT`` 时返回 None

        设置了 ``TASK_TIMEOUT`` 之后，到了时间：等待的一方收到 TimeoutError，任务
        这边拿到的是一个被触发的 Event。线程没法从外面强行停掉，任务要在自己的
        循环里看一眼这个信号，发现生效了就尽快退出：

        ```python no-run
        # no-run: 任务函数里面的片段；完整示例见文档的“取消与超时”一页
        ev = manager.get_cancel_event(current_task_id.get())
        if ev is not None and ev.is_set():
            return  # 时间到了，不再继续，尽早退出
        ```

        到了时间时：等待的一方收到 TimeoutError，任务的状态变成 failed（错误信息
        是执行超时），任务之后才给出的返回值被丢掉。``TASK_TIMEOUT`` 是在创建
        任务池时读取的，要先设置再创建任务池；完整写法见文档的“取消与超时”一页。

        Args:
            task_id: 任务 ID（``submit_task`` 返回的字符串；在任务函数里用
                ``current_task_id.get()`` 取）

        Returns:
            Optional[threading.Event]: 设置了 ``TASK_TIMEOUT``、任务存在且还没结束
                时，返回那个信号（同一个任务多次调用，拿到的是同一个）；其他情况
                返回 None
        """
        return self.task_executor.get_cancel_event(task_id)

    def get_future(self, task_id: str) -> TaskFuture:
        """
        拿一个和标准库 ``concurrent.futures.Future`` 用法相同的对象，用它等结果、取异常、挂回调

        任务一跑完，结果就送进这个对象，``result()`` 不用反复去问。任务跑完之前
        多次调用，拿到的都是同一个对象。它的 ``cancel()`` 做的就是 ``cancel_task``：
        还没开始的任务取消成功，并保证不会执行；已经在跑或已经结束的返回 False。

        Args:
            task_id: 任务 ID（``submit_task`` 返回的字符串）

        Returns:
            TaskFuture: 可以直接交给 ``concurrent.futures`` 的 ``wait``、
                ``as_completed`` 等函数使用

        Raises:
            ValueError: 任务不存在（没提交过，或者状态信息已经被清掉）

        Note:
            - 任务失败时，``result()`` 再抛任务自己的异常，``exception()`` 返回它
            - 任务跑完之前 ``running()`` 一直是 False；想知道任务是不是正在执行，
              用 ``get_task_status``
            - 关闭任务池时还没开始的任务会被取消：关闭前已经在等它的代码会
              收到 ``CancelledError``（这个对象进入已取消状态）。已经在执行的任务
              不受影响，仍会给出结果
        """
        status = self.get_task_status(task_id)
        if status is None:
            raise ValueError(f"任务 {task_id} 不存在（从未提交或状态已被清理）")

        if status["status"] in ("completed", "failed", "cancelled"):
            # 已终态：直接构造已回填句柄（无在飞等待者，不入注册表）
            future = self.status_manager.future_registry.new_future(task_id)
            task_status = status["status"]
            if task_status == "completed":
                future.set_result(status.get("result"))
            elif task_status == "cancelled":
                # 两步复刻 TPE 出队侧状态机（PENDING→CANCELLED→
                # CANCELLED_AND_NOTIFIED）：stdlib wait/as_completed
                # 只把 CANCELLED_AND_NOTIFIED/FINISHED 计入 done，
                # 单步 cancel 会把句柄留在 CANCELLED 挂进 not_done
                Future.cancel(future)
                future.set_running_or_notify_cancel()
            else:
                exc = self.status_manager.exception_registry.peek(task_id)
                if exc is None:
                    exc = RuntimeError(f"任务 {task_id} 执行失败: {status.get('error')}")
                future.set_exception(exc)
            return future

        # 未终态：登记等待者 → 复查状态，闭合 register-完成 竞态窗口
        # （worker 在首查与登记之间完成且无回填对象 → 复查按终态回填；
        # worker 稍后回填则本侧 pop 落空，双重回填不可能）
        future = self.status_manager.future_registry.register(task_id)
        current = self.get_task_status(task_id)
        if current is not None and current["status"] in ("completed", "failed", "cancelled"):
            self._resolve_registered_future(task_id, current)
        return future

    def wait(
        self,
        task_ids: Iterable[str],
        timeout: Optional[float] = None,
        return_when: str = "ALL_COMPLETED",
    ) -> Tuple[Set[str], Set[str]]:
        """
        一次等一批任务跑完，返回（已完成的 ID，没完成的 ID）两组

        用法和 ``concurrent.futures.wait`` 一样，只是传入的是任务 ID。已取消的任务
        算已完成；任务池关闭时还没开始的任务也算已完成，取结果会抛
        ``CancelledError``。任务一跑完立刻返回，不用反复去问。这里只负责等，不替你
        取结果：取结果用 ``get_task_result`` 或 ``get_future().result()``。

        Args:
            task_ids: 任务 ID 的列表（任何可以遍历的对象），重复的 ID 自动去掉
            timeout: 最多等多少秒，None 表示一直等到满足返回条件。到了时间还没
                满足，直接返回当时的结果，不报错
            return_when: 什么时候返回，和 ``concurrent.futures.wait`` 一样：
                ``"ALL_COMPLETED"``（默认）等全部跑完；``"FIRST_COMPLETED"`` 有一
                个跑完就返回；``"FIRST_EXCEPTION"`` 有一个失败就返回，都没失败就
                等全部跑完

        Returns:
            Tuple[Set[str], Set[str]]: (``done``, ``not_done``)，两组加起来就是去重后的
                全部输入

        Raises:
            ValueError: 有不认识的 ID（没提交过，或者状态信息已经被清掉）
        """
        future_to_id: dict[Future, str] = {self.get_future(tid): tid for tid in task_ids}
        done, _ = _wait(list(future_to_id), timeout=timeout, return_when=return_when)
        done_ids = {future_to_id[fut] for fut in done}
        # stdlib wait 按 CANCELLED_AND_NOTIFIED/FINISHED 分区；两步取消
        # 回填的间隙（等待者回调在第一步 Future.cancel 即被同步唤醒并
        # 分区，可能读到裸 CANCELLED 态）会漏计。按任务级语义
        # "cancelled 即终态"，用 cancelled() 显式归并补偿
        cancelled_ids = {tid for fut, tid in future_to_id.items() if fut.cancelled()}
        done_ids |= cancelled_ids
        return done_ids, set(future_to_id.values()) - done_ids

    def as_completed(
        self,
        task_ids: Iterable[str],
        timeout: Optional[float] = None,
    ) -> Iterator[str]:
        """
        谁先跑完，先给出谁的 ID

        用法和 ``concurrent.futures.as_completed`` 一样，只是传入的是任务 ID。
        任务一跑完就给出，不等下一次状态写入。ID 是不是存在，要到开始遍历时才
        检查：传入的 ID 里有不认识的，那时才会抛出。

        Args:
            task_ids: 任务 ID 的列表（任何可以遍历的对象），重复的 ID 自动去掉
            timeout: 最多等多少秒，None 表示不限时。到了时间还有任务没跑完就抛
                TimeoutError，之前已经给出的 ID 不受影响

        Yields:
            Iterator[str]: 按跑完的先后给出的任务 ID。取结果用 ``get_task_result``
                或 ``get_future().result()``

        Raises:
            ValueError: 有不认识的 ID（开始遍历时抛出）
            TimeoutError: 到了 ``timeout`` 还有任务没跑完
        """
        future_to_id: dict[Future, str] = {self.get_future(tid): tid for tid in task_ids}
        try:
            for future in _as_completed(list(future_to_id), timeout=timeout):
                yield future_to_id[future]
        except _FutureTimeoutError as e:
            # ≤3.10 上 stdlib 抛 concurrent.futures.TimeoutError，与内建 TimeoutError
            # 异类（3.11 起才统一为同一类）；归一重抛内建 TimeoutError，
            # 保证 docstring 契约跨版本一致（get_task_result 同惯法）
            raise TimeoutError(f"等待任务全部完成超时（timeout={timeout}s）") from e

    def get_task_result(
        self,
        task_id: str,
        timeout: Optional[float] = None,
        poll_interval: float = 0.05,
    ) -> Any:
        """
        等任务跑完，返回它的结果

        任务还没跑完就等，跑完立刻返回。可以在多个线程里同时等同一个任务。

        Args:
            task_id: 任务 ID（``submit_task`` 返回的字符串）
            timeout: 最多等多少秒，None 表示一直等到任务跑完
            poll_interval: 已经不起作用，只是为了兼容才保留（仍然要求大于 0）

        Returns:
            Any: 任务函数的返回值

        Raises:
            ValueError: 任务不存在（没提交过，或者状态信息已经被清掉）
            TimeoutError: 等了 ``timeout`` 这么久任务还没跑完。任务本身不受影响，
                继续在跑
            CancelledError: 任务已经被 ``cancel_task`` 取消，或者任务池关闭时它还
                没开始。可以单独捕获 ``concurrent.futures.CancelledError``，把取消
                和其他错误分开处理
            BaseException: 任务失败时，再抛任务函数抛出的原始异常
            RuntimeError: 任务失败了，但拿不到原始的异常对象：它已经被清掉，
                或者任务是因为 KeyboardInterrupt 而中断的

        Note:
            任务函数自己抛出 TimeoutError 或 CancelledError 时，这里也是原样再抛，
            和“等不下去了”“任务被取消”时抛的是同一种异常；想区分，让任务函数换
            一种异常
        """
        if poll_interval <= 0:
            raise ValueError(f"poll_interval 必须大于 0，当前为 {poll_interval}")

        status = self.get_task_status(task_id)
        if status is None:
            raise ValueError(f"任务 {task_id} 不存在（从未提交或状态已被清理）")

        # 首查快路径：已终态直接返回（与历史轮询首查行为逐字一致，
        # 微任务往返延迟路径零新增分配）
        task_status = status["status"]
        if task_status == "completed":
            return status.get("result")
        if task_status == "cancelled":
            raise CancelledError(f"任务 {task_id} 已被取消")
        if task_status == "failed":
            exc = self.status_manager.exception_registry.peek(task_id)
            if exc is not None:
                raise exc
            raise RuntimeError(f"任务 {task_id} 执行失败: {status.get('error')}")

        # 未终态：事件驱动等待（完成即时唤醒，不再 sleep 轮询）
        future = self.get_future(task_id)
        try:
            return future.result(timeout=timeout)
        except CancelledError:
            if future.cancelled():
                raise CancelledError(f"任务 {task_id} 已被取消") from None
            raise  # 任务自身抛出的 CancelledError（失败路径），原样重抛
        except _FutureTimeoutError as e:
            # 3.11+ 任务自身 TimeoutError 与句柄超时同类，按句柄状态甄别
            if future.done() and not future.cancelled():
                raise
            raise TimeoutError(f"等待任务 {task_id} 完成超时（timeout={timeout}s）") from e
        except Exception:
            raise  # 任务原始异常（类型与消息保真）原样重抛
        finally:
            # 历史不变量：等待返回 ⇒ 终态已落库（轮询时代每次轮询隐式
            # flush；事件驱动后由本调用点兜底排空，防止缓冲中的终态
            # 更新在 clear_task_status 之后迟到落库）
            self._flush_status_pipeline()

    def cancel_task(self, task_id: str) -> bool:
        """
        取消还没开始执行的任务，返回是否取消成功

        用法和 ``concurrent.futures.Future.cancel()`` 一样：

        - 任务还在排队：立刻取消，并保证它不会被执行，返回 True
        - 任务已经开始执行、已经结束，或者 ID 不认识：返回 False，什么都不做

        线程没法从外面强行停掉，所以已经在运行的任务取消不了。返回 False 只说明
        后台线程已经把这个任务拿去处理了（或者任务已经结束），不是说它此刻一定
        正在执行。

        取消成功之后再清除它的状态信息（``clear_task_status``）不影响取消，这个
        任务之后也不会被执行。

        Args:
            task_id: 任务 ID（``submit_task`` 返回的字符串）

        Returns:
            bool: 任务是否被取消成功

        Note:
            已取消的任务用 ``get_task_result`` 取结果会抛
            ``concurrent.futures.CancelledError``；它的状态是 "cancelled"
        """
        status = self.get_task_status(task_id)
        if status is None or status["status"] != "pending":
            return False

        # 先写墓碑（与 worker 出队认领原子互斥），再复查、再写终态
        if not self.status_manager.pending_cancel_registry.try_cancel(task_id):
            # worker 已出队认领（running 窗口），严格 TPE 口径返回 False
            return False
        current = self.get_task_status(task_id)
        if current is None or current["status"] != "pending":
            # 状态已推进（running/终态已可见）→ 撤回墓碑
            self.status_manager.pending_cancel_registry.revert(task_id)
            return False

        # 丢弃缓冲区中该任务尚待刷新的早期更新（如 pending）并移除旧记录，
        # 防止其延迟刷新覆盖下方 cancelled 终态；再同步直写，保证本方法
        # 返回后 get_task_status 立即可见 cancelled。旧记录里有提交时间，
        # 删掉之后要在这里写回去
        self.status_manager.discard_task_status(task_id)
        self.status_manager.update_task_status_immediate(
            task_id, "cancelled", end_time=time.time(), submit_time=current.get("submit_time")
        )
        # 即时终结在飞等待句柄（Future 等待者以 CancelledError 唤醒）
        self.status_manager.future_registry.resolve_cancelled(task_id)
        self.logger.info(f"任务 {task_id} 已取消（待命中）")
        return True

    def shutdown(self) -> None:
        """
        关闭任务池：不再接收任务，等后台线程退出，清空所有任务的状态信息

        关闭之后：

        - ``submit_task`` 抛 RuntimeError
        - ``get_task_status`` 返回 None，``get_task_result`` 抛 ValueError
        - 还在排队的任务不会被执行；正在等它们结果的调用方会收到
          ``CancelledError``。正在运行的任务最多再等 2 秒左右
          （DEFAULT_THREAD_JOIN_TIMEOUT），还没跑完的不再等，让它在后台自己跑完，
          之后给出的结果被丢掉

        可以重复调用，只有第一次生效。已经关闭的任务池不能重新打开，想重头来
        得先 ``destroy_instance``。用在 ``with`` 语句里时，离开 ``with`` 块会自动
        调用它。

        Note:
            - 关闭先于入队时拒绝提交；已经排进队列的任务仍按上述规则处理
            - 用同一个 ``instance_key`` 拿到的都是这个任务池，关闭它会影响到所有
              用到它的地方
        """
        if not self.task_queue.close_admission():
            self.logger.info("任务管理器已经关闭，跳过重复关闭")
            return

        self._running_event.clear()
        self.logger.info("正在关闭任务管理器...")

        # 取消所有活动的 Timer
        with self._scale_lock:
            for timer in self._timers:
                if timer.is_alive():
                    timer.cancel()
            self._timers.clear()

        # 发送退出信号给所有工作线程
        self.worker_manager.send_shutdown_signals()

        # 等待所有工作线程退出
        self.worker_manager.wait_for_threads_exit(self.DEFAULT_THREAD_JOIN_TIMEOUT)

        # 还没开始的任务不会再执行：清掉它们的载荷，并让等结果的调用方
        # 立刻拿到取消结局，而不是一直等一个永远不会有的结果。已经取走
        # 载荷、正在执行的任务不在此列，它们的等待者仍会拿到结果
        for task_id in self.task_queue.drain_pending():
            self.status_manager.future_registry.resolve_cancelled(task_id)

        # 唤醒清理线程并等待其退出：它正在两次清理之间分段等待，不唤醒的话
        # shutdown 要陪它等完当前这一段
        self.cleanup_manager.stop()
        self.cleanup_manager.join(self.DEFAULT_THREAD_JOIN_TIMEOUT)

        # 清理资源（在所有线程退出后再清理）
        with self.threads_lock:
            self.worker_threads.clear()
        # 清空任务通道（队列 + 载荷表），避免单例实例残留跨生命周期泄漏
        self.task_queue.clear()
        # 先关写入面、后清空：有界 join 超时返回后仍可能有 in-flight 任务
        # 在后台完成，其迟到的状态写入一律丢弃；清空作为最后一步，此后
        # 没有任何写入能落在清空之后（含与 shutdown 并发的提交），状态表
        # 保持稳定（防"幽灵复活"）
        self.status_manager.close()
        self.status_manager.clear_task_status()
        self.logger.info("任务管理器已关闭")

    def __enter__(self) -> "TaskManager":
        """
        进入 ``with`` 块时返回任务池本身；离开时自动调用 ``shutdown()``

        离开 ``with`` 块就关闭了这个名字对应的任务池。之后用同一个名字再取，
        拿到的还是这个已经关闭的，提交会被拒绝；想重头来得先 ``destroy_instance``。

        Example:
            ```python
            from fish_async_task import TaskManager

            with TaskManager(instance_key="report") as manager:
                manager.submit_task(len, [1, 2, 3])

            try:
                manager.submit_task(len, [1])
            except RuntimeError as e:
                print(e)  # cannot submit tasks after shutdown
            ```
        """
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        """
        上下文管理器出口，优雅关闭任务管理器

        无论代码块是否抛出异常，退出时都会调用 shutdown()。
        由于 TaskManager 是单例，退出 with 块会关闭该 instance_key
        对应的共享实例；之后再次使用需重新创建实例。

        Args:
            exc_type: 异常类型（未抛出异常时为 None）
            exc_val: 异常实例（未抛出异常时为 None）
            exc_tb: 异常 traceback（未抛出异常时为 None）
        """
        self.shutdown()

    @classmethod
    def destroy_instance(cls, instance_key: str = "default") -> bool:
        """
        销毁一个任务池：它还在运行的话先关闭，然后把它移除

        之后用同一个名字再取，会得到一个全新的任务池。

        Args:
            instance_key: 任务池的名字，默认为 "default"

        Returns:
            bool: 任务池存在并被销毁返回 True，不存在返回 False

        Example:
            ```python
            from fish_async_task import TaskManager

            manager = TaskManager(instance_key="order")
            print(TaskManager.destroy_instance("order"))  # True
            print(TaskManager.destroy_instance("order"))  # False：上一步已经销毁
            # 销毁之后，同一个名字会得到一个全新的任务池
            print(TaskManager(instance_key="order") is manager)  # False
            ```

        Note:
            - 销毁之后，用同一个 ``instance_key`` 会得到一个全新的任务池
            - 任务池还在运行时，会先调用 ``shutdown()``
            - 可以在多个线程里同时调用
        """
        with cls._instance_lock:
            if instance_key in cls._instances:
                instance = cls._instances[instance_key]
                # 如果实例仍在运行，先关闭
                if instance._running_event.is_set():
                    instance.shutdown()
                # 从实例字典中移除
                del cls._instances[instance_key]
                return True
            return False
