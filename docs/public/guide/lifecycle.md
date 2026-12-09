# 任务池的创建与关闭

## 给任务池起名字：instance_key

`TaskManager()` 按名字认任务池：名字相同，拿到的就是同一个，它们共用同一批后台线程和同一份任务状态；名字不同，互不相干。

```python
from fish_async_task import TaskManager

default_a = TaskManager()
default_b = TaskManager()  # 不传名字，用的都是默认名字 "default"
print(default_a is default_b)  # True

orders = TaskManager(instance_key="orders")
payments = TaskManager(instance_key="payments")
print(orders is payments, orders is default_a)  # False False

orders.shutdown()
payments.shutdown()
default_a.shutdown()
```

不传 `instance_key` 时，用的是整个程序共用的那个默认任务池。关掉它会影响到别的地方，所以一般建议自己起名字。

## with 语句

```python
with TaskManager(instance_key="report") as report:  # 离开 with 块时自动 shutdown
    report.submit_task(len, [1, 2, 3])
    print(report.get_task_result(report.submit_task(len, "abc")))  # 3

try:
    report.submit_task(len, [1])
except RuntimeError:  # 关闭后不能再提交
    print("已关闭，不能再提交")
```

离开 `with` 块就关闭了这个名字对应的任务池。之后用同一个名字再取，拿到的还是这个已经关闭的，想重头来得先销毁：

```python
TaskManager.destroy_instance("report")
report = TaskManager(instance_key="report")
print(report.submit_task(abs, -1))  # 新的任务池，可以提交了
report.shutdown()
```

## shutdown 做了什么

- 不再接收新任务：还没排进队列的提交会抛 `RuntimeError`，包括正在等排队位置的提交
- 所有任务的状态信息被清空：`get_task_status` 返回 `None`，`get_task_result` 抛 `ValueError`
- 还在排队的任务不会被执行；等它们结果的代码会收到 `CancelledError`
- 正在运行的任务最多再等 2 秒左右；还没跑完的不再等，让它在后台自己跑完，之后给出的结果会被丢掉

`shutdown` 可以重复调用，只有第一次生效。任务池空闲时，`shutdown` 立刻返回。

下面看“还在排队的任务不会被执行”：

```python
import threading
import time

from fish_async_task import TaskManager


class SingleWorker(TaskManager):
    DEFAULT_MIN_WORKERS = 1
    DEFAULT_MIN_MAX_WORKERS = 1
    CPU_MULTIPLIER = 0  # 固定 1 个后台线程


pool = SingleWorker(instance_key="drain")
hold = threading.Event()
pool.submit_task(hold.wait)  # 先放一个不会结束的任务，占住这唯一的线程
ran = []
queued = pool.submit_task(lambda: ran.append("ran"))  # 只能排队

pool.shutdown()  # 等 2 秒左右：运行中的任务没结束，就不再等它
hold.set()
time.sleep(0.1)
print(ran)  # []：排队的任务没有执行
print(pool.get_task_status(queued))  # None：状态信息已清空
```

所以程序退出前，该等的任务要先等完：用 `get_task_result` 或 `wait`，然后再调 `shutdown`。

## 线程数

后台线程从 1 个起步。任务排起队时会自动加线程，最多 `max(4, CPU 核数 × 4)` 个。

有一种情况例外：任务是很短的纯 Python 计算时，多开线程并不会更快（Python 同一时刻只有一个线程在执行代码，线程多了只会互相抢），它会先多开一个试试，发现没用就不再加。

这些参数目前通过继承来改：

```python
class FixedPool(TaskManager):
    DEFAULT_MIN_WORKERS = 4  # 常驻 4 个
    DEFAULT_MIN_MAX_WORKERS = 4
    CPU_MULTIPLIER = 0  # 线程数上限取 max(DEFAULT_MIN_MAX_WORKERS, 核数 × 倍数) = 4
    DEFAULT_QUEUE_SIZE = 100


pool = FixedPool(instance_key="fixed")
print(pool.min_workers, pool.max_workers)  # 4 4
pool.shutdown()
```

全部参数见 [API 参考里的 TaskManager](../api/task-manager.md#taskmanager)。任务的状态信息保留多久、多久清理一次，还可以用环境变量调整，见[状态信息与配置](config.md)。
