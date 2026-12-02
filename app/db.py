# -*- coding: utf-8 -*-
"""SQLite 存储层：任务、分段、画面文字、实体"""
import hashlib
import hmac
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager

import secretbox
import entity_merge

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(BASE, "data", "app.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS videos (
  id          TEXT PRIMARY KEY,
  source      TEXT NOT NULL,
  platform    TEXT,
  title       TEXT,
  duration    REAL DEFAULT 0,
  status      TEXT DEFAULT 'pending',
  stage       TEXT,
  progress    INTEGER DEFAULT 0,
  error       TEXT,
  workdir     TEXT,
  video_path  TEXT,
  backend     TEXT,
  force       INTEGER DEFAULT 0,
  asr_enabled INTEGER,            -- NULL=跟随全局；0=关；1=开
  ocr_enabled INTEGER,            -- NULL=跟随全局；0=关；1=开
  vision_enabled INTEGER,         -- NULL=跟随全局；0=关；1=开
  diarization_enabled INTEGER,    -- NULL=跟随全局；0=关；1=开
  options_customized INTEGER DEFAULT 0, -- 1=重新处理保存的局部覆盖；0=跟随全局
  thumbnail_url TEXT,             -- 平台封面地址
  cover_path    TEXT,             -- 本地缓存封面（相对项目根目录）
  cover_failed_at TEXT,           -- 封面下载失败时间：24h 内负缓存，成功后清空
  tags          TEXT,             -- JSON 数组：分享文案/平台标签
  author        TEXT,
  asr_backend_override TEXT,      -- 任务级 ASR 引擎覆盖（重识别用），NULL=跟随全局
  skip_download INTEGER DEFAULT 0,-- 重识别标记（兼容保留；复用由 video_path 是否存在决定）
  stage_timings TEXT DEFAULT '{}',-- 各流水线阶段耗时（毫秒 JSON 对象）
  ocr_status  TEXT DEFAULT 'pending',
  ocr_error   TEXT,
  vision_status TEXT DEFAULT 'pending',
  vision_error  TEXT,
  result_epoch  INTEGER DEFAULT 0, -- 结果轮次：重处理/重建/回滚时递增，旧轮次写入据此作废
  result_complete INTEGER DEFAULT 0, -- 当前轮次结果是否已完整落库（真正 done 时置 1）
  created_at  TEXT,
  updated_at  TEXT
);
CREATE TABLE IF NOT EXISTS segments (
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  video_id  TEXT NOT NULL,
  idx       INTEGER,
  start     REAL,
  end       REAL,
  text      TEXT,
  speaker   TEXT
);
CREATE TABLE IF NOT EXISTS ocr_blocks (
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  video_id  TEXT NOT NULL,
  start     REAL,
  end       REAL,
  text      TEXT,
  score     REAL
);
CREATE TABLE IF NOT EXISTS visual_blocks (
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  video_id  TEXT NOT NULL,
  start     REAL,
  end       REAL,
  text      TEXT,
  verbatim  TEXT,
  frame     TEXT,
  model     TEXT
);
CREATE TABLE IF NOT EXISTS speaker_aliases (
  video_id    TEXT NOT NULL,
  speaker     TEXT NOT NULL,
  name        TEXT,
  evidence_idx INTEGER,
  source      TEXT,
  signature   TEXT,
  confirmed   INTEGER DEFAULT 0,
  PRIMARY KEY(video_id, speaker)
);
CREATE TABLE IF NOT EXISTS entities (
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  video_id  TEXT NOT NULL,
  type      TEXT,
  value     TEXT,
  start     REAL,
  meta      TEXT
);
CREATE TABLE IF NOT EXISTS summaries (
  video_id    TEXT PRIMARY KEY,
  model       TEXT,
  provider    TEXT,
  overview    TEXT,
  highlights  TEXT,
  chapters    TEXT,
  entities    TEXT,
  tools       TEXT,
  takeaways   TEXT,
  sources     TEXT,
  scoring     TEXT,
  raw         TEXT,
  status      TEXT DEFAULT 'pending',
  error       TEXT,
  started_at  TEXT,
  created_at  TEXT
);
CREATE TABLE IF NOT EXISTS settings (
  key         TEXT PRIMARY KEY,
  value       TEXT,
  updated_at  TEXT
);
-- 步骤5：重跑前的结果备份（JSON 快照），成功提交、失败回滚，保证不丢数据
-- epoch=这份快照保护的那一轮；complete=快照里旧结果自身是否来自完整轮次
CREATE TABLE IF NOT EXISTS result_backups (
  video_id    TEXT PRIMARY KEY,
  payload     TEXT,
  epoch       INTEGER,
  complete    INTEGER,
  created_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_seg_video ON segments(video_id);
CREATE INDEX IF NOT EXISTS idx_ocr_video ON ocr_blocks(video_id);
CREATE INDEX IF NOT EXISTS idx_ent_video ON entities(video_id);
"""

# 第2批-1：表名清单集中定义。四档语义不同，别合并成一个：
# - USER_METADATA_TABLES：用户输入（手动说话人姓名），不随重跑清空/备份/回滚，
#   只在删除任务时清理；暂停、恢复、失败回滚后都必须保留
# - RESULT_TABLES：只清内容结果，保留总结与用户元数据（clear_results 用）
# - ALL_RESULT_TABLES：全部结果含总结（重建/迁移/备份用，不含用户元数据）
# - TASK_TABLES：连用户元数据与备份一起删（删任务用）
USER_METADATA_TABLES = ("speaker_aliases",)
RESULT_TABLES = ("segments", "ocr_blocks", "visual_blocks", "entities")
ALL_RESULT_TABLES = RESULT_TABLES + ("summaries",)
TASK_TABLES = ALL_RESULT_TABLES + USER_METADATA_TABLES + ("result_backups",)

# 唯一 worker 只处理这三种状态；其余状态（done/failed/interrupted/
# awaiting_confirm/paused）都是不可运行的入口状态，取出后必须跳过。
RUNNABLE_STATUSES = ("pending", "downloading", "processing")
# 运行中或暂停中的任务不能被强制重建：重建会清空结果并改写在跑任务的状态
BUSY_STATUSES = RUNNABLE_STATUSES + ("paused",)

OPTION_KEYS = ("asr_enabled", "ocr_enabled", "vision_enabled", "diarization_enabled")

# 固定预设：网页与插件共用 extension/presets.js，后端只保留同一套键与映射。
TASK_PRESET_OPTIONS = {
    "asr": {"asr_enabled": True, "ocr_enabled": False,
            "vision_enabled": False, "diarization_enabled": False},
    "asr_ocr": {"asr_enabled": True, "ocr_enabled": True,
                "vision_enabled": False, "diarization_enabled": False},
    "ocr_vision": {"asr_enabled": False, "ocr_enabled": True,
                   "vision_enabled": True, "diarization_enabled": False},
    "interview": {"asr_enabled": True, "ocr_enabled": True,
                  "vision_enabled": False, "diarization_enabled": True},
    "full": {"asr_enabled": True, "ocr_enabled": True,
             "vision_enabled": True, "diarization_enabled": True},
}
TASK_PRESET_KEYS = tuple(TASK_PRESET_OPTIONS) + ("custom",)


def now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def options_for_preset(key):
    """固定预设对应的四项开关；custom 没有固定组合，返回空映射。"""
    if key == "custom":
        return {}
    return dict(TASK_PRESET_OPTIONS[key])


def preset_for_options(options):
    """由四项开关反推预设键；不匹配任何固定组合时返回 custom。"""
    for key, preset in TASK_PRESET_OPTIONS.items():
        if all(bool(options.get(name)) == value for name, value in preset.items()):
            return key
    return "custom"


@contextmanager
def conn():
    """短连接上下文：提交/回滚后始终关闭，避免 Windows 文件占用与连接泄漏。"""
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    try:
        yield c
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


def init():
    with conn() as c:
        c.executescript(SCHEMA)
        # 旧库兼容性迁移：补列，不重建表，避免丢失历史数据
        cols = {r["name"] for r in c.execute("PRAGMA table_info(videos)")}
        for col in ("asr_enabled", "ocr_enabled", "vision_enabled", "diarization_enabled"):
            if col not in cols:
                c.execute(f"ALTER TABLE videos ADD COLUMN {col} INTEGER")
        for col, decl in (("thumbnail_url", "TEXT"), ("cover_path", "TEXT"),
                          ("cover_failed_at", "TEXT"),
                          ("tags", "TEXT"), ("author", "TEXT"),
                          ("asr_backend_override", "TEXT"), ("skip_download", "INTEGER"),
                          ("stage_timings", "TEXT"), ("ocr_status", "TEXT"), ("ocr_error", "TEXT"),
                          ("vision_status", "TEXT"), ("vision_error", "TEXT"),
                          ("started_at", "TEXT"), ("finished_at", "TEXT"),
                          ("options_customized", "INTEGER DEFAULT 0")):
            if col not in cols:
                c.execute(f"ALTER TABLE videos ADD COLUMN {col} {decl}")
        # 旧任务即使带着历史非空四项值，也默认不是主动定制；迁移后统一跟随全局设置。
        c.execute("UPDATE videos SET options_customized=0 WHERE options_customized IS NULL")
        # 结果轮次状态列（旧库补列，不重建表）。迁移时把历史 done 任务视为完整轮次：
        # 升级前“done 后提交备份失败”留下的残留备份属于更旧内容，不能再盖回来；
        # 其余状态保持未完成，旧的回滚语义不变。
        added_complete = "result_complete" not in cols
        for col in ("result_epoch", "result_complete"):
            if col not in cols:
                c.execute(f"ALTER TABLE videos ADD COLUMN {col} INTEGER DEFAULT 0")
        if added_complete:
            c.execute("UPDATE videos SET result_complete=1 WHERE status='done'")
        backup_cols = {r["name"] for r in c.execute("PRAGMA table_info(result_backups)")}
        for col in ("epoch", "complete"):
            if col not in backup_cols:
                c.execute(f"ALTER TABLE result_backups ADD COLUMN {col} INTEGER")
        sum_cols = {r["name"] for r in c.execute("PRAGMA table_info(summaries)")}
        if "scoring" not in sum_cols:
            c.execute("ALTER TABLE summaries ADD COLUMN scoring TEXT")
        if "started_at" not in sum_cols:
            c.execute("ALTER TABLE summaries ADD COLUMN started_at TEXT")
        # step44：清除已废止的设置键（幂等），避免 get_settings 继续吐给前端
        c.executemany(
            "DELETE FROM settings WHERE key=?",
            [(k,) for k in RETIRED_SETTING_KEYS],
        )
        # T1 去重：建 source 唯一索引前，先清理历史重复（保留最新一条，删旧条的关联数据）
        dups = c.execute(
            "SELECT source, COUNT(*) n FROM videos GROUP BY source HAVING n > 1"
        ).fetchall()
        for row in dups:
            src = row["source"]
            ids = [r["id"] for r in c.execute(
                "SELECT id FROM videos WHERE source=? ORDER BY created_at DESC", (src,)
            ).fetchall()]
            for old in ids[1:]:                       # 保留最新，删其余
                for tbl in TASK_TABLES:
                    c.execute(f"DELETE FROM {tbl} WHERE video_id=?", (old,))
                c.execute("DELETE FROM videos WHERE id=?", (old,))
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_videos_source ON videos(source)")


def new_id():
    return uuid.uuid4().hex[:12]


def create_video(source, platform):
    vid = new_id()
    ts = now()
    with conn() as c:
        c.execute(
            "INSERT INTO videos(id,source,platform,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
            (vid, source, platform, "pending", ts, ts),
        )
    return vid


def create_video_unique(source, platform, attempts=2):
    """并发安全建任务：source 已存在时不报错，返回 (已有 id, False)。

    调用方查重与 INSERT 之间仍有并发窗口（两个请求同时未命中），靠
    videos.source 唯一索引兜底：撞约束后重新查重，把并发对手刚建的那条
    交回调用方复用。重查仍为空（对手已删行）时重试一次 INSERT。
    """
    for _ in range(attempts):
        vid = new_id()
        ts = now()
        try:
            with conn() as c:
                c.execute(
                    "INSERT INTO videos(id,source,platform,status,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?)",
                    (vid, source, platform, "pending", ts, ts),
                )
            return vid, True
        except sqlite3.IntegrityError:
            row = find_by_source(source)
            if row:
                return row["id"], False
    raise sqlite3.IntegrityError("videos.source 唯一约束冲突，且重新查重仍未找到已有任务")


def find_by_source(source):
    """T1：按 source 查已有任务，返回最新一条 dict 或 None。"""
    with conn() as c:
        row = c.execute(
            "SELECT * FROM videos WHERE source=? ORDER BY created_at DESC LIMIT 1", (source,)
        ).fetchone()
    return dict(row) if row else None


def rebuild_video(vid, platform, workdir=None):
    """T1：强制重建——复用同一 vid（保持 source 唯一），清空旧结果与产物记录，重置为 pending。
    状态检查与重置在同一条 UPDATE 里完成：任务运行中/暂停时命中 0 行，返回 None，
    避免把正在执行的任务改写成 pending 并清空结果。
    """
    ts = now()
    with conn() as c:
        cur = c.execute(
            "UPDATE videos SET platform=?, status='pending', stage='排队中', progress=0, "
            "error=NULL, video_path=NULL, duration=0, title=NULL, "
            "asr_enabled=NULL, ocr_enabled=NULL, vision_enabled=NULL, "
            "diarization_enabled=NULL, options_customized=0, "
            "asr_backend_override=NULL, skip_download=0, backend=NULL, force=0, "
            "stage_timings='{}', ocr_status='pending', ocr_error=NULL, "
            "vision_status='pending', vision_error=NULL, "
            "result_epoch=COALESCE(result_epoch,0)+1, result_complete=0, "
            "started_at=NULL, finished_at=NULL, updated_at=? WHERE id=? AND status NOT IN (?,?,?,?)",
            (platform, ts, vid, *BUSY_STATUSES),
        )
        if cur.rowcount == 0:
            return None
        for tbl in ALL_RESULT_TABLES + ("result_backups",):
            c.execute(f"DELETE FROM {tbl} WHERE video_id=?", (vid,))
    # 清理旧产物文件，避免抖音 part 文件/旧音频在重建时被误用
    if workdir and os.path.isdir(workdir):
        for name in os.listdir(workdir):
            if name.startswith("part") and name.endswith(".mp4"):
                try:
                    os.remove(os.path.join(workdir, name))
                except OSError:
                    pass
    return vid


def update(vid, _force_status=False, **fields):
    """更新任务字段。

    暂停保护：任务已处于 paused 时，任何普通状态写（pending/downloading/
    processing/done/failed/awaiting_confirm 等）都不会覆盖 paused——解除暂停
    只能由 control.resume 用 db.transition 条件更新显式完成。
    _force_status=True 是内部显式逃生口（重跑准备失败时恢复原状态）。
    用单条 CASE 更新保证判断与写入原子，避免暂停线程与 worker 线程的竞态窗口。
    SET 子句按赋值列表拼接：只传 status 也不会出现悬空逗号。
    """
    if not fields:
        return
    # 直接写任务级四项开关即视为主动定制；只有重新处理会走这条路径。
    # 旧库迁移留下的非空值不会经过这里，options_customized 仍为 0。
    if "options_customized" not in fields and any(key in fields for key in OPTION_KEYS):
        fields["options_customized"] = 1
    fields["updated_at"] = now()
    requested_status = fields.get("status")
    protected = not _force_status and "status" in fields
    status = fields.pop("status") if protected else None
    # 被暂停保护挡下的 done 不能顺带改写终态字段：状态仍停在 paused 时，
    # stage/progress/finished_at 必须保持暂停前的值（pipeline 已按让出处理）。
    guarded = {"stage", "progress", "finished_at"} if protected and requested_status == "done" else ()
    assignments, params = [], []
    for key, value in fields.items():
        if key in guarded:
            assignments.append(f"{key}=CASE WHEN status='paused' THEN {key} ELSE ? END")
        else:
            assignments.append(f"{key}=?")
        params.append(value)
    # 结果完整性随 done 一起落库：pipeline 真正走完（状态确实变成 done）时，
    # 当前轮次的结果才算完整。done 后提交备份失败时，这个标记让下一次重处理
    # 丢弃残留备份而不是拿更旧内容回滚。暂停保护同样生效：状态没变成 done
    # 就不把轮次标成完整。
    if requested_status == "done":
        assignments.append(
            "result_complete=CASE WHEN status='paused' THEN COALESCE(result_complete,0) ELSE 1 END"
            if protected else "result_complete=1")
    if protected:
        assignments.append("status=CASE WHEN status='paused' THEN status ELSE ? END")
        params.append(status)
    with conn() as c:
        c.execute(f"UPDATE videos SET {', '.join(assignments)} WHERE id=?",
                  (*params, vid))


def transition(vid, from_statuses, **fields):
    """原子状态迁移：仅当当前状态属于 from_statuses 时写入 fields，返回是否命中。

    检查与切换在同一条条件 UPDATE 内完成，并发重复请求只有一个能命中；
    调用方据此决定是否入队，避免同一任务被重复提交或重复重建。
    """
    target = fields.get("status")
    allowed = tuple(from_statuses)
    if not target or not allowed:
        return False
    fields["updated_at"] = now()
    assignments = [f"{k}=?" for k in fields if k != "status"]
    params = [v for k, v in fields.items() if k != "status"]
    assignments.append("status=?")
    params.append(target)
    params.append(vid)
    params.extend(allowed)
    sql = (f"UPDATE videos SET {', '.join(assignments)} WHERE id=? "
           f"AND status IN ({', '.join('?' for _ in allowed)})")
    with conn() as c:
        return c.execute(sql, params).rowcount == 1


def get(vid):
    with conn() as c:
        row = c.execute("SELECT * FROM videos WHERE id=?", (vid,)).fetchone()
    return dict(row) if row else None


def result_epoch(vid):
    """当前结果轮次；任务已删除返回 None。

    重处理/重建/回滚都会推进它，调用方据此判断“这次结果是否还是当前轮次的”。
    """
    row = get(vid)
    return None if not row else int(row.get("result_epoch") or 0)


def parse_stage_timings(value):
    try:
        parsed = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def list_videos(limit=50):
    with conn() as c:
        rows = c.execute(
            "SELECT * FROM videos ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["tags"] = json.loads(d.get("tags") or "[]")
        except Exception:
            d["tags"] = []
        d["stage_timings"] = parse_stage_timings(d.get("stage_timings"))
        out.append(d)
    return out


def clear_results(vid):
    """清空本轮内容结果。总结与用户元数据（手动说话人姓名）不在此清理范围。"""
    with conn() as c:
        for t in RESULT_TABLES:
            c.execute(f"DELETE FROM {t} WHERE video_id=?", (vid,))


# ------------------------------------------------------------------ 结果备份（重跑不丢数据）
_STAGING_TABLES = ALL_RESULT_TABLES   # 兼容既有引用（不含用户元数据）


def backup_results(vid):
    """重跑前把旧结果整包存为 JSON 快照；随后清空主表。返回是否有旧数据。

    用户元数据（speaker_aliases）不参与快照与清空：手动姓名不随重跑丢失，
    失败回滚也不会把别名回退到旧快照。

    每次调用都开启一个新的结果轮次：result_epoch 递增、result_complete 清 0，
    快照记录本轮 epoch 与被快照内容自身的完整性，供回滚判断归属。

    任务已删除时直接返回 False：不读结果、不写备份，避免生成孤儿备份行；
    备份 UPSERT 仍带 EXISTS，兜住“检查后、写入前被删除”的窗口。
    """
    with conn() as c:
        v = c.execute("SELECT COALESCE(result_epoch,0) epoch, "
                      "COALESCE(result_complete,0) complete FROM videos WHERE id=?",
                      (vid,)).fetchone()
        if not v:
            return False
        epoch = int(v["epoch"]) + 1
        payload = {}
        has = False
        for t in _STAGING_TABLES:
            rows = [dict(r) for r in c.execute(f"SELECT * FROM {t} WHERE video_id=?", (vid,)).fetchall()]
            payload[t] = rows
            if rows:
                has = True
        if has:
            cur = c.execute("INSERT INTO result_backups(video_id,payload,epoch,complete,created_at) "
                            "SELECT ?,?,?,?,? WHERE EXISTS(SELECT 1 FROM videos WHERE id=?) "
                            "ON CONFLICT(video_id) DO UPDATE SET payload=excluded.payload,"
                            "epoch=excluded.epoch,complete=excluded.complete,"
                            "created_at=excluded.created_at",
                            (vid, json.dumps(payload, ensure_ascii=False, default=str),
                             epoch, int(v["complete"]), now(), vid))
            if cur.rowcount == 0:           # 校验后任务被删除：不报告已备份
                return False
        # 新一轮开始：轮次身份前进，旧轮次的迟到写入与旧备份归属都不再匹配
        c.execute("UPDATE videos SET result_epoch=?, result_complete=0 WHERE id=?",
                  (epoch, vid))
        # 清空主表（含 summaries，避免旧总结配新转写）
        for t in _STAGING_TABLES:
            c.execute(f"DELETE FROM {t} WHERE video_id=?", (vid,))
    return has


def commit_staging(vid, epoch=None):
    """重跑成功：只丢弃本轮备份。

    调用方应传入本轮开始时的 result_epoch。若省略（兼容旧调用），
    才退回“读取当前 epoch”的旧语义。只按归属删除，绝不删掉下一次
    重处理刚写入的新备份。
    """
    with conn() as c:
        if epoch is None:
            v = c.execute("SELECT COALESCE(result_epoch,0) epoch FROM videos WHERE id=?",
                          (vid,)).fetchone()
            if not v:
                c.execute("DELETE FROM result_backups WHERE video_id=?", (vid,))
                return
            epoch = int(v["epoch"])
        c.execute("DELETE FROM result_backups WHERE video_id=? AND (epoch IS NULL OR epoch=?)",
                  (vid, int(epoch)))


def has_staging(vid):
    with conn() as c:
        return c.execute("SELECT 1 FROM result_backups WHERE video_id=?", (vid,)).fetchone() is not None


def rollback_staging(vid):
    """重跑失败：清掉半成品，恢复备份快照。

    归属判断（不靠时间戳）：
    - 当前轮次结果已完整（done 后提交备份失败的残留备份）：备份属于更旧内容，
      直接丢弃，绝不覆盖当前完整结果，返回 False；
    - 备份 epoch 与当前轮次不符：备份属于其它轮次，同样丢弃，返回 False；
    - 只有当前轮次确实未完成时才恢复快照，返回 True。

    旧版备份快照可能含 speaker_aliases：回滚时跳过用户元数据，
    避免把重跑期间用户手动改过的姓名回退成旧值。

    先 BEGIN IMMEDIATE 拿写锁再校验任务是否存在：视频已删除时不读取快照、
    不重建任何结果行，只清掉可能残留的孤儿备份并返回 False。
    """
    with conn() as c:
        c.execute("BEGIN IMMEDIATE")
        v = c.execute("SELECT COALESCE(result_epoch,0) epoch, "
                      "COALESCE(result_complete,0) complete FROM videos WHERE id=?",
                      (vid,)).fetchone()
        if not v:
            c.execute("DELETE FROM result_backups WHERE video_id=?", (vid,))
            return False
        row = c.execute("SELECT payload, epoch, complete FROM result_backups "
                        "WHERE video_id=?", (vid,)).fetchone()
        if not row:
            return False
        if v["complete"] or (row["epoch"] is not None
                             and int(row["epoch"]) != int(v["epoch"])):
            c.execute("DELETE FROM result_backups WHERE video_id=?", (vid,))
            return False
        payload = json.loads(row["payload"])
        for t in _STAGING_TABLES:
            c.execute(f"DELETE FROM {t} WHERE video_id=?", (vid,))
        for t, rows in payload.items():
            if not rows or t in USER_METADATA_TABLES:
                continue
            cols = list(rows[0].keys())
            sql = f"INSERT INTO {t}({','.join(cols)}) VALUES({','.join('?' for _ in cols)})"
            c.executemany(sql, [[r.get(col) for col in cols] for r in rows])
        # 快照可能拍在自动总结运行中：恢复出来的 running 行必须像服务重启恢复
        # 那样落成可重试终态，否则前端会永久显示“生成中”。
        _settle_running_summaries(c, [vid], SUMMARY_ROLLBACK_ERROR)
        # 恢复旧快照同样是一次结果归属变更：轮次递增，作废被中断轮次的迟到写入；
        # 完整性回到快照内容自身的状态
        c.execute("UPDATE videos SET result_epoch=?, result_complete=? WHERE id=?",
                  (int(v["epoch"]) + 1, int(row["complete"] or 0), vid))
        c.execute("DELETE FROM result_backups WHERE video_id=?", (vid,))
    return True


def append_segment(vid, seg, idx, speaker=None):
    """流式转写：单段落库，立即可被其他连接读到。

    存在性校验与插入合并在同一条 INSERT...SELECT...WHERE EXISTS 里：
    任务已删除时直接落 0 行，worker 迟到写入不会留下孤儿分段。
    """
    with conn() as c:
        c.execute(
            "INSERT INTO segments(video_id,idx,start,end,text,speaker) "
            "SELECT ?,?,?,?,?,? WHERE EXISTS(SELECT 1 FROM videos WHERE id=?)",
            (vid, idx, seg["start"], seg["end"], seg["text"], speaker, vid))


def update_speakers(vid, rows):
    """说话人分离完成后按 idx 回填，不改动已推送的文本与时间轴。"""
    with conn() as c:
        c.executemany("UPDATE segments SET speaker=? WHERE video_id=? AND idx=?",
                      [(r.get("speaker"), vid, i) for i, r in enumerate(rows)])


def speaker_id(value):
    """说话人编号统一按字符串归一：ASR 给整数、HTTP 路径给字符串，都落到同一键。"""
    return "" if value is None else str(value)


def speaker_signature(rows, speaker):
    """某说话人当前分组签名：段号 + 时间轴，用于判断重跑后是不是同一批分组。"""
    key = speaker_id(speaker)
    selected = [{"idx": r.get("idx"), "start": round(float(r.get("start") or 0), 2),
                 "end": round(float(r.get("end") or 0), 2)}
                for r in rows if speaker_id(r.get("speaker")) == key]
    payload = json.dumps(selected, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def save_speaker_alias(vid, speaker, name, evidence_idx=None, source="auto",
                       signature="", confirmed=True):
    """保存说话人别名。

    manual 是用户输入，auto 永远不得覆盖它——即使该 manual 别名当前 confirmed=0
    （分组失配后姓名被隐藏，但归属仍属于用户）。

    任务已删除时 INSERT...SELECT...WHERE EXISTS 落 0 行，不留下孤儿别名。
    """
    with conn() as c:
        c.execute(
            "INSERT INTO speaker_aliases(video_id,speaker,name,evidence_idx,source,signature,confirmed) "
            "SELECT ?,?,?,?,?,?,? WHERE EXISTS(SELECT 1 FROM videos WHERE id=?) "
            "ON CONFLICT(video_id,speaker) DO UPDATE SET "
            "name=excluded.name,evidence_idx=excluded.evidence_idx,source=excluded.source,"
            "signature=excluded.signature,confirmed=excluded.confirmed "
            "WHERE speaker_aliases.source<>'manual' OR excluded.source='manual'",
            (vid, speaker_id(speaker), name, evidence_idx, source, signature, int(confirmed), vid))


def get_speaker_aliases(vid):
    with conn() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM speaker_aliases WHERE video_id=?", (vid,))]
    for row in rows:
        row["speaker"] = speaker_id(row.get("speaker"))
    return rows


def get_speakers(vid):
    with conn() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT idx,start,end,speaker FROM segments WHERE video_id=? AND speaker IS NOT NULL "
            "ORDER BY idx", (vid,))]
        aliases = {speaker_id(r["speaker"]): dict(r) for r in c.execute(
            "SELECT * FROM speaker_aliases WHERE video_id=?", (vid,))}
    for row in rows:
        row["speaker"] = speaker_id(row.get("speaker"))
    ids = sorted({r["speaker"] for r in rows},
                 key=lambda value: (int(value) if str(value).isdigit() else 9999, str(value)))
    numerals = "一二三四五六七八九"
    out = []
    for index, speaker in enumerate(ids):
        alias = aliases.get(speaker)
        signature = speaker_signature(rows, speaker)
        confirmed = bool(alias and alias.get("confirmed") and alias.get("signature") == signature)
        name = alias.get("name", "") if confirmed else ""
        fallback = "说话人" + (numerals[index] if index < len(numerals) else str(index + 1))
        out.append({"id": speaker, "name": name, "label": name or fallback,
                    "confirmed": confirmed, "evidence_idx": alias.get("evidence_idx") if alias else None,
                    "source": alias.get("source") if alias else ""})
    return out


def restore_manual_speakers(vid, aliases):
    """重跑后恢复手动姓名：签名一致才确认。

    签名失配时保留别名里的原签名（不覆写为当前签名），姓名先隐藏；
    分组恢复成同一批后再次恢复即可重新确认，用户输入不会因一次重跑被永久抹掉。
    """
    with conn() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT idx,start,end,speaker FROM segments WHERE video_id=?", (vid,))]
    for row in rows:
        row["speaker"] = speaker_id(row.get("speaker"))
    present = {row["speaker"] for row in rows if row["speaker"]}
    for alias in aliases:
        if alias.get("source") != "manual":
            continue
        speaker = speaker_id(alias["speaker"])
        current = speaker_signature(rows, speaker)
        stored = alias.get("signature") or ""
        if stored:
            confirmed = current == stored
        elif speaker in present:
            # 旧库别名没有签名：以当前真实分组为基线，保住用户手动填写的姓名
            stored, confirmed = current, True
        else:
            # 说话人本轮尚未出现：空分组不是有效基线，保留空签名，
            # 等真实分组回来后仍可按上面的分支重新确认。
            stored, confirmed = "", False
        save_speaker_alias(vid, speaker, alias["name"], alias.get("evidence_idx"),
                           "manual", stored, confirmed)


def segments_since(vid, idx=0, limit=1000):
    """断线重连补发：取 idx 之后的段（按时间轴顺序）。"""
    with conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT idx,start,end,text,speaker FROM segments "
            "WHERE video_id=? AND idx>=? ORDER BY idx LIMIT ?", (vid, idx, limit))]


def save_ocr(vid, blocks):
    """写入画面文字；任务已删除时逐行 EXISTS 校验失败，不产生孤儿行。"""
    with conn() as c:
        c.executemany(
            "INSERT INTO ocr_blocks(video_id,start,end,text,score) "
            "SELECT ?,?,?,?,? WHERE EXISTS(SELECT 1 FROM videos WHERE id=?)",
            [(vid, b["start"], b["end"], b["text"], b.get("score"), vid) for b in blocks],
        )


def save_visual(vid, blocks):
    """写入画面语义；任务已删除时逐行 EXISTS 校验失败，不产生孤儿行。"""
    with conn() as c:
        c.executemany(
            "INSERT INTO visual_blocks(video_id,start,end,text,verbatim,frame,model) "
            "SELECT ?,?,?,?,?,?,? WHERE EXISTS(SELECT 1 FROM videos WHERE id=?)",
            [(vid, b["start"], b["end"], b["text"], b.get("verbatim", ""),
              b.get("frame", ""), b.get("model", ""), vid) for b in blocks],
        )


def save_entities(vid, ents):
    """写入实体；任务已删除时逐行 EXISTS 校验失败，不产生孤儿行。"""
    with conn() as c:
        c.executemany(
            "INSERT INTO entities(video_id,type,value,start,meta) "
            "SELECT ?,?,?,?,? WHERE EXISTS(SELECT 1 FROM videos WHERE id=?)",
            [(vid, e["type"], e["value"], e.get("start"), json.dumps(e.get("meta", {}), ensure_ascii=False), vid) for e in ents],
        )


def _text_sources(c, vid):
    """旧 tools 定位所需的三个文本通道，时间线与总结读取共用。"""
    segs = [dict(r) for r in c.execute(
        "SELECT idx,start,end,text,speaker FROM segments WHERE video_id=? ORDER BY idx", (vid,))]
    ocrs = [dict(r) for r in c.execute(
        "SELECT start,end,text,score FROM ocr_blocks WHERE video_id=? ORDER BY start", (vid,))]
    visual = [dict(r) for r in c.execute(
        "SELECT start,end,text,verbatim,frame,model FROM visual_blocks WHERE video_id=? ORDER BY start", (vid,))]
    return segs, ocrs, visual


_SHORT_ASCII_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9+#._-]{0,2}")


def _text_mentions_name(text, name, key):
    """原文是否出现实体名；短 ASCII 名必须独立成词，不能命中更长单词内部。"""
    raw = str(name or "").strip()
    if _SHORT_ASCII_NAME_RE.fullmatch(raw):
        token = r"(?<![A-Za-z0-9])" + re.escape(raw) + r"(?![A-Za-z0-9])"
        return bool(re.search(token, text, re.I))
    return bool(key) and key in entity_merge.canonical_name(text)


def _make_entity_lookup(segs, ocrs, visual):
    """旧 tools-only 名字首次出现的时间点与原文短句。"""

    def lookup(name):
        key = entity_merge.canonical_name(name)
        if not key:
            return {}
        best = None
        # 三个通道都要看完：通道顺序不是时间顺序，必须取真正最早的 start。
        for items in (segs, ocrs, visual):
            for item in items:
                text = str(item.get("text") or "")
                if not text or not _text_mentions_name(text, name, key):
                    continue
                try:
                    t = float(item.get("start") or 0)
                except (TypeError, ValueError):
                    t = 0.0
                if best is None or t < best["t"]:
                    best = {"t": t, "evidence": text[:80]}
        return best or {}

    return lookup


def get_timeline(vid):
    llm_ents = []
    raw_tools = []
    with conn() as c:
        segs, ocrs, visual = _text_sources(c, vid)
        ents = [dict(r) for r in c.execute("SELECT type,value,start,meta FROM entities WHERE video_id=? ORDER BY start", (vid,))]
        # 中间「实体」面板与右侧「关键实体」共用 summaries.entities 的 LLM 固定类别实体。
        # 必须在连接关闭前读取，不能依赖 sqlite3.Connection 上下文本不关闭连接的旧行为。
        row = c.execute("SELECT entities, tools FROM summaries WHERE video_id=?", (vid,)).fetchone()
        if row and row["entities"]:
            try:
                parsed = json.loads(row["entities"])
                if isinstance(parsed, list):
                    llm_ents = [x for x in parsed if isinstance(x, dict)]
            except (TypeError, ValueError):
                pass
        if row and row["tools"]:
            try:
                parsed_tools = json.loads(row["tools"])
                if isinstance(parsed_tools, list):
                    raw_tools = [x for x in parsed_tools if isinstance(x, str)]
            except (TypeError, ValueError):
                pass
    for e in ents:
        try:
            e["meta"] = json.loads(e["meta"] or "{}")
        except Exception:
            e["meta"] = {}

    llm_ents = entity_merge.merge_entities(
        llm_ents, raw_tools, lookup=_make_entity_lookup(segs, ocrs, visual),
        legacy_tools=True)
    return {"segments": segs, "ocr": ocrs, "visual": visual, "speakers": get_speakers(vid),
            "entities": ents, "llm_entities": llm_ents}


# ------------------------------------------------------------------ 设置
DEFAULT_SETTINGS = {
    "provider": "deepseek",
    "api_base": "https://api.deepseek.com/v1",
    "api_key": "",              # 空则读取环境变量 DEEPSEEK_API_KEY
    "model": "deepseek-v4-pro",
    "web_search": True,
    "asr_enabled": True,
    "ocr_enabled": True,
    "vision_enabled": False,
    # 最近一次全局处理方式；四项开关才是执行依据，二者保存时保持同步
    "task_preset": "asr_ocr",
    "vision_api_base": "",
    "vision_model": "qwen3.8-omni-flash",
    "vision_api_key": "",
    "extension_token": "",
    "extension_origin": "",
    # 一次性配对码：生成后只返回给主面板一次，配对成功即删除，读设置接口永不回传
    "extension_pair_code": "",
    # ---- 语音转文字（ASR）配置 ----
    "asr_backend": "local",     # local=本地 faster-whisper；doubao=豆包云 ASR（失败自动回退本地）
    "diarization_enabled": False,
    "asr_doubao_key": "",       # 豆包 API Key，加密存储（DPAPI）
    "asr_doubao_resource_id": "volc.seedasr.auc",
    "asr_doubao_boosting_id": "",   # 控制台热词表 ID（可选）
    "asr_doubao_correct_id": "",    # 控制台替换词表 ID（可选，用于纠正易错的专有名词）
}

# step44：已废止的设置键（开关行为固定进后台），老库迁移时清除，get_settings 不再返回
RETIRED_SETTING_KEYS = ("asr_fallback", "asr_cloud_enabled", "auto_summarize", "max_search")

# 需要加密存储的设置键（SecretBox / DPAPI）
SECRET_SETTINGS = {"api_key", "asr_doubao_key", "vision_api_key", "extension_token",
                   "extension_pair_code"}


def _mask(value):
    if not value:
        return ""
    if len(value) <= 10:
        return "***"
    return value[:6] + "***" + value[-4:]


def get_settings():
    out = dict(DEFAULT_SETTINGS)
    with conn() as c:
        for r in c.execute("SELECT key,value FROM settings"):
            if r["key"] in RETIRED_SETTING_KEYS:   # step44：废止键双保险，读时也跳过
                continue
            try:
                val = json.loads(r["value"])
            except Exception:
                val = r["value"]
            out[r["key"]] = secretbox.unseal(val) if r["key"] in SECRET_SETTINGS else val
    # key 掩码（前端展示用，真实 key 只在服务端）
    masked = dict(out)
    if masked.get("api_key"):
        masked["api_key_set"] = True
        masked["api_key"] = _mask(masked["api_key"])
    elif os.environ.get("DEEPSEEK_API_KEY"):
        masked["api_key_set"] = True
        masked["api_key"] = "环境变量 ***"
    else:
        masked["api_key_set"] = False
    # 豆包 ASR Key 掩码
    if masked.get("asr_doubao_key"):
        masked["asr_doubao_key_set"] = True
        masked["asr_doubao_key"] = _mask(masked["asr_doubao_key"])
    elif os.environ.get("DOUBAO_API_KEY"):
        masked["asr_doubao_key_set"] = True
        masked["asr_doubao_key"] = "环境变量 ***"
    else:
        masked["asr_doubao_key_set"] = False
    if masked.get("vision_api_key"):
        masked["vision_api_key_set"] = True
        masked["vision_api_key"] = _mask(masked["vision_api_key"])
    elif os.environ.get("VISION_API_KEY"):
        masked["vision_api_key_set"] = True
        masked["vision_api_key"] = "环境变量 ***"
    else:
        masked["vision_api_key_set"] = False
    if masked.get("extension_token"):
        masked["extension_token_set"] = True
        masked["extension_token"] = _mask(masked["extension_token"])
    else:
        masked["extension_token_set"] = False
    # 配对码只在生成时的那一次响应里出现，任何读取接口都不回传（含掩码与 _set 标记）
    masked.pop("extension_pair_code", None)
    return masked


def get_setting(key, default=None):
    with conn() as c:
        r = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    if r is None:
        return DEFAULT_SETTINGS.get(key, default)
    try:
        val = json.loads(r["value"])
    except Exception:
        val = r["value"]
    return secretbox.unseal(val) if key in SECRET_SETTINGS else val


def has_setting(key):
    """设置项是否被用户显式保存过（步骤5：供 asr_config 判断是否回落到 config.json）。"""
    with conn() as c:
        return c.execute("SELECT 1 FROM settings WHERE key=?", (key,)).fetchone() is not None


def save_settings(values: dict):
    # 密钥只允许字符串：HTTP 层已校验，这里再兜底，防止直接调用方写入非 str 密文
    for k in SECRET_SETTINGS:
        if k in values and not isinstance(values[k], str):
            raise TypeError(f"设置项 {k} 必须是字符串")
    with conn() as c:
        for k, v in values.items():
            if k not in DEFAULT_SETTINGS:
                continue
            val = secretbox.seal(v) if k in SECRET_SETTINGS else v
            c.execute("INSERT INTO settings(key,value,updated_at) VALUES(?,?,?) "
                      "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                      (k, json.dumps(val, ensure_ascii=False), now()))


def clear_setting(key):
    """删除单个设置项（用于清除密钥，回退到环境变量/默认值）。"""
    with conn() as c:
        c.execute("DELETE FROM settings WHERE key=?", (key,))


def secret_equal(expected, supplied) -> bool:
    """恒定时间比较两个秘密字符串。

    hmac.compare_digest 对 str 只支持 ASCII，非 ASCII 输入会抛 TypeError；
    这里退化为按 UTF-8 字节比较（同样恒定时间），非字符串则一律不相等。
    """
    if not isinstance(expected, str) or not isinstance(supplied, str):
        return False
    if not expected or not supplied:
        return False
    try:
        return hmac.compare_digest(expected, supplied)
    except TypeError:
        return hmac.compare_digest(expected.encode("utf-8", "surrogatepass"),
                                   supplied.encode("utf-8", "surrogatepass"))


def take_pair_code(candidate) -> bool:
    """一次性消费扩展配对码：命中就删除，同一个码只能成功一次。

    删除条件带上刚刚读到的存储值：并发请求里先到者删掉后，后到者的
    DELETE 命中 0 行并返回 False，调用方按 403 处理。
    """
    if not isinstance(candidate, str) or not candidate:
        return False
    with conn() as c:
        row = c.execute("SELECT value FROM settings WHERE key=?",
                        ("extension_pair_code",)).fetchone()
        if not row:
            return False
        stored_json = row["value"]
        try:
            stored = json.loads(stored_json)
        except (TypeError, ValueError):
            stored = stored_json
        expected = secretbox.unseal(stored) if isinstance(stored, str) else ""
        if not secret_equal(expected, candidate):
            return False
        cur = c.execute("DELETE FROM settings WHERE key=? AND value=?",
                        ("extension_pair_code", stored_json))
        return cur.rowcount == 1


# ------------------------------------------------------------------ 总结
# 进行中的总结尝试属于哪个结果轮次。start_summary 与写库在同一事务里把轮次钉住，
# 迟到写入据此判定归属：重处理/重建/回滚推进轮次后，旧尝试的写入一律作废。
# 只存进程内状态：跨重启的 running 总结由 recover_running_summaries 收口。
_summary_rounds = {}
_summary_rounds_lock = threading.Lock()


def _remember_summary_round(vid, epoch):
    with _summary_rounds_lock:
        _summary_rounds[vid] = int(epoch)


def _forget_summary_round(vid, epoch):
    """只清除这一次尝试登记的轮次，不误删后来者（同一 vid 的新一轮）的登记。"""
    with _summary_rounds_lock:
        if _summary_rounds.get(vid) == int(epoch):
            _summary_rounds.pop(vid, None)


def summary_attempt_epoch(vid):
    """本次总结尝试所属的结果轮次；没有登记时取当前轮次，任务已删除返回 None。"""
    with _summary_rounds_lock:
        if vid in _summary_rounds:
            return _summary_rounds[vid]
    return result_epoch(vid)


def start_summary(vid, started_at=None, expected_epoch=None):
    """持久化本轮开始时间；同一运行中的重复标记不重置计时。

    任务已删除时 INSERT...SELECT...WHERE EXISTS 落 0 行，RETURNING 无结果，
    返回 None 且不产生孤儿总结行。

    expected_epoch：调用方检查任务状态时看到的结果轮次。轮次在校验前已前进
    （任务刚开始重处理/重建）时同样落 0 行并返回 None，调用方按“旧轮次作废”
    处理，绝不把新一轮当成旧轮次来总结。

    同时把本次尝试钉在当前结果轮次上：轮次在写入事务里现读，避免与重处理交错。
    """
    with conn() as c:
        where = "EXISTS(SELECT 1 FROM videos WHERE id=?"
        params = [vid, started_at or now(), now(), vid]
        if expected_epoch is not None:
            where += " AND COALESCE(result_epoch,0)=?"
            params.append(int(expected_epoch))
        row = c.execute(
            "INSERT INTO summaries(video_id,status,error,started_at,created_at) "
            f"SELECT ?,'running','',?,? WHERE {where}) "
            "ON CONFLICT(video_id) DO UPDATE SET status='running',"
            "started_at=CASE WHEN summaries.status='running' "
            "AND COALESCE(summaries.started_at,'')<>'' THEN summaries.started_at "
            "ELSE excluded.started_at END "
            "RETURNING started_at",
            tuple(params)).fetchone()
        if not row:
            return None
        epoch_row = c.execute("SELECT COALESCE(result_epoch,0) epoch FROM videos WHERE id=?",
                              (vid,)).fetchone()
    _remember_summary_round(vid, epoch_row["epoch"] if epoch_row else 0)
    return row["started_at"]


def save_summary(vid, data: dict):
    """保存总结。第1批-2（H2）：
    - 补 error 字段落库，前端能显示真实失败原因；
    - 失败时不覆盖已有的成功总结，只把错误记到该行，避免用户丢掉上一次结果。
    - 写入路径都带 EXISTS 校验：任务已删除时不再产生孤儿总结行。

    轮次栅栏：data 带 epoch（本次尝试开始时登记的轮次）时，只有当前轮次仍是它
    才落库；否则这次写入是旧轮次的迟到结果，丢弃并返回 False，既不覆盖新结果，
    也不会把新轮次标成失败。不带 epoch 的调用（迁移期/启动恢复/直接播种）
    按当前轮次写入。
    返回是否真正写入。
    """
    pack = lambda k: json.dumps(data.get(k), ensure_ascii=False) if isinstance(data.get(k), (list, dict)) else (data.get(k) or "")
    status = data.get("status", "done")
    err = str(data.get("error") or "")[:400]
    epoch = data.get("epoch")
    epoch = int(epoch) if epoch is not None else None
    try:
        with conn() as c:
            # 存在性 + 轮次归属合并进同一条条件语句，避免“先读后写”的竞态
            exists = "EXISTS(SELECT 1 FROM videos WHERE id=?"
            gate = [vid]
            if epoch is not None:
                exists += " AND COALESCE(result_epoch,0)=?"
                gate.append(epoch)
            exists += ")"
            # 失败保留旧成功总结：判断条件与更新合并进一条条件 UPDATE，
            # 避免“先读后写”之间任务被删除后仍写回孤儿行。
            if status == "failed":
                cur = c.execute(
                    f"UPDATE summaries SET status='done',error=? WHERE video_id=? "
                    f"AND status IN ('done','running') AND COALESCE(overview,'')<>'' "
                    f"AND {exists}",
                    (err, vid, *gate))
                if cur.rowcount == 1:
                    return True
            cols = ("video_id", "model", "provider", "overview", "highlights", "chapters",
                    "entities", "tools", "takeaways", "sources", "scoring", "raw", "status", "error",
                    "started_at", "created_at")
            vals = (vid, data.get("model", ""), data.get("provider", ""), data.get("overview", ""),
                    pack("highlights"), pack("chapters"), pack("entities"), pack("tools"),
                    pack("takeaways"), pack("sources"), pack("scoring"), pack("raw"),
                    status, err, data.get("started_at") or "", now())
            # UPSERT 而非 INSERT OR REPLACE：REPLACE 会先删旧行，导致无法再从同表读回旧 started_at
            updates = ", ".join(f"{col}=excluded.{col}" for col in cols
                                if col not in ("video_id", "started_at"))
            sql = (
                f"INSERT INTO summaries({','.join(cols)}) "
                f"SELECT {','.join('?' for _ in cols)} WHERE {exists} "
                f"ON CONFLICT(video_id) DO UPDATE SET {updates}, "
                "started_at=CASE WHEN COALESCE(excluded.started_at,'')<>'' THEN excluded.started_at "
                "ELSE COALESCE(summaries.started_at,'') END"
            )
            cur = c.execute(sql, (*vals, *gate))
            return cur.rowcount > 0
    finally:
        if epoch is not None:
            _forget_summary_round(vid, epoch)


SUMMARY_INTERRUPTED_ERROR = "服务重启，总结已中断，请重新生成总结"
SUMMARY_ROLLBACK_ERROR = "任务重跑失败已回滚，总结已中断，请重新生成总结"


def _settle_running_summaries(c, vids, error):
    """在给定连接/事务内把 running 总结落成可重试终态。

    与 recover_running_summaries（经 save_summary 失败语义）一致：running 里
    包着上一轮成功总结（overview 非空）时恢复 done 只写 error，旧内容保留；
    没有旧内容的落 failed。这样回滚恢复出的运行中总结不会永久停在生成中。
    """
    for vid in vids:
        c.execute(
            "UPDATE summaries SET status='done', error=? WHERE video_id=? "
            "AND status='running' AND COALESCE(overview,'')<>''", (error, vid))
        c.execute(
            "UPDATE summaries SET status='failed', error=? WHERE video_id=? AND status='running'",
            (error, vid))


def recover_running_summaries(error=SUMMARY_INTERRUPTED_ERROR):
    """服务重启恢复：遗留 running 总结落成可重试终态，不再永久计时。

    走 save_summary 的失败语义：running 里包着上一轮成功总结时恢复 done 并只写
    error（旧内容与评分保留）；没有旧内容的落 failed。非 running 记录不动。
    """
    with conn() as c:
        vids = [r["video_id"] for r in c.execute(
            "SELECT video_id FROM summaries WHERE status='running'")]
    for vid in vids:
        save_summary(vid, {"status": "failed", "error": error})
    return vids


def get_summary(vid):
    sources = None
    with conn() as c:
        r = c.execute("SELECT * FROM summaries WHERE video_id=?", (vid,)).fetchone()
        if r and r["tools"]:
            sources = _text_sources(c, vid)
    if not r:
        return None
    d = dict(r)
    for k in ("highlights", "chapters", "entities", "tools", "takeaways", "sources", "scoring", "raw"):
        try:
            d[k] = json.loads(d[k]) if d[k] else ([] if k != "raw" else "")
        except Exception:
            d[k] = [] if k != "raw" else ""
    # 旧数据兼容：把 tools 合并进 entities，读时即可消除重复与「AI Whisper」
    # 这类旧分类；不写库，下一次 summarize 才会落成新结构。
    # 与 get_timeline 共用定位逻辑，补齐的实体落到真实时间点/原文证据。
    if isinstance(d.get("entities"), list):
        lookup = _make_entity_lookup(*sources) if sources else None
        d["entities"] = entity_merge.merge_entities(
            d["entities"], d.get("tools") or [], lookup=lookup, legacy_tools=True)
    return d
