"""GIL 感知扩容

锁定扩容决策的新协议，逐项独立验收：
- 决策表（生产 AdaptiveWorkerManager.should_scale_up）：无历史或长任务直接
  扩容；短任务积压先只加 1 个探测 worker；探测窗口内按两个信号判定 GIL
  饱和（不再因积压扩容，并请求缩回 min），都未达到则照常成批扩容；积压
  消退后状态清零；饱和持续时定期重探
  - 等待比：平均等待 / 平均任务耗时——等待落在取任务里时大
  - 离散度：任务耗时的截尾均值 / 中位数，且不低于探测前的 2 倍——等待
    落在任务体内时大（同一台机器上 Python 3.11 与 3.9 就分属两种形态）；
    长短混合的负载基线一样分散，不算争用
  - 判不出来（计时分辨率不足、基线样本太少）不判饱和：漏判只是回到
    不探测的行为，误判会拦住真正需要扩容的 I/O
- 判定的证据要求不对称：测到争用即可判饱和；判"无争用"要样本覆盖够长
  的时间（PROBE_CLEAN_COVERAGE）——把 I/O 判成饱和只是晚一点扩容，把
  纯 Python 判成无争用会放行成批扩容
- 探测窗口有界：到期证据仍不足时不扩并缩回；已有的样本够长（历史陈旧、
  任务其实很长）则沿用直接扩容；积压此刻仍深的先续测一个窗口。采样自行
  到期停止（不让计时开销常态驻留）
- 重度积压与轻度积压的 CPU 路径对短任务都先探测；等待样本与任务耗时样本
  都只在队列深于高水位时采集（队列浅时 worker 会抢同一个任务，等到的
  不是 GIL，任务也多半独占运行）
- 缩回：worker 完成任务后若超出收缩目标则退出，min worker 不动；随后的
  扩容使未生效的收缩请求作废
- 没等到判定的探测留下的收缩请求：隔了一轮之后若随即开新的探测，探测期间
  收缩目标不低于 min + 1（探测 worker 不被收走）；若成批扩容，请求作废。
  续测的窗口重新开始采样
- 集成（生产通道）：微任务突发后线程数回到 min；I/O 突发仍照常扩容；
  探测期间检查以更短间隔续排

依赖生产通道的集成测试断言的是真实 GIL 争用信号，需要 Rust 扩展：
取任务时释放 GIL，等待才会落在取任务里。

注意：TaskManager 是单例注册表，使用它的测试必须使用独立 instance_key。
"""

import queue
import threading
import time
from typing import Any, Callable, List, Optional, Tuple
from unittest.mock import Mock

import pytest

from fish_async_task import TaskManager
from fish_async_task.task_channel import TaskChannel
from fish_async_task.types import TaskTuple
from fish_async_task.worker import AdaptiveWorkerManager, WorkerManager

HIGH = 100  # queue_threshold_high
LOW = 10  # queue_threshold_low
BACKLOG = 500  # 远超高水位的积压


# ---- AdaptiveWorkerManager：决策表 ----


def _adaptive(**overrides: Any) -> AdaptiveWorkerManager:
    params: dict = dict(
        min_workers=1,
        max_workers=40,
        queue_threshold_high=HIGH,
        queue_threshold_low=LOW,
        scale_up_cooldown=5.0,
        use_cpu_monitoring=False,
    )
    params.update(overrides)
    return AdaptiveWorkerManager(**params)


def _record_history(am: AdaptiveWorkerManager, task_time: float, count: int = 50) -> None:
    """喂入 count 个任务耗时样本，构成近期任务历史"""
    for _ in range(count):
        am.record_task_time(task_time)


def _start_probe(am: AdaptiveWorkerManager, current: int = 1) -> bool:
    """走到探测中：返回启动探测的那次决策结果"""
    decided = am.should_scale_up(current, BACKLOG)
    assert am.probe_active is True, "决策后应处于探测中"
    return decided


def _feed(am: AdaptiveWorkerManager, wait: float, task_time: float, count: int) -> None:
    """按真实采样接口喂入 count 组（等待, 任务耗时）样本"""
    for _ in range(count):
        am.record_gil_wait(wait)
        am.record_probe_task_time(task_time)


def _bind(am: AdaptiveWorkerManager) -> None:
    """走到"已判定 GIL 饱和"的状态"""
    _record_history(am, 100e-6)
    assert _start_probe(am) is True
    _feed(am, wait=40e-6, task_time=100e-6, count=20)  # 比值 0.40
    assert am.should_scale_up(2, BACKLOG) is False
    assert am.gil_bound is True


