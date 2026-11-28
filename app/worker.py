# -*- coding: utf-8 -*-
"""单进程后台队列：串行处理，避免多人并发抢 CPU"""
import queue
import threading
import traceback

import control
import db
import events
import pipeline

_q = queue.Queue()
_started = False


def _loop():
    while True:
        vid = _q.get()
        try:
            v = db.get(vid)
            if not v:                       # 任务在排队期间被删除
                continue
            # 暂停中的任务：从队列取出后不处理，等 resume 重新入队
            if v["status"] == "paused":
                continue
            control.mark_running(vid)
            try:
                pipeline.process(vid)
                # 步骤5：重跑成功（done）提交备份；其它终态统一回滚，绝不丢旧结果
                if db.has_staging(vid):
                    v2 = db.get(vid)
                    if v2 and v2["status"] == "done":
                        db.commit_staging(vid)
                    else:
                        db.rollback_staging(vid)
            except pipeline._Canceled:
                pass                        # 任务被删除，正常退出
            finally:
                control.unmark_running(vid)
        except Exception as e:
            if db.has_staging(vid):
                db.rollback_staging(vid)   # 异常也要恢复旧结果
            db.update(vid, status="failed", stage="异常终止",
                      error=f"{type(e).__name__}: {e}"[:800],
                      finished_at=db.now())
            events.publish(vid, {"type": "status", "status": "failed",
                                 "error": f"{type(e).__name__}: {e}"[:300]})
            traceback.print_exc()
        finally:
            _q.task_done()


def start():
    global _started
    if _started:
        return
    _started = True
    t = threading.Thread(target=_loop, daemon=True, name="worker")
    t.start()


def submit(vid):
    _q.put(vid)


def pause(vid):
    """暂停：设置协作标志。任务在当前检查点停下，能保留已转写结果。"""
    ok = control.pause(vid)
    return ok


def resume(vid):
    """继续：清标志；若任务尚未进入 pipeline（排队中被取出），重新入队。"""
    ok = control.resume(vid)
    if ok and not control.is_running(vid):
        v = db.get(vid)
        if v and v["status"] in ("pending", "processing", "downloading"):
            submit(vid)
    return ok


def pending():
    return _q.qsize()
