# FishAsyncTask

FishAsyncTask 让你的 Python 程序把耗时的事交给后台处理。比如，网站收到注册请求后可以先回复用户，把发欢迎邮件的事留给后台。提交任务时会拿到一个任务 ID，之后可以用它查任务有没有完成，或取回结果。

```bash
pip install fish-async-task
```

```python
from fish_async_task import TaskManager

manager = TaskManager(instance_key="quickstart")

task_id = manager.submit_task(pow, 2, 10)  # 放到后台去算，这一行立刻返回
print(manager.get_task_result(task_id))  # 需要结果的时候再来取：1024
manager.shutdown()
```

## 什么时候用它

Python 自带的 `ThreadPoolExecutor`（标准库里的线程池）也能让函数在后台运行。只是“扔过去一个函数，之后取一次结果”，用自带的就够了。需要下面这些时，FishAsyncTask 是现成的：

- **凭 ID 查进度**：拿着任务 ID 就能查跑完没有、成功还是失败、返回了什么
- **让重要的事先跑**：给任务标优先级，数字小的先执行
- **任务太多时能及时发现**：排队上限默认 1000 个，满了可以报错，也可以等
- **可以反悔**：还没开始的任务能取消，而且保证不会执行
- **不用干等**：设一个最长等待时间，到点拿不到结果就先返回
- **一次等一批**：等一堆任务全部跑完，或者谁先跑完先处理谁

## 它不是什么

- **不是跨机器的任务系统**：只管当前这个程序里的任务，程序退出，任务就没了
- **不能让纯 Python 的计算变快**：受 Python 全局锁的限制，计算任务开多个线程也不会更快
- **不能强行停掉正在运行的任务**：“超时”只是等待的一方先走；任务想停，得自己看到“该停了”的信号后退出

## 下一步

- [安装](installation.md)：支持哪些平台，怎么确认用的是哪一份实现
- [用户指南](guide/submit.md)：提交任务、取结果、优先级、取消、关闭、配置
- [API 参考](api/index.md)：每个方法的参数、返回值和会抛出的异常
