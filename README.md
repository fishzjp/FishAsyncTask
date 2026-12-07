# FishAsyncTask

[![CI](https://github.com/fishzjp/FishAsyncTask/actions/workflows/ci.yml/badge.svg)](https://github.com/fishzjp/FishAsyncTask/actions/workflows/ci.yml)
[![Code Quality](https://github.com/fishzjp/FishAsyncTask/actions/workflows/code-quality.yml/badge.svg)](https://github.com/fishzjp/FishAsyncTask/actions/workflows/code-quality.yml)
[![Docs](https://github.com/fishzjp/FishAsyncTask/actions/workflows/docs.yml/badge.svg)](https://github.com/fishzjp/FishAsyncTask/actions/workflows/docs.yml)
[![PyPI](https://img.shields.io/pypi/v/fish-async-task.svg)](https://pypi.org/project/fish-async-task/)
[![Python](https://img.shields.io/badge/python-3.9+-blue.svg)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

**进程内的任务队列**：把函数提交进去，按 ID 查状态、等结果、排优先级、取消还没
开始的任务。基于线程池，带背压和自动伸缩，状态存储与优先级队列用 Rust 实现。

它和标准库的 `ThreadPoolExecutor` 解决同一类问题。需要下面至少一样时选它；
只是"跑一个函数、拿回 Future"，标准库就够：

- **按 ID 查询**：任何线程都能凭任务 ID 查状态、取结果，不必持有 Future 对象
- **优先级**：重要的任务先跑
- **有界队列**：队列有上限，满了可以立刻报错，也可以等空位
- **取消排队中的任务**：还没开始的可以直接取消，保证不会执行
- **等待超时**：等不下去了可以先走，任务收到取消事件后自行退出
- **批量等待**：`wait` / `as_completed` 按一组任务 ID 等待，语义同 `concurrent.futures`

## 安装

```bash
pip install fish-async-task
```

支持 Python 3.9+。预编译包目前覆盖这些平台，其余平台会从源码构建（需要 Rust 工具链）：

| 平台                                   | 预编译包             |
| -------------------------------------- | -------------------- |
| macOS arm64                            | 有                   |
| Linux x86_64（glibc ≥ 2.34）           | 有                   |
| Windows x86_64                         | 有                   |
| 其他（Linux aarch64、Intel Mac、musl） | 无，从源码构建       |

```python
from fish_async_task import is_rust_available

print(is_rust_available())  # True：状态存储与优先级队列走 Rust 实现；False 时退回纯 Python 实现，API 不变
```

## 30 秒上手

```python
from fish_async_task import TaskManager

manager = TaskManager(instance_key="demo")

task_id = manager.submit_task(pow, 2, 10)  # 立即返回任务 ID，参数原样传给任务函数
print(manager.get_task_result(task_id))  # 1024：阻塞到任务完成
```

`TaskManager()` 返回的是按 `instance_key` 共享的实例，后面各节沿用这里的 `manager`。

## 能做什么

### 提交一批，等一批

```python
task_ids = [manager.submit_task(abs, i - 2) for i in range(5)]

done, not_done = manager.wait(task_ids, timeout=10)
print(len(done), len(not_done))  # 5 0

for task_id in manager.as_completed(task_ids, timeout=10):
    print(task_id, manager.get_task_result(task_id))
```

### Future 句柄与状态查询

```python
future = manager.get_future(task_ids[0])  # concurrent.futures.Future 的子类
print(future.done(), future.result())  # True 2

status = manager.get_task_status(task_ids[1])
print(status["status"])  # completed
```

### 优先级

```python
urgent = lambda: "important"
deferrable = lambda: "can wait"

manager.submit_task(urgent, priority=1)  # 数字越小越先执行，默认 5
manager.submit_task(deferrable, priority=10)
```

只有在 worker 忙不过来、队列里有积压时才分先后。`priority` 是 `submit_task` 的保留
参数，不会传给任务函数。

### 取消还没开始的任务

```python
import threading
import time
from concurrent.futures import CancelledError

hold = threading.Event()
manager.submit_task(hold.wait)  # 先占住 worker，后面的任务先排着

queued_id = manager.submit_task(time.sleep, 1)
print(manager.cancel_task(queued_id))  # True：已取消，这个任务不会执行
hold.set()

try:
    manager.get_task_result(queued_id)
except CancelledError:
    print("已取消的任务取不到结果")

running_id = manager.submit_task(time.sleep, 0.2)
while manager.get_task_status(running_id)["status"] != "running":
    time.sleep(0.01)
print(manager.cancel_task(running_id))  # False：已经在执行，取消不了
```

### 队列满的时候

队列默认最多排 1000 个任务。默认是非阻塞提交：队列满时立即抛 `TaskQueueFullError`
（它不是 `queue.Full` 的子类）。

```python
from fish_async_task import TaskQueueFullError


def job(i):
    return i


try:
    manager.submit_task(job, 0)  # 队列满时立即抛错
except TaskQueueFullError:
    print("队列满了：稍后重试、降级或丢弃")

# 或者等空位：最多等 5 秒，等不到同样抛 TaskQueueFullError
task_id = manager.submit_task(job, 0, block=True, timeout=5)
```

### 任务失败与等待超时

```python
def divide(a, b):
    return a / b


failed_id = manager.submit_task(divide, 1, 0)
try:
    manager.get_task_result(failed_id)
except ZeroDivisionError as exc:  # 任务自己的异常原样重抛
    print(f"任务失败：{exc!r}")

slow_id = manager.submit_task(time.sleep, 0.5)
try:
    manager.get_task_result(slow_id, timeout=0.05)
except TimeoutError:  # 只是等不下去了，任务照常在跑
    print("还没完成")
print(manager.get_task_result(slow_id))  # None：等它跑完
```

### 超时后让任务自己退出

线程没法被强制终止。"任务超时"做的是两件事：等待方到点收到 `TimeoutError`，任务
收到一个取消事件，由任务自己决定何时退出。超时时间用环境变量 `TASK_TIMEOUT`
配置，必须在创建实例之前设置。

```python
import os

from fish_async_task import TaskManager, current_task_id

os.environ["TASK_TIMEOUT"] = "0.3"


def count_squares(manager, n):
    squares = []
    for i in range(n):
        cancel_event = manager.get_cancel_event(current_task_id.get())
        if cancel_event is not None and cancel_event.is_set():
            break  # 超时已到：尽早退出
        time.sleep(0.1)
        squares.append(i * i)
    return len(squares)


timed = TaskManager(instance_key="timed")
try:
    timed.get_task_result(timed.submit_task(count_squares, timed, 10))
except TimeoutError:
    print("任务超时")
timed.shutdown()
```

没配置 `TASK_TIMEOUT` 时 `get_cancel_event` 返回 `None`，上面的检查等于没做。

## 和 ThreadPoolExecutor 的差别

|                          | ThreadPoolExecutor                  | FishAsyncTask                        |
| ------------------------ | ----------------------------------- | ------------------------------------ |
| 按任务 ID 查状态         | 无，只有 Future                     | 有                                   |
| 优先级                   | 无，先进先出                        | 有                                   |
| 队列                     | 无界                                | 有界（默认 1000），可阻塞也可立即失败 |
| 取消                     | 只能取消未开始的（`Future.cancel`） | 同左，另有协作式的超时取消事件        |
| `wait` / `as_completed`  | 模块级函数，传入 Future             | 实例方法，传入任务 ID                 |
| Future 句柄              | 提交即返回                          | 需要时用 `get_future` 取，类型兼容    |
| 线程数                   | 创建时指定                          | 自动伸缩：从 1 个起步，按积压调整     |
| 等待超时                 | `Future.result(timeout)`            | 同左，另有任务级的 `TASK_TIMEOUT`     |

## 线程数与生命周期

工作线程从 1 个起步，按积压自动伸缩，上限是 `max(4, CPU 核数 × 4)`。纯 Python 的
短任务是个例外：加线程只会加剧 GIL 争用，池子会先探测线程之间有没有争用，有就
不再扩。线程数、队列上限这类参数目前通过子类覆盖类属性来设置：

```python
class FixedPool(TaskManager):
    DEFAULT_MIN_WORKERS = 4
    CPU_MULTIPLIER = 0  # 上限取 max(DEFAULT_MIN_MAX_WORKERS, 核数 × 倍数)
    DEFAULT_MIN_MAX_WORKERS = 4
    DEFAULT_QUEUE_SIZE = 100


pool = FixedPool(instance_key="fixed")
print(pool.min_workers, pool.max_workers)  # 4 4
pool.shutdown()
```

每个 `instance_key` 对应一个共享实例。`shutdown` 幂等，之后不再接收任务；需要重建
时先销毁：

```python
with TaskManager(instance_key="report") as report:  # 退出时自动 shutdown
    report.submit_task(sum, [1, 2, 3])

try:
    report.submit_task(sum, [1])
except RuntimeError:  # 关闭后保持关闭
    pass

TaskManager.destroy_instance("report")
report = TaskManager(instance_key="report")
report.shutdown()

manager.shutdown()
```

`shutdown` 最多等运行中的任务 2 秒，还在跑的任务会继续到自然结束；仍在排队的任务
不会执行。状态记录默认保留 1 小时、容量上限 1 万条，清理线程每隔 5 分钟清掉过期
和超额的记录；记录被清掉后 `get_task_result` 抛 `ValueError`。

## 性能

Rust 实现的是状态存储和优先级队列；提交、调度、结果回填仍由 Python 编排。所以
端到端的开销主要取决于 GIL 下的 Python 代码，Rust 核心带来的不是数量级的提速。
各类负载下的相对表现随机器和任务形态变化很大，这里不列数字。想在自己的机器上
量：克隆仓库后运行下面的命令，它用相同的任务函数对比本库与标准库
`ThreadPoolExecutor`，全部结果如实输出，包括本库落后的项。

```bash
pip install pebble
python tests/performance/competitor_benchmark.py --quick
```

## 不适合的场景

- **CPU 密集的并行计算**：线程池受 GIL 约束，纯 Python 的计算不会因为多线程而变快
- **传入 `async def` 函数**：这里是在线程池里执行同步函数，协程函数不会被 await
- **跨进程、跨机器的任务分发**：只管单个进程内的任务

## 文档

完整文档：**https://fishzjp.github.io/FishAsyncTask/**

## 许可证

[MIT](LICENSE)
