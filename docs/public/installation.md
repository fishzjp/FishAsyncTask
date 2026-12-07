# 安装

## 需要什么

- Python 3.9 及以上
- 有现成安装包的平台，不需要别的；其他平台要从源码编译，需要 Rust 工具链

## 安装

```bash
pip install fish-async-task
```

## 哪些平台有现成的安装包

| 平台 | 现成的安装包 |
| --- | --- |
| macOS（Apple 芯片） | 有 |
| Linux x86_64（glibc ≥ 2.34） | 有 |
| Windows x86_64 | 有 |
| 其他（Linux aarch64、Intel 芯片的 Mac、musl） | 没有，安装时从源码编译 |

没有现成的安装包时，`pip` 会下载源码在你的电脑上编译，需要先装好 Rust 工具链（<https://rustup.rs/>）。编译用的工具 maturin，`pip` 会自动获取，不用自己装。

## 确认装的是哪一份实现

这个库的核心有两份实现，一份用 Rust 写，一份用纯 Python 写。默认用 Rust 那份；装不上的时候自动换成纯 Python 那份，用法完全一样。想确认自己装的是哪一份：

```python
from fish_async_task import is_rust_available

print(is_rust_available())  # True：用的是 Rust 那份；False：用的是纯 Python 那份，用法完全一样
```

返回 `False` 时库照样能用，用法完全一样，只是内部用的是纯 Python 那份。如果平台明明在上表里、却看到 `False`，重新安装一次，留意安装过程中的报错。

## 下一步

- [首页的快速上手例子](index.md)
- [用户指南](guide/submit.md)
