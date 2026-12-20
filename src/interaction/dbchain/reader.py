# -*- coding: utf-8 -*-
"""reader.py — AgentDB 读取器：决策层（proxy）的上下文接口。

契约（与旧 SessionReader 逐项对齐；2026-09-09 R5 端到端审查 P0 修复：
返回对象从裸 dict 改为 AgentMessage —— 属性访问与 dict 访问双兼容）：

- get_context(talker, n=200) -> list[AgentMessage]
- get_new_since(talker, last_seq) -> list[AgentMessage]
- known_sessions(limit=15) -> [(display_name, is_group)]  按最近消息倒序
- known_talkers(limit=0) -> list[talker]                   dbchain 内部用
- last_is_group(talker) -> bool
- get_display_name(talker) -> str
- resolve_talker(session) -> talker                        显示名/ talker 双认
- find_message_seq(session, sender, content) -> (talker, seq)  富化定位用
- update_content(talker, seq, content) -> int                    新签名
- update_content(session, sender, old_content, new_content) -> int  旧签名

**显示名 ↔ talker（P0，2026-09-09）**：LogUpdated.session 契约 = 显示名
（ingest._ingest_agentdb），而 AgentDB 主键是 talker；决策层（decider）拿到的
session 就是显示名。故 get_context / get_new_since / last_is_group /
get_display_name / update_content 全部先经 _resolve_talker 解析（精确 talker →
精确 name → name 撞车取最近活跃）。**不解析等于决策层看不见任何消息**（实测
get_context("示例群I") 曾返回 0 行）。

R5 缺陷对照（修复点）：
1. 决策层全部按属性访问（m.seq / m.sender / m.content / m.is_mine /
   m.content_type / m.mentions / m.media_path / m.ts_hint），旧返回 dict
   导致 AttributeError 或 getattr 静默取默认值 → AgentMessage 双兼容。
2. known_sessions 旧返回 list[talker]，决策层 render_known_sessions 按
   [(name, is_group)] 解包 → ValueError。改回旧契约，另开 known_talkers。
3. update_content 旧签名 (session, sender, old, new) 被 proxy._write_back
   调用 → TypeError。双签名兼容（旧签名按内容模糊匹配定位行）。
4. 读连接加 mode=ro（旧 docstring 说只读，实际可写）。
5. mentions 只标"是否 @我"（owner_nick 注入 / users.utype=1 推导）。
6. R1：link 的 content 统一为 `[链接] {title} {url}`（与 prompt_fmt.
   link_content 同一函数；store._build_content 只给 url，标题全丢）。
7. R3：空 sender / 群 id 当 sender 的标签由 prompt_fmt.format_sender_label
   统一兜底为 `系统` / `未知成员 <talker>`，绝不回退成会话名。

连接约定：
- 读：每次新开 mode=ro 连接（与 mirror 同一约定：不缓存连接，防外部重建
  后看不到新数据）。
- 写：仅 update_content 用独立 rw 连接 + 模块内 _WRITE_LOCK（见其注释）。
"""

import json
import logging
import os
import re
import sqlite3
import threading
from dataclasses import dataclass, field, fields
from typing import Optional
from urllib.parse import quote as _urlquote

log = logging.getLogger("interaction.dbchain.reader")

# kind → content_type / content 映射：与 store.py 保持单一事实（直接引用）
from .store import _kind_to_content_type, _build_content, _extract_mentions

# link 正文口径与 prompt_fmt 共用（R1：store._build_content 对 link 只给
# `[链接] {url}`，标题全丢；两侧必须同一函数，否则 content 与 prompt 漂移，
# update_content 旧签名的模糊匹配也会错位）。prompt_fmt 只依赖 time，无循环。
from .prompt_fmt import link_content

# update_content 旧签名的"按内容模糊匹配"复用旧链路的 fuzzy_eq
from ..msglog import message_log

