<!-- 本页由 scripts/gen_api_docs.py 从 docstring 生成，不要手改；改 docstring 后重新生成 -->


# TaskManager

一个后台任务池

把函数放进来，它马上还给你一个任务 ID，函数在后台去跑；之后凭这个 ID 查进度、取结果、取消。记录任务状态和安排任务先后这两部分用 Rust 写，装不上时自动换成纯 Python 的实现，用法完全一样。

后台线程从 1 个起步，忙了自动加，闲了自动减。`TaskManager()` 按名字认任务池，见构造方法的说明。

## 构造

```text
TaskManager(instance_key: str = 'default') -> TaskManager
```

返回这个名字对应的任务池，还没有的话就创建

每个 `instance_key` 对应一个任务池：名字相同，拿到的就是同一个，它们共用同一批后台线程和同一份任务状态。创建时会读取环境变量里的配置，并启动后台线程和清理线程。

| 参数 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `instance_key` | `str` | `'default'` | 任务池的名字，默认为 "default" |

**返回**：`TaskManager`

这个名字对应的任务池

```python
from fish_async_task import TaskManager

manager = TaskManager()  # 默认名字的任务池
orders = TaskManager(instance_key="orders")  # 另一个任务池
print(manager is TaskManager())  # True：同一个名字取到的是同一个任务池
print(manager is orders)  # False
```

## 类属性

| 属性 | 值 | 说明 |
| --- | --- | --- |
| `DEFAULT_QUEUE_SIZE` | `1000` | 排队上限：最多排多少个任务 |
| `DEFAULT_MIN_WORKERS` | `1` | 常驻的后台线程数，也是自动加减时的下限 |
| `DEFAULT_IDLE_TIMEOUT` | `60` | 多开的后台线程，空闲多少秒后退出 |
| `DEFAULT_TASK_STATUS_TTL` | `3600` | 任务结束后，它的状态信息保留多少秒（环境变量 `TASK_STATUS_TTL` 优先） |
| `DEFAULT_MAX_TASK_STATUS_COUNT` | `10000` | 状态信息最多保留多少条，超出了就清理最旧的（环境变量 `MAX_TASK_STATUS_COUNT` 优先） |
| `DEFAULT_CLEANUP_INTERVAL` | `300` | 每隔多少秒清理一次过期和超出的状态信息（环境变量 `TASK_CLEANUP_INTERVAL` 优先） |
| `DEFAULT_THREAD_JOIN_TIMEOUT` | `2` | shutdown() 最多等后台线程、清理线程退出多少秒，两类各算一次 |
| `DEFAULT_TASK_TIMEOUT` | `None` | 任务跑了多少秒后算超时，不会强行停止任务。None 表示不设超时（环境变量 `TASK_TIMEOUT` 优先） |
| `DEFAULT_TASK_PRIORITY` | `5` | `submit_task` 不传 `priority` 时用的优先级，数字越小越先执行 |
| `DEFAULT_MIN_MAX_WORKERS` | `4` | 后台线程数上限的最小值 |
| `CPU_MULTIPLIER` | `4` | 后台线程数上限 = max(`DEFAULT_MIN_MAX_WORKERS`, CPU 核数 × `CPU_MULTIPLIER`) |

## 方法

### `submit_task`

```text
submit_task(func: Callable[..., Any], *args: Any, block: bool = False, timeout: Optional[float] = None, priority: Optional[int] = None, **kwargs: Any) -> str
```

把一个函数放到后台去跑，马上返回任务 ID

可以在多个线程里同时调用。任务先排队，由后台线程按优先级执行。

| 参数 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `func` | `Callable[..., Any]` | — | 要执行的函数 |
| `*args` | `Any` | — | 传给任务函数的位置参数 |
| `block` | `bool` | `False` | 排队的位置满了时，是等一等（True）还是立刻报错（False）。默认 False |
| `timeout` | `Optional[float]` | `None` | 最多等多久（秒），只在 `block=True` 时有用。None 表示一直等到有位置，默认 None |
| `priority` | `Optional[int]` | `None` | 优先级，数字越小越先执行。None 表示用默认值 `DEFAULT_TASK_PRIORITY`（5）。有效范围 [0, 2**31 - 2]；优先级相同的任务，大致先提交的先执行 |
| `**kwargs` | `Any` | — | 传给任务函数的关键字参数 |

**返回**：`str`

任务 ID（一串字符串，当前实现生成 UUID），之后用它查进度、取结果或取消任务

**抛出**

