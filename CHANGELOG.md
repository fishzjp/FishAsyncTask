# 更新日志

所有值得注意的项目变更都将记录在此文件中。

## [Unreleased]

### 新增
- `is_rust_available()` 从包顶层导出：返回状态存储与优先级队列是否走 Rust
  实现（`False` 时自动退回纯 Python 实现，API 不变）。此前只能从私有模块
  `fish_async_task._rust` 导入
- `TaskManager.get_cancel_event(task_id) -> Optional[threading.Event]` 与
  模块级 `current_task_id`（`ContextVar`）：协作式检查点的最小公开面。
  配置 `TASK_TIMEOUT` 后，任务函数内可取到自身 task_id 并查询其协作
  取消事件，超时到点（事件置位）时尽早退出：
  `ev = manager.get_cancel_event(current_task_id.get())`，
  `ev is not None and ev.is_set()` 即应退出。未配置超时、任务不存在或
  事件已清理时返回 `None`（不提供永不置位的占位事件）；未配置超时的
  默认执行路径下 `current_task_id.get()` 为 `None`，提交热路径零改动
- `TaskManager.get_future(task_id) -> TaskFuture`：返回任务句柄——标准库
  `concurrent.futures.Future` 的薄子类，支持 `result() / exception() /
  add_done_callback() / cancelled()`，并从包顶层导出 `TaskFuture` 供
  isinstance/注解使用。任务完成时即时唤醒等待者（事件驱动，非轮询，
  worker 完成路径同步回填）；句柄注册惰性发生——任务完成前无人请求
  句柄则全程零 Future 分配。配套：
  - `TaskFuture.cancel()` 委托 `TaskManager.cancel_task`（返回值透传），
    句柄取消与任务取消语义不分叉
  - 失败任务 `result()` 重抛原始异常；仅字符串错误的任务
    （如被中断）回退 `RuntimeError("任务 {id} 执行失败: {error}")`
  - 任务函数抛出的任何异常（含 `SystemExit` 等 `BaseException` 子类）均落
    failed 终态，句柄以原始异常回填；`KeyboardInterrupt` 例外——记录后
    继续上抛，句柄回退 `RuntimeError`；
    `future.running()` 在任务终态前恒为 False（未接线 running 态）
  - 已知边界：`shutdown()` 时仍排在队列中、永远不会执行的任务，其句柄
    保持 pending（与 `ThreadPoolExecutor.shutdown()` 的默认行为一致）
- `TaskManager.cancel_task(task_id) -> bool`：取消尚未开始执行的任务，
  语义对齐 `concurrent.futures.Future.cancel()`——待命中返回 True 并
  立即写入 cancelled 终态（worker 出队侧原子认领丢弃，保证不执行）；
  已开始执行、已进入终态或未知 ID 返回 False，无任何副作用。配套：
  - `TaskStatus` 新增 `"cancelled"` 终态，纳入 TTL 清理与容量淘汰
    （Rust 状态存储终态判定同步扩展）
  - `get_task_result` 对已取消任务抛 `concurrent.futures.CancelledError`
    （BaseException 子类——不会被 `except Exception` 捕获，
    与 `Future.result()` 口径一致）
  - 出队认领先于任何状态写入：`cancel_task` 返回 `True` 的任务不会被
    worker 执行，不受 running 状态批量刷新滞后的影响；返回 `False` 表示
    任务已被 worker 认领（即将或正在执行）或已是终态
  - 取消成功之后再清除状态记录（`clear_task_status`，单个或全部）不影响
    取消：任务在出队时照常被丢弃
- `TaskManager.wait(task_ids, timeout=None, return_when="ALL_COMPLETED")`：
  批量等待任务到达终态，返回 `(已完成ID集合, 未完成ID集合)`。事件驱动
  （基于 `get_future` 句柄委托 stdlib `concurrent.futures.wait`），
  支持 `ALL_COMPLETED / FIRST_COMPLETED / FIRST_EXCEPTION`，超时返回
  部分集不抛；重复 ID 自动去重，空输入返回空集，未知 ID 抛 `ValueError`
- `TaskManager.as_completed(task_ids, timeout=None)`：按完成顺序迭代产出
  task_id（委托 stdlib `concurrent.futures.as_completed`），超时抛
  `TimeoutError`；空输入不产出，未知 ID 抛 `ValueError`。取值仍走
  `get_task_result` / `get_future().result()`（wait 不做结果聚合）
