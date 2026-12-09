"""
任务状态管理模块

负责任务状态的更新、查询和清理。
"""

import heapq
import logging
import os
import threading
import time
from collections import OrderedDict, deque
from concurrent.futures import Future, InvalidStateError
from typing import Any, Callable, Dict, List, Optional, Tuple

from .types import TaskStatus, TaskStatusDict


class ReadWriteLock:
    """
    写优先的读写锁实现

    允许多个读操作并发执行，写操作独占访问。
    使用写优先策略防止写饥饿：当有写操作等待时，新的读操作会排队。

    基于 threading.Condition 实现，支持上下文管理器。
    支持超时机制，防止在高并发场景下死锁。

    使用场景：
    - 读多写少的场景，读操作可以并发执行
    - 写操作需要独占访问，与所有读操作互斥
    - 需要防止写饥饿的场景
    - 需要防止死锁的场景（使用超时）

    示例::

        lock = ReadWriteLock()

        # 读操作
        with ReadWriteLockContext(lock, write=False):
            # 多个线程可以同时进入这里
            data = self._data

        # 写操作
        with ReadWriteLockContext(lock, write=True):
            # 同一时间只有一个线程可以进入这里
            self._data = new_data

        # 带超时的读操作
        if lock.acquire_read(timeout=5.0):
            try:
                data = self._data
            finally:
                lock.release_read()
    """

    # 默认超时时间（秒）
    DEFAULT_TIMEOUT = 30.0

    def __init__(self) -> None:
        """初始化读写锁"""
        self._read_ready = threading.Condition(threading.RLock())
        self._readers = 0
        self._writers_waiting = 0  # 等待的写操作数量

    def acquire_read(self, timeout: Optional[float] = None) -> bool:
        """
        获取读锁

        如果有写操作在等待，新的读操作会排队等待，防止写饥饿。

        Args:
            timeout: 超时时间（秒）。如果为 None，使用默认超时时间。
                     如果为负数或 0，立即尝试获取，不等待。

        Returns:
            bool: 如果成功获取锁则返回 True，超时则返回 False

        Raises:
            TimeoutError: 等待超时后抛出异常
        """
        if timeout is None:
            timeout = self.DEFAULT_TIMEOUT

        end_time = None
        if timeout > 0:
            end_time = time.time() + timeout

        with self._read_ready:
            # 如果有写操作在等待，读操作需要等待
            while self._writers_waiting > 0:
                if timeout <= 0:
                    # 不等待，立即返回失败
                    return False

                if end_time is not None:
                    remaining = end_time - time.time()
                    if remaining <= 0:
                        # 超时
                        raise TimeoutError(f"获取读锁超时（{timeout}秒）")
                    if not self._read_ready.wait(remaining):
                        # wait 返回 False 表示超时
                        raise TimeoutError(f"获取读锁超时（{timeout}秒）")
                else:
                    self._read_ready.wait(timeout)

            self._readers += 1
            return True

    def release_read(self) -> None:
        """
        释放读锁

        当所有读锁都被释放后，唤醒等待的写操作。
        """
        with self._read_ready:
            self._readers -= 1
            if self._readers == 0:
                # 优先唤醒写操作
                self._read_ready.notify_all()

    def acquire_write(self, timeout: Optional[float] = None) -> bool:
        """
        获取写锁

        写锁是独占的，会等待所有读操作完成后才能获取。
        使用写优先策略，防止写饥饿。

        Args:
            timeout: 超时时间（秒）。如果为 None，使用默认超时时间。
                     如果为负数或 0，立即尝试获取，不等待。

        Returns:
            bool: 如果成功获取锁则返回 True，超时则返回 False

        Raises:
            TimeoutError: 等待超时后抛出异常
        """
        if timeout is None:
            timeout = self.DEFAULT_TIMEOUT

        end_time = None
        if timeout > 0:
            end_time = time.time() + timeout

        with self._read_ready:
            # 增加等待的写操作计数
            self._writers_waiting += 1

        try:
            # 获取底层锁（这样其他读操作无法继续）
            if timeout <= 0:
                # 不等待，尝试非阻塞获取
                if not self._read_ready.acquire(blocking=False):
                    with self._read_ready:
                        self._writers_waiting -= 1
                    return False
            else:
                # 带超时的获取
                if end_time is not None:
                    remaining = end_time - time.time()
                    if remaining <= 0:
                        with self._read_ready:
                            self._writers_waiting -= 1
                        raise TimeoutError(f"获取写锁超时（{timeout}秒）")
                    if not self._read_ready.acquire(timeout=remaining):
                        with self._read_ready:
                            self._writers_waiting -= 1
                        raise TimeoutError(f"获取写锁超时（{timeout}秒）")
                else:
                    self._read_ready.acquire(timeout=timeout)

            # 等待所有读操作完成
            while self._readers > 0:
                if timeout <= 0:
                    # 不等待
                    self._read_ready.release()
                    with self._read_ready:
                        self._writers_waiting -= 1
                    return False

                if end_time is not None:
                    remaining = end_time - time.time()
                    if remaining <= 0:
                        self._read_ready.release()
                        with self._read_ready:
                            self._writers_waiting -= 1
                        raise TimeoutError(f"获取写锁超时（{timeout}秒）")
                    if not self._read_ready.wait(remaining):
                        self._read_ready.release()
                        with self._read_ready:
                            self._writers_waiting -= 1
                        raise TimeoutError(f"获取写锁超时（{timeout}秒）")
                else:
                    self._read_ready.wait(timeout)

            return True
        except Exception:
            # 如果出现任何异常，确保减少等待计数
            with self._read_ready:
                if self._writers_waiting > 0:
                    self._writers_waiting -= 1
            raise

    def release_write(self) -> None:
        """
        释放写锁

        释放后，唤醒所有等待的读操作和写操作。
        """
        with self._read_ready:
            # 减少等待的写操作计数
            self._writers_waiting -= 1

        # 释放底层锁并唤醒所有等待者
        self._read_ready.release()

        with self._read_ready:
            # 唤醒所有等待的操作
            self._read_ready.notify_all()


class ReadWriteLockContext:
    """
    读写锁上下文管理器

    提供便捷的锁获取和释放方式。支持超时参数。
    """

    def __init__(self, lock: ReadWriteLock, write: bool = False, timeout: Optional[float] = None):
        """
        初始化上下文管理器

        Args:
            lock: 读写锁实例
            write: 是否为写操作（True=写锁，False=读锁）
            timeout: 超时时间（秒），如果为 None 则使用默认超时
        """
        self._lock = lock
        self._write = write
        self._timeout = timeout

    def __enter__(self) -> "ReadWriteLockContext":
        """
        获取锁并返回上下文管理器实例

        根据 write 参数决定获取读锁或写锁。
        读锁允许并发获取，写锁独占访问。

        Returns:
            ReadWriteLockContext: 返回自身实例，用于 with 语句块

        Raises:
            TimeoutError: 获取锁超时
        """
        if self._write:
            self._lock.acquire_write(timeout=self._timeout)
        else:
            self._lock.acquire_read(timeout=self._timeout)
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        """
        释放锁

        释放之前获取的读锁或写锁。
        释放后，其他读操作或写操作可以继续执行。

        Args:
            *args: 接收异常信息参数（如果 with 语句中发生异常）
        """
        if self._write:
            self._lock.release_write()
        else:
            self._lock.release_read()