# 写锁：与 agentdb._DB_LOCK / store._DB_LOCK 相同的 RLock 约定（进程内串行
# 化写），但本模块自持独立实例——agentdb.py 由 W1 并行改造，reader 不 import
# 其私有符号，避免耦合中间状态。跨进程/跨实例的互斥仍由 SQLite 写事务 +
# busy_timeout 保证（agentdb 用 journal_mode=DELETE，exFAT 无 WAL）。
_WRITE_LOCK = threading.RLock()

# 旧签名 update_content 的定位窗口（与 message_log.update_content 的"最近
# 20 行"不同：dbchain 富化写回的场景在媒体 pass，窗口放宽到 200 行）
_MATCH_WINDOW = 200


@dataclass
class AgentMessage:
    """AgentDB messages 行 → 决策层消息对象（Message 兼容 + dict 兼容）。

    双兼容原因：决策层（proxy/decider/policy/memory/media_enrich）全部按
    属性取字段，而 prompt_fmt 与既有脚本/测试按 row.get("x") / row["x"] 取。
    两种写法都必须可用，否则不是崩就是静默取默认值（R5 P0）。

    字段分两组：
    - Message / SessionReader 契约字段（与 src/shared/types.py 的 Message 对齐）：
      session / is_group / sender / is_mine / content / content_type /
      mentions / media_path / ts / ts_hint / seq / msg_uid
    - dbchain 扩展字段：
      id / talker / kind / text / extra / sender_wxid / sender_group_nick /
      sender_nickname / sender_remark / msg_svr_id / img_idx / thumb_path /
      full_path / fetch_status
    """

    # ---- Message / SessionReader 契约字段 ----
    sender: str = ""
    is_mine: bool = False
    content_type: str = "text"
    content: str = ""
    ts_hint: float = 0.0
    seq: int = 0
    mentions: list = field(default_factory=list)
    media_path: Optional[str] = None
    ts: float = 0.0
    msg_uid: str = ""
    session: str = ""
    is_group: bool = False

    # ---- dbchain 扩展字段 ----
    id: int = 0
    talker: str = ""
    kind: str = ""
    text: str = ""
    extra: dict = field(default_factory=dict)
    sender_wxid: str = ""
    sender_group_nick: str = ""
    sender_nickname: str = ""
    sender_remark: str = ""
    msg_svr_id: int = 0
    img_idx: int = 0
    thumb_path: str = ""
    full_path: str = ""
    fetch_status: str = ""

    # ------------------------------------------------------------ dict 兼容层
    def get(self, key: str, default=None):
        """dict.get 兼容（prompt_fmt / 旧脚本 / policy.is_at_me 都用它）。"""
        return getattr(self, key, default)

    def __getitem__(self, key: str):
        """row["seq"] 兼容；未知键抛 KeyError（与 dict 语义一致）。"""
        try:
            return getattr(self, key)
        except AttributeError:
            raise KeyError(key) from None

    def __contains__(self, key) -> bool:
        return isinstance(key, str) and hasattr(self, key)

    def keys(self) -> list:
        return [f.name for f in fields(self)]

    def items(self) -> list:
        return [(k, getattr(self, k)) for k in self.keys()]

    def __iter__(self):
        # dict(m) / list(m) 可用（keys() + __getitem__）
        return iter(self.keys())

    def __len__(self) -> int:
        return len(self.keys())

    def to_dict(self) -> dict:
        """纯 dict 视图（日志/JSON 序列化用；本体不是 dict 子类）。"""
        return {k: getattr(self, k) for k in self.keys()}

    @property
    def at_me(self) -> bool:
        """是否 @我（ContextBuilder.render_history 读此字段渲染 [@我]）。

        mentions 已按旧链路语义收敛为"只标是否 @我"，故此处直接由
        mentions / @所有人 推导。
        """
        return bool(self.mentions) or "@所有人" in (self.content or "")


