# -*- coding: utf-8 -*-
"""test_dbchain_p1.py — dbchain P1 单测（normalize + store + ingest，不触真机）。

覆盖：
- normalize：真实样本集（群文本/私聊文本/quote/link/image/emoji/红包/系统/placeholder）
- store：tmp_path 建 chatlog schema（复用 message_log.connect），验证幂等、
  改名不新建 session、撞名加后缀、seq 连续性、mentions 检测
- ingest：FakeMirror + 真 IdentityBook（tmp 假库）端到端：
  poll_once → chatlog 有行 → dbchain_msgs 侧表有映射 → sync_version 增加 →
  回调收到 LogUpdated
"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.interaction.dbchain import normalize, store, ingest
from src.interaction.dbchain.normalize import normalize_row, is_official
from src.interaction.dbchain.identity import IdentityBook
from src.interaction.dbchain.ingest import DbchainIngest
from src.interaction.msglog import message_log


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


def make_chatlog_conn(path):
    """走 message_log.connect 同一路径建 chatlog schema。"""
    conn = message_log.connect(path)
    store.init_dbchain_tables(conn)
    return conn


# ================================================================ normalize 测试
class NormalizeTest(unittest.TestCase):
    def test_group_text(self):
        """群文本：拆 sender 前缀。"""
        r = normalize_row(1, 100, 1, 0, 1700000000000,
                          "100@chatroom", "wxid_friend:\n大家好", "")
        self.assertEqual(r["kind"], "text")
        self.assertEqual(r["sender_wxid"], "wxid_friend")
        self.assertEqual(r["text"], "大家好")
        self.assertEqual(r["is_send"], 0)

    def test_private_text(self):
        """私聊文本：不拆前缀。"""
        r = normalize_row(2, 101, 1, 0, 1700000000000,
                          "wxid_friend", "直接正文", "")
        self.assertEqual(r["kind"], "text")
        self.assertEqual(r["sender_wxid"], "wxid_friend")
        self.assertEqual(r["text"], "直接正文")

    def test_self_send(self):
        """isSend=1 → is_send=1。"""
        r = normalize_row(3, 102, 1, 1, 1700000000000,
                          "wxid_friend", "我发的", "")
        self.assertEqual(r["is_send"], 1)

    def test_skip_sending(self):
        """isSend=2 → skip。"""
        r = normalize_row(4, 103, 1, 2, 1700000000000,
                          "wxid_friend", "发送中", "")
        self.assertEqual(r["kind"], "skip")

    def test_quote(self):
        """引用：提取 ref_svrid/ref_name/ref_content。"""
        content = (
            '<msg><appmsg><type>57</type><title>引用评论</title>'
            '<refermsg><svrid>123456789</svrid>'
            '<displayname>主人</displayname><content>被引用的消息</content>'
            '<type>1</type></refermsg></appmsg></msg>'
        )
        r = normalize_row(5, 104, 49, 0, 1700000000000,
                          "100@chatroom", "wxid_friend:\n" + content, "")
        self.assertEqual(r["kind"], "quote")
        self.assertEqual(r["text"], "引用评论")
        self.assertEqual(r["extra"]["ref_svrid"], "123456789")
        self.assertEqual(r["extra"]["ref_name"], "主人")
        self.assertEqual(r["extra"]["ref_content"], "被引用的消息")

    def test_link(self):
        """链接：提取 url/title。"""
        content = (
            '<msg><appmsg><type>5</type><title>文章标题</title>'
            '<url>https://example.com/article</url>'
            '<des>摘要</des><sourcedisplayname>公众号</sourcedisplayname>'
            '</appmsg></msg>'
        )
        r = normalize_row(6, 105, 49, 0, 1700000000000,
                          "100@chatroom", "wxid_friend:\n" + content, "")
        self.assertEqual(r["kind"], "link")
        self.assertEqual(r["text"], "文章标题")
        self.assertEqual(r["extra"]["url"], "https://example.com/article")
        self.assertEqual(r["extra"]["source"], "公众号")

    def test_image(self):
        """图片：提取 md5/aeskey/thumb_md5。"""
        content = (
            '<msg><img md5="abcdef1234567890abcdef1234567890"'
            ' aeskey="aeskey123" length="1024"/></msg>'
        )
        r = normalize_row(7, 106, 3, 0, 1700000000000,
                          "100@chatroom", "wxid_friend:\n" + content,
                          "THUMBNAIL_DIRPATH://th_thumbmd5123")
        self.assertEqual(r["kind"], "image")
        self.assertEqual(r["extra"]["md5"], "abcdef1234567890abcdef1234567890")
        self.assertEqual(r["extra"]["aeskey"], "aeskey123")
        self.assertEqual(r["extra"]["size"], 1024)
        self.assertEqual(r["extra"]["thumb_md5"], "thumbmd5123")

    def test_emoji(self):
        """表情：提取 md5。"""
        content = '<msg><emoji md5="aabbccddeeff00112233445566778899" len="5"/></msg>'
        r = normalize_row(8, 107, 47, 0, 1700000000000,
                          "100@chatroom", "wxid_friend:\n" + content, "")
        self.assertEqual(r["kind"], "emoji")
        self.assertEqual(r["extra"]["md5"], "aabbccddeeff00112233445566778899")

    def test_redpacket(self):
        """红包：wcpayinfo 识别。"""
        content = (
            '<msg><appmsg><type>2001</type><title>微信红包</title>'
            '<wcpayinfo></wcpayinfo></appmsg></msg>'
        )
        r = normalize_row(9, 108, 49, 0, 1700000000000,
                          "100@chatroom", "wxid_friend:\n" + content, "")
        self.assertEqual(r["kind"], "redpacket")

    def test_system(self):
        """系统消息：10000 类型。"""
        r = normalize_row(10, 109, 10000, 0, 1700000000000,
                          "100@chatroom", "wxid_friend:\n邀请 wxid_stranger 加入群聊", "")
        self.assertEqual(r["kind"], "system")
        self.assertIn("邀请", r["text"])

    def test_placeholder(self):
        """占位卡：appmsg 62。"""
        content = '<msg><appmsg><type>62</type><title>当前版本不支持展示</title></appmsg></msg>'
        r = normalize_row(11, 110, 49, 0, 1700000000000,
                          "100@chatroom", "wxid_friend:\n" + content, "")
        self.assertEqual(r["kind"], "placeholder")

    def test_is_official(self):
        self.assertTrue(is_official("gh_abc123"))
        self.assertTrue(is_official("filehelper"))
        self.assertFalse(is_official("wxid_friend"))
        self.assertFalse(is_official("100@chatroom"))


# ================================================================ store 测试
class StoreTest(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.mkdtemp(prefix="dbchain_store_")
        self.db_path = os.path.join(self._dir, "chatlog.db")
        self.conn = make_chatlog_conn(self.db_path)
        self.identity = make_identity_db(os.path.join(self._dir, "mirror.db"))

    def tearDown(self):
        self.conn.close()
        import shutil
        shutil.rmtree(self._dir, ignore_errors=True)

    def _make_msg(self, msg_id=1, kind="text", text="你好",
                  sender_wxid="wxid_friend", is_send=0,
                  create_time=1700000000000, extra=None):
        return {
            "msg_id": msg_id, "msg_svr_id": 1000 + msg_id,
            "talker": "100@chatroom",
            "sender_wxid": sender_wxid,
            "is_send": is_send,
            "create_time": create_time,
            "kind": kind, "text": text,
            "extra": extra or {},
        }

    def test_insert_and_idempotent(self):
        """同一批消息重复插入不产生重复行。"""
        msgs = [self._make_msg(1, text="第一条"),
                self._make_msg(2, text="第二条")]
        sid, is_new = store.resolve_session(self.conn, self.identity, "100@chatroom")
        self.assertTrue(is_new)

        ids1 = store.insert_normalized(self.conn, sid, self.identity,
                                       "100@chatroom", msgs, owner_nick="陈曦")
        self.assertEqual(len(ids1), 2)

        # 重复插入（同 msg_id 列表）→ dbchain_msgs INSERT OR IGNORE 幂等
        ids2 = store.insert_normalized(self.conn, sid, self.identity,
                                       "100@chatroom", msgs, owner_nick="陈曦")
        # seq 递增，但 dbchain_msgs 不重复
        rows = self.conn.execute(
            "SELECT COUNT(*) c FROM dbchain_msgs WHERE talker='100@chatroom'"
        ).fetchone()
        self.assertEqual(rows["c"], 2)

    def test_rename_no_new_session(self):
        """同 wxid 改名：不新建 session，wxid_map 追加历史。"""
        sid1, _ = store.resolve_session(self.conn, self.identity, "100@chatroom")
        # 模拟改名：identity 返回新群名
        self.identity._room_names["100@chatroom"] = "新群名"
        sid2, is_new2 = store.resolve_session(self.conn, self.identity, "100@chatroom")
        self.assertEqual(sid1, sid2)
        self.assertFalse(is_new2)

        # wxid_map 名字历史包含两个名字
        row = self.conn.execute(
            "SELECT names_json FROM wxid_map WHERE wxid='100@chatroom'"
        ).fetchone()
        names = json.loads(row["names_json"])
        self.assertIn("猫猫群", names)
        self.assertIn("新群名", names)

    def test_name_collision_suffix(self):
        """同名不同 wxid：新 session 名加后缀。"""
        # 先建一个私聊 session 叫 "备注名"
        sid1, _ = store.resolve_session(self.conn, self.identity, "wxid_friend")
        # 再来一个 wxid 也叫 "备注名"（构造：让 display_name 返回同名）
        # 直接插入一个 rcontact 同名人
        conn2 = sqlite3.connect(os.path.join(self._dir, "mirror.db"))
        conn2.execute("INSERT INTO rcontact VALUES (?,?,?,?,?)",
                      ("wxid_friend2", "备注名", "另一个", "", 4))
        conn2.commit()
        conn2.close()
        self.identity.load(os.path.join(self._dir, "mirror.db"))

        sid2, _ = store.resolve_session(self.conn, self.identity, "wxid_friend2")
        self.assertNotEqual(sid1, sid2)
        name2 = self.conn.execute(
            "SELECT name FROM sessions WHERE session_id=?", (sid2,)
        ).fetchone()["name"]
        self.assertEqual(name2, "备注名(2)")

    def test_seq_continuity(self):
        """seq 连续递增，latest_seq 更新，earliest_seq 补。"""
        sid, _ = store.resolve_session(self.conn, self.identity, "100@chatroom")
        msgs = [self._make_msg(i, text=f"第{i}条") for i in range(1, 4)]
        store.insert_normalized(self.conn, sid, self.identity,
                                "100@chatroom", msgs, owner_nick="陈曦")

        rows = self.conn.execute(
            "SELECT seq FROM messages WHERE session_id=? ORDER BY seq",
            (sid,)).fetchall()
        seqs = [r["seq"] for r in rows]
        self.assertEqual(seqs, [1, 2, 3])

        srow = self.conn.execute(
            "SELECT latest_seq, earliest_seq FROM sessions WHERE session_id=?",
            (sid,)).fetchone()
        self.assertEqual(srow["latest_seq"], 3)
        self.assertEqual(srow["earliest_seq"], 1)

        # 再插一批
        msgs2 = [self._make_msg(4, text="第四条"),
                 self._make_msg(5, text="第五条")]
        store.insert_normalized(self.conn, sid, self.identity,
                                "100@chatroom", msgs2, owner_nick="陈曦")
        rows2 = self.conn.execute(
            "SELECT seq FROM messages WHERE session_id=? ORDER BY seq",
            (sid,)).fetchall()
        self.assertEqual([r["seq"] for r in rows2], [1, 2, 3, 4, 5])

    def test_mentions_detection(self):
        """text/quote 含 @owner_nick → mentions 记录。"""
        sid, _ = store.resolve_session(self.conn, self.identity, "100@chatroom")
        msgs = [self._make_msg(1, text="@陈曦 看一下"),
                self._make_msg(2, text="没有提及"),
                self._make_msg(3, kind="quote", text="回复 @陈曦",
                               extra={"ref_name": "主人", "ref_content": "原文"})]
        store.insert_normalized(self.conn, sid, self.identity,
                                "100@chatroom", msgs, owner_nick="陈曦")
        rows = self.conn.execute(
            "SELECT content, mentions FROM messages WHERE session_id=? ORDER BY seq",
            (sid,)).fetchall()
        self.assertEqual(rows[0]["mentions"], "陈曦")
        self.assertEqual(rows[1]["mentions"], "")
        self.assertEqual(rows[2]["mentions"], "陈曦")

    def test_content_type_mapping(self):
        """kind → content_type 映射 + 落库文本格式。"""
        sid, _ = store.resolve_session(self.conn, self.identity, "100@chatroom")
        msgs = [
            self._make_msg(1, kind="text", text="纯文本"),
            self._make_msg(2, kind="quote", text="我的评论",
                           extra={"ref_name": "主人", "ref_content": "被引内容"}),
            self._make_msg(3, kind="link", text="标题",
                           extra={"url": "https://example.com"}),
            self._make_msg(4, kind="image"),
            self._make_msg(5, kind="emoji"),
            self._make_msg(6, kind="chathistory"),
            self._make_msg(7, kind="system", text="系统提示"),
            self._make_msg(8, kind="redpacket"),
            self._make_msg(9, kind="file", text="文件名"),
            self._make_msg(10, kind="video"),
            self._make_msg(11, kind="voice"),
            self._make_msg(12, kind="unknown"),
        ]
        store.insert_normalized(self.conn, sid, self.identity,
                                "100@chatroom", msgs, owner_nick="陈曦")
        rows = self.conn.execute(
            "SELECT content_type, content FROM messages WHERE session_id=? ORDER BY seq",
            (sid,)).fetchall()
        expected = [
            ("text", "纯文本"),
            ("quote", "主人:被引内容\n我的评论"),
            ("link", "[链接] https://example.com"),
            ("image", "[图片]"),
            ("sticker", "[表情包]"),
            ("chat_record", "[聊天记录]"),
            ("system", "系统提示"),
            ("multimedia", "[红包]"),
            ("multimedia", "[文件]"),
            ("multimedia", "[视频]"),
            ("multimedia", "[语音]"),
            ("multimedia", "[未知消息]"),
        ]
        for row, (ctype, content) in zip(rows, expected):
            self.assertEqual(row["content_type"], ctype)
            self.assertEqual(row["content"], content)

    def test_sender_display(self):
        """sender 显示名：is_self → 我；群聊用群昵称。"""
        sid, _ = store.resolve_session(self.conn, self.identity, "100@chatroom")
        msgs = [
            self._make_msg(1, text="朋友发的", sender_wxid="wxid_friend"),
            self._make_msg(2, text="自己发的", sender_wxid="wxid_self"),
            self._make_msg(3, text="is_send=1", sender_wxid="wxid_friend", is_send=1),
        ]
        store.insert_normalized(self.conn, sid, self.identity,
                                "100@chatroom", msgs, owner_nick="陈曦")
        rows = self.conn.execute(
            "SELECT sender, is_mine FROM messages WHERE session_id=? ORDER BY seq",
            (sid,)).fetchall()
        self.assertEqual(rows[0]["sender"], "群昵称F")
        self.assertEqual(rows[0]["is_mine"], 0)
        self.assertEqual(rows[1]["sender"], "我")
        self.assertEqual(rows[1]["is_mine"], 1)
        self.assertEqual(rows[2]["sender"], "我")
        self.assertEqual(rows[2]["is_mine"], 1)

    def test_dbchain_msgs_side_table(self):
        """dbchain_msgs 侧表写入 + 幂等。"""
        sid, _ = store.resolve_session(self.conn, self.identity, "100@chatroom")
        msgs = [self._make_msg(1, kind="image", text="",
                               extra={"md5": "abc", "thumb_md5": "th_abc"})]
        ids = store.insert_normalized(self.conn, sid, self.identity,
                                      "100@chatroom", msgs, owner_nick="陈曦")
        self.assertEqual(len(ids), 1)

        row = self.conn.execute(
            "SELECT chatlog_id, wx_msg_id, msg_svr_id, talker, sender_wxid,"
            " kind, extra_json, fetched FROM dbchain_msgs"
        ).fetchone()
        self.assertEqual(row["chatlog_id"], ids[0])
        self.assertEqual(row["wx_msg_id"], 1)
        self.assertEqual(row["msg_svr_id"], 1001)
        self.assertEqual(row["talker"], "100@chatroom")
        self.assertEqual(row["sender_wxid"], "wxid_friend")
        self.assertEqual(row["kind"], "image")
        self.assertEqual(json.loads(row["extra_json"])["thumb_md5"], "th_abc")
        self.assertEqual(row["fetched"], 0)

        # 重复插入：侧表行数不变
        store.insert_normalized(self.conn, sid, self.identity,
                                "100@chatroom", msgs, owner_nick="陈曦")
        cnt = self.conn.execute("SELECT COUNT(*) c FROM dbchain_msgs").fetchone()
        self.assertEqual(cnt["c"], 1)

    def test_replay_batch_returns_zero(self):
        """同批 wx 消息重放 → inserted=0，messages 行数不变。"""
        sid, _ = store.resolve_session(self.conn, self.identity, "100@chatroom")
        msgs = [self._make_msg(i, text=f"第{i}条") for i in range(1, 6)]
        ids1 = store.insert_normalized(self.conn, sid, self.identity,
                                       "100@chatroom", msgs, owner_nick="陈曦")
        self.assertEqual(len(ids1), 5)
        cnt1 = self.conn.execute(
            "SELECT COUNT(*) c FROM messages WHERE session_id=?", (sid,)
        ).fetchone()["c"]
        self.assertEqual(cnt1, 5)

        # 重放同批 → 0 新行
        ids2 = store.insert_normalized(self.conn, sid, self.identity,
                                       "100@chatroom", msgs, owner_nick="陈曦")
        self.assertEqual(len(ids2), 0)
        cnt2 = self.conn.execute(
            "SELECT COUNT(*) c FROM messages WHERE session_id=?", (sid,)
        ).fetchone()["c"]
        self.assertEqual(cnt2, 5)

        # seq 未推进
        srow = self.conn.execute(
            "SELECT latest_seq FROM sessions WHERE session_id=?", (sid,)
        ).fetchone()
        self.assertEqual(srow["latest_seq"], 5)

    def test_first_insert_after_resolve_session_no_transaction_error(self):
        """首次 poll_once 场景：resolve_session 后立即 insert_normalized，
        不应报 cannot start a transaction within a transaction。"""
        # 不预建 wxid_map，直接 resolve + insert（模拟首次 poll_once）
        sid, is_new = store.resolve_session(self.conn, self.identity,
                                            "100@chatroom")
        self.assertTrue(is_new)
        # 此时 conn 不应处于事务中（resolve_session 已 commit）
        self.assertFalse(self.conn.in_transaction)

        msgs = [self._make_msg(1, text="首次消息")]
        ids = store.insert_normalized(self.conn, sid, self.identity,
                                      "100@chatroom", msgs, owner_nick="陈曦")
        self.assertEqual(len(ids), 1)

    def test_is_new_semantics(self):
        """is_new 语义：session 名已存在且未被占用（旧链路建的）→ 复用，
        is_new=False；全新名字 → is_new=True；撞名加后缀 → is_new=True。"""
        # 预建一个 session（模拟旧链路已有 "备注名"）
        old_sid = message_log.get_or_create_session(self.conn, "备注名", False)
        # 新 talker 解析到同名 → 未被 wxid_map 占用 → 直接复用
        sid, is_new = store.resolve_session(self.conn, self.identity,
                                            "wxid_friend")
        self.assertEqual(sid, old_sid)
        self.assertFalse(is_new)

        # 再次 resolve 同一 talker → wxid_map 命中 → is_new=False
        sid2, is_new2 = store.resolve_session(self.conn, self.identity,
                                              "wxid_friend")
        self.assertEqual(sid, sid2)
        self.assertFalse(is_new2)

        # 群聊：全新群名 → is_new=True
        sid3, is_new3 = store.resolve_session(self.conn, self.identity,
                                              "100@chatroom")
        self.assertTrue(is_new3)

    def test_rename_follows_current_display_name(self):
        """改名跟随：wxid_map 命中时当前显示名与 sessions.name 不同 →
        重命名 session（保留 session_id 和历史），名字历史追加。
        （2026-09-08 怨憎会群改名案例：旧名留在 session 上会让
        Navigator 在首页找不到会话）"""
        # 首次 resolve：建立映射（群 100@chatroom → 猫猫群）
        sid, _ = store.resolve_session(self.conn, self.identity, "100@chatroom")
        # 模拟群改名：mirror 里 rcontact 的群昵称改掉
        conn2 = sqlite3.connect(os.path.join(self._dir, "mirror.db"))
        conn2.execute("UPDATE chatroom SET displayname=? WHERE chatroomname=?",
                      ("猫猫群·新名字", "100@chatroom"))
        conn2.commit()
        conn2.close()
        # 重新加载 identity 后再 resolve → 应重命名 session
        self.identity.load(os.path.join(self._dir, "mirror.db"))
        sid2, is_new2 = store.resolve_session(self.conn, self.identity,
                                              "100@chatroom")
        self.assertEqual(sid, sid2)          # 同一 session，历史保留
        self.assertFalse(is_new2)
        row = self.conn.execute("SELECT name FROM sessions WHERE session_id=?",
                                (sid,)).fetchone()
        self.assertEqual(row["name"], "猫猫群·新名字")
        # 名字历史含新旧两名
        mrow = self.conn.execute(
            "SELECT names_json FROM wxid_map WHERE wxid=?",
            ("100@chatroom",)).fetchone()
        import json as _json
        names = _json.loads(mrow["names_json"])
        self.assertIn("猫猫群", names)
        self.assertIn("猫猫群·新名字", names)

    def test_is_new_collision_suffix(self):
        """撞名加后缀场景：后缀名是全新 session → is_new=True。"""
        # 先建一个私聊 session 叫 "备注名" 并占用它
        sid1, _ = store.resolve_session(self.conn, self.identity, "wxid_friend")
        # 再来一个 wxid 也叫 "备注名"（同 display_name）
        conn2 = sqlite3.connect(os.path.join(self._dir, "mirror.db"))
        conn2.execute("INSERT INTO rcontact VALUES (?,?,?,?,?)",
                      ("wxid_friend2", "备注名", "另一个", "", 4))
        conn2.commit()
        conn2.close()
        self.identity.load(os.path.join(self._dir, "mirror.db"))

        sid2, is_new2 = store.resolve_session(self.conn, self.identity,
                                              "wxid_friend2")
        self.assertNotEqual(sid1, sid2)
        self.assertTrue(is_new2)
        name2 = self.conn.execute(
            "SELECT name FROM sessions WHERE session_id=?", (sid2,)
        ).fetchone()["name"]
        self.assertEqual(name2, "备注名(2)")


# ================================================================ ingest 测试
class FakeMirror:
    """模拟 WxMirror：喂固定增量行。"""

    def __init__(self, rows):
        self._rows = rows
        self.poll_count = 0

    def poll_once(self):
        self.poll_count += 1
        return list(self._rows)


class IngestTest(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.mkdtemp(prefix="dbchain_ingest_")
        self.db_path = os.path.join(self._dir, "chatlog.db")
        self.conn = make_chatlog_conn(self.db_path)
        self.identity = make_identity_db(os.path.join(self._dir, "mirror.db"))

    def tearDown(self):
        self.conn.close()
        import shutil
        shutil.rmtree(self._dir, ignore_errors=True)

    def _row(self, msg_id, talker, content, type=1, is_send=0,
             create_time=1700000000000, img_path=""):
        return {"msgId": msg_id, "msgSvrId": 1000 + msg_id, "type": type,
                "isSend": is_send, "createTime": create_time,
                "talker": talker, "content": content, "imgPath": img_path}

    def test_poll_once_end_to_end(self):
        """端到端：poll_once → chatlog 有行 → 侧表有映射 → sync_version 增加 → 回调。"""
        rows = [
            self._row(1, "100@chatroom", "wxid_friend:\n大家好"),
            self._row(2, "100@chatroom", "wxid_friend:\n@陈曦 看一下"),
            self._row(3, "100@chatroom", "wxid_self:\n我回复了", is_send=1),
            self._row(4, "wxid_friend", "私聊消息"),
        ]
        mirror = FakeMirror(rows)
        callbacks = []
        ing = DbchainIngest(
            mirror=mirror, identity=self.identity, conn=self.conn,
            owner_nick="陈曦", ignore_official=True,
            on_log_updated=lambda s, v, m: callbacks.append((s, v, m)),
        )

        stats = ing.poll_once()
        self.assertEqual(stats["polled"], 4)
        self.assertEqual(stats["inserted"], 4)
        self.assertEqual(len(stats["sessions"]), 2)

        # chatlog 有行
        cnt = self.conn.execute("SELECT COUNT(*) c FROM messages").fetchone()
        self.assertEqual(cnt["c"], 4)

        # 侧表有映射
        cnt2 = self.conn.execute("SELECT COUNT(*) c FROM dbchain_msgs").fetchone()
        self.assertEqual(cnt2["c"], 4)

        # sync_version 增加
        versions = self.conn.execute(
            "SELECT name, sync_version FROM sessions").fetchall()
        self.assertEqual(len(versions), 2)
        for v in versions:
            self.assertGreaterEqual(v["sync_version"], 1)

        # 回调收到 LogUpdated
        self.assertEqual(len(callbacks), 2)
        # 群聊回调：mention_hint=True（有 @陈曦）
        group_cbs = [c for c in callbacks if c[0] == "猫猫群"]
        self.assertEqual(len(group_cbs), 1)
        self.assertTrue(group_cbs[0][2])
        # 私聊回调
        priv_cbs = [c for c in callbacks if c[0] == "备注名"]
        self.assertEqual(len(priv_cbs), 1)

        # 再 poll 一轮（无新消息）→ 无回调
        mirror._rows = []
        stats2 = ing.poll_once()
        self.assertEqual(stats2["inserted"], 0)
        self.assertEqual(len(callbacks), 2)

    def test_ignore_official(self):
        """ignore_official=True 时公众号/系统号不入库。"""
        rows = [
            self._row(1, "gh_abc123", "公众号消息"),
            self._row(2, "filehelper", "文件助手消息"),
            self._row(3, "100@chatroom", "wxid_friend:\n正常群消息"),
        ]
        mirror = FakeMirror(rows)
        ing = DbchainIngest(mirror=mirror, identity=self.identity,
                            conn=self.conn, owner_nick="陈曦",
                            ignore_official=True)
        stats = ing.poll_once()
        self.assertEqual(stats["polled"], 3)
        self.assertEqual(stats["inserted"], 1)  # 只有群消息入库
        self.assertEqual(len(stats["sessions"]), 1)

    def test_skip_kind_filtered(self):
        """isSend=2（发送中）被过滤。"""
        rows = [
            self._row(1, "100@chatroom", "wxid_friend:\n发送中", is_send=2),
            self._row(2, "100@chatroom", "wxid_friend:\n正常消息"),
        ]
        mirror = FakeMirror(rows)
        ing = DbchainIngest(mirror=mirror, identity=self.identity,
                            conn=self.conn, owner_nick="陈曦")
        stats = ing.poll_once()
        self.assertEqual(stats["polled"], 2)
        self.assertEqual(stats["inserted"], 1)

    def test_official_not_ignored_when_disabled(self):
        """ignore_official=False 时公众号也入库。"""
        rows = [self._row(1, "gh_abc123", "公众号消息")]
        mirror = FakeMirror(rows)
        ing = DbchainIngest(mirror=mirror, identity=self.identity,
                            conn=self.conn, owner_nick="陈曦",
                            ignore_official=False)
        stats = ing.poll_once()
        self.assertEqual(stats["inserted"], 1)

    def test_poll_once_replay_no_duplicate(self):
        """端到端重放：同批消息第二次 poll inserted=0。"""
        rows = [
            self._row(1, "100@chatroom", "wxid_friend:\n大家好"),
            self._row(2, "100@chatroom", "wxid_friend:\n第二条"),
            self._row(3, "wxid_friend", "私聊消息"),
        ]
        mirror = FakeMirror(rows)
        ing = DbchainIngest(mirror=mirror, identity=self.identity,
                            conn=self.conn, owner_nick="陈曦")
        stats1 = ing.poll_once()
        self.assertEqual(stats1["inserted"], 3)
        cnt1 = self.conn.execute("SELECT COUNT(*) c FROM messages").fetchone()
        self.assertEqual(cnt1["c"], 3)

        # 重放同批
        stats2 = ing.poll_once()
        self.assertEqual(stats2["inserted"], 0)
        cnt2 = self.conn.execute("SELECT COUNT(*) c FROM messages").fetchone()
        self.assertEqual(cnt2["c"], 3)

    def test_poll_once_is_new_flag(self):
        """端到端 is_new：首次 True，重放 False。"""
        rows = [self._row(1, "100@chatroom", "wxid_friend:\n大家好")]
        mirror = FakeMirror(rows)
        ing = DbchainIngest(mirror=mirror, identity=self.identity,
                            conn=self.conn, owner_nick="陈曦")
        stats1 = ing.poll_once()
        self.assertEqual(len(stats1["sessions"]), 1)
        self.assertTrue(stats1["sessions"][0]["is_new"])

        # 重放：is_new=False（wxid_map 命中）
        stats2 = ing.poll_once()
        self.assertEqual(len(stats2["sessions"]), 1)
        self.assertFalse(stats2["sessions"][0]["is_new"])

    def test_poll_once_first_run_no_transaction_error(self):
        """首次 poll_once（空 wxid_map）不应报事务嵌套错误。"""
        rows = [
            self._row(1, "100@chatroom", "wxid_friend:\n大家好"),
            self._row(2, "wxid_friend", "私聊消息"),
        ]
        mirror = FakeMirror(rows)
        ing = DbchainIngest(mirror=mirror, identity=self.identity,
                            conn=self.conn, owner_nick="陈曦")
        stats = ing.poll_once()
        self.assertNotIn("errors", stats)
        self.assertEqual(stats["inserted"], 2)


if __name__ == "__main__":
    unittest.main()
