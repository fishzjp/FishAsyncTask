# 一次处理一批数据

把一批数据分给后台任务去处理，谁先跑完先收谁的结果，失败的单独挑出来。

```python
import logging
import time

from fish_async_task import TaskManager

logging.getLogger("fish_async_task").setLevel(logging.CRITICAL)  # 示例里不打印失败任务的日志


def process(item):
    """模拟处理一条数据：偶尔失败"""
    time.sleep(0.01)
    if item % 7 == 3:
        raise ValueError(f"{item} 处理失败")
    return item * 2


manager = TaskManager(instance_key="batch")

items = list(range(50))
task_ids = {manager.submit_task(process, item): item for item in items}  # 任务 ID → 原始数据

results, failures = {}, {}
for index, task_id in enumerate(manager.as_completed(task_ids, timeout=30), start=1):
    item = task_ids[task_id]
    try:
        results[item] = manager.get_task_result(task_id)
    except ValueError as exc:  # 任务里抛的异常，这里原样再抛一次
        failures[item] = str(exc)
    if index % 10 == 0:
        print(f"已完成 {index}/{len(items)}")

print(len(results), len(failures))  # 43 7
print(sorted(failures))  # [3, 10, 17, 24, 31, 38, 45]
print(results[5])  # 10
```

几个要点：

- **记下任务 ID 对应哪条数据**。`as_completed` 给出的只有任务 ID，想知道是哪条数据失败了，要在提交时就把对应关系存下来
- **失败单独处理**。`get_task_result` 会再抛任务里的异常，是重试、记下来还是跳过，由你的程序决定
- **给等待设个上限**。`as_completed(task_ids, timeout=30)` 到点还有任务没跑完就抛 `TimeoutError`，免得一直等下去
- **不在乎谁先谁后**，就用 `manager.wait(task_ids)` 等全部跑完，再一起取结果

数据很多时，一次全部提交可能把排队的位置占满（默认最多排 1000 个）。可以加 `block=True`，让提交的这一方等一等再提交，相当于放慢提交的速度：

```python
from fish_async_task import TaskQueueFullError


def square(item):
    return item * item


task_ids = []
for item in range(1500):  # 比排队上限还多，提交时会被卡住等位置
    try:
        task_ids.append(manager.submit_task(square, item, block=True, timeout=5))
    except TaskQueueFullError:
        print(f"等了 5 秒还是排不进去，丢弃 {item}")

done, not_done = manager.wait(task_ids, timeout=30)
print(len(done), len(not_done))  # 1500 0
manager.shutdown()
```
