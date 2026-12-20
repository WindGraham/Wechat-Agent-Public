# -*- coding: utf-8 -*-
"""tests/test_quote_locate_anchor.py — 引用定位：用 DB 锚点算滚动量。

2026-09-09 用户要求："检查交互层，如何可以让交互层收到这个信息之后，结合
数据和 OCR 滑动屏幕找到需要被引用的信息"。

旧流程：每轮盲滚一屏 + OCR 判定，目标在几十条之前就白滚（上限 10 屏）。
新流程：
  1) `rows_near(session, target_seq)` 取目标 seq 前后的 DB 窗口（锚点池）；
  2) `anchor_rows(ocr_items, pool)` 把屏上 OCR 气泡锚回 DB 行 → 得到屏上
     可见的 seq 区间；
  3) `plan_anchor_scroll(target_seq, anchors)` 用 seq 距离算出"还差几屏"，
     一次按比例滑到位（少滑半屏防冲过头）。

真实数据自证（09-01 示例群J截图 + AgentDB）：
  锚点池 361 行 → 命中 4 条（seq 9644/9645/9647/9648），可见区间
  9644→9648 与真值 9643→9648 一致；目标 #9620 → ("above", 1.8)，
  目标 #9644（屏上）→ ("below", 0.25) 轻推。
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.interaction.dbchain.locate import (
    anchor_rows, plan_anchor_scroll)


def _item(text, cx, cy, h=44):
    return {"text": text, "cx": cx, "cy": cy, "h": h,
            "x0": cx - 200, "y0": cy - h // 2, "x1": cx + 200, "y1": cy + h // 2}


# 一屏 4 条消息（含昵称行），y 间距 300px；屏上自上而下 = seq 递增
_SCREEN = [
    _item("user_demo5", 300, 200),                       # 昵称行
    _item("今天下午开会记得带电脑", 400, 250),          # seq 9646
    _item("主人", 300, 500),
    _item("把Terrariawiki拉取下来做成rag", 420, 550),  # seq 9644
    _item("主人", 300, 800),
    _item("然后在语音房接入一个机器人", 420, 850),      # seq 9645
    _item("群友A", 300, 1100),
    _item("这个方案我看行，明天开始", 420, 1150),       # seq 9647
]

_POOL = [
    {"seq": 9643, "text": "我可以在Terraria服务器后端接一个监控服务",
     "sender": "主人"},
    {"seq": 9644, "text": "把Terrariawiki拉取下来做成rag", "sender": "主人"},
    {"seq": 9645, "text": "然后在语音房接入一个机器人", "sender": "主人"},
    {"seq": 9646, "text": "今天下午开会记得带电脑", "sender": "user_demo5"},
    {"seq": 9647, "text": "这个方案我看行，明天开始", "sender": "群友A"},
    {"seq": 9648, "text": "那就这么定了", "sender": "主人"},
]


def test_anchor_rows_maps_bubbles_to_db_seq():
    anchors = anchor_rows(_SCREEN, _POOL)
    # 返回顺序 = 屏上自上而下（y 升序）
    ys = [b["cy"] for _, b in anchors]
    assert ys == sorted(ys), "锚点必须按屏上 y 升序"
    assert {s for s, _ in anchors} >= {9644, 9645, 9646, 9647}


def test_anchor_rows_requires_sender_for_short_text():
    """短文本（<12 字）没有发送者佐证不许锚（防"明天见"乱锚）。"""
    ocr = [_item("明天见啦", 400, 500)]
    pool = [{"seq": 1, "text": "明天见啦", "sender": "主人"}]
    assert anchor_rows(ocr, pool) == []
    ocr2 = [_item("主人", 300, 450), _item("明天见啦", 400, 500)]
    assert [s for s, _ in anchor_rows(ocr2, pool)] == [1]


def test_plan_scroll_target_above():
    anchors = [(9644, {}), (9645, {}), (9647, {}), (9648, {})]
    d, r = plan_anchor_scroll(9620, anchors)
    assert d == "above" and 0.3 <= r <= 1.8


def test_plan_scroll_target_on_screen_nudges():
    anchors = [(9644, {}), (9648, {})]
    d, r = plan_anchor_scroll(9646, anchors)
    assert d == "below" and r <= 0.3, "屏上但没匹配上 → 轻推重排"


def test_plan_scroll_target_below():
    anchors = [(9644, {}), (9648, {})]
    d, r = plan_anchor_scroll(9700, anchors)
    assert d == "below" and r > 0.25


def test_plan_scroll_without_anchors_returns_none():
    assert plan_anchor_scroll(100, []) is None
    assert plan_anchor_scroll("bad", [(1, {})]) is None


def test_plan_scroll_clamped():
    """再远也不超过上限（一屏最多滑 1.8 个 zone），避免冲过头。"""
    anchors = [(1000, {}), (1005, {})]
    d, r = plan_anchor_scroll(1, anchors)
    assert d == "above" and r == 1.8


@pytest.mark.skipif(os.environ.get("WECHAT_AGENT_OCR_FIXTURE") != "1",
                    reason="需要真 OCR（约 2s）；WECHAT_AGENT_OCR_FIXTURE=1 打开")
def test_anchor_rows_real_screenshot():
    """真实截图 + AgentDB 锚点自证（09-01 示例群J）。"""
    import cv2
    from src.interaction.dbchain.agentdb import AgentDB
    from src.interaction.dbchain.locate import AgentDBLocator
    from src.interaction.ports.android.action.quote_reply import _default_ocr

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    img = cv2.imread(os.path.join(root, "workspace", "fixtures",
                                  "media_locate", "tgk_20260901_s00.jpg"))
    if img is None:
        pytest.skip("fixture 截图不存在")
    items = _default_ocr(img)
    loc = AgentDBLocator(AgentDB(os.path.join(root, "workspace", "agentdb",
                                              "agent.db")), None)
    pool = loc.rows_near("示例群J", 9644, before=300, after=60)
    anchors = anchor_rows(items, pool)
    seqs = {s for s, _ in anchors}
    assert {9644, 9645} <= seqs, f"真实屏锚点缺失: {sorted(seqs)}"


# ================================================================ 端到端（假设备）
class _FakeDev:
    def __init__(self):
        self.swipes = []

    def capture_bytes(self):
        import numpy as np
        return np.zeros((2340, 1080, 3), np.uint8)

    def swipe_zone(self, zone, direction="up", length_ratio=(0.6, 0.8), **kw):
        self.swipes.append((direction, length_ratio))

    def wait_random(self, a, b):
        pass


class _FakeTools:
    def __init__(self, dev):
        self.dev = dev

    def scroll_up(self):
        self.dev.swipes.append(("blind-up", (0, 0)))

    def scroll_down(self):
        self.dev.swipes.append(("blind-down", (0, 0)))


class _FakeLocator:
    """目标 #9620 在屏上方；屏上可见 #9622..#9625。"""

    def resolve_target(self, session, match_text):
        from src.interaction.dbchain.locate import LocateTarget
        return LocateTarget(wx_msg_id=1, msg_svr_id=2, kind="text",
                            exact_content="被引用的内容", sender_display="主人",
                            create_time=0, thumb_md5="", msgs_from_bottom=0,
                            est_screens=0.0, is_send=0, is_group=True,
                            talker="t@chatroom", seq=9620)

    def rows_near(self, session, seq, before=300, after=60):
        return [{"seq": s, "text": f"第{s}条消息内容", "sender": "主人"}
                for s in range(9615, 9626)]


