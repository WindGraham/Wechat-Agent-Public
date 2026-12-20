# -*- coding: utf-8 -*-
"""test_dbchain_w6.py — AgentDBReader 契约回归 + 决策层端到端（W6）。

针对 R5 端到端审查的 P0 缺陷（AgentDBReader 返回 dict，决策层全按属性访问）：

1. 契约：AgentMessage 属性访问 + dict 访问双兼容（m.seq / m["seq"] / .get）。
2. 契约：mentions 只标"是否 @我"；owner_nick 可注入，默认从 users utype=1 推。
3. 契约：known_sessions() 回 [(name, is_group)]（决策层解包不炸），
   known_talkers() 供 dbchain 内部用。
4. 契约：update_content 双签名（新 (talker, seq, content) /
   旧 (session, sender, old, new)），富化进 extra_json.enrich 且出现在
   format_history 输出里。
5. 只读：reader 查询连接 mode=ro，写不进去。
6. 端到端：AgentDBReader → ContextBuilder().build()（只构造 prompt，不调 LLM）。
7. prompt_fmt：引用兜底（ref 在打印窗口外 → ↪引用「…」）、附件段窗口一致、
   空路径文案、跨天 MM-DD。
8. 决策层证据闭包：media_enrich._extract_url/_image_abs、MemoryInjector.
   _senders_of、Policy.is_at_me 在 AgentMessage 上不再恒空。

全部用 tmp_path 造库，不碰生产 DB。
"""

import json
import os
import sqlite3
import sys
import time

import pytest

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from src.interaction.dbchain.reader import AgentDBReader, AgentMessage
from src.interaction.dbchain.prompt_fmt import (
    format_attachments,
    format_history,
    format_history_and_attachments,
    format_sender_label,
    window_rows,
)

# ------------------------------------------------------------------ schema
_SCHEMA_SQL = """
CREATE TABLE users (
  wxid        TEXT PRIMARY KEY,
  nickname    TEXT NOT NULL DEFAULT '',
  remark      TEXT NOT NULL DEFAULT '',
  alias       TEXT NOT NULL DEFAULT '',
  utype       INTEGER NOT NULL DEFAULT -1,
  is_self     INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE chatrooms (
  talker      TEXT PRIMARY KEY,
  name        TEXT NOT NULL DEFAULT ''
);
CREATE TABLE chatroom_members (
  talker      TEXT NOT NULL,
  wxid        TEXT NOT NULL,
  group_nick  TEXT NOT NULL DEFAULT '',
  inviter     TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (talker, wxid)
);
CREATE TABLE sessions (
  talker      TEXT PRIMARY KEY,
  kind        TEXT NOT NULL,
  name        TEXT NOT NULL,
  msg_cursor  INTEGER NOT NULL DEFAULT 0,
  img_cursor  INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE messages (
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
);
CREATE INDEX idx_msg_talker_seq ON messages(talker, seq);
"""

GROUP_TALKER = "1000@chatroom"
GROUP_NAME = "测试群"
PRIVATE_TALKER = "wxid_pf"
PRIVATE_NAME = "主人"
OWNER_WXID = "wxid_owner"
OWNER_NICK = "陈曦"
FRIEND_WXID = "wxid_pf"

# 2026-09-09 10:00 本地时间（ms epoch）
_TS_BASE = int(time.mktime(time.strptime("2026-09-09 10:00", "%Y-%m-%d %H:%M"))) * 1000

THUMB_REL = f"agentdb/thumbs/{GROUP_TALKER}/7_th_abc.jpg"


# ------------------------------------------------------------------ 造数
def _insert_msg(conn, talker, m):
    conn.execute(
        "INSERT INTO messages (talker, seq, wx_msg_id, msg_svr_id, ts,"
        " sender_wxid, sender_group_nick, sender_nickname, sender_remark,"
        " is_mine, kind, text, extra_json, img_idx, thumb_path, full_path,"
        " fetch_status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (talker, m["seq"], m.get("wx_msg_id", 900000 + m["seq"]),
         m.get("msg_svr_id", 700000 + m["seq"]), m["ts"],
         m.get("sender_wxid", FRIEND_WXID), m.get("gnick", "主人"),
         m.get("nick", "主人"), m.get("remark", ""), m.get("is_mine", 0),
         m.get("kind", "text"), m.get("text", ""),
         json.dumps(m.get("extra", {}), ensure_ascii=False),
         m.get("img_idx", 0), m.get("thumb", ""), m.get("full", ""),
         m.get("fetch", "")))