- 取消终态的句柄回填改为两步状态机（`Future.cancel` +
  `set_running_or_notify_cancel`，复刻 TPE 出队侧落
  `CANCELLED_AND_NOTIFIED`）：此前裸 `cancel` 停在 `CANCELLED` 态，
  stdlib `wait`/`as_completed` 不会将其计入 done（stdlib 按状态分区、
  与其 docstring 矛盾的实现细节）；`cancelled()`/`result()` 抛
  `CancelledError`/`running()` 恒 False 等语义不变
- `submit_task` 新增 `priority` 关键字参数，优先级队列正式接入主流程
  （此前 README 已宣传该用法，但 `priority` 实际会被透传给任务函数，
  不产生任何调度效果）
- `TaskManager.get_task_result(task_id, timeout=None, poll_interval=0.05)`：
  阻塞等待任务完成并返回结果；任务失败抛 `RuntimeError`，
  任务不存在抛 `ValueError`，超时抛 `TimeoutError`
- `TaskManager` 支持上下文管理器协议（`with TaskManager() as manager:`），
  退出时自动调用 `shutdown()`

### 行为变更
- 自适应扩容对短任务改为"先探测"：积压触发扩容时，若近期任务耗时的中位数
  不足 1ms，先只加 1 个工作线程并测量——线程间在争用 GIL（纯 Python
  任务）则不再因积压扩容，并把多出的线程缩回 `min_workers`；测不到争用
  （I/O 等会释放 GIL 的任务）则照常按积压量成批扩容。长任务或尚无任务
  历史时直接成批扩容，行为不变。修复的问题：大量纯 Python 微任务下，
  扩容器会因瞬时积压不断加线程（1→40），吞吐反而下降
  - 一轮积压内至多探测一次；积压消退后重新决策，积压持续时每 2s 重探一次
  - 判"无争用"比判"争用"需要更多样本：探测窗口内没攒够证据时不扩容，
    积压仍在则稍后重新探测。两个后果：短 I/O 突发的成批扩容晚约 20–50ms
    （任务中位耗时 ≥ 1ms 时走原路径，不受影响）；积压一直不深（队列
    不超过高水位）的短任务不再因"CPU 空闲"而扩容
  - 任务耗时改用 `time.perf_counter()` 计量（`get_adaptive_stats()` 的
    `avg_task_time` 语义不变）
  - 已知边界：30–200µs 的纯 Python 任务，争用信号时强时弱，约 3%–15%
    的探测窗口识别不出来，此时与此前行为相同；`min_workers > 1` 时对照
    读数来自多线程池，探测结果不可靠。未安装 Rust 核心（纯 Python 回退
    队列）时信号较弱：微任务仍能识别，约 100µs 以上的纯 Python 短任务
    多数识别不到，退回此前行为。极短的 I/O 任务（单次几十微秒）在机器
    卡顿的窗口里可能被短暂判为争用，至多 2s 后重探恢复
- `shutdown()` 之后 `submit_task` 抛 `RuntimeError("cannot submit tasks
  after shutdown")`，与 `ThreadPoolExecutor` 对齐；此前照常入队但已无
  worker 认领，任务状态永驻 pending。`shutdown()` 返回后对象进入一致
  拒收态：状态查询恒返回 `None`。已知边界：拒收检查不加锁（不占提交
  热路径），与 `shutdown` 并发竞争的提交存在固有的检查后使用窗口，
  极小概率入队后无人认领（不产生状态记录）
- `get_task_result` 对未完成任务的等待由 sleep 轮询改为事件驱动
  （Future 条件变量唤醒，完成即返回）；`poll_interval` 参数保留并继续
  校验 >0，但已废弃、不再影响等待行为。首查即终态的快路径行为不变。
  等待路径返回前排空状态批量缓冲，保持轮询时代的历史不变量——
  等待返回 ⇒ 任务终态已可经 `get_task_status` 查询
- `priority` 成为 `submit_task` 的保留关键字参数，不再透传给任务函数；
  任务函数如需同名参数请改名