class TestScaleUpDecision:
    """决策表：should_scale_up 仍返回 bool，调用方据 probe_active 决定加一个还是成批"""

    def test_no_history_bursts_without_probing(self):
        """无任务历史：负载类型未知，沿用直接扩容，不让长任务的首个突发被探测拖延"""
        am = _adaptive()

        assert am.should_scale_up(1, BACKLOG) is True
        assert am.probe_active is False
        # 成批状态在本轮积压内持续
        assert am.should_scale_up(5, BACKLOG) is True

    def test_long_tasks_take_fast_path(self):
        """近期任务够长：纯 Python 扩容中性、I/O 受益，不探测直接扩容"""
        am = _adaptive()
        _record_history(am, 5e-3)

        assert am.should_scale_up(1, BACKLOG) is True
        assert am.probe_active is False
        assert am.should_scale_up(5, BACKLOG) is True

    def test_fast_path_uses_median_not_mean(self):
        """混合历史：少数长任务把均值抬到快路径阈值以上，中位数仍是微任务 → 走探测"""
        am = _adaptive()
        _record_history(am, 2e-6, count=60)
        _record_history(am, 5e-3, count=40)

        assert am.get_avg_task_time() >= am.FAST_PATH_TASK_TIME
        assert _start_probe(am) is True

    def test_short_tasks_at_min_adds_exactly_one_probe_worker(self):
        """短任务积压、池在 min：决策为 True，但进入探测（调用方据此只加 1 个）"""
        am = _adaptive()
        _record_history(am, 100e-6)

        assert _start_probe(am, current=1) is True

    def test_short_tasks_above_min_only_measures(self):
        """开始探测时池里已有多余 worker：只测不加"""
        am = _adaptive()
        _record_history(am, 100e-6)

        assert _start_probe(am, current=3) is False

    def test_probe_waits_for_min_samples(self):
        """样本不足：不下结论，等下一次检查"""
        am = _adaptive()
        _record_history(am, 100e-6)
        _start_probe(am)
        _feed(am, wait=40e-6, task_time=100e-6, count=am.PROBE_MIN_SAMPLES - 1)

        assert am.should_scale_up(2, BACKLOG) is False
        assert am.probe_active is True
        assert am.gil_bound is False

    @pytest.mark.parametrize("wait", [9e-6, 40e-6])
    def test_probe_at_or_above_threshold_binds(self, wait: float):
        """等待达到任务耗时的争用阈值 → 判定 GIL 饱和：不扩容，并请求缩回"""
        am = _adaptive()
        _record_history(am, 100e-6)
        _start_probe(am)
        _feed(am, wait=wait, task_time=100e-6, count=20)

        assert am.should_scale_up(2, BACKLOG) is False
        assert am.probe_active is False
        assert am.gil_bound is True
        assert am.take_shrink_request() is True
        assert am.take_shrink_request() is False, "收缩请求只消费一次"

    @pytest.mark.parametrize("wait", [6e-6, 2e-6])
    def test_probe_below_threshold_allows_burst(self, wait: float):
        """等待远小于任务耗时（如 I/O 任务）→ 无争用：照常成批扩容"""
        am = _adaptive()
        _record_history(am, 100e-6)
        _start_probe(am)
        _feed(am, wait=wait, task_time=100e-6, count=210)  # 覆盖 21ms，够判无争用

        assert am.should_scale_up(2, BACKLOG) is True
        assert am.probe_active is False
        assert am.gil_bound is False
        assert am.take_shrink_request() is False
        # 无争用的判定在本轮积压内持续
        assert am.should_scale_up(6, BACKLOG) is True

    def test_clean_verdict_needs_enough_coverage(self):
        """判"无争用"要够证据：样本覆盖的时间太短时继续采样，不下结论

        积压刚冒头就触发探测、几百微秒后队列又回落到高水位以下时，窗口里
        只有开头几十个样本。争用在部分运行时上要过几毫秒才显现，凭这点
        样本判"无争用"会放行成批扩容。判饱和不需要这么多证据——那个方向
        的判错只是不扩容。
        """
        am = _adaptive()
        _record_history(am, 3e-6)
        _start_probe(am)
        _feed(am, wait=0.1e-6, task_time=3e-6, count=39)  # 微任务：39 个样本只覆盖约 0.1ms

        assert am.should_scale_up(2, BACKLOG) is False
        assert am.probe_active is True, "证据不足：应继续采样"
        assert am.gil_bound is False

        _feed(am, wait=0.1e-6, task_time=3e-6, count=7000)  # 覆盖超过 20ms

        assert am.should_scale_up(2, BACKLOG) is True
        assert am.probe_active is False

    def test_stall_inflated_tasks_do_not_satisfy_coverage(self):
        """个别任务被系统卡顿拖得很长：总耗时够了也不算覆盖够长（按中位数计）"""
        am = _adaptive()
        _record_history(am, 3e-6)
        _start_probe(am)
        _feed(am, wait=0.1e-6, task_time=20e-3, count=2)
        _feed(am, wait=0.1e-6, task_time=3e-6, count=28)

        assert am.should_scale_up(2, BACKLOG) is False
        assert am.probe_active is True, "覆盖时长不足：应继续采样"

    def test_contended_verdict_does_not_need_full_coverage(self):
        """测到争用即可结算：样本少也判饱和（不扩容是安全的方向）"""
        am = _adaptive()
        _record_history(am, 3e-6)
        _start_probe(am)
        _feed(am, wait=40e-6, task_time=100e-6, count=20)  # 比值 0.40，但只覆盖 2ms

        assert am.should_scale_up(2, BACKLOG) is False
        assert am.probe_active is False
        assert am.gil_bound is True

    def test_bound_blocks_backlog_scaling(self):
        """饱和后不再因积压扩容，即便线程数已缩回 min"""
        am = _adaptive()
        _bind(am)

        assert am.should_scale_up(2, BACKLOG) is False
        assert am.should_scale_up(1, BACKLOG) is False

    def test_cpu_path_with_short_tasks_probes_instead_of_batching(self):
        """轻度积压的 CPU 路径遇到短任务：先只加 1 个探测 worker

        不经探测就成批加线程，正是 GIL 受限的微任务把池子撑大的入口：
        等积压深到可以判定时，池里已有多余 worker，为时已晚。
        """
        am = _adaptive(use_cpu_monitoring=True)
        _record_history(am, 100e-6)

        assert am.should_scale_up(1, 50, cpu_usage=0.1) is True
        assert am.probe_active is True

    def test_cpu_path_with_long_tasks_bursts(self):
        """轻度积压的 CPU 路径遇到长任务：不必探测，照常成批扩容"""
        am = _adaptive(use_cpu_monitoring=True)
        _record_history(am, 5e-3)

        assert am.should_scale_up(1, 50, cpu_usage=0.1) is True
        assert am.probe_active is False

    def test_cpu_path_respects_bound(self):
        """机器 CPU 空闲且队列多于线程数：旧逻辑会扩容，饱和后同样受约束"""
        am = _adaptive(use_cpu_monitoring=True)
        _bind(am)

        assert am.should_scale_up(2, 50, cpu_usage=0.1) is False

    @pytest.mark.parametrize("queue_size", [50, LOW])
    def test_probe_with_enough_samples_settles_regardless_of_backlog(self, queue_size: int):
        """已攒够样本的探测直接结算：测量是在队列很深时取的

        队列在满与空之间快速震荡时（提交方被 worker 饿住），一次波谷读数
        ——哪怕已低于低水位——不该丢掉有效的测量。
        """
        am = _adaptive()
        _record_history(am, 100e-6)
        _start_probe(am)
        _feed(am, wait=40e-6, task_time=100e-6, count=20)

        assert am.should_scale_up(2, queue_size) is False
        assert am.probe_active is False
        assert am.gil_bound is True

    def test_probe_dropped_when_backlog_recedes_before_enough_samples(self):
        """积压在攒够样本前已消退：等到窗口上限后放弃，不扩容"""
        am = _adaptive()
        _record_history(am, 100e-6)
        _start_probe(am)
        _feed(am, wait=40e-6, task_time=100e-6, count=3)

        assert am.should_scale_up(2, 50) is False  # 窗口未到期：继续等
        assert am.probe_active is True

        am._probe_started -= am.PROBE_MAX_DURATION + 0.01
        assert am.should_scale_up(2, 50) is False
        assert am.probe_active is False
        assert am.gil_bound is False
        assert am.take_shrink_request() is True, "为测量加的 worker 不该留下来"
        # 本轮已结束：下一次突发重新决策
        assert _start_probe(am, current=2) is False

    def test_reset_while_probing_requests_shrink(self):
        """探测没等到判定就随积压消退结束：请求缩回，探测 worker 不滞留"""
        am = _adaptive()
        _record_history(am, 100e-6)
        _start_probe(am)

        assert am.should_scale_up(1, LOW) is False

        assert am.probe_active is False
        assert am.take_shrink_request() is True

    def test_bound_resets_when_backlog_clears(self):
        """积压回落到低水位：本轮结束，状态清零；下一次突发重新探测，不沿用饱和判定"""
        am = _adaptive()
        _bind(am)

        assert am.should_scale_up(1, LOW) is False
        assert am.gil_bound is False
        assert _start_probe(am, current=1) is True

    def test_bound_reprobes_after_interval(self):
        """饱和判定持续一段时间后重探：负载从纯 Python 切到 I/O 时能恢复扩容"""
        am = _adaptive()
        _bind(am)
        am._gil_bound_since -= am.GIL_BOUND_REPROBE_INTERVAL + 0.1  # 积压已持续超过重探间隔

        assert am.should_scale_up(1, BACKLOG) is True  # 重新探测：在 min 时加一个
        assert am.probe_active is True
        # 重探必须先于饱和标志求值，否则会被自己的饱和标志挡住、永远得不到评估
        _feed(am, wait=2e-6, task_time=300e-6, count=100)  # 覆盖 30ms，判无争用
        assert am.should_scale_up(2, BACKLOG) is True
        assert am.gil_bound is False

    def test_new_episode_resets_state(self):
        """距上一次被触发的检查超过一轮积压的间隔：上一轮的探测/饱和/成批状态清零"""
        am = _adaptive()
        _bind(am)
        am._last_scale_check -= am.EPISODE_GAP + 0.1

        assert am.should_scale_up(1, BACKLOG) is True
        assert am.probe_active is True
        assert am.gil_bound is False

    def test_long_tasks_scale_at_deadline_without_enough_samples(self):
        """到期凑不够样本，但两个 worker 大部分时间都在执行任务（任务很长、完成得
        少）：沿用直接扩容（历史陈旧的情形）"""
        am = _adaptive()
        _record_history(am, 100e-6)
        _start_probe(am)
        _feed(am, wait=1e-6, task_time=10e-3, count=10)  # 60ms 的窗口里两个 worker 共忙 100ms
        am._probe_started -= am.PROBE_MAX_DURATION + 0.01

        assert am.should_scale_up(2, BACKLOG) is True
        assert am.probe_active is False
        assert am.gil_bound is False

    def test_stall_inflated_samples_do_not_pass_as_long_tasks(self):
        """系统卡顿把个别任务拖得很长：不能据此认定任务很长而放行成批扩容"""
        am = _adaptive()
        _record_history(am, 3e-6)
        _start_probe(am)
        _feed(am, wait=1e-6, task_time=20e-3, count=2)  # 卡顿期间在执行的 2 个任务
        _feed(am, wait=0.1e-6, task_time=3e-6, count=3)
        am._probe_started -= am.PROBE_MAX_DURATION + 0.01

        assert am.should_scale_up(2, BACKLOG) is False  # 积压仍深：续测一个窗口
        assert am.probe_active is True

        am._probe_started -= am.PROBE_MAX_DURATION + 0.01
        assert am.should_scale_up(2, BACKLOG) is False
        assert am.probe_active is False
        assert am.gil_bound is False
        assert am.take_shrink_request() is True

    def test_deep_backlog_extends_window_once_then_drops(self):
        """到期一个样本都没有、积压仍深：先续测一个窗口（积压刚冒头就回落时上一次
        窗口采不到有代表性的样本）；续测后仍没有样本，不扩容并缩回——下一次被
        触发的检查重新探测，任务真的很长时那时已有样本"""
        am = _adaptive()
        _record_history(am, 100e-6)
        _start_probe(am)

        am._probe_started -= am.PROBE_MAX_DURATION + 0.01
        assert am.should_scale_up(2, BACKLOG) is False
        assert am.probe_active is True, "积压仍深：应续测一个窗口"

        am._probe_started -= am.PROBE_MAX_DURATION + 0.01  # 续测的窗口也到期了
        assert am.should_scale_up(2, BACKLOG) is False
        assert am.probe_active is False
        assert am.gil_bound is False
        assert am.take_shrink_request() is True, "为测量加的 worker 不该留下来"

    def test_extended_window_catches_contention(self):
        """续测的窗口里测到争用：判饱和，不扩容"""
        am = _adaptive()
        _record_history(am, 3e-6)
        _start_probe(am)

        am._probe_started -= am.PROBE_MAX_DURATION + 0.01
        assert am.should_scale_up(2, BACKLOG) is False
        assert am.probe_active is True

        _feed(am, wait=40e-6, task_time=100e-6, count=20)  # 续测窗口的样本：比值 0.40
        assert am.should_scale_up(2, BACKLOG) is False
        assert am.gil_bound is True
        assert am.take_shrink_request() is True

    def test_few_short_samples_at_deadline_do_not_burst(self):
        """到期只有很少的短任务样本、积压已消退：无从判定，不扩容并缩回"""
        am = _adaptive()
        _record_history(am, 3e-6)
        _start_probe(am)
        _feed(am, wait=0.1e-6, task_time=3e-6, count=10)
        am._probe_started -= am.PROBE_MAX_DURATION + 0.01

        assert am.should_scale_up(2, 50) is False
        assert am.probe_active is False
        assert am.gil_bound is False
        assert am.take_shrink_request() is True, "为测量加的 worker 不该留下来"

    def test_short_samples_below_coverage_at_deadline_do_not_burst(self):
        """样本数够了但覆盖时长不足（只有开头一小段深积压的样本）、积压已消退：
        同样不扩容"""
        am = _adaptive()
        _record_history(am, 3e-6)
        _start_probe(am)
        _feed(am, wait=0.1e-6, task_time=3e-6, count=39)
        am._probe_started -= am.PROBE_MAX_DURATION + 0.01

        assert am.should_scale_up(2, 50) is False
        assert am.probe_active is False
        assert am.gil_bound is False
        assert am.take_shrink_request() is True

    def test_window_restarts_with_fresh_samples(self):
        """续测时清空上一窗口的样本：只凭续测窗口的样本下结论"""
        am = _adaptive()
        _record_history(am, 3e-6)
        _start_probe(am)
        _feed(am, wait=0.1e-6, task_time=3e-6, count=39)

        am._probe_started -= am.PROBE_MAX_DURATION + 0.01
        assert am.should_scale_up(2, BACKLOG) is False  # 积压仍深：续测
        assert am._probe_task_times == []
        assert am._probe_waits == []

    def test_extended_window_resumes_sampling(self):
        """续测的窗口重新开始采样：检查迟到时 worker 侧已按到期自行停采，
        续测若不恢复采样标志，这个窗口一个样本也采不到"""
        am = _adaptive()
        _record_history(am, 3e-6)
        _start_probe(am)
        am._probe_started -= am.PROBE_MAX_DURATION + 0.01  # 到期了，检查还没来
        am.record_gil_wait(1e-6)  # 到期后的深积压取任务：worker 侧自行停采
        assert am.probe_active is False

        assert am.should_scale_up(2, BACKLOG) is False  # 检查来了：积压仍深，续测

        assert am._state == "probing"
        assert am.probe_active is True, "续测的窗口应重新开始采样"
        _feed(am, wait=40e-6, task_time=100e-6, count=20)  # 续测窗口的样本：比值 0.40
        assert am.should_scale_up(2, BACKLOG) is False
        assert am.gil_bound is True, "续测窗口里测到的争用应被采到并判饱和"

    def test_burst_decision_cancels_inherited_shrink_request(self):
        """没等到判定的探测隔了一轮之后遇到长任务突发：成批扩容的决定使上一轮
        探测留下的收缩请求作废——池子在扩，那个探测 worker 留下就是普通的 worker"""
        am = _adaptive()
        _record_history(am, 2e-6, count=30)
        _start_probe(am)  # 这一轮探测没等到判定
        am._last_scale_check -= am.EPISODE_GAP + 0.1  # 隔了一轮
        _record_history(am, 5e-3, count=100)  # 新一轮是长任务

        assert am.should_scale_up(2, BACKLOG) is True  # 清零后直接成批扩容

        assert am.take_shrink_request() is False, "成批扩容使上一轮探测留下的收缩请求作废"

    def test_sampling_stops_at_probe_deadline(self):
        """积压在评估前回落、检查不再续排时，采样必须自行到期停止"""
        am = _adaptive()
        _record_history(am, 100e-6)
        _start_probe(am)
        am._probe_started -= am.PROBE_MAX_DURATION + 0.01

        am.record_gil_wait(1e-6)

        assert am.probe_active is False
        assert am._probe_waits == []

    def test_dispersion_binds_when_wait_lands_inside_tasks(self):
        """等待落在任务体内（一部分任务被另一个 worker 的时间片拖长）：
        等待比看不到争用，离散度看得到"""
        am = _adaptive()
        _record_history(am, 100e-6)
        _start_probe(am)
        _feed(am, wait=1e-6, task_time=100e-6, count=70)
        _feed(am, wait=1e-6, task_time=600e-6, count=30)

        assert am.should_scale_up(2, BACKLOG) is False
        assert am.gil_bound is True
        assert am.take_shrink_request() is True
        assert am.last_probe["wait_ratio"] < am.CONTENTION_RATIO
        assert am.last_probe["dispersion"] >= am.DISPERSION_RATIO

    def test_dispersed_task_durations_alone_do_not_bind(self):
        """长短混合的负载：任务耗时本来就分散，探测前后的离散度一样 → 不算争用"""
        am = _adaptive()
        _record_history(am, 100e-6, count=70)
        _record_history(am, 600e-6, count=30)
        _start_probe(am)
        _feed(am, wait=1e-6, task_time=100e-6, count=150)
        _feed(am, wait=1e-6, task_time=600e-6, count=60)  # 210 × 中位数 100µs：覆盖 21ms

        assert am.should_scale_up(2, BACKLOG) is True
        assert am.gil_bound is False
        assert am.last_probe["dispersion"] >= am.DISPERSION_RATIO

    def test_dispersion_baseline_is_taken_while_pool_at_min(self):
        """对照读数取自池在 min 的时候

        池里已有多余 worker、历史已被争用污染之后才开始探测的，也能判出争用。
        """
        am = _adaptive()
        _record_history(am, 100e-6)
        assert am.should_scale_up(1, 0) is False  # 池在 min 的一次检查：记下对照读数
        # 之后池被别的路径加到 3 个 worker，历史被争用拖长、分散
        _record_history(am, 600e-6, count=30)

        assert _start_probe(am, current=3) is False  # 只测不加
        _feed(am, wait=1e-6, task_time=100e-6, count=70)
        _feed(am, wait=1e-6, task_time=600e-6, count=30)

        assert am.should_scale_up(2, BACKLOG) is False
        assert am.gil_bound is True

    def test_dispersion_needs_baseline(self):
        """探测前的历史不足 PROBE_MIN_SAMPLES 个：没有基线，离散度信号不参与判定"""
        am = _adaptive()
        _record_history(am, 100e-6, count=am.PROBE_MIN_SAMPLES - 1)
        _start_probe(am)
        _feed(am, wait=1e-6, task_time=100e-6, count=150)
        _feed(am, wait=1e-6, task_time=600e-6, count=60)  # 210 × 中位数 100µs：覆盖 21ms

        assert am.should_scale_up(2, BACKLOG) is True
        assert am.gil_bound is False

    def test_zero_task_time_never_binds(self):
        """任务耗时全部记成 0（计时分辨率不足）：等待比无从计算，不判饱和"""
        am = _adaptive()
        _record_history(am, 0.0)
        _start_probe(am)
        _feed(am, wait=5e-6, task_time=0.0, count=20)

        assert am.should_scale_up(2, BACKLOG) is False
        assert am.gil_bound is False
        assert am.last_probe["wait_ratio"] is None

    def test_max_workers_cap_unchanged(self):
        am = _adaptive()
        _record_history(am, 100e-6)

        assert am.should_scale_up(am.max_workers, BACKLOG) is False
        assert am.probe_active is False


