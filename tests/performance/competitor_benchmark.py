"""竞品同条件基准 v1

同机、同负载、同度量口径对比 FishAsyncTask 与两个进程内线程池竞品：

- ``concurrent.futures.ThreadPoolExecutor``（标准库基线）
- ``pebble.ThreadPool``（第三方进程内线程池，功能最接近的竞品）

运行方式::

    uv run python tests/performance/competitor_benchmark.py          # 全量
    uv run python tests/performance/competitor_benchmark.py --quick  # 快速档

度量原则（诚实性约束）：

- 三个库使用完全相同的任务函数、任务量与时间戳口径
- 每场景先跑 1 轮 warmup（不记录），再跑 N 轮取中位数
- 排除池构造时间：所有库的计时都从首次 submit 开始（稳态测量）
- 全部结果如实输出，包括 FishAsyncTask 落后的项
- FishAsyncTask 的动态扩缩（1..max(4, cpu*4)）是产品行为，如实报告配置，
  不强行对齐固定 worker 数
"""

import argparse
import platform
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Dict, List

from pebble import ThreadPool

from fish_async_task.task_manager import TaskManager


# ---------- 共享任务函数（三库完全一致） ----------


def tiny_task(i: int) -> int:
    """微任务：最小化执行体，度量框架开销。"""
    return i + 1


def timed_tiny_task(i: int) -> tuple:
    """带任务内结束时间戳的微任务，用于往返延迟。"""
    return (time.time(), i + 1)


def blocking_task(i: int) -> int:
    """阻塞任务：1ms sleep，模拟短 IO。"""
    time.sleep(0.001)
    return i


# ---------- 计时与统计 ----------


def median_of(values: List[float]) -> float:
    return statistics.median(values)


def percentile(sorted_values: List[float], p: float) -> float:
    if not sorted_values:
        return float("nan")
    idx = min(len(sorted_values) - 1, max(0, int(round(p / 100.0 * (len(sorted_values) - 1)))))
    return sorted_values[idx]


# ---------- 三个库的执行后端 ----------
# 统一接口：submit(fn, i) -> 提交；wait_all() -> 等全部完成（阻塞）


class FishBackend:
    """FishAsyncTask 后端：状态轮询确认完成（官方公开 API）。"""

    def __init__(self, workers: int, key: str) -> None:
        self.manager = TaskManager(key)
        self._ids: List[str] = []

    def clear(self) -> None:
        self.manager.clear_task_status()
        self._ids = []

    def submit(self, fn: Callable, i: int) -> None:
        # 队列有界（默认 1000）：满时阻塞等待，背压是产品真实行为，如实测量
        self._ids.append(self.manager.submit_task(fn, i, block=True))

    def wait_all(self, n: int, poll_interval: float = 0.001, timeout: float = 120.0) -> None:
        deadline = time.monotonic() + timeout
        remaining = list(self._ids)
        while remaining:
            remaining = [
                tid
                for tid in remaining
                if (self.manager.get_task_status(tid) or {}).get("status")
                not in ("completed", "failed")
            ]
            if not remaining:
                return
            if time.monotonic() > deadline:
                # 超时必须留下可诊断证据：状态、队列深度、存活 worker 数
                import threading as _th

                print(f"[诊断] FishBackend 超时，{len(remaining)} 个任务未达终态：")
                for tid in remaining[:5]:
                    st = self.manager.get_task_status(tid)
                    print(f"  {tid} -> {dict(st) if st else '状态已被清除'}")
                print(f"  queue.qsize={self.manager.task_queue.qsize()}")
                print(
                    f"  存活 TaskWorker 线程="
                    f"{sum(1 for t in _th.enumerate() if t.name.startswith('TaskWorker'))}"
                )
                raise TimeoutError(f"FishBackend {len(remaining)} tasks未在期限内完成")
            time.sleep(poll_interval)

    def close(self) -> None:
        self.manager.shutdown()


class CFBackend:
    """concurrent.futures 后端。"""

    def __init__(self, workers: int, key: str) -> None:
        self.workers = workers
        self.executor: ThreadPoolExecutor = ThreadPoolExecutor(max_workers=workers)
        self._futures: list = []

    def clear(self) -> None:
        self._futures = []

    def submit(self, fn: Callable, i: int) -> None:
        self._futures.append(self.executor.submit(fn, i))

    def wait_all(self, n: int, poll_interval: float = 0.0, timeout: float = 120.0) -> None:
        for fut in self._futures:
            fut.result(timeout=timeout)

    def close(self) -> None:
        self.executor.shutdown(wait=True)


class PebbleBackend:
    """pebble 后端。"""

    def __init__(self, workers: int, key: str) -> None:
        self.pool = ThreadPool(max_workers=workers)
        self._futures: list = []

    def clear(self) -> None:
        self._futures = []

    def submit(self, fn: Callable, i: int) -> None:
        self._futures.append(self.pool.submit(fn, i))

    def wait_all(self, n: int, poll_interval: float = 0.0, timeout: float = 120.0) -> None:
        for fut in self._futures:
            fut.result(timeout=timeout)

    def close(self) -> None:
        self.pool.close()
        self.pool.join()


BACKENDS: Dict[str, Callable[[int, str], object]] = {
    "FishAsyncTask": FishBackend,
    "ThreadPoolExecutor": CFBackend,
    "pebble.ThreadPool": PebbleBackend,
}


# ---------- 场景 ----------


def run_throughput(backend: object, n_tasks: int) -> float:
    """场景 A：微任务吞吐。返回 tasks/s（稳态，含完成确认）。"""
    backend.clear()
    start = time.perf_counter()
    for i in range(n_tasks):
        backend.submit(tiny_task, i)
    backend.wait_all(n_tasks)
    wall = time.perf_counter() - start
    return n_tasks / wall


