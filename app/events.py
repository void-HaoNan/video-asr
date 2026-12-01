# -*- coding: utf-8 -*-
"""线程内事件总线。

worker 线程在转写过程中广播事件，SSE 端点（async 生成器）跨线程消费。
每个订阅者持有独立队列，慢消费者只丢弃自己的旧事件，绝不阻塞流水线。
"""
import collections
import queue
import threading
import time

_lock = threading.RLock()
_subs = {}                 # vid -> set(queue.Queue)
_recent = {}               # vid -> deque of event（含 seq/ts）
_seq = {}                  # vid -> 累计序号
MAX_RECENT = 500
MAX_QUEUE = 128


def subscribe(vid):
    """订阅某任务的实时事件，返回线程安全队列。"""
    q = queue.Queue(maxsize=MAX_QUEUE)
    with _lock:
        _subs.setdefault(vid, set()).add(q)
    return q


def unsubscribe(vid, q):
    with _lock:
        s = _subs.get(vid)
        if s is not None:
            s.discard(q)
            if not s:
                _subs.pop(vid, None)


def publish(vid, event):
    """广播事件。可从任意线程调用，不等待消费者。"""
    with _lock:
        seq = _seq.get(vid, 0) + 1
        _seq[vid] = seq
        item = dict(event)
        item["seq"] = seq
        item["ts"] = round(time.time(), 3)
        _recent.setdefault(vid, collections.deque(maxlen=MAX_RECENT)).append(item)
        targets = tuple(_subs.get(vid, ()))
    for q in targets:
        try:
            q.put_nowait(item)
        except queue.Full:
            # 慢消费者：丢弃自己队列里最旧的一条，保证新事件可达
            try:
                q.get_nowait()
            except queue.Empty:
                pass
            try:
                q.put_nowait(item)
            except queue.Full:
                pass


def recent(vid, after_seq=0):
    """取指定序号之后的缓冲事件，供 SSE 重连补发。"""
    with _lock:
        return [e for e in _recent.get(vid, ()) if e.get("seq", 0) > after_seq]


def current_seq(vid):
    """当前已发布事件序号；快照据此让客户端丢弃更旧的重放事件。"""
    with _lock:
        return _seq.get(vid, 0)


def clear(vid):
    """任务结束/删除后释放缓冲（保留订阅者，连接关闭时自行退订）。

    刻意不清 _seq：seq 必须对同一视频单调递增，否则客户端带
    after=<旧游标> 重连时会把清理后的事件全部误判为已收到。
    """
    with _lock:
        _recent.pop(vid, None)


def forget(vid):
    """任务删除后彻底清空缓冲与序号：_recent 与 _seq 一并移除。

    与 clear 的区别：clear 用于正常轮次，保留 seq 保证重连游标单调；
    forget 用于任务被删除，避免删除后残留的 seq 影响后续事件判定。
    """
    with _lock:
        _recent.pop(vid, None)
        _seq.pop(vid, None)