# ---- WorkerManager：真实线程 ----


def _run(item: Tuple[Callable[..., Any], Tuple[Any, ...]]) -> None:
    """标准库队列的测试执行器：队列元素为 (func, args)"""
    func, args = item
    func(*args)


def _execute(task: TaskTuple) -> None:
    """生产通道的测试执行器：按生产约定拆 (task_id, func, args, kwargs)"""
    _task_id, func, args, kwargs = task
    func(*args, **kwargs)


def _tiny(i: int) -> int:
    return i + 1


def _io_200us(i: int) -> int:
    time.sleep(200e-6)
    return i


def _worker_manager(min_workers: int = 1, max_workers: int = 8) -> WorkerManager:
    running_event = threading.Event()
    running_event.set()
    return WorkerManager(
        logger=Mock(),
        task_queue=queue.Queue(),
        worker_threads=[],
        threads_lock=threading.Lock(),
        running_event=running_event,
        min_workers=min_workers,
        max_workers=max_workers,
        idle_timeout=60,
        task_timeout=None,
        execute_task_func=_run,
        use_cpu_monitoring=False,
    )


def _channel_manager(min_workers: int = 1, max_workers: int = 8) -> WorkerManager:
    """使用生产通道（Rust 优先队列适配器）的 worker 管理器"""
    running_event = threading.Event()
    running_event.set()
    return WorkerManager(
        logger=Mock(),
        task_queue=TaskChannel(maxsize=1000),
        worker_threads=[],
        threads_lock=threading.Lock(),
        running_event=running_event,
        min_workers=min_workers,
        max_workers=max_workers,
        idle_timeout=60,
        task_timeout=None,
        execute_task_func=_execute,
        use_cpu_monitoring=False,
    )


