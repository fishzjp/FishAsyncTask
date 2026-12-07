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
from .task_channel import _SHUTDOWN_PRIORITY, TaskChannel
from .task_status import TaskFuture, TaskStatusManager
from .types import TaskStatusDict, TaskTuple
from .worker import TaskExecutor, WorkerManager


class TaskQueueFullError(Exception):
    """任务队列已满异常"""

    pass


class TaskManager:
    """进程内异步任务管理器（Python 编排 + Rust 核心，线程池 + 动态伸缩）"""

    # 默认配置常量
    DEFAULT_QUEUE_SIZE = 1000
    DEFAULT_MIN_WORKERS = 1
    DEFAULT_IDLE_TIMEOUT = 60  # 秒
    DEFAULT_TASK_STATUS_TTL = 3600  # 1小时
    DEFAULT_MAX_TASK_STATUS_COUNT = 10000
    DEFAULT_CLEANUP_INTERVAL = 300  # 5分钟
    DEFAULT_THREAD_JOIN_TIMEOUT = 2  # 秒
    DEFAULT_TASK_TIMEOUT = None  # 默认无超时限制
    DEFAULT_TASK_PRIORITY = 5  # 默认任务优先级（数字越小优先级越高）

    # 工作线程配置常量
    DEFAULT_MIN_MAX_WORKERS = 4  # 最大工作线程数的最小值
    CPU_MULTIPLIER = 4  # CPU核心数的倍数，用于计算最大工作线程数

    _instance_lock = threading.Lock()
    _instances: Dict[str, "TaskManager"] = {}

    # 实例属性类型声明
    _instance_key: str
    _timers: List["threading.Timer"]

    def __new__(cls, instance_key: str = "default") -> "TaskManager":
        """
        单例模式实现

        使用双重检查锁定模式确保线程安全。
        支持通过 instance_key 创建多个不同的单例实例。

        使用场景：
        - 默认情况下，使用 "default" 作为 instance_key，所有调用返回同一个实例
        - 如果需要多个独立的任务管理器实例（例如：不同业务模块使用不同的管理器），可以使用不同的 instance_key，每个 key 对应一个独立的单例实例

        示例::

            # 获取默认实例
            manager1 = TaskManager()
            manager2 = TaskManager()  # manager1 和 manager2 是同一个实例

            # 获取不同业务模块的独立实例
            order_manager = TaskManager(instance_key="order")
            payment_manager = TaskManager(instance_key="payment")  # 独立的实例

        Args:
            instance_key: 实例键名，默认为 "default"。不同的 key 对应不同的单例实例。

        Returns:
            TaskManager: 任务管理器实例（单例）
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
        提交任务到任务队列

        此方法是线程安全的，可以在多个线程中并发调用。
        任务会被添加到队列中，由工作线程按优先级异步执行。

        Args:
            func: 要执行的任务函数
            *args: 任务函数的 positional 参数
            block: 如果队列已满，是否阻塞等待。默认为 False。
            timeout: 阻塞等待的超时时间（秒）。仅在 block=True 时有效。
                     如果为 None，则无限等待。默认为 None。
            priority: 任务优先级，数字越小优先级越高。默认为 None
                     （使用 DEFAULT_TASK_PRIORITY = 5）。有效范围
                     [0, 2**31 - 2]。同优先级任务按提交时间近似 FIFO。
            **kwargs: 任务函数的关键字参数

        Returns:
            str: 任务ID（UUID格式的字符串）

        Raises:
            TaskQueueFullError: 当队列已满且 block=False 时抛出
            ValueError: priority 不是 int 或超出有效范围
            RuntimeError: shutdown 之后提交（与 ThreadPoolExecutor 语义对齐）

        Note:
            - 任务函数应该是线程安全的
            - block、timeout、priority 是保留关键字参数，不会传递给任务函数；
              任务函数如需同名参数请通过 functools.partial 或改名规避
            - 如果 block=False 且队列已满，会抛出 TaskQueueFullError 异常
            - 如果 block=True，会阻塞等待直到队列有空间或超时
            - 提交后任务状态为"pending"，执行时变为"running"，完成后变为"completed"或"failed"
            - shutdown 之后的提交抛 RuntimeError（检查不加锁，不占提交热路径）；
              与 shutdown 并发竞争的提交存在固有的"检查后使用"窗口，极小概率
              入队后无人认领（不产生状态记录），顺序调用不受影响

        Example:
            >>> def my_task(name: str, value: int) -> str:
            ...     return f"Task {name} completed with value {value}"
            >>>
            >>> manager = TaskManager()
            >>> # 非阻塞模式提交任务
            >>> task_id = manager.submit_task(my_task, "task1", value=100)
            >>>
            >>> # 高优先级任务（数字越小优先级越高）
            >>> task_id = manager.submit_task(my_task, "urgent", value=1, priority=1)
            >>>
            >>> # 阻塞模式提交任务（最多等待10秒）
            >>> task_id = manager.submit_task(
            ...     my_task, "task2", value=200, block=True, timeout=10.0
            ... )
        """
        # shutdown 后拒收（TPE 对齐）：docstring 承诺"停止接受新任务"，
        # 此前实现却静默入队，无 worker 认领、状态永驻 pending。复用
        # _running_event 零新状态（clear 于 shutdown 入口，与 worker 退出
        # 条件同源）。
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
        获取任务状态

        此方法是线程安全的，可以在多个线程中并发调用。

        Args:
            task_id: 任务ID（由 submit_task 返回的字符串）

        Returns:
            Optional[TaskStatusDict]: 任务状态字典，包含以下字段：
                - status: 任务状态（"pending"、"running"、"completed"、"failed"）
                - submit_time: 提交时间（Unix时间戳，可选）
                - start_time: 开始执行时间（Unix时间戳，可选）
                - end_time: 结束时间（Unix时间戳，可选）
                - result: 任务执行结果（仅当status为"completed"时存在）
                - error: 错误信息（仅当status为"failed"时存在）

            如果任务不存在或已被清理，则返回 None

        Example:
            >>> task_id = manager.submit_task(my_task, "task1")
            >>> status = manager.get_task_status(task_id)
            >>> if status:
            ...     print(f"任务状态: {status['status']}")
            ...     if status['status'] == 'completed':
            ...         print(f"结果: {status.get('result')}")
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
        清除指定任务状态或所有任务状态

        此方法是线程安全的，可以在多个线程中并发调用。

        Args:
            task_id: 要清除的任务ID。如果为None，则清除所有任务状态。

        Note:
            - 清除任务状态不会影响正在执行的任务
            - 清除后，get_task_status将返回None
            - 不影响尚未出队的已取消任务：它们在出队时照常被丢弃，
              不会因为状态记录被清除而执行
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
        获取任务的协作取消事件（仅 task_timeout 配置模式）

        协作式检查点配方：任务函数内

            tid = current_task_id.get()
            ev = manager.get_cancel_event(tid)
            if ev is not None and ev.is_set():
                return  # 尽早退出，避免超时后仍空转

        超时到点时执行器置位事件，任务函数据此尽早退出。Python 线程
        不可强杀：超时=停止等待+协作信号，迟到的真实结果被丢弃，
        任务状态以 failed(TimeoutError) 终结。

        Args:
            task_id: 任务ID（由 submit_task 返回的字符串；任务函数内
                通常经 current_task_id.get() 获取）

        Returns:
            Optional[threading.Event]: task_timeout 已配置且事件未清理
                时返回事件对象（同一任务多次调用共享同一对象）；
                未配置 task_timeout、任务不存在或已完成清理时返回 None
                （不提供永不置位的占位事件）
        """
        return self.task_executor.get_cancel_event(task_id)

    def get_future(self, task_id: str) -> TaskFuture:
        """
        获取任务句柄（concurrent.futures.Future 子类）

        事件驱动完成通知的入口：任务完成时句柄即时回填（不等批量
        状态刷新），result() 等待零轮询；add_done_callback 注册完成
        回调。任务未完成前多次调用共享同一句柄。

        句柄取消与任务取消不分叉：TaskFuture.cancel() 委托
        cancel_task——待命任务真正阻止执行并返回 True，已运行/终态
        返回 False，与 concurrent.futures.Future.cancel 语义一致。

        Args:
            task_id: 任务ID（由 submit_task 返回的字符串）

        Returns:
            TaskFuture: 任务句柄（concurrent.futures.Future 子类，
                可与 as_completed/wait 等生态组合子直接混用）

        Raises:
            ValueError: task_id 对应的任务不存在（从未提交或状态已被清理）

        Note:
            - future.running() 恒为 False（终态前未接线 RUNNING
              翻转；cancelled 终态走 cancel→set_running_or_notify_
              cancel 双步，落 CANCELLED_AND_NOTIFIED 不经 RUNNING）；
              判断执行状态请用 get_task_status
            - 任务失败时 future.result()/exception() 给出原始异常
              对象（类型与消息保真，__traceback__ 已剥离）；
              仅字符串错误（如任务被中断）回退 RuntimeError
            - 任务函数抛出的任何异常（含 SystemExit 等 BaseException 子类）
              均落 failed 终态，句柄以原始异常对象回填；KeyboardInterrupt
              例外——记录后继续上抛，句柄回退 RuntimeError

        Example:
            >>> future = manager.get_future(task_id)
            >>> future.add_done_callback(lambda f: print("done"))
            >>> result = future.result(timeout=10)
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
        批量等待任务到达终态，返回 (已完成ID集合, 未完成ID集合)

        事件驱动：基于 get_future 句柄委托 concurrent.futures.wait，
        语义逐字对齐 stdlib——return_when 支持 "ALL_COMPLETED" /
        "FIRST_COMPLETED" / "FIRST_EXCEPTION"（任一 failed 或全部
        终态即返回；cancelled 计入已完成）；超时返回部分结果不抛。
        不做结果聚合——取值请用 get_task_result 或 get_future().result()。

        Args:
            task_ids: 任务ID可迭代对象（重复ID自动去重）
            timeout: 最长等待秒数；None 表示不限时
            return_when: 返回时机，同 concurrent.futures.wait

        Returns:
            Tuple[Set[str], Set[str]]: (done_ids, not_done_ids)，
                两者并集恒等于去重后的输入集合

        Raises:
            ValueError: 任一 task_id 不存在（从未提交或状态已被清理）

        Example:
            >>> done, pending = manager.wait(task_ids, timeout=5)
            >>> done, _ = manager.wait(task_ids, return_when="FIRST_COMPLETED")
        """
        future_to_id: dict[Future, str] = {self.get_future(tid): tid for tid in task_ids}
        done, _ = _wait(list(future_to_id), timeout=timeout, return_when=return_when)
        done_ids = {future_to_id[fut] for fut in done}
        # stdlib wait 按 CANCELLED_AND_NOTIFIED/FINISHED 分区；两步取消
        # 回填的间隙（等待者回调在第一步 Future.cancel 即被同步唤醒并
        # 分区，可能读到裸 CANCELLED 态）会漏计。任务级语义
        # "cancelled=已终态"（预注册口径）以 cancelled() 显式归并补偿
        cancelled_ids = {tid for fut, tid in future_to_id.items() if fut.cancelled()}
        done_ids |= cancelled_ids
        return done_ids, set(future_to_id.values()) - done_ids

    def as_completed(
        self,
        task_ids: Iterable[str],
        timeout: Optional[float] = None,
    ) -> Iterator[str]:
        """
        按完成顺序迭代产出 task_id（事件驱动，零轮询）

        基于 get_future 句柄委托 concurrent.futures.as_completed：
        任务完成即时唤醒迭代器（不等批量状态刷新），产出顺序即
        实际完成顺序。迭代是惰性的——进入迭代器才会做存在性检查
        与句柄注册（与 stdlib 同为生成器口径）。

        Args:
            task_ids: 任务ID可迭代对象（重复ID自动去重）
            timeout: 最长等待秒数；None 表示不限时。到点仍未全部
                完成则抛 TimeoutError（已完成部分不再产出）

        Yields:
            str: 按完成顺序排列的 task_id

        Raises:
            ValueError: 任一 task_id 不存在（首次迭代时抛出）
            TimeoutError: timeout 到点仍有任务未完成（内建 TimeoutError）

        Example:
            >>> for tid in manager.as_completed(task_ids, timeout=30):
            ...     print(tid, manager.get_task_result(tid))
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
        阻塞等待任务完成并返回其结果

        首查即为终态时直接返回/抛出（零额外分配）；任务尚未完成时
        转为事件驱动等待（Future Condition notify，完成即时唤醒，
        零轮询）。任务成功时返回其结果；任务失败时重抛任务函数抛出
        的原始异常（类型与消息保真）；此方法是线程安全的，可以在
        多个线程中并发调用。

        Args:
            task_id: 任务ID（由 submit_task 返回的字符串）
            timeout: 最长等待时间（秒）。None 表示一直等待。默认为 None。
            poll_interval: 已废弃（事件驱动后不再轮询），仅为向后兼容
                保留；仍校验必须大于 0。

        Returns:
            Any: 任务执行结果（与任务函数的返回值一致）

        Raises:
            ValueError: task_id 对应的任务不存在（从未提交或状态已被清理），
                或 poll_interval <= 0
            TimeoutError: 在 timeout 时间内任务未完成（内建 TimeoutError）
            CancelledError: 任务已被 cancel_task 取消
                （concurrent.futures.CancelledError，BaseException 子类——
                不会被 except Exception 捕获，与 Future.result() 口径一致）
            BaseException: 任务失败时重抛任务函数抛出的原始异常
                （类型与消息保真；异常的 __traceback__ 已剥离；
                任务自身抛出的 TimeoutError/CancelledError 原样重抛，
                不与等待超时/取消信号混淆）
            RuntimeError: 任务失败且原始异常已被清理（clear_task_status
                或注册表容量淘汰）时的回退行为，异常信息附在消息中

        Example:
            >>> task_id = manager.submit_task(my_task)
            >>> result = manager.get_task_result(task_id, timeout=10)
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
        取消尚未开始执行的任务

        语义对齐 concurrent.futures.Future.cancel()：
        - 任务仍在待命队列中 → 写入 cancelled 终态并阻止执行，返回 True
        - 已开始执行 / 已进入终态 / 未知 ID → 返回 False，无任何副作用

        已进入 running 的任务不会被强制终止（线程模型限制，与
        concurrent.futures 一致）。取消通过墓碑 + 出队侧原子认领实现：
        worker 出队后、执行前发现墓碑即丢弃任务，保证返回 True 的任务
        不会被执行。

        关于状态可见性滞后：running 状态经批量刷新落库（默认 0.1s 内
        可见），但出队认领先于任何状态写入，所以"返回 True 的任务不会
        被执行"不受刷新滞后影响——哪怕任务刚被出队、running 尚未可见，
        取消与认领二者也只有一个能成立。返回 False 只说明任务已被
        worker 认领（即将或正在执行）或已是终态，不等于它此刻正在运行。

        取消成功之后再清除该任务的状态记录（clear_task_status，单个或
        全部）也不影响取消：墓碑保留到 worker 出队认领时清除，任务照常
        被丢弃（此后查不到它的状态，因为它已被清除）。

        Args:
            task_id: 任务ID（由 submit_task 返回的字符串）

        Returns:
            bool: 任务是否被成功取消

        Example:
            >>> task_id = manager.submit_task(long_task)
            >>> manager.cancel_task(task_id)
            True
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
        关闭任务管理器

        优雅关闭流程：
        1. 清除运行标志，停止接受新任务
        2. 取消所有活动的 Timer
        3. 发送退出信号给所有工作线程
        4. 等待所有工作线程退出
        5. 唤醒清理线程并等待其退出
        6. 清理所有资源（线程列表、任务队列等）
        7. 关闭状态写入面，再清空状态表（in-flight 任务迟到的状态写入
           一律丢弃；清空是最后一步，状态表此后保持稳定）

        注意：如果多次调用，只有第一次调用会生效。
        shutdown 之后对象进入一致拒收态：submit_task 抛 RuntimeError，
        状态查询恒返回 None（不会出现"幽灵复活"状态）。
        """
        if not self._running_event.is_set():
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
        上下文管理器入口，返回管理器自身

        Returns:
            TaskManager: 当前任务管理器实例

        Example:
            >>> with TaskManager() as manager:
            ...     task_id = manager.submit_task(my_task)
            ...     result = manager.get_task_result(task_id, timeout=10)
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
        销毁指定的单例实例

        清理并移除指定的单例实例，释放相关资源。
        适用于需要完全释放 TaskManager 资源的场景。

        Args:
            instance_key: 要销毁的实例键名，默认为 "default"

        Returns:
            bool: 如果实例存在并被销毁则返回 True，否则返回 False

        Example:
            >>> # 销毁默认实例
            >>> TaskManager.destroy_instance()
            >>>
            >>> # 销毁特定实例
            >>> TaskManager.destroy_instance("order")

        Note:
            - 销毁后，再次创建相同 instance_key 的实例会重新初始化
            - 如果实例正在运行中，会先调用 shutdown() 清理资源
            - 此方法是线程安全的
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
