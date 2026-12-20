# -*- coding: utf-8 -*-
"""test_proxy_dbchain_prompt.py — proxy prompt 拼接改造回归（P1–P12）。

对应 docs/PROXY_PROMPT_SPEC.md 的 12 项 proxy 改造，逐项一条断言：

P1  injector 按 talker/wxid 直取 + 解除 500 条上限
P2  历史段换 prompt_fmt（#seq / <wxid> / [图#N]）
P3  MemoryStore 落盘键统一 wxid
P4  quote 用结构化 extra.ref_content
P5  link 带标题（prompt_fmt.link_content）
P6  proxy._write_back 走新签名 (talker, seq, content)
P7  policy 对 dict 行也能判定
P8  media_enrich 词表含 multimedia
P9  global.json L0 记忆 pinned 豁免上限
P10 token 预算分层降级
P11 resolve_user 别名冲突拒绝
P12 多模态附图编号用 img_idx
另加 P0：AgentDBReader 显示名 → talker 解析（否则决策层看不见消息）。

全部用 tmp_path 造库/造记忆，不碰生产数据。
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

from src.decision.memory.injector import MemoryInjector
from src.decision.memory.store import MemoryStore
from src.decision.policy.rules import Policy
from src.decision.prompt.builder import ContextBuilder, est_tokens
from src.decision.proxy.tool_executor import ToolExecutor
from src.interaction.dbchain.prompt_fmt import format_history
from src.interaction.dbchain.reader import AgentDBReader
from src.shared.types import Message

_SCHEMA_SQL = """
CREATE TABLE users (
  wxid TEXT PRIMARY KEY, nickname TEXT NOT NULL DEFAULT '',
  remark TEXT NOT NULL DEFAULT '', alias TEXT NOT NULL DEFAULT '',
  utype INTEGER NOT NULL DEFAULT -1, is_self INTEGER NOT NULL DEFAULT 0);
CREATE TABLE chatrooms (talker TEXT PRIMARY KEY,
  name TEXT NOT NULL DEFAULT '');
CREATE TABLE chatroom_members (talker TEXT NOT NULL, wxid TEXT NOT NULL,
  group_nick TEXT NOT NULL DEFAULT '', inviter TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (talker, wxid));
CREATE TABLE sessions (talker TEXT PRIMARY KEY, kind TEXT NOT NULL,
  name TEXT NOT NULL, msg_cursor INTEGER NOT NULL DEFAULT 0,
  img_cursor INTEGER NOT NULL DEFAULT 0);
CREATE TABLE messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT, talker TEXT NOT NULL,
  seq INTEGER NOT NULL, wx_msg_id INTEGER NOT NULL,
  msg_svr_id INTEGER NOT NULL DEFAULT 0, ts INTEGER NOT NULL,
  sender_wxid TEXT NOT NULL DEFAULT '',
  sender_group_nick TEXT NOT NULL DEFAULT '',
  sender_nickname TEXT NOT NULL DEFAULT '',
  sender_remark TEXT NOT NULL DEFAULT '',
  is_mine INTEGER NOT NULL DEFAULT 0, kind TEXT NOT NULL,
  text TEXT NOT NULL DEFAULT '', extra_json TEXT NOT NULL DEFAULT '{}',
  img_idx INTEGER NOT NULL DEFAULT 0, thumb_path TEXT NOT NULL DEFAULT '',
  full_path TEXT NOT NULL DEFAULT '', fetch_status TEXT NOT NULL DEFAULT '',
  UNIQUE (talker, wx_msg_id), UNIQUE (talker, seq));
