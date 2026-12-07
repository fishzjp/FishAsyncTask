# 状态信息与配置

## 任务的状态信息

每个任务都有一份状态信息，`get_task_status` 读的就是它。它不会一直留着：

- 任务结束（成功、出错或被取消）后默认保留 **1 小时**
- 总数默认最多 **1 万条**，超出了就清理最旧的
- 后台每 **5 分钟**清理一次过期的和超出的

所以“1 万条”不是硬性的上限：两次清理之间可能暂时超出。状态信息被清掉之后，`get_task_status` 返回 `None`，`get_task_result` 抛 `ValueError`。

想自己清，用 `clear_task_status`：

```python
from fish_async_task import TaskManager

manager = TaskManager(instance_key="records")

task_id = manager.submit_task(abs, -1)
manager.wait([task_id])
manager.clear_task_status(task_id)  # 清掉这一个任务的
print(manager.get_task_status(task_id))  # None

other = manager.submit_task(abs, -2)
manager.wait([other])
manager.clear_task_status()  # 不传参数：全部清掉
print(manager.get_task_status(other))  # None
```

清除不影响正在执行的任务，也不影响已经取消的排队任务（它们照常不会被执行）。任务还在执行时清除，等它结束后状态信息会重新出现，所以想彻底清掉某个任务的，等它跑完再清。

## 环境变量

下面的变量是在**创建任务池时**读取的，要先设置，再创建任务池。

| 变量 | 含义 | 默认值 | 有效范围 |
| --- | --- | --- | --- |
| `TASK_STATUS_TTL` | 任务结束后，状态信息保留多少秒 | `3600` | 1 – 86400 |
| `MAX_TASK_STATUS_COUNT` | 状态信息最多保留多少条 | `10000` | 1 – 1000000 |
| `TASK_CLEANUP_INTERVAL` | 每隔多少秒清理一次 | `300` | 1 – 3600 |
| `TASK_TIMEOUT` | 任务跑了多少秒后算超时；不会强行停止任务 | 不超时 | 不超过 86400 |

格式不对或小于最小值时用默认值，超过上限时按上限算，这两种情况都会记一条警告日志。`TASK_TIMEOUT` 填了无法解析的值或不大于 0 的数时，当作不超时。

```python
import os

from fish_async_task import TaskManager

os.environ["TASK_STATUS_TTL"] = "60"
os.environ["TASK_TIMEOUT"] = "30"

manager = TaskManager(instance_key="configured")
print(manager.task_status_ttl, manager.task_timeout)  # 60 30.0
manager.shutdown()
```

## 通过继承改默认值

每个默认值都是 `TaskManager` 的一个属性。写一个子类、在子类里改掉它，默认值就变了。环境变量优先于子类里的值。

```python
class ShortRetention(TaskManager):
    DEFAULT_TASK_STATUS_TTL = 120  # 默认保留 2 分钟
    DEFAULT_CLEANUP_INTERVAL = 60


manager = ShortRetention(instance_key="short")
print(manager.task_status_ttl)  # 60：环境变量 TASK_STATUS_TTL 仍然优先
manager.shutdown()

del os.environ["TASK_STATUS_TTL"]
manager = ShortRetention(instance_key="short-2")
print(manager.task_status_ttl)  # 120：没设环境变量时用子类的值
manager.shutdown()
```

全部属性见 [API 参考里的 TaskManager](../api/task-manager.md#taskmanager)。

## 调整自动加减线程的变量

后台线程从 1 个起步，忙了自动加，闲了自动减。下面这些变量用来调整什么时候加、什么时候减，一般不需要动：

| 变量 | 含义 | 默认值 |
| --- | --- | --- |
| `ADAPTIVE_WORKER_ENABLED` | 是否自动加减线程 | `True` |
| `WORKER_QUEUE_THRESHOLD_HIGH` | 排队任务超过这个数就算忙不过来，会加线程 | `100` |
| `WORKER_QUEUE_THRESHOLD_LOW` | 排队任务少于这个数就算空闲 | `10` |
| `WORKER_CPU_THRESHOLD` | CPU 使用率低于它、并且排着队里有任务时，也会加线程 | `0.8` |
| `WORKER_SCALE_UP_COOLDOWN` | 两次加线程之间至少隔多少秒 | `5.0` |
| `WORKER_SCALE_DOWN_COOLDOWN` | 两次减线程之间至少隔多少秒 | `30.0` |

排队任务特别多的时候，不受“至少隔多少秒”的限制，好让突然涌进来的任务及时有线程处理。