def _group_msgs():
    """群消息 40 条：前段语义消息 + 中段闲聊 + 尾部两图与两条引用。"""
    msgs = []
    # 1：被引用的老消息（会在小窗口里落到窗口外）
    msgs.append({"seq": 1, "ts": _TS_BASE, "text": "猫猫总结一下那篇文章",
                 "msg_svr_id": 700001})
    # 2：@我
    msgs.append({"seq": 2, "ts": _TS_BASE + 1000, "text": "@陈曦 帮我看下这篇",
                 "msg_svr_id": 700002})
    # 3：@别人（不是 @我）
    msgs.append({"seq": 3, "ts": _TS_BASE + 2000, "text": "@主人 你也来",
                 "msg_svr_id": 700003})
    # 4：我的引用（ref 在窗口内）
    msgs.append({"seq": 4, "ts": _TS_BASE + 3000, "is_mine": 1, "kind": "quote",
                 "text": "好，我看", "sender_wxid": OWNER_WXID,
                 "msg_svr_id": 700004,
                 "extra": {"ref_svrid": 700001, "ref_name": "主人",
                           "ref_content": "猫猫总结一下那篇文章"}})
    # 5：链接（media_enrich._extract_url 用）
    msgs.append({"seq": 5, "ts": _TS_BASE + 4000, "kind": "link",
                 "text": "睡眠障碍科普", "msg_svr_id": 700005,
                 "extra": {"url": "https://example.com/sleep",
                           "des": "一篇关于睡眠的文章"}})
    # 6..29：闲聊（把图片推出小窗口）
    for i in range(6, 30):
        msgs.append({"seq": i, "ts": _TS_BASE + i * 1000, "text": f"闲聊 {i}"})
    # 30：图（有缩略图）
    msgs.append({"seq": 30, "ts": _TS_BASE + 30000, "kind": "image",
                 "text": "", "img_idx": 7, "thumb": THUMB_REL,
                 "msg_svr_id": 700030,
                 "extra": {"md5": "abc123", "w": 800, "h": 600}})
    msgs.append({"seq": 31, "ts": _TS_BASE + 31000, "text": "这张图不错"})
    # 32：图（缩略图与原图都失效）
    msgs.append({"seq": 32, "ts": _TS_BASE + 32000, "kind": "image",
                 "text": "", "img_idx": 8, "thumb": "", "full": "",
                 "msg_svr_id": 700032, "extra": {"md5": "def456"}})
    msgs.append({"seq": 33, "ts": _TS_BASE + 33000, "text": "没图了"})
    # 34：引用窗口外的老消息，extra 无 ref_content → 用被引行正文兜底
    msgs.append({"seq": 34, "ts": _TS_BASE + 34000, "kind": "quote",
                 "text": "旧的那篇呢", "msg_svr_id": 700034,
                 "extra": {"ref_svrid": 700001, "ref_name": "主人"}})
    # 35：引用一个全窗口都物化不到的消息，靠 extra.ref_content 兜底
    msgs.append({"seq": 35, "ts": _TS_BASE + 35000, "kind": "quote",
                 "text": "这个引用找不到", "msg_svr_id": 700035,
                 "extra": {"ref_msg_id": 999999, "ref_name": "某人",
                           "ref_content": "被引用的老消息内容"}})
    for i in range(36, 41):
        msgs.append({"seq": i, "ts": _TS_BASE + i * 1000, "text": f"收尾 {i}"})
    return msgs


def _make_db(path, *, extra_sessions=0):
    """建 agent.db：群 + 私聊（+ 若干排序用会话）。返回 path。"""
    conn = sqlite3.connect(path)
    conn.executescript(_SCHEMA_SQL)
    conn.execute("INSERT INTO users (wxid, nickname, remark, alias, utype,"
                 " is_self) VALUES (?,?,?,?,?,?)",
                 (OWNER_WXID, OWNER_NICK, "", "", 1, 1))
    conn.execute("INSERT INTO users (wxid, nickname, remark, alias, utype,"
                 " is_self) VALUES (?,?,?,?,?,?)",
                 (FRIEND_WXID, "主人", "", "", -1, 0))
    conn.execute("INSERT INTO chatrooms (talker, name) VALUES (?,?)",
                 (GROUP_TALKER, GROUP_NAME))
    conn.execute("INSERT INTO chatroom_members (talker, wxid, group_nick,"
                 " inviter) VALUES (?,?,?,?)", (GROUP_TALKER, OWNER_WXID, "", ""))
    conn.execute("INSERT INTO chatroom_members (talker, wxid, group_nick,"
                 " inviter) VALUES (?,?,?,?)", (GROUP_TALKER, FRIEND_WXID, "主人", ""))

    conn.execute("INSERT INTO sessions (talker, kind, name, msg_cursor,"
                 " img_cursor) VALUES (?,?,?,?,?)",
                 (GROUP_TALKER, "chatroom", GROUP_NAME, 700040, 8))
    for m in _group_msgs():
        _insert_msg(conn, GROUP_TALKER, m)

    conn.execute("INSERT INTO sessions (talker, kind, name, msg_cursor,"
                 " img_cursor) VALUES (?,?,?,?,?)",
                 (PRIVATE_TALKER, "private", PRIVATE_NAME, 800002, 0))
    # 私聊跨天两条：测 _format_ts 的 MM-DD
    day1 = int(time.mktime(time.strptime("2026-09-08 23:50",
                                         "%Y-%m-%d %H:%M"))) * 1000
    _insert_msg(conn, PRIVATE_TALKER, {
        "seq": 1, "ts": day1, "text": "在吗？", "sender_wxid": FRIEND_WXID,
        "gnick": "", "nick": "主人"})
    _insert_msg(conn, PRIVATE_TALKER, {
        "seq": 2, "ts": day1 + 30 * 60 * 1000, "text": "在的，怎么啦",
        "sender_wxid": OWNER_WXID, "gnick": "", "nick": OWNER_NICK,
        "is_mine": 1})

    # 排序/limit 用：20 个会话，消息时间递增（i 越大越新）
    for i in range(extra_sessions):
        talker = f"200{i}@chatroom"
        name = f"排名{i}"
        conn.execute("INSERT INTO sessions (talker, kind, name, msg_cursor,"
                     " img_cursor) VALUES (?,?,?,?,?)",
                     (talker, "chatroom", name, 1, 0))
        _insert_msg(conn, talker, {
            "seq": 1, "ts": _TS_BASE + (1000 + i) * 60000,
            "text": f"{name} 的第一条", "sender_wxid": f"wxid_{i}",
            "gnick": f"成员{i}", "nick": f"成员{i}"})
    conn.commit()
    conn.close()
    return path


@pytest.fixture()
def db_path(tmp_path):
    return _make_db(str(tmp_path / "agent.db"))


