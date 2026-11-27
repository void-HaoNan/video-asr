# -*- coding: utf-8 -*-
"""任务运行控制：协作式暂停/继续。

设计要点：
- 每个任务一个 threading.Event（set = 处于暂停），由 worker 线程在检查点等待；
- 检查点位于阶段边界与 ASR 每段回调处，不打断正在执行的单次阻塞调用；
- 暂停状态写入 SQLite，前端通过列表轮询 / SSE status 事件获得反馈；
- 任务被删除时，等待循环会检测到记录消失并退出，避免 worker 永久挂起。
"""
import threading

import db
import events

_flags = {}          # vid -> threading.Event （set 表示暂停中）
_prev_status = {}    # vid -> 暂停前的状态，恢复时还原
_lock = threading.RLock()
_running = set()     # 当前正在 pipeline.process 中的任务


def _flag(vid):
    with _lock:
        f = _flags.get(vid)
        if f is None:
            f = threading.Event()
            _flags[vid] = f
        return f


def is_paused(vid):
    return _flag(vid).is_set()


def is_running(vid):
    with _lock:
        return vid in _running


def mark_running(vid):
    with _lock:
        _running.add(vid)


def unmark_running(vid):
    with _lock:
        _running.discard(vid)


def pause(vid):
    """暂停任务。幂等；终态任务不可暂停。返回是否成功。"""
    v = db.get(vid)
    if not v:
        return False
    st = v["status"]
    if st == "paused":
        return True
    if st not in ("pending", "downloading", "processing"):
        return False
    _flag(vid).set()
    with _lock:
        _prev_status[vid] = st
    db.update(vid, status="paused", stage="已暂停")
    events.publish(vid, {"type": "status", "status": "paused", "stage": "已暂停"})
    return True


def resume(vid):
    """继续任务。只解除暂停标志；排队/重新入队由 worker.resume 负责。"""
    v = db.get(vid)
    if not v or v["status"] != "paused":
        return False
    _flag(vid).clear()
    with _lock:
        prev = _prev_status.pop(vid, "processing")
    if prev not in ("pending", "downloading", "processing"):
        prev = "processing"
    db.update(vid, status=prev, stage="继续处理")
    events.publish(vid, {"type": "status", "status": prev, "stage": "继续处理"})
    return True


def wait_if_paused(vid):
    """检查点：暂停时阻塞等待恢复。任务被删除返回 False，否则 True。"""
    f = _flag(vid)
    if not f.is_set():
        return bool(db.get(vid))
    while f.is_set():
        if not db.get(vid):
            f.clear()
            return False
        f.wait(0.4)
    return bool(db.get(vid))


def forget(vid):
    """任务删除后清理内存状态。"""
    with _lock:
        _flags.pop(vid, None)
        _prev_status.pop(vid, None)
        _running.discard(vid)