class ShardedTaskStatusWithExpiry:
    """
    分片任务状态存储（带过期时间管理）

    使用分片锁减少锁竞争，每个分片内部使用优先级队列管理过期时间。
    支持高并发查询和更新，以及高效的增量清理。

    线程安全说明：
    - 每个分片有独立的锁，不同分片的操作可以并发执行
    - 同一分片内的操作串行化，保证线程安全
    - 清理操作支持增量清理，避免长时间阻塞
    """

    def __init__(self, shard_count: int, ttl: int):
        """
        初始化分片状态存储

        Args:
            shard_count: 分片数量，建议为2的幂次（8, 16, 32, 64）
            ttl: 任务状态TTL（秒）
        """
        self.shard_count = shard_count
        self.ttl = ttl
        self._resizing_lock = threading.Lock()

        # 每个分片包含：状态字典、读写锁、过期时间堆
        self.shards: List[Dict[str, TaskStatusDict]] = [dict() for _ in range(shard_count)]
        self.rw_locks: List[ReadWriteLock] = [ReadWriteLock() for _ in range(shard_count)]
        # 每个分片的过期时间堆：(expiry_time, task_id)
        self.expiry_heaps: List[List[Tuple[float, str]]] = [[] for _ in range(shard_count)]

    def _get_shard_index(self, task_id: str) -> int:
        """
        根据 task_id 计算分片索引

        Args:
            task_id: 任务ID

        Returns:
            int: 分片索引（0 到 shard_count-1）
        """
        # 使用稳定的哈希函数
        return hash(task_id) % self.shard_count

    def get_status(self, task_id: str) -> Optional[TaskStatusDict]:
        """
        获取任务状态（线程安全）

        Args:
            task_id: 任务ID

        Returns:
            Optional[TaskStatusDict]: 任务状态字典，如果任务不存在则返回None
        """
        shard_idx = self._get_shard_index(task_id)
        with ReadWriteLockContext(self.rw_locks[shard_idx], write=False):
            return self.shards[shard_idx].get(task_id)

    def update_status(
        self,
        task_id: str,
        status: TaskStatusDict,
        current_status: Optional[TaskStatusDict] = None,
    ) -> None:
        """
        更新任务状态（线程安全）

        Args:
            task_id: 任务ID
            status: 新的任务状态字典
            current_status: 当前状态（如果已知，避免重复查询）
        """
        shard_idx = self._get_shard_index(task_id)
        with ReadWriteLockContext(self.rw_locks[shard_idx], write=True):
            # 更新状态字典
            self.shards[shard_idx][task_id] = status

            # 如果任务已完成或失败，添加到过期时间堆
            if status.get("status") in ("completed", "failed", "cancelled"):
                end_time = status.get("end_time")
                if end_time:
                    expiry_time = end_time + self.ttl
                    heapq.heappush(self.expiry_heaps[shard_idx], (expiry_time, task_id))

    def remove_status(self, task_id: str) -> bool:
        """
        移除任务状态（线程安全）

        Args:
            task_id: 任务ID

        Returns:
            bool: 任务状态存在并被移除时返回 True，不存在时返回 False
        """
        shard_idx = self._get_shard_index(task_id)
        with ReadWriteLockContext(self.rw_locks[shard_idx], write=True):
            removed = self.shards[shard_idx].pop(task_id, None) is not None
            # 注意：堆中的条目会在清理时自动处理，不需要立即移除
            return removed

    def cleanup_expired(self, max_cleanup: Optional[int] = None) -> int:
        """
        清理过期任务（增量清理）

        遍历所有分片，清理过期任务。支持增量清理，避免长时间阻塞。

        Args:
            max_cleanup: 最大清理数量，None表示清理所有过期任务

        Returns:
            int: 清理的任务数量
        """
        now = time.time()
        cleaned_count = 0
        remaining_cleanup = max_cleanup

        # 遍历所有分片
        for shard_idx in range(self.shard_count):
            if remaining_cleanup is not None and remaining_cleanup <= 0:
                break

            with ReadWriteLockContext(self.rw_locks[shard_idx], write=True):
                heap = self.expiry_heaps[shard_idx]
                shard_dict = self.shards[shard_idx]

                # 清理堆顶的过期任务
                while heap:
                    if remaining_cleanup is not None and remaining_cleanup <= 0:
                        break

                    # 获取堆顶元素（while循环已确保堆非空）
                    expiry_time, task_id = heap[0]

                    if expiry_time > now:
                        # 堆顶任务未过期，停止清理此分片
                        break

                    # 移除堆顶
                    heapq.heappop(heap)

                    # 从状态字典中移除（如果存在且确实过期）
                    if task_id in shard_dict:
                        status = shard_dict[task_id]
                        end_time = status.get("end_time")
                        if end_time and (now - end_time) > self.ttl:
                            shard_dict.pop(task_id, None)
                            cleaned_count += 1
                            if remaining_cleanup is not None:
                                remaining_cleanup -= 1

        return cleaned_count

    def _collect_all_tasks(self) -> List[Tuple[float, str, int, TaskStatusDict]]:
        """
        收集所有任务并按时间排序

        注意：调用此方法前必须已持有所有锁。

        Returns:
            List[Tuple[float, str, int, TaskStatusDict]]: 排序后的任务列表
                (sort_key, task_id, shard_idx, status)
        """
        all_tasks: List[Tuple[float, str, int, TaskStatusDict]] = []

        # 收集所有任务（此时已持有所有锁，数据一致）
        for shard_idx, shard_dict in enumerate(self.shards):
            for task_id, status in shard_dict.items():
                # 排序键：优先使用 submit_time，其次使用 start_time，都不存在则使用负无穷
                # 使用负无穷确保没有时间戳的任务排在最后
                submit_time: Optional[float] = status.get("submit_time")
                start_time: Optional[float] = status.get("start_time")
                sort_key = (
                    submit_time
                    if submit_time is not None
                    else (start_time if start_time is not None else float("-inf"))
                )
                all_tasks.append((sort_key, task_id, shard_idx, status))

        # 按时间排序（降序，最新的在前）
        all_tasks.sort(key=lambda x: x[0], reverse=True)
        return all_tasks

    def _cleanup_old_tasks(
        self,
        all_tasks: List[Tuple[float, str, int, TaskStatusDict]],
        tasks_to_keep: set,
        max_count: int,
    ) -> int:
        """
        清理旧任务

        注意：调用此方法前必须已持有所有锁。

        Args:
            all_tasks: 所有任务列表
            tasks_to_keep: 需要保留的任务ID集合
            max_count: 最大任务数量

        Returns:
            int: 清理的任务数量
        """
        cleaned_count = 0
        # all_tasks[max_count:] 中的任务肯定不在 tasks_to_keep 中，无需判断
        for sort_key, task_id, shard_idx, status in all_tasks[max_count:]:
            self.shards[shard_idx].pop(task_id, None)
            cleaned_count += 1
        return cleaned_count

    def _rebuild_expiry_heaps(self, tasks_to_keep: set) -> None:
        """
        重建过期时间堆，只保留需要保留的任务

        注意：调用此方法前必须已持有所有锁。

        Args:
            tasks_to_keep: 需要保留的任务ID集合
        """
        for shard_idx in range(self.shard_count):
            self.expiry_heaps[shard_idx] = [
                (expiry, tid)
                for expiry, tid in self.expiry_heaps[shard_idx]
                if tid in tasks_to_keep
            ]
            heapq.heapify(self.expiry_heaps[shard_idx])

    def enforce_max_count(self, max_count: int) -> int:
        """
        强制执行最大任务数量限制

        当任务状态数量超过限制时，按时间顺序清理最旧的任务。
        使用优化策略：优先尝试增量清理，仅在必要时获取所有锁。

        Args:
            max_count: 最大任务数量

        Returns:
            int: 清理的任务数量
        """
        total_count = sum(len(shard) for shard in self.shards)
        if total_count <= max_count:
            return 0

        if total_count > max_count * 1.5:
            return self._enforce_max_count_full(max_count)

        return self._enforce_max_count_incremental(max_count)

    def _enforce_max_count_incremental(self, max_count: int) -> int:
        """
        增量执行最大任务数量限制

        逐个分片清理，避免一次性获取所有锁，减少锁竞争。

        Args:
            max_count: 最大任务数量

        Returns:
            int: 清理的任务数量
        """
        total_count = sum(len(shard) for shard in self.shards)
        if total_count <= max_count:
            return 0

        cleanup_count = total_count - max_count
        cleaned_count = 0

        for shard_idx in range(self.shard_count):
            if cleaned_count >= cleanup_count:
                break

            with ReadWriteLockContext(self.rw_locks[shard_idx], write=True):
                shard_dict = self.shards[shard_idx]
                shard_size = len(shard_dict)

                if shard_size <= 1:
                    continue

                all_tasks = self._collect_shard_tasks(shard_idx)

                tasks_to_keep_count = max(1, shard_size - (cleanup_count - cleaned_count))
                tasks_to_keep: set = set()
                for _, task_id, _ in all_tasks[:tasks_to_keep_count]:
                    tasks_to_keep.add(task_id)

                keys_to_remove = [k for k in shard_dict.keys() if k not in tasks_to_keep]
                for key in keys_to_remove:
                    del shard_dict[key]
                    cleaned_count += 1

                self.expiry_heaps[shard_idx] = [
                    (expiry, tid)
                    for expiry, tid in self.expiry_heaps[shard_idx]
                    if tid in tasks_to_keep
                ]
                heapq.heapify(self.expiry_heaps[shard_idx])

        return cleaned_count

    def _collect_shard_tasks(self, shard_idx: int) -> List[Tuple[float, str, TaskStatusDict]]:
        """
        收集单个分片的任务并按时间排序

        Args:
            shard_idx: 分片索引

        Returns:
            List[Tuple[float, str, TaskStatusDict]]: 排序后的任务列表
        """
        shard_dict = self.shards[shard_idx]
        tasks: List[Tuple[float, str, TaskStatusDict]] = []

        for task_id, status in shard_dict.items():
            submit_time = status.get("submit_time")
            start_time = status.get("start_time")
            sort_key = (
                submit_time
                if submit_time is not None
                else (start_time if start_time is not None else float("-inf"))
            )
            tasks.append((sort_key, task_id, status))

        tasks.sort(key=lambda x: x[0], reverse=True)
        return tasks

    def _enforce_max_count_full(self, max_count: int) -> int:
        """
        完整执行最大任务数量限制

        获取所有分片锁进行清理，适用于任务数量远超限制的场景。

        Args:
            max_count: 最大任务数量

        Returns:
            int: 清理的任务数量
        """
        acquired_locks: List[ReadWriteLock] = []

        try:
            for rw_lock in self.rw_locks:
                rw_lock.acquire_write()
                acquired_locks.append(rw_lock)

            total_count = sum(len(shard) for shard in self.shards)
            if total_count <= max_count:
                return 0

            all_tasks = self._collect_all_tasks()

            tasks_to_keep: set = set()
            for _, task_id, _, _ in all_tasks[:max_count]:
                tasks_to_keep.add(task_id)

            cleaned_count = self._cleanup_old_tasks(all_tasks, tasks_to_keep, max_count)

            self._rebuild_expiry_heaps(tasks_to_keep)

            return cleaned_count
        except Exception:
            raise
        finally:
            for rw_lock in reversed(acquired_locks):
                try:
                    rw_lock.release_write()
                except RuntimeError as e:
                    logging.getLogger(__name__).warning(
                        f"释放锁时遇到 RuntimeError: {e}，可能锁状态不一致"
                    )
                except Exception as e:
                    logging.getLogger(__name__).error(
                        f"释放锁时遇到未预期异常 [{type(e).__name__}]: {e}", exc_info=True
                    )

    def get_all_statuses(self) -> Dict[str, TaskStatusDict]:
        """
        获取所有任务状态（需要获取所有锁）

        Returns:
            Dict[str, TaskStatusDict]: 所有任务状态字典
        """
        result: Dict[str, TaskStatusDict] = {}
        acquired_locks: List[ReadWriteLock] = []

        try:
            # 按顺序获取所有读锁，避免死锁
            for rw_lock in self.rw_locks:
                rw_lock.acquire_read()
                acquired_locks.append(rw_lock)

            for shard in self.shards:
                result.update(shard)
        finally:
            # 逆序释放所有已获取的锁
            for rw_lock in reversed(acquired_locks):
                try:
                    rw_lock.release_read()
                except RuntimeError as e:
                    logging.getLogger(__name__).warning(f"释放读锁时遇到 RuntimeError: {e}")
                except Exception as e:
                    logging.getLogger(__name__).error(
                        f"释放读锁时遇到未预期异常 [{type(e).__name__}]: {e}", exc_info=True
                    )

        return result

    def clear_all(self) -> None:
        """
        清空所有任务状态
        """
        acquired_locks: List[ReadWriteLock] = []

        try:
            # 按顺序获取所有写锁
            for rw_lock in self.rw_locks:
                rw_lock.acquire_write()
                acquired_locks.append(rw_lock)

            for shard in self.shards:
                shard.clear()
            for heap in self.expiry_heaps:
                heap.clear()
        finally:
            # 逆序释放所有已获取的写锁
            for rw_lock in reversed(acquired_locks):
                try:
                    rw_lock.release_write()
                except RuntimeError as e:
                    logging.getLogger(__name__).warning(f"释放写锁时遇到 RuntimeError: {e}")
                except Exception as e:
                    logging.getLogger(__name__).error(
                        f"释放写锁时遇到未预期异常 [{type(e).__name__}]: {e}", exc_info=True
                    )

    def get_total_count(self) -> int:
        """
        获取总任务数量（不需要锁，仅用于统计）

        Returns:
            int: 总任务数量
        """
        return sum(len(shard) for shard in self.shards)

    def resize_shards(self, new_shard_count: int) -> bool:
        """
        动态调整分片数量

        此方法会重新分配所有任务状态到新的分片结构中。
        由于需要重建所有数据结构，这可能是一个耗时操作，
        建议在低负载时执行或在外部异步执行。

        Args:
            new_shard_count: 新的分片数量，必须为正整数

        Returns:
            bool: 如果调整成功返回True，否则返回False

        Warning:
            此操作会短暂阻塞所有状态更新和查询操作。
            建议在系统初始化时设置合适的分片数量，
            并尽量避免在生产环境中频繁调整。
        """
        if new_shard_count < 1:
            return False

        # 如果分片数量相同，无需调整
        if new_shard_count == self.shard_count:
            return True

        # 在 _resizing_lock 保护下执行整个操作，确保数据一致性
        with self._resizing_lock:
            all_tasks: Dict[str, TaskStatusDict] = {}
            acquired_locks: List[ReadWriteLock] = []

            try:
                # 获取所有写锁
                for rw_lock in self.rw_locks:
                    rw_lock.acquire_write()
                    acquired_locks.append(rw_lock)

                # 收集所有任务
                for shard in self.shards:
                    all_tasks.update(shard)

            finally:
                # 释放所有写锁
                for rw_lock in reversed(acquired_locks):
                    try:
                        rw_lock.release_write()
                    except RuntimeError as e:
                        logging.getLogger(__name__).warning(
                            f"释放锁时遇到 RuntimeError: {e}，可能锁状态不一致"
                        )
                    except Exception as e:
                        logging.getLogger(__name__).error(
                            f"释放锁时遇到未预期异常 [{type(e).__name__}]: {e}"
                        )

            # 创建新的分片结构
            new_shards: List[Dict[str, TaskStatusDict]] = [dict() for _ in range(new_shard_count)]
            new_rwlocks: List[ReadWriteLock] = [ReadWriteLock() for _ in range(new_shard_count)]
            new_expiry_heaps: List[List[Tuple[float, str]]] = [[] for _ in range(new_shard_count)]

            # 重新分配任务到新的分片
            for task_id, status in all_tasks.items():
                new_shard_idx = hash(task_id) % new_shard_count
                new_shards[new_shard_idx][task_id] = status

                # 重新计算过期时间堆
                if status.get("status") in ("completed", "failed", "cancelled"):
                    end_time = status.get("end_time")
                    if end_time:
                        expiry_time = end_time + self.ttl
                        heapq.heappush(new_expiry_heaps[new_shard_idx], (expiry_time, task_id))

            # 原子性地替换旧的分片结构
            self.shards = new_shards
            self.rw_locks = new_rwlocks
            self.expiry_heaps = new_expiry_heaps
            self.shard_count = new_shard_count

        return True


