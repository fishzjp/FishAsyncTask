"""
自适应线程管理模块

包含自适应工作线程管理器和 CPU 监控器。
"""

import logging
import statistics
import time
from collections import deque
from typing import Any, Deque, Dict, List, Optional


class CPUMonitor:
    """
    CPU使用率监控器

    使用psutil获取系统CPU使用率，支持采样平均。
    """

    def __init__(self, sample_interval: float = 0.5, sample_count: int = 3):
        """
        初始化CPU监控器

        Args:
            sample_interval: 保留参数（兼容既有配置）；非阻塞采样以
                调用方的检查节拍为实际采样间隔
            sample_count: 滑动窗口内参与平均的采样个数
        """
        self.sample_interval = sample_interval
        self.sample_count = sample_count
        self._psutil_available = self._check_psutil()
        self._recent_samples: Deque[float] = deque(maxlen=self.sample_count)
        if self._psutil_available:
            try:
                import psutil

                # 预热基线：interval=None 的首次调用返回自进程启动以来
                # 的累计读数，丢弃之；此后每次调用都是最近一个采样窗
                # 的增量，可直接进入滑动窗口
                psutil.cpu_percent(interval=None)
            except Exception:
                pass

    def _check_psutil(self) -> bool:
        """
        检查psutil是否可用

        Returns:
            bool: 如果psutil可用则返回True
        """
        try:
            import psutil  # noqa: F401

            return True
        except ImportError:
            return False

    def get_cpu_usage(self) -> Optional[float]:
        """
        获取CPU使用率

        如果psutil不可用，返回None。

        非阻塞采样：psutil.cpu_percent(interval=None) 立即返回自上次
        调用以来的平均使用率，由调用方的检查节拍充当采样间隔，读数
        进入滑动窗口取均值。此前的阻塞式采样（interval>0）会在扩容
        检查持有 threads_lock 期间串行阻塞最多
        sample_interval * sample_count 秒，直接拖慢突发期的扩容节奏，
        因此不再使用。

        Returns:
            float: CPU使用率（0.0-1.0），如果不可用则返回None
        """
        if not self._psutil_available:
            return None

        try:
            import psutil

            percent = psutil.cpu_percent(interval=None)
            self._recent_samples.append(float(percent))
            avg_cpu = sum(self._recent_samples) / len(self._recent_samples)
            return avg_cpu / 100.0  # 转换为0.0-1.0范围
        except Exception:
            # 如果获取失败，返回None
            return None

    def get_cpu_count(self) -> int:
        """
        获取CPU核心数

        如果psutil不可用或返回None，返回1。

        Returns:
            int: CPU核心数
        """
        if not self._psutil_available:
            return 1

        try:
            import psutil

            count = psutil.cpu_count()
            return count if count is not None else 1
        except Exception:
            return 1