@pytest.fixture()
def reader(db_path):
    return AgentDBReader(lambda: db_path)


def _ro(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


# ================================================================== 1 契约
class TestAgentMessageContract:
    """属性访问 + dict 访问双兼容（R5 P0 根因）。"""

    def test_attribute_access(self, reader):
        rows = reader.get_context(GROUP_TALKER, n=200)
        assert len(rows) == 40
        m = rows[1]                       # seq=2 @我
        assert m.seq == 2
        assert m.sender == "主人"
        assert m.content == "@陈曦 帮我看下这篇"
        assert m.is_mine is False
        assert m.content_type == "text"
        assert m.mentions == [OWNER_NICK]
        assert m.media_path is None
        assert isinstance(m.ts_hint, float) and m.ts_hint > 0
        assert m.kind == "text" and m.text == m.content
        assert m.sender_wxid == FRIEND_WXID
        assert m.id > 0 and m.msg_svr_id == 700002
        # Message 兼容字段
        assert m.session == GROUP_TALKER and m.is_group is True
        assert m.ts == m.ts_hint and m.msg_uid == ""
        # at_me 派生属性（ContextBuilder.render_history 读它）
        assert m.at_me is True
        assert rows[2].at_me is False      # @主人 不是 @我

    def test_dict_access(self, reader):
        m = reader.get_context(GROUP_TALKER, n=200)[0]
        assert m["seq"] == 1
        assert m["sender"] == "主人"
        assert m["content"] == "猫猫总结一下那篇文章"
        assert m["is_mine"] is False
        assert m.get("content_type") == "text"
        assert m.get("mentions") == []
        assert m.get("不存在的键", "默认") == "默认"
        assert "seq" in m and "kind" in m and "不存在的键" not in m
        assert dict(m)["seq"] == 1
        assert m.to_dict()["seq"] == 1 and m.to_dict()["sender"] == "主人"
        assert sorted(m.keys()) == sorted([f for f in m.keys()])
        with pytest.raises(KeyError):
            m["不存在的键"]

    def test_new_since_and_types(self, reader):
        rows = reader.get_new_since(GROUP_TALKER, 33)
        assert [m.seq for m in rows] == [34, 35, 36, 37, 38, 39, 40]
        assert max(m.seq for m in rows) == 40     # decider.py:145 的写法
        img = reader.get_context(GROUP_TALKER, n=200)[29]   # seq=30
        assert img.kind == "image" and img.content_type == "image"
        assert img.img_idx == 7 and img.thumb_path == THUMB_REL
        assert img.media_path == THUMB_REL
        assert img.content == "[图片]"
        link = reader.get_context(GROUP_TALKER, n=200)[4]    # seq=5
        assert link.content_type == "link"
        # R1：link 正文统一为 [链接] {title} {url}
        assert link.content == "[链接] 睡眠障碍科普 https://example.com/sleep"
        assert link.extra["url"] == "https://example.com/sleep"

    def test_mentions_only_at_me(self, db_path, reader):
        """mentions 只标是否 @我；显式 owner_nick 覆盖自动推导。"""
        rows = reader.get_context(GROUP_TALKER, n=200)
        assert rows[1].mentions == ["陈曦"]        # @陈曦
        assert rows[2].mentions == []              # @主人（别人）
        # 显式注入
        r2 = AgentDBReader(lambda: db_path, owner_nick="群里的主人名")
        rows2 = r2.get_context(GROUP_TALKER, n=200)
        assert rows2[1].mentions == []
        assert all(not m.mentions for m in rows2)
        # 群里 group_nick 命中
        conn = _ro(db_path)
        conn.execute("UPDATE chatroom_members SET group_nick='陈曦猫猫'"
                     " WHERE talker=? AND wxid=?", (GROUP_TALKER, OWNER_WXID))
        conn.commit()
        conn.close()
        r3 = AgentDBReader(lambda: db_path)
        _insert = sqlite3.connect(db_path)
        _insert.execute(
            "INSERT INTO messages (talker, seq, wx_msg_id, msg_svr_id, ts,"
            " sender_wxid, sender_group_nick, sender_nickname, sender_remark,"
            " is_mine, kind, text, extra_json, img_idx, thumb_path, full_path,"
            " fetch_status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (GROUP_TALKER, 41, 900041, 700041, _TS_BASE + 41000, FRIEND_WXID,
             "主人", "主人", "", 0, "text", "@陈曦猫猫 看这个", "{}", 0, "",
             "", ""))
        _insert.commit()
        _insert.close()
        m = r3.get_new_since(GROUP_TALKER, 40)[0]
        assert m.mentions, "group_nick 别名应命中 @我"

    def test_read_connection_is_readonly(self, reader):
        """R5 P2：查询连接必须 mode=ro（旧实现可写）。"""
        conn = reader._connect()
        try:
            with pytest.raises(sqlite3.OperationalError):
                conn.execute("UPDATE messages SET text='x' WHERE seq=1")
                conn.commit()
        finally:
            conn.close()

    def test_agentmessage_is_mutable(self, reader):
        """decision/proxy/media.py 会写回 m.content。"""
        m = reader.get_context(GROUP_TALKER, n=1)[0]
        m.content = "改过了"
        assert m["content"] == "改过了"