class BatchedStatusUpdater:
    """
    批量状态更新器

    收集多个状态更新，批量提交到分片存储，减少锁获取次数，提升写入性能。
    支持按批量大小和刷新间隔触发批量提交。

    使用场景：
    - 高并发写入场景，减少状态更新的锁竞争
    - 需要批量处理大量状态更新的场景

    示例::

        def update_func(task_id, status, **kwargs):
            # 实际的更新逻辑
            pass

        updater = BatchedStatusUpdater(
            update_func=update_func,
            batch_size=100,
            flush_interval=0.1
        )

        # 添加更新到批量队列
        updater.update("task_1", "running")
        updater.update("task_2", "completed", result="result")

        # shutdown时自动刷新所有待处理的更新
        updater.shutdown()
    """

    def __init__(
        self,
        update_func: "Callable[..., None]",
        batch_size: int = 100,
        flush_interval: float = 0.1,
    ):
        """
        初始化批量状态更新器

        Args:
            update_func: 实际的状态更新函数，接收 task_id, status, ``**kwargs``
            batch_size: 批量大小，达到此数量时立即刷新
            flush_interval: 刷新间隔（秒），达到此时间间隔时刷新
        """
        self._update_func = update_func
        self.batch_size = batch_size
        self.flush_interval = flush_interval

        # 批量队列：存储 (task_id, status, kwargs)
        self._batch: deque = deque()
        self._batch_lock = threading.Lock()
        self._last_flush = time.time()

    def update(
        self,
        task_id: str,
        status: TaskStatus,
        start_time: Optional[float] = None,
        end_time: Optional[float] = None,
        result: Any = None,
        error: Optional[str] = None,
        submit_time: Optional[float] = None,
    ) -> None:
        """
        添加状态更新到批量队列

        Args:
            task_id: 任务ID
            status: 任务状态
            start_time: 任务开始时间（可选）
            end_time: 任务结束时间（可选）
            result: 任务执行结果（可选）
            error: 错误信息（可选）
            submit_time: 任务提交时间（可选）
        """
        update_item = {
            "task_id": task_id,
            "status": status,
            "start_time": start_time,
            "end_time": end_time,
            "result": result,
            "error": error,
            "submit_time": submit_time,
        }

        with self._batch_lock:
            self._batch.append(update_item)

            # 检查是否需要刷新
            current_time = time.time()
            time_since_last_flush = current_time - self._last_flush

            # 如果批量大小达到阈值或超过刷新间隔，立即刷新
            if len(self._batch) >= self.batch_size or time_since_last_flush >= self.flush_interval:
                self._last_flush = current_time
                self._flush()

    def check_and_flush(self) -> None:
        """
        手动检查并执行批量刷新

        可以在外部定期调用此方法以触发定时刷新。
        """
        self._check_and_flush()

    def _flush(self) -> None:
        """刷新批量更新（需要在 batch_lock 保护下调用）"""
        if not self._batch:
            return

        # 获取批量数据（在锁保护下）
        batch_data = list(self._batch)
        self._batch.clear()

        # 释放锁后执行更新
        # 注意：这里假设调用者已经持有锁，我们需要在finally中重新获取
        # 但由于调用者可能使用with语句，我们不使用release/acquire
        # 而是直接执行更新（锁仍在持有状态，但允许其他操作等待）
        try:
            for item in batch_data:
                try:
                    self._update_func(
                        item["task_id"],
                        item["status"],
                        start_time=item["start_time"],
                        end_time=item["end_time"],
                        result=item["result"],
                        error=item["error"],
                        submit_time=item["submit_time"],
                    )
                except Exception as e:
                    # 记录错误但不影响其他更新
                    logging.getLogger(__name__).error(
                        f"批量更新任务状态失败 [{type(e).__name__}]: {e}", exc_info=True
                    )
        except Exception:
            # 如果执行更新出错，重新将数据放回队列
            with self._batch_lock:
                self._batch.extend(batch_data)
            raise

    def _check_and_flush(self) -> None:
        """检查是否需要刷新批量更新（基于时间间隔）"""
        with self._batch_lock:
            if not self._batch:
                return

            now = time.time()
            if now - self._last_flush >= self.flush_interval:
                self._last_flush = now
                self._flush()

    def force_flush(self) -> int:
        """
        强制刷新所有待处理的更新

        Returns:
            int: 刷新前队列中的更新数量
        """
        with self._batch_lock:
            pending_count = len(self._batch)
            if pending_count > 0:
                self._flush()
            return pending_count

    def discard(self, task_id: str) -> bool:
        """
        丢弃批量队列中指定任务的未刷新更新

        用于提交失败后的回滚：任务未能入队时，其在批量队列中的 pending
        更新必须被移除，否则延迟刷新会把一条永远不会达终态的状态记录
        写入底层存储。

        Args:
            task_id: 任务ID

        Returns:
            bool: 批量队列中是否存在该任务的更新并被丢弃
        """
        discarded = False
        with self._batch_lock:
            kept = [item for item in self._batch if item["task_id"] != task_id]
            if len(kept) != len(self._batch):
                discarded = True
                self._batch.clear()
                self._batch.extend(kept)
        return discarded

    def get_pending_count(self) -> int:
        """
        获取当前待处理的更新数量

        Returns:
            int: 待处理的更新数量
        """
        with self._batch_lock:
            return len(self._batch)

    def shutdown(self) -> int:
        """
        关闭更新器，刷新所有待处理的更新

        Returns:
            int: 刷新前队列中的更新数量
        """
        return self.force_flush()


