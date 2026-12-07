# 优先级

`submit_task` 的 `priority` 参数决定排队时谁先执行：**数字越小越先执行**，默认是 5。

## 看它起作用

只有后台线程忙不过来、任务排起队的时候，优先级才分得出先后。下面的例子只留 1 个后台线程，先放一个任务把它占住，让后面的任务都排起队：

```python
import threading

from fish_async_task import TaskManager


class SingleWorker(TaskManager):
    DEFAULT_MIN_WORKERS = 1
    DEFAULT_MIN_MAX_WORKERS = 1
    CPU_MULTIPLIER = 0  # 三项合起来：只留 1 个后台线程


pool = SingleWorker(instance_key="priority")

started = threading.Event()
release = threading.Event()
pool.submit_task(lambda: (started.set(), release.wait()))  # 占住唯一的线程
started.wait(5)  # 确认它已经被占住

order = []
task_ids = [
    pool.submit_task(order.append, name, priority=priority)
    for name, priority in [("压轴", 10), ("加急", 1), ("常规", 5)]
]

release.set()  # 放开线程，排着的任务按优先级执行
done, _ = pool.wait(task_ids)
print(order)  # ['加急', '常规', '压轴']：数字小的先执行
pool.shutdown()
```

先提交的是“压轴、加急、常规”，执行的顺序却是“加急、常规、压轴”。

## 什么时候分不出先后

- 后台线程空闲、任务一来就能马上执行时，没有排队，也就谈不上优先级
- 排队的任务很多时，任务池会多开几个线程同时取任务。每个线程取到的都是当时优先级最高的，但几个任务“谁先执行完”不保证
- 优先级相同的任务，大致先提交的先执行，但不保证严格按顺序

## 能填什么值

`priority` 必须是整数（`int`，`bool` 不行），范围是 `[0, 2**31 - 2]`，否则抛 `ValueError`。不传或者传 `None`，就用默认值 `DEFAULT_TASK_PRIORITY`（5）。

```python
pool = SingleWorker(instance_key="priority-check")

try:
    pool.submit_task(print, priority="high")
except ValueError as exc:
    print(exc)  # priority 必须是 int，实际: str

try:
    pool.submit_task(print, priority=-1)
except ValueError as exc:
    print(exc)  # priority 超出有效范围 [0, 2147483646]，实际: -1

pool.shutdown()
```

`priority` 是 `submit_task` 自己要用的参数，不会传给任务函数，详见[提交任务](submit.md)。
