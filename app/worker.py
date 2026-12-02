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
_running = set()                # 已出队、正在执行的 vid；执行中可能被“继续”重新入队
_running_lock = threading.Lock()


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
    with _running_lock:
        _running.add(vid)
    epoch = int(v.get("result_epoch") or 0)
    try:
        try:
            pipeline.process(vid)
            # 暂停与入口/完成竞争：pipeline 已返回但状态是 paused，同样按让出处理，
            # 保留 staging 供 resume 后继续（不能在这里回滚，否则备份被提前消费）
            try:
                v2 = db.get(vid)
            except Exception:
                # pipeline 已正常返回，后续查询抖不能把成功任务改写成 failed。
                traceback.print_exc()
                return
            if v2 and v2["status"] == "paused":
                raise pipeline._Paused()
            # 步骤5：重跑成功（done）提交备份；其它终态统一回滚，绝不丢旧结果。
            # done 已经落库，提交/查询备份失败只记录：不回滚新结果，也不把
            # done 改写成 failed，备份残留保持原样。
            if v2 and v2["status"] == "done":
                try:
                    if db.has_staging(vid):
                        db.commit_staging(vid, epoch)
                except Exception:
                    traceback.print_exc()
            elif db.has_staging(vid):
                db.rollback_staging(vid)
        except pipeline._Canceled:
            pass                        # 任务被删除，正常退出
        except pipeline._Paused:
            # 让出 worker：暂停期间不阻塞后续任务；resume 会无条件重新入队
            pass
    except Exception as e:
        _fail(vid, e)
    finally:
        # 执行结束（含异常逃逸）先解除运行标记，队列视图才不会永久少这一项
        with _running_lock:
            _running.discard(vid)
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

    pipeline 已落 done（或本轮结果已完整）后异常同样直接返回：完成结果不能被
    改写成 failed，残留的完整轮次备份也不能在这里被消费。
    """
    try:
        v = db.get(vid)
    except Exception:
        v = None
    if v and (v["status"] == "paused" or v["status"] == "done"
              or int(v.get("result_complete") or 0)):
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

    执行中“继续”会先把 vid 重新入队，worker 在下个检查点让出后接着跑；
    运行集合只服务于队列视图与计数，不改变这里重新入队的行为。
    """
    ok = control.resume(vid)
    if ok:
        v = db.get(vid)
        if v and v["status"] in db.RUNNABLE_STATUSES:
            submit(vid)
    return ok


def pending_ids():
    """等待中的任务快照（FIFO）：只保留还会执行、且不重复的 vid。

    列表接口用同一份快照同时算队列计数和 queue_position，两者必须同源。
    已删除、暂停/终态的任务不会再执行；正在执行的 vid 可能因“继续”被重新
    入队，但此刻它不在等待，同样不能计入。
    """
    with _q.mutex:
        raw = list(_q.queue)
    with _running_lock:
        running = set(_running)
    out, seen = [], set()
    for vid in raw:
        if vid in seen or vid in running:
            continue
        seen.add(vid)
        row = db.get(vid)
        if row and row["status"] in db.RUNNABLE_STATUSES:
            out.append(vid)
    # 快照之后才被取走的任务可能刚好开始执行：以最新运行集合再收一次口
    with _running_lock:
        return [vid for vid in out if vid not in _running]


def pending():
    return len(pending_ids())
