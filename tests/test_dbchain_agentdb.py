# -*- coding: utf-8 -*-
"""test_dbchain_agentdb.py — AgentDB ETL 单测（docs/AGENTDB_DESIGN.md 块一，不触真机）。

覆盖：
- schema：五张表 + 全部索引/UNIQUE 约束建表 + 幂等重建
- sync_identity：假 IdentityBook（make_identity_db 手法）→ users/members/
  chatrooms 正确；改名后二次 sync → 档案更新且历史消息快照不变
- transform_row/batch：假 normalize 输出（text/image/quote/emoji/link/system/skip）
  → 四元组快照/seq 连续/img_idx 递增/ref_msg_id 物化命中与 miss/幂等重放
- harvest_thumbs：FakeAdb 模拟设备 image2 文件 → 落盘路径正确 +
  fetch_status 更新 + 缺文件跳过
- 不碰真机、不碰真 chatlog.db
"""
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.interaction.dbchain.agentdb import AgentDB
from src.interaction.dbchain.identity import IdentityBook
from src.interaction.dbchain.normalize import normalize_row


# ================================================================ 造数工具
def build_roomdata(entries):
    """构造 roomdata protobuf 字节：entries=[(wxid, 群昵称), ...]。"""
    def _varint(v):
        out = bytearray()
        while True:
            b = v & 0x7F
            v >>= 7
            if v:
                out.append(b | 0x80)
            else:
                out.append(b)
                break
        return bytes(out)

    def _field_bytes(fn, payload):
        return _varint((fn << 3) | 2) + _varint(len(payload)) + payload

    out = b""
    for wxid, nick in entries:
        sub = _field_bytes(1, wxid.encode()) + _field_bytes(2, nick.encode())
        out += _field_bytes(1, sub)
    return bytes(out)


def make_identity_db(path):
    """造最小 identity 假库（rcontact + chatroom），返回 IdentityBook。"""
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE rcontact (username TEXT PRIMARY KEY, conRemark TEXT,"
                 " nickname TEXT, alias TEXT, type INTEGER)")
    conn.execute("CREATE TABLE chatroom (chatroomname TEXT PRIMARY KEY,"
                 " roomdata BLOB, displayname TEXT)")
    rows = [
        ("wxid_self",   "",       "陈曦",     "alias_self", 1),
        ("wxid_friend", "备注名",  "昵称名",   "alias_f",    4),
        ("wxid_stranger", "",     "陌生人甲", "",           3),
        ("wxid_mp",     "",       "公众号乙", "",           0),
        ("wxid_sys",    "",       "系统",     "",           33),
    ]
    conn.executemany("INSERT INTO rcontact VALUES (?,?,?,?,?)", rows)
    rd = build_roomdata([
        ("wxid_self", "群昵称S"),
        ("wxid_friend", "群昵称F"),
        ("wxid_stranger", "群昵称Str"),
    ])
    conn.execute("INSERT INTO chatroom VALUES (?,?,?)",
                 ("100@chatroom", rd, "猫猫群"))
    conn.commit()
    conn.close()
    return IdentityBook().load(path)


def _norm(msg_id, msg_svr_id=0, rtype=1, is_send=0, create_time=1700000000000,
          talker="100@chatroom", content="wxid_friend:\n正文", img_path=""):
    """走真 normalize_row 造标准 dict。"""
    return normalize_row(msg_id, msg_svr_id, rtype, is_send, create_time,
                         talker, content, img_path)


def _text(msg_id, text="你好", sender="wxid_friend", talker="100@chatroom",
          is_send=0, msg_svr_id=None):
    content = f"{sender}:\n{text}" if talker.endswith("@chatroom") else text
    return _norm(msg_id, msg_svr_id or 1000 + msg_id, 1, is_send,
                 1700000000000 + msg_id, talker, content, "")


def _image(msg_id, talker="100@chatroom", sender="wxid_friend", thumb="a" * 32,
           md5="b" * 32, is_send=0, msg_svr_id=None):
    content = (f"{sender}:\n" if talker.endswith("@chatroom") else "") + \
        f'<msg><img md5="{md5}" aeskey="k" length="1024"/></msg>'
    img_path = f"THUMBNAIL_DIRPATH://th_{thumb}"
    return _norm(msg_id, msg_svr_id or 1000 + msg_id, 3, is_send,
                 1700000000000 + msg_id, talker, content, img_path)


