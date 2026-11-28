# -*- coding: utf-8 -*-
"""SQLite 存储层：任务、分段、画面文字、实体"""
import json
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager

import secretbox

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
  ocr_enabled INTEGER,            -- NULL=跟随全局；0=关；1=开
  thumbnail_url TEXT,             -- 平台封面地址
  cover_path    TEXT,             -- 本地缓存封面（相对项目根目录）
  tags          TEXT,             -- JSON 数组：分享文案/平台标签
  author        TEXT,
  asr_backend_override TEXT,      -- 任务级 ASR 引擎覆盖（重识别用），NULL=跟随全局
  skip_download INTEGER DEFAULT 0,-- 重识别标记（兼容保留；复用由 video_path 是否存在决定）
  stage_timings TEXT DEFAULT '{}',-- 各流水线阶段耗时（毫秒 JSON 对象）
  ocr_status  TEXT DEFAULT 'pending',
  ocr_error   TEXT,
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
  created_at  TEXT
);
CREATE TABLE IF NOT EXISTS settings (
  key         TEXT PRIMARY KEY,
  value       TEXT,
  updated_at  TEXT
);
-- 步骤5：重跑前的结果备份（JSON 快照），成功提交、失败回滚，保证不丢数据
CREATE TABLE IF NOT EXISTS result_backups (
  video_id    TEXT PRIMARY KEY,
  payload     TEXT,
  created_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_seg_video ON segments(video_id);
CREATE INDEX IF NOT EXISTS idx_ocr_video ON ocr_blocks(video_id);
CREATE INDEX IF NOT EXISTS idx_ent_video ON entities(video_id);
"""

# 第2批-1：表名清单集中定义。三档语义不同，别合并成一个：
# - RESULT_TABLES：只清内容结果，保留总结（clear_results 用）
# - ALL_RESULT_TABLES：全部结果含总结（重建/迁移/备份用）
# - TASK_TABLES：连备份一起删（删任务用）
RESULT_TABLES = ("segments", "ocr_blocks", "entities")
ALL_RESULT_TABLES = RESULT_TABLES + ("summaries",)
TASK_TABLES = ALL_RESULT_TABLES + ("result_backups",)

# 唯一 worker 只处理这三种状态；其余状态（done/failed/interrupted/
# awaiting_confirm/paused）都是不可运行的入口状态，取出后必须跳过。
RUNNABLE_STATUSES = ("pending", "downloading", "processing")
# 运行中或暂停中的任务不能被强制重建：重建会清空结果并改写在跑任务的状态
BUSY_STATUSES = RUNNABLE_STATUSES + ("paused",)


def now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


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
        if "ocr_enabled" not in cols:
            c.execute("ALTER TABLE videos ADD COLUMN ocr_enabled INTEGER")
        for col, decl in (("thumbnail_url", "TEXT"), ("cover_path", "TEXT"),
                          ("tags", "TEXT"), ("author", "TEXT"),
                          ("asr_backend_override", "TEXT"), ("skip_download", "INTEGER"),
                          ("stage_timings", "TEXT"), ("ocr_status", "TEXT"), ("ocr_error", "TEXT"),
                          ("started_at", "TEXT"), ("finished_at", "TEXT")):
            if col not in cols:
                c.execute(f"ALTER TABLE videos ADD COLUMN {col} {decl}")
        sum_cols = {r["name"] for r in c.execute("PRAGMA table_info(summaries)")}
        if "scoring" not in sum_cols:
            c.execute("ALTER TABLE summaries ADD COLUMN scoring TEXT")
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
                for tbl in ALL_RESULT_TABLES:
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
            "asr_backend_override=NULL, skip_download=0, backend=NULL, force=0, "
            "stage_timings='{}', ocr_status='pending', ocr_error=NULL, "
            "updated_at=? WHERE id=? AND status NOT IN (?,?,?,?)",
            (platform, ts, vid, *BUSY_STATUSES),
        )
        if cur.rowcount == 0:
            return None
        for tbl in ALL_RESULT_TABLES:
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
    fields["updated_at"] = now()
    protected = not _force_status and "status" in fields
    status = fields.pop("status") if protected else None
    assignments = [f"{k}=?" for k in fields]
    params = list(fields.values())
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
    with conn() as c:
        for t in RESULT_TABLES:
            c.execute(f"DELETE FROM {t} WHERE video_id=?", (vid,))


# ------------------------------------------------------------------ 结果备份（重跑不丢数据）
_STAGING_TABLES = ALL_RESULT_TABLES   # 兼容既有引用


def backup_results(vid):
    """重跑前把旧结果整包存为 JSON 快照；随后清空主表。返回是否有旧数据。"""
    with conn() as c:
        payload = {}
        has = False
        for t in _STAGING_TABLES:
            rows = [dict(r) for r in c.execute(f"SELECT * FROM {t} WHERE video_id=?", (vid,)).fetchall()]
            payload[t] = rows
            if rows:
                has = True
        if has:
            c.execute("INSERT INTO result_backups(video_id,payload,created_at) VALUES(?,?,?) "
                      "ON CONFLICT(video_id) DO UPDATE SET payload=excluded.payload,created_at=excluded.created_at",
                      (vid, json.dumps(payload, ensure_ascii=False, default=str), now()))
        # 清空主表（含 summaries，避免旧总结配新转写）
        for t in _STAGING_TABLES:
            c.execute(f"DELETE FROM {t} WHERE video_id=?", (vid,))
    return has


def commit_staging(vid):
    """重跑成功：丢弃备份。"""
    with conn() as c:
        c.execute("DELETE FROM result_backups WHERE video_id=?", (vid,))


def has_staging(vid):
    with conn() as c:
        return c.execute("SELECT 1 FROM result_backups WHERE video_id=?", (vid,)).fetchone() is not None


def rollback_staging(vid):
    """重跑失败：清掉半成品，恢复备份快照。"""
    with conn() as c:
        row = c.execute("SELECT payload FROM result_backups WHERE video_id=?", (vid,)).fetchone()
        if not row:
            return False
        payload = json.loads(row["payload"])
        for t in _STAGING_TABLES:
            c.execute(f"DELETE FROM {t} WHERE video_id=?", (vid,))
        for t, rows in payload.items():
            if not rows:
                continue
            cols = list(rows[0].keys())
            sql = f"INSERT INTO {t}({','.join(cols)}) VALUES({','.join('?' for _ in cols)})"
            c.executemany(sql, [[r.get(col) for col in cols] for r in rows])
        c.execute("DELETE FROM result_backups WHERE video_id=?", (vid,))
    return True


def append_segment(vid, seg, idx, speaker=None):
    """流式转写：单段落库，立即可被其他连接读到。"""
    with conn() as c:
        c.execute(
            "INSERT INTO segments(video_id,idx,start,end,text,speaker) VALUES(?,?,?,?,?,?)",
            (vid, idx, seg["start"], seg["end"], seg["text"], speaker))


def update_speakers(vid, rows):
    """说话人分离完成后按 idx 回填，不改动已推送的文本与时间轴。"""
    with conn() as c:
        c.executemany("UPDATE segments SET speaker=? WHERE video_id=? AND idx=?",
                      [(r.get("speaker"), vid, i) for i, r in enumerate(rows)])


def segments_since(vid, idx=0, limit=1000):
    """断线重连补发：取 idx 之后的段（按时间轴顺序）。"""
    with conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT idx,start,end,text,speaker FROM segments "
            "WHERE video_id=? AND idx>=? ORDER BY idx LIMIT ?", (vid, idx, limit))]


def save_ocr(vid, blocks):
    with conn() as c:
        c.executemany(
            "INSERT INTO ocr_blocks(video_id,start,end,text,score) VALUES(?,?,?,?,?)",
            [(vid, b["start"], b["end"], b["text"], b.get("score")) for b in blocks],
        )


def save_entities(vid, ents):
    with conn() as c:
        c.executemany(
            "INSERT INTO entities(video_id,type,value,start,meta) VALUES(?,?,?,?,?)",
            [(vid, e["type"], e["value"], e.get("start"), json.dumps(e.get("meta", {}), ensure_ascii=False)) for e in ents],
        )


def get_timeline(vid):
    llm_ents = []
    with conn() as c:
        segs = [dict(r) for r in c.execute("SELECT idx,start,end,text,speaker FROM segments WHERE video_id=? ORDER BY idx", (vid,))]
        ocrs = [dict(r) for r in c.execute("SELECT start,end,text,score FROM ocr_blocks WHERE video_id=? ORDER BY start", (vid,))]
        ents = [dict(r) for r in c.execute("SELECT type,value,start,meta FROM entities WHERE video_id=? ORDER BY start", (vid,))]
        # 中间「实体」面板与右侧「关键实体」共用 summaries.entities 的 LLM 五类实体。
        # 必须在连接关闭前读取，不能依赖 sqlite3.Connection 上下文本不关闭连接的旧行为。
        row = c.execute("SELECT entities FROM summaries WHERE video_id=?", (vid,)).fetchone()
        if row and row["entities"]:
            try:
                parsed = json.loads(row["entities"])
                if isinstance(parsed, list):
                    llm_ents = [x for x in parsed if isinstance(x, dict)]
            except (TypeError, ValueError):
                pass
    for e in ents:
        try:
            e["meta"] = json.loads(e["meta"] or "{}")
        except Exception:
            e["meta"] = {}
    return {"segments": segs, "ocr": ocrs, "entities": ents, "llm_entities": llm_ents}


# ------------------------------------------------------------------ 设置
DEFAULT_SETTINGS = {
    "provider": "deepseek",
    "api_base": "https://api.deepseek.com/v1",
    "api_key": "",              # 空则读取环境变量 DEEPSEEK_API_KEY
    "model": "deepseek-chat",
    "web_search": True,
    "ocr_enabled": True,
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
SECRET_SETTINGS = {"api_key", "asr_doubao_key"}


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


# ------------------------------------------------------------------ 总结
def save_summary(vid, data: dict):
    """保存总结。第1批-2（H2）：
    - 补 error 字段落库，前端能显示真实失败原因；
    - 失败时不覆盖已有的成功总结，只把错误记到该行，避免用户丢掉上一次结果。
    """
    pack = lambda k: json.dumps(data.get(k), ensure_ascii=False) if isinstance(data.get(k), (list, dict)) else (data.get(k) or "")
    status = data.get("status", "done")
    err = str(data.get("error") or "")[:400]
    with conn() as c:
        old = c.execute("SELECT overview, status FROM summaries WHERE video_id=?", (vid,)).fetchone()
        # 失败且已有成功总结：只更新 error，保留成功内容
        if status == "failed" and old and old["status"] == "done" and old["overview"]:
            c.execute("UPDATE summaries SET error=? WHERE video_id=?", (err, vid))
            return
        cols = ("video_id", "model", "provider", "overview", "highlights", "chapters",
                "entities", "tools", "takeaways", "sources", "scoring", "raw", "status", "error", "created_at")
        vals = (vid, data.get("model", ""), data.get("provider", ""), data.get("overview", ""),
                pack("highlights"), pack("chapters"), pack("entities"), pack("tools"),
                pack("takeaways"), pack("sources"), pack("scoring"), pack("raw"),
                status, err, now())
        c.execute(f"INSERT OR REPLACE INTO summaries({','.join(cols)}) VALUES({','.join('?'*len(cols))})", vals)


def get_summary(vid):
    with conn() as c:
        r = c.execute("SELECT * FROM summaries WHERE video_id=?", (vid,)).fetchone()
    if not r:
        return None
    d = dict(r)
    for k in ("highlights", "chapters", "entities", "tools", "takeaways", "sources", "scoring", "raw"):
        try:
            d[k] = json.loads(d[k]) if d[k] else ([] if k != "raw" else "")
        except Exception:
            d[k] = [] if k != "raw" else ""
    return d
