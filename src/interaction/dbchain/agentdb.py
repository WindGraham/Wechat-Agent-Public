# -*- coding: utf-8 -*-
"""agentdb.py — AgentDB：agent 专用数据库（ETL 模块，docs/AGENTDB_DESIGN.md 块一）。

链路：mirror.db（微信明文副本）→ ETL 转换算法 → AgentDB。
AgentDB 是 agent 的唯一事实源：schema 自控、字段冗余到位、图片索引稳定，
prompt 组装零 join 零判断。

五张表（schema 以 docs/AGENTDB_DESIGN.md §2 为准，一字不差）：
  users            用户档案（四元组全字段，空就是空串）
  chatrooms        群档案（当前群名，改名跟随）
  chatroom_members 群成员（talker+wxid → group_nick/inviter）
  sessions         会话（kind/name/msg_cursor/img_cursor）
  messages         消息（行内冗余发送者四元组快照 + img_idx 稳定索引）

ETL：
  sync_identity    档案灌入（全量 upsert + members 全量替换）
  transform_row    单条 normalize 输出 → messages 行（四元组快照/seq/img_idx/
                   quote 物化/INSERT OR IGNORE 幂等）
  transform_batch  同 talker 一批 → 单事务批量 transform_row
  incremental_ingest  一批 talker→行 → 逐 talker transform_batch（各自事务）
  harvest_thumbs   扫未落盘缩略图 → 设备 image2/<m0>/<m1>/th_<md5> 拉取落盘
  advance_cursor   显式推进会话游标（正常链路自动维护，仅续跑/修复用）

三条铁律：设备侧命令全部只读（root cp 到 /data/local/tmp 再 pull），
不写微信目录、不以读写模式开源库、不注入微信进程。

异常路径纪律（W9/R3 修复，全部有沙箱复现证据）：
- seq 冲突（UNIQUE(talker,seq)）**绝不静默吞**：不是重放就 raise CursorConflict；
- 群聊无 sender 前缀 → sender_wxid=''（绝不拿 talker 兜底造人）；
- harvest 失败落 fetch_status，扫描跳过 thumb_missing，避免头部饿死；
- 游标是"最大 seq 水位"，advance_cursor 不允许低于既有 MAX(seq)（force 也不行）。

设计依据：docs/AGENTDB_DESIGN.md §2/§3。
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading

from .normalize import (KIND_IMAGE, KIND_PAT, KIND_QUOTE, KIND_SKIP,
                        is_official)
from ...shared.local_ids import owner_wxid

log = logging.getLogger("interaction.dbchain.agentdb")

# ---------------------------------------------------------------- 线程锁
# 跟随 store.py 风格：跨线程共享连接（ETL 写 + 决策层读）
# 注意：这把 RLock 只保证**本进程内调用串行化**（sqlite3 连接与事务不被并发
# 交叉），不提供 sqlite3 连接本身的线程安全语义——多进程/多实例并发仍要靠
# SQLite 自身锁 + CursorConflict 重试（见 transform_row/_transform_row_locked）。
# 设备 I/O（adb.shell/pull、文件落盘）一律在锁外做，避免拖住全局锁。
_DB_LOCK = threading.RLock()


class CursorConflict(RuntimeError):
    """seq 冲突：会话 msg_cursor 落后于既有 messages 行。

    触发场景：UNIQUE(talker,seq) 命中，但 (talker,wx_msg_id) 不存在——
    说明 seq 水位与库内行不一致（如游标被回退/多进程并发写），**不是重放**。
    R3 证据：advance_cursor(force=True) 回退后 transform_row(msg_id=2002)
    返回 None → 消息永久消失；双进程单条 API 800 期望 → 799 落库。
    修复后显式抛出：调用方修好游标（advance_cursor 只允许修到 MAX(seq)）后
    重放即可，消息绝不静默丢失。
    """

    def __init__(self, talker: str, seq: int, wx_msg_id: int = 0,
                 msg_cursor: int = 0, detail: str = ""):
        self.talker = talker
        self.seq = seq
        self.wx_msg_id = wx_msg_id
        self.msg_cursor = msg_cursor
        super().__init__(
            f"CursorConflict: talker={talker!r} seq={seq}"
            f" wx_msg_id={wx_msg_id} msg_cursor={msg_cursor}"
            + (f" ({detail})" if detail else ""))



def _locked(fn):
    import functools
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        with _DB_LOCK:
            return fn(*a, **kw)
    return wrapper


# ---------------------------------------------------------------- 设备侧常量（三条铁律：只读）
DEVICE_ROOT = "/data/data/com.tencent.mm/MicroMsg"
DEVICE_STAGING_THUMB = "/data/local/tmp/dsh_dbchain_thumb"

# ---------------------------------------------------------------- fetch_status 状态机
# 单调升级：thumb_ok 不得覆盖 full_ok；失败标记 thumb_missing/thumb_error 可被成功升级。
# 排序 rank 只用于"不回退"判定（同 rank 且不同值 → 允许覆盖，故 missing 能落在 '' 上）。
FETCH_THUMB_OK = "thumb_ok"          # 缩略图已落盘
FETCH_FULL_OK = "full_ok"            # 原图已落盘（fetch.py 写；不得被 thumb_ok 覆盖）
FETCH_FULL_RAW_WXGF = "full_raw_wxgf"  # 原图已拉回但 wxgf 解码失败：raw 保留
                                       # （full_path 仍指向 raw，raw_full_path 记在
                                       # extra）；与 full_ok 同 rank，可被 full_ok
                                       # 升级，永不被 thumb_ok 降级
FETCH_THUMB_MISSING = "thumb_missing"  # 设备侧确定没有该缩略图（跳过扫描，显式重试用 retry_missing）
FETCH_THUMB_ERROR = "thumb_error"    # 设备/IO 异常（瞬时，下一轮仍扫）
_FETCH_RANK = {"": 0, FETCH_THUMB_MISSING: 0, FETCH_THUMB_ERROR: 0,
               FETCH_THUMB_OK: 1, FETCH_FULL_RAW_WXGF: 2, FETCH_FULL_OK: 2}


def _merge_fetch_status(cur: str, new: str) -> str:
    """状态单调升级：rank(new) >= rank(cur) 才覆盖（full_ok 永不被降级）。"""
    cur = cur or ""
    if _FETCH_RANK.get(new, 0) >= _FETCH_RANK.get(cur, 0):
        return new
    return cur

# ---------------------------------------------------------------- schema（docs/AGENTDB_DESIGN.md §2，一字不差）
_SCHEMA_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS users (
  wxid        TEXT PRIMARY KEY,
  nickname    TEXT NOT NULL DEFAULT '',
  remark      TEXT NOT NULL DEFAULT '',
  alias       TEXT NOT NULL DEFAULT '',
  utype       INTEGER NOT NULL DEFAULT -1,
  is_self     INTEGER NOT NULL DEFAULT 0
)""",
    """CREATE TABLE IF NOT EXISTS chatrooms (
  talker      TEXT PRIMARY KEY,
  name        TEXT NOT NULL DEFAULT ''
)""",
    """CREATE TABLE IF NOT EXISTS chatroom_members (
  talker      TEXT NOT NULL,
  wxid        TEXT NOT NULL,
  group_nick  TEXT NOT NULL DEFAULT '',
  inviter     TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (talker, wxid)
)""",
    """CREATE TABLE IF NOT EXISTS sessions (
  talker      TEXT PRIMARY KEY,
  kind        TEXT NOT NULL,
  name        TEXT NOT NULL,
  msg_cursor  INTEGER NOT NULL DEFAULT 0,
  img_cursor  INTEGER NOT NULL DEFAULT 0
)""",
    """CREATE TABLE IF NOT EXISTS messages (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  talker      TEXT NOT NULL,
  seq         INTEGER NOT NULL,
  wx_msg_id   INTEGER NOT NULL,
  msg_svr_id  INTEGER NOT NULL DEFAULT 0,
  ts          INTEGER NOT NULL,
  sender_wxid TEXT NOT NULL DEFAULT '',
  sender_group_nick TEXT NOT NULL DEFAULT '',
  sender_nickname  TEXT NOT NULL DEFAULT '',
  sender_remark    TEXT NOT NULL DEFAULT '',
  is_mine     INTEGER NOT NULL DEFAULT 0,
  kind        TEXT NOT NULL,
  text        TEXT NOT NULL DEFAULT '',
  extra_json  TEXT NOT NULL DEFAULT '{}',
  img_idx     INTEGER NOT NULL DEFAULT 0,
  thumb_path  TEXT NOT NULL DEFAULT '',
  full_path   TEXT NOT NULL DEFAULT '',
  fetch_status TEXT NOT NULL DEFAULT '',
  UNIQUE (talker, wx_msg_id),
  UNIQUE (talker, seq)
)""",
    "CREATE INDEX IF NOT EXISTS idx_msg_svrid ON messages(talker, msg_svr_id)",
    "CREATE INDEX IF NOT EXISTS idx_msg_img ON messages(talker, img_idx) WHERE img_idx > 0",
    # W9 迁移：idx_msg_talker_seq 与 UNIQUE(talker,seq) 自动索引完全重复
    # （省 ~2.8MB + 写放大），DROP INDEX IF EXISTS 幂等，老库打开即升级；
    # 补 harvest 扫描专用部分索引（WHERE kind='image' AND thumb_path=''）。
    "DROP INDEX IF EXISTS idx_msg_talker_seq",
    "CREATE INDEX IF NOT EXISTS idx_msg_thumb_pending"
    " ON messages(talker, img_idx) WHERE kind='image' AND thumb_path=''",
)