class AdaptiveWorkerManager:
    """
    自适应工作线程管理器

    基于CPU使用率、队列积压和任务执行时间动态调整线程数量。
    支持CPU监控，在CPU使用率过高时避免过度扩容。

    使用场景：
    - 任务负载波动较大的场景
    - 需要根据系统负载自动调整资源的场景
    - CPU密集型和I/O密集型任务混合的场景

    配置说明：
    - min_workers / max_workers: 线程数边界
    - cpu_threshold: CPU使用率阈值，超过此值时避免扩容
    - queue_threshold_high: 队列积压阈值，达到此值时触发扩容
    - queue_threshold_low: 队列空闲阈值，低于此值时触发缩容
    - scale_up_cooldown: 扩容冷却期（秒），避免频繁扩容
    - scale_down_cooldown: 缩容冷却期（秒），避免频繁缩容

    扩容对哪些任务有用：
    - 释放 GIL 的任务（I/O、sleep、C 扩展）并行执行，扩容有收益
    - 纯 Python 任务受 GIL 约束，worker 越多争用越重；短任务的有害区间
      从微任务延伸到数百微秒
    两者靠任务耗时长短分不开（约 200µs 的 I/O 任务与纯 Python 任务结果
    相反），所以直接测量 worker 之间的 GIL 争用：近期任务够长才直接成批
    扩容，否则先只加 1 个探测 worker，在队列深于高水位时采样（两个
    worker 都有活干的时候），按两个信号判定——取任务的等待相对任务耗时
    的比例，以及任务耗时的离散度；都未达到才成批扩容。判"无争用"比判
    "饱和"需要更多的证据。
    """

    # 近期任务耗时（中位数）不低于此值：不探测，直接成批扩容。
    # 该量级纯 Python 扩容中性、I/O 受益
    FAST_PATH_TASK_TIME = 1e-3
    # 探测窗口内 平均等待 / 平均任务耗时 达到此值：判定 GIL 饱和。
    # 校准（2 个 worker、队列很深；Python 3.9 / 3.11 / 3.12；提交方在
    # 主线程与在后台线程各测过）：I/O 任务 97.5% 的窗口 ≤ 0.072，其余是
    # 机器卡顿的窗口（最高 0.131，会被误判）；纯 Python 微任务 ≥ 0.107，
    # 30–200µs 的纯 Python 任务多数在 0.1 以上、约 3% 的窗口低于阈值。
    # 两侧余量约 1.3 倍，落在两者之间的负载本来就难以区分
    CONTENTION_RATIO = 0.08
    # 探测窗口内任务耗时的离散度（截尾均值 / 中位数）达到此值、且不低于
    # 池在 min 时的 2 倍：判定 GIL 饱和。等待落在任务体内时等待比看不到
    # 争用。校准：等待落在任务体内的运行时（实测 Python 3.9）上纯 Python
    # 微任务 2.5–16；I/O 典型 0.9–1.3，机器卡顿的窗口偶尔超过 2（会被误判）
    DISPERSION_RATIO = 2.0
    # 样本不足不下结论
    PROBE_MIN_SAMPLES = 20
    # 判"无争用"所需的证据：窗口内 样本数 × 任务耗时中位数（约等于两个
    # worker 在深积压下各跑了多久）不低于此值。争用在部分运行时上要过几
    # 毫秒才显现，只凭开头几十个样本判无争用会放行成批扩容；判饱和不需要
    # 这么多证据——那个方向的判错只是不扩容
    PROBE_CLEAN_COVERAGE = PROBE_MIN_SAMPLES * FAST_PATH_TASK_TIME
    # 窗口到期仍证据不足时，两个 worker 的忙碌比例（任务耗时之和 ÷ 窗口
    # 时长 ÷ 2）不低于此值视为任务很长：完成得少才攒不够样本，扩容无害
    PROBE_LONG_TASK_BUSY = 0.5
    # 探测窗口上限：到期仍没有足够的证据，不扩容并缩回
    PROBE_MAX_DURATION = 0.05
    # 探测进行中，下一次检查提前到这么久之后
    PROBE_RECHECK_INTERVAL = 0.02
    # 距上一次被触发的检查超过此值：视为新的一轮积压
    EPISODE_GAP = 0.5
    # 已判定饱和且积压持续：隔这么久重探一次，负载切换后能恢复扩容
    GIL_BOUND_REPROBE_INTERVAL = 2.0

    def __init__(
        self,
        min_workers: int,
        max_workers: int,
        cpu_threshold: float = 0.8,
        queue_threshold_high: int = 100,
        queue_threshold_low: int = 10,
        scale_up_cooldown: float = 5.0,
        scale_down_cooldown: float = 30.0,
        use_cpu_monitoring: bool = True,
    ):
        """
        初始化自适应工作线程管理器

        Args:
            min_workers: 最小工作线程数
            max_workers: 最大工作线程数
            cpu_threshold: CPU使用率阈值（0.0-1.0），超过此值时避免扩容
            queue_threshold_high: 队列积压高阈值，达到此值时触发扩容
            queue_threshold_low: 队列空闲低阈值，低于此值且空闲超时后触发缩容
            scale_up_cooldown: 扩容冷却期（秒）
            scale_down_cooldown: 缩容冷却期（秒）
            use_cpu_monitoring: 是否启用CPU监控
        """
        self.min_workers = min_workers
        self.max_workers = max_workers
        self.cpu_threshold = cpu_threshold
        self.queue_threshold_high = queue_threshold_high
        self.queue_threshold_low = queue_threshold_low
        self.scale_up_cooldown = scale_up_cooldown
        self.scale_down_cooldown = scale_down_cooldown
        self.use_cpu_monitoring = use_cpu_monitoring

        # 冷却期跟踪
        self._last_scale_up = 0.0
        self._last_scale_down = 0.0

        # 任务执行时间统计（最近100个任务）
        self._task_times: Deque[float] = deque(maxlen=100)

        # GIL 争用探测。工作线程仅在 probe_active 为真时对取任务计时并
        # 追加样本；判定只发生在扩容检查线程里。probe_active 是普通属性：
        # worker 循环每次取任务都要读它
        self.probe_active = False
        self._probe_started = 0.0
        self._probe_restarted = False
        self._probe_waits: List[float] = []
        self._probe_task_times: List[float] = []
        self._probe_baseline_dispersion: Optional[float] = None
        # 最近一次检查时池在 min 的任务耗时离散度（没有则尚未有过）：
        # 探测判定里离散度信号的对照
        self._solo_dispersion: Optional[float] = None
        # 最近一次结算的信号读数（诊断用）
        self.last_probe: Dict[str, Any] = {}

        # 一轮积压内的扩容状态：idle / probing（探测中）/ burst（成批
        # 扩容）/ bound（已判定 GIL 饱和）
        self._state = "idle"
        self._gil_bound_since = 0.0
        self._shrink_requested = False
        self._last_scale_check = 0.0

        # CPU监控器（可选）
        self._cpu_monitor: Optional["CPUMonitor"] = None
        if use_cpu_monitoring:
            self._cpu_monitor = CPUMonitor()

    @property
    def gil_bound(self) -> bool:
        """本轮积压内已判定 GIL 饱和：不再因积压扩容"""
        return self._state == "bound"

    def should_scale_up(
        self,
        current_workers: int,
        queue_size: int,
        cpu_usage: Optional[float] = None,
    ) -> bool:
        """
        判断是否应该扩展线程

        扩容条件（需全部满足）：
        1. 当前线程数小于最大限制
        2. 队列积压超过高阈值，或 CPU 使用率低于阈值且队列多于线程数
        3. 距离上次扩容超过冷却期（重度积压豁免）

        被触发后的决策见 _decide_scale_up。返回 True 时调用方据
        probe_active 决定是只加 1 个探测 worker 还是按积压量成批扩容。
        已判定饱和且积压持续时，被触发的检查会定期重探：负载切换后能
        恢复扩容。

        Args:
            current_workers: 当前工作线程数
            queue_size: 当前队列积压任务数
            cpu_usage: 当前CPU使用率（0.0-1.0），可选

        Returns:
            bool: 如果应该扩容则返回True
        """
        now = time.time()
        heavy_backlog = queue_size > self.queue_threshold_high

        # 一轮积压的边界：距上一次被触发的检查已超过 EPISODE_GAP，或积压
        # 已消退。不做记忆——陈旧的探测/饱和/成批状态会拦住随后到来的、
        # 负载类型不同的突发
        #
        # 例外：探测已攒够样本时先结算。样本是队列很深时取的，测量与队列
        # 此刻的深浅无关；队列在满与空之间快速震荡时（提交方被 worker
        # 饿住），一次波谷读数不该丢掉有效的测量、让下一轮重新探测
        if now - self._last_scale_check > self.EPISODE_GAP:
            self._reset_episode()
        elif self._state == "probing" and len(self._probe_task_times) >= self.PROBE_MIN_SAMPLES:
            return self._settle_probe(now, heavy_backlog)
        elif queue_size <= self.queue_threshold_low:
            self._reset_episode()

        if current_workers <= self.min_workers and self._state == "idle":
            # 刷新"池在 min 时"的任务耗时离散度：此时耗时不收池内争用影响，
            # 是探测判定里离散度信号的对照。探测开始时池里可能已有多余
            # worker、历史已被争用污染，不能用那时的历史做对照
            solo = self._dispersion(list(self._task_times))
            if solo is not None:
                self._solo_dispersion = solo

        # 条件1: 检查最大线程数限制
        if current_workers >= self.max_workers:
            return False

        # 探测进行中：这次检查多半是探测自己的复查续排带来的，直接结算，
        # 不看冷却期与触发条件
        if self._state == "probing":
            return self._settle_probe(now, heavy_backlog)

        # 条件2: 是否触发（队列重度积压，或 CPU 空闲且队列多于线程数）
        cpu_path = (
            self.use_cpu_monitoring
            and cpu_usage is not None
            and cpu_usage < self.cpu_threshold
            and queue_size > current_workers
        )
        if not heavy_backlog and not cpu_path:
            return False

        if self._state != "bound" or heavy_backlog:
            # 条件3: 检查扩容冷却期
            # 队列积压超过高阈值时豁免冷却：突发负载必须尽快扩容，
            # 检查节拍（默认 100ms）与单次扩容批量上限已足以限制扩容速率；
            # 冷却期只用于保护 CPU 路径与轻度积压场景，避免线程反复启停
            if not heavy_backlog and now - self._last_scale_up < self.scale_up_cooldown:
                return False

        self._last_scale_check = now
        if not self._decide_scale_up(current_workers, now, heavy_backlog):
            return False
        self._last_scale_up = now
        if not self.probe_active:
            # 成批扩容：没等到判定的上一轮探测留下的收缩请求作废——池子在
            # 扩，那个探测 worker 留下就是普通的 worker
            self._shrink_requested = False
        return True

    def _decide_scale_up(self, current_workers: int, now: float, heavy_backlog: bool) -> bool:
        """一次被触发的检查的扩容决策"""
        if self._state == "bound":
            # 已判定 GIL 饱和：不再因积压扩容（CPU 路径同样受约束）；
            # 重度积压持续时定期重探
            if not heavy_backlog or now - self._gil_bound_since < self.GIL_BOUND_REPROBE_INTERVAL:
                return False
            self._start_probe(now)
            return current_workers <= self.min_workers

        if self._state == "burst":
            return True

        recent = self._recent_task_time()
        if recent is None or recent >= self.FAST_PATH_TASK_TIME:
            # 无历史：负载类型未知，不让长任务的首次突发被探测拖延。
            # 近期任务够长：纯 Python 扩容中性、I/O 受益，不必探测
            self._state = "burst"
            return True

        # 近期是短任务：先探测，只加 1 个（池里已有多余 worker 时只测
        # 不加）。队列重度积压和轻度积压的 CPU 路径都走这里：轻度积压下
        # 不经探测就成批加线程，正是 GIL 受限的微任务把池子撑大的入口
        self._start_probe(now)
        return current_workers <= self.min_workers

    def _start_probe(self, now: float) -> None:
        self._probe_waits.clear()
        self._probe_task_times.clear()
        self._probe_started = now
        self._probe_restarted = False
        # 离散度信号的对照：池在 min 时的读数
        self._probe_baseline_dispersion = self._solo_dispersion
        self.probe_active = True
        self._state = "probing"

    def _settle_probe(self, now: float, deep_backlog: bool) -> bool:
        """
        结算进行中的探测

        三种结果：GIL 饱和（不扩、请求缩回 min）；无争用（成批扩容）；
        证据不足（不扩容并缩回）。两个方向的证据要求不对称——测到争用
        即可判饱和，判无争用则要样本覆盖够长的时间（PROBE_CLEAN_COVERAGE）：
        把 I/O 判成饱和只是晚一点扩容，把纯 Python 判成无争用会放行成批
        扩容。

        窗口到期时证据仍不足：两个 worker 大部分时间都在执行任务（任务很长，
        完成得少才攒不够样本）则沿用直接扩容；否则积压此刻仍深的先续测一个
        窗口（上一个窗口多半是积压刚冒头就回落，没采到有代表性的样本）。
        其余情况不扩容——为测量加的 worker 收回，下一次被触发的检查重新
        探测。

        样本都来自队列深于高水位的时候（见 WorkerManager 的工作线程
        循环）：队列浅时两个 worker 抢同一个任务，等到的不是 GIL；任务也
        多半是独占运行的，看不出争用。等待样本够数才参与判定。

        Args:
            now: 当前时间
            deep_backlog: 队列当前是否深于高水位
        """
        tasks = self._probe_task_times
        if now - self._probe_started < self.PROBE_MAX_DURATION and not self._probe_is_decided():
            return False  # 证据不足且未到期：等下一次检查

        count = len(tasks)
        contended = count >= self.PROBE_MIN_SAMPLES and self._probe_says_contended(
            self._usable_waits(), tasks
        )
        if contended:
            self.probe_active = False
            self._state = "bound"
            self._gil_bound_since = now
            self._shrink_requested = True
            return False

        if self._probe_is_clean(count):
            self.probe_active = False
            self._state = "burst"
            return True

        # 窗口到期，证据仍不足
        if deep_backlog:
            elapsed = now - self._probe_started
            busy = sum(tasks) / (2.0 * elapsed) if elapsed > 0 else 0.0
            if busy >= self.PROBE_LONG_TASK_BUSY:
                # 任务很长：两个 worker 大部分时间在执行任务
                self.probe_active = False
                self._state = "burst"
                return True
            if not self._probe_restarted:
                self._probe_restarted = True
                self._probe_started = now
                self._probe_waits.clear()
                tasks.clear()
                # 检查迟到时 worker 侧已按到期自行停采：续测的窗口要重新
                # 开始采样
                self.probe_active = True
                return False

        # 无从判定，也没有扩容的必要。为测量加的 worker 不该留下来
        self.probe_active = False
        self._state = "idle"
        self._shrink_requested = True
        return False

    def _usable_waits(self) -> List[float]:
        """够数的等待样本；不够数时返回空列表（不参与判定）"""
        return self._probe_waits if len(self._probe_waits) >= self.PROBE_MIN_SAMPLES else []

    def _probe_is_clean(self, count: int) -> bool:
        """证据是否够判"无争用"：样本数达到下限，且覆盖时长够长

        覆盖时长 = 样本数 × 任务耗时中位数。用中位数：个别被系统卡顿拖长
        的任务不该把覆盖时长撑够。
        """
        if count < self.PROBE_MIN_SAMPLES:
            return False
        return count * statistics.median(self._probe_task_times) >= self.PROBE_CLEAN_COVERAGE

    def _probe_is_decided(self) -> bool:
        """窗口未到期时，手头的证据是否已够下结论"""
        if len(self._probe_task_times) < self.PROBE_MIN_SAMPLES:
            return False
        if self._probe_says_contended(self._usable_waits(), self._probe_task_times):
            return True
        return self._probe_is_clean(len(self._probe_task_times))

    def _probe_says_contended(self, waits: List[float], tasks: List[float]) -> bool:
        """
        探测窗口的样本是否表明 worker 之间在抢 GIL

        GIL 等待落在取任务里、还是落在任务体内，取决于平台的线程调度
        行为（同一台机器上 Python 3.11 与 3.9 就不同），所以两个信号都
        要看。

        - 等待比：平均等待 / 平均任务耗时。等待落在取任务里时大
          （worker 取到任务后要等另一个让出 GIL）。没有等待样本
          （队列不深）时不参与判定
        - 离散度：任务耗时的截尾均值 / 中位数，对照池在 min 时的读数。
          等待落在任务体内时大（任务被另一个 worker 的时间片打断，
          一部分任务被拖长）。任务耗时本来就很分散的负载（长短混合的
          I/O）前后读数一样，不算争用

        两个信号的分子分母取自同一个窗口，机器整体变慢时一起变，
        不影响判定。判不出来（计时分辨率不足、没有池在 min 时的对照）
        时不判饱和：漏判只是回到不探测的行为，误判会拦住真正需要扩容
        的 I/O。

        Args:
            waits: 窗口内的等待样本（不足 PROBE_MIN_SAMPLES 个时传空列表）
            tasks: 窗口内的任务耗时样本
        """
        mean_task = sum(tasks) / len(tasks)
        wait_ratio = None
        if waits and mean_task > 0:
            wait_ratio = sum(waits) / len(waits) / mean_task

        dispersion = self._dispersion(tasks)
        baseline = self._probe_baseline_dispersion
        self.last_probe = {
            "samples": len(tasks),
            "wait_samples": len(waits),
            "wait_ratio": wait_ratio,
            "dispersion": dispersion,
            "baseline_dispersion": baseline,
            "median_task": statistics.median(tasks),
            "median_wait": statistics.median(waits) if waits else None,
        }

        if wait_ratio is not None and wait_ratio >= self.CONTENTION_RATIO:
            return True
        return (
            dispersion is not None
            and baseline is not None
            and dispersion >= self.DISPERSION_RATIO
            and dispersion >= self.DISPERSION_RATIO * baseline
        )

    def _dispersion(self, samples: List[float]) -> Optional[float]:
        """
        任务耗时的离散度：去掉最高 10%（至少 2 个）后的均值 / 中位数

        截尾是为了不让个别被操作系统调度出去的任务单独撑高均值。
        样本不足 PROBE_MIN_SAMPLES 个或中位数为 0 时返回 None。

        Args:
            samples: 任务耗时样本（秒）
        """
        if len(samples) < self.PROBE_MIN_SAMPLES:
            return None
        ordered = sorted(samples)
        median = statistics.median(ordered)
        if median <= 0:
            return None
        kept = len(ordered) - max(2, len(ordered) // 10)
        return sum(ordered[:kept]) / kept / median

    def _reset_episode(self) -> None:
        if self._state == "probing":
            # 探测没等到判定就结束了：为测量加的 worker 不该留下来
            self._shrink_requested = True
        self.probe_active = False
        self._state = "idle"

    def _recent_task_time(self) -> Optional[float]:
        """近期任务耗时的中位数；无历史返回 None。

        用中位数而非均值：混合负载里少数长任务不该把大量微任务带进
        成批扩容。
        """
        if not self._task_times:
            return None
        return float(statistics.median(self._task_times))

    def record_gil_wait(self, waited: float) -> None:
        """
        记录一次取任务的等待样本（工作线程调用，仅探测窗口内有效）

        Args:
            waited: 队列深于高水位时一次取任务的耗时（秒）
        """
        if not self.probe_active:
            return
        if time.time() - self._probe_started > self.PROBE_MAX_DURATION:
            # 迟迟等不到评估检查（积压在评估前回落、续排停止）：到期
            # 自停，不让计时开销在探测结束后留在取任务路径上
            self.probe_active = False
            return
        self._probe_waits.append(waited)

    def record_probe_task_time(self, task_time: float) -> None:
        """
        记录探测窗口内完成的一个任务耗时（工作线程调用，仅探测窗口内有效）

        是等待比的分母，也是离散度信号的输入。与等待取自同一个窗口、
        同样只在队列深于高水位时采集：不受探测之前的历史影响。

        Args:
            task_time: 任务执行时间（秒）
        """
        if self.probe_active:
            self._probe_task_times.append(task_time)

    def take_shrink_request(self) -> bool:
        """
        取出并清除挂起的收缩请求

        Returns:
            bool: 自上次取出后是否判定过 GIL 饱和
        """
        if self._shrink_requested:
            self._shrink_requested = False
            return True
        return False

    def should_scale_down(
        self,
        current_workers: int,
        queue_size: int,
        idle_time: Optional[float] = None,
    ) -> bool:
        """
        判断是否应该缩减线程

        缩容条件（需全部满足）：
        1. 当前线程数大于最小限制
        2. 距离上次缩容超过冷却期
        3. 队列为空且空闲时间超过阈值

        Args:
            current_workers: 当前工作线程数
            queue_size: 当前队列积压任务数
            idle_time: 队列空闲时间（秒），可选

        Returns:
            bool: 如果应该缩容则返回True
        """
        now = time.time()

        # 条件1: 检查最小线程数限制
        if current_workers <= self.min_workers:
            return False

        # 条件2: 检查缩容冷却期
        if now - self._last_scale_down < self.scale_down_cooldown:
            return False

        # 条件3: 队列为空且空闲时间超过缩容冷却期
        if queue_size == 0 and idle_time is not None:
            # 如果冷却期已禁用（scale_down_cooldown <= 0），不允许缩容
            if self.scale_down_cooldown <= 0:
                return False
            # 如果空闲时间超过缩容冷却期，可以缩容
            if idle_time >= self.scale_down_cooldown:
                self._last_scale_down = now
                return True

        return False

    def record_task_time(self, task_time: float) -> None:
        """
        记录任务执行时间

        Args:
            task_time: 任务执行时间（秒）
        """
        self._task_times.append(task_time)

    def get_avg_task_time(self) -> float:
        """
        获取平均任务执行时间

        Returns:
            float: 平均任务执行时间（秒），如果没有数据则返回0
        """
        if not self._task_times:
            return 0.0
        return sum(self._task_times) / len(self._task_times)

    def get_cpu_usage(self) -> Optional[float]:
        """
        获取当前CPU使用率

        Returns:
            float: CPU使用率（0.0-1.0），如果CPU监控不可用则返回None
        """
        if self._cpu_monitor is not None:
            return self._cpu_monitor.get_cpu_usage()
        return None

    def get_stats(self) -> Dict[str, Any]:
        """
        获取管理器统计信息

        Returns:
            Dict[str, Any]: 统计信息字典
        """
        return {
            "min_workers": self.min_workers,
            "max_workers": self.max_workers,
            "cpu_threshold": self.cpu_threshold,
            "queue_threshold_high": self.queue_threshold_high,
            "queue_threshold_low": self.queue_threshold_low,
            "scale_up_cooldown": self.scale_up_cooldown,
            "scale_down_cooldown": self.scale_down_cooldown,
            "use_cpu_monitoring": self.use_cpu_monitoring,
            "avg_task_time": self.get_avg_task_time(),
            "task_count": len(self._task_times),
            "probe_active": self.probe_active,
            "gil_bound": self.gil_bound,
            "cpu_usage": self.get_cpu_usage(),
            "last_scale_up": self._last_scale_up,
            "last_scale_down": self._last_scale_down,
        }