_task_ids = iter(range(1_000_000))


class _Live:
    """启动初始 worker，并在退出时关停线程池"""

    def __init__(self, manager: WorkerManager) -> None:
        self._manager = manager

    def __enter__(self) -> WorkerManager:
        self._manager.start_initial_workers()
        return self._manager

    def __exit__(self, *exc_info: Any) -> None:
        self._manager._running_event.clear()
        self._manager.send_shutdown_signals()
        self._manager.wait_for_threads_exit(5)


def _enqueue(manager: WorkerManager, count: int, task: Callable[[int], Any]) -> None:
    """入队 count 个任务（两种通道都保持在上限 1000 之内）"""
    for i in range(count):
        _put(manager, task, i, block=False)


def _put(manager: WorkerManager, task: Callable[[int], Any], arg: int, block: bool) -> None:
    task_queue = manager.task_queue
    if isinstance(task_queue, TaskChannel):
        # 任务 id 必须唯一：底层按集合计数，重复 id 会让 qsize 少计
        task_queue.put_task((f"test-{next(_task_ids)}", task, (arg,), {}), block=block)
    else:
        task_queue.put((task, (arg,)), block=block)


class _BacklogKeeper:
    """后台持续提交任务（队列满时阻塞），让积压在探测窗口内保持很深

    与微任务吞吐场景一致：提交方被满队列挡住，积压不会在评估前排空。
    """

    def __init__(self, manager: WorkerManager, limit: int = 200_000) -> None:
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._submit, args=(manager, limit), daemon=True)
        self._thread.start()

    def _submit(self, manager: WorkerManager, limit: int) -> None:
        for i in range(limit):
            if self._stop.is_set():
                return
            _put(manager, _tiny, i, block=True)

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(10)


