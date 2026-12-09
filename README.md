# FishAsyncTask

[![CI](https://github.com/fishzjp/FishAsyncTask/actions/workflows/ci.yml/badge.svg)](https://github.com/fishzjp/FishAsyncTask/actions/workflows/ci.yml)
[![Code Quality](https://github.com/fishzjp/FishAsyncTask/actions/workflows/code-quality.yml/badge.svg)](https://github.com/fishzjp/FishAsyncTask/actions/workflows/code-quality.yml)
[![Docs](https://github.com/fishzjp/FishAsyncTask/actions/workflows/docs.yml/badge.svg)](https://github.com/fishzjp/FishAsyncTask/actions/workflows/docs.yml)
[![PyPI](https://img.shields.io/pypi/v/fish-async-task?logo=pypi)](https://pypi.org/project/fish-async-task/)
[![Python](https://img.shields.io/badge/python-3.9+-blue.svg)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

FishAsyncTask 让你的 Python 程序把耗时的事交给后台处理。比如，网站收到注册请求后可以先回复用户，把发欢迎邮件的事留给后台。提交任务时会拿到一个任务 ID，之后可以用它查任务有没有完成，或取回结果。

```python
from fish_async_task import TaskManager

manager = TaskManager(instance_key="demo")

task_id = manager.submit_task(pow, 2, 10)  # 把“2 的 10 次方”放到后台去算，这一行立刻返回
print(manager.get_task_result(task_id))  # 需要结果的时候再来取：1024
```

`TaskManager` 是一个后台任务池。`instance_key` 是给它起的名字：名字相同，拿到的就是同一个任务池。下面各节都沿用这里的 `manager`。

## 什么时候用它

Python 自带的 `ThreadPoolExecutor`（标准库里的线程池）也能让函数在后台运行。如果只是“扔过去一个函数，之后取一次结果”，用自带的就够了。下面这些事，自带的线程池做起来费劲，FishAsyncTask 是现成的：

- **凭 ID 查进度**：任务跑完没有、成功还是失败、返回了什么，拿着 ID 就能查，不用一直保存提交时给的那个对象
- **让重要的事先跑**：给任务标上优先级，数字小的先执行
- **任务太多时能及时发现**：排队上限默认 1000 个，满了可以立刻报错，也可以等一会儿再提交
- **可以反悔**：还没开始的任务能直接取消，而且保证它不会被执行
- **不用干等**：可以设一个最长等待时间，到点拿不到结果就先返回，任务本身不受影响
- **一次等一批**：手里有一堆任务 ID，可以等它们全部跑完，也可以谁先跑完先处理谁

## 安装

```bash
pip install fish-async-task
```

支持 Python 3.9 及以上。下面这些平台有现成的安装包，不用自己编译；其他平台会在安装时从源码编译，需要电脑上有 Rust 工具链。

| 平台 | 现成的安装包 |
| --- | --- |
| macOS（Apple 芯片） | 有 |
| Linux x86_64（glibc ≥ 2.34） | 有 |
| Windows x86_64 | 有 |
| 其他（Linux aarch64、Intel 芯片的 Mac、musl） | 没有，安装时从源码编译 |

这个库的核心部分有两份实现，一份用 Rust 写，一份用纯 Python 写。装了现成的安装包就用 Rust 那份，否则自动换成纯 Python 那份，用法完全一样。想确认自己用的是哪一份：

```python
from fish_async_task import is_rust_available

print(is_rust_available())  # True：用的是 Rust 那份；False：用的是纯 Python 那份，用法不受影响
```

## 能做什么

### 一次提交一批，等它们跑完

```python
task_ids = [manager.submit_task(abs, i - 2) for i in range(5)]

done, not_done = manager.wait(task_ids, timeout=10)
print(len(done), len(not_done))  # 5 0：最多等 10 秒，这里 5 个都跑完了

for task_id in manager.as_completed(task_ids, timeout=10):
    print(task_id, manager.get_task_result(task_id))  # 谁先跑完，先输出谁
```

### 查状态、取结果

```python
status = manager.get_task_status(task_ids[1])
print(status["status"])  # completed：已经完成
```

`get_task_status` 立刻返回，不会等任务跑完。状态一共五种：`pending`（排队中）、`running`（执行中）、`completed`（成功）、`failed`（出错）、`cancelled`（已取消）。

如果你习惯标准库的写法，也可以拿一个用法和 `concurrent.futures.Future` 相同的对象：

```python
future = manager.get_future(task_ids[0])
print(future.done(), future.result())  # True 2
```

### 让重要的任务先跑

```python
urgent = lambda: "important"
deferrable = lambda: "can wait"

manager.submit_task(urgent, priority=1)  # 数字越小越先执行，默认是 5
manager.submit_task(deferrable, priority=10)
```

只有任务多到排起队时，先后才有意义；任务池空闲时，谁先提交谁先跑。`priority` 是 `submit_task` 自己的参数，不会被传给任务函数。

### 取消还没开始的任务

```python
import threading
import time
from concurrent.futures import CancelledError

hold = threading.Event()
manager.submit_task(hold.wait)  # 先放一个不会结束的任务，占住线程，后面的任务只能排队

queued_id = manager.submit_task(time.sleep, 1)
print(manager.cancel_task(queued_id))  # True：已取消，这个任务不会执行
hold.set()

try:
    manager.get_task_result(queued_id)
except CancelledError:
    print("已取消的任务取不到结果")

running_id = manager.submit_task(time.sleep, 0.2)
while manager.get_task_status(running_id)["status"] == "pending":
    time.sleep(0.01)
print(manager.cancel_task(running_id))  # False：已经在执行，取消不了
```

已经开始执行的任务取消不了，因为线程没法从外面强行停掉。这时 `cancel_task` 返回 `False`，任务照常跑完。

### 排队的任务太多时

排队上限默认是 1000 个。满了以后再提交，默认立刻报 `TaskQueueFullError`。它是这个库自己的异常类型，不是 `queue.Full` 的子类，用 `except queue.Full` 接不住。

```python
from fish_async_task import TaskQueueFullError


def job(i):
    return i


try:
    manager.submit_task(job, 0)  # 队列满时立刻报错
except TaskQueueFullError:
    print("队列满了：稍后再试，或者不做这件事")

# 也可以等着：最多等 5 秒，等不到位置同样抛 TaskQueueFullError
task_id = manager.submit_task(job, 0, block=True, timeout=5)
```

### 任务出错，或者等不及了

```python
def divide(a, b):
    return a / b


failed_id = manager.submit_task(divide, 1, 0)
try:
    manager.get_task_result(failed_id)
except ZeroDivisionError as exc:  # 任务里抛的异常，这里原样再抛一次
    print(f"任务失败：{exc!r}")

slow_id = manager.submit_task(time.sleep, 0.5)
try:
    manager.get_task_result(slow_id, timeout=0.05)
except TimeoutError:  # 只是不等了，任务照常在后台跑
    print("还没完成")
print(manager.get_task_result(slow_id))  # None：等它跑完
```

任务里抛的异常会原样再抛一次，类型和错误信息都不变。`timeout` 只是“我不等了”，任务本身继续在后台跑。

### 到时间了，让任务自己收尾

上一节的超时只管等待的一方。想让任务自己也知道“时间到了”，在创建任务池之前设置环境变量 `TASK_TIMEOUT`。到点之后，等待的一方会收到 `TimeoutError`，任务里可以拿到一个“该停了”的信号，由任务自己决定怎么收尾。

```python
import os

from fish_async_task import TaskManager, current_task_id

os.environ["TASK_TIMEOUT"] = "0.3"


def count_squares(manager, n):
    squares = []
    for i in range(n):
        cancel_event = manager.get_cancel_event(current_task_id.get())
        if cancel_event is not None and cancel_event.is_set():
            break  # 时间到了，不再继续，尽早退出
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

没设置 `TASK_TIMEOUT` 时，`get_cancel_event` 返回 `None`，上面那段检查等于没做。

## 和 ThreadPoolExecutor 的差别

| 能力 | ThreadPoolExecutor（Python 自带） | FishAsyncTask |
| --- | --- | --- |
| 凭 ID 查状态 | 不支持，只能问提交时给的那个对象 | 支持 |
| 优先级 | 没有，先提交的先跑 | 有 |
| 排队上限 | 没有，来多少接多少 | 有，默认 1000 个；满了可以报错，也可以等 |
| 取消 | 只能取消还没开始的 | 一样；另外可以给任务发“该停了”的信号 |
| 等一批任务 | 模块里的 `wait` / `as_completed`，要传入 Future 对象 | 同名方法，传入任务 ID |
| Future 对象 | 提交时就给你 | 需要时用 `get_future` 拿，用法相同 |
| 线程数 | 创建时定好，之后不变 | 自动调整：从 1 个起步，忙了加，闲了减 |
| 等待超时 | `Future.result(timeout)` | 一样；另外可以限制任务本身的最长运行时间 |

## 线程数和关闭

后台线程从 1 个起步。任务排起队时会自动加线程，最多 `max(4, CPU 核数 × 4)` 个；闲下来的线程过一会儿自己退出。

有一种情况例外：任务是很短的纯 Python 计算时，多开线程并不会更快（Python 同一时刻只有一个线程在执行代码，线程多了只会互相抢），它会先多开一个试试，发现没用就不再加。

线程数、排队上限这些参数，目前通过继承来改：

```python
class FixedPool(TaskManager):
    DEFAULT_MIN_WORKERS = 4
    CPU_MULTIPLIER = 0  # 线程数上限取 max(DEFAULT_MIN_MAX_WORKERS, 核数 × 倍数)
    DEFAULT_MIN_MAX_WORKERS = 4
    DEFAULT_QUEUE_SIZE = 100


pool = FixedPool(instance_key="fixed")
print(pool.min_workers, pool.max_workers)  # 4 4
pool.shutdown()
```

每个 `instance_key` 对应一个任务池。用完调用 `shutdown()` 关掉它。关闭后不能再提交任务；用同一个名字再取，拿到的还是这个已经关闭的任务池，想重头来得先销毁：

```python
with TaskManager(instance_key="report") as report:  # 离开 with 块时自动 shutdown
    report.submit_task(sum, [1, 2, 3])

try:
    report.submit_task(sum, [1])
except RuntimeError:  # 关闭之后不能再提交
    pass

TaskManager.destroy_instance("report")
report = TaskManager(instance_key="report")
report.shutdown()

manager.shutdown()
```

`shutdown()` 最多等正在运行的任务 2 秒，还没跑完的让它自己在后台跑完；还在排队的任务不会再执行，等它们结果的代码会收到 `CancelledError`。每个任务的状态信息默认保留 1 小时、最多保留 1 万条，过期的会自动清掉。清掉之后再拿这个 ID 取结果，会报 `ValueError`。

## 性能

选它是因为上面这些功能，不是因为它更快。Rust 只负责“记录任务状态”和“安排任务先后”这两部分，整体快慢主要还是由 Python 代码决定。各种任务下和自带的线程池比谁快谁慢，随电脑和任务类型变化很大，所以这里不列数字。想在自己的电脑上比一比：下载仓库后运行下面的命令，它用同样的任务对比这个库和 `ThreadPoolExecutor`，所有结果都会输出，包括这个库落后的项目。

```bash
pip install pebble
python tests/performance/competitor_benchmark.py --quick
```

## 不适合的情况

- **纯计算，而且想靠多线程提速**：受 Python 全局锁的限制，纯 Python 的计算开多个线程也不会变快
- **`async def` 函数**：这里运行的是普通函数。`async def` 定义的函数放进来，函数体根本不会执行，拿到的只是一个协程对象
- **跨电脑、跨进程分发任务**：它只管当前这个程序里的任务

## 文档

完整文档：**https://fishzjp.github.io/FishAsyncTask/**

## 许可证

[MIT](LICENSE)