- [`TaskQueueFullError`](index.md#taskqueuefullerror)：排队的位置满了：`block=False` 时立刻抛出；`block=True` 时等到 `timeout` 还没等到位置也抛出
- `ValueError`：`priority` 不是整数（bool 也不行），或者超出有效范围
- `RuntimeError`：任务还没排进队列，任务池就开始关闭；等待排队位置的提交也会被拒绝

!!! note
    - 几个任务可能同时执行，共用的数据要自己加锁
    - `block`、`timeout`、`priority` 是 `submit_task` 自己要用的参数，不会传给任务函数；任务函数刚好需要同名的参数时，用 `functools.partial` 包一层，或者给参数换个名字
    - 任务的状态从 pending（排队中）开始，开始执行时变成 running，结束时是 completed、failed 或 cancelled
    - 若任务先排进队列，提交仍可能在关闭后才返回 ID。这不保证任务会执行，也不保证关闭后还能查询它

```python
from fish_async_task import TaskManager

manager = TaskManager(instance_key="demo")
task_id = manager.submit_task(pow, 2, 10)
manager.submit_task(print, "紧急", priority=1)  # 数字越小越先执行
# 排队的位置满了时最多等 5 秒；等不到就抛 TaskQueueFullError
manager.submit_task(pow, 3, 5, block=True, timeout=5)
print(manager.get_task_result(task_id, timeout=5))  # 1024
```

### `get_task_status`

```text
get_task_status(task_id: str) -> Optional[TaskStatusDict]
```

查任务此刻的状态，不等待；查不到时返回 None

返回的状态字典按任务所处的阶段带有不同的字段：排队中只有 `status` 和 `submit_time`，开始执行后多出 `start_time`，结束后多出 `end_time`；成功时有 `result`（任务返回 `None` 时没有这个字段），出错时有 `error`。完整的字段说明见 `TaskStatusDict`。

可以在多个线程里同时调用。任务的状态不是每变一次就写一次，而是攒一小批一起写，所以“正在执行”要过一小会儿才查得到；很短的任务可能从 `pending` 直接变成 `completed`。

| 参数 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `task_id` | `str` | — | 任务 ID（`submit_task` 返回的字符串） |

**返回**：`Optional[TaskStatusDict]`

状态字典；任务不存在（没提交过，或者状态信息已经被清掉）时返回 None

```python
from fish_async_task import TaskManager

manager = TaskManager(instance_key="status-demo")
task_id = manager.submit_task(sorted, [3, 1, 2], reverse=True)
manager.get_task_result(task_id, timeout=5)  # 等任务跑完
status = manager.get_task_status(task_id)
print(status["status"])  # completed
print(status["result"])  # [3, 2, 1]
```

### `clear_task_status`

```text
clear_task_status(task_id: Optional[str] = None) -> None
```

清除任务的状态信息：一个任务的，或者全部的

可以在多个线程里同时调用。清除只动状态信息，不影响任务本身：还在执行的任务照常执行；已经取消、还没开始执行的任务，之后也不会被执行。

清除之后 `get_task_status` 查不到这个任务。已经结束的任务就此查不到，`get_task_result`、`get_future`、`wait` 传它的 ID 会抛 `ValueError`。

任务还在执行时清除，信息不会一直空着：任务结束时会重新写入一份状态信息（有状态和起止时间，没有提交时间）。想彻底清掉某个任务的，等它跑完再清除。

| 参数 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `task_id` | `Optional[str]` | `None` | 要清除的任务 ID；`None` 表示清除全部任务的状态信息 |

```python
from fish_async_task import TaskManager

manager = TaskManager(instance_key="clear-demo")
task_id = manager.submit_task(abs, -1)
manager.get_task_result(task_id, timeout=5)

manager.clear_task_status(task_id)
print(manager.get_task_status(task_id))  # None
```

### `get_cancel_event`

```text
get_cancel_event(task_id: str) -> Optional[threading.Event]
```

取任务的“该停了”信号；没设置 `TASK_TIMEOUT` 时返回 None

设置了 `TASK_TIMEOUT` 之后，到了时间：等待的一方收到 `TimeoutError`，任务这边拿到的是一个被触发的 Event。线程没法从外面强行停掉，任务要在自己的循环里看一眼这个信号，发现生效了就尽快退出：

```python no-run
# no-run: 任务函数里面的片段；完整示例见文档的“取消与超时”一页
ev = manager.get_cancel_event(current_task_id.get())
if ev is not None and ev.is_set():
    return  # 时间到了，不再继续，尽早退出
```

到了时间时：等待的一方收到 `TimeoutError`，任务的状态变成 failed（错误信息是执行超时），任务之后才给出的返回值被丢掉。`TASK_TIMEOUT` 是在创建任务池时读取的，要先设置再创建任务池；完整写法见文档的“取消与超时”一页。

| 参数 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `task_id` | `str` | — | 任务 ID（`submit_task` 返回的字符串；在任务函数里用 `current_task_id.get()` 取） |

**返回**：`Optional[threading.Event]`

设置了 `TASK_TIMEOUT`、任务存在且还没结束时，返回那个信号（同一个任务多次调用，拿到的是同一个）；其他情况返回 None

### `get_future`

```text
get_future(task_id: str) -> TaskFuture
```

拿一个和标准库 `concurrent.futures.Future` 用法相同的对象，用它等结果、取异常、挂回调

任务一跑完，结果就送进这个对象，`result()` 不用反复去问。任务跑完之前多次调用，拿到的都是同一个对象。它的 `cancel()` 做的就是 `cancel_task`：还没开始的任务取消成功，并保证不会执行；已经在跑或已经结束的返回 False。

| 参数 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `task_id` | `str` | — | 任务 ID（`submit_task` 返回的字符串） |

**返回**：`TaskFuture`

可以直接交给 `concurrent.futures` 的 `wait`、`as_completed` 等函数使用

**抛出**

- `ValueError`：任务不存在（没提交过，或者状态信息已经被清掉）

!!! note
    - 任务失败时，`result()` 再抛任务自己的异常，`exception()` 返回它
    - 任务跑完之前 `running()` 一直是 False；想知道任务是不是正在执行，用 `get_task_status`
    - 关闭任务池时还没开始的任务会被取消：关闭前已经在等它的代码会收到 `CancelledError`（这个对象进入已取消状态）。已经在执行的任务不受影响，仍会给出结果

### `wait`

```text
wait(task_ids: Iterable[str], timeout: Optional[float] = None, return_when: str = 'ALL_COMPLETED') -> Tuple[Set[str], Set[str]]
```

一次等一批任务跑完，返回（已完成的 ID，没完成的 ID）两组

用法和 `concurrent.futures.wait` 一样，只是传入的是任务 ID。已取消的任务算已完成；任务池关闭时还没开始的任务也算已完成，取结果会抛 `CancelledError`。任务一跑完立刻返回，不用反复去问。这里只负责等，不替你取结果：取结果用 `get_task_result` 或 `get_future().result()`。

| 参数 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `task_ids` | `Iterable[str]` | — | 任务 ID 的列表（任何可以遍历的对象），重复的 ID 自动去掉 |
| `timeout` | `Optional[float]` | `None` | 最多等多少秒，None 表示一直等到满足返回条件。到了时间还没满足，直接返回当时的结果，不报错 |
| `return_when` | `str` | `'ALL_COMPLETED'` | 什么时候返回，和 `concurrent.futures.wait` 一样：`"ALL_COMPLETED"`（默认）等全部跑完；`"FIRST_COMPLETED"` 有一个跑完就返回；`"FIRST_EXCEPTION"` 有一个失败就返回，都没失败就等全部跑完 |

**返回**：`Tuple[Set[str], Set[str]]`

(`done`, `not_done`)，两组加起来就是去重后的全部输入

**抛出**

- `ValueError`：有不认识的 ID（没提交过，或者状态信息已经被清掉）

### `as_completed`

```text
as_completed(task_ids: Iterable[str], timeout: Optional[float] = None) -> Iterator[str]
```

谁先跑完，先给出谁的 ID

用法和 `concurrent.futures.as_completed` 一样，只是传入的是任务 ID。任务一跑完就给出，不等下一次状态写入。ID 是不是存在，要到开始遍历时才检查：传入的 ID 里有不认识的，那时才会抛出。

| 参数 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `task_ids` | `Iterable[str]` | — | 任务 ID 的列表（任何可以遍历的对象），重复的 ID 自动去掉 |
| `timeout` | `Optional[float]` | `None` | 最多等多少秒，None 表示不限时。到了时间还有任务没跑完就抛 `TimeoutError`，之前已经给出的 ID 不受影响 |

**产出**：`str`

Iterator[str]: 按跑完的先后给出的任务 ID。取结果用 `get_task_result` 或 `get_future().result()`

**抛出**

- `ValueError`：有不认识的 ID（开始遍历时抛出）
- `TimeoutError`：到了 `timeout` 还有任务没跑完

### `get_task_result`

```text
get_task_result(task_id: str, timeout: Optional[float] = None, poll_interval: float = 0.05) -> Any
```

等任务跑完，返回它的结果

任务还没跑完就等，跑完立刻返回。可以在多个线程里同时等同一个任务。

| 参数 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `task_id` | `str` | — | 任务 ID（`submit_task` 返回的字符串） |
| `timeout` | `Optional[float]` | `None` | 最多等多少秒，None 表示一直等到任务跑完 |
| `poll_interval` | `float` | `0.05` | 已经不起作用，只是为了兼容才保留（仍然要求大于 0） |

**返回**：`Any`

任务函数的返回值

**抛出**

- `ValueError`：任务不存在（没提交过，或者状态信息已经被清掉）
- `TimeoutError`：等了 `timeout` 这么久任务还没跑完。任务本身不受影响，继续在跑
- `CancelledError`：任务已经被 `cancel_task` 取消，或者任务池关闭时它还没开始。可以单独捕获 `concurrent.futures.CancelledError`，把取消和其他错误分开处理
- `BaseException`：任务失败时，再抛任务函数抛出的原始异常
- `RuntimeError`：任务失败了，但拿不到原始的异常对象：它已经被清掉，或者任务是因为 `KeyboardInterrupt` 而中断的

!!! note
    任务函数自己抛出 `TimeoutError` 或 `CancelledError` 时，这里也是原样再抛，和“等不下去了”“任务被取消”时抛的是同一种异常；想区分，让任务函数换一种异常

### `cancel_task`

```text
cancel_task(task_id: str) -> bool
```

取消还没开始执行的任务，返回是否取消成功

用法和 `concurrent.futures.Future.cancel()` 一样：

- 任务还在排队：立刻取消，并保证它不会被执行，返回 True
- 任务已经开始执行、已经结束，或者 ID 不认识：返回 False，什么都不做

线程没法从外面强行停掉，所以已经在运行的任务取消不了。返回 False 只说明后台线程已经把这个任务拿去处理了（或者任务已经结束），不是说它此刻一定正在执行。

取消成功之后再清除它的状态信息（`clear_task_status`）不影响取消，这个任务之后也不会被执行。

| 参数 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `task_id` | `str` | — | 任务 ID（`submit_task` 返回的字符串） |

**返回**：`bool`

任务是否被取消成功

!!! note
    已取消的任务用 `get_task_result` 取结果会抛 `concurrent.futures.CancelledError`；它的状态是 "cancelled"

### `shutdown`

```text
shutdown() -> None
```

关闭任务池：不再接收任务，等后台线程退出，清空所有任务的状态信息

关闭之后：

- `submit_task` 抛 `RuntimeError`
- `get_task_status` 返回 None，`get_task_result` 抛 `ValueError`
- 还在排队的任务不会被执行；正在等它们结果的调用方会收到 `CancelledError`。正在运行的任务最多再等 2 秒左右（`DEFAULT_THREAD_JOIN_TIMEOUT`），还没跑完的不再等，让它在后台自己跑完，之后给出的结果被丢掉

可以重复调用，只有第一次生效。已经关闭的任务池不能重新打开，想重头来得先 `destroy_instance`。用在 `with` 语句里时，离开 `with` 块会自动调用它。

!!! note
    - 关闭先于入队时拒绝提交；已经排进队列的任务仍按上述规则处理
    - 用同一个 `instance_key` 拿到的都是这个任务池，关闭它会影响到所有用到它的地方

### `destroy_instance`

```text
destroy_instance(instance_key: str = 'default') -> bool
```

销毁一个任务池：它还在运行的话先关闭，然后把它移除

之后用同一个名字再取，会得到一个全新的任务池。

| 参数 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `instance_key` | `str` | `'default'` | 任务池的名字，默认为 "default" |

**返回**：`bool`

任务池存在并被销毁返回 True，不存在返回 False

```python
from fish_async_task import TaskManager

manager = TaskManager(instance_key="order")
print(TaskManager.destroy_instance("order"))  # True
print(TaskManager.destroy_instance("order"))  # False：上一步已经销毁
# 销毁之后，同一个名字会得到一个全新的任务池
print(TaskManager(instance_key="order") is manager)  # False
```

!!! note
    - 销毁之后，用同一个 `instance_key` 会得到一个全新的任务池
    - 任务池还在运行时，会先调用 `shutdown()`
    - 可以在多个线程里同时调用

## 用在 with 语句里

进入 `with` 块时返回任务池本身；离开时自动调用 `shutdown()`

离开 `with` 块就关闭了这个名字对应的任务池。之后用同一个名字再取，拿到的还是这个已经关闭的，提交会被拒绝；想重头来得先 `destroy_instance`。

```python
from fish_async_task import TaskManager

with TaskManager(instance_key="report") as manager:
    manager.submit_task(len, [1, 2, 3])

try:
    manager.submit_task(len, [1])
except RuntimeError as e:
    print(e)  # cannot submit tasks after shutdown
```
