# -*- coding: utf-8 -*-
"""test_build_memories.py — build_memories.py 纯函数级单测（不联网、不碰真库）。

覆盖 R1 审查的 16 项修复：
- 标签 `显示名(尾号) <wxid>` / 同名消歧 / system / 空 sender
- system prompt 真主人硬锚定 + 指定对象块强制复述尾号
- 解析失败不写文件 / confidence 容错 / gather + 单任务异常隔离
- 私信 seq 去重 / 段头带群名 / 非人类 id 排除
- 链接 title / kind 中文占位 / CHAR_CAP 含 system+名册
- facts id 稳定 / key 白名单 / updated_at 按文件区分 / aliases 去重
- --resume 判据（存在 + facts 非空 + JSON 合法）
"""
import asyncio
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import build_memories as bm   # noqa: E402

MASTER = "wxid_ownerplaceholder"
OTHER_FENGTU = "wxid_friend0002"

SCHEMA = """
CREATE TABLE messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  talker TEXT NOT NULL, seq INTEGER NOT NULL, ts INTEGER NOT NULL DEFAULT 0,
  sender_wxid TEXT NOT NULL DEFAULT '',
  sender_group_nick TEXT NOT NULL DEFAULT '',
  is_mine INTEGER NOT NULL DEFAULT 0,
  kind TEXT NOT NULL, text TEXT NOT NULL DEFAULT '',
  extra_json TEXT NOT NULL DEFAULT '{}');
CREATE TABLE users (
  wxid TEXT PRIMARY KEY, nickname TEXT NOT NULL DEFAULT '',
  remark TEXT NOT NULL DEFAULT '', alias TEXT NOT NULL DEFAULT '',
  utype INTEGER NOT NULL DEFAULT -1, is_self INTEGER NOT NULL DEFAULT 0);
CREATE TABLE chatroom_members (
  talker TEXT NOT NULL, wxid TEXT NOT NULL,
  group_nick TEXT NOT NULL DEFAULT '', PRIMARY KEY (talker, wxid));
CREATE TABLE sessions (
  talker TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL);
CREATE TABLE chatrooms (talker TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '');
"""


def _row(**kw):
    base = {"seq": 1, "ts": 1785000000000, "sender_wxid": "",
            "sender_group_nick": "", "is_mine": 0, "kind": "text",
            "text": "", "extra_json": "{}"}
    base.update(kw)
    return base


def _mkdb(path):
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    db.row_factory = sqlite3.Row
    return db


def _insert(db, talker, seq, sender, kind="text", text="", **kw):
    db.execute(
        "INSERT INTO messages(talker,seq,ts,sender_wxid,sender_group_nick,"
        "is_mine,kind,text,extra_json) VALUES(?,?,?,?,?,?,?,?,?)",
        (talker, seq, kw.get("ts", 1785000000000 + seq * 1000), sender,
         kw.get("sender_group_nick", ""), kw.get("is_mine", 0), kind, text,
         kw.get("extra_json", "{}")))
    db.commit()


