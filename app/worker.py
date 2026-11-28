# -*- coding: utf-8 -*-
"""单进程后台队列：串行处理、同 vid 去重、状态守卫与异常隔离，避免并发抢 CPU"""
import queue
import threading
import traceback

import control
import db
import events
import pipeline

_q = queue.Queue()
_thread = None                  # 当前 worker 线程，start() 用它判断是否还活着
_start_lock = threading.Lock()
_queued = set()                 # 队列中待处理的 vid（submit 去重）
_queued_lock = threading.Lock()


def _take():
    """取出一个 vid 并立即解除去重占位，之后允许再次 submit（重跑/继续）。"""
    vid = _q.get()
    with _queued_lock:
        _queued.discard(vid)
    return vid


def _loop():
    while True:
        vid = _take()
        try:
            _handle(vid)
        except BaseException:
            # 兜底：任何清理步骤再次失败（含 _Paused 等 BaseException 异常逃逸）
            # 都只记录，绝不让 worker 线程退出
            traceback.print_exc()
        finally:
            _q.task_done()


def _handle(vid):
    v = db.get(vid)
    if not v:                           # 任务在排队期间被删除
        return
    # 不可运行状态：排队期间被暂停/完成/失败，取出后直接跳过
    if v["status"] not in db.RUNNABLE_STATUSES:
        return
    control.mark_running(vid)
    try:
        try:
            pipeline.process(vid)
            # 暂停与入口/完成竞争：pipeline 已返回但状态是 paused，同样按让出处理，
            # 保留 staging 供 resume 后继续（不能在这里回滚，否则备份被提前消费）
            v2 = db.get(vid)
            if v2 and v2["status"] == "paused":
                raise pipeline._Paused()
            # 步骤5：重跑成功（done）提交备份；其它终态统一回滚，绝不丢旧结果
            if db.has_staging(vid):
                if v2 and v2["status"] == "done":
                    db.commit_staging(vid)
                else:
                    db.rollback_staging(vid)
        except pipeline._Canceled:
            pass                        # 任务被删除，正常退出
        except pipeline._Paused:
            # 让出 worker：暂停期间不阻塞后续任务；resume 会无条件重新入队
            pass
    except Exception as e:
        _fail(vid, e)
    finally:
        control.unmark_running(vid)
        _clear_finished_pause(vid)


def _clear_finished_pause(vid):
    """任务已离开 paused 状态（完成/失败/删除）时清掉残留的暂停标志。"""
    try:
        v = db.get(vid)
        if not v or v["status"] != "paused":
            control.clear_pause(vid)
    except Exception:
        pass


def _fail(vid, exc):
    """异常终止：回滚、落库、广播三步各自独立，任一步失败不影响其余步骤。

    任务已让出为 paused 时直接返回：保留 paused 与 staging，等 resume 重跑，
    不在此处标 failed（普通状态写也不能覆盖 paused）。
    """
    try:
        v = db.get(vid)
    except Exception:
        v = None
    if v and v["status"] == "paused":
        return
    msg = f"{type(exc).__name__}: {exc}"
    try:
        if db.has_staging(vid):
            db.rollback_staging(vid)    # 异常也要恢复旧结果
    except Exception:
        traceback.print_exc()
    try:
        db.update(vid, status="failed", stage="异常终止", error=msg[:800],
                  finished_at=db.now())
    except Exception:
        traceback.print_exc()
    try:
        events.publish(vid, {"type": "status", "status": "failed",
                             "error": msg[:300]})
    except Exception:
        traceback.print_exc()


def start():
    """启动 worker；若已有线程存活则不重复启动，线程已死则拉起新线程。"""
    global _thread
    with _start_lock:
        if _thread is not None and _thread.is_alive():
            return False
        t = threading.Thread(target=_loop, daemon=True, name="worker")
        _thread = t
        t.start()
    return True


def submit(vid):
    """入队；同一 vid 已在队列中时不再重复入队。返回是否真正入队。"""
    with _queued_lock:
        if vid in _queued:
            return False
        _queued.add(vid)
    start()                             # worker 线程死亡时拉起，保证入队后真正可达
    _q.put(vid)
    return True


def pause(vid):
    """暂停：设置协作标志。任务在下一次检查点让出 worker。"""
    ok = control.pause(vid)
    return ok


def resume(vid):
    """继续：清标志；只要回到可运行状态就无条件重新入队（submit 内部去重）。

    不依赖 is_running：让出后到 unmark_running 之前存在竞态窗口，此时
    resume 若判断 is_running 而跳过入队，任务会卡在 processing 无人处理。
    """
    ok = control.resume(vid)
    if ok:
        v = db.get(vid)
        if v and v["status"] in db.RUNNABLE_STATUSES:
            submit(vid)
    return ok


def pending():
    return _q.qsize()