- `TaskManager.task_queue` 属性类型由 `queue.Queue` 变为 `TaskChannel`
  （接口兼容：get/put/put_nowait/qsize/empty/full/task_done 均可用）；
  依赖 `isinstance(tm.task_queue, queue.Queue)` 的代码需调整
- 任务出队顺序由严格 FIFO 变为优先级排序；同优先级按提交时间近似 FIFO
  （同一时钟刻度内提交的任务顺序不保证）
- `get_task_result` 任务失败时改抛任务函数抛出的原始异常（类型与消息保真，
  对齐 `concurrent.futures.Future.result()` 语义），不再统一抛 `RuntimeError`；
  原始异常已被清理（`clear_task_status` 或注册表容量淘汰）时回退 `RuntimeError`。
  此前依赖捕获 `RuntimeError` 判断任务失败的用户，需改为捕获 `Exception`
  或检查具体异常类型。另：被中断（KeyboardInterrupt）的任务仍走 `RuntimeError`
  回退路径，状态消息保持“任务被中断”

### 性能
- 任务执行路径上的注册表操作去锁、去空转：取消认领（`claim` /
  `release`）改为单个原子字典操作，不再取注册表的锁；任务完成时的
  句柄回填（`FutureRegistry.resolve*`）在没有等待者时直接返回。
  取消与句柄的语义不变（取消侧写墓碑仍与出队认领互斥）

### 修复
- 修复 `cancel_task` 的状态复查与 worker 出队恰好并发时，撤回取消标记可能
  抛 `KeyError` 的问题（上一条性能改动引入：出队认领不再取锁之后，
  "先查再删"的两步之间墓碑可能已被认领清掉）。撤回改为落空即可
- 修复取消成功之后、worker 出队之前调用 `clear_task_status`（单个或全部）
  会让已取消的待命任务复活的问题：清除状态记录时曾连取消标记一起清掉，
  任务在出队时照常执行（终态为 completed / failed）。现在清除状态记录
  只清运行中任务的认领标记、保留尚未出队任务的取消标记，后者由 worker
  出队认领时清除；`shutdown()` 在清空队列后整体清空取消注册表
- 修复任务函数抛 `SystemExit` 等 `BaseException` 子类（自定义控制流
  异常、`GeneratorExit`、`asyncio.CancelledError` 等）导致 worker 线程
  静默死亡、状态冻结于 running、等待句柄永不回填的问题（`min_workers=1`
  时池整体瘫痪）：现按普通任务失败处理，落 failed 终态，
  `get_task_result` / `future.result()` 重抛原始异常，worker 存活；
  `KeyboardInterrupt` 保持"记录后继续上抛"的进程级中断语义
- 修复配置 `TASK_TIMEOUT` 时同类失败被吞的问题：任务线程静默退出后，
  任务被记为 completed 且结果为 `None`；现同样落 failed 并重抛原始异常
- 修复 `shutdown()` 的"幽灵复活"：有界 join 超时返回后仍在运行的任务，
  其迟到的终态写入会把状态写回已清空的状态表；现先关闭状态写入面再
  清空，迟到的写入一律丢弃（在飞等待者仍能从句柄拿到结果）
- 修复 `TaskDependencyManager.get_ready_tasks()` 持锁重入导致的死锁
- 修复 Rust 优先级队列 `put(block=True)` 在队列满时不阻塞、
  直接超容入队的缺陷（`maxsize` 此前形同虚设），并支持 `timeout`
- 修复纯 Python 优先级队列 `put/get` 阻塞与超时语义错误
- 修复 Rust 优先级队列适配器 `_tasks` 字典只增不减的内存泄漏
- 任务通道 `TaskChannel` 的空/满异常统一为标准库 `queue.Empty` /
  `queue.Full`；`submit_task` 对外抛的仍是 `TaskQueueFullError`（队列满，
  含阻塞等待超时），它不是 `queue.Full` 的子类
- 修复 `check_cancelled_periodically` 无限循环阻塞调用线程的问题，
  现在立即返回检查结果，节流逻辑交由调用方控制
- 新增 `CancellationManager.get_task(task_id)` 访问器，
  可按任务 ID 取回已注册的 `CancellableTask` 对象