def _wait_until(predicate: Callable[[], bool], timeout: float, message: str) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    pytest.fail(message)


def _block_workers(manager: WorkerManager) -> threading.Event:
    """用闸门任务占住 worker，返回放行事件；返回时 worker 已阻塞在闸门上"""
    release = threading.Event()
    started = threading.Event()

    def gate(_arg: int) -> None:
        started.set()
        release.wait()

    _put(manager, gate, 0, block=False)
    assert started.wait(5), "worker 未在 5s 内进入闸门"
    return release


def _history_reaches(am: AdaptiveWorkerManager, count: int) -> None:
    _wait_until(lambda: len(am._task_times) >= count, 5, "预热任务未完成")


def _drained(manager: WorkerManager, timeout: float = 10.0) -> None:
    task_queue = manager.task_queue
    if isinstance(task_queue, TaskChannel):
        _wait_until(lambda: task_queue.qsize() == 0, timeout, "任务未在期限内全部了结")
    else:
        _wait_until(
            lambda: task_queue.unfinished_tasks == 0,
            timeout,
            "任务未在期限内全部了结",
        )


def _settle_checks_skip_episode_reset(am: AdaptiveWorkerManager) -> None:
    """探测已开之后调用：随后的结算检查不按轮间隔另起一轮

    轮间隔之外的检查会被当成新一轮积压，未结算的探测连同已采到的样本
    一并清零。测试主线程可能来迟（CI runner 卡顿可达秒级），而探测开启
    之后的检查只用来结算；"隔了一轮"的判定在开探测之前已经断言过
    """
    am.EPISODE_GAP = 30.0  # 远大于各测试的结算期限（2 秒）


def _contention_report(am: AdaptiveWorkerManager) -> str:
    reads = {
        key: (round(value, 3) if value is not None else None)
        for key, value in am.last_probe.items()
    }
    waits = am._probe_waits
    tasks = am._probe_task_times
    mean_wait = sum(waits) / len(waits) if waits else 0.0
    mean_task = sum(tasks) / len(tasks) if tasks else 0.0
    ratio = mean_wait / mean_task if mean_task else float("inf")
    return (
        f"signals={reads} samples={len(waits)} "
        f"mean_wait={mean_wait * 1e6:.1f}us mean_task={mean_task * 1e6:.1f}us ratio={ratio:.3f}"
    )


class TestScaleCheck:
    """scale_up_workers_if_needed：探测只加一个并要求快速复查"""

    def test_probe_adds_one_worker_and_asks_for_fast_recheck(self):
        with _Live(_worker_manager()) as manager:
            am = manager._adaptive_manager
            _record_history(am, 2e-6, count=30)
            manager.task_queue.qsize = Mock(return_value=BACKLOG)

            recheck = manager.scale_up_workers_if_needed()

            assert recheck == pytest.approx(AdaptiveWorkerManager.PROBE_RECHECK_INTERVAL)
            assert len(manager.worker_threads) == 2, "短任务积压：先只加 1 个探测 worker"

            _feed(am, wait=40e-6, task_time=100e-6, count=20)

            assert manager.scale_up_workers_if_needed() is None
            assert len(manager.worker_threads) <= 2, "判定饱和后不成批扩容"

    def test_burst_returns_no_recheck(self):
        with _Live(_worker_manager()) as manager:
            _record_history(manager._adaptive_manager, 5e-3, count=30)
            manager.task_queue.qsize = Mock(return_value=BACKLOG)

            assert manager.scale_up_workers_if_needed() is None
            assert len(manager.worker_threads) == 1 + WorkerManager.SCALE_UP_BATCH_LIMIT


