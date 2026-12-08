# 网站后台任务

处理网页请求时，有些事不用让用户等着：发通知、写审计日志、刷新缓存。把这些事放到后台去做，请求可以立刻返回。

下面用一个普通函数代表“处理一个请求”。换成 Flask、Django、FastAPI 里的处理函数，写法都一样。

```python
import logging
import threading
import time

from fish_async_task import TaskManager, TaskQueueFullError

# 自己起名字，不要用全局共用的默认任务池
background = TaskManager(instance_key="background")

sent = []


def send_welcome_email(user_id):
    time.sleep(0.1)  # 模拟调用邮件服务
    sent.append(user_id)


def handle_signup(user_id):
    """处理请求：只提交，不等待"""
    try:
        background.submit_task(send_welcome_email, user_id, priority=1)
    except TaskQueueFullError:
        logging.getLogger(__name__).warning("后台队列已满，本次不发送欢迎邮件")
    return {"status": "accepted"}


print(handle_signup(42))  # {'status': 'accepted'}：请求立即返回
print(sent)  # []：邮件还没发，任务在后台排队

time.sleep(0.3)
print(sent)  # [42]
```

这个例子里，注册成功不代表邮件一定会发送：排队位置满了就跳过邮件，不会自动补发。邮件必须送到时，要把发送请求保存在程序退出后也不会丢的地方，并另行安排重试。

## 几个要注意的地方

- **每个进程各有一套**。后台线程只存在于创建它的那个进程里。用 gunicorn、uWSGI 这类会开多个进程的服务器时，每个进程都有自己的线程和任务状态，任务不会跨进程共享
- **处理请求时不要等后台任务**。`get_task_result`、`wait` 会让当前代码停住；在处理请求的代码里等，就失去了放到后台的意义。用 asyncio 这类框架时更不能直接等，会把整个程序卡住
- **想知道结果，就挂一个回调**，不要原地等：

```python
settled = threading.Event()


def record(future):
    try:
        print("邮件任务：", future.exception() or "成功")
    finally:
        settled.set()


future = background.get_future(background.submit_task(send_welcome_email, 7))
future.add_done_callback(record)
settled.wait(5)
```

- **排队位置不够时要有退路**。后台任务处理不过来时，`submit_task` 会抛 `TaskQueueFullError`。可以少做一件事（比如只记一条日志）、过一会儿再试，或者用 `block=True, timeout=...` 让请求稍微等一下
- **程序退出前调用 `shutdown()`**。服务器框架一般都提供“进程退出前”的回调（比如 gunicorn 的 `worker_exit`），在那里关掉任务池

```python
background.shutdown()
```
