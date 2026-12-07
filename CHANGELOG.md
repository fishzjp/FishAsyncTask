# 更新日志

每个版本的改动记录在这里。

## [Unreleased]

### 新增

- `get_task_result(task_id, timeout=None)`：等任务跑完并返回它的结果。任务不存在抛 `ValueError`；等到 `timeout` 还没跑完抛 `TimeoutError`，任务本身不受影响
- `cancel_task(task_id)`：取消还没开始执行的任务，返回是否取消成功。用法和标准库的 `Future.cancel()` 一样：任务还在排队就取消，并保证它不会被执行；已经开始执行、已经结束，或者 ID 不认识，就什么都不做。已取消的任务用 `get_task_result` 取结果会抛 `concurrent.futures.CancelledError`
- `get_future(task_id)`：拿一个和标准库 `concurrent.futures.Future` 用法相同的对象，可以用 `result()`、`exception()`、`add_done_callback()`，也能直接交给标准库的 `wait`、`as_completed`。任务一跑完，等它的代码立刻返回，不用反复查询。对应的 `TaskFuture` 类也从包的顶层导出
  - 它的 `cancel()` 做的就是 `cancel_task`，返回值相同
  - 任务失败时，`result()` 再抛任务自己的异常。只有错误信息、没有原始异常对象的任务（比如被 `KeyboardInterrupt` 中断的），抛 `RuntimeError`
  - 已知情况：任务跑完之前 `running()` 一直是 `False`，想知道任务是不是正在执行，用 `get_task_status`；`shutdown()` 时还在排队、之后不会再执行的任务，它对应的对象一直不会有结果（和 `ThreadPoolExecutor.shutdown()` 的默认行为一样）
- `wait(task_ids, timeout=None, return_when="ALL_COMPLETED")`：一次等一批任务，返回“已完成的 ID”和“没完成的 ID”两组。可以等全部跑完，也可以有一个跑完就返回（`"FIRST_COMPLETED"`），或者有一个失败就返回（`"FIRST_EXCEPTION"`）。已取消的任务算已完成。到了 `timeout` 还没等齐不报错，直接返回当时的结果。重复的 ID 自动去掉；遇到不认识的 ID 抛 `ValueError`
- `as_completed(task_ids, timeout=None)`：谁先跑完，先给出谁的 ID。到了 `timeout` 还有没跑完的，抛 `TimeoutError`
- `submit_task` 新增 `priority` 参数：数字小的先执行，默认 5。此前 README 里写了这个用法，但实际上 `priority` 会被当成任务函数的参数传过去，不起作用
- `get_cancel_event(task_id)` 和 `current_task_id`：配合环境变量 `TASK_TIMEOUT` 使用。设置了超时时间后，任务函数里用 `current_task_id.get()` 拿到自己的任务 ID，再用 `get_cancel_event` 拿到一个“该停了”的信号，发现它生效就尽快退出。没设置 `TASK_TIMEOUT`，或者任务不存在时，返回 `None`
- `is_rust_available()`：返回这个库的核心用的是 Rust 那份实现，还是纯 Python 那份。它从包的顶层导出，此前只能从内部模块导入
- `TaskManager` 可以用在 `with` 语句里，离开 `with` 块时自动调用 `shutdown()`
- `CancellationManager.get_task(task_id)`：按任务 ID 取回已注册的 `CancellableTask` 对象

### 行为变化

- `shutdown()` 之后再提交任务会抛 `RuntimeError`，和 `ThreadPoolExecutor` 一样；查状态返回 `None`。此前任务会被收下，但没有任何线程去执行它，状态一直停在“排队中”。已知情况：和 `shutdown()` 同时发生的提交，极小概率被收下却没有线程执行、也查不到状态；先提交、后关闭的正常顺序不受影响
- 任务失败时，`get_task_result` 再抛任务函数抛出的原始异常，类型和错误信息都不变；此前统一抛 `RuntimeError`。靠捕获 `RuntimeError` 判断任务失败的代码，要改成捕获具体的异常类型或 `Exception`。原来的异常对象已经被清理掉时，仍然抛 `RuntimeError`
- `get_task_result` 等结果的方式变了：任务一跑完立刻返回，不再每隔一段时间查一次。返回之前会先把任务最后的状态写完，所以它返回之后马上查状态，看到的一定是最终状态。原来的 `poll_interval` 参数还保留着，但已经不起作用
- `priority` 现在是 `submit_task` 自己的参数，不会再传给任务函数。任务函数如果有同名的参数，需要换个名字
- 排队顺序从“先提交的先执行”变成按优先级执行；优先级相同的，大致先提交的先执行
- 自动加减线程多了一条规则：排队的都是很短的纯 Python 任务时，不再一个劲地加线程。此前这种情况下线程会越加越多，反而更慢
  - 做法是先只加 1 个线程试试：发现线程之间在互相抢、并没有更快，就不再加，并把多开的那个收回去；发现加了有用（比如任务大部分时间在等网络、读写文件），就照常按排队的数量加
  - 已知情况：极短的纯 Python 任务有时判断不出来，这时会按原来的方式加线程；常驻线程数设成大于 1 时，这个判断不可靠