class TestShrink:
    def test_shrink_spares_min_workers(self):
        """收缩到 min：多出的 worker 完成任务后退出，最初的 min worker 全部留下"""
        with _Live(_worker_manager(min_workers=2, max_workers=6)) as manager:
            with manager.threads_lock:
                for _ in range(3):
                    manager._create_and_start_worker()
            first_two = list(manager.worker_threads[:2])
            assert len(manager.worker_threads) == 5

            _enqueue(manager, 200, _tiny)
            manager.request_shrink_to(2)

            _wait_until(lambda: len(manager.worker_threads) == 2, 5, "收缩请求后线程数应回到目标")
            _drained(manager)
            assert all(thread.is_alive() for thread in first_two)
            assert manager.worker_threads == first_two

    def test_idle_probe_worker_leaves_promptly_after_shrink_request(self):
        """空闲（阻塞在取任务上）的探测 worker 在收缩请求后及时退出

        探测 worker 是为测量临时加的；普通 worker 的取任务超时是 1s，
        照那个节奏它每次探测结束后都要多留将近一秒，微任务吞吐实测
        因此掉约两成。
        """
        with _Live(_worker_manager()) as manager:
            with manager.threads_lock:
                manager._create_and_start_worker(idle_poll=True)
            assert len(manager.worker_threads) == 2
            time.sleep(0.01)  # 让它先阻塞到取任务上

            requested_at = time.monotonic()
            manager.request_shrink_to(1)

            _wait_until(
                lambda: len(manager.worker_threads) == 1,
                0.5,
                "空闲的探测 worker 未在收缩请求后及时退出",
            )
            assert time.monotonic() - requested_at < 0.5

    def test_idle_worker_leaves_after_shrink_request(self):
        """普通的多余 worker 空闲时也会在收缩请求后退出（至多一个取任务超时）"""
        with _Live(_worker_manager()) as manager:
            with manager.threads_lock:
                manager._create_and_start_worker()
            assert len(manager.worker_threads) == 2

            manager.request_shrink_to(1)

            _wait_until(
                lambda: len(manager.worker_threads) == 1, 5, "空闲的多余 worker 未在收缩请求后退出"
            )

    def test_scale_up_cancels_pending_shrink(self):
        """饱和后重探判定无争用而扩容：尚未生效的收缩请求作废，新 worker 不会做完一个任务就退出"""
        with _Live(_worker_manager()) as manager:
            release = _block_workers(manager)
            manager.request_shrink_to(1)  # 被闸门占住的 worker 还没走到退出检查
            _record_history(manager._adaptive_manager, 5e-3, count=30)
            manager.task_queue.qsize = Mock(return_value=BACKLOG)

            manager.scale_up_workers_if_needed()
            del manager.task_queue.qsize
            release.set()
            _enqueue(manager, 200, _tiny)
            _drained(manager)

            assert len(manager.worker_threads) == 1 + WorkerManager.SCALE_UP_BATCH_LIMIT

    @pytest.mark.parametrize("leftover_alive", [True, False])
    def test_new_probe_keeps_a_partner_despite_inherited_shrink(self, leftover_alive: bool) -> None:
        """上一轮的探测没等到判定、隔了一轮之后开新一轮：探测 worker 不被上一轮的收缩请求收走

        轮间隔的清零会给没等到判定的探测记一个收缩请求。同一次检查若随即开
        新的探测（上一轮的探测 worker 还在时只测不加；已经退去时再加一个），
        照常缩回 min 会让新探测只剩一个 worker 可测——样本全来自独占运行的
        worker，纯 Python 短任务会被读成"无争用"。探测期间收缩目标不低于
        min + 1，探测了结时再缩回。
        """
        with _Live(_worker_manager()) as manager:
            am = manager._adaptive_manager
            _record_history(am, 2e-6, count=30)
            manager.task_queue.qsize = Mock(return_value=BACKLOG)

            manager.scale_up_workers_if_needed()  # 第一轮：开探测，加 1 个探测 worker
            assert len(manager.worker_threads) == 2
            time.sleep(0.08)  # 窗口到期也没有复查：这一轮探测没有等到判定
            if not leftover_alive:
                manager.request_shrink_to(1)
                _wait_until(lambda: len(manager.worker_threads) == 1, 5, "探测 worker 应已退出")
            am._last_scale_check -= AdaptiveWorkerManager.EPISODE_GAP + 0.1  # 隔了一轮

            manager.scale_up_workers_if_needed()  # 清零上一轮（记下收缩请求）后随即开新的探测

            assert am.probe_active and len(manager.worker_threads) == 2
            time.sleep(0.2)  # 探测 worker 的短轮询 50ms 一轮，足够它发现收缩目标并退出
            assert len(manager.worker_threads) == 2, "探测进行中，探测 worker 被收缩请求收走"

            am._probe_started -= 2 * AdaptiveWorkerManager.PROBE_MAX_DURATION  # 窗口到期
            manager.task_queue.qsize = Mock(return_value=50)  # 积压回落到高水位以下
            assert manager.scale_up_workers_if_needed() is None  # 到期证据不足：不扩容
            assert am._state == "idle"
            _wait_until(lambda: len(manager.worker_threads) == 1, 5, "探测了结后探测 worker 应缩回")

    def test_burst_workers_survive_inherited_shrink_request(self):
        """没等到判定的探测隔了一轮之后遇到长任务突发：成批扩容的新 worker 留下"""
        with _Live(_worker_manager()) as manager:
            am = manager._adaptive_manager
            _record_history(am, 2e-6, count=30)
            manager.task_queue.qsize = Mock(return_value=BACKLOG)
            manager.scale_up_workers_if_needed()  # 开探测，加 1 个探测 worker
            assert len(manager.worker_threads) == 2
            time.sleep(0.08)  # 窗口到期也没有复查
            am._last_scale_check -= AdaptiveWorkerManager.EPISODE_GAP + 0.1  # 隔了一轮
            _record_history(am, 5e-3, count=100)  # 新一轮是长任务

            assert manager.scale_up_workers_if_needed() is None

            expected = 2 + WorkerManager.SCALE_UP_BATCH_LIMIT
            assert len(manager.worker_threads) == expected
            del manager.task_queue.qsize
            _enqueue(manager, 200, _tiny)
            _drained(manager)
            time.sleep(0.1)  # 普通 worker 的取任务超时是 1s；探测 worker 的短轮询 50ms
            assert (
                len(manager.worker_threads) == expected
            ), "成批扩容的新 worker 被上一轮的收缩请求收走"


