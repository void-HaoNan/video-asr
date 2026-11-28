# -*- coding: utf-8 -*-
"""任务运行控制：协作式暂停/继续。

设计要点：
- 每个任务一个 threading.Event（set = 处于暂停），pipeline 在检查点读取；
- 检查点位于阶段边界与 ASR 每段回调处，不在检查点阻塞：pipeline 抛协作异常
  让出唯一 worker，暂停期间后续任务照常处理；
- 暂停状态写入 SQLite：pause/resume 用 db.transition 原子迁移，只允许在
  paused 命中时恢复，普通状态写不会覆盖 paused（见 db.update）；
  前端通过列表轮询 / SSE status 事件获得反馈；
- 任务被删除时，检查点检测到记录消失并抛取消异常，避免 worker 永久挂起。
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
    """暂停任务。幂等；终态任务不可暂停。返回是否成功。

    用 db.transition 做原子迁移：只有当前仍处于可运行状态时才写入 paused，
    避免与 worker 的 done/failed 终态写入交错覆盖。
    """
    v = db.get(vid)
    if not v:
        return False
    st = v["status"]
    if st == "paused":
        return True
    if st not in db.RUNNABLE_STATUSES:
        return False
    with _lock:
        _prev_status[vid] = st
    _flag(vid).set()                    # 先置标志，让 worker 尽快在下个检查点让出
    if not db.transition(vid, db.RUNNABLE_STATUSES, status="paused", stage="已暂停"):
        cur = db.get(vid)
        if not (cur and cur["status"] == "paused"):
            # 状态已非可运行（worker 已完成/失败等）：撤销本次暂停标志
            clear_pause(vid)
            return False
        # 并发中另一路已置为 paused，保留标志，视为成功
        return True
    events.publish(vid, {"type": "status", "status": "paused", "stage": "已暂停"})
    return True


def resume(vid):
    """继续任务。解除暂停标志并恢复状态；排队/重新入队由 worker.resume 负责。

    resume 只在 paused 命中后才生效：用 db.transition 保证 paused→运行态
    是原子的，不会覆盖 worker 已写入的 done/failed。
    """
    v = db.get(vid)
    if not v:
        return False
    if v["status"] != "paused":
        return False
    with _lock:
        prev = _prev_status.pop(vid, "processing")
    if prev not in db.RUNNABLE_STATUSES:
        prev = "processing"
    if not db.transition(vid, ("paused",), status=prev, stage="继续处理"):
        clear_pause(vid)
        return False
    _flag(vid).clear()
    events.publish(vid, {"type": "status", "status": prev, "stage": "继续处理"})
    return True


def is_paused(vid):
    """任务当前是否处于暂停（只读内存标志，不做数据库查询）。"""
    with _lock:
        f = _flags.get(vid)
        return bool(f is not None and f.is_set())


def clear_pause(vid):
    """清除暂停标志（任务已离开 paused 状态或已删除时调用）。"""
    with _lock:
        _flags.pop(vid, None)
        _prev_status.pop(vid, None)


def forget(vid):
    """任务删除后清理内存状态。"""
    with _lock:
        _flags.pop(vid, None)
        _prev_status.pop(vid, None)
        _running.discard(vid)