class ExceptionRegistry:
    """
    失败任务原始异常注册表

    保留失败任务的异常对象，使 get_task_result 能重抛原始异常
    （类型与消息保真，对齐 concurrent.futures.Future.result() 语义）。

    内存安全说明：
    - 存入前剥离异常的 __traceback__：异常对象默认持有 traceback，
      其帧链会引用任务函数的全部局部变量，死任务因此常驻内存
    - 容量上限默认与任务状态上限一致，超限按插入顺序丢弃最旧条目
    - 注册表条目被清理后（clear_task_status 或容量淘汰），
      get_task_result 回退为 RuntimeError 行为（与历史版本一致）

    线程安全说明：
    - 内部使用锁保护，put/peek/pop/clear 可并发调用
    """

    DEFAULT_MAX_CAPACITY = 10000  # 默认容量上限（与任务状态上限同量级）

    def __init__(self, max_capacity: Optional[int] = None):
        self._max_capacity = (
            max_capacity
            if max_capacity is not None and max_capacity > 0
            else self.DEFAULT_MAX_CAPACITY
        )
        self._exceptions: "OrderedDict[str, BaseException]" = OrderedDict()
        self._lock = threading.Lock()

    def put(self, task_id: str, exc: BaseException) -> None:
        """
        记录任务异常

        存入前剥离 traceback，防止异常对象携带的帧引用链
        将已结束任务的所有局部变量钉在内存中。

        Args:
            task_id: 任务ID
            exc: 任务执行抛出的异常对象
        """
        exc.__traceback__ = None
        with self._lock:
            self._exceptions[task_id] = exc
            self._exceptions.move_to_end(task_id)
            while len(self._exceptions) > self._max_capacity:
                self._exceptions.popitem(last=False)

    def peek(self, task_id: str) -> Optional[BaseException]:
        """
        查看任务异常（不移除）

        使用 peek 而非 pop：get_task_result 可被并发/重复调用，
        每次都应稳定地重抛同一异常，直到条目被显式清理。

        Args:
            task_id: 任务ID

        Returns:
            Optional[BaseException]: 任务异常；无记录时返回 None
        """
        with self._lock:
            return self._exceptions.get(task_id)

    def pop(self, task_id: str) -> Optional[BaseException]:
        """
        取出并移除任务异常

        Args:
            task_id: 任务ID

        Returns:
            Optional[BaseException]: 任务异常；无记录时返回 None
        """
        with self._lock:
            return self._exceptions.pop(task_id, None)

    def clear(self, task_id: Optional[str] = None) -> None:
        """
        清除指定任务异常或清空全部

        Args:
            task_id: 要清除的任务ID。如果为None，则清空全部。
        """
        with self._lock:
            if task_id:
                self._exceptions.pop(task_id, None)
            else:
                self._exceptions.clear()


