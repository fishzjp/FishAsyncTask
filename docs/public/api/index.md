<!-- 本页由 scripts/gen_api_docs.py 从 docstring 生成，不要手改；改 docstring 后重新生成 -->


# API 参考

让函数在后台运行的 Python 库

把一个函数交给 `TaskManager`，它马上还给你一个任务 ID，函数在后台去跑；之后凭这个 ID 查进度、取结果、取消任务，在程序的任何地方都行。

记录任务状态和安排任务先后这两部分用 Rust 写；装不上 Rust 扩展时自动换成纯 Python 的实现，用法完全一样。

这里查的是公开接口的参数、返回值和会抛出的异常。想了解怎么用，看用户指南。

## 类

- [`TaskManager`](task-manager.md#taskmanager)：一个后台任务池
- [`TaskFuture`](task-future.md#taskfuture)：和标准库 `concurrent.futures.Future` 用法相同的对象，由 `TaskManager.get_future` 返回

## 模块级

### `TaskQueueFullError`

排队的位置满了、任务没能提交时，由 `submit_task` 抛出

默认情况下队列满了立刻抛出；`block=True` 时等到 `timeout` 还没等到位置，也抛出它。它不是 `queue.Full` 的子类。

### `current_task_id`

```text
current_task_id: ContextVar[Optional[str]]
```

任务函数里用它拿到自己的任务 ID，配合 `TaskManager.get_cancel_event` 在超时后退出

只有设置了 `TASK_TIMEOUT`、并且在任务函数里调用，`current_task_id.get()` 才有值，它等于 `submit_task` 返回的那个 ID。没设置超时，或者在任务外面（包括任务结束之后）调用，得到的是 None。

### `is_rust_available`

```text
is_rust_available() -> bool
```

这个库的核心用的是哪一份实现

True 表示用的是 Rust 那份，False 表示装不上、自动换成了纯 Python 那份；两种情况用法完全一样。想在安装后确认一下，在解释器里调用它即可

## 状态字典

### `TaskStatus`

```text
TaskStatus = Literal['pending', 'running', 'completed', 'failed', 'cancelled']
```

任务状态：排队中、执行中、已完成、失败、已取消

### `TaskStatusDict`

`get_task_status` 返回的任务状态字典

所有字段都是可选的，不同状态的任务带有的字段不同：

- pending: `status`、`submit_time`
- running: `status`、`submit_time`、`start_time`
- completed: `status`、`submit_time`、`start_time`、`end_time`；任务返回值不是 `None` 时还有 `result`
- failed: `status`、`submit_time`、`start_time`、`end_time`、`error`
- cancelled: `status`、`submit_time`、`end_time`

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `status` | `Optional[TaskStatus]` | 任务状态 |
| `submit_time` | `Optional[float]` | 提交时间（Unix 时间戳） |
| `start_time` | `Optional[float]` | 开始执行的时间（Unix 时间戳） |
| `end_time` | `Optional[float]` | 结束时间（Unix 时间戳）：完成、失败或取消的时刻 |
| `result` | `Optional[Any]` | 任务的返回值；任务返回 None 时没有这个字段 |
| `error` | `Optional[str]` | 错误消息字符串，仅失败时有 |
| `worker_id` | `Optional[str]` | 执行任务的工作线程标识；预留字段，当前实现不写入 |