# ================================================================== 2 会话名单
class TestKnownSessionsContract:
    def test_returns_name_is_group_pairs(self, db_path):
        reader = AgentDBReader(lambda: db_path)
        pairs = reader.known_sessions()
        assert isinstance(pairs, list)
        names = [n for n, _ in pairs]
        assert GROUP_NAME in names and PRIVATE_NAME in names
        assert all(isinstance(g, bool) for _, g in pairs)
        assert dict(pairs)[GROUP_NAME] is True
        assert dict(pairs)[PRIVATE_NAME] is False

    def test_order_and_limit(self, tmp_path):
        path = _make_db(str(tmp_path / "many.db"), extra_sessions=20)
        reader = AgentDBReader(lambda: path)
        pairs = reader.known_sessions()
        assert len(pairs) == 15                       # 与 session_reader 一致
        assert pairs[0][0] == "排名19"                # 最近活跃在最前
        assert pairs[1][0] == "排名18"
        pairs5 = reader.known_sessions(limit=5)
        assert [n for n, _ in pairs5] == ["排名19", "排名18", "排名17",
                                          "排名16", "排名15"]
        talkers = reader.known_talkers()
        assert len(talkers) == 22
        assert talkers[0] == "20019@chatroom"
        assert reader.known_talkers(limit=3) == [
            "20019@chatroom", "20018@chatroom", "20017@chatroom"]
        assert GROUP_TALKER in talkers and PRIVATE_TALKER in talkers

    def test_last_is_group_and_display_name(self, reader):
        assert reader.last_is_group(GROUP_TALKER) is True
        assert reader.last_is_group(PRIVATE_TALKER) is False
        assert reader.get_display_name(GROUP_TALKER) == GROUP_NAME
        assert reader.get_display_name(PRIVATE_TALKER) == PRIVATE_NAME
        assert reader.get_display_name("nope") == ""


# ================================================================== 3 写回
class TestUpdateContentContract:
    def test_new_signature(self, db_path, reader):
        assert reader.update_content(GROUP_TALKER, 5, "正文：睡眠障碍科普……") == 1
        conn = _ro(db_path)
        row = conn.execute("SELECT text, extra_json FROM messages WHERE"
                           " talker=? AND seq=5", (GROUP_TALKER,)).fetchone()
        conn.close()
        assert row["text"] == "睡眠障碍科普"          # text 不改
        extra = json.loads(row["extra_json"])
        assert extra["enrich"] == "正文：睡眠障碍科普……"
        assert extra["url"] == "https://example.com/sleep"
        assert reader.update_content(GROUP_TALKER, 999, "x") == 0

    def test_old_signature_and_prompt(self, db_path, reader):
        """旧签名 (session, sender, old_content, new_content) 可调且进 prompt。"""
        m = reader.get_context(GROUP_TALKER, n=200)[4]      # seq=5 链接
        n = reader.update_content(GROUP_TALKER, m.sender, m.content,
                                  "正文：睡眠障碍科普（网页抓取结果）")
        assert n == 1
        conn = _ro(db_path)
        extra = json.loads(conn.execute(
            "SELECT extra_json FROM messages WHERE talker=? AND seq=5",
            (GROUP_TALKER,)).fetchone()["extra_json"])
        conn.close()
        assert extra["enrich"] == "正文：睡眠障碍科普（网页抓取结果）"

        hist = format_history(reader.get_context(GROUP_TALKER, n=200),
                              GROUP_NAME, GROUP_TALKER, max_rows=0)
        assert "正文：睡眠障碍科普（网页抓取结果）" in hist
        assert "[链接] 睡眠障碍科普 https://example.com/sleep" in hist

    def test_old_signature_accepts_display_name(self, db_path, reader):
        """旧链路习惯传会话显示名（非 talker）也能定位。"""
        assert reader.update_content(GROUP_NAME, "主人", "闲聊 10",
                                     "闲聊 10（富化）") == 1
        assert reader.update_content("不存在的会话", "主人", "x", "y") == 0
        assert reader.update_content(GROUP_NAME, "主人", "根本没有的内容",
                                     "y") == 0

    def test_enrich_preferred_in_format_content(self, reader):
        reader.update_content(GROUP_TALKER, 30, "[图#7] 一只猫在窗台上")
        rows = reader.get_context(GROUP_TALKER, n=200)
        hist = format_history(rows, GROUP_NAME, GROUP_TALKER, max_rows=0)
        assert "[图#7] 一只猫在窗台上" in hist


# ================================================================== 4 端到端
class TestEndToEndPrompt:
    def test_reader_to_context_builder(self, reader):
        """AgentDBReader → ContextBuilder().build()：prompt 非空且内容正确。"""
        from src.decision.prompt.builder import ContextBuilder

        history = reader.get_context(GROUP_TALKER, n=200)
        new_msgs = reader.get_new_since(GROUP_TALKER, 38)
        pairs = reader.known_sessions()           # 旧契约：可解包
        assert pairs and all(len(p) == 2 for p in pairs)

        messages = ContextBuilder().build(
            GROUP_TALKER, True, "新消息", history, new_msgs,
            known_sessions=pairs, talker=GROUP_TALKER)
        assert isinstance(messages, list) and len(messages) == 2
        assert messages[0]["role"] == "system"
        assert messages[1]["role"] == "user"
        text = messages[1]["content"]
        assert text.strip(), "user prompt 不能为空"
        # 历史渲染：dbchain 行走 prompt_fmt（P2：带 #seq / <wxid> / [@我]）
        assert f"[会话: {GROUP_TALKER}(群聊) {GROUP_TALKER}]" in text
        assert "主人 <wxid_pf> : 猫猫总结一下那篇文章" in text
        # 我的引用行：↩回复#1 + 正文
        assert "↩回复#1 : 好，我看" in text
        assert "[@我] #2 " in text and "@陈曦 帮我看下这篇" in text
        assert "#3 " in text and "@主人 你也来" in text   # 非 @我 不带标记
        # U1 会话信息带 talker
        assert f"talker={GROUP_TALKER}" in text
        # 新消息编号（与历史同一渲染口径：显示名 <wxid>）
        assert "m1 主人 <wxid_pf> : 收尾 39" in text
        assert "m2 主人 <wxid_pf> : 收尾 40" in text
        # 已知会话名单（render_known_sessions 按 (name, is_group) 解包）
        assert f"- {GROUP_NAME}（群聊）" in text
        assert f"- {PRIVATE_NAME}（私聊）" in text
        # 系统块非空
        assert messages[0]["content"].strip()

    def test_decision_layer_attribute_consumers(self, reader):
        """R5 各"静默恒空"消费点在 AgentMessage 上恢复。"""
        from src.decision.proxy.media_enrich import _extract_url, _image_abs
        from src.decision.memory.injector import _senders_of
        from src.decision.policy.rules import Policy

        rows = reader.get_context(GROUP_TALKER, n=200)
        link, img = rows[4], rows[29]
        assert _extract_url(link) == "https://example.com/sleep"
        # 图片：绝对路径（临时文件）→ _image_abs 必须取到
        import tempfile
        with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as f:
            f.write(b"\xff\xd8\xff")
            abs_path = f.name
        try:
            img.media_path = abs_path
            assert _image_abs(img) == abs_path
            assert _image_abs(link) is None
        finally:
            os.unlink(abs_path)

        senders = _senders_of(rows, [])
        assert "主人" in senders and "我" not in senders

        policy = Policy(owner="", owner_nick=OWNER_NICK)
        assert policy.is_at_me(rows[1]) is True     # @陈曦
        assert policy.is_at_me(rows[2]) is False    # @主人
        assert policy.must_reply(GROUP_TALKER, True, [rows[1]]) is True
        assert policy.unreplied_mentions(GROUP_TALKER, [rows[2]]) == []


