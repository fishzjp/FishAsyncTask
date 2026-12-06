# FishAsyncTask

进程内线程池任务管理器：提交任务、等待结果、查询状态、按优先级调度，
开箱即用。Python API + Rust 核心（状态存储与优先级队列）。

适合替代裸 `ThreadPoolExecutor`：无需手写 `Future` 管理和状态簿记，
任务状态可按 ID 随时查询，队列满时可阻塞提交或立即失败，工作线程数自动伸缩。

[![CI](https://github.com/fishzjp/FishAsyncTask/actions/workflows/ci.yml/badge.svg)](https://github.com/fishzjp/FishAsyncTask/actions/workflows/ci.yml)
[![Code Quality](https://github.com/fishzjp/FishAsyncTask/actions/workflows/code-quality.yml/badge.svg)](https://github.com/fishzjp/FishAsyncTask/actions/workflows/code-quality.yml)
[![Docs](https://github.com/fishzjp/FishAsyncTask/actions/workflows/docs.yml/badge.svg)](https://github.com/fishzjp/FishAsyncTask/actions/workflows/docs.yml)
[![PyPI](https://img.shields.io/pypi/v/fish-async-task.svg)](https://pypi.org/project/fish-async-task/)
[![License](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.9+-blue.svg)](https://www.python.org/)

## 目录

- [特性](#特性)
- [性能](#性能)
- [安装](#安装)
- [快速开始](#快速开始)
- [文档](#文档)
- [使用场景](#使用场景)
- [许可证](#许可证)
- [贡献](#贡献)

## 特性

### 核心功能
- 🚀 **Rust 核心实现（默认）**：状态存储和优先级队列使用 Rust 实现，并发场景提升 1.2-2.2x（见下方性能基线）
- 🔄 **动态伸缩**：按积压自动调整工作线程数量；短任务先探测线程间是否在
  争用 GIL，受 GIL 约束的纯 Python 负载不会越加线程越慢
- 📊 **任务状态追踪**：按任务 ID 查询执行状态，`get_task_result` 阻塞等待结果（支持超时）
- 🎯 **Future 句柄**：`get_future` 返回标准库 `Future` 子类，支持
  `add_done_callback` / `exception()` 等生态接口，完成即时唤醒（事件驱动）
- 📦 **批量等待**：`wait` / `as_completed` 按任务 ID 批量等待，
  事件驱动、零轮询，语义对齐 `concurrent.futures`
- 🧹 **自动清理**：自动清理过期的任务状态记录（TTL 可调）
- 🔒 **线程安全**：核心数据结构并发安全
- 🧰 **上下文管理器**：`with TaskManager() as manager:` 自动清理资源

### 高级功能
- ⏱️ **任务超时**：可配置任务执行超时（等待超时——到点抛 `TimeoutError`
  并置协作取消事件；Python 线程不可强杀，超时任务仍会后台跑完）。
  任务内可经 `current_task_id` + `get_cancel_event` 查询自身的取消事件，
  到点后尽早退出
- 🚦 **队列控制**：支持阻塞和非阻塞两种任务提交模式
- 📈 **性能监控**：内置性能指标收集和健康状态监控
- 🔄 **任务优先级**：支持优先级队列，高优先级任务优先执行
- ⛓️ **任务依赖**：支持任务依赖管理，自动处理任务执行顺序
- 🚫 **任务取消**：支持协作式任务取消
- 💾 **资源管理**：自动跟踪和清理任务相关资源，防止泄漏
- ⚙️ **配置热重载**：支持运行时配置动态更新

### 架构特点
- 🎯 **单例模式**：支持多实例管理，不同业务模块可使用独立实例
- 🌐 **Rust 核心 + Python API**：开箱即用的 Rust 性能，Python 友好的 API
- 📦 **批量 API**：支持批量操作，减少跨语言调用开销

## 性能

Rust 核心实现相比纯 Python 实现的性能提升：

| 操作 | Python | Rust | 加速比 |
|------|--------|------|--------|
| 顺序状态写入 | 1.79M ops/s | 1.93M ops/s | **1.08x** |
| 并发状态写入 | 1.47M ops/s | 1.79M ops/s | **1.22x** |
| 并发状态读取 | 1.07M QPS | 1.38M QPS | **1.29x** |
| 队列入队 | 603K ops/s | 1.30M ops/s | **2.16x** |
| 队列出队 | 705K ops/s | 1.30M ops/s | **1.85x** |

**测量方法与局限**：

- 以上为组件级微基准（macOS/aarch64, Python 3.11），端到端提交吞吐约 92K tasks/s——
  状态存储与队列仅占整体开销的一小部分，实际应用中的端到端收益远小于组件加速比。
- 顺序（单线程）操作提升有限：PyO3 跨语言调用开销在小规模操作中占主导，
  Rust 的优势主要体现在多线程并发场景。
- 内存对比方面，早期版本宣称的"~100% 节省"来自 tracemalloc 测量，
  该工具只统计 Python 堆分配，Rust 侧内存不在其视野内，绝对数字不可比。
  Rust 结构体确实比 Python dict 紧凑，但真实节省幅度需以进程 RSS 口径测量。

详细性能数据请参考 [性能基线报告](tests/performance/rust_baseline/baseline_summary.md)

## 安装

### 从 PyPI 安装（推荐）

```bash
pip install fish-async-task
```

**默认包含 Rust 核心实现**，提供最佳性能。支持 Python 3.9+。

### 从源码安装（开发者）

```bash
git clone https://github.com/fishzjp/FishAsyncTask.git
cd FishAsyncTask

# 安装 Python 依赖
pip install -e ".[dev,performance]"

# 构建并安装 Rust 核心
pip install maturin
maturin develop --release

# 安装 pre-commit hooks（可选）
pre-commit install
```

**开发依赖包括**：
- `pytest`、`pytest-cov`、`pytest-benchmark` - 测试框架
- `black`、`isort` - 代码格式化
- `mypy`、`interrogate` - 代码质量检查
- `maturin` - Rust 扩展构建工具
- `locust` - 负载测试
- `psutil`、`redis`、`huey`、`dramatiq` - 性能测试依赖

### 验证 Rust 核心

安装后可以验证 Rust 核心是否已启用：

```python
from fish_async_task._rust import is_rust_available
print(f"Rust 核心已启用: {is_rust_available()}")  # 应该输出 True
```

或者查看当前版本：

```python
import fish_async_task
print(f"FishAsyncTask 版本: {fish_async_task.__version__}")
```

> 📖 详细文档请访问: **https://fishzjp.github.io/FishAsyncTask/**

## 快速开始

### 基本使用

```python
from fish_async_task import TaskManager
import time

# 定义一个任务函数
def my_task(name: str, value: int):
    time.sleep(1)  # 模拟耗时操作
    return f"任务完成: {name}"

# 上下文管理器：退出时自动 shutdown
with TaskManager() as task_manager:
    # 提交任务（参数直接透传给任务函数）
    task_id = task_manager.submit_task(my_task, "任务1", value=100)

    # 阻塞等待结果（超时抛 TimeoutError，任务失败抛 RuntimeError）
    result = task_manager.get_task_result(task_id, timeout=10)
    print(result)
```

不习惯上下文管理器也可以显式管理生命周期：

```python
task_manager = TaskManager()
task_id = task_manager.submit_task(my_task, "任务1", value=100)

# 或者轮询状态（不阻塞）
status = task_manager.get_task_status(task_id)
if status and status["status"] == "completed":
    print(f"结果: {status.get('result')}")

# 关闭任务管理器（幂等，可安全重复调用）
task_manager.shutdown()
```

### Future 句柄（事件驱动等待）

需要回调、异常对象或与 `concurrent.futures` 生态组合时，用 `get_future`
取标准库 `Future` 子类句柄——任务完成即时唤醒等待者，无需轮询：

```python
future = task_manager.get_future(task_id)
future.add_done_callback(lambda f: print(f"完成: {f.result()}"))
result = future.result(timeout=10)  # 失败重抛任务自身异常

# 句柄 cancel 与任务取消语义一致（待命→True 并取消任务）
future.cancel()
```

批量等待直接用任务 ID（同样事件驱动，无需取句柄）：

```python
# 等待一批任务到达终态，返回 (已完成ID集合, 未完成ID集合)
done, not_done = task_manager.wait(task_ids, timeout=10)

# 按完成顺序逐个消费
for task_id in task_manager.as_completed(task_ids, timeout=10):
    print(task_id, task_manager.get_task_result(task_id))
```

需要 `FIRST_COMPLETED` / `FIRST_EXCEPTION` 等返回时机，或对单个句柄
做更细的控制时，可直接把 `get_future` 句柄交给标准库组合子使用。

### 阻塞模式提交任务

当队列已满时，可以使用阻塞模式等待队列有空间：

```python
# 阻塞模式提交任务（等待队列有空间）
task_id = task_manager.submit_task(
    my_task,
    "任务2",
    value=200,
    block=True,        # 启用阻塞模式
    timeout=10.0      # 最多等待10秒
)
```

### 多实例管理

不同业务模块可以使用独立的任务管理器实例：

```python
# 默认实例
default_manager = TaskManager()

# 订单模块的独立实例
order_manager = TaskManager(instance_key="order")

# 支付模块的独立实例
payment_manager = TaskManager(instance_key="payment")
```

### 使用优先级队列

```python
# 高优先级任务会优先执行（数字越小优先级越高，默认为 5）
task_manager.submit_task(high_priority_task, priority=1)
task_manager.submit_task(normal_task, priority=5)
task_manager.submit_task(low_priority_task, priority=10)
```

`priority` 是 `submit_task` 的保留关键字参数，不会传递给任务函数。

### 协作式检查点（任务超时）

任务超时是"停止等待 + 置协作取消事件"，不会强杀线程。配置 `TASK_TIMEOUT`
后，任务函数可以查到自己的取消事件，在块与块之间尽早退出，避免超时后
继续空转：

```python
import os
import time

from fish_async_task import TaskManager, current_task_id

def process_chunks(manager: TaskManager, seconds_per_chunk: list) -> int:
    """逐块处理，每块开始前检查是否已被超时取消"""
    done = 0
    for seconds in seconds_per_chunk:
        event = manager.get_cancel_event(current_task_id.get())
        if event is not None and event.is_set():
            break  # 超时已到：尽早退出
        time.sleep(seconds)
        done += 1
    return done

# 任务超时由环境变量 TASK_TIMEOUT 配置，须在构造 TaskManager 之前设置
os.environ["TASK_TIMEOUT"] = "2.5"

with TaskManager(instance_key="checkpoint-demo") as manager:
    task_id = manager.submit_task(
        process_chunks, manager, [1.0, 1.0, 1.0, 1.0]
    )
    try:
        print(manager.get_task_result(task_id))  # 未超时：返回完成的块数
    except TimeoutError:
        print("任务超时")
```

未配置 `TASK_TIMEOUT` 时 `get_cancel_event` 返回 `None`、`current_task_id.get()`
为 `None`，上述检查退化为空操作。

## 文档

完整文档请访问: **https://fishzjp.github.io/FishAsyncTask/**

包括：
- 📖 快速开始指南
- 📚 完整的 API 参考
- ⚙️ 配置说明
- 💡 最佳实践
- 🚀 高级功能（优先级队列、任务依赖、性能监控等）
- ❓ 常见问题解答

## 使用场景

- 📦 **后台任务处理**：异步处理耗时操作，不阻塞主流程
- 🔄 **批量数据处理**：并发处理大量数据，提高处理效率
- 📧 **消息队列**：作为轻量级消息队列使用
- 🎯 **任务调度**：配合定时任务实现任务调度
- 🔌 **API异步处理**：Web API中异步处理请求

## 许可证

MIT License

## 贡献

欢迎提交Issue和Pull Request！

- GitHub 仓库: https://github.com/fishzjp/FishAsyncTask
- 问题反馈: https://github.com/fishzjp/FishAsyncTask/issues
