# 提交任务

`submit_task` 把一个函数放进后台任务池，马上返回一个任务 ID，函数由后台线程去跑。

```python
import functools
import threading
import time

from fish_async_task import TaskManager, TaskQueueFullError

manager = TaskManager(instance_key="submit")
```

## 基本用法

```python
task_id = manager.submit_task(pow, 2, 10)  # 位置参数原样传给任务函数
print(task_id)  # 一串字符串：任务 ID
print(manager.get_task_result(task_id))  # 1024

later = manager.submit_task(sorted, [3, 1, 2], reverse=True)  # 关键字参数也一样
print(manager.get_task_result(later))  # [3, 2, 1]
```

- 返回值是任务 ID（一串字符串），之后用它查进度、取结果、取消任务
- `submit_task` 不等函数跑完，一次提交多少个都不会卡住当前代码
- 可以在多个线程里同时调用

## 三个被占用的参数名

`block`、`timeout`、`priority` 是 `submit_task` 自己要用的参数，**不会**传给任务函数。任务函数刚好也需要同名的参数时，用 `functools.partial` 包一层，或者给参数换个名字：

```python
def download(url, timeout):
    return f"{url}：限时 {timeout} 秒"


job = functools.partial(download, "https://example.com", timeout=5)
print(manager.get_task_result(manager.submit_task(job)))
```

## 什么样的函数能放进来

- **普通函数**。`async def` 定义的函数不行：放进来不会真正运行，拿到的只是一个协程对象，函数体根本不会执行
- **几个任务可能同时跑**：如果它们共用同一份数据，要自己加锁，否则会出错
- 普通函数、`lambda`、对象的方法、`functools.partial` 包过的函数都可以

```python
async def fetch():
    return "不会执行到这里"


coroutine = manager.get_task_result(manager.submit_task(fetch))
print(type(coroutine).__name__)  # coroutine：不是结果
```

真要运行协程，得交给 asyncio（比如用 `asyncio.run`），这个库帮不上。

## 排队的任务太多时

排队上限默认是 1000 个（`DEFAULT_QUEUE_SIZE`）。默认情况下提交不等：队列满了，`submit_task` 立刻抛出 `TaskQueueFullError`。

下面的例子把上限改成 2 个，并且只留 1 个后台线程，方便把队列填满：

```python
class SmallPool(TaskManager):
    DEFAULT_QUEUE_SIZE = 2  # 排队上限改成 2 个
    DEFAULT_MIN_MAX_WORKERS = 1
    CPU_MULTIPLIER = 0  # 这两项合起来：只留 1 个后台线程


pool = SmallPool(instance_key="small")
gate = threading.Event()
started = threading.Event()


def occupy():
    started.set()  # 告诉外面：我已经开始运行了
    gate.wait()  # 然后一直等着，不结束


pool.submit_task(occupy)
started.wait(5)  # 等它真的开始运行：这唯一的线程被占住了，后面的任务只能排队
first = pool.submit_task(abs, 1)
second = pool.submit_task(abs, 2)  # 队列满了

try:
    pool.submit_task(abs, 3)
except TaskQueueFullError:  # 注意：它不是 queue.Full 的子类
    print("队列满了，任务没有提交")

try:
    pool.submit_task(abs, 3, block=True, timeout=0.1)
except TaskQueueFullError:
    print("等了 0.1 秒还是没有位置，同样抛 TaskQueueFullError")


def release_soon():
    time.sleep(0.2)
    gate.set()


threading.Thread(target=release_soon).start()
third = pool.submit_task(abs, 3, block=True)  # 一直等到有位置为止
pool.wait([first, second, third])
print("第三个任务也执行完了")
pool.shutdown()
```

三种写法：

| 写法 | 队列满了会怎样 |
| --- | --- |
| `submit_task(func)` | 立刻抛 `TaskQueueFullError` |
| `submit_task(func, block=True)` | 等到有位置再提交，可能一直等下去 |
| `submit_task(func, block=True, timeout=5)` | 最多等 5 秒，等不到就抛 `TaskQueueFullError` |

接到 `TaskQueueFullError` 之后怎么办，由你的程序决定：过一会儿再试、这件事不做了，或者直接跳过并记一条日志。

```python
manager.shutdown()
```