# ================================================================== 5 prompt_fmt
class TestPromptFmtContract:
    def test_history_full_window(self, reader):
        rows = reader.get_context(GROUP_TALKER, n=200)
        hist = format_history(rows, GROUP_NAME, GROUP_TALKER, max_rows=0)
        lines = hist.splitlines()
        assert lines[0] == f"[会话: {GROUP_NAME}(群聊) {GROUP_TALKER}]"
        # 头 + 40 条消息行 + 1 条引用兜底行（seq=35 的 ref 全窗口物化不到）
        # @我 行带 "[@我] " 前缀（P2 保留旧 builder 的标记），故按 #seq 计数
        assert sum(1 for ln in lines if "#" in ln.split(" : ")[0]) == 40
        assert sum(1 for ln in lines if ln.startswith("    ↪引用")) == 1
        assert "#1 " in hist and "#40 " in hist
        # 引用命中窗口内 → ↩回复#1
        assert "↩回复#1 : 好，我看" in hist
        assert "#30 " in hist and "[图#7]" in hist
        assert "#32 " in hist and "[图#8]" in hist

    def test_quote_fallback_when_ref_outside_window(self, reader):
        rows = reader.get_context(GROUP_TALKER, n=200)
        # 窗口只留尾部 10 行（seq 31..40）：seq=1 的引用落到窗口外
        hist = format_history(rows, GROUP_NAME, GROUP_TALKER, max_rows=10)
        lines = hist.splitlines()
        assert lines[1].startswith("#31 ")
        assert not any("↩回复#1 " in ln for ln in lines), \
            "ref 在窗口外时不应写 ↩回复#N（窗口里没有那一行）"
        assert "    ↪引用「主人: 猫猫总结一下那篇文章」" in lines   # 被引行正文兜底
        assert "    ↪引用「某人: 被引用的老消息内容」" in lines      # extra.ref_content 兜底
        # 窗口内的引用行仍在
        assert any(ln.startswith("#34 ") and "旧的那篇呢" in ln for ln in lines)

    def test_quote_in_window_still_renders_ref(self, reader):
        rows = reader.get_context(GROUP_TALKER, n=200)
        hist = format_history(rows, GROUP_NAME, GROUP_TALKER, max_rows=40)
        assert "↩回复#1 : 好，我看" in hist
        assert "↪引用「主人: 猫猫总结一下那篇文章」" not in hist

    def test_attachment_window_matches_history(self, reader):
        rows = reader.get_context(GROUP_TALKER, n=200)
        # 窗口 12 条（seq 29..40）恰好含 2 张图
        hist = format_history(rows, GROUP_NAME, GROUP_TALKER, max_rows=12)
        att = format_attachments(rows, max_rows=12)
        assert hist.count("[图#") == 2
        att_lines = att.splitlines()
        assert att_lines[0] == "[附件]"
        assert len(att_lines) - 1 == 2, att
        assert att_lines[1].startswith("图#7 = " + THUMB_REL)
        assert "(原图未下载)" in att_lines[1]
        assert "800x600" in att_lines[1]
        # 窗口 6 条（seq 35..40）无图 → 附件段为空
        assert format_attachments(rows, max_rows=6) == ""
        assert "[图#" not in format_history(rows, GROUP_NAME, GROUP_TALKER,
                                            max_rows=6)

    def test_attachment_expired_path(self, reader):
        rows = reader.get_context(GROUP_TALKER, n=200)
        att = format_attachments(rows, max_rows=0)
        line = [l for l in att.splitlines() if l.startswith("图#8")][0]
        assert "(缩略图已失效，原图未下载)" in line
        assert " = " not in line, f"空路径不该占位: {line!r}"

    def test_cross_day_mmdd(self, reader):
        rows = reader.get_context(PRIVATE_TALKER, n=200)
        hist = format_history(rows, PRIVATE_NAME, PRIVATE_TALKER, max_rows=0)
        lines = hist.splitlines()
        assert lines[1].startswith("#1 23:50 "), lines[1]
        assert lines[2].startswith("#2 09-09 00:20 "), lines[2]

    def test_window_rows_helper(self, reader):
        rows = reader.get_context(GROUP_TALKER, n=200)
        assert len(window_rows(rows, 0)) == 40
        assert len(window_rows(rows, 5)) == 5
        assert window_rows(rows, 5)[-1].seq == 40
        assert window_rows([], 5) == []

    def test_works_with_plain_message_object(self):
        """prompt_fmt 对裸对象（无 .get）也要可用。"""
        class M:
            seq = 1
            ts_hint = 0.0
            kind = "text"
            text = "裸对象"
            is_mine = False
            sender_wxid = "wxid_a"
            sender_group_nick = ""
            sender_remark = ""
            sender_nickname = "甲"
            extra = {}
            img_idx = 0
        m = M()
        assert format_sender_label(m) == "甲 <wxid_a>"
        hist = format_history([m], "群", "t@chatroom", max_rows=0)
        assert "#1 --:-- 甲 <wxid_a> : 裸对象" in hist