- `TaskManager.task_queue` 的类型从 `queue.Queue` 变成 `TaskChannel`。常用的方法（`get`、`put`、`put_nowait`、`qsize`、`empty`、`full`、`task_done`）都还在；用 `isinstance(tm.task_queue, queue.Queue)` 做判断的代码要改

### 修复

- 任务刚结束就清除它的状态信息，清掉的记录可能又冒出来：任务最后的状态更新还没写入，清除之后才写入，把刚清掉的记录写了回来。现在清除前会先把这些更新写完
- 取消排队中的任务后，状态信息里丢了提交时间
- 任务池空闲时，`shutdown()` 固定要多等 1 秒左右；现在立刻返回
- 关闭任务池时，还在运行的任务跑完后，会把状态写回已经清空的状态表，关闭之后又能查到它。现在关闭之后迟到的状态一律丢弃
- 取消成功之后、任务还没被线程取走时，如果清除了状态信息，已取消的任务会被执行；现在不会了
- 任务函数抛出 `SystemExit` 这类 `BaseException` 的子类时，后台线程会悄悄退出，任务的状态永远停在“执行中”，等它的代码永远不返回；只留 1 个后台线程时，整个任务池都不能再用。现在按“任务失败”处理，线程照常工作。任务函数自己抛出 `KeyboardInterrupt` 时的情况没有变：状态记为失败，`get_task_result` 抛 `RuntimeError`
- 设置了 `TASK_TIMEOUT` 时，上面这类失败会被吞掉：任务被记成成功、结果为 `None`。现在同样记为失败，并再抛原来的异常
- `cancel_task` 和后台线程取任务恰好同时发生时，可能抛 `KeyError`
- Rust 优先级队列在排队位置满了时，`put(block=True)` 不等待，直接放进去，排队上限不起作用；现在会等待，并且支持 `timeout`
- 纯 Python 优先级队列的 `put` / `get` 在等待和超时的处理上有错
- Rust 优先级队列里有一个只增不减的字典，存在内存泄漏
- `TaskDependencyManager.get_ready_tasks()` 在特定的嵌套调用下会卡死
- `check_cancelled_periodically` 会一直循环，卡住调用它的代码；现在立刻返回检查结果
- 任务通道的“空”“满”异常统一成标准库的 `queue.Empty` / `queue.Full`。`submit_task` 抛的仍然是 `TaskQueueFullError`，它不是 `queue.Full` 的子类

### 性能

- 任务执行过程中少了两处多余的处理：取消任务时的记录方式更简单，不再加锁；任务完成时，如果没人在等它的结果，不再做后续处理。行为没有变化

### 文档

- 文档迁到新的站点：新增用户指南、示例、常见问题，以及由代码里的说明自动生成的 API 参考
- README 和文档改用大白话，不再用只有开发者才懂的说法；中文段落不再按宽度硬换行（硬换行在页面上会多出空格）
- README 和文档里的 Python 代码块现在都有测试：每一页的代码块按顺序拼成一个脚本，实际运行一遍，文档和代码对不上时测试失败
- README 按当前的用法重写。删掉了没有真正接入的功能介绍（任务依赖、配置自动重新加载、性能监控、资源管理）；更正了“任务失败抛 `RuntimeError`”（实际是再抛任务自己的异常）和“队列满时抛什么异常”；安装一节列出有现成安装包的平台
- 更正 `cancel_task` 的说明：此前写成“任务刚被线程取走、状态还没更新时取消，可能返回 `True` 但任务实际执行了”，与实际不符。`cancel_task` 返回 `True` 的任务一定不会执行
- 全面修正文档里和实际用法不符的示例：删掉不存在的创建参数（`min_workers`、`max_workers`、`queue_size` 等，实际只有 `instance_key`）以及并不存在的方法，`args=` / `kwargs=` 的写法也一并删掉；配置文档改成描述真实存在的环境变量
- 修正 README 里和自己的测试结果对不上的性能数字
- 撤回 `0.3.0` 里“内存占用节省约 100%”的说法：测量工具只统计了 Python 这边的内存，这个对比不成立
- `0.3.0` 的性能表格已移除：其中的数字无法在当前版本上复核
- 不再把开发过程的文档放进公开仓库

### 移除

- `TaskExecutor.cleanup_timed_out_tasks`：没有任何地方用到的多余方法，超时任务的记录本来就会自动清理

## [0.3.1] - 2026-03-05

### 新增

- 完整的跨平台安装包支持（Linux、macOS、Windows）
- 自动发布流程
- 冒烟测试：快速验证核心功能

### 优化

- 发布流程只跑冒烟测试，加快构建速度
- 文档链接更新到 GitHub Pages

### 修复

- 修复 CI 工作流中的路径配置问题
- 修复 Windows 平台 patchelf 安装问题
- 修复 README.md 中的导入示例错误

## [0.3.0] - 2026-03-05

### 重大变更

- 记录任务状态和安排任务先后这两部分，默认改用 Rust 实现，装不上时自动退回纯 Python
- 核心功能模块化
- 新增优先级队列

### 性能提升

- 这两部分改用 Rust 实现后，比纯 Python 实现快。具体的对比数字已从本文件移除，原因见“未发布”一节的文档部分

## [0.2.3] - 2026-03-04

### 修复

- 修复 PriorityTaskManager 的 submit_task 签名问题
- 修复任务结果传播问题
- 修复 args 和 kwargs 参数处理