def _quote(msg_id, ref_svrid, text="引用评论", sender="wxid_friend",
           talker="100@chatroom", msg_svr_id=None):
    content = (
        f"{sender}:\n" if talker.endswith("@chatroom") else ""
    ) + (
        f'<msg><appmsg><type>57</type><title>{text}</title>'
        f'<refermsg><svrid>{ref_svrid}</svrid>'
        f'<displayname>主人</displayname><content>被引内容</content>'
        f'<type>1</type></refermsg></appmsg></msg>'
    )
    return _norm(msg_id, msg_svr_id or 1000 + msg_id, 49, 0,
                 1700000000000 + msg_id, talker, content, "")


# ================================================================ schema 测试
class SchemaTest(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.mkdtemp(prefix="agentdb_schema_")
        self.db_path = os.path.join(self._dir, "agent.db")

    def tearDown(self):
        shutil.rmtree(self._dir, ignore_errors=True)

    def test_tables_and_idempotent_rebuild(self):
        """五张表 + 索引/UNIQUE 全建；二次初始化幂等。"""
        db = AgentDB(self.db_path)
        # 五张表都在
        tables = {r["name"] for r in db.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        for t in ("users", "chatrooms", "chatroom_members", "sessions",
                  "messages"):
            self.assertIn(t, tables)
        # 索引（含部分索引）；W9/R3 P3：idx_msg_talker_seq 已删（与
        # UNIQUE(talker,seq) 自动索引重复），新增 harvest 专用部分索引
        indexes = {r["name"] for r in db.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'")}
        for idx in ("idx_msg_svrid", "idx_msg_img", "idx_msg_thumb_pending"):
            self.assertIn(idx, indexes)
        self.assertNotIn("idx_msg_talker_seq", indexes)
        # 部分索引定义保留 WHERE 子句
        idx_sql = db.conn.execute(
            "SELECT sql FROM sqlite_master WHERE name='idx_msg_img'"
        ).fetchone()["sql"]
        self.assertIn("WHERE", idx_sql)
        idx_sql = db.conn.execute(
            "SELECT sql FROM sqlite_master WHERE name='idx_msg_thumb_pending'"
        ).fetchone()["sql"]
        self.assertIn("WHERE", idx_sql)
        # UNIQUE 约束：messages 上两个 UNIQUE（PRAGMA index_list origin='u'）
        cons = [r["name"] for r in db.conn.execute(
            "PRAGMA index_list('messages')") if r["origin"] == "u"]
        self.assertEqual(len(cons), 2)

        # 幂等重建：再跑一次 _init_schema 不炸
        db._init_schema()
        db2 = AgentDB(self.db_path)
        self.assertEqual(db2.stats()["users"], 0)
        db.close()
        db2.close()

    def test_journal_mode_delete(self):
        """exFAT：journal_mode 必须是 DELETE。"""
        db = AgentDB(self.db_path)
        mode = db.conn.execute("PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(mode.lower(), "delete")
        db.close()


# ================================================================ sync_identity 测试
class SyncIdentityTest(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.mkdtemp(prefix="agentdb_sync_")
        self.db_path = os.path.join(self._dir, "agent.db")
        self.mirror_db = os.path.join(self._dir, "mirror.db")
        self.identity = make_identity_db(self.mirror_db)
        self.db = AgentDB(self.db_path)

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self._dir, ignore_errors=True)

    def test_users_chatrooms_members(self):
        """users/members/chatrooms 灌入正确。"""
        stats = self.db.sync_identity(self.identity)
        self.assertEqual(stats["users"], 5)
        self.assertEqual(stats["chatrooms"], 1)
        self.assertEqual(stats["members"], 3)

        # users 字段
        row = self.db.conn.execute(
            "SELECT * FROM users WHERE wxid='wxid_friend'").fetchone()
        self.assertEqual(row["nickname"], "昵称名")
        self.assertEqual(row["remark"], "备注名")
        self.assertEqual(row["alias"], "alias_f")
        self.assertEqual(row["utype"], 4)
        self.assertEqual(row["is_self"], 0)
        # 自己：type=1 → is_self=1
        row = self.db.conn.execute(
            "SELECT * FROM users WHERE wxid='wxid_self'").fetchone()
        self.assertEqual(row["is_self"], 1)
        # 陌生人 utype=3
        row = self.db.conn.execute(
            "SELECT * FROM users WHERE wxid='wxid_stranger'").fetchone()
        self.assertEqual(row["utype"], 3)

        # chatrooms：name 取 rcontact.nickname（真群名）
        row = self.db.conn.execute(
            "SELECT * FROM chatrooms WHERE talker='100@chatroom'").fetchone()
        self.assertEqual(row["name"], "猫猫群")

        # members：group_nick 来自 roomdata
        rows = self.db.conn.execute(
            "SELECT * FROM chatroom_members WHERE talker='100@chatroom'"
            " ORDER BY wxid").fetchall()
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["wxid"], "wxid_friend")
        self.assertEqual(rows[0]["group_nick"], "群昵称F")
        self.assertEqual(rows[1]["group_nick"], "群昵称S")
        self.assertEqual(rows[2]["group_nick"], "群昵称Str")
        # inviter 默认空串（agent 可见"没有"这个事实）
        self.assertEqual(rows[0]["inviter"], "")

    def test_rename_follows_and_history_untouched(self):
        """改名后二次 sync：档案更新且历史消息快照不回改。"""
        self.db.sync_identity(self.identity)
        # 灌两条历史消息（群聊）
        self.db.transform_row("100@chatroom", _text(1, "旧消息一",
                                                    sender="wxid_friend"))
        self.db.transform_row("100@chatroom", _text(2, "旧消息二",
                                                    sender="wxid_stranger"))
        # 改名：群名 + 好友昵称 + 群昵称全改
        conn = sqlite3.connect(self.mirror_db)
        conn.execute("UPDATE rcontact SET nickname='新昵称名'"
                     " WHERE username='wxid_friend'")
        conn.execute("UPDATE chatroom SET displayname='新猫猫群'"
                     " WHERE chatroomname='100@chatroom'")
        conn.commit()
        conn.close()
        # 重新加载 identity（roomdata 里的群昵称不变，rcontact 变）
        new_identity = IdentityBook().load(self.mirror_db)
        self.db.sync_identity(new_identity)

        # 档案更新
        row = self.db.conn.execute(
            "SELECT nickname FROM users WHERE wxid='wxid_friend'").fetchone()
        self.assertEqual(row["nickname"], "新昵称名")
        row = self.db.conn.execute(
            "SELECT name FROM chatrooms WHERE talker='100@chatroom'").fetchone()
        self.assertEqual(row["name"], "新猫猫群")
        # sessions.name 改名跟随（下次 transform 时也会刷，sync 时不动 sessions）
        # 历史消息四元组快照不回改
        rows = self.db.conn.execute(
            "SELECT sender_wxid, sender_group_nick, sender_nickname,"
            " sender_remark FROM messages WHERE talker='100@chatroom'"
            " ORDER BY seq").fetchall()
        self.assertEqual(len(rows), 2)
        # 第一条：wxid_friend，群昵称F / 昵称名 / 备注名（写入时快照）
        self.assertEqual(rows[0]["sender_group_nick"], "群昵称F")
        self.assertEqual(rows[0]["sender_nickname"], "昵称名")
        self.assertEqual(rows[0]["sender_remark"], "备注名")
        # 第二条：wxid_stranger
        self.assertEqual(rows[1]["sender_group_nick"], "群昵称Str")
        self.assertEqual(rows[1]["sender_nickname"], "陌生人甲")

    def test_members_full_replace(self):
        """members 全量替换：退群的人被清掉。"""
        self.db.sync_identity(self.identity)
        # 构造一个少了一个成员的新 identity
        conn = sqlite3.connect(self.mirror_db)
        rd = build_roomdata([("wxid_self", "群昵称S")])
        conn.execute("UPDATE chatroom SET roomdata=? WHERE chatroomname=?",
                     (rd, "100@chatroom"))
        conn.commit()
        conn.close()
        new_identity = IdentityBook().load(self.mirror_db)
        stats = self.db.sync_identity(new_identity)
        self.assertEqual(stats["members"], 1)
        cnt = self.db.conn.execute(
            "SELECT COUNT(*) c FROM chatroom_members").fetchone()["c"]
        self.assertEqual(cnt, 1)

    def test_zero_message_chatroom_gets_session(self):
        """全量纳入（§1）：0 消息的群在 sync_identity 时预建 sessions 行。

        真机实测缺口：25秋马原8班课程群、示例群G🥮（message 表 0 条）
        在 sessions 里缺失，known_sessions 少 2 个群。
        """
        stats = self.db.sync_identity(self.identity)
        self.assertEqual(stats["sessions"], 1)   # 100@chatroom 预建
        row = self.db.conn.execute(
            "SELECT * FROM sessions WHERE talker='100@chatroom'").fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["kind"], "chatroom")
        self.assertEqual(row["name"], "猫猫群")
        self.assertEqual(row["msg_cursor"], 0)
        self.assertEqual(row["img_cursor"], 0)

    def test_sync_preserves_existing_session(self):
        """预建 INSERT OR IGNORE：已有 sessions 行（游标/历史）不被覆盖。"""
        # 先 transform 一条，推进游标
        self.db.sync_identity(self.identity)
        self.db.transform_row("100@chatroom", _text(1, "早期消息"))
        self.assertEqual(self.db.get_seq_cursor("100@chatroom"), 1)
        # 再 sync：行数不增、游标不丢
        stats = self.db.sync_identity(self.identity)
        self.assertEqual(stats["sessions"], 0)
        self.assertEqual(self.db.get_seq_cursor("100@chatroom"), 1)

    def test_official_kind_and_correction(self):
        """公众号 kind=official；旧 private 行在 sync/transform 时纠正。

        真机实测缺口：gh_e51ccce78b39 等 8 个公众号 + filehelper 在
        sessions.kind='private'，应为 official（utype==0 或 is_official 兜底）。
        """
        # gh_* 有 rcontact 行（type=0）→ official
        conn = sqlite3.connect(self.mirror_db)
        conn.execute("INSERT INTO rcontact VALUES (?,?,?,?,?)",
                     ("gh_e51ccce78b39", "", "测试公众号", "", 0))
        conn.commit()
        conn.close()
        self.identity.load(self.mirror_db)
        self.db.sync_identity(self.identity)
        # gh_* 与 filehelper 的 sessions 行在 transform 时创建（非群不预建）
        self.db.transform_row("gh_e51ccce78b39", _text(1, "推送",
                                                       talker="gh_e51ccce78b39"))
        self.db.transform_row("filehelper", _text(2, "文件传输",
                                                  talker="filehelper"))
        rows = {r["talker"]: r for r in self.db.conn.execute(
            "SELECT * FROM sessions").fetchall()}
        self.assertEqual(rows["gh_e51ccce78b39"]["kind"], "official")
        self.assertEqual(rows["filehelper"]["kind"], "official")

        # 模拟旧版误归 private 的行：手工改错，再 transform 应纠正
        self.db.conn.execute(
            "UPDATE sessions SET kind='private' WHERE talker='gh_e51ccce78b39'")
        self.db.conn.commit()
        self.db.transform_row("gh_e51ccce78b39", _text(3, "又推送",
                                                       talker="gh_e51ccce78b39"))
        row = self.db.conn.execute(
            "SELECT kind FROM sessions WHERE talker='gh_e51ccce78b39'"
        ).fetchone()
        self.assertEqual(row["kind"], "official")



# ================================================================ transform 测试
class TransformTest(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.mkdtemp(prefix="agentdb_xform_")
        self.db_path = os.path.join(self._dir, "agent.db")
        self.identity = make_identity_db(os.path.join(self._dir, "mirror.db"))
        self.db = AgentDB(self.db_path)
        self.db.sync_identity(self.identity)

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self._dir, ignore_errors=True)

    def _row(self, row_id):
        return self.db.conn.execute(
            "SELECT * FROM messages WHERE id=?", (row_id,)).fetchone()

    def test_text_group_quad_snapshot(self):
        """群文本：四元组快照正确（群昵称/昵称/备注）。"""
        rid = self.db.transform_row("100@chatroom",
                                    _text(1, "大家好", sender="wxid_friend"))
        row = self._row(rid)
        self.assertEqual(row["talker"], "100@chatroom")
        self.assertEqual(row["seq"], 1)
        self.assertEqual(row["sender_wxid"], "wxid_friend")
        self.assertEqual(row["sender_group_nick"], "群昵称F")
        self.assertEqual(row["sender_nickname"], "昵称名")
        self.assertEqual(row["sender_remark"], "备注名")
        self.assertEqual(row["is_mine"], 0)
        self.assertEqual(row["kind"], "text")
        self.assertEqual(row["text"], "大家好")

    def test_private_sender_is_talker(self):
        """私聊：sender_wxid=talker，无群昵称。"""
        rid = self.db.transform_row("wxid_friend", _text(1, "私聊",
                                                         talker="wxid_friend"))
        row = self._row(rid)
        self.assertEqual(row["sender_wxid"], "wxid_friend")
        self.assertEqual(row["sender_group_nick"], "")
        self.assertEqual(row["sender_nickname"], "昵称名")
        self.assertEqual(row["sender_remark"], "备注名")

    def test_is_mine_self_and_is_send(self):
        """is_mine 唯一判据 = is_send==1（本机库主发出）。

        users.is_self（SELF_WXIDS 双账号）只用于档案标注，绝不判 is_mine：
        库主自己发的消息 isSend=1 → is_mine=1（sender 归库主见上个用例）；
        库主账号在别的设备发的、或主人发来的消息 isSend=0 → is_mine=0。
        """
        # is_send=1
        rid = self.db.transform_row("100@chatroom",
                                    _text(1, "我发的", is_send=1))
        self.assertEqual(self._row(rid)["is_mine"], 1)
        # is_send=0 且 sender 是库主 wxid（理论上罕见：另一端发出的）
        # → is_mine=0（is_self 不参与判定）
        rid = self.db.transform_row("100@chatroom",
                                    _text(2, "库主账号别处发的",
                                          sender="wxid_self"))
        self.assertEqual(self._row(rid)["is_mine"], 0)

    def test_is_send_group_no_prefix_sender_is_owner(self):
        """群聊 isSend=1 无前缀消息 → sender_wxid=库主（非群 id）。

        真机冒烟 bug：split_sender 对无前缀 content 兜底成 talker（群 id），
        导致 sender_wxid='10000000001@chatroom'、sender_nickname=群名。
        修复：is_send=1 时 sender 归库主 wxid，四元组按库主查快照。
        """
        # content 无 'wxid:\\n' 前缀（isSend=1 的群消息实拍格式）
        n = _norm(1, 1001, 1, 1, 1700000000001, "100@chatroom",
                  "我直接在群里发的", "")
        rid = self.db.transform_row("100@chatroom", n)
        row = self._row(rid)
        self.assertEqual(row["is_mine"], 1)
        self.assertEqual(row["sender_wxid"], "wxid_self")   # 库主（utype=1）
        # 四元组 = 库主在群里的快照（群昵称S / 陈曦 / 空备注）
        self.assertEqual(row["sender_group_nick"], "群昵称S")
        self.assertEqual(row["sender_nickname"], "陈曦")
        self.assertEqual(row["sender_remark"], "")
        # 绝不是群 id / 群名
        self.assertNotEqual(row["sender_wxid"], "100@chatroom")
        self.assertNotEqual(row["sender_nickname"], "猫猫群")

    def test_is_send_private_no_prefix_sender_is_owner(self):
        """私聊 isSend=1 无前缀消息 → sender_wxid=库主（非对方 talker）。

        私聊 content 本无前缀，split_sender 兜底成 talker（对方）；
        is_send=1 时必须归库主。
        """
        n = _norm(1, 1001, 1, 1, 1700000000001, "wxid_friend",
                  "我私聊发的", "")
        rid = self.db.transform_row("wxid_friend", n)
        row = self._row(rid)
        self.assertEqual(row["is_mine"], 1)
        self.assertEqual(row["sender_wxid"], "wxid_self")   # 库主
        self.assertEqual(row["sender_nickname"], "陈曦")
        self.assertEqual(row["sender_remark"], "")
        self.assertNotEqual(row["sender_wxid"], "wxid_friend")

    def test_is_send_group_with_prefix_still_owner(self):
        """群聊 isSend=1 即使 content 意外带前缀，也归库主（isSend 优先）。"""
        n = _norm(1, 1001, 1, 1, 1700000000001, "100@chatroom",
                  "wxid_friend:\n带前缀的我发的", "")
        rid = self.db.transform_row("100@chatroom", n)
        row = self._row(rid)
        self.assertEqual(row["is_mine"], 1)
        self.assertEqual(row["sender_wxid"], "wxid_self")
        self.assertEqual(row["sender_group_nick"], "群昵称S")

    def test_self_wxid_received_msg_keeps_sender(self):
        """主人（SELF_WXIDS 另一账号）在群里发的消息（isSend=0）：

        sender_wxid 保持前缀拆出的主人 wxid，is_mine=0（is_send 才是唯一
        判据——主人的消息对本机是收到的），四元组是主人的快照，
        不被库主归并。users.is_self=1 仅档案标注。
        """
        # 构造：identity 里有主人（type=3 陌生人，但在 SELF_WXIDS）
        conn = sqlite3.connect(os.path.join(self._dir, "mirror.db"))
        conn.execute("INSERT INTO rcontact VALUES (?,?,?,?,?)",
                     ("wxid_ownerplaceholder", "", "主人", "", 3))
        rd = build_roomdata([
            ("wxid_self", "群昵称S"),
            ("wxid_friend", "群昵称F"),
            ("wxid_stranger", "群昵称Str"),
            ("wxid_ownerplaceholder", "主人的群昵称"),
        ])
        conn.execute("UPDATE chatroom SET roomdata=? WHERE chatroomname=?",
                     (rd, "100@chatroom"))
        conn.commit()
        conn.close()
        self.identity.load(os.path.join(self._dir, "mirror.db"))
        self.db.sync_identity(self.identity)

        n = _norm(1, 1001, 1, 0, 1700000000001, "100@chatroom",
                  "wxid_ownerplaceholder:\n主人发的", "")
        rid = self.db.transform_row("100@chatroom", n)
        row = self._row(rid)
        # 真机冒烟 bug 修正：is_self 绝不判 is_mine——主人发的对本机是收到的
        self.assertEqual(row["is_mine"], 0)
        self.assertEqual(row["sender_wxid"], "wxid_ownerplaceholder")
        self.assertEqual(row["sender_group_nick"], "主人的群昵称")
        self.assertEqual(row["sender_nickname"], "主人")
        # 档案标注保留：users.is_self=1
        urow = self.db.conn.execute(
            "SELECT is_self FROM users WHERE wxid='wxid_ownerplaceholder'"
        ).fetchone()
        self.assertEqual(urow["is_self"], 1)

    def test_session_created_on_first_transform(self):
        """sessions 行首次 transform 创建；kind 判定正确。"""
        self.db.transform_row("100@chatroom", _text(1))
        self.db.transform_row("wxid_friend", _text(2, talker="wxid_friend"))
        self.db.transform_row("wxid_mp",
                              _text(3, talker="wxid_mp"))
        self.db.transform_row("wxid_sys",
                              _text(4, talker="wxid_sys"))
        rows = {r["talker"]: r for r in self.db.conn.execute(
            "SELECT * FROM sessions").fetchall()}
        self.assertEqual(rows["100@chatroom"]["kind"], "chatroom")
        self.assertEqual(rows["100@chatroom"]["name"], "猫猫群")
        self.assertEqual(rows["wxid_friend"]["kind"], "private")
        self.assertEqual(rows["wxid_friend"]["name"], "备注名")
        self.assertEqual(rows["wxid_mp"]["kind"], "official")
        self.assertEqual(rows["wxid_sys"]["kind"], "system")

    def test_seq_continuous_and_cursor(self):
        """seq 会话内连续；msg_cursor 跟随。"""
        for i in range(1, 4):
            self.db.transform_row("100@chatroom", _text(i))
        self.assertEqual(self.db.get_seq_cursor("100@chatroom"), 3)
        seqs = [r["seq"] for r in self.db.conn.execute(
            "SELECT seq FROM messages WHERE talker='100@chatroom'"
            " ORDER BY seq").fetchall()]
        self.assertEqual(seqs, [1, 2, 3])
        # session_name 查询
        self.assertEqual(self.db.session_name("100@chatroom"), "猫猫群")

    def test_skip_returns_none(self):
        """kind==skip → None，不入库。"""
        n = _norm(1, 100, 1, 2, 1700000000000, "100@chatroom",
                  "wxid_friend:\n发送中", "")
        self.assertIsNone(self.db.transform_row("100@chatroom", n))
        self.assertEqual(self.db.stats()["messages"], 0)

    def test_image_img_idx_and_thumb_md5(self):
        """image：img_idx 递增；thumb_md5 入 extra_json；thumb_path 留空。"""
        rid1 = self.db.transform_row("100@chatroom", _image(1, thumb="a" * 32))
        rid2 = self.db.transform_row("100@chatroom", _image(2, thumb="c" * 32))
        r1, r2 = self._row(rid1), self._row(rid2)
        self.assertEqual(r1["img_idx"], 1)
        self.assertEqual(r2["img_idx"], 2)
        self.assertEqual(r1["thumb_path"], "")
        self.assertEqual(r1["fetch_status"], "")
        extra1 = json.loads(r1["extra_json"])
        self.assertEqual(extra1["thumb_md5"], "a" * 32)
        self.assertEqual(extra1["md5"], "b" * 32)
        # 非图片 img_idx=0
        rid3 = self.db.transform_row("100@chatroom", _text(3))
        self.assertEqual(self._row(rid3)["img_idx"], 0)
        # 会话 img_cursor 水位
        srow = self.db.conn.execute(
            "SELECT img_cursor FROM sessions WHERE talker='100@chatroom'"
        ).fetchone()
        self.assertEqual(srow["img_cursor"], 2)

    def test_quote_ref_msg_id_hit_and_miss(self):
        """quote：ref_msg_id 物化命中与 miss。"""
        # 先有一条被引消息（msg_svr_id=2000）
        rid_ref = self.db.transform_row(
            "100@chatroom", _text(1, "被引原文", msg_svr_id=2000))
        # 引用命中
        rid_hit = self.db.transform_row("100@chatroom",
                                        _quote(2, 2000))
        extra = json.loads(self._row(rid_hit)["extra_json"])
        self.assertEqual(extra["ref_msg_id"], rid_ref)
        self.assertEqual(extra["ref_svrid"], "2000")
        # 引用 miss（svrid 不存在）→ None 存 extra
        rid_miss = self.db.transform_row("100@chatroom",
                                         _quote(3, 999999))
        extra = json.loads(self._row(rid_miss)["extra_json"])
        self.assertIsNone(extra["ref_msg_id"])

    def test_idempotent_replay(self):
        """同 wx_msg_id 重放：不重复、seq 不推进。"""
        n = _text(1, "第一条")
        rid1 = self.db.transform_row("100@chatroom", n)
        rid2 = self.db.transform_row("100@chatroom", n)
        self.assertEqual(rid1, rid2)
        cnt = self.db.conn.execute(
            "SELECT COUNT(*) c FROM messages WHERE talker='100@chatroom'"
        ).fetchone()["c"]
        self.assertEqual(cnt, 1)
        self.assertEqual(self.db.get_seq_cursor("100@chatroom"), 1)
        # 下一条 seq 接续
        rid3 = self.db.transform_row("100@chatroom", _text(2, "第二条"))
        self.assertEqual(self._row(rid3)["seq"], 2)

    def test_batch_transaction_and_stats(self):
        """transform_batch：单事务批量 + 统计正确 + skip 过滤。"""
        rows = [
            _text(1, "一"),
            _text(2, "二"),
            _norm(3, 1003, 1, 2, 1700000000003, "100@chatroom",
                  "wxid_friend:\n发送中", ""),   # skip
            _image(4, thumb="d" * 32),
            _text(5, "五"),
        ]
        stats = self.db.transform_batch("100@chatroom", rows)
        self.assertEqual(stats["total"], 5)
        self.assertEqual(stats["skipped"], 1)
        self.assertEqual(stats["inserted"], 4)
        self.assertEqual(len(stats["ids"]), 4)
        seqs = [r["seq"] for r in self.db.conn.execute(
            "SELECT seq FROM messages WHERE talker='100@chatroom'"
            " ORDER BY seq").fetchall()]
        self.assertEqual(seqs, [1, 2, 3, 4])
        # img_idx 在批内递增
        img_row = self.db.conn.execute(
            "SELECT img_idx FROM messages WHERE kind='image'").fetchone()
        self.assertEqual(img_row["img_idx"], 1)

    def test_batch_replay_no_duplicate(self):
        """整批重放：inserted=0，行数不变。"""
        rows = [_text(i, f"第{i}条") for i in range(1, 4)]
        s1 = self.db.transform_batch("100@chatroom", rows)
        self.assertEqual(s1["inserted"], 3)
        s2 = self.db.transform_batch("100@chatroom", rows)
        self.assertEqual(s2["inserted"], 0)
        cnt = self.db.conn.execute(
            "SELECT COUNT(*) c FROM messages").fetchone()["c"]
        self.assertEqual(cnt, 3)

    def test_emoji_link_system_kinds(self):
        """emoji/link/system 落库 kind/text/extra 正确。"""
        rid = self.db.transform_row("100@chatroom", _norm(
            1, 1001, 47, 0, 1700000000001, "100@chatroom",
            'wxid_friend:\n<msg><emoji md5="aabbccddeeff00112233445566778899"'
            ' len="5"/></msg>', ""))
        row = self._row(rid)
        self.assertEqual(row["kind"], "emoji")
        self.assertEqual(json.loads(row["extra_json"])["md5"],
                         "aabbccddeeff00112233445566778899")

        rid = self.db.transform_row("100@chatroom", _norm(
            2, 1002, 49, 0, 1700000000002, "100@chatroom",
            'wxid_friend:\n<msg><appmsg><type>5</type><title>文章</title>'
            '<url>https://example.com</url><des>摘要</des>'
            '<sourcedisplayname>公众号</sourcedisplayname></appmsg></msg>', ""))
        row = self._row(rid)
        self.assertEqual(row["kind"], "link")
        self.assertEqual(row["text"], "文章")
        extra = json.loads(row["extra_json"])
        self.assertEqual(extra["url"], "https://example.com")
        self.assertEqual(extra["source"], "公众号")

        rid = self.db.transform_row("100@chatroom", _norm(
            3, 1003, 10000, 0, 1700000000003, "100@chatroom",
            "wxid_friend:\n邀请 wxid_stranger 加入群聊", ""))
        row = self._row(rid)
        self.assertEqual(row["kind"], "system")
        self.assertIn("邀请", row["text"])


# ================================================================ harvest_thumbs 测试
class FakeAdb:
    """模拟 AdbDevice：shell/pull 全部本地文件操作，模拟设备 image2 目录。

    device_files: {设备相对路径: 字节内容}。pull 时从 device_dir 拷贝。
    """

    def __init__(self, device_dir, existing=None):
        self.device_dir = device_dir
        self.existing = set(existing or [])   # 设备上存在的文件（相对 device_dir）
        self.shell_calls = []
        self.pulled = []

    def shell(self, cmd):
        self.shell_calls.append(cmd)
        return ""

    def pull(self, remote, local):
        # remote 形如 /data/local/tmp/dsh_dbchain_thumb/th_<md5>
        name = remote.split("/")[-1]
        self.pulled.append((remote, local))
        # 在假设备目录（image2/<m0>/<m1>/）下按文件名找
        src = None
        for root, _dirs, files in os.walk(self.device_dir):
            if name in files:
                src = os.path.join(root, name)
                break
        if src is not None and name in self.existing:
            os.makedirs(os.path.dirname(local), exist_ok=True)
            with open(src, "rb") as f, open(local, "wb") as g:
                g.write(f.read())


class HarvestThumbsTest(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.mkdtemp(prefix="agentdb_harvest_")
        self.db_path = os.path.join(self._dir, "agent.db")
        self.workspace = self._dir
        self.identity = make_identity_db(os.path.join(self._dir, "mirror.db"))
        self.db = AgentDB(self.db_path)
        self.db.sync_identity(self.identity)
        # 设备侧假目录：image2/<m0>/<m1>/th_<md5>
        self.dev_dir = os.path.join(self._dir, "dev_image2")

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self._dir, ignore_errors=True)

    def _make_device_file(self, thumb_md5, content=b"\xff\xd8\xffjpg"):
        """在假设备目录放一个 th_<md5> 文件。"""
        d = os.path.join(self.dev_dir, thumb_md5[0:2], thumb_md5[2:4])
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, f"th_{thumb_md5}"), "wb") as f:
            f.write(content)

    def test_harvest_ok_and_missing(self):
        """落盘路径正确 + fetch_status 更新 + 缺文件跳过。"""
        # 两条图片消息：md5_a 设备有，md5_b 设备没有
        md5_a = "aa" * 16
        md5_b = "bb" * 16
        self.db.transform_row("100@chatroom", _image(1, thumb=md5_a))
        self.db.transform_row("100@chatroom", _image(2, thumb=md5_b))
        self._make_device_file(md5_a)

        adb = FakeAdb(self.dev_dir, existing={f"th_{md5_a}"})
        stats = self.db.harvest_thumbs(adb, "acct_test",
                                       workspace=self.workspace)
        self.assertEqual(stats["total"], 2)
        self.assertEqual(stats["ok"], 1)
        self.assertEqual(stats["missing"], 1)

        # 落盘路径：workspace/agentdb/thumbs/<talker>/<img_idx>_th_<md5>.jpg
        row_a = self.db.conn.execute(
            "SELECT * FROM messages WHERE img_idx=1").fetchone()
        expect = os.path.join(
            "agentdb", "thumbs", "100@chatroom", f"1_th_{md5_a}.jpg")
        self.assertEqual(row_a["thumb_path"], expect)
        self.assertEqual(row_a["fetch_status"], "thumb_ok")
        self.assertTrue(os.path.exists(
            os.path.join(self.workspace, row_a["thumb_path"])))

        # 缺文件的行：thumb_path 仍空，fetch_status='thumb_missing'
        # （W9/R3 P1：落状态才不会被头部永久缺失行饿死；显式重试用
        #  harvest_thumbs(..., retry_missing=True)）
        row_b = self.db.conn.execute(
            "SELECT * FROM messages WHERE img_idx=2").fetchone()
        self.assertEqual(row_b["thumb_path"], "")
        self.assertEqual(row_b["fetch_status"], "thumb_missing")

    def test_harvest_limit(self):
        """limit>0 限量（增量用）。"""
        md5s = [f"{i:02x}" * 16 for i in range(3)]
        for i, m in enumerate(md5s, 1):
            self.db.transform_row("100@chatroom", _image(i, thumb=m))
            self._make_device_file(m)
        adb = FakeAdb(self.dev_dir,
                      existing={f"th_{m}" for m in md5s})
        stats = self.db.harvest_thumbs(adb, "acct", limit=2,
                                       workspace=self.workspace)
        self.assertEqual(stats["ok"], 2)
        # 第三条未处理
        row = self.db.conn.execute(
            "SELECT fetch_status FROM messages WHERE img_idx=3").fetchone()
        self.assertEqual(row["fetch_status"], "")

    def test_harvest_replay_skips_done(self):
        """已落盘（thumb_path 非空）的行不再扫。"""
        md5_a = "aa" * 16
        self.db.transform_row("100@chatroom", _image(1, thumb=md5_a))
        self._make_device_file(md5_a)
        adb = FakeAdb(self.dev_dir, existing={f"th_{md5_a}"})
        self.db.harvest_thumbs(adb, "acct", workspace=self.workspace)
        # 第二次：total=0（没有 thumb_path='' 的行）
        adb2 = FakeAdb(self.dev_dir, existing={f"th_{md5_a}"})
        stats = self.db.harvest_thumbs(adb2, "acct", workspace=self.workspace)
        self.assertEqual(stats["total"], 0)
        self.assertEqual(adb2.pulled, [])


if __name__ == "__main__":
    unittest.main()
