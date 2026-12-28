"""
工具进度回调机制

允许后端工具在执行过程中报告进度，前端通过 SSE 实时显示。
使用全局字典 + 线程 ID 支持线程池执行。
"""
from __future__ import annotations

import logging
import threading
from queue import Queue, Empty
from typing import Optional

logger = logging.getLogger(__name__)

# 全局进度队列注册表（线程 ID → Queue）
_progress_queues: dict[int, Queue] = {}
_lock = threading.Lock()

# 进度队列最大长度
MAX_PROGRESS_QUEUE = 20


def register_progress_queue(queue: Queue) -> None:
    """注册当前线程的进度队列"""
    tid = threading.current_thread().ident
    if tid is None:
        return
    with _lock:
        _progress_queues[tid] = queue


def unregister_progress_queue() -> None:
    """注销当前线程的进度队列"""
    tid = threading.current_thread().ident
    if tid is None:
        return
    with _lock:
        _progress_queues.pop(tid, None)


def get_progress_queue() -> Optional[Queue]:
    """获取当前线程的进度队列"""
    tid = threading.current_thread().ident
    if tid is None:
        return None
    with _lock:
        return _progress_queues.get(tid)


def report_progress(step: str, detail: str = "") -> None:
    """报告进度（工具函数调用）

    Args:
        step: 步骤名称，如 "获取持仓"
        detail: 可选的详细信息
    """
    queue = get_progress_queue()
    if queue is not None:
        try:
            queue.put_nowait({"step": step, "detail": detail})
        except Exception as e:
            # 队列满时丢弃，不阻塞工具执行
            logger.debug("进度队列已满，丢弃进度信息: step=%s, detail=%s", step, detail)


class ProgressContext:
    """进度上下文管理器"""

    def __init__(self) -> None:
        self.queue: Queue = Queue(maxsize=MAX_PROGRESS_QUEUE)

    def __enter__(self) -> ProgressContext:
        register_progress_queue(self.queue)
        return self

    def __exit__(self, *args: object) -> None:
        unregister_progress_queue()

    def get_events(self) -> list[dict]:
        """获取所有未读的进度事件"""
        events = []
        while True:
            try:
                event = self.queue.get_nowait()
                events.append(event)
            except Empty:
                break
        return events
