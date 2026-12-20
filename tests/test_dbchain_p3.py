# -*- coding: utf-8 -*-
"""dbchain P3 测试：locate.py（DB 精确解析引用目标 + B2 弱匹配迭代）+ bundle_sender 集成。

全部用 tmp sqlite 造镜像/ chatlog，不碰真机。

2026-09-08 更新（AGENTDB_DESIGN 块二流程 B）：
- plan_scroll 标记 deprecated，相关测试保留但注释说明测的是旧语义保留
- 新增 weak_match / sender_match / match_bubbles 单元测试
- bundle_sender 集成测试改为验证"OCR 逐屏弱匹配迭代"新流程
"""
import os
import sqlite3
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.interaction.dbchain.locate import (
    DbLocator, LocateTarget, weak_match, sender_match, match_bubbles,
)
from src.interaction.dbchain.identity import IdentityBook

# ---------------------------------------------------------------- 造库工具
GROUP = "12345@chatroom"
FRIEND = "wxid_friend01"
SESSION_GROUP = "测试群"
SESSION_FRIEND = "测试好友"


def _make_mirror(path, rows):
    """rows: (msgId, msgSvrId, type, isSend, createTime, talker, content, imgPath)"""
    conn = sqlite3.connect(path)
    conn.execute("""
        CREATE TABLE message (
            msgId INTEGER PRIMARY KEY, msgSvrId INTEGER, type INTEGER,
            isSend INTEGER, createTime INTEGER, talker TEXT,
            content TEXT, imgPath TEXT
        )""")
    conn.executemany(
        "INSERT INTO message VALUES (?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    conn.close()


def _make_chatlog(path, mappings):
    """mappings: [(wxid, session_name)]，建 sessions + wxid_map 最小 schema。"""
    conn = sqlite3.connect(path)
    conn.execute("""
        CREATE TABLE sessions (
            session_id INTEGER PRIMARY KEY, name TEXT NOT NULL,
            is_group INTEGER DEFAULT 0)""")
    conn.execute("""
        CREATE TABLE wxid_map (
            wxid TEXT PRIMARY KEY, session_id INTEGER, kind TEXT,
            names_json TEXT, created_ts REAL, updated_ts REAL)""")
    for i, (wxid, name) in enumerate(mappings, 1):
        conn.execute("INSERT INTO sessions VALUES (?,?,?)",
                     (i, name, 1 if wxid.endswith("@chatroom") else 0))
        conn.execute(
            "INSERT INTO wxid_map(wxid, session_id, kind, names_json,"
            " created_ts, updated_ts) VALUES (?,?,?, '[]', 0, 0)",
            (wxid, i, "group" if wxid.endswith("@chatroom") else "friend"))
    conn.commit()
    return conn


def _make_identity():
    idb = IdentityBook()
    idb._profiles = {
        "wxid_alice": {"remark": "爱丽丝", "nickname": "Alice",
                       "alias": "alice_wx", "type": 4},
        "wxid_bob": {"remark": "", "nickname": "Bob",
                     "alias": "", "type": 4},
        FRIEND: {"remark": "好友备注", "nickname": "FriendNick",
                 "alias": "", "type": 4},
    }
    idb._room_members = {GROUP: {"wxid_alice": "群昵称A", "wxid_bob": ""}}
    idb._room_names = {GROUP: "测试群"}
    return idb


@pytest.fixture()
def env(tmp_path):
    mirror = str(tmp_path / "mirror.db")
    chatlog = _make_chatlog(
        str(tmp_path / "chatlog.db"),
        [(GROUP, SESSION_GROUP), (FRIEND, SESSION_FRIEND)])
    locator = DbLocator(chatlog, _make_identity(), lambda: mirror)
    return {"mirror": mirror, "chatlog": chatlog, "locator": locator}


# ---------------------------------------------------------------- resolve_target
def test_resolve_target_group_text_split_prefix(env):
    """群消息 'wxid:\n正文' 前缀拆分后按正文命中。"""
    _make_mirror(env["mirror"], [
        (1, 1001, 1, 0, 1000, GROUP, "wxid_alice:\n周六去爬山吗", ""),
        (2, 1002, 1, 0, 2000, GROUP, "wxid_bob:\n收到", ""),
    ])
    t = env["locator"].resolve_target(SESSION_GROUP, "周六去爬山吗")
    assert t is not None
    assert t.wx_msg_id == 1
    assert t.kind == "text"
    assert t.exact_content == "周六去爬山吗"     # 前缀已拆
    assert t.sender_display == "群昵称A"          # 群昵称优先
    assert t.msgs_from_bottom == 1                # msgId=2 在它下面
    assert t.est_screens == pytest.approx(1 / 7)


def test_resolve_target_takes_latest_hit(env):
    """同一内容多条时取最新一条（msgId DESC 第一条命中）。"""
    _make_mirror(env["mirror"], [
        (1, 1001, 1, 0, 1000, FRIEND, "早上好", ""),
        (2, 1002, 1, 0, 2000, FRIEND, "早上好", ""),
        (3, 1003, 1, 0, 3000, FRIEND, "别的消息", ""),
    ])
    t = env["locator"].resolve_target(SESSION_FRIEND, "早上好")
    assert t is not None and t.wx_msg_id == 2
    assert t.msgs_from_bottom == 1


def test_resolve_target_image_thumb_md5(env):
    """image 行提取 thumb_md5（imgPath 的 th_<md5>）。"""
    md5 = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
    _make_mirror(env["mirror"], [
        (1, 1001, 3, 0, 1000, FRIEND,
         '<msg><img md5="%s" aeskey="k" length="12345"/></msg>' % md5,
         "THUMBNAIL_DIRPATH://th_%s" % md5),
    ])
    t = env["locator"].resolve_target(SESSION_FRIEND, md5)
    assert t is not None and t.kind == "image"
    assert t.thumb_md5 == md5


def test_resolve_target_quote_ref_content(env):
    """quote 行按 ref_content（被引用的原文）命中。"""
    content = (
        '<msg><appmsg><type>57</type><title>引用回复</title>'
        '<refermsg><svrid>998877</svrid><displayname>Alice</displayname>'
        '<content>被引用的那句话</content></refermsg></appmsg></msg>')
    _make_mirror(env["mirror"], [
        (1, 1001, 49, 0, 1000, FRIEND, content, ""),
    ])
    t = env["locator"].resolve_target(SESSION_FRIEND, "被引用的那句话")
    assert t is not None and t.kind == "quote"
    # exact_content = 屏上可见正文（quote 的 title），OCR 对齐锚
    assert t.exact_content == "引用回复"


def test_resolve_target_miss_returns_none(env):
    _make_mirror(env["mirror"], [
        (1, 1001, 1, 0, 1000, FRIEND, "完全不相干", ""),
    ])
    assert env["locator"].resolve_target(SESSION_FRIEND, "不存在的文本") is None


def test_resolve_target_unknown_session_returns_none(env):
    """wxid_map 无映射 → None（走旧逻辑）。"""
    assert env["locator"].resolve_target("无此会话", "任意") is None


def test_resolve_target_normalizes_match(env):
    """match_text 与 DB 原文全半角/空白差异时仍能命中（双侧归一化）。"""
    _make_mirror(env["mirror"], [
        (1, 1001, 1, 0, 1000, FRIEND, "全角：标点！", ""),
    ])
    t = env["locator"].resolve_target(SESSION_FRIEND, "全角:标点!")
    assert t is not None and t.wx_msg_id == 1


# ---------------------------------------------------------------- resolve_quote_ref
def test_resolve_quote_ref_hit(env):
    _make_mirror(env["mirror"], [
        (5, 998877, 1, 0, 5000, FRIEND, "原消息内容", ""),
        (6, 998878, 1, 0, 6000, FRIEND, "别的", ""),
    ])
    t = env["locator"].resolve_quote_ref(FRIEND, "998877")
    assert t is not None
    assert t.wx_msg_id == 5 and t.msg_svr_id == 998877
    assert t.exact_content == "原消息内容"


def test_resolve_quote_ref_miss(env):
    _make_mirror(env["mirror"], [
        (5, 998877, 1, 0, 5000, FRIEND, "内容", ""),
    ])
    assert env["locator"].resolve_quote_ref(FRIEND, "111111") is None
    assert env["locator"].resolve_quote_ref(FRIEND, "") is None


# ---------------------------------------------------------------- thumb_device_path
def test_thumb_device_path_rule(env):
    md5 = "A1B2C3D4E5F60718293A4B5C6D7E8F90"  # 大写也要能处理
    p = env["locator"].thumb_device_path(md5)
    assert p == ("/data/data/com.tencent.mm/MicroMsg/"
                 "YOUR_ACCOUNT_MD5_DIR/image2/"
                 "a1/b2/th_a1b2c3d4e5f60718293a4b5c6d7e8f90")


# ---------------------------------------------------------------- plan_scroll
# [DEPRECATED] plan_scroll 已被 B2 迭代弱匹配定位替代（AGENTDB_DESIGN 块二）。
# 以下测试保留验证旧语义不破坏（方法不删以免破坏引用），新流程不再调用它。

def _target(bottom, per_screen=7, exact_content="x", sender_display="s"):
    return LocateTarget(
        wx_msg_id=1, msg_svr_id=1, kind="text", exact_content=exact_content,
        sender_display=sender_display, create_time=0, thumb_md5="",
        msgs_from_bottom=bottom, est_screens=bottom / per_screen)


def test_plan_scroll_deprecated_retained(env):
    """plan_scroll 保留不删，旧语义不变（deprecated，仅供兼容）。"""
    import inspect
    doc = inspect.getdoc(env["locator"].plan_scroll)
    assert "DEPRECATED" in doc
    # 旧语义 spot-check
    assert env["locator"].plan_scroll(_target(0)) == ("current", 0)
    assert env["locator"].plan_scroll(_target(5)) == ("current", 0)
    assert env["locator"].plan_scroll(_target(20)) == ("above", 4)
    assert env["locator"].plan_scroll(_target(1000)) == ("above", 8)


# ---------------------------------------------------------------- bundle_sender 集成
class _R:
    success = True
    error = None


class _Nav:
    def __init__(self):
        self.entered = []

    def enter_session(self, s):
        self.entered.append(s)
        return _R()


class _Sender:
    def __init__(self):
        self.sent = []

    def send(self, session, text):
        self.sent.append((session, text))
        return True


class _Dev:
    def capture_bytes(self):
        return b"fake_screenshot"


class _Tools:
    def __init__(self):
        self.dev = _Dev()
        self.scrolls = []

    def scroll_up(self):
        self.scrolls.append("up")

    def scroll_down(self):
        self.scrolls.append("down")


class _FakeLocator:
    """模拟 DbLocator：记录调用，按脚本返回 target。"""

    def __init__(self, target=None):
        self.target = target
        self.calls = []

    def resolve_target(self, session, match_text):
        self.calls.append((session, match_text))
        return self.target

    def plan_scroll(self, target):
        bottom = target.msgs_from_bottom
        if bottom <= 5:
            return ("current", 0)
        import math
        return ("above", min(int(math.ceil(bottom / 7)) + 1, 8))


def _make_bs():
    from src.interaction.sender.bundle_sender import BundleSender
    tools = _Tools()
    bs = BundleSender(_Sender(), _Nav(), tools)
    bs._sleep = lambda s: None
    bs._rand = lambda a, b: a
    return bs, tools


def test_bundle_sender_locator_none_legacy_unchanged():
    """_locator=None（默认）：set_locator 不存在时行为不变——源码级保证。"""
    from src.interaction.sender import bundle_sender as bs_mod
    src = open(bs_mod.__file__, encoding="utf-8").read()
    # 增强分支必须包在 self._locator is not None 判断内
    assert "if self._locator is not None:" in src
    # 旧 4 屏兜底循环仍在
    assert "for i in range(max(1, 4 - pre_scrolled)):" in src


# ---------------------------------------------------------------- weak_match
class TestWeakMatch:
    """B2 弱匹配单元测试（AGENTDB_DESIGN 块二流程 B 规则）。"""

    def test_long_text_ratio_threshold(self):
        """norm ≥ 12 字：ratio ≥ 0.75 命中。"""
        needle = "周六一起去爬山吗天气好的话"
        ocr = "周六一起去爬山吗天气好的话"           # 完全相同 → ratio 1.0
        assert weak_match(ocr, needle) is True
        # ratio 0.75 边界：改 3 字 / 16 字 ≈ 0.81
        ocr2 = "周六一起去爬山吗天气好的"             # 少 2 字
        assert weak_match(ocr2, needle) is True

    def test_long_text_half_segment_containment(self):
        """norm ≥ 12 字：needle 前半段或后半段整体包含于 ocr_text → 命中。"""
        needle = "前半段文字在这里后半段文字在那里"
        # OCR 只认出前半段
        ocr_front = "前半段文字在这里"
        assert weak_match(ocr_front, needle) is True
        # OCR 只认出后半段
        ocr_back = "后半段文字在那里"
        assert weak_match(ocr_back, needle) is True

    def test_short_text_ratio_threshold(self):
        """4–11 字：ratio ≥ 0.85 才命中。"""
        assert weak_match("早上好呀", "早上好呀") is True
        # ratio 0.85 边界：4 字改 1 字 = 0.75 < 0.85 → 不命中
        assert weak_match("早上好呀", "早上好哦") is False
        # 5 字改 1 字 = 0.8 < 0.85 → 不命中
        assert weak_match("今天天气不错", "今天天气不好") is False

    def test_too_short_not_judged(self):
        """norm < 4 字：不判（调用方必须叠 sender_match）。"""
        assert weak_match("好的", "好的") is False      # 2 字
        assert weak_match("好的", "好的呀") is False    # 3 字
        assert weak_match("?", "?") is False

    def test_needle_cap_40(self):
        """长 needle（>40 字）截前 40 字再判（OCR 折行前部最稳）。"""
        long_needle = "这是一段非常长的消息内容" * 5   # 75 字
        # OCR 只认出前 40 字（截断后 norm 仍 ≥ 12）
        ocr_prefix = "这是一段非常长的消息内容这是一段非常长的消息内容"  # 26 字
        assert weak_match(ocr_prefix, long_needle) is True

    def test_normalize_both_sides(self):
        """双侧 normalize：全角/空白/OCR 易混字符差异不影响匹配。"""
        needle = "全角：标点！"
        ocr = "全角:标点!"                              # 半角 + 不同标点
        # norm 后都是 "全角:标点" 或 "全角:标点!"（边缘标点 strip）
        assert weak_match(ocr, needle) is True

    def test_no_match(self):
        """完全不相关文本不命中。"""
        assert weak_match("今天天气不错", "完全不相干的内容") is False


# ---------------------------------------------------------------- sender_match
class TestSenderMatch:
    """B2 sender 弱匹配单元测试。"""

    def test_exact_match(self):
        assert sender_match("爱丽丝", "爱丽丝") is True

    def test_truncated_containment(self):
        """群昵称被截断：任一方包含另一方也算命中。"""
        # OCR 读出截断版
        assert sender_match("爱丽丝(Alice)", "爱丽丝") is True
        assert sender_match("爱丽丝", "爱丽丝(Alice)") is True

    def test_fuzzy_ratio(self):
        """ratio ≥ 0.8 命中。"""
        assert sender_match("爱丽丝呀", "爱丽丝") is True   # ratio ≈ 0.86

    def test_no_match(self):
        assert sender_match("完全不同的人", "爱丽丝") is False
        assert sender_match("", "爱丽丝") is False
        assert sender_match("爱丽丝", "") is False


# ---------------------------------------------------------------- match_bubbles
def _ocr_item(text, cx, cy):
    """构造 quote_reply._item_cxy 同款 OCR item。"""
    return {"text": text, "cx": cx, "cy": cy}


class TestMatchBubbles:
    """B2 气泡聚类 + 弱匹配遍历单元测试。"""

    def _target(self, exact_content, sender_display="爱丽丝"):
        return LocateTarget(
            wx_msg_id=1, msg_svr_id=1, kind="text",
            exact_content=exact_content, sender_display=sender_display,
            create_time=0, thumb_md5="", msgs_from_bottom=0,
            est_screens=0.0)

    def test_y_clustering_multiline_bubble(self):
        """多行文本按 y 聚类为一个气泡，拼接后匹配。"""
        items = [
            _ocr_item("爱丽丝", 200, 400),               # sender 行
            _ocr_item("这是一段很长的消息第一行", 300, 460),
            _ocr_item("这是第二行内容", 300, 520),
            _ocr_item("另一条消息", 300, 700),
        ]
        t = self._target("这是一段很长的消息第一行这是第二行内容")
        hit = match_bubbles(items, t)
        assert hit is not None
        assert "这是第二行" in hit["text"]

    def test_bottom_up_takes_latest(self):
        """同内容连发：自下而上取最新一条命中（长文本无需 sender）。"""
        long_text = "这是一条足够长的重复消息内容用于测试"
        items = [
            _ocr_item(long_text, 300, 400),              # 旧的一条（上方）
            _ocr_item("别的消息间隔", 300, 600),
            _ocr_item(long_text, 300, 800),              # 新的一条（下方）
        ]
        t = self._target(long_text)
        hit = match_bubbles(items, t)
        assert hit is not None
        assert hit["cy"] == pytest.approx(800)           # 取下方（最新）

    def test_short_text_requires_sender(self):
        """norm < 12 字：必须同气泡或邻行 sender_match 命中才认。"""
        # 无 sender 行 → 不命中（"收到回复了" 5 字，短文本需 sender）
        items_no_sender = [
            _ocr_item("收到回复了", 300, 400),
            _ocr_item("别的消息", 300, 600),
        ]
        t = self._target("收到回复了", sender_display="爱丽丝")
        assert match_bubbles(items_no_sender, t) is None

        # 同气泡有 sender 行 → 命中
        items_with_sender = [
            _ocr_item("爱丽丝", 200, 360),
            _ocr_item("收到回复了", 300, 400),
            _ocr_item("别的消息", 300, 600),
        ]
        hit = match_bubbles(items_with_sender, t)
        assert hit is not None

    def test_short_text_neighbor_line_sender(self):
        """norm < 12 字：邻行（±1 行）sender_match 也算命中。"""
        items = [
            _ocr_item("爱丽丝", 200, 340),               # sender 在上一行
            _ocr_item("收到回复了", 300, 400),
            _ocr_item("别的消息", 300, 600),
        ]
        t = self._target("收到回复了", sender_display="爱丽丝")
        hit = match_bubbles(items, t)
        assert hit is not None

    def test_plus_minus_one_line_sticking(self):
        """±1 行粘连：相邻行被拼进同一气泡。"""
        # 两条消息相邻很近（行高阈值内），应被粘成一个气泡
        items = [
            _ocr_item("第一行内容在这里", 300, 400),
            _ocr_item("第二行内容在这里", 300, 440),     # dy=40 < 阈值
        ]
        # 用长文本匹配：拼接后应包含两段
        t = self._target("第一行内容在这里第二行内容在这里")
        hit = match_bubbles(items, t)
        assert hit is not None
        assert "第一行" in hit["text"] and "第二行" in hit["text"]

    def test_no_match_returns_none(self):
        items = [
            _ocr_item("完全无关", 300, 400),
        ]
        t = self._target("目标文本")
        assert match_bubbles(items, t) is None

    def test_empty_items_returns_none(self):
        t = self._target("任意")
        assert match_bubbles([], t) is None


# ---------------------------------------------------------------- bundle_sender 集成（B2 迭代）
class _FakeOcr:
    """模拟 quote_reply._default_ocr：按脚本返回 OCR items。"""

    def __init__(self, screens):
        """screens: List[List[dict]]，每次调用 pop(0)。"""
        self.screens = list(screens)
        self.calls = 0

    def __call__(self, img):
        self.calls += 1
        if self.screens:
            return self.screens.pop(0)
        return []


class _FakeDev:
    """模拟 WeChatTools.dev：capture_bytes 返回固定 bytes。"""

    def capture_bytes(self):
        return b"fake_screenshot"


def _make_bs_with_locator(target, ocr_screens):
    """构造带 locator + fake OCR 的 BundleSender。"""
    import src.interaction.ports.android.action.quote_reply as qr_mod
    from src.interaction.sender.bundle_sender import BundleSender

    tools = _Tools()
    tools.dev = _FakeDev()
    bs = BundleSender(_Sender(), _Nav(), tools)
    bs._sleep = lambda s: None
    bs._rand = lambda a, b: a
    bs.set_locator(_FakeLocator(target))

    fake_ocr = _FakeOcr(ocr_screens)
    # monkeypatch _default_ocr（bundle_sender 内部 import 后调用）
    import src.interaction.dbchain.locate as locate_mod
    original = qr_mod._default_ocr
    qr_mod._default_ocr = fake_ocr
    return bs, tools, fake_ocr, original, qr_mod


def test_bundle_sender_dbchain_iterative_hit_first_screen(monkeypatch):
    """dbchain 命中 + 首屏 OCR 即命中：不滚动，直接 quote_reply。

    R4 P1 修正后：match_text 保持决策层原始文本（不再用 exact_content 覆盖——
    DB 定位指错消息时覆盖会把错误放大成引用错人）。
    """
    import src.interaction.ports.android.action.quote_reply as qr_mod
    from src.interaction.dbchain.locate import LocateTarget

    bs, tools = _make_bs()
    long_text = "DB 原文完整版内容足够长不需要 sender 佐证"
    target = LocateTarget(
        wx_msg_id=10, msg_svr_id=10, kind="text",
        exact_content=long_text, sender_display="s",
        create_time=0, thumb_md5="", msgs_from_bottom=30,
        est_screens=30 / 7)
    fake = _FakeLocator(target)
    bs.set_locator(fake)

    # 首屏 OCR 即包含目标文本
    ocr_screen = [_ocr_item(long_text, 300, 400)]
    fake_ocr = _FakeOcr([ocr_screen])
    monkeypatch.setattr(qr_mod, "_default_ocr", fake_ocr)

    seen = {}

    def fake_quote_reply(dev, match_text, reply_text, sleep_fn=None,
                         ocr_fn=None):
        seen["match"] = match_text
        return {"ok": True, "step": "sent", "verified": True}

    monkeypatch.setattr(qr_mod, "quote_reply", fake_quote_reply)
    r = bs.submit_bundle("s", '<reply><quote match="DB 原文"/>'
                             '<text>回复内容</text></reply>')
    assert r.ok
    assert tools.scrolls == []           # 零滚动（首屏命中）
    assert seen["match"] == "DB 原文"    # R4 P1：决策层原始 match 不被覆盖
    assert len(fake.calls) == 1


def test_bundle_sender_dbchain_iterative_scroll_then_hit(monkeypatch):
    """dbchain 命中 + 第 3 屏才命中：滚 2 屏后 quote_reply 被调。"""
    import src.interaction.ports.android.action.quote_reply as qr_mod
    from src.interaction.dbchain.locate import LocateTarget

    bs, tools = _make_bs()
    long_text = "目标消息内容在这里足够长不需要 sender 佐证"
    target = LocateTarget(
        wx_msg_id=10, msg_svr_id=10, kind="text",
        exact_content=long_text, sender_display="s",
        create_time=0, thumb_md5="", msgs_from_bottom=30,
        est_screens=30 / 7)
    bs.set_locator(_FakeLocator(target))

    # 前 2 屏无目标，第 3 屏出现
    screens = [
        [_ocr_item("无关内容甲", 300, 400)],
        [_ocr_item("无关内容乙", 300, 400)],
        [_ocr_item(long_text, 300, 400)],
    ]
    fake_ocr = _FakeOcr(screens)
    monkeypatch.setattr(qr_mod, "_default_ocr", fake_ocr)

    quote_calls = []

    def fake_quote_reply(dev, match_text, reply_text, sleep_fn=None,
                         ocr_fn=None):
        quote_calls.append(match_text)
        return {"ok": True, "step": "sent", "verified": True}

    monkeypatch.setattr(qr_mod, "quote_reply", fake_quote_reply)
    r = bs.submit_bundle("s", '<reply><quote match="目标"/>'
                             '<text>回</text></reply>')
    assert r.ok
    assert tools.scrolls == ["up", "up"]     # 滚 2 屏后命中
    assert len(quote_calls) == 1
    assert quote_calls[0] == "目标"          # R4 P1：不覆盖决策层 match_text


def test_bundle_sender_dbchain_iterative_miss_falls_back(monkeypatch):
    """dbchain 命中 + 10 屏未命中：旧逻辑只补 1 屏兜底（R4 P1）。"""
    import src.interaction.ports.android.action.quote_reply as qr_mod
    from src.interaction.dbchain.locate import LocateTarget

    bs, tools = _make_bs()
    long_text = "找不到的目标消息内容足够长用于测试迭代"
    target = LocateTarget(
        wx_msg_id=10, msg_svr_id=10, kind="text",
        exact_content=long_text, sender_display="s",
        create_time=0, thumb_md5="", msgs_from_bottom=30,
        est_screens=30 / 7)
    bs.set_locator(_FakeLocator(target))

    # 10 屏都无目标
    screens = [[_ocr_item(f"无关内容{i}足够长", 300, 400)]
               for i in range(10)]
    fake_ocr = _FakeOcr(screens)
    monkeypatch.setattr(qr_mod, "_default_ocr", fake_ocr)

    attempts = []

    def fake_quote_reply(dev, match_text, reply_text, sleep_fn=None,
                         ocr_fn=None):
        attempts.append(match_text)
        return {"ok": False, "step": "find_target", "error": "没找到"}

    monkeypatch.setattr(qr_mod, "quote_reply", fake_quote_reply)
    r = bs.submit_bundle("s", '<reply><quote match="目标"/>'
                             '<text>回</text></reply>')
    # 迭代 10 屏未命中 → 旧逻辑补 1 屏（R4 P1：旧实现 for-else 重置
    # pre_scrolled=0 → 迭代 10 + 兜底 4 = 14 屏，与注释"保持现状 4 屏"不符）
    assert r.ok
    # attempts: 迭代中 0 次 quote_reply + 首次 _try 1 + 1 屏兜底循环 1 = 2
    assert len(attempts) == 2
    # scrolls: 迭代 10 屏 + 旧兜底 1 屏 = 11
    assert len(tools.scrolls) == 11
    assert tools.scrolls[:10] == ["up"] * 10    # 迭代滚动
    assert tools.scrolls[10:] == ["up"] * 1     # 兜底只补 1 屏


def test_bundle_sender_dbchain_miss_no_iterative(monkeypatch):
    """dbchain 未命中（resolve_target=None）：完全走旧逻辑，零迭代 OCR。"""
    import src.interaction.ports.android.action.quote_reply as qr_mod

    bs, tools = _make_bs()
    bs.set_locator(_FakeLocator(None))   # 未命中

    ocr_calls = []

    def tracking_ocr(img):
        ocr_calls.append(img)
        return []

    monkeypatch.setattr(qr_mod, "_default_ocr", tracking_ocr)

    attempts = []

    def fake_quote_reply(dev, match_text, reply_text, sleep_fn=None,
                         ocr_fn=None):
        attempts.append(match_text)
        return {"ok": False, "step": "find_target", "error": "没找到"}

    monkeypatch.setattr(qr_mod, "quote_reply", fake_quote_reply)
    r = bs.submit_bundle("s", '<reply><quote match="目标"/>'
                             '<text>回</text></reply>')
    assert r.ok
    assert len(attempts) == 5           # 首次 1 + 4 屏循环 4
    assert len(tools.scrolls) == 4      # 旧 4 屏盲滚
    assert ocr_calls == []              # 迭代 OCR 零调用（resolve 未命中）