# ================================================================ 1 标签
class TestLabel(unittest.TestCase):
    def setUp(self):
        self.users = {MASTER: {"wxid": MASTER, "nickname": "主人", "remark": "",
                               "alias": "WindGraham", "utype": 3, "is_self": 1},
                      OTHER_FENGTU: {"wxid": OTHER_FENGTU, "nickname": "群友丙",
                                     "remark": "", "alias": "", "utype": 4,
                                     "is_self": 0}}
        self.members = {("G@chatroom", MASTER): "user_demo6",
                        ("G@chatroom", OTHER_FENGTU): "主人"}

    def test_label_has_suffix_and_wxid(self):
        ln = bm._render_rows(
            [_row(seq=7, sender_wxid=MASTER, sender_group_nick="user_demo6",
                  text="在吗")], self.users, self.members, "G@chatroom")[0]
        self.assertIn(f"user_demo6({MASTER[-5:]}) <{MASTER}>", ln)
        self.assertTrue(ln.startswith("#7 "))

    def test_same_display_name_diff_wxid(self):
        """同名「主人」两个 wxid → 标签必须可区分（P0 归属错人的根因）。"""
        a = bm._label(_row(sender_wxid=MASTER, sender_group_nick="主人"),
                      self.users, self.members, "G@chatroom")
        b = bm._label(_row(sender_wxid=OTHER_FENGTU, sender_group_nick="主人"),
                      self.users, self.members, "G@chatroom")
        self.assertNotEqual(a, b)
        self.assertIn(f"<{MASTER}>", a)
        self.assertIn(f"<{OTHER_FENGTU}>", b)

    def test_system_and_unknown_labels(self):
        self.assertEqual(bm._label(_row(kind="system", sender_wxid="G@chatroom"),
                                   self.users, self.members, "G@chatroom"),
                         bm.SYSTEM_LABEL)
        self.assertEqual(bm._label(_row(sender_wxid=""),
                                   self.users, self.members, "G@chatroom"),
                         bm.UNKNOWN_LABEL)
        # 群里 sender==群 id 的行（占位/系统）不算人
        self.assertEqual(bm._label(
            _row(kind="placeholder", sender_wxid="G@chatroom"),
            self.users, self.members, "G@chatroom"), bm.SYSTEM_LABEL)

    def test_is_mine_label(self):
        ln = bm._label(_row(is_mine=1, sender_wxid=bm.SELF_WXID),
                       self.users, self.members, "G@chatroom")
        self.assertIn(bm.SELF_WXID, ln)
        self.assertIn("我", ln)


# ================================================================ 2/3 锚定
class TestPromptAnchor(unittest.TestCase):
    def test_system_prompt_master_anchor(self):
        sp = bm.SYSTEM_PROMPT
        self.assertIn(MASTER, sp)
        self.assertIn("主人只有一个", sp)
        self.assertIn("都不是主人", sp)      # 同名主人是别人
        self.assertIn("唯一身份锚", sp)
        self.assertIn("尾号", sp)            # 必须带尾号
        self.assertIn("禁止", sp)

    def test_user_prefix_denies_owner_for_other_wxid(self):
        pre = bm.user_prompt_prefix(OTHER_FENGTU, "群友丙", {}, ["主人"])
        self.assertIn(f"<{OTHER_FENGTU}>", pre)
        self.assertIn(MASTER, pre)
        self.assertIn("不是主人", pre)
        self.assertIn(f"群友丙({OTHER_FENGTU[-5:]})", pre)   # 必须复述尾号

    def test_user_prefix_confirms_owner_for_master(self):
        pre = bm.user_prompt_prefix(MASTER, "主人", {}, ["user_demo6"])
        self.assertIn("唯一的主人", pre)
        self.assertIn(MASTER, pre)
        self.assertNotIn("不是主人", pre)

    def test_group_prefix_and_segment_header_have_group_name(self):
        pre = bm.group_prompt_prefix("G@chatroom", "测试群", "")
        self.assertIn("测试群", pre)
        self.assertIn("G@chatroom", pre)


# ================================================================ 4 解析
class TestParse(unittest.TestCase):
    def test_valid_with_prose_and_fence(self):
        raw = '好的喵\n```json\n{"memories":[{"key":"identity",' \
              '"content":"X 是学生","confidence":0.9}]}\n```'
        mems = bm.parse_memories(raw)
        self.assertEqual(len(mems), 1)
        self.assertEqual(mems[0]["key"], "identity")

    def test_invalid_returns_none(self):
        for raw in ("这不是 JSON", '{"error":"HTTP 500"}', "", None,
                    '{"memories": "not-a-list"}', '{"foo":1}'):
            self.assertIsNone(bm.parse_memories(raw), raw)

    def test_empty_memories_is_valid_empty(self):
        self.assertEqual(bm.parse_memories('{"memories":[]}'), [])

    def test_decide_fail_vs_empty(self):
        self.assertEqual(bm.decide_memories("garbage"), (None, "fail"))
        self.assertEqual(bm.decide_memories({"error": "x"}), (None, "fail"))
        self.assertEqual(bm.decide_memories('{"memories":[]}'), ([], "empty"))
        mems, st = bm.decide_memories('{"memories":[{"content":"a"}]}')
        self.assertEqual(st, "ok")
        self.assertEqual(len(mems), 1)

    def test_truncated_json_salvage(self):
        raw = ('{"memories":[{"key":"topic","content":"第一条","confidence":0.9},'
               '{"key":"topic","content":"第二条","confidence":0.8},'
               '{"key":"topic","content":"被截断的')
        mems, st = bm.decide_memories(raw)
        self.assertEqual(st, "ok")
        self.assertEqual([m["content"] for m in mems], ["第一条", "第二条"])