# ================================================================== 6 R3 空 sender
def _make_edge_db(path):
    """R1/R3 边界行库：空 sender / 群 id 当 sender / system / link 标题。"""
    conn = sqlite3.connect(path)
    conn.executescript(_SCHEMA_SQL)
    conn.execute("INSERT INTO users (wxid, nickname, remark, alias, utype,"
                 " is_self) VALUES (?,?,?,?,?,?)",
                 (OWNER_WXID, OWNER_NICK, "", "", 1, 1))
    # 陷阱：users 表里恰好有"群 id 的昵称行"（生产 10 条），
    # 旧渲染会把群名当成人名
    conn.execute("INSERT INTO users (wxid, nickname, remark, alias, utype,"
                 " is_self) VALUES (?,?,?,?,?,?)",
                 (GROUP_TALKER, GROUP_NAME, "", "", -1, 0))
    conn.execute("INSERT INTO chatrooms (talker, name) VALUES (?,?)",
                 (GROUP_TALKER, GROUP_NAME))
    conn.execute("INSERT INTO sessions (talker, kind, name, msg_cursor,"
                 " img_cursor) VALUES (?,?,?,?,?)",
                 (GROUP_TALKER, "chatroom", GROUP_NAME, 6, 0))
    conn.execute("INSERT INTO sessions (talker, kind, name, msg_cursor,"
                 " img_cursor) VALUES (?,?,?,?,?)",
                 (PRIVATE_TALKER, "private", PRIVATE_NAME, 1, 0))

    rows = [
        # 1 placeholder：sender_wxid 空（W9 新语义）→ 未知成员
        {"seq": 1, "kind": "placeholder", "text": "", "sender_wxid": "",
         "gnick": "", "nick": "", "remark": ""},
        # 2 placeholder：sender_wxid 被兜底成 talker（W9 前的生产形态）
        #   → 绝不能渲染成 "测试群"
        {"seq": 2, "kind": "placeholder",
         "text": "当前版本不支持展示该内容，请升级至最新版本。",
         "sender_wxid": GROUP_TALKER, "gnick": "", "nick": GROUP_NAME,
         "remark": ""},
        # 3 system：撤回消息
        {"seq": 3, "kind": "system", "text": '"某人" 撤回了一条消息',
         "sender_wxid": GROUP_TALKER, "gnick": "", "nick": GROUP_NAME,
         "remark": ""},
        # 4 link：有标题
        {"seq": 4, "kind": "link", "text": "睡眠障碍科普",
         "sender_wxid": FRIEND_WXID, "gnick": "主人", "nick": "主人",
         "extra": {"url": "https://example.com/sleep"}},
        # 5 link：标题空 → 只给 url
        {"seq": 5, "kind": "link", "text": "", "sender_wxid": FRIEND_WXID,
         "gnick": "主人", "nick": "主人",
         "extra": {"url": "https://example.com/none"}},
        # 6 link：标题在 extra.title（text 空）
        {"seq": 6, "kind": "link", "text": "", "sender_wxid": FRIEND_WXID,
         "gnick": "主人", "nick": "主人",
         "extra": {"url": "https://example.com/t", "title": "额外标题"}},
    ]
    for m in rows:
        m.setdefault("ts", _TS_BASE + m["seq"] * 1000)
        _insert_msg(conn, GROUP_TALKER, m)
    # 私聊：sender_wxid == talker 是正常的"对方"，不能误判成未知成员
    _insert_msg(conn, PRIVATE_TALKER, {
        "seq": 1, "ts": _TS_BASE, "kind": "text", "text": "在吗？",
        "sender_wxid": PRIVATE_TALKER,
        "gnick": "", "nick": PRIVATE_NAME, "remark": ""})
    conn.commit()
    conn.close()
    return path


@pytest.fixture()
def edge_db(tmp_path):
    return _make_edge_db(str(tmp_path / "edge.db"))