- 修复空闲实例 `shutdown()` 固定要多等约 1 秒的问题：清理线程在两次清理之间
  分段睡眠，只能等它睡完当前一段才看得到关闭信号；现在关闭时会先唤醒它，
  空闲实例的 `shutdown()` 降到毫秒以内
- 修复 `clear_task_status` 清掉的状态记录可能"复活"的问题：任务刚结束时它的
  状态更新可能还在批量缓冲里没有落库，清除之后才落库，把刚清掉的记录写回来
  （而且缺了提交时间）。现在清除前先排空状态缓冲
- 修复取消待命任务后状态记录丢失 `submit_time` 的问题

### 文档
- 更正 `cancel_task` 的边界说明：此前写成"任务恰好被出队且 running 尚未
  可见时，可能返回 True 而任务实际已执行"，与实现不符——出队认领先于
  状态写入，`cancel_task` 返回 `True` 的任务不会执行
- 修正 README 性能表述与自家基线数据不符的问题（"2-4x" → 实测 1.08-2.16x）
- 澄清内存对比的测量口径：tracemalloc 只统计 Python 堆，
  不能得出"~100% 节省"的结论
- 移除仓库中的内部开发方案文档（`docs/plans/`），
  开发过程文档不再随开源仓库分发，并加入 `.gitignore` 防止误提交
- 全面修正用户文档中与实际 API 不符的示例：移除不存在的构造参数
  （`min_workers`/`max_workers`/`queue_size` 等，实际仅 `instance_key`）、
  不存在的方法（`cancel_task`/`get_worker_count`/`get_tasks_by_status`/
  `get_all_task_status`/`get_stats`/`shutdown(wait=)`）与
  `args=`/`kwargs=` 透传写法；配置文档改为描述真实的环境变量
  （`TASK_STATUS_TTL`/`MAX_TASK_STATUS_COUNT`/`TASK_CLEANUP_INTERVAL`/
  `TASK_TIMEOUT`）与内置默认值
- README 按当前 API 重写。删去没有接入 `TaskManager` 的功能声明（任务依赖、
  配置热重载、性能监控、资源管理）；更正"任务失败抛 `RuntimeError`"（实为
  重抛任务自己的异常）与队列满时的异常类型；安装一节列出预编译包覆盖的
  平台。此前的快速开始按阅读顺序连起来跑，第二段就会抛
  `RuntimeError`（上一段的 `with` 已关闭共享实例），现已理顺
- README 与公开文档页里的 Python 代码块进入测试（`tests/test_doc_examples.py`）：
  每一页的代码块按先后顺序拼成一个脚本，在子进程里实际执行，文档与代码
  脱节时 CI 失败

### 移除
- `TaskExecutor.cleanup_timed_out_tasks`：全仓零调用的死方法；超时任务
  跟踪表在记录新超时时已自动修剪过期条目且有数量上限，无需外部清理

## [0.3.1] - 2026-03-05

### 新增
- 完整的跨平台 wheel 支持（Linux, macOS, Windows）
- CI/CD 自动化发布流程
- 冒烟测试套件，快速验证核心功能

### 优化
- CI/CD 流程优化，只运行冒烟测试以加快构建速度
- 文档链接更新到 GitHub Pages

### 修复
- 修复 CI 工作流中的路径配置问题
- 修复 Windows 平台 patchelf 安装问题
- 修复 README.md 中的导入示例错误

## [0.3.0] - 2026-03-05

### 重大变更
- 🚀 **默认 Rust 实现**：Rust 核心实现作为默认选项
- 🏗️ **架构重构**：将核心功能模块化
- 📊 **优先级队列**：新增 PriorityTaskManager

### 性能提升
| 操作 | Python | Rust | 加速比 |
|------|--------|------|--------|
| 并发状态写入 | 1.47M ops/s | 1.79M ops/s | 1.22x |
| 并发状态读取 | 1.07M QPS | 1.38M QPS | 1.29x |
| 队列入队 | 603K ops/s | 1.30M ops/s | 2.16x |
| 队列出队 | 705K ops/s | 1.30M ops/s | 1.85x |
| 内存占用 | 1,432 KB | 0.3 KB | ~100% 节省 |

## [0.2.3] - 2026-03-04

### 修复
- 修复 PriorityTaskManager 的 submit_task 签名问题
- 修复任务结果传播问题
- 修复 args 和 kwargs 参数处理