# ================================================================ 5 容错
class TestConfidence(unittest.TestCase):
    def test_coerce(self):
        self.assertEqual(bm._coerce_conf(None), 0.8)
        self.assertEqual(bm._coerce_conf("high"), 0.8)
        self.assertEqual(bm._coerce_conf("."), 0.8)
        self.assertEqual(bm._coerce_conf(""), 0.8)
        self.assertEqual(bm._coerce_conf(float("nan")), 0.8)
        self.assertEqual(bm._coerce_conf(float("inf")), 0.8)
        self.assertEqual(bm._coerce_conf("0.95"), 0.95)
        self.assertEqual(bm._coerce_conf(2), 1.0)
        self.assertEqual(bm._coerce_conf(-1), 0.0)

    def test_parse_does_not_raise_on_bad_confidence(self):
        raw = ('{"memories":[{"content":"a","confidence":null},'
               '{"content":"b","confidence":"high"},'
               '{"content":"c","confidence":"."}]}')
        mems = bm.parse_memories(raw)
        self.assertEqual([m["confidence"] for m in mems], [0.8, 0.8, 0.8])


# ================================================================ 6/7 材料
class TestMaterial(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = _mkdb(os.path.join(self.tmp.name, "t.db"))
        self.users = {MASTER: {"wxid": MASTER, "nickname": "主人", "remark": "",
                               "alias": "", "utype": 3, "is_self": 1}}
        self.members = {("G@chatroom", MASTER): "user_demo6"}
        self.names = {"G@chatroom": "测试群", MASTER: "主人"}

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_private_dedup_by_seq(self):
        """talker==wxid 的私信已被窗口覆盖 → 不再重复追加。"""
        for i in range(1, 11):
            _insert(self.db, MASTER, i, MASTER, text=f"私信{i}")
        mat = bm.build_user_material(self.db, MASTER, self.users,
                                     self.members, self.names)
        self.assertNotIn("【私信", mat)
        for i in (1, 5, 10):
            self.assertEqual(mat.count(f"#{i} "), 1)

    def test_private_appended_when_not_covered(self):
        """窗口未覆盖的私信仍要追加（且按 seq 去重，不重复窗口段）。"""
        # 私信 1..200：本人只在 #1/#200 说过话 → 窗口只覆盖 1-51 / 150-200
        for i in range(1, 201):
            sender = MASTER if i in (1, 200) else bm.SELF_WXID
            _insert(self.db, MASTER, i, sender, text=f"私信{i}")
        mat = bm.build_user_material(self.db, MASTER, self.users,
                                     self.members, self.names)
        self.assertIn("【私信", mat)
        for i in (1, 52, 149, 200):          # 覆盖的 + 未覆盖的都必须恰好一次
            self.assertEqual(mat.count(f"#{i} "), 1)
        self.assertIn("私信52", mat)          # 未覆盖段落真的带上了

    def test_segment_header_has_group_name(self):
        _insert(self.db, "G@chatroom", 5, MASTER, text="hi")
        mat = bm.build_user_material(self.db, MASTER, self.users,
                                     self.members, self.names)
        self.assertIn("【测试群(G@chatroom) 对话段 #", mat)

    def test_group_material_header_has_group_name(self):
        _insert(self.db, "G@chatroom", 5, MASTER, text="hi")
        mat = bm.build_group_material(self.db, "G@chatroom", self.users,
                                      self.members, self.names)
        self.assertIn("【群聊：测试群(G@chatroom) 共 1 行】", mat)

    def test_link_has_title(self):
        body = bm._render_body(_row(kind="link", text="一篇文章",
                                    extra_json='{"url":"http://x"}'))
        self.assertEqual(body, "[链接] 一篇文章 http://x")
        body2 = bm._render_body(_row(kind="link", text="",
                                     extra_json='{"url":"http://y",'
                                                '"des":"来自某站"}'))
        self.assertEqual(body2, "[链接] 来自某站 http://y")

    def test_kind_placeholders_chinese(self):
        cases = {"image": "[图片]", "emoji": "[表情]", "video": "[视频]",
                 "voice": "[语音]", "redpacket": "[红包]",
                 "chathistory": "[聊天记录]", "location": "[位置]",
                 "card": "[名片]", "miniprogram": "[小程序]",
                 "placeholder": "[不支持的消息]", "unknown": "[不支持的消息]"}
        for kind, want in cases.items():
            self.assertEqual(bm._render_body(_row(kind=kind, text="")), want)
        self.assertEqual(
            bm._render_body(_row(kind="file", text="报告.pdf")),
            "[文件] 报告.pdf")
        # 未知 kind 也不许出现英文 kind 名
        out = bm._render_body(_row(kind="weird_kind", text=""))
        self.assertEqual(out, "[不支持的消息]")

    def test_char_cap_includes_system_and_roster(self):
        """材料 + system + 名册必须一起进预算。"""
        for i in range(1, 60):
            _insert(self.db, "G@chatroom", i, MASTER, text="x" * 200)
        old = bm.CHAR_CAP
        bm.CHAR_CAP = 4000
        try:
            r = bm.Runner(self.db, self.users, self.members, self.names,
                          self.tmp.name, concurrency=1)
            up, total, _ = r.build_prompt("user", MASTER, "主人")
            self.assertLessEqual(total, 4000)
            self.assertIn("【指定对象】", up)
            self.assertGreater(total, 2000)      # 没被过度截断
        finally:
            bm.CHAR_CAP = old

    def test_assemble_prompt_respects_cap(self):
        up, total = bm.assemble_prompt("S" * 100, "P" * 100, "M" * 5000,
                                       cap=1000)
        self.assertLessEqual(total, 1000)
        self.assertTrue(up.startswith("P" * 100))

    def test_default_char_cap(self):
        self.assertEqual(bm.CHAR_CAP, 800_000)


# ================================================================ 8/9 id
class TestHumanFilter(unittest.TestCase):
    def test_non_human(self):
        for wx in ("10000000004@chatroom", "10000000008@chatroom",
                   "gh_25246313036c", "gh_b7175e52a7ab", "notifymessage",
                   "filehelper", "weixin", "mphelper",
                   "25984982387777714@openim", "fake_1785652512544",
                   "gh_8461a5f19696@app"):
            self.assertFalse(bm._is_human_id(wx), wx)

    def test_human_kept(self):
        for wx in ("wxid_ownerplaceholder", "wxid_friend0002",
                   "a28211117", "rijiushengqing735452", "xiaojinzi298909"):
            self.assertTrue(bm._is_human_id(wx), wx)

    def test_official_legacy_id_by_alias(self):
        users = {"a40067909": {"alias": "xxcbwx", "utype": 3}}
        self.assertFalse(bm._is_human_id("a40067909", users))
        self.assertTrue(bm._is_human_id("a40067909", {}))


class TestIds(unittest.TestCase):
    def test_id_stable_and_prefixed(self):
        wx = "wxid_friend0002"
        h = hashlib.sha1(wx.encode()).hexdigest()[:8]
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "u.json")
            mems = [{"key": "identity", "content": "a", "confidence": 0.9}]
            bm.write_user_mem(p, wx, "群友丙", [], mems, {"G"}, 1000.0)
            first = [f["id"] for f in json.load(open(p, encoding="utf-8"))["facts"]]
            bm.write_user_mem(p, wx, "群友丙", [], mems, {"G"}, 2000.0)
            second = [f["id"] for f in json.load(open(p, encoding="utf-8"))["facts"]]
        self.assertEqual(first, [f"u_{h}_1"])
        self.assertEqual(first, second)          # 稳定，不随运行变化
        # 8 个群 id 不再撞 "atroom"
        sids = {f"s_{hashlib.sha1(g.encode()).hexdigest()[:8]}_1"
                for g in ("10000000004@chatroom", "10000000007@chatroom",
                          "10000000002@chatroom", "10000000003@chatroom",
                          "10000000006@chatroom", "10000000008@chatroom",
                          "10000000001@chatroom", "10000000009@chatroom")}
        self.assertEqual(len(sids), 8)

    def test_session_id_prefix(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.json")
            bm.write_session_mem(p, "G@chatroom", "群", [
                {"key": "culture", "content": "x", "confidence": 0.9}], 1.0)
            doc = json.load(open(p, encoding="utf-8"))
        self.assertRegex(doc["facts"][0]["id"], r"^s_[0-9a-f]{8}_1$")


# ================================================================ 10-12 写盘
class TestWrite(unittest.TestCase):
    def test_updated_at_differs_per_file_and_increases_within(self):
        mems = [{"key": "topic", "content": f"c{i}", "confidence": 0.9}
                for i in range(4)]
        with tempfile.TemporaryDirectory() as d:
            p1, p2 = os.path.join(d, "a.json"), os.path.join(d, "b.json")
            bm.write_user_mem(p1, "wxid_a", "A", [], mems, {"s"}, 1000.0)
            bm.write_user_mem(p2, "wxid_b", "B", [], mems, {"s"}, 2000.0)
            d1 = json.load(open(p1, encoding="utf-8"))
            d2 = json.load(open(p2, encoding="utf-8"))
        self.assertNotEqual(d1["updated_at"], d2["updated_at"])
        t1 = [f["updated_at"] for f in d1["facts"]]
        self.assertEqual(t1, sorted(t1))
        self.assertEqual(len(set(t1)), len(t1))   # 同文件内严格递增

    def test_aliases_dedup_sorted(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "u.json")
            bm.write_user_mem(p, "wxid_a", "A",
                              ["主人", "主人", "user_demo6", "user_demo6", ""],
                              [{"key": "general", "content": "x",
                                "confidence": 0.9}], {"s"}, 1.0)
            doc = json.load(open(p, encoding="utf-8"))
        self.assertEqual(doc["aliases"], ["user_demo6", "主人"])

    def test_key_whitelist(self):
        self.assertEqual(bm.norm_key("opinion"), "general")
        self.assertEqual(bm.norm_key("OPINION"), "general")
        self.assertEqual(bm.norm_key(""), "general")
        self.assertEqual(bm.norm_key(None), "general")
        for k in bm.MEM_KEYS:
            self.assertEqual(bm.norm_key(k), k)
        mems = bm.parse_memories(
            '{"memories":[{"key":"opinion","content":"x"}]}')
        self.assertEqual(mems[0]["key"], "general")

    def test_resume_criterion(self):
        with tempfile.TemporaryDirectory() as d:
            empty = os.path.join(d, "empty.json")
            with open(empty, "w", encoding="utf-8") as f:
                json.dump({"user": "x", "facts": []}, f)
            self.assertFalse(bm._is_done(empty))
            bad = os.path.join(d, "bad.json")
            with open(bad, "w", encoding="utf-8") as f:
                f.write("{not json")
            self.assertFalse(bm._is_done(bad))
            good = os.path.join(d, "good.json")
            bm.write_user_mem(good, "wxid_a", "A", [],
                              [{"key": "general", "content": "x",
                                "confidence": 0.9}], {"s"}, 1.0)
            self.assertTrue(bm._is_done(good))
            self.assertFalse(bm._is_done(os.path.join(d, "missing.json")))

    def test_manifest_appends_runs(self):
        with tempfile.TemporaryDirectory() as d:
            bm._append_manifest(d, {"ts": 1, "results": {"ok": 1}})
            bm._append_manifest(d, {"ts": 2, "results": {"ok": 2}})
            doc = json.load(open(os.path.join(d, "build_manifest.json"),
                                 encoding="utf-8"))
        self.assertEqual(len(doc["runs"]), 2)
        self.assertEqual(doc["runs"][0]["ts"], 1)
        self.assertEqual(doc["latest"]["ts"], 2)


# ================================================================ Runner e2e
class TestRunnerIsolation(unittest.TestCase):
    """单任务失败/gather 异常不中断全局，且失败不写文件。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = _mkdb(os.path.join(self.tmp.name, "t.db"))
        self.users = {}
        for wx in ("wxid_good", "wxid_bad", "wxid_boom", "wxid_other"):
            self.users[wx] = {"wxid": wx, "nickname": wx, "remark": "",
                              "alias": "", "utype": 4, "is_self": 0}
        self.members = {("G@chatroom", "wxid_good"): "好人",
                        ("G@chatroom", "wxid_other"): "别人"}
        self.names = {"G@chatroom": "测试群"}
        for i in range(1, 6):
            _insert(self.db, "G@chatroom", i, "wxid_other", text=f"别人的话{i}")
        for wx in ("wxid_good", "wxid_bad", "wxid_boom"):
            for i in range(1, 4):
                _insert(self.db, wx, i, wx, text=f"{wx} 的话{i}")

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def _runner(self):
        return bm.Runner(self.db, self.users, self.members, self.names,
                         self.tmp.name, key="k", concurrency=3, now=5000.0)

    def test_fail_no_write_and_others_ok(self):
        async def fake(session, sem, key, system, user, task_id, retries=4):
            if "bad" in task_id:
                return "这不是 JSON，什么都没有"
            return ('{"memories":[{"key":"opinion","content":"本猫记得",'
                    '"confidence":"high"}]}')

        r = self._runner()
        tasks = [("user", "wxid_good", "好人"), ("user", "wxid_bad", "坏"),
                 ("group", "G@chatroom", "测试群")]
        with mock.patch.object(bm, "call_llm", fake):
            asyncio.run(r.run_tasks(tasks))
        self.assertEqual(r.results["ok"], 2)
        self.assertEqual(len(r.results["fail"]), 1)
        self.assertFalse(os.path.exists(
            os.path.join(self.tmp.name, "users", "wxid_bad.json")))
        self.assertTrue(os.path.exists(
            os.path.join(self.tmp.name, "users", "wxid_good.json")))
        self.assertTrue(os.path.exists(
            os.path.join(self.tmp.name, "sessions", "G@chatroom.json")))
        doc = json.load(open(os.path.join(self.tmp.name, "users",
                                          "wxid_good.json"),
                             encoding="utf-8"))
        self.assertEqual(doc["facts"][0]["key"], "general")     # opinion→general
        self.assertEqual(doc["facts"][0]["confidence"], 0.8)

    def test_gather_return_exceptions(self):
        """Runner.one 自身抛错时，gather 不许炸全局。"""
        orig = bm.Runner.one

        async def boom(self, kind, key_, disp, idx):
            if key_ == "wxid_boom":
                raise RuntimeError("boom")
            return await orig(self, kind, key_, disp, idx)

        async def fake(session, sem, key, system, user, task_id, retries=4):
            return '{"memories":[{"key":"topic","content":"ok"}]}'

        r = self._runner()
        tasks = [("user", "wxid_good", "好人"), ("user", "wxid_boom", "炸")]
        with mock.patch.object(bm, "call_llm", fake), \
                mock.patch.object(bm.Runner, "one", boom):
            asyncio.run(r.run_tasks(tasks))     # 不抛
        self.assertEqual(r.results["ok"], 1)
        self.assertEqual(len(r.results["fail"]), 1)
        self.assertIn("boom", r.results["fail"][0][2])
        self.assertFalse(os.path.exists(
            os.path.join(self.tmp.name, "users", "wxid_boom.json")))

    def test_updated_at_per_task_distinct(self):
        async def fake(session, sem, key, system, user, task_id, retries=4):
            return '{"memories":[{"content":"x","confidence":0.9}]}'

        r = self._runner()
        tasks = [("user", "wxid_good", "好人"), ("user", "wxid_other", "别人")]
        with mock.patch.object(bm, "call_llm", fake):
            asyncio.run(r.run_tasks(tasks))
        a = json.load(open(os.path.join(self.tmp.name, "users",
                                        "wxid_good.json"), encoding="utf-8"))
        b = json.load(open(os.path.join(self.tmp.name, "users",
                                        "wxid_other.json"), encoding="utf-8"))
        self.assertNotEqual(a["updated_at"], b["updated_at"])


# ================================================================ 任务表
class TestTaskTable(unittest.TestCase):
    def test_collect_tasks_excludes_non_human(self):
        with tempfile.TemporaryDirectory() as d:
            db = _mkdb(os.path.join(d, "t.db"))
            db.executemany("INSERT INTO users(wxid,nickname) VALUES(?,?)",
                           [("wxid_real", "真人"), ("gh_abc", "公众号"),
                            ("a40067909", "潇湘晨报")])
            db.execute("UPDATE users SET alias='xxcbwx',utype=3"
                       " WHERE wxid='a40067909'")
            db.execute("INSERT INTO sessions(talker,kind,name)"
                       " VALUES('G@chatroom','chatroom','测试群')")
            db.execute("INSERT INTO sessions(talker,kind,name)"
                       " VALUES('wxid_real','private','真人')")
            for wx in ("wxid_real", "gh_abc", "a40067909",
                       "G@chatroom", "notifymessage"):
                _insert(db, "G@chatroom", hash(wx) % 10000, wx, text="hi")
            db.execute("INSERT INTO chatroom_members(talker,wxid,group_nick)"
                       " VALUES('G@chatroom','wxid_real','真人')")
            db.commit()
            users = {r["wxid"]: dict(r) for r in
                     db.execute("SELECT * FROM users")}
            args = type("A", (), {"users_only": False, "groups_only": False})()
            names, tasks = bm._collect_tasks(db, users, args)
            ids = [t[1] for t in tasks]
            self.assertIn("G@chatroom", ids)
            self.assertIn("wxid_real", ids)
            self.assertNotIn("gh_abc", ids)
            self.assertNotIn("a40067909", ids)
            self.assertNotIn("notifymessage", ids)
            db.close()


# ================================================================ 空回复重试
class _Resp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status = status

    async def json(self):
        return self._payload

    def raise_for_status(self):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _FakeSession:
    def __init__(self, payloads):
        self.payloads = list(payloads)
        self.calls = 0

    def post(self, *a, **k):
        p = self.payloads[min(self.calls, len(self.payloads) - 1)]
        self.calls += 1
        return _Resp(p)


def _payload(content):
    return {"choices": [{"message": {"content": content}}]}


class TestCallLlmRetry(unittest.TestCase):
    """空回复（reasoning 吃满 token / 瞬时抽风）必须重试，不许静默丢。"""

    def test_empty_content_retried(self):
        sess = _FakeSession([_payload(""), _payload('{"memories":[]}')])

        async def fake_sleep(_):
            return None

        with mock.patch.object(bm.asyncio, "sleep", fake_sleep):
            out = asyncio.run(bm.call_llm(sess, asyncio.Semaphore(1),
                                          "k", "s", "u", "t"))
        self.assertEqual(out, '{"memories":[]}')
        self.assertEqual(sess.calls, 2)

    def test_all_empty_returns_error_dict(self):
        sess = _FakeSession([_payload("   ")])

        async def fake_sleep(_):
            return None

        with mock.patch.object(bm.asyncio, "sleep", fake_sleep):
            out = asyncio.run(bm.call_llm(sess, asyncio.Semaphore(1),
                                          "k", "s", "u", "t", retries=2))
        self.assertIsInstance(out, dict)
        self.assertIn("empty content", out["error"])
        self.assertEqual(sess.calls, 2)


if __name__ == "__main__":
    unittest.main()
