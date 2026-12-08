# 还没用起来的几个类

安装包里还带着下面几个类。它们**和 `TaskManager` 没有连在一起**：你交给 `TaskManager` 的任务，不会自动用上它们；文档和例子里也用不到。列在这里只是为了说明它们存在。

## 清单

| 类 | 从哪里导入 | 是做什么的 |
| --- | --- | --- |
| `TaskDependencyManager` | `fish_async_task.performance` | 记录任务之间的先后依赖，查询一个任务的前置任务做完没有 |
| `SystemHealthMonitor` | `fish_async_task.performance` | 登记几项健康检查，按阈值汇总出一个总体状态 |
| `TaskResourceManager` | `fish_async_task.performance` | 给任务登记要用的资源（文件、连接等），任务结束后统一清理 |
| `TaskCancellationManager` | `fish_async_task.performance.task_cancellation` | 用“取消信号”让函数自己退出 |
| `HotReloadConfig` | `fish_async_task.config` | 带缓存的配置读取器，可以登记取值方法并重新加载 |

`fish_async_task.performance` 里另有一些更底层的东西，是 `TaskManager` 内部用的，不作为对外的接口。

## 用之前要知道

- **不保证稳定**。这些类是早期版本留下来的，测试覆盖不全，接口可能变，也可能被删掉
- **要自己动手接**。想让任务登记依赖或资源，得在任务函数里自己调用它们
- **取消和超时请用 `TaskManager` 自带的**：取消排队中的任务用 [`cancel_task`](../api/task-manager.md#cancel_task)，让任务到时间自己退出用 [`get_cancel_event`](../api/task-manager.md#get_cancel_event)。它们和 `TaskCancellationManager` 不是一回事
- **自动加减线程不需要额外设置**。`TaskManager` 默认就会，见[状态信息与配置](../guide/config.md)
