# 取结果与等待

提交任务后拿到的是任务 ID。这一页讲怎么用这个 ID 等结果、查状态、一次等一批。

本页的例子都用下面这个任务池：

```python
import time

from fish_async_task import TaskManager

manager = TaskManager(instance_key="results")
```

## 等一个任务：get_task_result

```python
task_id = manager.submit_task(pow, 3, 3)
print(manager.get_task_result(task_id))  # 27
```

`get_task_result` 会等任务跑完，然后返回函数的返回值。任务已经跑完的话，它立刻返回。

### 等不及了：timeout

```python
slow = manager.submit_task(time.sleep, 0.5)
try:
    manager.get_task_result(slow, timeout=0.05)
except TimeoutError:  # 只是不等了，任务照常在跑
    print("还没完成")
print(manager.get_task_result(slow))  # None：等它跑完，sleep 没有返回值
```

`timeout` 只管等的一方：到点没等到就先返回，任务本身不受影响，之后还可以接着等。

### 任务出错了：异常原样再抛一次

```python
def divide(a, b):
    return a / b


failed = manager.submit_task(divide, 1, 0)
try:
    manager.get_task_result(failed)
except ZeroDivisionError as exc:  # 任务里抛的异常，这里原样再抛一次
    print(f"任务失败：{exc!r}")
```

任务函数抛什么，`get_task_result` 就再抛什么，类型和错误信息都不变，和标准库 `Future.result()` 的做法一样。所以判断任务失败，要捕获具体的异常类型或者 `Exception`，不要靠捕获 `RuntimeError`。

## 查状态：get_task_status

`get_task_status` 不等，立刻返回任务此刻的状态。任务不存在时（没提交过，或者它的状态信息已经被清掉）返回 `None`。

```python
done = manager.submit_task(lambda: {"ok": True})
manager.wait([done])  # wait 在下一节讲；这里只是等它跑完

status = manager.get_task_status(done)
print(status["status"], status["result"])  # completed {'ok': True}
print(sorted(status))  # ['end_time', 'result', 'start_time', 'status', 'submit_time']
```

不同状态下有哪些字段：

| 状态 | 字段 |
| --- | --- |
| `pending`（排队中） | `status`、`submit_time` |
| `running`（执行中） | 再加 `start_time` |
| `completed`（成功） | 再加 `end_time`；返回值不是 `None` 时还有 `result` |
| `failed`（出错） | 再加 `end_time`、`error`（错误信息） |
| `cancelled`（已取消） | `status`、`submit_time`、`end_time` |

时间字段都是 Unix 时间戳。注意任务返回 `None` 时**没有** `result` 这个字段，用 `status.get("result")` 取更稳妥。

任务的状态不是每变一次就写一次，而是攒一小批一起写。所以“正在执行”要过一小会儿才查得到；很短的任务可能从 `pending` 直接变成 `completed`，查不到 `running`。

## 一次等一批：wait 和 as_completed

```python
task_ids = [manager.submit_task(abs, i - 2) for i in range(5)]

done, not_done = manager.wait(task_ids, timeout=10)
print(len(done), len(not_done))  # 5 0

for task_id in manager.as_completed(task_ids, timeout=10):  # 谁先跑完，先给出谁
    print(task_id, manager.get_task_result(task_id))
```

用法和 `concurrent.futures` 里的同名函数一样，只是传的是任务 ID：

- `wait(task_ids, timeout=None, return_when="ALL_COMPLETED")`：返回“已完成的 ID”和“没完成的 ID”两组。等到 `timeout` 还没等齐也不报错，直接返回当时的结果。`return_when` 还可以设成 `"FIRST_COMPLETED"`（有一个完成就返回）或 `"FIRST_EXCEPTION"`（有一个失败就返回；都没失败就等全部完成）。已取消的任务算已完成
- `as_completed(task_ids, timeout=None)`：谁先跑完，先给出谁的 ID。等到 `timeout` 还有没跑完的，抛 `TimeoutError`；之前已经给出的不受影响
- 这两个方法只负责“等”，不替你取结果。重复的 ID 会自动去掉；一个 ID 都不传，就什么都不返回；遇到不认识的 ID 抛 `ValueError`（`as_completed` 是在开始遍历时才抛）

## 想用标准库的 Future：get_future

手上的代码只认 `concurrent.futures.Future` 对象时，可以用 `get_future` 拿一个用法相同的对象：

```python
future = manager.get_future(task_ids[0])  # concurrent.futures.Future 的子类
print(future.done(), future.result())  # True 2
print(future.task_id == task_ids[0])  # True

callbacks = []
future.add_done_callback(lambda f: callbacks.append(f.result()))
print(callbacks)  # [2]：任务已经结束，回调立即在当前线程执行
```

任务一跑完，结果就送进这个对象，`result()` 不用反复去问。任务失败时，`result()` 再抛原来的异常，`exception()` 返回它。唯一的区别是 `cancel()`：它做的是取消还没开始的任务，见[取消与超时](cancel.md)。

```python
manager.shutdown()
```