class TestEmptySenderLabel:
    """R3：空 sender / 群 id 当 sender 绝不许渲染成人名。"""

    def test_empty_sender_unknown_member(self, edge_db):
        reader = AgentDBReader(lambda: edge_db)
        rows = reader.get_context(GROUP_TALKER, n=200)
        assert format_sender_label(rows[0]) == f"未知成员 <{GROUP_TALKER}>"
        hist = format_history(rows, GROUP_NAME, GROUP_TALKER, max_rows=0)
        assert f"#1 10:00 未知成员 <{GROUP_TALKER}> : [不支持的消息]" in hist

    def test_group_id_sender_is_not_a_person(self, edge_db):
        """sender_wxid == talker（群 id 被兜底）→ 未知成员，不是群名。"""
        reader = AgentDBReader(lambda: edge_db)
        rows = reader.get_context(GROUP_TALKER, n=200)
        assert format_sender_label(rows[1]) == f"未知成员 <{GROUP_TALKER}>"
        hist = format_history(rows, GROUP_NAME, GROUP_TALKER, max_rows=0)
        assert f"{GROUP_NAME} <{GROUP_TALKER}>" not in hist
        assert f"#2 10:00 未知成员 <{GROUP_TALKER}> : [不支持的消息]" in hist

    def test_system_row_label(self, edge_db):
        reader = AgentDBReader(lambda: edge_db)
        rows = reader.get_context(GROUP_TALKER, n=200)
        assert format_sender_label(rows[2]) == "系统"
        hist = format_history(rows, GROUP_NAME, GROUP_TALKER, max_rows=0)
        assert '系统 : "某人" 撤回了一条消息' in hist
        assert f"{GROUP_NAME} <{GROUP_TALKER}>" not in hist

    def test_private_peer_sender_is_not_unknown(self, edge_db):
        """私聊 sender_wxid == talker 是对方，不是未知成员（防误判）。"""
        reader = AgentDBReader(lambda: edge_db)
        rows = reader.get_context(PRIVATE_TALKER, n=200)
        assert format_sender_label(rows[0]) == f"{PRIVATE_NAME} <{PRIVATE_TALKER}>"

    def test_label_unit_cases(self):
        base = {"talker": GROUP_TALKER, "kind": "placeholder", "is_mine": False,
                "sender_group_nick": "", "sender_remark": "",
                "sender_nickname": GROUP_NAME}
        assert format_sender_label(dict(base, sender_wxid="")) == \
            f"未知成员 <{GROUP_TALKER}>"
        assert format_sender_label(dict(base, sender_wxid=GROUP_TALKER)) == \
            f"未知成员 <{GROUP_TALKER}>"
        assert format_sender_label(dict(base, sender_wxid="其他@chatroom")) == \
            f"未知成员 <{GROUP_TALKER}>"
        assert format_sender_label(dict(base, kind="system",
                                        sender_wxid="wxid_a")) == "系统"
        # 无 talker 上下文 → 裸标签
        assert format_sender_label({"kind": "placeholder",
                                    "sender_wxid": ""}) == "未知成员"
        # 非空真人 wxid 仍是"陌生人"标注（既有契约不变）
        assert format_sender_label(
            {"sender_wxid": "wxid_ghost", "is_mine": False,
             "sender_group_nick": "", "sender_remark": "",
             "sender_nickname": "", "kind": "text"}) == \
            "wxid_ghost(陌生人) <wxid_ghost>"


class TestLinkTitle:
    """R1：link 正文统一 [链接] {title} {url}（title 空则只给 url）。"""

    def test_reader_content_keeps_title(self, edge_db):
        reader = AgentDBReader(lambda: edge_db)
        rows = reader.get_context(GROUP_TALKER, n=200)
        assert rows[3].content == "[链接] 睡眠障碍科普 https://example.com/sleep"
        assert rows[4].content == "[链接] https://example.com/none"
        assert rows[5].content == "[链接] 额外标题 https://example.com/t"

    def test_prompt_history_keeps_title(self, edge_db):
        reader = AgentDBReader(lambda: edge_db)
        rows = reader.get_context(GROUP_TALKER, n=200)
        hist = format_history(rows, GROUP_NAME, GROUP_TALKER, max_rows=0)
        assert "[链接] 睡眠障碍科普 https://example.com/sleep" in hist
        assert "[链接] https://example.com/none" in hist
        assert "[链接] 额外标题 https://example.com/t" in hist

    def test_reader_and_prompt_agree(self, edge_db):
        """reader.content 与 prompt 渲染同口径（否则 update_content 匹配错位）。"""
        from src.interaction.dbchain.prompt_fmt import _format_content
        reader = AgentDBReader(lambda: edge_db)
        for m in reader.get_context(GROUP_TALKER, n=200):
            if m.kind == "link":
                assert m.content == _format_content(m)

    def test_old_signature_match_with_title(self, edge_db):
        """旧签名用带标题的 content 也能命中（两侧同口径的收益）。"""
        reader = AgentDBReader(lambda: edge_db)
        m = reader.get_context(GROUP_TALKER, n=200)[3]
        assert reader.update_content(GROUP_TALKER, m.sender, m.content,
                                     "正文：睡眠障碍科普……") == 1
        hist = format_history(reader.get_context(GROUP_TALKER, n=200),
                              GROUP_NAME, GROUP_TALKER, max_rows=0)
        assert "[链接] 睡眠障碍科普 https://example.com/sleep 正文：睡眠障碍科普……" in hist

    def test_link_content_helper(self):
        from src.interaction.dbchain.prompt_fmt import link_content
        assert link_content("标题", {"url": "https://a/1"}) == \
            "[链接] 标题 https://a/1"
        assert link_content("", {"url": "https://a/1"}) == "[链接] https://a/1"
        assert link_content("标题", {}) == "[链接] 标题"
        assert link_content("", {}) == "[链接]"
        assert link_content("", {"title": "额外"}) == "[链接] 额外"
        # des 是多行简介，不作标题兜底
        assert link_content("", {"url": "https://a/1",
                                 "des": "UP主：x\n播放：1"}) == \
            "[链接] https://a/1"


# ================================================================== 7 无前缀 7 类行
# W3 沙箱实测的 7 条无前缀群消息：sender 全空（W9 置空后）——绝不许渲染成
# "(陌生人) <>"，system → "系统 : "，其余 → "未知成员 <talker> : "
_NOPREFIX_KINDS = [
    ("system", "某人 撤回了一条消息"),
    ("placeholder", "[不支持的消息]"),
    ("unknown", "[未知消息]"),
    ("file", "[文件]"),
    ("video", "[视频]"),
    ("voice", "[语音]"),
    ("redpacket", "[红包]"),
]


