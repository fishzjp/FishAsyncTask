# 常见问题

## 安装

### 安装时提示编译错误

现成的安装包目前只有 macOS（Apple 芯片）、Linux x86_64（glibc ≥ 2.34）和 Windows x86_64 三种。其他平台上，`pip` 会下载源码在你的电脑上编译，需要先装好 Rust 工具链（<https://rustup.rs/>）。详见[安装](installation.md)。

### 怎么确认装的是 Rust 那份实现

```python
from fish_async_task import is_rust_available

print(is_rust_available())  # True：用的是 Rust 那份；False：用的是纯 Python 那份
```

返回 `False` 时库照样能用，用法完全一样。

## 使用

### 怎么设置线程数、排队上限

目前不能在创建时传参数。写一个子类，在子类里改：

```python
from fish_async_task import TaskManager


class MyPool(TaskManager):
    DEFAULT_MIN_WORKERS = 4
    DEFAULT_MIN_MAX_WORKERS = 8
    CPU_MULTIPLIER = 0
    DEFAULT_QUEUE_SIZE = 500


pool = MyPool(instance_key="mine")
pool.shutdown()
```

见[任务池的创建与关闭](guide/lifecycle.md#线程数)和 [API 参考里的属性](api/task-manager.md#类属性)。

### 提交时抛 TaskQueueFullError

排队的位置满了，默认最多排 1000 个。可以等一等（`block=True`，再用 `timeout` 限制最多等多久）、过一会儿再提交，或者把 `DEFAULT_QUEUE_SIZE` 调大。注意这个异常**不是** `queue.Full` 的子类，`except queue.Full` 接不住。见[提交任务](guide/submit.md)。

### 能取消正在运行的任务吗

不能。线程没法从外面强行停掉，`cancel_task` 只对还在排队的任务有用。设置了 `TASK_TIMEOUT`，任务到点会收到一个“该停了”的信号，可以自己退出，见[取消与超时](guide/cancel.md)。

### 怎么判断任务失败了

任务失败时，`get_task_result` 再抛的就是**任务函数自己抛出的那个异常**，类型和错误信息都原样保留，不会被改包成 `RuntimeError`。只有两种情况抛的是 `RuntimeError`：原来的异常对象已经被清掉了；任务是因为 `KeyboardInterrupt` 而中断的。所以判断任务失败，不要用 `except RuntimeError`，要捕获具体的异常类型或者 `Exception`。

### get_task_result 一直不返回

`get_task_result` 会一直等到任务跑完。不想一直等，就传 `timeout`。还有一种情况会等不到头：等待期间任务池被 `shutdown()` 关掉，而这个任务当时还在排队、之后不会再执行。它不会有结果，等它的代码（`get_task_result`、`wait`、`get_future().result()`）也就不会返回，除非设了 `timeout`。所以关闭之前，先把该等的任务等完。

### get_task_status 返回 None

三种可能：这个 ID 从没提交过；它的状态信息已经被清掉了（过期、超出数量上限，或者有人调了 `clear_task_status`）；任务池已经 `shutdown`。

### 刚提交的任务，查状态是 pending 而不是 running

任务的状态是攒一小批一起写入的，“正在执行”要过一小会儿才查得到；任务很短的话，查的时候往往已经完成了。`get_task_status` 给出的是已经写进去的状态。

### 几个 TaskManager 会互相影响吗

同一个名字的任务池是同一个，后台线程和任务状态都共用；关掉它，所有用到它的地方都会受影响。想互不干扰，就用不同的名字。不传名字，用的是整个程序共用的默认任务池。

### 用 with TaskManager() 退出后，为什么不能再提交

离开 `with` 块时自动调用了 `shutdown`，这个名字对应的任务池被关掉了。想重头来，先 `TaskManager.destroy_instance(...)`。建议给每种用途起自己的名字，不要依赖默认任务池。

### 能提交 async def 函数吗

不能。这里的任务是按普通函数调用的，`async def` 定义的函数不会被真正运行，拿到的只是一个协程对象。

### 任务里面能再提交任务吗

能提交，但**不要在任务里等自己提交的子任务**。任务池空闲时只有 1 个后台线程：外层的任务占着它等内层的任务，内层的任务排在后面，永远轮不上，直到等待超时。

需要子任务的结果，就把它拆成两个任务，在任务外面等；或者只提交，不等。

### 日志太多

这个库用 Python 自带的 `logging`，日志名字都以 `fish_async_task` 开头。把它的级别调高就行：

```python
import logging

logging.getLogger("fish_async_task").setLevel(logging.WARNING)
```

### 程序退出前要做什么

调用 `shutdown()`。没关掉的任务池，它的后台线程还在跑。稳妥的做法是先把该等的任务等完，再关。

### 和 ThreadPoolExecutor 怎么选

只是“扔过去一个函数，之后取一次结果”，用 Python 自带的 `ThreadPoolExecutor` 就够了。需要凭 ID 查进度、优先级、排队上限、取消还没开始的任务、让任务到点自己退出、一次等一批任务，这些时候再选这个库。对比表见 [README](https://github.com/fishzjp/FishAsyncTask#和-threadpoolexecutor-的差别)。