class PendingCancelRegistry:
    """
    待命任务取消注册表（墓碑 + 出队侧原子认领）

    cancel_task 对尚未出队的任务写入墓碑；worker 出队后、执行前通过
    claim() 原子认领——若任务已被标记取消则丢弃执行。两侧各自是单个
    原子操作，互相排斥，闭合"状态查询为 pending 但任务恰好已被出队"的
    竞态窗口。

    与 Rust 优先级队列的惰性删除哲学一致：队列元素不可按 ID 移除，
    由消费侧（出队后）丢弃。

    条目自清理，清除状态记录时不要动墓碑：墓碑由 worker 出队认领时
    清除，认领标记由任务结束时释放。清掉尚未出队任务的墓碑会让它复活
    （取消返回过 True 却照常执行）。只有队列被整体清空之后（shutdown）
    才整体清空注册表。

    线程安全说明：
    - claim / release 在每个任务的执行路径上，不取锁：各自是单个原子
      字典操作（dict.setdefault / dict.pop）
    - try_cancel / revert / discard_claimed / clear 是稀有侧，在锁内执行
    - **两侧的每个操作都必须保持为单个原子操作**：任何一侧拆成"先查
      再写"，另一侧就能插进中间，重新打开"取消返回 True 而任务照常
      执行"的窗口。锁只串行化稀有侧，不再与 claim / release 互斥
    - 条目生命周期：claim 写入认领 → release 移除（执行结束）；
      或 try_cancel 写入墓碑 → claim 命中移除 / revert 撤回 /
      discard_claimed 清认领标记（墓碑留下）/ clear 整体清空
    """

    _CANCELLED = "cancelled"
    _CLAIMED = "claimed"

    def __init__(self) -> None:
        self._entries: Dict[str, str] = {}
        self._lock = threading.Lock()

    def try_cancel(self, task_id: str) -> bool:
        """
        尝试写入取消墓碑

        Args:
            task_id: 任务ID

        Returns:
            bool: True 表示墓碑写入成功（任务尚未被 worker 认领）；
                False 表示任务已被 worker 认领（即将或正在执行）
        """
        with self._lock:
            if task_id in self._entries:
                return False
            # 用 setdefault 而不是直接赋值：上面的预查与写入之间，worker
            # 可能已经认领（claim 不取锁）——直接赋值会盖掉认领标记
            return self._entries.setdefault(task_id, self._CANCELLED) == self._CANCELLED

    def claim(self, task_id: str) -> bool:
        """
        worker 出队侧原子认领

        Args:
            task_id: 任务ID

        Returns:
            bool: True 表示任务已被取消（命中墓碑并清除），应跳过执行；
                False 表示认领成功，正常执行
        """
        if self._entries.setdefault(task_id, self._CLAIMED) == self._CLAIMED:
            return False
        # 已有墓碑：清除并丢弃任务。若在此与 pop 之间墓碑被 cancel_task
        # 的复查撤回，pop 落空，无副作用
        self._entries.pop(task_id, None)
        return True

    def release(self, task_id: str) -> None:
        """释放执行认领（任务执行结束时调用，防条目常驻）

        条目此时只能是认领标记或已不存在：认领标记在位期间 try_cancel
        写不进墓碑，所以单个 pop 就够了。
        """
        self._entries.pop(task_id, None)

    def revert(self, task_id: str) -> None:
        """撤回尚未命中的取消墓碑（cancel_task 状态复查未过时调用）"""
        with self._lock:
            if self._entries.get(task_id) == self._CANCELLED:
                # 用 pop 而不是 del：预查与删除之间，worker 可能已经认领
                # 并清掉了这个墓碑（claim 不取锁）
                self._entries.pop(task_id, None)

    def discard_claimed(self) -> None:
        """移除全部认领标记，保留墓碑（清除全部状态记录时调用）

        认领标记属于运行中的任务，留着也会在任务结束时由 release 释放；
        墓碑属于尚未出队的已取消任务，清掉会让它们在出队时照常执行。
        """
        with self._lock:
            # 用 pop 而不是 del：列表推导与删除之间，worker 的 release
            # （不取锁）可能已经把某个认领标记清掉
            claimed = [tid for tid, state in self._entries.items() if state == self._CLAIMED]
            for task_id in claimed:
                self._entries.pop(task_id, None)

    def clear(self) -> None:
        """清空全部条目（仅在队列被整体清空之后调用：shutdown）"""
        with self._lock:
            self._entries.clear()


