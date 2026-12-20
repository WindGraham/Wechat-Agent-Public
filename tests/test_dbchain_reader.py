# -*- coding: utf-8 -*-
"""test_dbchain_reader.py — AgentDBReader 与 prompt_fmt 的单元测试。

fixture 按 docs/AGENTDB_DESIGN.md 块一 §2 的 schema 自建 agent.db，
不依赖 agentdb.py（另一个 agent 正在实现）。
"""

import json
import os
import sqlite3
import sys
import tempfile
import time

import pytest

# 确保项目根目录在 sys.path
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from src.interaction.dbchain.reader import AgentDBReader
from src.interaction.dbchain.prompt_fmt import (
    format_sender_label,
    format_history,
    format_attachments,
)


# ------------------------------------------------------------------ schema
# docs/AGENTDB_DESIGN.md 块一 §2 逐字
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
CREATE INDEX idx_msg_svrid ON messages(talker, msg_svr_id);
CREATE INDEX idx_msg_img ON messages(talker, img_idx) WHERE img_idx > 0;
"""


# ------------------------------------------------------------------ fixture 数据
# 时间基准：2026-09-08 20:30 本地时间（ms epoch）
_TS_BASE = int(time.mktime(time.strptime("2026-09-08 20:30", "%Y-%m-%d %H:%M"))) * 1000

GROUP_TALKER = "10000000001@chatroom"
GROUP_NAME = "示例群H"
PRIVATE_TALKER = "wxid_selfplaceholder"
PRIVATE_NAME = "主人"

# 群成员
_MEMBERS = [
    # (wxid, nickname, remark, is_self)
    ("wxid_ownerplaceholder", "主人", "", 0),
    ("wxid_selfplaceholder", "陈曦", "", 1),   # 自己
    ("wxid_friend0001", "好友乙", "25ai好友乙", 0),
    ("wxid_stranger00001", "", "", 0),        # 陌生人：四元组全空
]

# 群消息
_GROUP_MSGS = [
    # (seq, wx_msg_id, msg_svr_id, ts_offset_ms, sender_wxid, group_nick, nickname, remark, is_mine, kind, text, extra, img_idx, thumb, full, fetch_status)
    (121, 900001, 700001, 0,   "wxid_ownerplaceholder", "主人",     "主人",   "",     0, "text",  "猫猫总结一下那篇文章", {}, 0, "", "", ""),
    (122, 900002, 700002, 0,   "wxid_selfplaceholder", "",         "陈曦",   "",     1, "text",  "概括好啦主人姐姐，这篇是《我的\"睡眠障碍\"》~", {}, 0, "", "", ""),
    (123, 900003, 700003, 0,   "wxid_friend0001", "25ai好友乙", "好友乙",   "25ai好友乙", 0, "image", "", '{"md5":"5b29abc123","aeskey":"key1","w":800,"h":600,"thumb_md5":"th5b29"}', 7, "workspace/agentdb/thumbs/10000000001/7_th_5b29.jpg", "", "thumb_ok"),
    (124, 900004, 700004, 0,   "wxid_ownerplaceholder", "主人",     "主人",   "",     0, "emoji", "", '{"md5":"aede47f2c8"}', 0, "", "", ""),
    (125, 900005, 700005, 0,   "wxid_selfplaceholder", "",         "陈曦",   "",     1, "quote", "已总结，要点是……", '{"ref_svrid":700001,"ref_name":"主人","ref_content":"猫猫总结一下那篇文章","ref_msg_id":0}', 0, "", "", ""),
    (126, 900006, 700006, 0,   "",                    "",         "",       "",     0, "system", "主人 撤回了一条消息", {}, 0, "", "", ""),
    (127, 900007, 700007, 0,   "wxid_stranger00001",  "",         "",       "",     0, "text",  "陌生人冒泡", {}, 0, "", "", ""),
    (128, 900008, 700008, 0,   "wxid_friend0001", "25ai好友乙", "好友乙",   "25ai好友乙", 0, "link",  "睡眠障碍科普", '{"url":"https://example.com/sleep","des":"一篇关于睡眠的文章","source":"公众号"}', 0, "", "", ""),
]

# 私聊消息
_PRIVATE_MSGS = [
    (1, 800001, 600001, 0, "wxid_ownerplaceholder", "", "主人", "", 0, "text", "在吗？", {}, 0, "", "", ""),
    (2, 800002, 600002, 0, "wxid_selfplaceholder", "", "陈曦", "", 1, "text", "在的，怎么啦", {}, 0, "", "", ""),
    (3, 800003, 600003, 0, "wxid_ownerplaceholder", "", "主人", "", 0, "image", "", '{"md5":"fullabc123","aeskey":"key2","w":1024,"h":768,"thumb_md5":"thfull"}', 3, "workspace/agentdb/thumbs/wxid_ownerplaceholder/3_th_full.jpg", "workspace/agentdb/full/wxid_ownerplaceholder/3_full.jpg", "full_ok"),
]


def _build_db(db_path: str):
    """按文档 schema 建库并灌测试数据。"""
    conn = sqlite3.connect(db_path)
    conn.executescript(_SCHEMA_SQL)

    # users
    for wxid, nick, remark, is_self in _MEMBERS:
        conn.execute(
            "INSERT INTO users (wxid, nickname, remark, alias, utype, is_self) "
            "VALUES (?,?,?,?,?,?)",
            (wxid, nick, remark, "", -1, is_self))

    # chatrooms
    conn.execute(
        "INSERT INTO chatrooms (talker, name) VALUES (?,?)",
        (GROUP_TALKER, GROUP_NAME))

    # chatroom_members
    _GROUP_NICKS = {
        "wxid_ownerplaceholder": "主人",
        "wxid_selfplaceholder": "",
        "wxid_friend0001": "25ai好友乙",
        "wxid_stranger00001": "",
    }
    for wxid, nick, remark, _ in _MEMBERS:
        conn.execute(
            "INSERT INTO chatroom_members (talker, wxid, group_nick, inviter) "
            "VALUES (?,?,?,?)",
            (GROUP_TALKER, wxid, _GROUP_NICKS.get(wxid, ""), ""))

    # sessions
    conn.execute(
        "INSERT INTO sessions (talker, kind, name, msg_cursor, img_cursor) "
        "VALUES (?,?,?,?,?)",
        (GROUP_TALKER, "chatroom", GROUP_NAME, 900008, 7))
    conn.execute(
        "INSERT INTO sessions (talker, kind, name, msg_cursor, img_cursor) "
        "VALUES (?,?,?,?,?)",
        (PRIVATE_TALKER, "private", PRIVATE_NAME, 800003, 3))

    # messages — 群聊
    for (seq, wx_id, svr_id, ts_off, sender_wxid, gnick, nick, remark,
         is_mine, kind, text, extra, img_idx, thumb, full, fetch) in _GROUP_MSGS:
        conn.execute(
            "INSERT INTO messages (talker, seq, wx_msg_id, msg_svr_id, ts, "
            "sender_wxid, sender_group_nick, sender_nickname, sender_remark, "
            "is_mine, kind, text, extra_json, img_idx, thumb_path, full_path, "
            "fetch_status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (GROUP_TALKER, seq, wx_id, svr_id, _TS_BASE + ts_off,
             sender_wxid, gnick, nick, remark, is_mine, kind, text,
             extra if isinstance(extra, str) else json.dumps(extra),
             img_idx, thumb, full, fetch))

    # messages — 私聊
    for (seq, wx_id, svr_id, ts_off, sender_wxid, gnick, nick, remark,
         is_mine, kind, text, extra, img_idx, thumb, full, fetch) in _PRIVATE_MSGS:
        conn.execute(
            "INSERT INTO messages (talker, seq, wx_msg_id, msg_svr_id, ts, "
            "sender_wxid, sender_group_nick, sender_nickname, sender_remark, "
            "is_mine, kind, text, extra_json, img_idx, thumb_path, full_path, "
            "fetch_status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (PRIVATE_TALKER, seq, wx_id, svr_id, _TS_BASE + ts_off,
             sender_wxid, gnick, nick, remark, is_mine, kind, text,
             extra if isinstance(extra, str) else json.dumps(extra),
             img_idx, thumb, full, fetch))

    conn.commit()
    conn.close()


@pytest.fixture()
def agent_db(tmp_path):
    """自建 agent.db 的 fixture，返回 (db_path, reader)。"""
    db_path = str(tmp_path / "agent.db")
    _build_db(db_path)
    reader = AgentDBReader(lambda: db_path)
    return db_path, reader


# ==================================================================
# AgentDBReader 测试
# ==================================================================

class TestAgentDBReader:
    """AgentDBReader 与 SessionReader 契约对齐测试。"""

    def test_get_context_row_structure(self, agent_db):
        """get_context 行结构：新旧字段齐全。"""
        _, reader = agent_db
        rows = reader.get_context(GROUP_TALKER, n=200)
        assert len(rows) == 8

        # 检查首行（text 消息）
        r0 = rows[0]
        # SessionReader 契约字段
        assert "sender" in r0
        assert "is_mine" in r0
        assert "content_type" in r0
        assert "content" in r0
        assert "ts_hint" in r0
        assert "seq" in r0
        assert "mentions" in r0
        assert "media_path" in r0
        # dbchain 专属字段
        assert "sender_wxid" in r0
        assert "sender_group_nick" in r0
        assert "sender_nickname" in r0
        assert "sender_remark" in r0
        assert "kind" in r0
        assert "extra" in r0
        assert "img_idx" in r0
        assert "thumb_path" in r0
        assert "full_path" in r0

    def test_get_context_order_and_content(self, agent_db):
        """get_context 返回 seq 升序，content 与 content_type 正确。"""
        _, reader = agent_db
        rows = reader.get_context(GROUP_TALKER, n=200)

        seqs = [r["seq"] for r in rows]
        assert seqs == sorted(seqs)
        assert seqs == [121, 122, 123, 124, 125, 126, 127, 128]

        # text 消息
        assert rows[0]["kind"] == "text"
        assert rows[0]["content_type"] == "text"
        assert rows[0]["content"] == "猫猫总结一下那篇文章"
        assert rows[0]["sender"] == "主人"
        assert rows[0]["is_mine"] is False

        # 自己消息
        assert rows[1]["is_mine"] is True
        assert rows[1]["sender"] == "我"

        # image 消息
        img_row = rows[2]
        assert img_row["kind"] == "image"
        assert img_row["content_type"] == "image"
        assert img_row["content"] == "[图片]"
        assert img_row["img_idx"] == 7
        assert img_row["thumb_path"] == "workspace/agentdb/thumbs/10000000001/7_th_5b29.jpg"
        assert img_row["full_path"] == ""

        # emoji 消息
        emoji_row = rows[3]
        assert emoji_row["kind"] == "emoji"
        assert emoji_row["content_type"] == "sticker"
        assert emoji_row["content"] == "[表情包]"

        # quote 消息
        quote_row = rows[4]
        assert quote_row["kind"] == "quote"
        assert quote_row["content_type"] == "quote"
        assert "主人:猫猫总结一下那篇文章" in quote_row["content"]
        assert "已总结，要点是……" in quote_row["content"]

        # system 消息
        sys_row = rows[5]
        assert sys_row["kind"] == "system"
        assert sys_row["content_type"] == "system"
        assert sys_row["content"] == "主人 撤回了一条消息"

        # 陌生人消息
        stranger_row = rows[6]
        assert stranger_row["sender"] == "wxid_stranger00001"
        assert stranger_row["sender_nickname"] == ""
        assert stranger_row["sender_remark"] == ""
        assert stranger_row["sender_group_nick"] == ""

        # link 消息（R1：正文统一为 [链接] {title} {url}，标题不再丢）
        link_row = rows[7]
        assert link_row["kind"] == "link"
        assert link_row["content_type"] == "link"
        assert link_row["content"] == "[链接] 睡眠障碍科普 https://example.com/sleep"

    def test_get_context_n_limit(self, agent_db):
        """get_context(n=3) 只返回最近 3 条。"""
        _, reader = agent_db
        rows = reader.get_context(GROUP_TALKER, n=3)
        assert len(rows) == 3
        assert [r["seq"] for r in rows] == [126, 127, 128]

    def test_get_new_since(self, agent_db):
        """get_new_since 返回 seq > last_seq 的正序行。"""
        _, reader = agent_db
        rows = reader.get_new_since(GROUP_TALKER, 124)
        assert len(rows) == 4
        assert [r["seq"] for r in rows] == [125, 126, 127, 128]
        # 行结构同 get_context
        assert rows[0]["kind"] == "quote"
        assert rows[1]["kind"] == "system"

    def test_get_new_since_empty(self, agent_db):
        """last_seq 已是最大 seq 时返回空。"""
        _, reader = agent_db
        rows = reader.get_new_since(GROUP_TALKER, 128)
        assert rows == []

    def test_known_sessions(self, agent_db):
        """known_sessions 返回 [(显示名, is_group)]（与 SessionReader 同契约）。"""
        _, reader = agent_db
        pairs = reader.known_sessions()
        assert sorted(pairs) == sorted([(GROUP_NAME, True),
                                        (PRIVATE_NAME, False)])
        # dbchain 内部要 talker 列表 → known_talkers
        assert sorted(reader.known_talkers()) == sorted([GROUP_TALKER,
                                                         PRIVATE_TALKER])

    def test_last_is_group(self, agent_db):
        """last_is_group 判断 chatroom/private。"""
        _, reader = agent_db
        assert reader.last_is_group(GROUP_TALKER) is True
        assert reader.last_is_group(PRIVATE_TALKER) is False
        # 未知 talker 返回 False
        assert reader.last_is_group("unknown@chatroom") is False

    def test_get_display_name(self, agent_db):
        """get_display_name 返回 sessions.name。"""
        _, reader = agent_db
        assert reader.get_display_name(GROUP_TALKER) == GROUP_NAME
        assert reader.get_display_name(PRIVATE_TALKER) == PRIVATE_NAME
        assert reader.get_display_name("unknown") == ""

    def test_update_content(self, agent_db):
        """update_content 只动 extra_json.enrich，不改 text。"""
        db_path, reader = agent_db
        # 给 link 消息写 enrich
        updated = reader.update_content(GROUP_TALKER, 128, "链接正文：睡眠障碍的科普……")
        assert updated == 1

        # 验证：text 未变，extra_json.enrich 已写入
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT text, extra_json FROM messages WHERE talker=? AND seq=?",
            (GROUP_TALKER, 128)).fetchone()
        conn.close()
        assert row["text"] == "睡眠障碍科普"
        extra = json.loads(row["extra_json"])
        assert extra["enrich"] == "链接正文：睡眠障碍的科普……"
        # 原有 extra 字段保留
        assert extra["url"] == "https://example.com/sleep"

    def test_update_content_noop(self, agent_db):
        """不存在的 talker/seq 返回 0。"""
        _, reader = agent_db
        assert reader.update_content("unknown", 1, "x") == 0
        assert reader.update_content(GROUP_TALKER, 999, "x") == 0

    def test_private_context(self, agent_db):
        """私聊会话的 get_context。"""
        _, reader = agent_db
        rows = reader.get_context(PRIVATE_TALKER, n=200)
        assert len(rows) == 3
        assert rows[0]["sender"] == "主人"
        assert rows[1]["sender"] == "我"
        assert rows[2]["kind"] == "image"
        assert rows[2]["img_idx"] == 3
        assert rows[2]["full_path"] == "workspace/agentdb/full/wxid_ownerplaceholder/3_full.jpg"
        assert rows[2]["media_path"] == "workspace/agentdb/full/wxid_ownerplaceholder/3_full.jpg"

    def test_ts_hint_conversion(self, agent_db):
        """ts_hint 从 ms epoch 转为秒 epoch。"""
        _, reader = agent_db
        rows = reader.get_context(GROUP_TALKER, n=1)
        expected_sec = _TS_BASE / 1000.0
        assert abs(rows[0]["ts_hint"] - expected_sec) < 0.001


# ==================================================================
# prompt_fmt 测试
# ==================================================================

class TestFormatSenderLabel:
    """发送者标签格式化。"""

    def test_mine(self):
        row = {"is_mine": True, "sender_wxid": "wxid_selfplaceholder"}
        assert format_sender_label(row) == "我 <wxid_selfplaceholder>"

    def test_group_nick_first(self):
        row = {
            "is_mine": False,
            "sender_wxid": "wxid_friend0001",
            "sender_group_nick": "25ai好友乙",
            "sender_nickname": "好友乙",
            "sender_remark": "25ai好友乙",
        }
        assert format_sender_label(row) == "25ai好友乙 <wxid_friend0001>"

    def test_remark_fallback(self):
        row = {
            "is_mine": False,
            "sender_wxid": "wxid_abc",
            "sender_group_nick": "",
            "sender_nickname": "昵称",
            "sender_remark": "备注名",
        }
        assert format_sender_label(row) == "备注名 <wxid_abc>"

    def test_nickname_fallback(self):
        row = {
            "is_mine": False,
            "sender_wxid": "wxid_abc",
            "sender_group_nick": "",
            "sender_nickname": "昵称",
            "sender_remark": "",
        }
        assert format_sender_label(row) == "昵称 <wxid_abc>"

    def test_stranger(self):
        row = {
            "is_mine": False,
            "sender_wxid": "wxid_stranger00001",
            "sender_group_nick": "",
            "sender_nickname": "",
            "sender_remark": "",
        }
        assert format_sender_label(row) == "wxid_stranger00001(陌生人) <wxid_stranger00001>"


class TestFormatHistory:
    """prompt 历史段完整快照测试。"""

    def test_group_history_snapshot(self, agent_db):
        """群聊历史段与文档样式逐行比对。"""
        _, reader = agent_db
        rows = reader.get_context(GROUP_TALKER, n=200)
        result = format_history(rows, GROUP_NAME, GROUP_TALKER, max_rows=50)

        # 计算期望的 HH:MM
        tm = time.localtime(_TS_BASE / 1000.0)
        hhmm = time.strftime("%H:%M", tm)

        expected_lines = [
            f"[会话: 示例群H(群聊) {GROUP_TALKER}]",
            f"#121 {hhmm} 主人 <wxid_ownerplaceholder> : 猫猫总结一下那篇文章",
            f"#122 {hhmm} 我 <wxid_selfplaceholder> : 概括好啦主人姐姐，这篇是《我的\"睡眠障碍\"》~",
            f"#123 {hhmm} 25ai好友乙 <wxid_friend0001> : [图#7]",
            f"#124 {hhmm} 主人 <wxid_ownerplaceholder> : [表情#md5:aede47]",
            f"#125 {hhmm} 我 <wxid_selfplaceholder> : ↩回复#121 : 已总结，要点是……",
            f"#126 {hhmm} 系统 : 主人 撤回了一条消息",
            f"#127 {hhmm} wxid_stranger00001(陌生人) <wxid_stranger00001> : 陌生人冒泡",
            f"#128 {hhmm} 25ai好友乙 <wxid_friend0001> : [链接] 睡眠障碍科普 https://example.com/sleep",
        ]
        expected = "\n".join(expected_lines)
        assert result == expected

    def test_private_history_snapshot(self, agent_db):
        """私聊历史段。"""
        _, reader = agent_db
        rows = reader.get_context(PRIVATE_TALKER, n=200)
        result = format_history(rows, PRIVATE_NAME, PRIVATE_TALKER, max_rows=50)

        tm = time.localtime(_TS_BASE / 1000.0)
        hhmm = time.strftime("%H:%M", tm)

        expected_lines = [
            f"[会话: 主人(私聊) {PRIVATE_TALKER}]",
            f"#1 {hhmm} 主人 <wxid_ownerplaceholder> : 在吗？",
            f"#2 {hhmm} 我 <wxid_selfplaceholder> : 在的，怎么啦",
            f"#3 {hhmm} 主人 <wxid_ownerplaceholder> : [图#3]",
        ]
        expected = "\n".join(expected_lines)
        assert result == expected

    def test_max_rows_limit(self, agent_db):
        """max_rows 截断到最近 N 条。"""
        _, reader = agent_db
        rows = reader.get_context(GROUP_TALKER, n=200)
        result = format_history(rows, GROUP_NAME, GROUP_TALKER, max_rows=3)
        lines = result.split("\n")
        # 头 + 3 行
        assert len(lines) == 4
        assert lines[1].startswith("#126")
        assert lines[2].startswith("#127")
        assert lines[3].startswith("#128")

    def test_empty_rows(self, agent_db):
        """空输入返回空串。"""
        result = format_history([], "测试", "talker", max_rows=50)
        assert result == ""


class TestFormatAttachments:
    """附件段测试。"""

    def test_thumb_only(self, agent_db):
        """只有缩略图：原图未下载。"""
        _, reader = agent_db
        rows = reader.get_context(GROUP_TALKER, n=200)
        result = format_attachments(rows)
        hhmm = time.strftime("%H:%M", time.localtime(_TS_BASE / 1000.0))
        expected = (
            "[附件]\n"
            f"图#7 = workspace/agentdb/thumbs/10000000001/7_th_5b29.jpg (原图未下载) 800x600 25ai好友乙 <wxid_friend0001> {hhmm}"
        )
        assert result == expected

    def test_full_image(self, agent_db):
        """有原图：显示原图路径。"""
        _, reader = agent_db
        rows = reader.get_context(PRIVATE_TALKER, n=200)
        result = format_attachments(rows)
        hhmm = time.strftime("%H:%M", time.localtime(_TS_BASE / 1000.0))
        expected = (
            "[附件]\n"
            f"图#3 = workspace/agentdb/full/wxid_ownerplaceholder/3_full.jpg (原图) 1024x768 主人 <wxid_ownerplaceholder> {hhmm}"
        )
        assert result == expected

    def test_no_images(self, agent_db):
        """无图返回空串。"""
        # 只取 text 行
        _, reader = agent_db
        rows = reader.get_context(GROUP_TALKER, n=200)
        text_only = [r for r in rows if r["kind"] == "text"]
        result = format_attachments(text_only)
        assert result == ""

    def test_empty_rows(self, agent_db):
        """空输入返回空串。"""
        assert format_attachments([]) == ""