class TestNoPrefixSevenKinds:
    """W3 复现：7 类无前缀行（sender_wxid=''）的渲染。"""

    def _rows(self):
        rows = []
        for i, (kind, text) in enumerate(_NOPREFIX_KINDS, 1):
            rows.append({
                "seq": i, "ts_hint": _TS_BASE / 1000.0 + i,
                "kind": kind, "text": text, "is_mine": False,
                "sender_wxid": "", "sender_group_nick": "",
                "sender_remark": "", "sender_nickname": "",
                "talker": GROUP_TALKER, "extra": {}, "img_idx": 0,
                "thumb_path": "", "full_path": "", "id": i, "msg_svr_id": 0,
            })
        return rows

    def test_no_stranger_placeholder_and_no_empty_angle(self):
        hist = format_history(self._rows(), GROUP_NAME, GROUP_TALKER,
                              max_rows=0)
        lines = hist.splitlines()[1:]
        assert len(lines) == 7
        assert "(陌生人)" not in hist, hist
        assert "<> " not in hist and "<>:" not in hist, hist
        # system 行不带标签
        assert lines[0].endswith(f"系统 : {_NOPREFIX_KINDS[0][1]}"), lines[0]
        # 其余 6 类：未知成员 <talker> : 占位符
        for (kind, placeholder), ln in zip(_NOPREFIX_KINDS[1:], lines[1:]):
            assert f"未知成员 <{GROUP_TALKER}> : {placeholder}" in ln, ln

    def test_seven_kinds_via_reader(self, tmp_path):
        """同样 7 类行落库后走 reader（AgentMessage）也一样。"""
        path = str(tmp_path / "noprefix.db")
        conn = sqlite3.connect(path)
        conn.executescript(_SCHEMA_SQL)
        conn.execute("INSERT INTO sessions (talker, kind, name, msg_cursor,"
                     " img_cursor) VALUES (?,?,?,?,?)",
                     (GROUP_TALKER, "chatroom", GROUP_NAME, 7, 0))
        for i, (kind, text) in enumerate(_NOPREFIX_KINDS, 1):
            _insert_msg(conn, GROUP_TALKER, {
                "seq": i, "ts": _TS_BASE + i * 1000, "kind": kind,
                "text": text, "sender_wxid": "", "gnick": "", "nick": "",
                "remark": ""})
        conn.commit()
        conn.close()

        reader = AgentDBReader(lambda: path)
        rows = reader.get_context(GROUP_TALKER, n=200)
        assert [format_sender_label(m) for m in rows] == \
            ["系统"] + [f"未知成员 <{GROUP_TALKER}>"] * 6
        assert all(m.sender == "" for m in rows)   # 原始字段不被伪造
        hist, att = format_history_and_attachments(
            rows, GROUP_NAME, GROUP_TALKER, max_rows=0)
        assert "(陌生人)" not in hist and "<> " not in hist
        assert f"未知成员 <{GROUP_TALKER}> : [不支持的消息]" in hist
        assert f"未知成员 <{GROUP_TALKER}> : [未知消息]" in hist
        assert att == ""                            # 无图

    def test_label_never_uses_group_nickname_snapshot(self):
        """即便行里带着群名快照（W9 前形态），也不许当成人名。"""
        row = {"kind": "placeholder", "talker": GROUP_TALKER,
               "sender_wxid": "", "sender_group_nick": GROUP_NAME,
               "sender_nickname": GROUP_NAME, "sender_remark": GROUP_NAME,
               "is_mine": False}
        assert format_sender_label(row) == f"未知成员 <{GROUP_TALKER}>"


# ================================================================== 8 附件口径
class TestAttachmentConventions:
    """W4 实测的两条口径：路径相对 workspace + 两段同窗口。"""

    def test_path_is_workspace_relative(self, reader):
        """附件路径原样透出（相对 workspace 根），不做绝对化。"""
        rows = reader.get_context(GROUP_TALKER, n=200)
        att = format_attachments(rows, max_rows=0)
        line = [l for l in att.splitlines() if l.startswith("图#7")][0]
        assert THUMB_REL in line and not os.path.isabs(THUMB_REL)
        assert "workspace/agentdb" not in line      # 不拼 workspace 前缀
        # 调用方自行拼 workspace 根即可定位（这里是 tmp fixture，只验证拼接规则）
        assert os.path.basename(line.split(" = ")[1].split(" ")[0]) == \
            os.path.basename(THUMB_REL)

    def test_helper_keeps_both_windows_in_sync(self, reader):
        """format_history_and_attachments 不可能传漏 max_rows。"""
        rows = reader.get_context(GROUP_TALKER, n=200)
        for max_rows in (0, 12, 6, 3):
            hist, att = format_history_and_attachments(
                rows, GROUP_NAME, GROUP_TALKER, max_rows=max_rows)
            assert hist.count("[图#") == (len(att.splitlines()) - 1
                                          if att else 0)
        hist, att = format_history_and_attachments(
            rows, GROUP_NAME, GROUP_TALKER, max_rows=12)
        assert hist.count("[图#") == 2 and len(att.splitlines()) - 1 == 2
        # 漏传 max_rows（默认 50/0）就会出现窗口外图——helper 让这种错误不可能发生
        assert format_attachments(rows).count("\n") == 2      # 默认 0=全量：2 图
        assert format_history(rows, GROUP_NAME, GROUP_TALKER,
                              max_rows=6).count("[图#") == 0
