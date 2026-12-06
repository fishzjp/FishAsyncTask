"""
工作线程核心管理模块

负责管理工作线程的生命周期，包括创建、扩展和回收。
"""

import logging
import os
import queue
import threading
import time
import uuid
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

from ..types import TaskTuple
from .adaptive import AdaptiveWorkerManager

if TYPE_CHECKING:
    from ..task_channel import TaskChannel


class WorkerManager:
    """
    工作线程管理器

    负责管理工作线程的生命周期，包括创建、扩展和回收。
    支持动态线程池，根据任务队列大小和CPU使用率自动调整线程数量。
    使用自适应策略，在负载高时扩容，空闲时缩容。

    线程安全说明：
    - 所有对worker_threads列表的操作都在threads_lock保护下进行
    - 线程退出时会从列表中安全移除，避免竞态条件
    - 自适应扩缩容操作在threads_lock保护下进行
    - 使用退出事件确认机制确保线程完全退出
    """

    # 配置常量
    QUEUE_GET_TIMEOUT = 1  # 队列获取超时时间（秒）
    PROBE_WORKER_GET_TIMEOUT = 0.05  # 探测 worker 空闲时的取任务超时（秒）
    QUEUE_PUT_TIMEOUT = 1  # 队列放入超时时间（秒）

    # 默认自适应配置
    DEFAULT_CPU_THRESHOLD = 0.8  # 默认CPU阈值
    DEFAULT_QUEUE_THRESHOLD_HIGH = 100  # 默认扩容队列阈值
    DEFAULT_QUEUE_THRESHOLD_LOW = 10  # 默认缩容队列阈值
    DEFAULT_SCALE_UP_COOLDOWN = 5.0  # 默认扩容冷却期
    DEFAULT_SCALE_DOWN_COOLDOWN = 30.0  # 默认缩容冷却期
    SCALE_UP_BATCH_LIMIT = 4  # 单次扩容批量上限（按积压量成批补充，受此封顶）

    # 实例属性类型声明
    _adaptive_manager: Optional["AdaptiveWorkerManager"]

    def __init__(
        self,
        logger: logging.Logger,
        task_queue: "TaskChannel",
        worker_threads: List[threading.Thread],
        threads_lock: threading.Lock,
        running_event: threading.Event,
        min_workers: int,
        max_workers: int,
        idle_timeout: int,
        task_timeout: Optional[float],
        execute_task_func: Callable[[TaskTuple], None],
        adaptive_worker_enabled: bool = True,
        cpu_threshold: Optional[float] = None,
        queue_threshold_high: Optional[int] = None,
        queue_threshold_low: Optional[int] = None,
        scale_up_cooldown: Optional[float] = None,
        scale_down_cooldown: Optional[float] = None,
        use_cpu_monitoring: bool = True,
    ):
        """
        初始化工作线程管理器

        Args:
            logger: 日志记录器
            task_queue: 任务队列
            worker_threads: 工作线程列表
            threads_lock: 线程锁
            running_event: 运行事件
            min_workers: 最小工作线程数
            max_workers: 最大工作线程数
            idle_timeout: 空闲超时时间（秒）
            task_timeout: 任务超时时间（秒）
            execute_task_func: 任务执行函数
            adaptive_worker_enabled: 是否启用自适应扩缩容
            cpu_threshold: CPU使用率阈值（可选）
            queue_threshold_high: 扩容队列积压阈值（可选）
            queue_threshold_low: 缩容队列空闲阈值（可选）
            scale_up_cooldown: 扩容冷却期（秒）（可选）
            scale_down_cooldown: 缩容冷却期（秒）（可选）
            use_cpu_monitoring: 是否启用CPU监控
        """
        self.logger = logger
        self.task_queue = task_queue
        self.worker_threads = worker_threads
        self.threads_lock = threads_lock
        self._running_event = running_event
        self.min_workers = min_workers
        self.max_workers = max_workers
        self.idle_timeout = idle_timeout
        self.task_timeout = task_timeout
        self._execute_task = execute_task_func
        self.adaptive_worker_enabled = adaptive_worker_enabled

        # 线程退出事件跟踪（用于确认线程已完全退出）
        self._thread_exit_events: Dict[str, threading.Event] = {}

        # 从环境变量读取配置（如果未提供）
        self.cpu_threshold = self._load_config_float(
            "WORKER_CPU_THRESHOLD", cpu_threshold, self.DEFAULT_CPU_THRESHOLD
        )
        self.queue_threshold_high = self._load_config_int(
            "WORKER_QUEUE_THRESHOLD_HIGH", queue_threshold_high, self.DEFAULT_QUEUE_THRESHOLD_HIGH
        )
        self.queue_threshold_low = self._load_config_int(
            "WORKER_QUEUE_THRESHOLD_LOW", queue_threshold_low, self.DEFAULT_QUEUE_THRESHOLD_LOW
        )
        self.scale_up_cooldown = self._load_config_float(
            "WORKER_SCALE_UP_COOLDOWN", scale_up_cooldown, self.DEFAULT_SCALE_UP_COOLDOWN
        )
        self.scale_down_cooldown = self._load_config_float(
            "WORKER_SCALE_DOWN_COOLDOWN", scale_down_cooldown, self.DEFAULT_SCALE_DOWN_COOLDOWN
        )

        # 初始化自适应工作线程管理器
        if adaptive_worker_enabled:
            self._adaptive_manager = AdaptiveWorkerManager(
                min_workers=min_workers,
                max_workers=max_workers,
                cpu_threshold=self.cpu_threshold,
                queue_threshold_high=self.queue_threshold_high,
                queue_threshold_low=self.queue_threshold_low,
                scale_up_cooldown=self.scale_up_cooldown,
                scale_down_cooldown=self.scale_down_cooldown,
                use_cpu_monitoring=use_cpu_monitoring,
            )
        else:
            self._adaptive_manager = None

        # 空闲时间跟踪
        self._idle_start_time: Optional[float] = None

        # 收缩目标：判定 GIL 饱和后把多出的 worker 缩回 min_workers。
        # 忙碌的 worker 不会因空闲超时自行退出，需要这条显式路径
        self._shrink_target: Optional[int] = None

    def _load_config_float(self, env_key: str, value: Optional[float], default: float) -> float:
        """加载浮点配置"""
        if value is not None:
            return value
        env_value = os.getenv(env_key)
        if env_value:
            try:
                return float(env_value)
            except ValueError:
                self.logger.warning(f"无效的 {env_key}: {env_value}，使用默认值 {default}")
        return default

    def _load_config_int(self, env_key: str, value: Optional[int], default: int) -> int:
        """加载整数配置"""
        if value is not None:
            return value
        env_value = os.getenv(env_key)
        if env_value:
            try:
                return int(env_value)
            except ValueError:
                self.logger.warning(f"无效的 {env_key}: {env_value}，使用默认值 {default}")
        return default

    def start_initial_workers(self) -> None:
        """
        启动初始工作线程

        根据 min_workers 配置启动最小数量的工作线程。
        这些线程会持续运行，不会被空闲超时机制回收。
        """
        for _ in range(self.min_workers):
            thread = threading.Thread(
                target=self._worker_loop,
                name=f"TaskWorker-{uuid.uuid4()}",
                daemon=True,
            )
            thread.start()
            self.worker_threads.append(thread)
        self.logger.info(f"启动初始工作线程数: {len(self.worker_threads)}")

    def scale_up_workers_if_needed(self) -> Optional[float]:
        """
        根据队列大小和CPU使用率动态扩展工作线程

        当队列中的任务数量超过当前线程数时，自动创建新线程。
        线程数不会超过 max_workers 限制。
        使用自适应策略，考虑CPU使用率和队列积压情况；
        突发积压时按积压量成批扩容（受 SCALE_UP_BATCH_LIMIT 封顶），
        避免以每次 1 线程的速率追赶突发负载。
        近期任务是短任务时先只加 1 个探测 worker，由自适应管理器据
        worker 之间的 GIL 争用决定后续是否成批扩容。

        Returns:
            Optional[float]: 探测进行中时返回下一次检查应等待的间隔
                （秒）；否则返回 None，由调用方按默认节拍决定是否续排
        """
        with self.threads_lock:
            current_thread_count = len(self.worker_threads)
            queue_size = self.task_queue.qsize()

            adaptive = self._adaptive_manager
            if adaptive is None:
                # 原始策略：队列积压超过当前线程数时扩容
                if current_thread_count < self.max_workers and queue_size > current_thread_count:
                    self._scale_up_batch(current_thread_count, queue_size)
                return None

            if current_thread_count < self.max_workers:
                # 使用自适应策略判断
                cpu_usage = adaptive.get_cpu_usage()
                if adaptive.should_scale_up(current_thread_count, queue_size, cpu_usage):
                    if adaptive.probe_active:
                        # 探测：只加 1 个 worker
                        self._create_and_start_worker(idle_poll=True)
                    else:
                        self._scale_up_batch(current_thread_count, queue_size)

            if adaptive.take_shrink_request():
                self._request_shrink_to_locked(self.min_workers)

            if adaptive.probe_active:
                # 探测期间收缩目标不低于 min + 1。上一轮的探测没等到判定时，
                # 轮间隔的清零会带着一个收缩请求进入新一轮的探测；照常缩回
                # min 会让这次探测只剩一个 worker 可测（样本全来自独占运行的
                # worker，纯 Python 短任务会被读成"无争用"）。探测了结时
                # （饱和 / 证据不足）会重新请求缩回
                if self._shrink_target is not None:
                    self._shrink_target = max(self._shrink_target, self.min_workers + 1)
                return adaptive.PROBE_RECHECK_INTERVAL
            return None

    def _scale_up_batch(self, current_thread_count: int, queue_size: int) -> None:
        """
        按积压量成批创建工作线程（调用方需持有 threads_lock）

        批量取 min(积压量, 批量上限)，且不超过 max_workers 余量；
        至少补充 1 个线程。
        """
        batch = max(
            1,
            min(
                queue_size - current_thread_count,
                self.SCALE_UP_BATCH_LIMIT,
                self.max_workers - current_thread_count,
            ),
        )
        for _ in range(batch):
            self._create_and_start_worker()

    def _create_and_start_worker(self, idle_poll: bool = False) -> None:
        """
        创建并启动新的工作线程

        注意：此方法应在 threads_lock 保护下调用，或确保调用者已持有锁。

        Args:
            idle_poll: 空闲时按短超时轮询队列。探测 worker 用：它是为
                测量临时加的，探测结束若要缩回，阻塞在取任务上的它得等
                到下一次超时才会去看收缩目标
        """
        # 扩容使尚未生效的收缩请求作废：新线程排在列表末尾，否则会
        # 做完一个任务就被收缩逻辑带走
        self._shrink_target = None
        thread = threading.Thread(
            target=self._worker_loop,
            name=f"TaskWorker-{uuid.uuid4()}",
            daemon=True,
            kwargs={"idle_poll": True} if idle_poll else None,
        )
        # 为线程创建退出事件
        exit_event = threading.Event()
        self._thread_exit_events[thread.name] = exit_event
        thread.start()
        self.worker_threads.append(thread)
        self.logger.info("启动新工作线程，当前线程数: %d", len(self.worker_threads))

    def request_shrink_to(self, target: int) -> None:
        """
        请求把线程池收缩到 target 个线程（不低于 min_workers）

        多出的线程在完成当前任务后自行退出；阻塞在取任务上的空闲线程
        至多在一个取任务超时后退出。min_workers 以内的线程不受影响。

        Args:
            target: 期望的线程数
        """
        with self.threads_lock:
            self._request_shrink_to_locked(target)

    def _request_shrink_to_locked(self, target: int) -> None:
        """记录收缩目标（调用方需持有 threads_lock）；只收紧，不放宽"""
        target = max(self.min_workers, target)
        if self._shrink_target is None or target < self._shrink_target:
            self._shrink_target = target

    def _exit_if_beyond_shrink_target(self) -> bool:
        """
        当前线程超出收缩目标时把自己移出线程列表

        线程数已不超过目标时顺带清除目标。列表靠前的线程不动——初始的
        min worker 排在最前。

        Returns:
            bool: True 表示当前线程应退出循环
        """
        target = self._shrink_target
        if target is None:
            return False
        with self.threads_lock:
            if len(self.worker_threads) <= target:
                self._shrink_target = None
                return False
            current_thread = threading.current_thread()
            if current_thread not in self.worker_threads[target:]:
                return False
            self.worker_threads.remove(current_thread)
            self.logger.info("按收缩目标退出线程，当前线程数: %d", len(self.worker_threads))
            return True

    def record_task_time(self, task_time: float) -> None:
        """
        记录任务执行时间（用于自适应管理）

        Args:
            task_time: 任务执行时间（秒）
        """
        if self._adaptive_manager is not None:
            self._adaptive_manager.record_task_time(task_time)

    def get_idle_time(self) -> Optional[float]:
        """
        获取当前队列空闲时间

        Returns:
            float: 队列空闲时间（秒），如果当前不空闲则返回None
        """
        if self._idle_start_time is None:
            return None
        return time.time() - self._idle_start_time

    def should_scale_down(self) -> bool:
        """
        判断是否应该缩减线程（使用自适应策略）

        Returns:
            bool: 如果应该缩容则返回True
        """
        if self._adaptive_manager is None:
            return False

        with self.threads_lock:
            current_workers = len(self.worker_threads)
            queue_size = self.task_queue.qsize()
            idle_time = self.get_idle_time()

            return self._adaptive_manager.should_scale_down(current_workers, queue_size, idle_time)

    def get_adaptive_stats(self) -> Optional[Dict[str, Any]]:
        """
        获取自适应管理器的统计信息

        Returns:
            Dict[str, Any]: 统计信息字典，如果自适应管理未启用则返回None
        """
        if self._adaptive_manager is not None:
            return self._adaptive_manager.get_stats()
        return None

    def _try_exit_if_above_min(self, thread_name: str) -> bool:
        """
        尝试从线程列表中移除当前线程（仅在高于 min_workers 时）

        通过在锁内原子性地检查数量并移除，防止多线程同时退出导致低于 min_workers。

        Args:
            thread_name: 线程名称

        Returns:
            bool: 如果成功移除并退出返回True，否则返回False
        """
        with self.threads_lock:
            if len(self.worker_threads) <= self.min_workers:
                self.logger.debug(f"线程 {thread_name} 已达到最小线程数限制，不退出")
                return True  # 返回 True 表示不需要继续检查，但不退出
            current_thread = threading.current_thread()
            if current_thread in self.worker_threads:
                self.worker_threads.remove(current_thread)
                self.logger.info(f"空闲线程退出: {thread_name}")
                return True
            return False

    def _check_idle_timeout(self, thread_name: str, idle_start: Optional[float]) -> bool:
        """
        检查空闲超时，如果超时则尝试退出线程

        Args:
            thread_name: 线程名称
            idle_start: 空闲开始时间

        Returns:
            bool: 如果应该退出线程则返回True，否则返回False
        """
        now = time.time()
        if idle_start is None:
            return False

        idle_duration = now - idle_start

        # 使用自适应策略判断是否应该缩容
        if self._adaptive_manager is not None:
            with self.threads_lock:
                current_workers = len(self.worker_threads)
                queue_size = self.task_queue.qsize()

            if self._adaptive_manager.should_scale_down(current_workers, queue_size, idle_duration):
                return self._try_exit_if_above_min(thread_name)
            return False

        # 原始策略：使用 idle_timeout
        if idle_duration >= self.idle_timeout:
            return self._try_exit_if_above_min(thread_name)
        return False

    # 编程错误类型列表，遇到时快速失败
    _PROGRAMMING_ERRORS = frozenset(
        {
            "TypeError",
            "AttributeError",
            "ValueError",
            "KeyError",
            "IndexError",
        }
    )

    def _handle_task_exception(self, e: Exception, thread_name: str) -> bool:
        """
        处理任务执行异常

        Args:
            e: 捕获的异常
            thread_name: 线程名称

        Returns:
            bool: True 表示应该退出循环，False 表示继续运行
        """
        if isinstance(e, KeyboardInterrupt):
            self.logger.info(f"工作线程收到中断信号: {thread_name}")
            return True
        if isinstance(e, SystemExit):
            raise
        if isinstance(e, queue.Full):
            self.logger.warning(f"工作线程意外遇到队列满异常: {thread_name}")
            return False
        if isinstance(e, TimeoutError):
            self.logger.warning(f"工作线程任务执行超时: {e}")
            return False
        if isinstance(e, (IOError, OSError, ConnectionError)):
            self.logger.warning(f"工作线程遇到 I/O 相关异常 [{type(e).__name__}]: {e}")
            return False
        if isinstance(e, (MemoryError, ResourceWarning)):
            self.logger.error(f"工作线程遇到资源异常 [{type(e).__name__}]: {e}", exc_info=True)
            return False
        if isinstance(e, RuntimeError):
            self.logger.error(f"工作线程遇到运行时异常 [{type(e).__name__}]: {e}", exc_info=True)
            return False

        error_type = type(e).__name__
        if error_type in self._PROGRAMMING_ERRORS:
            self.logger.critical(
                f"工作线程遇到编程错误 [{error_type}]: {e}，建议修复代码", exc_info=True
            )
            raise
        self.logger.error(f"工作线程执行未预期异常 [{error_type}]: {e}", exc_info=True)
        return False

    def _worker_loop(self, idle_poll: bool = False) -> None:
        """
        工作线程主循环

        从任务队列中获取任务并执行。当空闲时间超过 idle_timeout 且
        当前线程数大于 min_workers 时，线程会自动退出以节省资源。

        Args:
            idle_poll: 空闲时按短超时轮询队列（见 _create_and_start_worker）
        """
        thread_name = threading.current_thread().name
        self.logger.debug("工作线程启动: %s", thread_name)
        idle_start: Optional[float] = None
        get_timeout: float = self.PROBE_WORKER_GET_TIMEOUT if idle_poll else self.QUEUE_GET_TIMEOUT

        try:
            while self._running_event.is_set():
                # GIL 争用探测：仅在探测窗口内、且队列深于高水位时对取任务
                # 计时，常态下只多一次属性读与分支。队列很深时这次取任务
                # 不会因别的 worker 抢先而落空，其耗时 ≈ 重取 GIL 的等待；
                # 队列浅时两个 worker 会抢同一个任务，输家等到的是下一次
                # 提交，那不是 GIL 等待。任务耗时样本也只在这个条件下记：
                # 队列浅时任务多半独占运行，混进来会把争用稀释掉
                adaptive = self._adaptive_manager
                wait_started: Optional[float] = None
                if adaptive is not None and adaptive.probe_active:
                    if self.task_queue.qsize() > self.queue_threshold_high:
                        wait_started = time.perf_counter()

                try:
                    task = self.task_queue.get(timeout=get_timeout)

                    if task is None:
                        self.task_queue.task_done()
                        break

                    if wait_started is not None and adaptive is not None:
                        adaptive.record_gil_wait(time.perf_counter() - wait_started)

                    idle_start = None
                    # 用 perf_counter 计时：time.time() 在部分平台（Windows
                    # 上 3.12 及以前）分辨率约 15ms，微小任务会记成 0
                    task_start_time = time.perf_counter()
                    self._execute_task(task)
                    self.task_queue.task_done()
                    task_time = time.perf_counter() - task_start_time
                    self.record_task_time(task_time)
                    if wait_started is not None and adaptive is not None:
                        adaptive.record_probe_task_time(task_time)

                    if self._shrink_target is not None and self._exit_if_beyond_shrink_target():
                        break

                except queue.Empty:
                    # 阻塞在取任务上的多余 worker 至多在一个超时后走到这里，
                    # 此时按收缩目标退出
                    if self._shrink_target is not None and self._exit_if_beyond_shrink_target():
                        break
                    if idle_start is None:
                        idle_start = time.time()
                        if self._adaptive_manager is not None:
                            self._idle_start_time = idle_start
                    elif self._check_idle_timeout(thread_name, idle_start):
                        break
                    continue

                except Exception as e:
                    if self._handle_task_exception(e, thread_name):
                        break
        finally:
            if thread_name in self._thread_exit_events:
                self._thread_exit_events[thread_name].set()
                del self._thread_exit_events[thread_name]
            self.logger.debug("工作线程退出: %s", thread_name)

    def send_shutdown_signals(self) -> None:
        """
        向所有工作线程发送退出信号

        通过向任务队列中放入 None 值来通知工作线程退出。
        如果队列已满，会尝试等待并重试。
        """
        with self.threads_lock:
            thread_count = len(self.worker_threads)

        # 尝试发送退出信号,如果队列满则等待
        signals_sent = 0
        for _ in range(thread_count):
            try:
                # type: ignore[arg-type]  # None是特殊的退出信号
                self.task_queue.put_nowait(None)  # type: ignore[arg-type]
                signals_sent += 1
            except queue.Full:
                # 队列已满,尝试等待并重试
                try:
                    # type: ignore[arg-type]  # None是特殊的退出信号
                    self.task_queue.put(None, timeout=self.QUEUE_PUT_TIMEOUT)  # type: ignore[arg-type]
                    signals_sent += 1
                except queue.Full:
                    self.logger.warning(
                        f"无法发送退出信号给所有线程，已发送: {signals_sent}/{thread_count}"
                    )
                    break

        if signals_sent < thread_count:
            self.logger.warning(
                f"只发送了 {signals_sent}/{thread_count} 个退出信号，"
                f"部分线程可能需要等待超时退出"
            )
        else:
            self.logger.info(f"成功发送 {signals_sent} 个退出信号给工作线程")

    def wait_for_threads_exit(self, join_timeout: int) -> None:
        """
        等待所有工作线程退出

        在锁内创建线程副本以避免竞态条件，然后逐个等待线程退出。
        使用退出事件确认机制，确保线程完全退出。
        如果线程在超时时间内未退出，会记录警告但继续执行。

        Args:
            join_timeout: 线程join超时时间（秒）
        """
        # 在锁内创建线程副本，避免竞态条件
        with self.threads_lock:
            threads_to_wait = list(self.worker_threads)

        for thread in threads_to_wait:
            if thread.is_alive():
                try:
                    # 等待线程退出事件设置（表示线程已完成清理）
                    exit_event = self._thread_exit_events.get(thread.name)
                    if exit_event:
                        exit_event.wait(timeout=join_timeout)

                    # 执行线程 join
                    thread.join(timeout=join_timeout)
                    if thread.is_alive():
                        self.logger.warning(f"线程 {thread.name} 在超时后仍未退出")
                    else:
                        self.logger.debug(f"线程 {thread.name} 已退出")
                except RuntimeError as e:
                    # RuntimeError可能发生在join已死线程时
                    self.logger.warning(f"线程 {thread.name} join 失败 [RuntimeError]: {e}")
                except Exception as e:
                    # 其他未预期的异常
                    error_type = type(e).__name__
                    self.logger.warning(f"线程 {thread.name} join 失败 [{error_type}]: {e}")

        # 清理所有退出事件引用
        self._thread_exit_events.clear()