"""

GROUP = "1000@chatroom"
GROUP_NAME = "测试群"
PRIVATE = "wxid_a"
PRIVATE_NAME = "主人"
OWNER_NICK = "陈曦"
# 毫秒 epoch（AgentDB messages.ts 是 ms；reader 除以 1000 得 ts_hint）。
# 2026-09-09：改成"相对现在"——固定写 10:00 会在当天 16:00 之后被
# decider 的 `reply_max_age_h`（默认 6h）判成超龄，测试到下午就红。
_TS = int((time.time() - 300) * 1000)


def _msg(conn, talker, seq, **kw):
    conn.execute(
        "INSERT INTO messages (talker, seq, wx_msg_id, msg_svr_id, ts,"
        " sender_wxid, sender_group_nick, sender_nickname, sender_remark,"
        " is_mine, kind, text, extra_json, img_idx, thumb_path, full_path,"
        " fetch_status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (talker, seq, 900000 + seq, 700000 + seq, kw.get("ts", _TS + seq * 1000),
         kw.get("wxid", "wxid_b"), kw.get("gnick", "叮咚"),
         kw.get("nick", "叮咚"), "", kw.get("mine", 0),
         kw.get("kind", "text"), kw.get("text", ""),
         json.dumps(kw.get("extra", {}), ensure_ascii=False),
         kw.get("img_idx", 0), kw.get("thumb", ""), kw.get("full", ""), ""))


@pytest.fixture()
def db_path(tmp_path):
    path = str(tmp_path / "agent.db")
    conn = sqlite3.connect(path)
    conn.executescript(_SCHEMA_SQL)
    for row in (("wxid_me", "陈曦", "", "", 1, 1),
                ("wxid_a", "主人", "", "图图", -1, 0),
                ("wxid_b", "叮咚", "", "", -1, 0),
                ("wxid_c", "主人", "", "", -1, 0)):   # 撞名（P11）
        conn.execute("INSERT INTO users (wxid, nickname, remark, alias,"
                     " utype, is_self) VALUES (?,?,?,?,?,?)", row)
    conn.execute("INSERT INTO chatrooms (talker, name) VALUES (?,?)",
                 (GROUP, GROUP_NAME))
    conn.execute("INSERT INTO sessions (talker, kind, name, msg_cursor)"
                 " VALUES (?,?,?,?)", (GROUP, "chatroom", GROUP_NAME, 5))
    conn.execute("INSERT INTO sessions (talker, kind, name, msg_cursor)"
                 " VALUES (?,?,?,?)", (PRIVATE, "private", PRIVATE_NAME, 2))
    conn.execute("INSERT INTO chatroom_members (talker, wxid, group_nick)"
                 " VALUES (?,?,?)", (GROUP, "wxid_b", "叮咚"))
    _msg(conn, GROUP, 1, text="早上好", wxid="wxid_b", gnick="叮咚",
         nick="叮咚")
    _msg(conn, GROUP, 2, text="@陈曦 帮我看下", wxid="wxid_b", gnick="叮咚",
         nick="叮咚")
    _msg(conn, GROUP, 3, kind="quote", text="我也想问", wxid="wxid_b",
         gnick="叮咚", nick="叮咚",
         extra={"ref_msg_id": 1, "ref_name": "叮咚", "ref_content": "早上好"})
    _msg(conn, GROUP, 4, kind="image", img_idx=3, wxid="wxid_b",
         gnick="叮咚", nick="叮咚", extra={"md5": "aaa111", "w": 300, "h": 200},
         thumb="agentdb/thumbs/x/3_th_aaa.jpg")
    _msg(conn, GROUP, 5, kind="link", text="好文章", wxid="wxid_b",
         gnick="叮咚", nick="叮咚",
         extra={"url": "https://example.com/a"})
    _msg(conn, PRIVATE, 1, text="在吗", wxid=PRIVATE, nick=PRIVATE_NAME)
    _msg(conn, PRIVATE, 2, text="看看这个", wxid=PRIVATE, nick=PRIVATE_NAME)
    conn.commit()
    conn.close()
    return path


@pytest.fixture()
def reader(db_path):
    return AgentDBReader(lambda: db_path, owner_nick=OWNER_NICK)


# ================================================================== P0 键解析
class TestReaderKeyResolution:
    def test_display_name_equals_talker(self, reader):
        """LogUpdated.session = 显示名；reader 必须能按显示名取数（P0）。"""
        assert len(reader.get_context(GROUP_NAME, n=10)) == 5
        assert len(reader.get_context(GROUP, n=10)) == 5
        assert reader.resolve_talker(GROUP_NAME) == GROUP
        assert reader.resolve_talker(GROUP) == GROUP
        assert reader.resolve_talker("不存在") == ""
        assert reader.get_context("不存在") == []

    def test_new_since_and_is_group_by_display(self, reader):
        assert len(reader.get_new_since(GROUP_NAME, 3)) == 2
        assert reader.last_is_group(GROUP_NAME) is True
        assert reader.last_is_group(PRIVATE_NAME) is False
        assert reader.get_display_name(GROUP_NAME) == GROUP_NAME

    def test_resolve_wxid_refuses_ambiguous(self, reader):
        assert reader.resolve_wxid("叮咚") == "wxid_b"
        assert reader.resolve_wxid("图图") == "wxid_a"      # alias 命中
        assert reader.resolve_wxid("主人") == ""            # 撞名拒绝
        assert reader.resolve_wxid("wxid_a") == "wxid_a"    # 已是 wxid

    def test_find_message_seq(self, reader):
        assert reader.find_message_seq(GROUP_NAME, "叮咚", "早上好") == (GROUP, 1)
        assert reader.find_message_seq(GROUP_NAME, "叮咚", "不存在的正文") \
            == (GROUP, 0)
        assert reader.find_message_seq("不存在", "叮咚", "早上好") == ("", 0)


# ================================================================== P2/U1/U5/U10
class TestBuilderDbchain:
    def test_history_and_new_and_attachments(self, reader):
        rows = reader.get_context(GROUP_NAME, n=50)
        new = reader.get_new_since(GROUP_NAME, 4)
        b = ContextBuilder()
        msgs = b.build(GROUP_NAME, True, "有人@我", rows, new,
                       talker=GROUP, memory_block="【你是谁】\n- 我是陈曦")
        text = msgs[1]["content"]
        assert f"talker={GROUP}" in text                       # U1
        assert f"[会话: {GROUP_NAME}(群聊) {GROUP}]" in text     # U5 头
        assert "[@我] #2 " in text and "@陈曦 帮我看下" in text   # P2 标记
        assert "叮咚 <wxid_b> : 早上好" in text                  # P2 wxid
        assert "↩回复#1 : 我也想问" in text                       # P4 引用
        assert "[图#3]" in text and "[链接] 好文章 https://example.com/a" \
            in text                                            # P5 标题
        assert "m1 叮咚 <wxid_b> : [链接] 好文章" in text        # U6 同口径
        # U10 附件段（与历史同窗口）
        att = b.render_attachments(rows, max_rows=len(rows))
        assert att.startswith("[附件]") and "图#3 = agentdb/thumbs/x/3_th_aaa.jpg" \
            in att

    def test_legacy_history_bytes_unchanged(self):
        """legacy 行（shared.types.Message）输出必须与改造前逐字节一致。"""
        rows = [Message(session="示例群J", is_group=True, sender="user_demo5",
                        is_mine=False, content="旧消息", content_type="text",
                        seq=1),
                Message(session="示例群J", is_group=True, sender="我",
                        is_mine=True, content="哈哈好的", content_type="text",
                        seq=2)]
        b = ContextBuilder()
        assert b.render_history(rows) == "user_demo5: 旧消息\n我: 好的"
        # legacy 新消息段不做"哈哈"清洗（与改造前一致）
        assert b.render_new_messages(rows) == "m1 user_demo5: 旧消息\nm2 我: 哈哈好的"
        assert b.render_attachments(rows) == ""       # legacy 无附件段
        out = b.build("示例群J", True, "新消息", rows, rows)
        assert "【历史记录】（最近 2 条，[我]=你自己，[@我]=@你的消息）" \
            in out[1]["content"]

    def test_structured_quote_and_link_legacy_rows(self):
        """P4/P5：有 extra 的 legacy 行也走结构化（无 extra 时逐字不变）。"""
        q = Message(session="s", is_group=True, sender="A", is_mine=False,
                    content="A:引用正文\n正文", content_type="quote", seq=1)
        q.extra = {"ref_name": "B", "ref_content": "多行\n引用正文"}
        assert ContextBuilder._render_content(q) == \
            "[引用「B: 多行\n引用正文」] 正文"
        link = Message(session="s", is_group=True, sender="A", is_mine=False,
                       content="[链接] https://x.com", content_type="link",
                       seq=2)
        assert ContextBuilder._render_content(link) == "[链接] https://x.com"
        link.extra = {"url": "https://x.com", "title": "标题"}
        assert ContextBuilder._render_content(link) == "[链接] 标题 https://x.com"

    def test_token_budget_layered(self):
        """P10：超预算先丢已知会话，再裁历史；新消息/会话信息绝不裁。"""
        rows = [Message(session="s", is_group=True, sender=f"人{i}",
                        is_mine=False, content="很长的内容" * 40,
                        content_type="text", seq=i) for i in range(200)]
        b = ContextBuilder()
        big = b.build("s", True, "新消息", rows, [rows[-1]],
                      known_sessions=[("甲", True), ("乙", False)],
                      memory_block="【你是谁】\n" + "\n".join(
                          f"- 记忆{i}" for i in range(200)))
        big_tokens = est_tokens(big[1]["content"])
        assert big_tokens > 20000
        small = b.build("s", True, "新消息", rows, [rows[-1]],
                        known_sessions=[("甲", True), ("乙", False)],
                        memory_block="【你是谁】\n" + "\n".join(
                            f"- 记忆{i}" for i in range(200)),
                        token_budget=2000)
        text = small[1]["content"]
        # 三层降级后必须显著变小（地板行数保留，见 _fit_budget 的 min_*）
        assert est_tokens(text) < big_tokens * 0.2
        assert "已知会话" not in text               # 第一层：丢名单
        assert "历史因长度预算已省略" in text        # 第二层：裁历史
        assert "【新消息】" in text and "【会话信息】" in text
        assert "记忆因长度预算截断" in text          # 第三层：裁记忆

    def test_at_me_marker_can_be_disabled(self, reader):
        rows = reader.get_context(GROUP_NAME, n=50)
        assert "[@我]" in format_history(rows, GROUP_NAME, GROUP, max_rows=0)
        assert "[@我]" not in format_history(rows, GROUP_NAME, GROUP,
                                             max_rows=0, mark_at_me=False)


# ================================================================== P1/U3 注入
class TestInjectorDbchain:
    def _store(self, tmp_path, resolver=None):
        return MemoryStore(root=str(tmp_path / "memory"),
                           id_resolver=resolver)

    def test_three_layers_by_key(self, tmp_path, reader):
        """P1：L0 全量 + 本群按 talker + 在场人按 wxid。"""
        store = self._store(tmp_path)
        store.add("我是陈曦", key="identity", scope="global")
        store.add("本群是测试群", key="culture", scope="session", session=GROUP)
        # source 必须给：注入时会按来源做会话隔离（2026-09-09），
        # 无来源/纯私聊来源的人记忆在群里不再注入
        store.add("叮咚爱睡觉", key="habit", scope="user", user="wxid_b",
                  source=GROUP)
        inj = MemoryInjector(store)
        rows = reader.get_context(GROUP_NAME, n=50)
        block = inj.build_memory_block(GROUP_NAME, True, rows, [],
                                       talker=GROUP)
        assert "【你是谁】" in block and "我是陈曦" in block
        assert f"【本群记忆】（{GROUP_NAME} / {GROUP}）" in block
        assert "本群是测试群" in block
        assert "### 叮咚 <wxid_b>" in block and "叮咚爱睡觉" in block
        assert "【在场人名单】" in block
        # 不存在的会话键不会误命中
        assert inj.build_memory_block(GROUP_NAME, True, rows, [],
                                      talker="nope@chatroom").find("本群是测试群") == -1

    def test_no_500_cap(self, tmp_path, reader):
        """P1：list_scope(limit=0) 不截断（旧实现 hits[:0] 返回空）。"""
        store = self._store(tmp_path)
        # 直接写盘绕过 SESSION_LIMIT 淘汰，专测 list_scope 的截断语义
        path = store._session_path(GROUP)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"facts": [{"id": f"s_x_{i}", "key": "general",
                                  "content": f"群记忆 {i}", "scope": "session",
                                  "source": GROUP, "ts": i, "updated_at": i,
                                  "confidence": 0.9} for i in range(520)]}, f)
        assert len(store.list_scope("session", session=GROUP, limit=0)) == 520
        assert len(store.list_scope("session", session=GROUP)) == 500
        inj = MemoryInjector(store)
        block = inj.build_memory_block(GROUP_NAME, True, [], [], talker=GROUP)
        assert "群记忆 519" in block

    def test_legacy_path_unchanged(self, tmp_path):
        store = self._store(tmp_path)
        store.add("全局记忆", scope="global")
        store.add("示例群J的事", scope="session", session="示例群J")
        store.add("user_demo5 喜欢猫", scope="user", user="user_demo5")
        inj = MemoryInjector(store)
        rows = [Message(session="示例群J", is_group=True, sender="user_demo5",
                        is_mine=False, content="hi", content_type="text")]
        block = inj.build_memory_block("示例群J", True, rows, [])
        assert "【你是谁】" in block and "【当前所在群】" in block
        assert "user_demo5 喜欢猫" in block


# ================================================================== P3/P9/P11
class TestStoreKeys:
    def test_id_resolver_writes_wxid_file(self, tmp_path):
        """P3：运行期写入也按 wxid 落盘，显示名进 display 字段。"""
        store = MemoryStore(root=str(tmp_path / "m"),
                            id_resolver=lambda n: {"叮咚": "wxid_b"}.get(n, ""))
        store.add("叮咚爱睡觉", scope="user", user="叮咚")
        path = tmp_path / "m" / "users" / "wxid_b.json"
        assert path.exists()
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["user"] == "wxid_b" and data["display"] == "叮咚"
        assert store.resolve_user("叮咚")[0] == "wxid_b"
        # 别名也写到同一文件
        store.add_alias("叮咚", "咚咚")
        assert "咚咚" in json.loads(path.read_text(encoding="utf-8"))["aliases"]

    def test_alias_conflict_refused(self, tmp_path):
        """P11：同一别名命中多个用户 → 拒绝召回（宁可不记也不记错人）。"""
        store = MemoryStore(root=str(tmp_path / "m"))
        store.add("a 的事", scope="user", user="甲")
        store.add("b 的事", scope="user", user="乙")
        store.add_alias("甲", "图图")
        store.add_alias("乙", "图图")
        assert store.resolve_user("图图") == (None, None)
        # 无冲突时正常命中
        store.add_alias("甲", "小甲")
        assert store.resolve_user("小甲")[0] == "甲"

    def test_pinned_exempt_from_limit(self, tmp_path, monkeypatch):
        """P9：pinned 条目豁免上限淘汰（L0 人格记忆不会被挤掉）。"""
        import src.decision.memory.store as store_mod
        monkeypatch.setattr(store_mod, "GLOBAL_LIMIT", 3)
        store = MemoryStore(root=str(tmp_path / "m"))
        store.add("我是陈曦", key="identity", scope="global", pinned=True)
        for i in range(10):
            store.add(f"临时记忆 {i}", key="general", scope="global")
        facts = store.list_scope("global", limit=0)
        contents = [f["content"] for f in facts]
        assert "我是陈曦" in contents
        assert len(facts) == 3


# ================================================================== P8/P12
class TestMediaEnrich:
    def test_multimedia_in_image_types(self):
        from src.decision.proxy.media_enrich import IMAGE_TYPES, collect_media
        assert "multimedia" in IMAGE_TYPES
        m = Message(session="s", is_group=True, sender="A", is_mine=False,
                    content="[视频]", content_type="multimedia")
        m.media_path = __file__          # 存在的绝对路径即可
        urls, images = collect_media([], [m])
        assert images and images[0][1] == "A发的媒体"

    def test_dbchain_paths_and_img_idx(self, tmp_path, reader):
        """P8/P12：thumb_path/full_path 生效，编号用 img_idx。"""
        from src.decision.proxy import media_enrich
        rows = reader.get_context(GROUP_NAME, n=50)
        img = [r for r in rows if r.kind == "image"][0]
        # 用真实存在的绝对路径替换相对路径（tmp 文件）
        f = tmp_path / "t.jpg"
        f.write_bytes(b"\xff\xd8\xff")
        img.full_path = str(f)
        urls, images = media_enrich.collect_media([img], [])
        assert images[0][0] == str(f) and images[0][2] == 3
        assert images[0][1] == "叮咚发的图片"

        orig = media_enrich.encode_image_b64
        media_enrich.encode_image_b64 = lambda p, max_px=768: "QUJD"
        try:
            msgs = [{"role": "user", "content": "hi"}]
            out, n = media_enrich.attach_images(msgs, images)
        finally:
            media_enrich.encode_image_b64 = orig
        assert n == 1
        assert out[0]["content"][1]["text"] == "【图#3：叮咚发的图片】"

    def test_attach_images_legacy_numbering(self):
        from src.decision.proxy import media_enrich
        orig = media_enrich.encode_image_b64
        media_enrich.encode_image_b64 = lambda p, max_px=768: "QUJD"
        try:
            out, n = media_enrich.attach_images(
                [{"role": "user", "content": "hi"}],
                [("/tmp/a.jpg", "A发的图片")])
        finally:
            media_enrich.encode_image_b64 = orig
        assert n == 1
        assert out[0]["content"][1]["text"] == "【图1：A发的图片】"


# ================================================================== P6/P7
class _FakeReader:
    def __init__(self, hit):
        self.calls = []
        self._hit = hit

    def find_message_seq(self, session, sender, content):
        return self._hit

    def update_content(self, *args):
        self.calls.append(args)
        return 1


class TestWriteBackAndPolicy:
    def test_write_back_prefers_new_signature(self):
        from src.decision.proxy.proxy import Proxy
        reader = _FakeReader(("1000@chatroom", 7))
        proxy = Proxy.__new__(Proxy)
        proxy._reader = reader
        proxy._write_back("测试群", "叮咚", "旧内容", "富化结果")
        assert reader.calls == [("1000@chatroom", 7, "富化结果")]

    def test_write_back_falls_back_to_old_signature(self):
        from src.decision.proxy.proxy import Proxy
        reader = _FakeReader(("1000@chatroom", 0))
        proxy = Proxy.__new__(Proxy)
        proxy._reader = reader
        proxy._write_back("测试群", "叮咚", "旧内容", "富化结果")
        assert reader.calls == [("测试群", "叮咚", "旧内容", "富化结果")]

    def test_policy_accepts_dict_rows(self, tmp_path):
        """P7：policy 全部走 _get，dict 行不再 AttributeError/静默恒假。"""
        store = Policy.__init__.__globals__["RepliedMentionStore"](
            path=str(tmp_path / "r.json"))
        p = Policy(owner="主人", owner_nick="陈曦", store=store)
        d = {"sender": "叮咚", "content": "@陈曦 在吗", "is_mine": False,
             "mentions": ["陈曦"]}
        assert p.is_at_me(d) is True
        assert p.must_reply("测试群", True, [d]) is True
        assert p.unreplied_mentions("测试群", [d]) == [d]
        p.mark_replied("测试群", d)
        assert p.unreplied_mentions("测试群", [d]) == []


# ================================================================== 端到端组装
class _StubProvider:
    """只记录收到的 messages，返回固定输出（不调网络）。"""

    supports_images = False
    model = "stub"

    def __init__(self, out="<silent/>"):
        self._out = out
        self.calls = []

    def chat_full(self, messages):
        self.calls.append(messages)
        return self._out, ""

    def chat(self, messages):
        self.calls.append(messages)
        return self._out

    def cache_stats(self):
        return {}

    def set_token_limits(self, *a):
        pass


class _StubProviders:
    def __init__(self, provider, goal=""):
        self._p = provider
        self._goal = goal

    def provider_for(self, session):
        return self._p

    def session_options(self, session):
        return {"include_memory": True, "include_history": True,
                "goal": self._goal}

    def mm_provider(self):
        return None

    def extract_provider(self):
        return self._p

    def note_cache(self, provider):
        pass

    def set_provider(self, p):
        self._p = p


class _StubMedia:
    def needs_convert(self, m):
        return False

    def convert_all(self, session, msgs):
        return 0


class _StubTools:
    def exec(self, block, session):
        return "（工具未启用）"


class _StubReader:
    """最小 dbchain reader 契约（含 resolve_talker/resolve_wxid）。"""

    def __init__(self, rows, name, talker):
        self._rows, self._name, self._talker = rows, name, talker

    def resolve_talker(self, session):
        return self._talker

    def resolve_wxid(self, n):
        return {"叮咚": "wxid_b"}.get(n, "")

    def last_is_group(self, session):
        return True

    def get_context(self, session, n=200):
        return list(self._rows)

    def get_new_since(self, session, last_seq):
        return [r for r in self._rows if r.seq > last_seq]

    def known_sessions(self, limit=15):
        return [(self._name, True)]

    def update_content(self, *a):
        return 1


def _decider(tmp_path, reader, providers, memory_root):
    from src.decision.memory.store import MemoryStore
    from src.decision.proxy.decider import Decider
    from src.decision.proxy.memory_service import MemoryService
    from src.decision.proxy.tasks import TaskLedger
    import threading

    svc = MemoryService(extract_provider_fn=lambda: None,
                        push_fn=lambda ev: None, clock=time.time)
    # 隔离：记忆读写落在 tmp（绝不碰生产 workspace/memory）
    svc._store_inst = MemoryStore(root=str(memory_root))
    return Decider(
        reader=reader, submit_bundle=lambda s, x: type(
            "R", (), {"ok": True})(), builder=ContextBuilder(),
        policy=Policy(owner="", owner_nick=OWNER_NICK), media=_StubMedia(),
        ledger=TaskLedger(str(tmp_path / "tasks")),
        providers=providers, memory_svc=svc, tools=_StubTools(), cli=None,
        search_feedback={}, clock=time.time,
        rt=lambda k, d=None: {"prompt_attach_images": False}.get(k, d),
        sem=threading.Semaphore(1), session_lock_fn=lambda s: threading.Lock(),
        push_event=lambda ev: None, journal_fn=lambda *a, **k: None,
        clip_fn=lambda t, limit=0: t,
        watermarks_path=str(tmp_path / "wm.json"))


class TestDeciderPromptAssembly:
    def test_full_prompt_has_all_blocks(self, tmp_path, reader):
        """decider 组装：U1 talker / U3 三层记忆 / U5 历史 / U6 新消息 / U10 附件。"""
        from src.decision.memory.store import MemoryStore

        mem_root = tmp_path / "memory"
        store = MemoryStore(root=str(mem_root),
                            id_resolver=reader.resolve_wxid)
        store.add("我是陈曦", key="identity", scope="global")
        store.add("本群是测试群", key="culture", scope="session", session=GROUP)
        store.add("叮咚爱睡觉", key="habit", scope="user", user="wxid_b",
                  source=GROUP)      # 来源=本群，才会被注入（会话隔离）

        rows = reader.get_context(GROUP_NAME, n=50)
        provider = _StubProvider()
        decider = _decider(tmp_path, _StubReader(rows, GROUP_NAME, GROUP),
                           _StubProviders(provider, goal="陪聊"), mem_root)
        decider.decide_session(GROUP_NAME, mention_hint=True)

        assert provider.calls, "decider 必须调用 LLM"
        user = [m for m in provider.calls[0] if m["role"] == "user"][0]["content"]
        assert f"talker={GROUP}" in user                     # U1
        assert "【本群目标】\n陪聊" in user                    # U2
        assert "【你是谁】" in user and "我是陈曦" in user      # U3①
        assert "【本群记忆】" in user and "本群是测试群" in user  # U3②
        assert "### 叮咚 <wxid_b>" in user and "叮咚爱睡觉" in user  # U3③
        assert f"[会话: {GROUP_NAME}(群聊) {GROUP}]" in user   # U5
        assert "[@我] #2 " in user                            # U5 @我
        assert "【新消息】" in user and "m1 " in user          # U6
        assert "【执行中的后台任务】" in user                   # U7
        assert "[附件]" in user and "图#3" in user             # U10
        assert user.count("图#3") >= 2, "历史 [图#3] 与附件 图#3 编号必须一致"

    def test_extraction_event_carries_keys(self, tmp_path, reader):
        """P3：后置提取事件带 session_key(talker) + user_map(显示名→wxid)。"""
        from src.decision.proxy.memory_service import MemoryService
        events = []
        svc = MemoryService(extract_provider_fn=lambda: None,
                            push_fn=events.append, clock=time.time)
        rows = reader.get_context(GROUP_NAME, n=50)
        svc.schedule_extraction(GROUP_NAME, rows, rows[-1:], talker=GROUP)
        ev = events[0]
        assert ev["session"] == GROUP_NAME and ev["session_key"] == GROUP
        assert ev["user_map"].get("叮咚") == "wxid_b"


# ================================================================== main 接线
def _tool_block(attrs: str):
    """造一个最小 <tool> 块（ToolExecutor.exec 只读 attrs/tag）。"""
    class _B:
        tag = "tool"
        self_closing = True
        raw_inner = ""
        valid = True
    b = _B()
    b.attrs = f" {attrs}"
    return b


class TestWiring:
    def test_make_memory_id_resolver(self):
        """main._make_memory_id_resolver：dbchain 注入、ocrcv 不注入。"""
        from src.main import _make_memory_id_resolver

        class R:
            def resolve_wxid(self, n):
                return {"叮咚": "wxid_b"}.get(n, "")

        fn = _make_memory_id_resolver(R())
        assert callable(fn) and fn("叮咚") == "wxid_b" and fn("无名") == ""
        assert _make_memory_id_resolver(object()) is None   # legacy reader

    def test_proxy_wires_reader_hooks(self, tmp_path):
        """Proxy 把 reader 的键解析能力接进 memory/工具层。"""
        from src.decision.proxy.proxy import Proxy

        class Rt:
            def get(self, k, d=None):
                return d

        reader = _StubReader([], "测试群", GROUP)
        proxy = Proxy(
            provider=_StubProvider(), reader=reader,
            submit_bundle=lambda s, x: None, runtime=Rt(),
            memory_id_resolver=reader.resolve_wxid,
            watermarks_path=str(tmp_path / "wm.json"),
            tasks_root=str(tmp_path / "tasks"))
        assert proxy._memory_svc._id_resolver("叮咚") == "wxid_b"
        assert proxy._session_key_of("测试群") == GROUP
        assert proxy._user_wxid_of("叮咚") == "wxid_b"
        assert proxy._tools._session_key_fn("测试群") == GROUP
        assert proxy._tools._user_resolver("叮咚") == "wxid_b"

    def test_memory_tool_private_chat_key(self, tmp_path):
        """私聊记忆落盘：显示名 → 会话 talker（wxid），撞名也精确。"""
        from src.decision.proxy.tool_executor import _ResolverMap

        class R:
            def resolve_wxid(self, n):
                return ""          # 撞名场景：reader 也解析不出来

        class Svc:
            class _Tool:
                def run(self, attrs, current_session="", is_group=None,
                        user_map=None, strict=True, auto=False):
                    return f"{user_map.get('主人')}|{current_session}"

            def tool(self):
                return Svc._Tool()

        class Reader:
            def last_is_group(self, s):
                return False

        ex = ToolExecutor(memory_svc=Svc(), reader=Reader(),
                          submit_bundle=lambda *a: None, push_fn=lambda *a: None,
                          clock=time.time, journal_fn=lambda *a, **k: None,
                          clip_fn=lambda t, limit=0: t,
                          session_key_fn=lambda s: "wxid_ownerplaceholder",
                          user_resolver=R().resolve_wxid)
        out = ex.exec(_tool_block('name="memory" op="add" scope="user"'
                                  ' user="主人" content="爱吃辣"'), "主人")
        assert out == "wxid_ownerplaceholder|wxid_ownerplaceholder"