def _ocr_items():
    # 屏上 4 条（y 间距 300），与 rows_near 的文本对齐
    out = []
    for i, seq in enumerate((9622, 9623, 9624, 9625)):
        cy = 300 + i * 300
        out.append({"text": "主人", "cx": 300, "cy": cy - 40, "h": 40,
                    "x0": 100, "y0": cy - 60, "x1": 500, "y1": cy - 20})
        out.append({"text": f"第{seq}条消息内容", "cx": 500, "cy": cy, "h": 44,
                    "x0": 200, "y0": cy - 22, "x1": 800, "y1": cy + 22})
    return out


def test_quote_locate_uses_anchor_scroll(monkeypatch):
    """匹配不上目标时，交互层按 DB 锚点算出的比例滑动（不是盲滚一屏）。"""
    from src.interaction.sender.bundle_sender import BundleSender
    from src.interaction.ports.android.action import quote_reply as qr

    monkeypatch.setattr(qr, "_default_ocr", lambda img: _ocr_items())
    monkeypatch.setattr(qr, "quote_reply",
                        lambda *a, **kw: {"ok": False, "step": "find_target",
                                          "error": "不在屏上"})
    dev = _FakeDev()
    bs = BundleSender.__new__(BundleSender)
    bs._tools = _FakeTools(dev)
    bs._locator = _FakeLocator()
    bs._session_reader = None
    bs._sleep = lambda s: None
    bs._rand = lambda a, b: a
    bs._enter_session = lambda session: None
    r = bs._do_quote_reply("群", "被引用的内容", "回复内容")
    assert r.ok is False
    ratio_swipes = [(d, lr) for d, lr in dev.swipes if d in ("down", "up")]
    assert ratio_swipes, f"必须走比例滑动，实际 {dev.swipes}"
    direction, lr = ratio_swipes[0]
    assert direction == "down", "目标在屏上方 → 手指向下滑（看更早）"
    assert 0.3 <= lr[0] <= 1.8, lr
    assert dev.swipes[0][0] in ("down", "up"), \
        f"第一次滚动就该是比例滑动，实际 {dev.swipes[0]}"
    assert len(ratio_swipes) >= 3, f"迭代定位应多次比例滑动，实际 {dev.swipes}"


# ================================================================ 邻居插值定位
class _Target:
    def __init__(self, seq, text, sender="主人", is_send=0):
        self.seq = seq
        self.exact_content = text
        self.sender_display = sender
        self.is_send = is_send
        self.is_group = True