class TestGilAwareScalingIntegration:
    """生产通道上的端到端行为：真实 worker 循环采样 → 真实判定 → 真实缩回"""

    def test_probe_samples_real_waits_from_worker_loop(self):
        """探测窗口内 worker 循环对取任务计时并留下样本；窗口外不留样本"""
        with _Live(_channel_manager()) as manager:
            am = manager._adaptive_manager

            _enqueue(manager, 50, _tiny)
            _history_reaches(am, 50)
            assert am._probe_waits == [], "未探测时不应采样"

            release = _block_workers(manager)
            _enqueue(manager, 900, _tiny)  # 深于高水位，探测期间样本从这里采集
            manager.scale_up_workers_if_needed()  # 进入探测，池变为 2 个 worker
            release.set()
            _drained(manager)

            waits = am._probe_waits
            assert len(waits) >= am.PROBE_MIN_SAMPLES, f"探测样本不足: {len(waits)}"
            assert len(am._probe_task_times) >= am.PROBE_MIN_SAMPLES
            assert all(wait >= 0 for wait in waits)

    def test_shallow_backlog_leaves_no_probe_samples(self):
        """探测窗口内，队列不深于高水位时既不记等待、也不记任务耗时

        队列浅时两个 worker 抢同一个任务，输家等到的是下一次提交而不是
        GIL；任务也多半独占运行、看不出争用。这样的样本会把判定带偏：
        等待被当成争用（I/O 被误拦），或独占运行的任务把离散度稀释
        （纯 Python 被放行、成批扩容）。
        """
        with _Live(_channel_manager(max_workers=2)) as manager:
            am = manager._adaptive_manager
            with manager.threads_lock:
                manager._create_and_start_worker()  # 两个 worker，队列却始终很浅
            am._start_probe(time.time())

            _enqueue(manager, 50, _tiny)  # 低于高水位
            _drained(manager)

            task_samples = len(am._probe_task_times)
            assert am._probe_waits == [], f"队列浅时不应记等待样本: {am._probe_waits[:5]}"
            assert task_samples == 0, f"队列浅时不应记任务耗时样本: {task_samples}"

    def test_micro_burst_returns_pool_to_min(self):
        """微任务突发：探测后判定 GIL 饱和 → 不因积压扩容，探测 worker 缩回，池回到 min

        走真实的任务执行器：任务耗时的量级由框架开销决定，等待比与离散度
        两个信号哪个起作用取决于平台，判定结果不应取决于此。

        结算检查按"探测还没结算"循环复查，不假设一次检查就够了：worker
        攒够样本要时间，检查来得太早时探测保持进行。
        """
        manager = TaskManager(instance_key="gil_aware_micro_burst")
        release = threading.Event()
        keeper = None
        try:
            manager._scale_check_interval = 3600  # 扩容检查由测试手动触发
            wm = manager.worker_manager
            am = wm._adaptive_manager

            _submit_and_settle(manager, 200, _tiny)  # 微任务历史
            started = _block_with_gate(manager, release)
            assert started.wait(5)
            for i in range(900):  # 闸门期间积压确定深于高水位
                manager.submit_task(_tiny, i)

            wm.scale_up_workers_if_needed()

            assert len(wm.worker_threads) == 2, "短任务积压：先只加 1 个探测 worker"
            _settle_checks_skip_episode_reset(am)

            release.set()
            keeper = _BacklogSubmitter(manager)
            time.sleep(0.01)  # 提交线程让积压保持很深，两个 worker 并发消费
            # 复查到探测结算为止：开闸后两个 worker 要攒够样本才下得了结论，
            # 一次检查可能来得太早——证据没攒够时探测保持进行，按生产节拍
            # 再查即可（与 test_io_burst_still_scales_up 同一写法）
            deadline = time.monotonic() + 2
            while am._state == "probing" and time.monotonic() < deadline:
                wm.scale_up_workers_if_needed()  # 结算探测
                if am._state == "probing":
                    time.sleep(am.PROBE_RECHECK_INTERVAL / 4)
            keeper.stop()

            assert am.probe_active is False
            assert (
                am.gil_bound is True
            ), f"2 个 worker 下微任务应测得 GIL 争用: {_contention_report(am)}"
            assert len(wm.worker_threads) <= 2, "判定饱和后不应成批扩容"

            _wait_until(lambda: manager.task_queue.qsize() == 0, 10, "任务未在期限内全部消费")
            _wait_until(
                lambda: len(wm.worker_threads) == 1,
                5,
                f"探测 worker 应在收缩请求后退出，池回到 min；当前 {len(wm.worker_threads)}",
            )
        finally:
            release.set()
            if keeper is not None:
                keeper.stop()
            manager.shutdown()

    def test_io_burst_still_scales_up(self):
        """I/O 突发：探测测不到争用 → 照常成批扩容（扩容收益必须保住）"""
        manager = TaskManager(instance_key="gil_aware_io_burst")
        release = threading.Event()
        try:
            manager._scale_check_interval = 3600
            wm = manager.worker_manager
            am = wm._adaptive_manager

            _submit_and_settle(manager, 30, _io_200us)  # I/O 历史：中位耗时在快路径阈值以下
            started = _block_with_gate(manager, release)
            assert started.wait(5)
            for i in range(900):
                manager.submit_task(_io_200us, i)
            wm.scale_up_workers_if_needed()

            release.set()
            # 与生产同一节拍复查，直到探测结算：判无争用要等样本覆盖够长
            # 的时间。两个 worker 各睡各的，900 个任务要 ~130ms 才消费完，
            # 窗口内一直深于高水位
            deadline = time.monotonic() + 2
            while len(wm.worker_threads) < 5 and time.monotonic() < deadline:
                wm.scale_up_workers_if_needed()
                time.sleep(am.PROBE_RECHECK_INTERVAL / 4)

            workers = len(wm.worker_threads)
            report = _contention_report(am)
            assert am.gil_bound is False, f"I/O 任务不应被判为 GIL 饱和: {report}"
            assert workers >= 5, f"无争用时应成批扩容；当前 {workers}，{report}"

            _wait_until(lambda: manager.task_queue.qsize() == 0, 10, "任务未在期限内全部消费")
        finally:
            release.set()
            manager.shutdown()

    def test_micro_burst_after_abandoned_probe_keeps_probe_partner(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """探测没等到判定（复查没来）、隔了一轮之后来一波微任务突发

        上一轮的探测 worker 还空闲着，新一轮的探测只测不加。轮间隔的清零带着
        一个收缩请求——探测期间它不能把第二个 worker 收走，否则争用测不到。

        断言分两层：开闸后第二个 worker 还在（机制——它若被收走，会在闸门任务
        一返回时就退出）；判定为 GIL 饱和、不成批扩容（结果；微任务在 2 个
        worker 下的争用信号在三个 Python 版本上都稳定）。
        """
        manager = TaskManager(instance_key="gil_aware_abandoned_probe")
        releases = [threading.Event()]
        finished: List[threading.Event] = []
        try:
            manager._scale_check_interval = 3600  # 检查由测试触发：模拟复查链断掉
            wm = manager.worker_manager
            am = wm._adaptive_manager
            samplers: set = set()
            record = am.record_probe_task_time

            def recording(task_time: float) -> None:
                samplers.add(threading.current_thread())
                record(task_time)

            monkeypatch.setattr(am, "record_probe_task_time", recording)

            _submit_and_settle(manager, 200, _tiny)  # 微任务历史
            assert _block_with_gate(manager, releases[0]).wait(5)
            for i in range(900):  # 闸门期间积压确定深于高水位
                manager.submit_task(_tiny, i)
            wm.scale_up_workers_if_needed()  # 开探测：加 1 个探测 worker
            assert len(wm.worker_threads) == 2
            releases[0].set()  # 积压随即被两个 worker 消费完；之后不再有检查
            _wait_until(lambda: manager.task_queue.qsize() == 0, 10, "第一波任务未在期限内消费")

            time.sleep(
                AdaptiveWorkerManager.EPISODE_GAP + 0.1
            )  # 隔了一轮；探测 worker 空闲但未退出
            assert len(wm.worker_threads) == 2, "前提：上一轮的探测 worker 应还在"

            # 第二波：两个 worker 都用闸门挡住，积压才会深
            for _ in range(2):
                release, done = threading.Event(), threading.Event()
                releases.append(release)
                finished.append(done)
                started = threading.Event()

                def gate(
                    started: threading.Event = started,
                    release: threading.Event = release,
                    done: threading.Event = done,
                ) -> None:
                    started.set()
                    release.wait()
                    done.set()

                manager.submit_task(gate)
                assert started.wait(5)
            for i in range(900):
                manager.submit_task(_tiny, i)
            wm.scale_up_workers_if_needed()  # 清零上一轮（记下收缩请求）后随即开新的探测
            assert am.probe_active, "新一轮微任务积压应开探测"
            _settle_checks_skip_episode_reset(am)

            for release in releases[1:]:
                release.set()
            for done in finished:
                assert done.wait(5)
            time.sleep(0.01)
            assert (
                len(wm.worker_threads) == 2
            ), f"探测进行中，第二个 worker 被上一轮的收缩请求收走；当前 {len(wm.worker_threads)}"

            # 结算到探测了结为止，而不是到采样停止为止：采样窗口到期后
            # worker 侧自行停采（probe_active 翻回 False），探测本身仍未
            # 结算，已采到的样本要等下一次检查来评估
            deadline = time.monotonic() + 2
            while am._state == "probing" and time.monotonic() < deadline:
                wm.scale_up_workers_if_needed()
                time.sleep(am.PROBE_RECHECK_INTERVAL / 4)

            assert am.gil_bound is True, (
                f"2 个 worker 下微任务应测得争用（采样线程 {len(samplers)} 个）: "
                f"{_contention_report(am)}"
            )
            assert len(wm.worker_threads) <= 2, f"判饱和后不应成批扩容: {len(wm.worker_threads)}"
            _wait_until(lambda: manager.task_queue.qsize() == 0, 10, "任务未在期限内全部消费")
        finally:
            for release in releases:
                release.set()
            manager.shutdown()


class _BacklogSubmitter:
    """经公开提交接口后台持续提交任务（队列满时阻塞），让积压保持很深"""

    def __init__(self, manager: TaskManager) -> None:
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._submit, args=(manager,), daemon=True)
        self._thread.start()

    def _submit(self, manager: TaskManager) -> None:
        for i in range(200_000):
            if self._stop.is_set():
                return
            manager.submit_task(_tiny, i, block=True)

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(10)


