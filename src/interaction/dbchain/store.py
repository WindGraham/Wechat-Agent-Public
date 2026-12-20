# -*- coding: utf-8 -*-
"""store.py — chatlog.db 写入层（dbchain P1）。

运行时写 workspace/chatlogs/chatlog.db，与旧 OCR+CV 链路同库不同源
（source="dbchain"）。复用 msglog/message_log.py 的规约三件套：
normalize() / align_key() / get_or_create_session() / increment_sync_version()。

侧表（本模块内建表，幂等风格跟随 message_log._MIGRATIONS）：
- wxid_map:   wxid → session_id + kind + 名字历史 JSON（改名不新建 session）
- dbchain_msgs: chatlog_id ↔ wx_msg_id/msg_svr_id 映射（INSERT OR IGNORE 幂等）

设计依据：docs/DESIGN_DB_CHAIN.md §五-补/§十三。
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import time

from ..msglog import message_log

log = logging.getLogger("interaction.dbchain.store")

# ---------------------------------------------------------------- 线程锁
# 跟随 message_log._locked 风格：跨线程共享连接（决策层读 + ingest 写）
_DB_LOCK = threading.RLock()


def _locked(fn):
    import functools
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        with _DB_LOCK:
            return fn(*a, **kw)
    return wrapper


# ---------------------------------------------------------------- 侧表 schema
_DBCHAIN_MIGRATIONS = (
    ("wxid_map", None, """
        CREATE TABLE IF NOT EXISTS wxid_map (
            wxid       TEXT PRIMARY KEY,
            session_id INTEGER,
            kind       TEXT,
            names_json TEXT,
            created_ts REAL,
            updated_ts REAL
        )
    """),
    ("dbchain_msgs", None, """
        CREATE TABLE IF NOT EXISTS dbchain_msgs (
            id          INTEGER PRIMARY KEY,
            chatlog_id  INTEGER,
            wx_msg_id   INTEGER,
            msg_svr_id  INTEGER,
            talker      TEXT,
            sender_wxid TEXT,
            kind        TEXT,
            extra_json  TEXT,
            fetched     INTEGER DEFAULT 0,
            UNIQUE(talker, wx_msg_id)
        )
    """),
)


def _migrate_dbchain(conn):
    """dbchain 侧表幂等建表（风格同 message_log._migrate）。"""
    cols_cache = {}
    for table, col, ddl in _DBCHAIN_MIGRATIONS:
        if table not in cols_cache:
            cols_cache[table] = {r["name"] for r in
                                 conn.execute(f"PRAGMA table_info({table})")}
        if col is None:
            # 全新表：CREATE TABLE IF NOT EXISTS
            if table not in cols_cache or not cols_cache[table]:
                conn.execute(ddl)
        elif col not in cols_cache[table]:
            conn.execute(ddl)
    conn.commit()


# ---------------------------------------------------------------- kind → content_type 映射
# docs/DESIGN_DB_CHAIN.md §五-补
_KIND_TO_CONTENT_TYPE = {
    "text": "text",
    "quote": "quote",
    "emoji": "sticker",
    "image": "image",
    "link": "link",
    "chathistory": "chat_record",
    "system": "system",
    "pat": "text",
}

# 多媒体类占位符（与旧链路 history_collect._MEDIA_PLACEHOLDER 对齐）
_KIND_TO_PLACEHOLDER = {
    "file": "[文件]",
    "video": "[视频]",
    "voice": "[语音]",
    "redpacket": "[红包]",
    "miniprogram": "[小程序]",
    "location": "[位置]",
    "voip": "[语音通话]",
    "card": "[名片]",
    "placeholder": "[不支持的消息]",
    "unknown": "[未知消息]",
}

# 默认落入 multimedia 的 kind
_MULTIMEDIA_KINDS = {"file", "video", "voice", "redpacket", "miniprogram",
                     "location", "voip", "card", "placeholder", "unknown"}


def _kind_to_content_type(kind: str) -> str:
    if kind in _KIND_TO_CONTENT_TYPE:
        return _KIND_TO_CONTENT_TYPE[kind]
    return "multimedia"


def _build_content(kind: str, text: str, extra: dict) -> str:
    """按旧链路实际落库格式构造 content 文本。

    实证（workspace/chatlogs/chatlog.db 现有行）：
    - text:   正文原文
    - quote:  "被引用者显示名：被引用内容\n引用者正文"（旧链路 OCR 把引用卡
              拆成两行：第一行是被引用消息，第二行是引用者的评论）
    - link:   "[链接] <url>"（url 优先；无 url 时 "[链接]"）
    - image:  "[图片]"
    - sticker:"[表情包]"
    - 多媒体: "[图片]"/"[表情]"/"[视频]" 等占位符
    """
    if kind == "text":
        return text or ""
    if kind == "quote":
        ref_name = (extra or {}).get("ref_name", "")
        ref_content = (extra or {}).get("ref_content", "")
        parts = []
        if ref_name or ref_content:
            parts.append(f"{ref_name}:{ref_content}" if ref_name else ref_content)
        if text:
            parts.append(text)
        return "\n".join(parts)
    if kind == "link":
        url = (extra or {}).get("url", "")
        return f"[链接] {url}" if url else "[链接]"
    if kind == "image":
        return "[图片]"
    if kind == "emoji":
        return "[表情包]"
    if kind == "chathistory":
        return "[聊天记录]"
    if kind == "system":
        return text or ""
    # 其余多媒体类
    return _KIND_TO_PLACEHOLDER.get(kind, "[多媒体消息]")


# ---------------------------------------------------------------- mentions 检测
_MENTION_RE = re.compile(r"@([^\s@，,：:]+)")


def _extract_mentions(content: str, owner_nick: str) -> list:
    """从正文提取 @提及列表；含 owner_nick 时返回 [owner_nick]（旧链路语义：
    mentions 列只记"是否 @我"，不记全部提及人——session_reader._check_mention_since
    只关心 owner 是否被提及）。"""
    if not content or "@" not in content:
        return []
    if not owner_nick:
        return []
    found = _MENTION_RE.findall(content)
    for f in found:
        if f == owner_nick or f in owner_nick or owner_nick in f:
            return [owner_nick]
    return []


# ---------------------------------------------------------------- wxid_map 操作
@_locked
def _wxid_map_get(conn, wxid: str):
    row = conn.execute(
        "SELECT session_id, kind, names_json FROM wxid_map WHERE wxid=?",
        (wxid,)).fetchone()
    return row


@_locked
def _wxid_map_insert(conn, wxid: str, session_id: int, kind: str, name: str):
    now = time.time()
    conn.execute(
        "INSERT OR REPLACE INTO wxid_map(wxid, session_id, kind, names_json,"
        " created_ts, updated_ts) VALUES(?,?,?,?,?,?)",
        (wxid, session_id, kind, json.dumps([name]), now, now))
    conn.commit()


@_locked
def _wxid_map_update_name(conn, wxid: str, new_name: str):
    """改名：追加名字历史，不新建 session。"""
    row = conn.execute(
        "SELECT names_json FROM wxid_map WHERE wxid=?", (wxid,)).fetchone()
    if not row:
        return
    names = json.loads(row["names_json"] or "[]")
    if new_name not in names:
        names.append(new_name)
    conn.execute(
        "UPDATE wxid_map SET names_json=?, updated_ts=? WHERE wxid=?",
        (json.dumps(names), time.time(), wxid))
    conn.commit()


# ---------------------------------------------------------------- session 解析
def _resolve_display_name(identity, talker: str) -> tuple:
    """返回 (显示名, kind, is_group)。群=chatroom_name，私聊=display_name。"""
    if talker.endswith("@chatroom"):
        name = identity.chatroom_name(talker) or talker
        return name, "chatroom", True
    p = identity.profile(talker)
    utype = p.get("type", -1)
    verify_flag = p.get("verifyFlag", 0)
    if utype == 0 or (verify_flag and verify_flag & 8):
        kind = "official"
    elif utype == 33:
        kind = "system"
    else:
        kind = "private"
    name = identity.display_name(talker)
    return name, kind, False


@_locked
def resolve_session(conn, identity, talker: str) -> tuple:
    """wxid → (session_id, is_new)。

    - wxid_map 命中：直接返回已有 session_id（改名只追加历史，不新建）
    - 未命中：identity 解析显示名 → get_or_create_session → 写 wxid_map
    - 同名不同 wxid 撞名：新 session 名加后缀，避免覆盖旧会话（§十三）
    """
    row = _wxid_map_get(conn, talker)
    if row:
        # 命中：检查名字是否变化，变了就追加历史（不新建 session）
        name, kind, is_group = _resolve_display_name(identity, talker)
        names = json.loads(row["names_json"] or "[]")
        if name not in names:
            _wxid_map_update_name(conn, talker, name)
        # 改名跟随：sessions.name 始终跟踪当前显示名——否则 Navigator
        # 按旧名在首页找不到会话（2026-09-08 怨憎会群改名案例）。
        # session_id 与全部历史保留；新名撞已有 session 时不改（记警告）。
        cur = conn.execute(
            "SELECT name FROM sessions WHERE session_id=?",
            (row["session_id"],)).fetchone()
        if cur and cur["name"] != name:
            clash = conn.execute(
                "SELECT session_id FROM sessions WHERE name=? AND session_id!=?",
                (name, row["session_id"])).fetchone()
            if clash:
                log.warning("resolve_session: 改名 %r→%r 撞 session %s，保持旧名",
                            cur["name"], name, clash["session_id"])
            else:
                conn.execute("UPDATE sessions SET name=? WHERE session_id=?",
                             (name, row["session_id"]))
                conn.commit()
                log.info("resolve_session: session %s 改名 %r → %r",
                         row["session_id"], cur["name"], name)
        return row["session_id"], False

    name, kind, is_group = _resolve_display_name(identity, talker)

    # 撞名检测：同名 session 已存在但属于别的 wxid
    existing = conn.execute(
        "SELECT session_id FROM sessions WHERE name=?", (name,)).fetchone()
    if existing:
        # 检查该 session 是否已被别的 wxid 占用
        occupied = conn.execute(
            "SELECT wxid FROM wxid_map WHERE session_id=?",
            (existing["session_id"],)).fetchone()
        if occupied and occupied["wxid"] != talker:
            # 撞名：加后缀
            base = name
            i = 2
            while True:
                candidate = f"{base}({i})"
                dup = conn.execute(
                    "SELECT session_id FROM sessions WHERE name=?",
                    (candidate,)).fetchone()
                if not dup:
                    name = candidate
                    break
                i += 1
            # 加后缀后视为新建
            session_id = message_log.get_or_create_session(conn, name, is_group)
            _wxid_map_insert(conn, talker, session_id, kind, name)
            return session_id, True

    # 无撞名：直接复用已有 session 或新建
    pre_existing = conn.execute(
        "SELECT session_id FROM sessions WHERE name=?", (name,)).fetchone()
    session_id = message_log.get_or_create_session(conn, name, is_group)
    is_new = pre_existing is None
    _wxid_map_insert(conn, talker, session_id, kind, name)
    return session_id, is_new


# ---------------------------------------------------------------- 消息插入
@_locked
def insert_normalized(conn, session_id: int, identity, talker: str,
                      msgs: list, owner_nick: str = "") -> list:
    """把一批 NormalizedMsg 写入 messages + dbchain_msgs。返回 chatlog 行 id 列表。

    - sender 显示名：is_self 或 is_send → "我"（is_mine=1），否则
      identity.display_name(sender_wxid, chatroom=talker)
    - seq 续 sessions.latest_seq+1；插完更新 latest_seq，earliest_seq 为 NULL 时补
    - ts_hint = create_time/1000，ts_captured = time.time()，source="dbchain"
    - mentions：text/quote 正文含 "@<owner_nick>" 时记 [owner_nick]
    - 事务：整批一个事务；dbchain_msgs INSERT OR IGNORE 幂等
    """
    if not msgs:
        return []

    # 防事务嵌套：resolve_session 路径上的 DML（get_or_create_session /
    # wxid_map_insert）在 Python sqlite3 默认 isolation_level 下会隐式开启
    # 事务，这里先兜底 commit 一次，保证后续 BEGIN IMMEDIATE 不撞车。
    # 真机冒烟教训：首次 poll_once 全部 talker 报
    # "cannot start a transaction within a transaction"。
    if conn.in_transaction:
        conn.commit()

    # 重放幂等：先查 dbchain_msgs 侧表，跳过已存在的 (talker, wx_msg_id)。
    # 不能依赖 msg_uid=sha1(sid|seq|akey) 防重放——seq 递增导致同批重放
    # 也会生成新 msg_uid。侧表 UNIQUE(talker, wx_msg_id) 才是幂等锚点。
    existing_ids = set()
    if msgs:
        wx_ids = [m.get("msg_id") for m in msgs if m.get("msg_id") is not None]
        if wx_ids:
            placeholders = ",".join("?" * len(wx_ids))
            existing_ids = {
                r["wx_msg_id"]
                for r in conn.execute(
                    f"SELECT wx_msg_id FROM dbchain_msgs"
                    f" WHERE talker=? AND wx_msg_id IN ({placeholders})",
                    (talker, *wx_ids)).fetchall()
            }
    msgs = [m for m in msgs if m.get("msg_id") not in existing_ids]
    if not msgs:
        return []

    row = conn.execute(
        "SELECT latest_seq, earliest_seq FROM sessions WHERE session_id=?",
        (session_id,)).fetchone()
    latest_seq = row["latest_seq"] if row and row["latest_seq"] else 0
    earliest_seq = row["earliest_seq"] if row else None

    now = time.time()
    chatlog_ids = []

    conn.execute("BEGIN IMMEDIATE")
    try:
        seq = latest_seq
        for m in msgs:
            seq += 1
            sender_wxid = m.get("sender_wxid") or talker
            is_mine = 1 if (m.get("is_send") or identity.is_self(sender_wxid)) else 0
            sender = "我" if is_mine else identity.display_name(
                sender_wxid, chatroom=talker if talker.endswith("@chatroom") else None)

            kind = m.get("kind", "unknown")
            ctype = _kind_to_content_type(kind)
            text = m.get("text", "") or ""
            extra = m.get("extra", {}) or {}
            content = _build_content(kind, text, extra)
            content_norm = message_log.normalize(content)
            akey = message_log.align_key(sender, content)

            # mentions：仅 text/quote 检查正文
            mentions = ""
            if kind in ("text", "quote") and owner_nick:
                ml = _extract_mentions(content, owner_nick)
                if ml:
                    mentions = ",".join(ml)

            ts_hint = (m.get("create_time") or 0) / 1000.0 or None

            cur = conn.execute(
                "INSERT OR IGNORE INTO messages"
                "(session_id, seq, ts_hint, ts_text, ts_captured, sender,"
                " is_mine, content_type, content, content_norm, complete,"
                " ocr_conf, source, align_key, msg_uid, mentions)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (session_id, seq, ts_hint, None, now, sender,
                 is_mine, ctype, content, content_norm, 1,
                 None, "dbchain", akey,
                 message_log._msg_uid(session_id, seq, akey), mentions))
            # _msg_uid 是 message_log 私有函数；公式 sha1(f"{sid}|{seq}|{akey}")[:24]
            # 已稳定，直接引用避免重复实现（§五-补 允许二选一）

            if cur.rowcount > 0:
                chatlog_id = cur.lastrowid
                chatlog_ids.append(chatlog_id)
                # 侧表（幂等：同 talker+wx_msg_id 已存在则忽略）
                conn.execute(
                    "INSERT OR IGNORE INTO dbchain_msgs"
                    "(chatlog_id, wx_msg_id, msg_svr_id, talker, sender_wxid,"
                    " kind, extra_json, fetched)"
                    " VALUES(?,?,?,?,?,?,?,0)",
                    (chatlog_id, m.get("msg_id"), m.get("msg_svr_id"),
                     talker, sender_wxid, kind, json.dumps(extra)))
            else:
                # msg_uid 冲突（理论上不会，因为 seq 递增）：查已有行
                existing = conn.execute(
                    "SELECT id FROM messages WHERE session_id=? AND seq=?",
                    (session_id, seq)).fetchone()
                if existing:
                    chatlog_ids.append(existing["id"])

        # 更新会话游标
        new_latest = latest_seq + len(msgs)
        if earliest_seq is None:
            conn.execute(
                "UPDATE sessions SET latest_seq=?, earliest_seq=? WHERE session_id=?",
                (new_latest, latest_seq + 1, session_id))
        else:
            conn.execute(
                "UPDATE sessions SET latest_seq=? WHERE session_id=?",
                (new_latest, session_id))

        conn.commit()
    except Exception:
        conn.rollback()
        raise

    return chatlog_ids


# ---------------------------------------------------------------- 初始化
@_locked
def init_dbchain_tables(conn):
    """确保侧表存在（幂等）。connect() 后调用一次即可。"""
    _migrate_dbchain(conn)