class TaskFuture(Future):
    """
    和标准库 ``concurrent.futures.Future`` 用法相同的对象，由
    ``TaskManager.get_future`` 返回

    用它等结果（``result``）、取异常（``exception``）、挂完成回调
    （``add_done_callback``），用法和标准库的 ``Future`` 一样，也可以直接交给
    ``concurrent.futures`` 的 ``wait``、``as_completed``。唯一的区别是
    ``cancel()``：它做的是 ``TaskManager.cancel_task``，排队中的任务取消后保证
    不会被执行。

    关闭任务池时还没开始的任务会被取消：这个对象进入已取消状态，
    ``result()`` 抛 ``CancelledError``。已经在执行的任务不受影响，仍会给出结果。
    """

    def __init__(self, task_id: str, cancel_delegate: Optional[Callable[[str], bool]]):
        super().__init__()
        self._task_id = task_id
        # Optional 仅为容纳 FutureRegistry 构造→bind 的时序窗口；运行期
        # TaskManager 构造内完成 bind，用户可达路径上委托恒已绑定
        self._cancel_delegate = cancel_delegate

    @property
    def task_id(self) -> str:
        """对应的任务 ID"""
        return self._task_id

    def cancel(self) -> bool:
        """
        取消还没开始执行的任务，返回是否取消成功

        做的就是 ``TaskManager.cancel_task``：还在排队的任务取消成功，并保证不会
        执行，返回 True；已经在运行或已经结束的返回 False
        """
        if self._cancel_delegate is None:
            return False
        return self._cancel_delegate(self._task_id)


class FutureRegistry:
    """
    任务完成通知注册表（task_id → 等待中的 Future）

    事件驱动完成通知的核心：等待者通过 register() 登记 Future，
    worker 完成路径通过 resolve/resolve_exception/resolve_cancelled
    即时回填结果并唤醒等待者（Condition notify，零轮询）。

    内存安全说明：
    - 条目仅在飞等待者：register 时写入、resolve 时移除，上限为并发
      等待数，无需 TTL/容量上限
    - 已知边界：shutdown 时仍排在队列中、永远不会执行的任务，其句柄
      不会被回填（等待者不会唤醒，条目留在注册表）——与
      ThreadPoolExecutor.shutdown() 默认行为一致；已开始执行的任务不受
      影响，完成后照常回填
    - 与任务状态记录生命周期解耦：clear_task_status 不影响在飞
      等待，worker 完成时照常回填

    线程安全说明：
    - 内部使用锁保护，register/resolve 可并发调用；resolve 系列在没有
      登记句柄时不取锁直接返回（见各方法说明）
    - resolve 前后与 register 的竞态由调用方（get_future 的
      register-后-复查模式）闭合；set_result/set_exception 对已决
      Future 抛 InvalidStateError，统一吞掉作为双路回填防御
    """

    def __init__(self, cancel_delegate: Optional[Callable[[str], bool]] = None) -> None:
        self._futures: Dict[str, TaskFuture] = {}
        self._lock = threading.Lock()
        # TaskFuture.cancel 委托的目标（TaskManager.cancel_task），
        # 由 TaskManager 构造完成后经 bind() 注入，避免循环构造
        self._cancel_delegate = cancel_delegate

    def bind(self, cancel_delegate: Callable[[str], bool]) -> None:
        """注入句柄取消委托（TaskManager.cancel_task，仅构造期调用一次）"""
        self._cancel_delegate = cancel_delegate

    def new_future(self, task_id: str) -> TaskFuture:
        """
        创建不登记的独立句柄（已终态任务使用：无在飞等待者，
        由创建方直接回填，不经 resolve 路径）
        """
        return TaskFuture(task_id, self._cancel_delegate)

    def register(self, task_id: str) -> TaskFuture:
        """
        登记等待者（并发等待者共享同一 Future）

        Args:
            task_id: 任务ID

        Returns:
            TaskFuture: 该任务的等待句柄（已登记则复用既有句柄）
        """
        with self._lock:
            future = self._futures.get(task_id)
            if future is None:
                future = TaskFuture(task_id, self._cancel_delegate)
                self._futures[task_id] = future
            return future

    def resolve(self, task_id: str, result: Any) -> None:
        """
        任务成功完成：回填结果并唤醒等待者（无等待者时零开销）

        没有登记任何句柄时直接返回，不取锁：这是每个任务都会走到的
        路径，而绝大多数任务没有等待者。此刻为空、随后才有等待者登记的
        情形由 get_future 的"登记后复查状态"闭合，不依赖这里的锁。

        Args:
            task_id: 任务ID
            result: 任务执行结果
        """
        if not self._futures:
            return
        with self._lock:
            future = self._futures.pop(task_id, None)
        if future is not None:
            try:
                future.set_result(result)
            except InvalidStateError:
                pass  # 迟到的回填（等待者已按终态自查回填）

    def resolve_exception(self, task_id: str, error: Any) -> None:
        """
        任务失败：回填异常并唤醒等待者（无等待者时零开销）

        与 get_task_result 的回退口径一致：BaseException 直接回填
        （原始异常保真）；str 仅在状态里存在，回填 RuntimeError。

        Args:
            task_id: 任务ID
            error: 任务异常对象或错误信息字符串
        """
        if not self._futures:
            return
        if isinstance(error, BaseException):
            exc: BaseException = error
        else:
            exc = RuntimeError(f"任务 {task_id} 执行失败: {error}")
        with self._lock:
            future = self._futures.pop(task_id, None)
        if future is not None:
            try:
                future.set_exception(exc)
            except InvalidStateError:
                pass

    def resolve_cancelled(self, task_id: str) -> None:
        """
        任务被取消：以标准库被取消状态机终结句柄

        两步复刻 TPE 出队侧状态机：Future.cancel(future)（绕开
        TaskFuture.cancel 的 cancel_task 委托，防递归）把 PENDING
        置为 CANCELLED，再经基类 set_running_or_notify_cancel（未被
        TaskFuture 覆写）把 CANCELLED 置为 CANCELLED_AND_NOTIFIED——
        stdlib wait/as_completed 仅把该终态计入 done。等待者
        result() 将抛 CancelledError，cancelled() 为 True，与
        Future.cancel 语义一致。

        Args:
            task_id: 任务ID
        """
        if not self._futures:
            return
        with self._lock:
            future = self._futures.pop(task_id, None)
        if future is not None:
            Future.cancel(future)
            future.set_running_or_notify_cancel()