def _block_with_gate(manager: TaskManager, release: threading.Event) -> threading.Event:
    """用闸门任务占住 worker：返回"已进入闸门"事件"""
    started = threading.Event()

    def gate() -> None:
        started.set()
        release.wait()

    manager.submit_task(gate)
    return started


def _submit_and_settle(manager: TaskManager, count: int, task: Callable[[int], Any]) -> None:
    """提交 count 个任务并等到全部消费完（构成任务历史）"""
    for i in range(count):
        manager.submit_task(task, i)
    _wait_until(lambda: manager.task_queue.qsize() == 0, 10, "预热任务未完成")
    am = manager.worker_manager._adaptive_manager
    expected = min(count, am._task_times.maxlen)  # 历史是有上限的 deque
    deadline = time.monotonic() + 5
    while len(am._task_times) < expected and time.monotonic() < deadline:
        time.sleep(0.005)


# ---- TaskManager：检查调度 ----


class _FakeTimer:
    """替代 threading.Timer：不启动线程，只记录间隔与回调"""

    created: List["_FakeTimer"] = []

    def __init__(self, interval: float, function: Callable[[], None]) -> None:
        self.interval = interval
        self.function = function
        _FakeTimer.created.append(self)

    def start(self) -> None:
        pass

    def cancel(self) -> None:
        pass

    def is_alive(self) -> bool:
        return False


class TestScaleCheckScheduling:
    def test_scale_check_rechecks_quickly_while_probing(self, monkeypatch: pytest.MonkeyPatch):
        """探测进行中：下一次检查提前到复查间隔，而不是默认检查间隔"""
        _FakeTimer.created = []
        release = threading.Event()
        started = threading.Event()
        manager = TaskManager(instance_key="gil_aware_scale_check")
        try:
            wm = manager.worker_manager

            def gate() -> None:
                started.set()
                release.wait()

            monkeypatch.setattr(threading, "Timer", _FakeTimer)
            wm.max_workers = 1  # 闸门期间不扩容，积压确定
            manager.submit_task(gate)
            assert started.wait(5)

            for _ in range(30):
                wm.record_task_time(2e-6)  # 微任务历史
            for i in range(300):
                manager.submit_task(lambda i=i: i + 1)  # 积压 300 > 高水位
            wm.max_workers = 8
            wm._adaptive_manager.max_workers = 8

            manager._schedule_scale_check()
            assert len(_FakeTimer.created) == 1
            first = _FakeTimer.created[0]
            assert first.interval == pytest.approx(manager._scale_check_interval)

            first.function()  # 探测：只加 1 个

            assert len(wm.worker_threads) == 2
            follow_up = _FakeTimer.created[-1]
            assert follow_up is not first
            assert follow_up.interval == pytest.approx(AdaptiveWorkerManager.PROBE_RECHECK_INTERVAL)
        finally:
            release.set()
            manager.shutdown()
