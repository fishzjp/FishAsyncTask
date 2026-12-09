<!-- 本页由 scripts/gen_api_docs.py 从 docstring 生成，不要手改；改 docstring 后重新生成 -->


# TaskFuture

和标准库 `concurrent.futures.Future` 用法相同的对象，由 `TaskManager.get_future` 返回

用它等结果（`result`）、取异常（`exception`）、挂完成回调（`add_done_callback`），用法和标准库的 `Future` 一样，也可以直接交给 `concurrent.futures` 的 `wait`、`as_completed`。唯一的区别是 `cancel()`：它做的是 `TaskManager.cancel_task`，排队中的任务取消后保证不会被执行。

关闭任务池时还没开始的任务会被取消：关闭前已经在等它的代码会收到 `CancelledError`（这个对象进入已取消状态）。已经在执行的任务不受影响，仍会给出结果。

## 类属性

| 属性 | 值 | 说明 |
| --- | --- | --- |
| `task_id` | `str` | 对应的任务 ID |

## 方法

### `cancel`

```text
cancel() -> bool
```

取消还没开始执行的任务，返回是否取消成功

做的就是 `TaskManager.cancel_task`：还在排队的任务取消成功，并保证不会执行，返回 True；已经在运行或已经结束的返回 False