class TaskStatusManager:
    """
    任务状态管理器

    负责任务状态的存储、更新和查询。
    使用分片锁和优先级队列优化性能，支持高并发操作。
    支持批量状态更新，减少锁获取次数，提升写入性能。

    线程安全说明：
    - 使用分片锁，不同分片的操作可以并发执行
    - 同一分片内的操作串行化，保证线程安全
    - 清理操作支持增量清理，避免长时间阻塞
    - 批量更新器内部使用队列和锁，保证线程安全
    """

    # 配置常量
    DEFAULT_SHARD_COUNT = 16  # 默认分片数量
    DEFAULT_MAX_CLEANUP_PER_BATCH = 100  # 每次清理的最大任务数量

    # 批量更新配置
    DEFAULT_BATCH_SIZE = 100  # 默认批量大小
    DEFAULT_BATCH_FLUSH_INTERVAL = 0.1  # 默认批量刷新间隔（秒）

    def __init__(
        self,
        logger: logging.Logger,
        task_status_ttl: int,
        max_task_status_count: int,
        shard_count: Optional[int] = None,
        batch_size: Optional[int] = None,
        batch_flush_interval: Optional[float] = None,
    ):
        """
        初始化任务状态管理器

        Args:
            logger: 日志记录器
            task_status_ttl: 任务状态TTL（秒）
            max_task_status_count: 最大任务状态数量
            shard_count: 分片数量，默认从环境变量 TASK_STATUS_SHARD_COUNT 读取，或使用16
            batch_size: 批量更新大小（可选，默认使用类常量）
            batch_flush_interval: 批量刷新间隔（秒）（可选，默认使用类常量）
        """
        self.logger = logger
        self.task_status_ttl = task_status_ttl
        self.max_task_status_count = max_task_status_count

        # 从环境变量读取分片数量，默认16
        if shard_count is None:
            shard_count_env = os.getenv("TASK_STATUS_SHARD_COUNT")
            if shard_count_env:
                try:
                    shard_count = int(shard_count_env)
                    if shard_count < 1:
                        self.logger.warning(
                            f"无效的 TASK_STATUS_SHARD_COUNT: {shard_count}，使用默认值 {self.DEFAULT_SHARD_COUNT}"
                        )
                        shard_count = self.DEFAULT_SHARD_COUNT
                except ValueError:
                    self.logger.warning(
                        f"无效的 TASK_STATUS_SHARD_COUNT 格式: {shard_count_env}，使用默认值 {self.DEFAULT_SHARD_COUNT}"
                    )
                    shard_count = self.DEFAULT_SHARD_COUNT
            else:
                shard_count = self.DEFAULT_SHARD_COUNT

        # 使用分片存储（通过适配器优先使用 Rust 实现）
        # 使用延迟导入避免循环导入
        from ._adapters import get_sharded_status_store

        self.sharded_status = get_sharded_status_store(shard_count, task_status_ttl)

        # 原始异常注册表（容量与状态上限一致，避免与状态清理行为脱节）
        self.exception_registry = ExceptionRegistry(max_capacity=max_task_status_count)

        # 待命任务取消注册表（cancel_task 写墓碑，worker 出队侧原子认领丢弃）
        self.pending_cancel_registry = PendingCancelRegistry()

        # 任务完成通知注册表（等待者登记 Future，worker 完成路径即时回填；
        # 句柄取消委托由 TaskManager 构造完成后注入）
        self.future_registry = FutureRegistry()

        # 关闭标志：shutdown 清空存储前置位，此后迟到状态写入一律丢弃
        # （防 in-flight 任务把"幽灵复活"状态写回已清空的表）
        self._closed = False

        # 批量更新配置
        self._batch_size = batch_size if batch_size is not None else self.DEFAULT_BATCH_SIZE
        self._batch_flush_interval = (
            batch_flush_interval
            if batch_flush_interval is not None
            else self.DEFAULT_BATCH_FLUSH_INTERVAL
        )

        # 初始化批量更新器
        self._batch_updater: Optional[BatchedStatusUpdater] = None
        self._use_batch_update = True

        # 自动初始化批量更新器
        self.enable_batch_update(True)

    def enable_batch_update(self, enabled: bool = True) -> None:
        """
        启用或禁用批量更新

        Args:
            enabled: 是否启用批量更新
        """
        self._use_batch_update = enabled

        if enabled and self._batch_updater is None:
            # 初始化批量更新器
            self._batch_updater = BatchedStatusUpdater(
                update_func=self._do_update_task_status,
                batch_size=self._batch_size,
                flush_interval=self._batch_flush_interval,
            )
        elif not enabled and self._batch_updater is not None:
            # 刷新并禁用批量更新
            self._batch_updater.shutdown()
            self._batch_updater = None

    def _do_update_task_status(
        self,
        task_id: str,
        status: TaskStatus,
        start_time: Optional[float] = None,
        end_time: Optional[float] = None,
        result: Any = None,
        error: Optional[str] = None,
        submit_time: Optional[float] = None,
    ) -> None:
        """
        实际执行状态更新（批量更新回调）

        Args:
            task_id: 任务ID
            status: 任务状态
            start_time: 任务开始时间（可选）
            end_time: 任务结束时间（可选）
            result: 任务执行结果（可选）
            error: 错误信息（可选）
            submit_time: 任务提交时间（可选）
        """
        # shutdown 后拒写（幽灵复活防护）：shutdown 已清空存储，in-flight
        # 任务迟到的终态写入会把"复活"状态写回已清空的表。写入路径全部
        # 收敛于此（批量 flush 回调与直写入口共用），一处判断全覆盖。
        if self._closed:
            self.logger.debug("状态管理器已关闭，丢弃任务 %s 的迟到状态写入: %s", task_id, status)
            return

        # 获取当前状态（如果存在）
        current_status = self.sharded_status.get_status(task_id) or {}

        # 合并任务状态
        new_status = self._merge_task_status(
            current_status, status, start_time, end_time, result, error, submit_time
        )

        # 更新分片存储
        self.sharded_status.update_status(task_id, new_status, current_status)

    def _merge_task_status(
        self,
        current_status: TaskStatusDict,
        status: TaskStatus,
        start_time: Optional[float] = None,
        end_time: Optional[float] = None,
        result: Any = None,
        error: Optional[str] = None,
        submit_time: Optional[float] = None,
    ) -> TaskStatusDict:
        """
        合并任务状态字段

        Args:
            current_status: 当前任务状态
            status: 新的任务状态
            start_time: 任务开始时间（可选）
            end_time: 任务结束时间（可选）
            result: 任务执行结果（可选）
            error: 错误信息（可选）
            submit_time: 任务提交时间（可选）

        Returns:
            TaskStatusDict: 合并后的任务状态字典
        """
        new_status: TaskStatusDict = {"status": status}

        # 保留或设置时间字段
        if submit_time is not None:
            new_status["submit_time"] = submit_time
        elif "submit_time" in current_status:
            new_status["submit_time"] = current_status["submit_time"]

        # start_time 处理逻辑：
        # 1. 如果提供了新的 start_time，使用新的
        # 2. 如果没有提供但已存在 start_time，保留旧的
        # 3. 如果提供了但为 None，不设置（保持原值或使用默认）
        if start_time is not None:
            new_status["start_time"] = start_time
        elif "start_time" in current_status:
            new_status["start_time"] = current_status["start_time"]

        if end_time is not None:
            new_status["end_time"] = end_time
        elif "end_time" in current_status:
            new_status["end_time"] = current_status["end_time"]

        if result is not None:
            new_status["result"] = result
        elif "result" in current_status:
            new_status["result"] = current_status["result"]

        if error is not None:
            new_status["error"] = error
        elif "error" in current_status:
            new_status["error"] = current_status["error"]

        return new_status

    def update_task_status(
        self,
        task_id: str,
        status: TaskStatus,
        start_time: Optional[float] = None,
        end_time: Optional[float] = None,
        result: Any = None,
        error: Optional[str] = None,
        submit_time: Optional[float] = None,
    ) -> None:
        """
        更新任务状态（线程安全）

        Args:
            task_id: 任务ID
            status: 任务状态（pending, running, completed, failed, cancelled）
            start_time: 任务开始时间（可选）
            end_time: 任务结束时间（可选）
            result: 任务执行结果（可选）
            error: 错误信息（可选）
            submit_time: 任务提交时间（可选，仅用于pending状态）

        Note:
            此方法会保留已存在的 start_time，除非明确提供新的 start_time。
        """
        if self._use_batch_update and self._batch_updater is not None:
            # 使用批量更新（缓冲区延迟刷新，非立即可见）
            # 使用批量更新
            self._batch_updater.update(
                task_id,
                status,
                start_time=start_time,
                end_time=end_time,
                result=result,
                error=error,
                submit_time=submit_time,
            )
        else:
            # 直接更新
            self._do_update_task_status(
                task_id,
                status,
                start_time=start_time,
                end_time=end_time,
                result=result,
                error=error,
                submit_time=submit_time,
            )

    def update_task_status_immediate(
        self,
        task_id: str,
        status: TaskStatus,
        start_time: Optional[float] = None,
        end_time: Optional[float] = None,
        result: Any = None,
        error: Optional[str] = None,
        submit_time: Optional[float] = None,
    ) -> None:
        """
        立即写入任务状态（绕过批量缓冲，同步直达存储）

        终态强一致写路径：调用返回后 get_task_status 立即可见。
        供 cancel_task 等需要取消即生效的语义使用；调用方须自行
        丢弃该任务在批量缓冲区中的旧更新（discard_task_status），
        防止延迟刷新覆盖本写入。

        Args:
            task_id: 任务ID
            status: 任务状态（pending, running, completed, failed, cancelled）
            start_time: 任务开始时间（可选）
            end_time: 任务结束时间（可选）
            result: 任务执行结果（可选）
            error: 错误信息（可选）
            submit_time: 任务提交时间（可选，仅用于pending状态）
        """
        self._do_update_task_status(
            task_id,
            status,
            start_time=start_time,
            end_time=end_time,
            result=result,
            error=error,
            submit_time=submit_time,
        )

    def get_task_status(self, task_id: str) -> Optional[TaskStatusDict]:
        """
        获取任务状态

        Args:
            task_id: 任务ID

        Returns:
            Optional[TaskStatusDict]: 任务状态字典，如果任务不存在则返回None
        """
        return self.sharded_status.get_status(task_id)

    def clear_task_status(self, task_id: Optional[str] = None) -> None:
        """
        清除指定任务状态或所有任务状态

        不影响尚未出队的已取消任务：它们的墓碑留在取消注册表里，由
        worker 出队认领时清除，任务照常被丢弃。清除状态记录不会让一个
        cancel_task 返回过 True 的任务复活。

        Args:
            task_id: 要清除的任务ID。如果为None，则清除所有任务状态。
        """
        if task_id:
            self.exception_registry.clear(task_id)
            # 不动取消注册表：清掉墓碑会让尚未出队的已取消任务复活；
            # 运行中任务的认领标记在其结束时自行释放
            self.sharded_status.remove_status(task_id)
            self.logger.info(f"已清除任务状态: {task_id}")
        else:
            self.exception_registry.clear()
            # 只清认领标记，墓碑留下（理由同上）
            self.pending_cancel_registry.discard_claimed()
            count = self.sharded_status.get_total_count()
            self.sharded_status.clear_all()
            self.logger.info(f"已清除所有任务状态记录（共 {count} 条）")

    def discard_task_status(self, task_id: str) -> bool:
        """
        丢弃缓冲区中该任务的待刷新更新并移除其状态记录

        供提交失败回滚使用：仅调用 clear_task_status 无法撤回仍停留在
        批量缓冲区中的 pending 更新，延迟刷新会把状态记录重新写入，
        留下一条永远不会达终态的幽灵记录。

        Args:
            task_id: 要丢弃的任务ID

        Returns:
            bool: 缓冲区中是否存在该任务的更新并被丢弃
        """
        discarded = False
        if self._batch_updater is not None:
            discarded = self._batch_updater.discard(task_id)
        self.sharded_status.remove_status(task_id)
        return discarded

    def cleanup_old_task_status(self) -> int:
        """
        清理过期的任务状态（增量清理）

        清理策略：
        1. 清理已完成或失败且超过TTL的任务（增量清理，每次最多100个）
        2. 如果任务状态数量超过限制，清理最旧的任务

        Returns:
            int: 清理的任务数量
        """
        cleaned_count = 0

        # 增量清理过期任务（每次最多清理100个，避免长时间阻塞）
        cleaned_count += self.sharded_status.cleanup_expired(
            max_cleanup=self.DEFAULT_MAX_CLEANUP_PER_BATCH
        )

        # 强制执行最大数量限制
        cleaned_count += self.sharded_status.enforce_max_count(self.max_task_status_count)

        if cleaned_count > 0:
            current_count = self.sharded_status.get_total_count()
            self.logger.info(
                f"清理了 {cleaned_count} 个过期任务状态，" f"当前任务状态数: {current_count}"
            )

        return cleaned_count

    def resize_shards(self, new_shard_count: int) -> bool:
        """
        动态调整分片数量

        此方法会重新分配所有任务状态到新的分片结构中。
        由于需要重建所有数据结构，这可能是一个耗时操作，
        建议在低负载时执行或在外部异步执行。

        Args:
            new_shard_count: 新的分片数量，必须为正整数

        Returns:
            bool: 如果调整成功返回True，否则返回False

        Warning:
            此操作会短暂阻塞所有状态更新和查询操作。
            建议在系统初始化时设置合适的分片数量，
            并尽量避免在生产环境中频繁调整。
        """
        if new_shard_count < 1:
            self.logger.warning(f"无效的分片数量: {new_shard_count}，必须大于0")
            return False

        if new_shard_count == self.sharded_status.shard_count:
            self.logger.info(f"分片数量无需调整，当前已是 {new_shard_count}")
            return True

        self.logger.info(
            f"正在调整分片数量从 {self.sharded_status.shard_count} 到 {new_shard_count}"
        )

        success = self.sharded_status.resize_shards(new_shard_count)

        if success:
            self.logger.info(f"分片数量调整成功，当前分片数: {new_shard_count}")
        else:
            self.logger.error(f"分片数量调整失败")

        return success

    def shutdown(self) -> int:
        """
        关闭状态管理器，刷新所有待处理的批量更新

        Returns:
            int: 刷新前待处理的更新数量
        """
        pending_count = 0
        if self._batch_updater is not None:
            pending_count = self._batch_updater.shutdown()
            self._batch_updater = None
        return pending_count

    def close(self) -> None:
        """
        关闭写入面（TaskManager.shutdown 在清空存储之前调用）

        置位后 ``_do_update_task_status`` 丢弃一切迟到写入：shutdown 的
        有界 join 超时返回后仍可能有 in-flight 任务在后台完成，若不拒写，
        其终态会把"幽灵复活"状态写回已清空的状态表。先关写入面、后清空，
        保证清空之后不再有任何写入落库。

        同时整体清空取消注册表：队列此时已被清空，残留的墓碑不会再被
        出队认领清除（清除状态记录的路径为了不让已取消的任务复活，
        是不动墓碑的）。
        """
        self._closed = True
        self.pending_cancel_registry.clear()

    def get_pending_update_count(self) -> int:
        """
        获取当前待处理的更新数量

        Returns:
            int: 待处理的更新数量
        """
        if self._batch_updater is not None:
            return self._batch_updater.get_pending_count()
        return 0
