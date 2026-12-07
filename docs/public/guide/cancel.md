# 取消与超时

线程没法从外面强行停掉，所以“取消”和“超时”在这个库里各管一段：**还没开始的任务**可以取消，而且保证不会执行；**已经在跑的任务**取消不了，只能在超时后收到一个“该停了”的信号，由任务自己决定什么时候退出。

本页的例子都用下面这个任务池：

```python
import threading
import time
from concurrent.futures import CancelledError

from fish_async_task import TaskManager

manager = TaskManager(instance_key="cancel")
```

## 取消还没开始的任务

`cancel_task` 的用法和标准库的 `Future.cancel()` 一样：任务还在排队就取消，返回 `True`；已经开始执行、已经结束，或者 ID 不认识，就返回 `False`，什么都不做。

```python
hold = threading.Event()
manager.submit_task(hold.wait)  # 先放一个不会结束的任务占住线程，让后面的任务先排队

queued = manager.submit_task(time.sleep, 1)
print(manager.cancel_task(queued))  # True：已取消，这个任务不会执行
hold.set()

try:
    manager.get_task_result(queued)
except CancelledError:
    print("已取消的任务取不到结果")

print(manager.get_task_status(queued)["status"])  # cancelled
```

这里用的是 `concurrent.futures.CancelledError`。`except Exception` 也能接住它；单独捕获它，可以把取消和其他错误分开处理。

### 已经在跑的任务取消不了

```python
running = manager.submit_task(time.sleep, 0.2)
while manager.get_task_status(running)["status"] == "pending":
    time.sleep(0.01)
print(manager.cancel_task(running))  # False：后台线程已经拿走这个任务了
print(manager.get_task_result(running))  # None：任务照常跑完
```

`cancel_task` 返回 `False`，说明后台线程已经把这个任务拿去处理了，或者任务已经结束；不是说它此刻一定正在执行。“正在执行”这个状态要过一小会儿才查得到，而线程拿走任务发生在那之前。

也可以通过 `get_future` 拿到的对象来取消，效果一样：`manager.get_future(task_id).cancel()`。

## 等待超时：只是等的一方先走

```python
slow = manager.submit_task(time.sleep, 0.5)
try:
    manager.get_task_result(slow, timeout=0.05)
except TimeoutError:
    print("不等了")
```

这不影响任务，它继续在后台跑完。

## 到时间了，让任务自己退出

上一节的超时只管等的一方。设置环境变量 `TASK_TIMEOUT` 之后，每个任务到了这个时间：等的一方收到 `TimeoutError`；任务里能拿到一个“该停了”的信号；任务的状态变成 `failed`（错误信息是执行超时）；它之后才给出的返回值会被丢掉。

`TASK_TIMEOUT` 是在创建任务池时读取的，所以要先设置，再创建任务池：

```python
import os

from fish_async_task import TaskManager, current_task_id

os.environ["TASK_TIMEOUT"] = "0.3"


def count_squares(pool, n):
    squares = []
    for i in range(n):
        cancel_event = pool.get_cancel_event(current_task_id.get())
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

任务函数里用 `current_task_id.get()` 拿到自己的任务 ID，再用 `get_cancel_event` 拿那个信号。在循环里、每处理完一批数据时这类地方看一眼它，发现“该停了”就尽快收尾。不去看这个信号的任务不会被停掉，会一直跑到结束，只是结果被丢掉。

没设置 `TASK_TIMEOUT` 时，`get_cancel_event` 返回 `None`，上面那段检查等于没做。

```python
manager.shutdown()
```