class AgentDBReader:
    """AgentDB 读取器：proxy 通过本接口拿上下文，不碰微信库。

    db_path_provider: callable -> agent.db 路径（每次查询调用，支持动态路径）。
    owner_nick: 主人在群里的昵称（@我 判定用）。空串时自动从 AgentDB
        users 表 utype=1 的 nickname/remark 推，并叠加该群的 group_nick。
    """

    def __init__(self, db_path_provider, owner_nick: str = ""):
        self._db_path_provider = db_path_provider
        self._owner_nick = (owner_nick or "").strip()

    # ------------------------------------------------------------------ 连接
    def _connect(self) -> sqlite3.Connection:
        """新开一个**只读**连接（R5 P2：docstring 承诺只读，就必须真只读）。

        mode=ro：任何写入尝试直接报 "attempt to write a readonly database"，
        不会像旧实现那样在路径不存在时静默建出一个空库。
        """
        path = os.path.abspath(str(self._db_path_provider()))
        if not os.path.exists(path):
            raise sqlite3.OperationalError(f"AgentDB 不存在（只读连接不建库）: {path}")
        conn = sqlite3.connect(f"file:{_urlquote(path)}?mode=ro", uri=True,
                               timeout=5)
        conn.row_factory = sqlite3.Row
        return conn

    def _connect_rw(self) -> sqlite3.Connection:
        """写连接（仅 update_content 用）。调用方必须持有 _WRITE_LOCK。"""
        path = os.path.abspath(str(self._db_path_provider()))
        conn = sqlite3.connect(path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000")
        return conn

    # ------------------------------------------------------------------ 行转换
    def _owner_aliases(self, conn: sqlite3.Connection, talker: str) -> list:
        """@我 判定用的主人别名列表。

        优先级：显式 owner_nick（runtime.json 的 owner_nick）
        > users 表 utype=1 的 nickname/remark
        > 该群 chatroom_members.group_nick。

        不缓存：每次查询只多 1~2 次主键点查（一次调用算一次，不是每行一次），
        换 group_nick / 改名后立刻生效，避免实例级缓存变陈旧。
        """
        if self._owner_nick:
            return [self._owner_nick]

        aliases, owner_wxid = [], ""
        try:
            row = conn.execute(
                "SELECT wxid, nickname, remark FROM users"
                " WHERE utype=1 AND wxid NOT LIKE '%@%'"
                " ORDER BY is_self DESC LIMIT 1").fetchone()
        except sqlite3.Error:
            row = None
        if row:
            owner_wxid = row["wxid"] or ""
            for v in (row["nickname"], row["remark"]):
                v = (v or "").strip()
                if v and v not in aliases:
                    aliases.append(v)
        if owner_wxid and talker.endswith("@chatroom"):
            try:
                r2 = conn.execute(
                    "SELECT group_nick FROM chatroom_members"
                    " WHERE talker=? AND wxid=?", (talker, owner_wxid)).fetchone()
            except sqlite3.Error:
                r2 = None
            nick = (r2["group_nick"] if r2 else "") or ""
            nick = nick.strip()
            if nick and nick not in aliases:
                aliases.append(nick)
        return aliases

    @staticmethod
    def _session_is_group(conn: sqlite3.Connection, talker: str) -> bool:
        row = conn.execute(
            "SELECT kind FROM sessions WHERE talker=?", (talker,)).fetchone()
        return bool(row) and row["kind"] == "chatroom"

    @staticmethod
    def _parse_extra(row: sqlite3.Row) -> dict:
        """extra_json → dict（坏数据降级空 dict，不让一行脏数据炸整窗）。"""
        try:
            extra = json.loads(row["extra_json"] or "{}")
        except (ValueError, TypeError):
            extra = {}
        return extra if isinstance(extra, dict) else {}

    @staticmethod
    def _sender_of(row: sqlite3.Row) -> str:
        """行 → 发送者显示名（与旧链路/前端一致：群昵称>备注>昵称>wxid）。

        AgentDB messages 表没有 sender 列（只有四元组），显示名必须现算；
        update_content 旧签名的模糊匹配也要用同一个算法。
        """
        if row["is_mine"]:
            return "我"
        return (row["sender_group_nick"] or row["sender_remark"]
                or row["sender_nickname"] or row["sender_wxid"] or "")

    @staticmethod
    def _content_of(row: sqlite3.Row) -> str:
        """行 → content（旧链路落库格式，store._build_content 单一事实）。

        link 例外：统一为 `[链接] {title} {url}`（与 prompt_fmt.link_content
        同一函数）。store._build_content 只给 url，会丢标题（R1 实测 2,411 条）。
        """
        kind = row["kind"] or ""
        text = row["text"] or ""
        extra = AgentDBReader._parse_extra(row)
        if kind == "link":
            return link_content(text, extra)
        return _build_content(kind, text, extra)

    def _row_to_message(self, row: sqlite3.Row, is_group: bool = False,
                        owner_aliases=()) -> AgentMessage:
        """AgentDB messages 行 → AgentMessage。

        content 用 store._build_content（与旧链路落库格式逐字一致；link 见
        _content_of）；mentions 只标"是否 @我"（旧链路语义：不记全部提及人）。
        """
        kind = row["kind"] or ""
        text = row["text"] or ""
        extra = self._parse_extra(row)

        content_type = _kind_to_content_type(kind)
        content = self._content_of(row)

        # sender 显示名：群昵称 > 备注 > 昵称 > wxid（"我"优先）
        sender_wxid = row["sender_wxid"] or ""
        group_nick = row["sender_group_nick"] or ""
        nickname = row["sender_nickname"] or ""
        remark = row["sender_remark"] or ""
        sender = self._sender_of(row)

        # mentions：只标"是否 @我"（@别人不记）
        mentions = []
        if content and "@" in content and owner_aliases:
            for alias in owner_aliases:
                if _extract_mentions(content, alias):
                    mentions = [alias]
                    break

        ts_ms = row["ts"] or 0
        ts_hint = ts_ms / 1000.0 if ts_ms else 0.0
        media_path = row["full_path"] or row["thumb_path"] or None

        return AgentMessage(
            # ---- Message / SessionReader 契约字段 ----
            sender=sender,
            is_mine=bool(row["is_mine"]),
            content_type=content_type,
            content=content,
            ts_hint=ts_hint,
            seq=row["seq"] or 0,
            mentions=mentions,
            media_path=media_path,
            ts=ts_hint,
            msg_uid="",
            session=row["talker"] or "",
            is_group=bool(is_group),
            # ---- dbchain 扩展字段 ----
            id=row["id"],
            talker=row["talker"] or "",
            kind=kind,
            text=text,
            extra=extra,
            sender_wxid=sender_wxid,
            sender_group_nick=group_nick,
            sender_nickname=nickname,
            sender_remark=remark,
            msg_svr_id=row["msg_svr_id"] or 0,
            img_idx=row["img_idx"] or 0,
            thumb_path=row["thumb_path"] or "",
            full_path=row["full_path"] or "",
            fetch_status=(row["fetch_status"] if "fetch_status" in row.keys()
                          else "") or "",
        )

    def _fetch_rows(self, talker: str, where: str, params: tuple) -> list:
        """通用查询：按条件取 messages 行并转为 AgentMessage（seq 升序）。

        talker 允许传显示名（决策层按 LogUpdated.session=显示名 调用）。
        """
        conn = self._connect()
        try:
            talker = self._resolve_talker(conn, talker)
            if not talker:
                return []
            is_group = self._session_is_group(conn, talker)
            aliases = self._owner_aliases(conn, talker)
            rows = conn.execute(
                "SELECT * FROM messages WHERE talker=? " + where +
                " ORDER BY seq ASC", (talker,) + tuple(params)).fetchall()
            return [self._row_to_message(r, is_group=is_group,
                                         owner_aliases=aliases) for r in rows]
        finally:
            conn.close()

    # ------------------------------------------------------------------ 决策层接口
    def get_context(self, talker: str, n: int = 200) -> list:
        """按量拉取历史：返回尾部 n 条，seq 升序（最新在尾）。

        与旧 SessionReader.get_context 逐字对齐（message_log.get_context
        同为 "ORDER BY seq DESC LIMIT n" 后 reverse）。

        talker 允许传**显示名**（决策层 LogUpdated.session 契约 = 显示名，
        见 ingest._ingest_agentdb）；显示名撞车时取最近活跃的那个。
        """
        conn = self._connect()
        try:
            talker = self._resolve_talker(conn, talker)
            if not talker:
                log.warning("get_context: 会话未找到: %r", talker)
                return []
            is_group = self._session_is_group(conn, talker)
            aliases = self._owner_aliases(conn, talker)
            rows = conn.execute(
                "SELECT * FROM messages WHERE talker=?"
                " ORDER BY seq DESC LIMIT ?", (talker, int(n))).fetchall()
            return [self._row_to_message(r, is_group=is_group,
                                         owner_aliases=aliases)
                    for r in reversed(rows)]
        finally:
            conn.close()

    def get_new_since(self, talker: str, last_seq: int) -> list:
        """水位差分：返回 seq > last_seq 的新消息，seq 升序。

        与旧 SessionReader.get_new_since 对齐。
        """
        return self._fetch_rows(talker, "AND seq>?", (last_seq,))

    def latest_seq(self, talker: str) -> int:
        """该会话当前最大 seq（启动播种水位用）；无会话/无消息返回 0。

        允许传显示名（同 _fetch_rows）。
        """
        conn = self._connect()
        try:
            t = self._resolve_talker(conn, talker)
            if not t:
                return 0
            row = conn.execute(
                "SELECT MAX(seq) AS s FROM messages WHERE talker=?",
                (t,)).fetchone()
            return int(row["s"] or 0) if row is not None else 0
        except sqlite3.Error:
            log.exception("latest_seq 查询失败 talker=%s", talker)
            return 0
        finally:
            conn.close()

    def known_sessions(self, limit: int = 15) -> list:
        """已知会话名单（决策层 prompt 用）：[(display_name, is_group)]。

        与旧 SessionReader.known_sessions 逐字对齐：JOIN messages 按最近
        消息倒序、LIMIT 15。旧 dbchain 实现返回 list[talker]，决策层
        render_known_sessions 按 (name, is_group) 解包 → ValueError（R5 P0）。
        dbchain 内部需要 talker 列表时用 known_talkers()。
        """
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT s.name AS name, s.kind AS kind,"
                " MAX(m.ts) AS last_ts"
                " FROM sessions s JOIN messages m ON m.talker = s.talker"
                " GROUP BY s.talker ORDER BY last_ts DESC LIMIT ?",
                (int(limit),)).fetchall()
            return [(r["name"] or r["kind"] or "", r["kind"] == "chatroom")
                    for r in rows]
        except sqlite3.Error:
            log.exception("known_sessions 查询失败（降级空名单）")
            return []
        finally:
            conn.close()

    def known_talkers(self, limit: int = 0) -> list:
        """已知 talker 列表（dbchain 内部用）。limit=0 全量。

        按最近消息倒序（与 known_sessions 同一排序口径）。
        """
        conn = self._connect()
        try:
            sql = ("SELECT s.talker AS talker, MAX(m.ts) AS last_ts"
                   " FROM sessions s JOIN messages m ON m.talker = s.talker"
                   " GROUP BY s.talker ORDER BY last_ts DESC")
            params: tuple = ()
            if limit and int(limit) > 0:
                sql += " LIMIT ?"
                params = (int(limit),)
            rows = conn.execute(sql, params).fetchall()
            return [r["talker"] for r in rows]
        except sqlite3.Error:
            log.exception("known_talkers 查询失败（降级空列表）")
            return []
        finally:
            conn.close()

    def last_is_group(self, talker: str) -> bool:
        """该会话是否群聊（sessions.kind == 'chatroom'）。

        注：旧 SessionReader 对未知会话返回 None（决策层兜底为群）；dbchain
        下会话行必存在，这里保留 bool 返回（未知=False）。talker 允许传显示名。
        """
        conn = self._connect()
        try:
            talker = self._resolve_talker(conn, talker)
            return bool(talker) and self._session_is_group(conn, talker)
        finally:
            conn.close()

    def session_kind(self, talker: str) -> str:
        """sessions.kind（chatroom/private/official/system）；未知返回 ""。

        决策层用：公众号（official）整轮跳过——订阅号推送不是对话，
        私聊必回规则不能抓它（2026-10-20 潇湘晨报事故）。
        """
        conn = self._connect()
        try:
            talker = self._resolve_talker(conn, talker)
            if not talker:
                return ""
            row = conn.execute(
                "SELECT kind FROM sessions WHERE talker=?",
                (talker,)).fetchone()
            return (row["kind"] if row else "") or ""
        finally:
            conn.close()

    def resolve_talker(self, session: str) -> str:
        """显示名或 talker → talker（找不到返回空串）。

        决策层用：LogUpdated.session = 显示名，而 AgentDB 主键是 talker，
        prompt 的 U1【会话信息】要显示 talker（同名会话/同名人物靠它区分）。
        """
        conn = self._connect()
        try:
            return self._resolve_talker(conn, session)
        finally:
            conn.close()

    def resolve_wxid(self, name: str) -> str:
        """显示名 → wxid（users 表 nickname/remark/alias 命中；找不到或
        **命中多个**返回空串）。

        记忆落盘键统一用 wxid（P3）时用；撞名（如 7 个人都叫"主人"）时
        宁可不解析，也不要把记忆写错人。
        """
        n = (name or "").strip()
        if not n:
            return ""
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT wxid FROM users WHERE wxid=?", (n,)).fetchone()
            if row:
                return row["wxid"] or ""
            rows = conn.execute(
                "SELECT wxid FROM users WHERE nickname=? OR remark=?"
                " OR alias=? LIMIT 5", (n, n, n)).fetchall()
            if len(rows) == 1:
                return rows[0]["wxid"] or ""
            if len(rows) > 1:
                log.debug("resolve_wxid: %r 命中 %d 个用户，拒绝解析", n,
                          len(rows))
            return ""
        except sqlite3.Error:
            log.exception("resolve_wxid 查询失败: %r", n)
            return ""
        finally:
            conn.close()

    def get_display_name(self, talker: str) -> str:
        """会话当前显示名（sessions.name），改名跟随。talker 允许传显示名。"""
        conn = self._connect()
        try:
            talker = self._resolve_talker(conn, talker)
            if not talker:
                return ""
            row = conn.execute(
                "SELECT name FROM sessions WHERE talker=?",
                (talker,)).fetchone()
            return row["name"] if row else ""
        finally:
            conn.close()

    def find_message_seq(self, session: str, sender: str,
                         content: str) -> tuple:
        """按 (sender, 内容) 模糊定位一行 → (talker, seq)；找不到 (\"\", 0)。

        proxy._write_back（媒体富化写回）用：拿到精确 (talker, seq) 才能走
        update_content 的**新签名**（精确回写 extra.enrich），不必依赖旧签名的
        模糊匹配。匹配语义与 _write_enrich_by_match 完全一致（message_log.
        fuzzy_eq + 归一化子串兜底，窗口 _MATCH_WINDOW 行）。
        """
        conn = self._connect()
        try:
            talker = self._resolve_talker(conn, session)
            if not talker:
                return "", 0
            rows = conn.execute(
                "SELECT seq, sender_wxid, sender_group_nick, sender_nickname,"
                " sender_remark, is_mine, kind, text, extra_json"
                " FROM messages WHERE talker=? ORDER BY seq DESC LIMIT ?",
                (talker, _MATCH_WINDOW)).fetchall()
            for r in rows:
                if message_log.fuzzy_eq(sender, content,
                                        self._sender_of(r),
                                        self._content_of(r)):
                    return talker, int(r["seq"] or 0)
            want = message_log.normalize(content or "")
            if want:
                for r in rows:
                    if want in message_log.normalize(self._content_of(r)):
                        return talker, int(r["seq"] or 0)
            return talker, 0
        finally:
            conn.close()

    # ------------------------------------------------------------------ 写回
    def update_content(self, talker: str, seq_or_sender, content,
                       new_content: Optional[str] = None) -> int:
        """回写 messages.extra_json.enrich（proxy 富化用）。返回更新行数。

        双签名（R5 P0：proxy._write_back 用旧签名，旧实现只认新签名 → TypeError）：

        - 新：update_content(talker, seq, content)
        - 旧：update_content(session, sender, old_content, new_content)
              → 按 sender + 内容模糊匹配定位最近 _MATCH_WINDOW 行
                （message_log.fuzzy_eq，与旧链路同一匹配语义）

        只写 extra_json.enrich，不改 text（原文不可变）；prompt_fmt._format_content
        优先读 extra.enrich，故富化结果能进 prompt。
        """
        if new_content is None:
            return self._write_enrich(talker, int(seq_or_sender or 0), content)
        return self._write_enrich_by_match(talker, str(seq_or_sender),
                                           content, new_content)

    def _write_enrich(self, talker: str, seq: int, content: str) -> int:
        """按 (talker, seq) 精确回写 extra_json.enrich。

        talker 允许传显示名（决策层习惯）；解析不到行返回 0。
        """
        with _WRITE_LOCK:
            conn = self._connect_rw()
            try:
                talker = self._resolve_talker(conn, talker)
                if not talker:
                    log.warning("update_content: 会话未找到: %r", talker)
                    return 0
                row = conn.execute(
                    "SELECT extra_json FROM messages WHERE talker=? AND seq=?",
                    (talker, seq)).fetchone()
                if row is None:
                    return 0
                try:
                    extra = json.loads(row["extra_json"] or "{}")
                except (ValueError, TypeError):
                    extra = {}
                if not isinstance(extra, dict):
                    extra = {}
                extra["enrich"] = content
                cur = conn.execute(
                    "UPDATE messages SET extra_json=? WHERE talker=? AND seq=?",
                    (json.dumps(extra, ensure_ascii=False), talker, seq))
                conn.commit()
                return cur.rowcount
            finally:
                conn.close()

    def _write_enrich_by_match(self, session: str, sender: str,
                               old_content: str, new_content: str) -> int:
        """旧签名：按 sender + 内容模糊匹配最近 _MATCH_WINDOW 行后回写 enrich。

        定位复用 find_message_seq（与读路径同一算法），命中后走新签名精确回写。
        """
        talker, seq = self.find_message_seq(session, sender, old_content)
        if not talker:
            log.warning("update_content: 会话 %r 未找到（旧签名）", session)
            return 0
        if not seq:
            log.info("update_content: 未匹配到行（旧签名 sender=%r）", sender)
            return 0
        return self._write_enrich(talker, seq, new_content)

    @staticmethod
    def _resolve_talker(conn: sqlite3.Connection, session: str) -> str:
        """session（talker 或显示名）→ talker。找不到返回空串。"""
        if not session:
            return ""
        row = conn.execute(
            "SELECT talker FROM sessions WHERE talker=?", (session,)).fetchone()
        if row:
            return row["talker"]
        row = conn.execute(
            "SELECT talker FROM sessions WHERE name=?", (session,)).fetchone()
        if row:
            return row["talker"]
        # 名称撞车（多会话同名）时取最近活跃的那个
        row = conn.execute(
            "SELECT s.talker AS talker FROM sessions s"
            " JOIN messages m ON m.talker = s.talker"
            " WHERE s.name=? GROUP BY s.talker"
            " ORDER BY MAX(m.ts) DESC LIMIT 1", (session,)).fetchone()
        return row["talker"] if row else ""