def run_latency(backend: object, backend_name: str, n_tasks: int) -> List[float]:
    """场景 B：单任务往返延迟（ms）。

    口径：任务内结束时间戳 − 提交前时间戳（同一时钟域内相减）。
    FishAsyncTask 使用状态字典的 end_time − submit_time（其官方时间戳），
    另两库在任务函数内记录结束时间。任务函数本身完全一致（仅多一个返回戳）。
    """
    backend.clear()
    submits: List[float] = []
    for _ in range(n_tasks):
        submits.append(time.time())
        backend.submit(timed_tiny_task, len(submits) - 1)
    backend.wait_all(n_tasks)

    latencies: List[float] = []
    if backend_name == "FishAsyncTask":
        for tid in backend._ids:
            st = backend.manager.get_task_status(tid) or {}
            end, sub = st.get("end_time"), st.get("submit_time")
            if end is not None and sub is not None:
                latencies.append((end - sub) * 1000.0)
    else:
        for idx, fut in enumerate(backend._futures):
            end, _ = fut.result()
            latencies.append((end - submits[idx]) * 1000.0)
    return sorted(latencies)


def run_blocking_burst(backend: object, n_tasks: int) -> float:
    """场景 C：阻塞任务突发排泄。返回 tasks/s。"""
    backend.clear()
    start = time.perf_counter()
    for i in range(n_tasks):
        backend.submit(blocking_task, i)
    backend.wait_all(n_tasks)
    wall = time.perf_counter() - start
    return n_tasks / wall


SCENARIOS = [
    ("A 微任务吞吐", run_throughput, "tasks/s"),
    ("B 往返延迟", run_latency, "ms"),
    ("C 阻塞突发排泄", run_blocking_burst, "tasks/s"),
]


# ---------- 主流程 ----------


def main() -> int:
    parser = argparse.ArgumentParser(description="竞品同条件基准 v1")
    parser.add_argument("--quick", action="store_true", help="缩小任务量与轮次")
    parser.add_argument("--reps", type=int, default=5, help="每场景重复轮数（默认 5，取中位数）")
    args = parser.parse_args()

    reps = 3 if args.quick else args.reps
    n_throughput = 2_000 if args.quick else 10_000
    n_latency = 500 if args.quick else 2_000
    n_blocking = 1_000 if args.quick else 5_000
    workers = 8

    print("# 竞品同条件基准 v1\n")
    print(f"- 机器: {platform.machine()} / {platform.system()} / {platform.release()}")
    print(f"- Python: {platform.python_version()}")
    print(f"- CPU 逻辑核: {__import__('os').cpu_count()}")
    print(
        f"- FishAsyncTask 配置: min_workers=1, max_workers=max(4, cpu*4)（动态扩缩，产品默认）"
    )
    print(f"- ThreadPoolExecutor / pebble: 固定 workers={workers}")
    print(f"- 每场景: 1 轮 warmup + {reps} 轮取中位数；池构造时间不计入\n")

    results: Dict[str, Dict[str, str]] = {name: {} for name in BACKENDS}

    for scenario_name, runner, unit in SCENARIOS:
        for lib_name, backend_cls in BACKENDS.items():
            backend = backend_cls(workers, f"bench-{scenario_name[:1]}")

            def run_once(n: int):
                """按场景分发一次测量（延迟场景返回样本列表，其余返回速率）。"""
                if "延迟" in scenario_name:
                    return runner(backend, lib_name, n)
                return runner(backend, n)

            print(f"[进度] {scenario_name} / {lib_name}", flush=True)
            try:
                run_once(50)  # warmup，不记录
                vals = [run_once(n_latency if "延迟" in scenario_name
                                 else (n_throughput if "吞吐" in scenario_name else n_blocking))
                        for _ in range(reps)]
            finally:
                backend.close()

            if "延迟" in scenario_name:
                # vals 是每轮的 sorted latency 列表 → 汇总所有轮样本再取分位
                merged = sorted(x for round_vals in vals for x in round_vals)
                p50 = percentile(merged, 50)
                p95 = percentile(merged, 95)
                p99 = percentile(merged, 99)
                results[lib_name][scenario_name] = (
                    f"P50 {p50:.3f} / P95 {p95:.3f} / P99 {p99:.3f} ms"
                )
            else:
                med = median_of(vals)
                results[lib_name][scenario_name] = f"{med:,.0f} {unit}"

    fish_ref = results["FishAsyncTask"]
    print("## 结果\n")
    print("| 场景 | FishAsyncTask | ThreadPoolExecutor | pebble.ThreadPool |")
    print("|------|---------------|--------------------|-------------------|")
    for scenario_name, _, _ in SCENARIOS:
        row = [results[lib][scenario_name] for lib in BACKENDS]
        print(f"| {scenario_name} | " + " | ".join(row) + " |")

    print("\n## 与最快竞品的比值（>1 表示 FishAsyncTask 更快）\n")
    for scenario_name, _, unit in SCENARIOS:
        if "延迟" in scenario_name:
            continue
        fish_val = float(fish_ref[scenario_name].split()[0].replace(",", ""))
        others = []
        for lib in ("ThreadPoolExecutor", "pebble.ThreadPool"):
            v = float(results[lib][scenario_name].split()[0].replace(",", ""))
            others.append((lib, v))
        best_name, best_val = max(others, key=lambda kv: kv[1])
        if fish_val > 0:
            print(f"- {scenario_name}: vs {best_name} = {fish_val / best_val:.2f}x")

    print("\n> 口径说明：吞吐含完成确认（Fish 为官方状态轮询 API，另两库为 future.result）；")
    print("> 延迟为任务内口径（见场景 B 注释）；池构造时间不计入；结果不剔除任何不利数据。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