def _bubble(text, cx, cy, h=60):
    return {"text": text, "cx": cx, "cy": cy, "x0": cx - 250, "y0": cy - h // 2,
            "x1": cx + 250, "y1": cy + h // 2, "items": []}


def test_locate_target_rect_interpolates_between_neighbors():
    """目标自己 OCR 不出来，也能用上下邻居插值出位置（seq 间隔 2）。"""
    from src.interaction.dbchain.locate import locate_target_rect
    anchors = [(9643, _bubble("邻居上", 400, 400)),
               (9645, _bubble("邻居下", 400, 1000))]
    guess = locate_target_rect(_Target(9644, "目标正文内容"), anchors, [])
    assert guess is not None
    assert guess["confidence"] == "interp" and guess["seq_gap"] == 2
    assert 400 < guess["cy"] < 1000


def test_locate_target_rect_verifies_by_text():
    """插值位置附近 OCR 出目标原文 → confidence=text（直接长按那个气泡）。"""
    from src.interaction.dbchain.locate import locate_target_rect
    anchors = [(9643, _bubble("邻居上", 400, 400)),
               (9647, _bubble("邻居下", 400, 1600))]
    ocr = [{"text": "目标正文内容", "cx": 400, "cy": 1000, "h": 60,
            "x0": 150, "y0": 970, "x1": 650, "y1": 1030}]
    guess = locate_target_rect(_Target(9645, "目标正文内容"), anchors, ocr)
    assert guess["confidence"] == "text"
    assert guess["y0"] <= 970 and guess["y1"] >= 1030, "要覆盖命中气泡"


def test_locate_target_rect_verifies_by_sender():
    from src.interaction.dbchain.locate import locate_target_rect
    anchors = [(9643, _bubble("上", 400, 400)), (9647, _bubble("下", 400, 1600))]
    ocr = [{"text": "主人", "cx": 250, "cy": 980, "h": 40,
            "x0": 150, "y0": 960, "x1": 350, "y1": 1000}]
    guess = locate_target_rect(_Target(9645, "读不出来的正文"), anchors, ocr)
    assert guess["confidence"] == "sender"


def test_locate_target_rect_needs_both_sides():
    """目标在锚点区间外 → 不插值（交给 plan_anchor_scroll 滚动）。"""
    from src.interaction.dbchain.locate import locate_target_rect
    anchors = [(9643, _bubble("上", 400, 400)), (9645, _bubble("下", 400, 1000))]
    assert locate_target_rect(_Target(9620, "太旧了"), anchors, []) is None
    assert locate_target_rect(_Target(9700, "太新了"), anchors, []) is None


def test_locate_target_rect_rejects_wide_gap():
    """间隔太大（>4 条）时插值不可信 → 返回 None，交给滚动。"""
    from src.interaction.dbchain.locate import locate_target_rect
    anchors = [(9640, _bubble("上", 400, 400)), (9650, _bubble("下", 400, 1000))]
    assert locate_target_rect(_Target(9645, "中间那条"), anchors, []) is None


def test_quote_locate_interpolates_before_scrolling(monkeypatch):
    """目标就在屏上（夹在锚点之间）但自己 OCR 不出来 → 插值长按，不滚动。"""
    from src.interaction.sender.bundle_sender import BundleSender
    from src.interaction.ports.android.action import quote_reply as qr

    monkeypatch.setattr(qr, "_default_ocr", lambda img: _ocr_items())
    seen = {}

    def fake_quote(dev, match_text=None, reply_text=None, target_rect=None,
                   match_sender=None, **kw):
        seen["rect"] = target_rect
        seen["sender"] = match_sender
        return {"ok": True, "step": "sent", "verified": True}

    monkeypatch.setattr(qr, "quote_reply", fake_quote)
    dev = _FakeDev()
    bs = BundleSender.__new__(BundleSender)
    bs._tools = _FakeTools(dev)
    bs._locator = _FakeLocator()
    bs._locator.resolve_target = lambda s, m: __import__(
        "src.interaction.dbchain.locate", fromlist=["LocateTarget"]
    ).LocateTarget(wx_msg_id=1, msg_svr_id=2, kind="text",
                   exact_content="读不出来的目标", sender_display="主人",
                   create_time=0, thumb_md5="", msgs_from_bottom=0,
                   est_screens=0.0, is_send=0, is_group=True,
                   talker="t@chatroom", seq=9623)
    bs._session_reader = None
    bs._sleep = lambda s: None
    bs._rand = lambda a, b: a
    bs._enter_session = lambda session: None
    r = bs._do_quote_reply("群", "读不出来的目标", "回复内容")
    assert r.ok is True, r
    assert seen.get("rect") is not None, "必须把插值 rect 交给长按"
    assert seen.get("sender") == "主人", "文本兜底要带发送者"
    assert dev.swipes == [], "目标在屏上就不该滚动"