class AgentDB:
    """AgentDB：agent 专用数据库（ETL 写入层）。

    用法：
        db = AgentDB("workspace/agentdb/agent.db")
        db.sync_identity(identity)                # 档案灌入（全量 upsert）
        row_id = db.transform_row(talker, n)      # 单条 normalize 输出 → 行 id
        stats = db.transform_batch(talker, rows)  # 一批 → 事务批量
        stats = db.incremental_ingest(by_talker)  # 主循环增量入口（逐 talker）
        stats = db.harvest_thumbs(adb, acct_dir)  # 缩略图落盘
    """

    def __init__(self, path: str):
        self.path = path
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        # check_same_thread=False：ETL 写线程 + 决策层读线程共享同一连接
        # （W9/R3 P2：默认 check_same_thread=True 会在跨线程调用时抛
        #  sqlite3.ProgrammingError）。真正的并发保护是 _DB_LOCK（进程内串行）
        #  + SQLite 文件锁 + CursorConflict（跨进程冲突显式抛出后重试）。
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        # exFAT：WAL 需要共享内存映射，exFAT 不支持 → 用 DELETE 日志模式
        self.conn.execute("PRAGMA journal_mode=DELETE")
        # 多实例/多进程写并发：让 SQLite 自己等锁而不是立刻 SQLITE_BUSY
        self.conn.execute("PRAGMA busy_timeout=15000")
        self._owner_cache: "str | None" = None
        self._init_schema()

    # ---------------------------------------------------------------- 建表
    @_locked
    def _init_schema(self):
        """建五张表 + 全部索引/UNIQUE（幂等，可重复调用）。"""
        for ddl in _SCHEMA_STATEMENTS:
            self.conn.execute(ddl)
        self.conn.commit()

    # ---------------------------------------------------------------- 档案灌入
    @_locked
    def sync_identity(self, identity) -> dict:
        """IdentityBook 全量灌入 users/chatrooms/chatroom_members。

        - users 全量 upsert（wxid/nickname/remark/alias/utype/is_self）
        - chatrooms upsert（talker/name，改名跟随：name 以当前为准 UPDATE）
        - chatroom_members 全量替换（先 DELETE 再 INSERT；talker+wxid →
          group_nick/inviter）
        - 改名检测与历史不动原则：档案表以最新为准 UPDATE；
          messages 历史行的四元组快照**不回改**（文档原则）。
        - 全量纳入原则（§1）：为全部 chatrooms 预建 sessions 行——0 消息的群
          也有会话行（known_sessions 不缺失）；INSERT OR IGNORE 不覆盖已存在
          （改名跟随语义保留，由 transform 时的 _resolve_session_locked 维护）。
        返回统计 dict。

        stats 语义（W9/R3 P3 修复）：
        - users / chatrooms = **实际 upsert 计数**（新插入 + 值确有变化的更新；
          值没变的重复 sync 计 0，不再是无脑循环计数）；
        - users_total = sync 后 users 表实际行数（对拍/巡检用）；
        - members / sessions = 全量替换 / 预建的实际行数。

        入口先收尾悬挂事务（conn.in_transaction → commit），与 transform_batch
        一致：W9/R3 P2——replay/异常后遗留的未提交事务曾让 BEGIN IMMEDIATE
        抛 "cannot start a transaction within a transaction"。
        """
        stats = {"users": 0, "users_total": 0, "chatrooms": 0, "members": 0,
                 "sessions": 0}
        # 记住最近一份 identity：transform 时解析 session 名/发送者快照兜底
        self._identity = identity
        # 档案重载 → 库主缓存失效（W9/R3 P3：_owner_wxid 结果缓存）
        self._owner_cache = None
        conn = self.conn
        if conn.in_transaction:
            conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        try:
            # users 全量 upsert（值无变化时不写：省写放大 + 计数真实）
            for wxid, p in identity._profiles.items():
                cur = conn.execute(
                    "INSERT INTO users(wxid, nickname, remark, alias, utype,"
                    " is_self) VALUES(?,?,?,?,?,?)"
                    " ON CONFLICT(wxid) DO UPDATE SET"
                    " nickname=excluded.nickname, remark=excluded.remark,"
                    " alias=excluded.alias, utype=excluded.utype,"
                    " is_self=excluded.is_self"
                    " WHERE users.nickname IS NOT excluded.nickname"
                    "    OR users.remark IS NOT excluded.remark"
                    "    OR users.alias IS NOT excluded.alias"
                    "    OR users.utype IS NOT excluded.utype"
                    "    OR users.is_self IS NOT excluded.is_self",
                    (wxid, p.get("nickname", ""), p.get("remark", ""),
                     p.get("alias", ""),
                     p.get("type", -1) if p.get("type") is not None else -1,
                     1 if identity.is_self(wxid) else 0))
                stats["users"] += max(cur.rowcount, 0)
            stats["users_total"] = conn.execute(
                "SELECT COUNT(*) c FROM users").fetchone()["c"]

            # chatrooms upsert（改名跟随：name 以当前为准）
            for talker in identity.all_chatrooms():
                name = identity.chatroom_name(talker) or ""
                cur = conn.execute(
                    "INSERT INTO chatrooms(talker, name) VALUES(?,?)"
                    " ON CONFLICT(talker) DO UPDATE SET name=excluded.name"
                    " WHERE chatrooms.name IS NOT excluded.name",
                    (talker, name))
                stats["chatrooms"] += max(cur.rowcount, 0)

            # chatroom_members 全量替换
            conn.execute("DELETE FROM chatroom_members")
            for talker in identity.all_chatrooms():
                for wxid, group_nick in identity.chatroom_members(talker).items():
                    conn.execute(
                        "INSERT OR REPLACE INTO chatroom_members"
                        "(talker, wxid, group_nick, inviter) VALUES(?,?,?,?)",
                        (talker, wxid, group_nick or "", ""))
                    stats["members"] += 1

            # 全量纳入：为全部 chatrooms 预建 sessions 行（0 消息的群也有
            # 会话行）。INSERT OR IGNORE——已存在的不覆盖（游标/历史保留），
            # 改名跟随由 transform 时的 _resolve_session_locked 维护。
            for talker in identity.all_chatrooms():
                name = identity.chatroom_name(talker) or talker
                cur = conn.execute(
                    "INSERT OR IGNORE INTO sessions"
                    "(talker, kind, name, msg_cursor, img_cursor)"
                    " VALUES(?,?,?,0,0)", (talker, "chatroom", name))
                if cur.rowcount > 0:
                    stats["sessions"] += 1

            conn.commit()
        except Exception:
            conn.rollback()
            raise
        log.info("sync_identity: %d users(写)/%d total, %d chatrooms,"
                 " %d members, %d sessions 预建", stats["users"],
                 stats["users_total"], stats["chatrooms"],
                 stats["members"], stats["sessions"])
        return stats

    # ---------------------------------------------------------------- 会话解析
    def _resolve_identity(self, identity):
        """transform 链路上可用的 identity：参数优先，其次 sync_identity 记忆。"""
        return identity if identity is not None else getattr(
            self, "_identity", None)

    def _resolve_session_locked(self, talker: str, identity=None) -> sqlite3.Row:
        """sessions 行取或建（调用方须已持锁）。

        首次 transform 该 talker 时创建；kind/name 判定参照 store.py
        _resolve_display_name 逻辑：chatroom/official/system/private。
        改名跟随：已存在时 name 以 identity 当前解析为准 UPDATE
        （历史消息行的四元组快照不回改）。
        """
        identity = self._resolve_identity(identity)
        conn = self.conn
        row = conn.execute("SELECT * FROM sessions WHERE talker=?",
                           (talker,)).fetchone()
        name, kind = self._resolve_display_name(identity, talker)
        if row is not None:
            # 改名跟随：sessions.name 始终跟踪当前显示名
            if row["name"] != name:
                conn.execute("UPDATE sessions SET name=? WHERE talker=?",
                             (name, talker))
                log.info("session %s 改名 %r → %r", talker, row["name"], name)
            # kind 纠正：档案表可回改（如旧版误归 private 的公众号行在
            # 下次 sync/transform 时纠正为 official）；消息行快照不动。
            if row["kind"] != kind:
                conn.execute("UPDATE sessions SET kind=? WHERE talker=?",
                             (kind, talker))
                log.info("session %s kind 纠正 %r → %r", talker,
                         row["kind"], kind)
            return row
        conn.execute(
            "INSERT INTO sessions(talker, kind, name, msg_cursor, img_cursor)"
            " VALUES(?,?,?,0,0)", (talker, kind, name))
        log.info("session 新建: %s (%s) %r", talker, kind, name)
        return conn.execute("SELECT * FROM sessions WHERE talker=?",
                            (talker,)).fetchone()

    @staticmethod
    def _resolve_display_name(identity, talker: str) -> tuple:
        """(显示名, kind)。群=chatroom_name；私聊按 utype 分 official/system/private。

        与 store.py _resolve_display_name 同一规则（utype==0→official、
        utype==33→system，docs/AGENTDB_DESIGN.md §3），并叠加 normalize 的
        is_official 兜底：gh_*、filehelper 等无 rcontact 行的系统号归
        official（真机实测：8 个公众号 + filehelper 曾误归 private）。
        identity 为 None（未 sync_identity）时退化为 talker/private。
        """
        if identity is None:
            return talker, "private"
        if talker.endswith("@chatroom"):
            name = identity.chatroom_name(talker) or talker
            return name, "chatroom"
        p = identity.profile(talker)
        utype = p.get("type", -1)
        # verifyFlag & 0x8 = 公众号认证位：老号注册的公众号 type 可能是
        # 3（陌生人语义）单靠 type 会漏（2026-10-20 潇湘晨报 a40067909
        # type=3/verifyFlag=1053 被误判 private → 必回规则回复订阅号推送）。
        verify_flag = p.get("verifyFlag", 0)
        if utype == 0 or (verify_flag and verify_flag & 8):
            kind = "official"
        elif utype == 33:
            kind = "system"
        elif is_official(talker):
            kind = "official"
        else:
            kind = "private"
        name = identity.display_name(talker)
        return name, kind

    # ---------------------------------------------------------------- 发送者四元组快照
    def _owner_wxid(self) -> str:
        """库主 wxid：users 表里 utype=1（rcontact.type=1）的那个。

        真机库里 isSend=1 只可能是库主发的（主人是另一台设备上的账号，
        在本库以陌生人身份出现，不会在本机发出消息）。users 未灌入时
        退化为 local_ids 里的库主 wxid（见 shared.local_ids）。

        结果缓存在实例上（W9/R3 P3：transform 每条消息都查一次太浪费）；
        缓存失效点 = sync_identity（档案重载），见 invalidate_owner_cache()。
        """
        if self._owner_cache:
            return self._owner_cache
        # 排除 @openim/@chatroom 等后缀账号（真机实测：企业微信服务号
        # "外卖宝藏神券" 的 rcontact.type 也是 1，会抢走库主判定）
        row = self.conn.execute(
            "SELECT wxid FROM users WHERE utype=1 AND wxid NOT LIKE '%@%'"
            " ORDER BY wxid LIMIT 1"
        ).fetchone()
        self._owner_cache = row["wxid"] if row is not None \
            else owner_wxid()
        return self._owner_cache

    def invalidate_owner_cache(self):
        """让 _owner_wxid 缓存失效（档案重载/手工改 users 后显式调用）。"""
        self._owner_cache = None

    def _sender_snapshot(self, talker: str, n: dict, identity,
                         srow: sqlite3.Row) -> tuple:
        """(sender_wxid, sender_group_nick, sender_nickname, sender_remark, is_mine)。

        is_mine 唯一判据：n.is_send==1（本机库主发出的）。绝不能用
        identity.is_self(sender_wxid)——SELF_WXIDS（陈曦/主人双账号）是
        "档案上同一个人"的标注（users.is_self=1 保留），不是"这条消息是
        本机发的"：主人从另一账号发的消息对本机是收到的，is_mine=0。
        is_send=1 时 sender_wxid 归库主：群聊自己发的 content 无 'wxid:\\n'
        前缀，split_sender 会兜底成 talker（群 id），私聊无前缀会兜底成
        对方 talker——都必须改归库主 wxid 再查四元组快照。

        群聊且**无前缀**（is_send=0）→ sender_wxid=''（W9/R3 P1）：split_sender
        对无前缀 content 兜底成 talker，若照抄就会在 prompt 里凭空造人
        （真机 2,270 行：placeholder 1,494 + system 776 渲染成
        "示例群I <10000000002@chatroom> : [不支持的消息]"）。宁可留空——
        "不知道谁发的"是事实，talker 不是发送者。私聊保持 talker。
        """
        conn = self.conn
        is_group = talker.endswith("@chatroom")
        is_mine = 1 if n.get("is_send") else 0
        if is_mine:
            # 自己发的：群聊/私聊 content 都无发送者前缀，sender 归库主
            sender_wxid = self._owner_wxid()
        elif is_group:
            # split_sender 的兜底值就是 talker → 与 talker 相同即"无前缀"
            sender_wxid = (n.get("sender_wxid") or "").strip()
            if sender_wxid == talker:
                sender_wxid = ""
        else:
            sender_wxid = talker

        group_nick = ""
        nickname = ""
        remark = ""
        if is_group and sender_wxid:
            # 群聊：群昵称快照（chatroom_members 已灌入）
            mrow = conn.execute(
                "SELECT group_nick FROM chatroom_members"
                " WHERE talker=? AND wxid=?", (talker, sender_wxid)).fetchone()
            if mrow is not None:
                group_nick = mrow["group_nick"] or ""
        if sender_wxid:
            urow = conn.execute(
                "SELECT nickname, remark FROM users WHERE wxid=?",
                (sender_wxid,)).fetchone()
            if urow is not None:
                nickname = urow["nickname"] or ""
                remark = urow["remark"] or ""
            elif identity is not None:
                # users 表未覆盖（理论上 sync_identity 已全量灌入，兜底）
                p = identity.profile(sender_wxid)
                nickname = p.get("nickname", "")
                remark = p.get("remark", "")
        return sender_wxid, group_nick, nickname, remark, is_mine

    # ---------------------------------------------------------------- 消息转换
    @_locked
    def transform_row(self, talker: str, n: dict,
                      identity=None) -> "int | None":
        """normalize_row 输出 → messages 行 id；skip/重放失败 → None。

        - 发送者四元组快照（写入时快照，改名不改历史）
        - kind==image → img_idx = 会话 img_cursor+1（sessions 表维护），
          thumb_md5 记入 extra_json，thumb_path 留空（落盘由 harvest_thumbs 做）
        - kind==quote → ref_msg_id 物化：SELECT id FROM messages
          WHERE talker=? AND msg_svr_id=ref_svrid ORDER BY seq LIMIT 1
          （miss → None 存 extra，并打 extra.ref_pending=1 供后续补链）
        - seq = 会话内连续（sessions.msg_cursor 维护）
        - 幂等键是 UNIQUE(talker, wx_msg_id)：命中 → 返回已有行 id、不推进
          游标；**未命中却撞 UNIQUE(talker,seq) → raise CursorConflict**
          （W9/R3 P1，绝不 return None 静默丢消息）。
        - 异常一律 rollback 后再抛（单条路径自持事务）：避免把写锁留在
          半开事务里，多进程重试才能立刻重新读到别人的提交。
        """
        try:
            row_id, _ = self._transform_row_locked(talker, n, identity,
                                                   _in_batch=False)
        except Exception:
            if self.conn.in_transaction:
                self.conn.rollback()
            raise
        return row_id

    def _transform_row_locked(self, talker: str, n: dict, identity=None,
                              _in_batch: bool = False) -> "tuple[int|None, bool]":
        """返回 (行 id 或 None, 是否新插入)。transform_row/transform_batch 共用。

        幂等 / 冲突判定顺序（W9/R3 P1：seq 冲突绝不静默丢消息）：
        1. kind==skip → (None, False)；
        2. **先按 (talker, wx_msg_id) 查**：命中 = 真重放 → 返回既有行 id，
           不推进 seq/img_cursor；
        3. 未命中 = 新消息：seq = msg_cursor+1；若 seq <= msg_cursor（游标被
           回退）或该 seq 已被别的行占用 → raise CursorConflict；
        4. INSERT OR IGNORE 只作最后防线：rowcount==0 时**区分约束**——
           (talker,wx_msg_id) 命中 → 重放；否则是 UNIQUE(talker,seq) 冲突
           → raise CursorConflict（旧实现这里直接 return None，消息永久消失）。
        """
        if n.get("kind") == KIND_SKIP:
            return None, False
        identity = self._resolve_identity(identity)
        conn = self.conn
        srow = self._resolve_session_locked(talker, identity)
        wx_msg_id = n.get("msg_id") or 0

        # ---- 重放判定：只认 (talker, wx_msg_id)，绝不看 seq 猜
        if wx_msg_id:
            replay = conn.execute(
                "SELECT id, kind FROM messages WHERE talker=? AND wx_msg_id=?",
                (talker, wx_msg_id)).fetchone()
            if replay is not None:
                # 修复/补全：如果既有行曾因 XML 未就绪落成 unknown，而当前新行已成功解析出真实 kind（如 link/quote/file 等）
                cur_kind = n.get("kind", "unknown")
                if replay["kind"] == "unknown" and cur_kind not in ("unknown", KIND_SKIP):
                    new_text = n.get("text", "") or ""
                    new_extra = dict(n.get("extra") or {})
                    conn.execute(
                        "UPDATE messages SET kind=?, text=?, extra_json=? WHERE id=?",
                        (cur_kind, new_text, json.dumps(new_extra, ensure_ascii=False), replay["id"])
                    )
                    log.info("agentdb: 消息 id=%d (wx_msg_id=%d) 延迟补全为 kind=%s",
                             replay["id"], wx_msg_id, cur_kind)
                return replay["id"], False

        msg_cursor = srow["msg_cursor"] or 0
        seq = msg_cursor + 1

        def _conflict(detail: str):
            """抛 CursorConflict 前收尾事务（单条路径自持事务；批量交给调用方）。"""
            if not _in_batch and conn.in_transaction:
                conn.rollback()
            raise CursorConflict(talker, seq, wx_msg_id, msg_cursor, detail)

        if seq <= msg_cursor:
            _conflict("msg_cursor 水位倒退，seq 无法前进")
        occupied = conn.execute(
            "SELECT wx_msg_id FROM messages WHERE talker=? AND seq=?",
            (talker, seq)).fetchone()
        if occupied is not None:
            _conflict(f"seq 已被 wx_msg_id={occupied['wx_msg_id']} 占用"
                      "（游标落后于库内行，先 advance_cursor 修复到 MAX(seq)）")

        sender_wxid, group_nick, nickname, remark, is_mine = \
            self._sender_snapshot(talker, n, identity, srow)

        kind = n.get("kind", "unknown")
        text = n.get("text", "") or ""
        extra = dict(n.get("extra") or {})

        # 拍一拍：模板里的 ${wxid} 占位符在此按生产链换名（群昵称>备注>
        # 昵称，与发送者显示同一优先级、同一时间快照），入库即为终稿文本
        if kind == KIND_PAT and "${" in text:
            def _pat_name(mo):
                w = mo.group(1)
                r = conn.execute(
                    "SELECT group_nick FROM chatroom_members"
                    " WHERE talker=? AND wxid=?", (talker, w)).fetchone()
                g = (r["group_nick"] or "") if r else ""
                r = conn.execute(
                    "SELECT remark, nickname FROM users WHERE wxid=?",
                    (w,)).fetchone()
                rem, nn = (r["remark"] or "", r["nickname"] or "") if r \
                    else ("", "")
                return g or rem or nn or w
            import re as _re
            text = _re.sub(r'\$\{(wxid_[^}]+)\}', _pat_name, text)

        img_idx = 0
        if kind == KIND_IMAGE:
            img_idx = srow["img_cursor"] + 1

        if kind == KIND_QUOTE:
            ref_svrid = extra.get("ref_svrid", "")
            ref_msg_id = None
            if ref_svrid:
                try:
                    ref_svrid_int = int(ref_svrid)
                except (TypeError, ValueError):
                    ref_svrid_int = 0
                if ref_svrid_int:
                    # W9/R3 P2：同一 msg_svr_id 可能多行（真机实测），
                    # 无 ORDER BY 会取到随机行 → 固定取会话内最早一条。
                    r = conn.execute(
                        "SELECT id FROM messages"
                        " WHERE talker=? AND msg_svr_id=?"
                        " ORDER BY seq LIMIT 1",
                        (talker, ref_svrid_int)).fetchone()
                    if r is not None:
                        ref_msg_id = r["id"]
            # miss → None 存 extra（文档：99.8% 命中，miss 留空）
            extra["ref_msg_id"] = ref_msg_id
            if ref_msg_id is None:
                # W9/R3 P2：留补链标记（被引行可能后到，后续可扫 ref_pending 补）
                extra["ref_pending"] = 1

        cur = conn.execute(
            "INSERT OR IGNORE INTO messages"
            "(talker, seq, wx_msg_id, msg_svr_id, ts, sender_wxid,"
            " sender_group_nick, sender_nickname, sender_remark, is_mine,"
            " kind, text, extra_json, img_idx, thumb_path, full_path,"
            " fetch_status)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (talker, seq, wx_msg_id, n.get("msg_svr_id") or 0,
             n.get("create_time") or 0, sender_wxid, group_nick, nickname,
             remark, is_mine, kind, text, json.dumps(extra, ensure_ascii=False),
             img_idx, "", "", ""))
        if cur.rowcount == 0:
            # 最后防线：INSERT OR IGNORE 被忽略 → 区分是哪条 UNIQUE 约束
            existing = conn.execute(
                "SELECT id FROM messages WHERE talker=? AND wx_msg_id=?",
                (talker, wx_msg_id)).fetchone() if wx_msg_id else None
            if existing is not None:
                # 真重放（并发下另一进程刚好插了同一条）→ 返回既有行 id
                return existing["id"], False
            _conflict("INSERT 被忽略且 wx_msg_id 未命中 → UNIQUE(talker,seq) 冲突")

        row_id = cur.lastrowid
        # 推进会话游标（msg_cursor 恒等于最新 seq；img_cursor 只在图片时前进）
        conn.execute(
            "UPDATE sessions SET msg_cursor=?, img_cursor=? WHERE talker=?",
            (seq, img_idx if kind == KIND_IMAGE else srow["img_cursor"],
             talker))
        if not _in_batch:
            # 单条调用（非 transform_batch 事务内）→ 立即提交
            conn.commit()
        return row_id, True

    @_locked
    def transform_batch(self, talker: str, rows: list,
                        identity=None) -> dict:
        """一批同 talker 的 normalize 输出 → 单事务批量 transform_row。

        返回统计 dict：{"total", "inserted", "skipped", "ids",
        "new_ids", "new_msg_ids"}——
        - ids：本批涉及的行 id（含幂等命中的既有行）
        - new_ids / new_msg_ids：**真正新插入**的行 id / wx_msg_id
          （决策层回调的 mention 判定只认新行，见 incremental_ingest）
        """
        stats = {"total": len(rows), "inserted": 0, "skipped": 0, "ids": [],
                 "new_ids": [], "new_msg_ids": []}
        if not rows:
            return stats
        conn = self.conn
        if conn.in_transaction:
            conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        try:
            for n in rows:
                row_id, inserted = self._transform_row_locked(
                    talker, n, identity, _in_batch=True)
                if row_id is None:
                    stats["skipped"] += 1
                else:
                    stats["ids"].append(row_id)
                    if inserted:
                        stats["inserted"] += 1
                        stats["new_ids"].append(row_id)
                        stats["new_msg_ids"].append(n.get("msg_id"))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return stats

    # ---------------------------------------------------------------- 增量摄取
    @_locked
    def incremental_ingest(self, normalized_by_talker: dict,
                           identity=None) -> dict:
        """一批 talker→normalize 行 → 逐 talker transform_batch（各自事务）。

        主循环（DbchainIngest.poll_once）的落库入口：mirror 增量行经
        normalize_row 归一后按 talker 分组喂进来。语义：

        - **逐 talker 独立事务**：每个 talker 一次 transform_batch
          （BEGIN IMMEDIATE … commit/rollback），单个 talker 失败只记 log +
          errors，不抛也不阻塞其他 talker（主循环不因单个会话中断）；
        - **幂等**：UNIQUE(talker, wx_msg_id) 命中 → 不重复插入、不推进游标
          （整批重放 inserted=0）；
        - **游标自动维护**：transform_row 每插一行就把 sessions.msg_cursor
          推到该行 seq（图片时同步推 img_cursor）；读取用 get_seq_cursor()/
          get_img_cursor()，显式修游标用 advance_cursor()——正常链路不需要；
        - **全量纳入**：不按 kind 过滤（skip 由 _transform_row_locked 丢弃）；
          official/system 会话照常建行入库（是否回话是决策层的策略问题）。

        返回::

            {
              "inserted": int,          # 本批新插入行总数
              "talkers": int,           # 处理的 talker 数
              "sessions": [             # 逐 talker 一条（保序）
                {"talker", "inserted", "skipped", "ids", "new_ids",
                 "new_msg_ids", "seq", "img_cursor"}, ...],
              "errors": [{"talker", "error"}, ...],   # 仅失败时出现
            }
        """
        out = {"inserted": 0, "talkers": 0, "sessions": []}
        if not normalized_by_talker:
            return out
        identity = self._resolve_identity(identity)
        for talker, rows in normalized_by_talker.items():
            if not rows:
                continue
            out["talkers"] += 1
            try:
                st = self.transform_batch(talker, rows, identity=identity)
            except Exception as e:  # noqa: BLE001 — 单 talker 失败不阻塞其他
                log.exception("incremental_ingest: talker=%s 写入失败 %s",
                              talker, e)
                out.setdefault("errors", []).append(
                    {"talker": talker, "error": str(e)})
                continue
            out["inserted"] += st["inserted"]
            out["sessions"].append({
                "talker": talker,
                "inserted": st["inserted"],
                "skipped": st["skipped"],
                "ids": st["ids"],
                "new_ids": st["new_ids"],
                "new_msg_ids": st["new_msg_ids"],
                "seq": self.get_seq_cursor(talker),
                "img_cursor": self.get_img_cursor(talker),
            })
        if out["inserted"]:
            log.info("incremental_ingest: %d talker → %d 新行",
                     out["talkers"], out["inserted"])
        return out

    # ---------------------------------------------------------------- 缩略图落盘
    def harvest_thumbs(self, adb, acct_dir: str, limit: int = 0,
                       workspace: str = "",
                       retry_missing: bool = False) -> dict:
        """扫未落盘缩略图 → 设备 image2 拉取 → 落盘 → 回写 thumb_path。

        - 扫 messages WHERE kind='image' AND thumb_path=''
          AND fetch_status!='thumb_missing'（ORDER BY talker, img_idx，
          确定性顺序；命中部分索引 idx_msg_thumb_pending）
        - thumb_md5 → 设备路径 image2/<m[0:2]>/<m[2:4]>/th_<md5>（§十二规则）
        - root cp → pull → 落 workspace/agentdb/thumbs/<talker>/
          <img_idx>_th_<md5>.jpg
        - 成功 → thumb_path + fetch_status='thumb_ok'（**单调升级**：已是
          full_ok 时保持 full_ok，不被 thumb_ok 覆盖，W9/R3 P2）
        - 确定性失败（无 thumb_md5 / 设备侧没有该文件）→ fetch_status=
          'thumb_missing'（thumb_path 保持 ''），下一轮**跳过**——
          W9/R3 P1 证据：旧实现只 missing++ 不落状态，头部 163 行缺文件
          永久占满 LIMIT 名额，后面的行永远轮不到（生产卡死）。
        - 设备/IO 异常 → fetch_status='thumb_error'（瞬时错误，下一轮仍扫）
        - retry_missing=True → 忽略 thumb_missing 标记，全量重扫（显式重试）
        - **锁粒度**（W9/R3 P2）：SELECT 与 UPDATE 各自入锁，adb.shell/pull
          与文件落盘全部在锁外，不拿全局锁做设备 I/O
        - 增量可用：每轮只扫 thumb_path='' 的行（已落盘的不再扫）；
          limit>0 由 SQL LIMIT 截断；设备侧只读（三条铁律）；adb 可注入 fake
        返回统计 dict：{"total", "ok", "missing", "errors"}。
        """
        conn = self.conn
        sql = ("SELECT id, talker, img_idx, extra_json FROM messages"
               " WHERE kind='image' AND thumb_path=''")
        if not retry_missing:
            sql += " AND fetch_status!='thumb_missing'"
        sql += " ORDER BY talker, img_idx"
        with _DB_LOCK:
            if limit > 0:
                rows = conn.execute(sql + " LIMIT ?", (int(limit),)).fetchall()
            else:
                rows = conn.execute(sql).fetchall()

        stats = {"total": len(rows), "ok": 0, "missing": 0, "errors": 0}
        if not rows:
            return stats

        # 设备微信数据根：多用户设备上 /data/data 恒为 user 0 的树——
        # 工作资料（User 10）的图在 /data/user/10/...，按 adb.user_id 选根
        # （2026-10-20：user0 有一份 9/17 的同账号残留库，thumb 全标缺失）。
        uid = int(getattr(adb, "user_id", 0) or 0)
        dev_root = ("/data/data" if uid == 0
                    else f"/data/user/{uid}") + "/com.tencent.mm/MicroMsg"

        # 落盘根目录：workspace/agentdb/thumbs（相对 workspace 存字符串）
        if workspace:
            thumbs_root = os.path.join(workspace, "agentdb", "thumbs")
        else:
            thumbs_root = os.path.join(os.path.dirname(os.path.abspath(
                self.path)), "thumbs")

        st = DEVICE_STAGING_THUMB
        for row in rows:
            try:
                extra = json.loads(row["extra_json"] or "{}")
                thumb_md5 = (extra.get("thumb_md5") or "").strip().lower()
                if not thumb_md5:
                    # 没有 md5 = 设备上永远找不到 → 标记跳过（不再每轮重扫）
                    self._mark_fetch_status(row["id"], FETCH_THUMB_MISSING)
                    stats["missing"] += 1
                    continue
                dev_dir = (f"{dev_root}/{acct_dir}/image2/"
                           f"{thumb_md5[0:2]}/{thumb_md5[2:4]}")
                dev_path = f"{dev_dir}/th_{thumb_md5}"

                # ---- 以下全部在锁外：设备 I/O + 文件落盘 ----
                # 设备侧：root cp 到中转目录（只读源文件），chmod 后 pull。
                # 注意：目录必须有 o+x（可穿越）——旧的 chmod -R 666 把目录
                # 自身也设成 666（无 x），shell 用户 stat 直接 Permission
                # denied（2026-10-20 实测）。a+rX：目录加执行、文件只加读。
                adb.shell(f"rm -rf {st}; mkdir -p {st}; "
                          f"cp -f '{dev_path}' {st}/ 2>/dev/null; "
                          f"chmod -R a+rX {st}")
                out_dir = os.path.join(thumbs_root, row["talker"])
                os.makedirs(out_dir, exist_ok=True)
                fname = f"{row['img_idx']}_th_{thumb_md5}.jpg"
                local_path = os.path.join(out_dir, fname)
                try:
                    adb.pull(f"{st}/th_{thumb_md5}", local_path)
                except Exception as e:  # noqa: BLE001
                    # 设备侧根本没有这个缩略图（微信已清理/图片过期）：
                    # adb pull 会抛 RuntimeError，旧实现一律当"瞬时错误"标
                    # thumb_error → 每轮重扫、日志刷屏（2026-09-09 真机实测
                    # 50/50 全失败、每 60s 一遍）。这类确定性缺失标
                    # thumb_missing 后跳过（retry_missing=True 可重扫）。
                    msg = str(e)
                    if ("No such file or directory" in msg
                            or "does not exist" in msg):
                        self._mark_fetch_status(row["id"],
                                                FETCH_THUMB_MISSING)
                        stats["missing"] += 1
                        continue
                    raise
                if not os.path.exists(local_path) or \
                        os.path.getsize(local_path) == 0:
                    # 缺文件：落 thumb_missing（不更新 thumb_path）→ 下轮跳过
                    self._mark_fetch_status(row["id"], FETCH_THUMB_MISSING)
                    stats["missing"] += 1
                    continue

                # thumb_path 统一相对 workspace 存字符串
                rel_path = os.path.relpath(local_path, workspace) \
                    if workspace else local_path
                self._mark_fetch_status(row["id"], FETCH_THUMB_OK,
                                        thumb_path=rel_path)
                stats["ok"] += 1
            except Exception as e:  # noqa: BLE001 — 单条失败不阻塞
                log.exception("harvest_thumbs: id=%s 落盘失败 %s",
                              row["id"], e)
                stats["errors"] += 1
                # 瞬时错误：记录但不进 thumb_missing（下轮仍会重扫）
                try:
                    self._mark_fetch_status(row["id"], FETCH_THUMB_ERROR)
                except Exception:  # noqa: BLE001 — 标记失败不掩盖原异常
                    log.exception("harvest_thumbs: id=%s 状态回写失败",
                                  row["id"])
        log.info("harvest_thumbs: %d 扫 %d 落盘 %d 缺 %d 错",
                 stats["total"], stats["ok"], stats["missing"], stats["errors"])
        return stats

    def _mark_fetch_status(self, row_id: int, status: str,
                           thumb_path: "str | None" = None) -> str:
        """回写 fetch_status（单调升级）+ 可选 thumb_path；返回落库状态。

        自持 _DB_LOCK（harvest_thumbs 的 I/O 在锁外，只有这一步入锁）。
        """
        conn = self.conn
        with _DB_LOCK:
            row = conn.execute(
                "SELECT fetch_status FROM messages WHERE id=?",
                (row_id,)).fetchone()
            if row is None:
                return ""
            merged = _merge_fetch_status(row["fetch_status"] or "", status)
            if thumb_path is None:
                conn.execute("UPDATE messages SET fetch_status=? WHERE id=?",
                             (merged, row_id))
            else:
                conn.execute(
                    "UPDATE messages SET thumb_path=?, fetch_status=?"
                    " WHERE id=?", (thumb_path, merged, row_id))
            conn.commit()
            return merged

    # ---------------------------------------------------------------- 查询（ETL 自用时）
    @_locked
    def session_name(self, talker: str) -> str:
        """会话当前显示名（进会话用它；改名跟随保证是当前屏上名）。"""
        row = self.conn.execute("SELECT name FROM sessions WHERE talker=?",
                                (talker,)).fetchone()
        return row["name"] if row is not None else ""

    @_locked
    def session_kind(self, talker: str) -> str:
        """会话类别：chatroom/private/official/system；未知 talker → ""。

        决策触发层用它判断"官方/系统会话是否值得通知"（docs/DESIGN_DB_CHAIN
        §7.2 dbchain_ignore_official）；数据层永远照常入库（AGENTDB_DESIGN §1
        全量纳入）。
        """
        row = self.conn.execute("SELECT kind FROM sessions WHERE talker=?",
                                (talker,)).fetchone()
        return row["kind"] if row is not None else ""

    @_locked
    def talker_for_name(self, session: str) -> str:
        """显示名 → talker（sessions.name 命中；同名取最近活跃的那个）。

        chain._talker_for_session / 重复发送守卫用。talker 本身也认。
        找不到 → ""。
        """
        if not session:
            return ""
        row = self.conn.execute("SELECT talker FROM sessions WHERE talker=?",
                                (session,)).fetchone()
        if row is not None:
            return row["talker"]
        row = self.conn.execute(
            "SELECT s.talker AS talker FROM sessions s"
            " LEFT JOIN messages m ON m.talker = s.talker"
            " WHERE s.name=? GROUP BY s.talker"
            " ORDER BY MAX(m.ts) DESC LIMIT 1", (session,)).fetchone()
        return row["talker"] if row is not None else ""

    @_locked
    def sent_text_recently(self, talker: str, text: str,
                           since_ms: int) -> bool:
        """该会话最近是否已由我发出过这条正文（重复发送守卫用）。

        2026-09-09 事故：重启后在途条目重排，同一条正文重发。判据取
        AgentDB 里 is_mine=1 的行——那是"确实发出去过"的唯一事实源。
        """
        t = (text or "").strip()
        if not talker or not t:
            return False
        row = self.conn.execute(
            "SELECT 1 FROM messages WHERE talker=? AND is_mine=1"
            " AND text=? AND ts>=? LIMIT 1",
            (talker, t, int(since_ms))).fetchone()
        return row is not None

    @_locked
    def get_seq_cursor(self, talker: str) -> int:
        """会话当前 msg_cursor（已转换到的最大 seq）。

        与 advance_cursor() 配套：写入侧由 transform_row/transform_batch 自动
        推进，读取侧就是本方法；proxy 水位线
        （AgentDBReader.get_new_since(talker, last_seq)）以它为基准。
        会话不存在 → 0。
        """
        row = self.conn.execute("SELECT msg_cursor FROM sessions WHERE talker=?",
                                (talker,)).fetchone()
        return row["msg_cursor"] if row is not None else 0

    @_locked
    def get_img_cursor(self, talker: str) -> int:
        """会话当前 img_cursor（已分配的图片序号水位；0=无图片）。"""
        row = self.conn.execute("SELECT img_cursor FROM sessions WHERE talker=?",
                                (talker,)).fetchone()
        return row["img_cursor"] if row is not None else 0

    @_locked
    def advance_cursor(self, talker: str, seq: "int | None" = None,
                       img_cursor: "int | None" = None,
                       force: bool = False) -> tuple:
        """显式推进（或 force 回退）会话游标；返回 (msg_cursor, img_cursor)。

        正常链路**不需要**调它：transform_row/transform_batch 每插一行就把
        msg_cursor 推到该行 seq（图片时同步推 img_cursor），get_seq_cursor()
        读到的就是"该 talker 已转换到的最大 seq"。本方法只给三类场景用：

        - 全量 ETL 续跑/断点续传：把水位对齐到镜像侧已有历史；
        - 人工修复：整表重建后游标与实际不符；
        - 测试/对拍：造水位。

        语义（W9/R3 P2 收紧）：
        - **msg_cursor = 该会话 messages 的最大 seq 水位，不是 wx_msg_id**；
        - 硬校验：新 seq **不得低于 SELECT MAX(seq)**——force=True 也不行，
          这种情况一律"修复游标到已有 max"并 log.warning。旧实现允许
          force 回退到 MAX(seq) 以下，下一条新消息 seq 撞既有行 →
          UNIQUE(talker,seq) 被 INSERT OR IGNORE 吞掉 → 消息永久消失；
        - 非 force 时仍拒绝回退（新值 < 当前值 → 保持当前值）；
        - talker 无 sessions 行时按 identity 规则建行（与 transform 一致）；
        - 只改 sessions 两列，绝不改 messages 历史行。
        """
        srow = self._resolve_session_locked(talker, None)
        cur_msg = srow["msg_cursor"] or 0
        cur_img = srow["img_cursor"] or 0
        new_msg = cur_msg if seq is None else int(seq)
        new_img = cur_img if img_cursor is None else int(img_cursor)
        max_seq = self.conn.execute(
            "SELECT COALESCE(MAX(seq), 0) m FROM messages WHERE talker=?",
            (talker,)).fetchone()["m"] or 0
        if new_msg < max_seq:
            log.warning("advance_cursor: %s msg_cursor 不允许低于库内 MAX(seq)"
                        " %d（请求 %d，force=%s）→ 修复为 %d",
                        talker, max_seq, new_msg, force, max_seq)
            new_msg = max_seq
        if not force:
            if new_msg < cur_msg:
                log.warning("advance_cursor: %s msg_cursor 拒绝回退 %d → %d"
                            "（force=True 才允许，且不得低于 MAX(seq)=%d）",
                            talker, cur_msg, new_msg, max_seq)
                new_msg = cur_msg
            if new_img < cur_img:
                log.warning("advance_cursor: %s img_cursor 拒绝回退 %d → %d",
                            talker, cur_img, new_img)
                new_img = cur_img
        if new_msg != cur_msg or new_img != cur_img:
            self.conn.execute(
                "UPDATE sessions SET msg_cursor=?, img_cursor=? WHERE talker=?",
                (new_msg, new_img, talker))
            self.conn.commit()
        return new_msg, new_img

    # ---------------------------------------------------------------- 脏行修复
    @_locked
    def renormalize_senders(self, talker: "str | None" = None) -> dict:
        """修复历史脏行：群聊 sender_wxid==talker 的"凭空造人"快照。

        W9/R3 P1 证据：真机 2,270 行（placeholder 1,494 + system 776）把
        split_sender 的 talker 兜底值当发送者写进了快照，prompt 渲染成
        "示例群I <10000000002@chatroom> : [不支持的消息]"。

        历史行快照语义：**默认不回改**（改名不改历史）；本函数是显式修复
        入口，只在人工调用时跑（默认不跑）。修复内容：
          sender_wxid='' + sender_group_nick/sender_nickname/sender_remark=''
        （原值是从 talker 查出来的，本就无意义）。is_mine/seq/其他字段不动。

        参数：
          talker=None → 全部群聊（talker LIKE '%@chatroom'）；给定则只修该群。
        返回：{"scanned", "fixed"}。
        """
        conn = self.conn
        sql = ("SELECT id, talker FROM messages"
               " WHERE talker LIKE '%@chatroom' AND sender_wxid = talker")
        args: tuple = ()
        if talker:
            sql += " AND talker=?"
            args = (talker,)
        rows = conn.execute(sql, args).fetchall()
        fixed = 0
        for row in rows:
            conn.execute(
                "UPDATE messages SET sender_wxid='', sender_group_nick='',"
                " sender_nickname='', sender_remark='' WHERE id=?",
                (row["id"],))
            fixed += 1
        if fixed:
            conn.commit()
        log.info("renormalize_senders: 扫 %d 行，修复 %d 行（talker=%s）",
                 len(rows), fixed, talker or "ALL")
        return {"scanned": len(rows), "fixed": fixed}

    @_locked
    def stats(self) -> dict:
        """五张表行数统计。"""
        out = {}
        for t in ("users", "chatrooms", "chatroom_members", "sessions",
                  "messages"):
            out[t] = self.conn.execute(
                f"SELECT COUNT(*) c FROM {t}").fetchone()["c"]
        return out

    # ---------------------------------------------------------------- 关闭
    def close(self):
        """落盘关闭（幂等）。"""
        try:
            self.conn.commit()
            self.conn.close()
        except Exception:  # noqa: BLE001
            log.exception("close: 关闭失败")
