# -*- coding: utf-8 -*-
"""enter_session 搜索进会话鲁棒性单测（2026-09-09）。

真机事故：搜索"示例群C"时，搜索结果页里"聊天记录"分区的行也含
目标名，旧实现按 y 取最靠上的一条 → 点进"聊天记录"页（不是会话）→ 验证失败
→ 回落到 ~70s 的列表扫描 → 最终报"找不到会话"。

覆盖：
  1. 候选打分：精确 > 前缀 > 带后缀 > 命中在正文里；分区标题剔除；
  2. 候选 1 验证失败 → 回首页重搜，试候选 2 成功；
  3. 全名无候选 → 用去掉括号后缀的名字重搜；
  4. 搜索前清空输入框（避免上一条 query 残留拼接）；
  5. _in_chat_page Activity 抖动二次读；
  6. 文件传输助手/微信团队 等非真人会话入队被拦。
"""
import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.interaction.ports.android.action.wechat_tools import WeChatTools, ToolResult

TARGET = "示例群C"


class SearchDev:
    """只记录副作用的假设备：tap/back/input_text/clear_text/Activity。"""

    def __init__(self, activity="com.tencent.mm/.ui.LauncherUI"):
        self.activity = activity
        self.taps = []
        self.backs = 0
        self.typed = []
        self.cleared = 0

    def tap_rect(self, rect, **kw):
        self.taps.append(rect)

    def back(self):
        self.backs += 1

    def wait_random(self, a, b):
        pass

    def input_text(self, text):
        self.typed.append(text)

    def clear_text(self):
        self.cleared += 1

    def get_current_activity(self):
        return self.activity


def make_tools(dev, rows_fn, verify=None, page="wechat_search"):
    tools = object.__new__(WeChatTools)
    tools.dev = dev
    tools._phone_lock = threading.RLock()
    tools._last_activity = ""
    tools._full_ocr = rows_fn
    tools._page_probe = lambda with_title=True: (page, "")
    if verify is not None:
        tools._verify_entered = verify
    return tools


def rows(*items):
    """items: (text, cy) → ocr_items。"""
    return [{"text": t, "cy": y, "cx": 300} for t, y in items]


# ---------------------------------------------------------------- 1) 打分
def test_rank_prefers_exact_and_demotes_chat_history():
    dev = SearchDev()
    tools = make_tools(dev, lambda: None)
    items = rows(
        ("张三: 你们知道示例群C吗", 900),   # 聊天记录行（正文命中）
        ("示例群C", 380),                   # 会话行（精确）
        ("示例群C群助手", 600),             # 前缀
    )
    got = [it["text"] for it in tools._rank_search_hits(items, TARGET)]
    assert got[0] == "示例群C"          # 精确优先
    assert got[1] == "示例群C群助手"    # 前缀次之
    assert got[-1].startswith("张三")              # 正文命中最后


def test_rank_drops_section_headers_and_top_box():
    dev = SearchDev()
    tools = make_tools(dev, lambda: None)
    items = rows(
        ("群聊", 200),        # 搜索框区域（cy<=280）
        ("群聊", 400),        # 分区标题行
        ("群聊（3）", 520),   # 真正的会话行
    )
    got = [it["text"] for it in tools._rank_search_hits(items, "群聊")]
    assert got == ["群聊（3）"]


# ---------------------------------------------------------------- 2) 候选重试
def test_search_retries_next_candidate_after_verify_fail():
    dev = SearchDev()
    calls = {"n": 0}

    def verify(name):
        calls["n"] += 1
        if calls["n"] == 1:
            return ToolResult(success=False, error="未进入会话")
        return ToolResult(success=True, page="wechat_chat", title=name)

    tools = make_tools(
        dev,
        lambda: rows(("示例群C", 380),
                     ("李四: 示例群C开黑", 700)),
        verify=verify)
    r = tools._search_session(TARGET)
    assert r.success
    assert calls["n"] == 2
    # 两次点击落在不同 y（候选 1 → 候选 2）
    ys = sorted(t.y for t in dev.taps if t.y > 300)
    assert len(set(ys)) >= 2


# ---------------------------------------------------------------- 3) 去括号重搜
def test_search_falls_back_to_base_name_query():
    dev = SearchDev()
    seen = []

    def rows_fn():
        q = dev.typed[-1] if dev.typed else ""
        seen.append(q)
        if q == TARGET:                      # 全名搜索：无结果
            return rows(("搜索指定内容", 200))
        return rows(("示例群C", 380))

    tools = make_tools(dev, rows_fn,
                       verify=lambda name: ToolResult(success=True,
                                                      page="wechat_chat",
                                                      title=name))
    r = tools._search_session(TARGET)
    assert r.success
    assert seen[0] == TARGET
    assert "交流一下" in seen[1] and seen[1] != TARGET


# ---------------------------------------------------------------- 4) 清空输入框
def test_search_clears_input_box_before_typing():
    dev = SearchDev()
    tools = make_tools(dev, lambda: rows(("示例群C", 380)),
                       verify=lambda name: ToolResult(success=True,
                                                      page="wechat_chat",
                                                      title=name))
    tools._search_session(TARGET)
    assert dev.cleared == 1
    assert dev.typed == [TARGET]


# ---------------------------------------------------------------- 5) Activity 抖动
def test_in_chat_page_tolerates_transient_activity():
    dev = SearchDev(activity="com.tencent.mm/.ui.LauncherUI")
    tools = make_tools(dev, lambda: None)

    def flapping():
        dev.activity = "com.tencent.mm/.ui.chatting.ChattingUI"
        return dev.activity

    dev.get_current_activity = flapping          # 第一次读错，第二次读对
    assert tools._in_chat_page() is True


# ---------------------------------------------------------------- 6) 非真人会话
def test_non_human_sessions_blocked():
    from src.interaction.loop.unified_queue import UnifiedQueue, BLOCKED_SESSIONS
    from src.interaction.ports.android.device.notify_watcher import (
        BLOCKED_SESSIONS as NOTIFY_BLOCKED)
    for name in ("文件传输助手", "微信团队", "微信支付", "服务通知"):
        assert name in BLOCKED_SESSIONS
        assert name in NOTIFY_BLOCKED
    q = UnifiedQueue()
    assert q.push_notify("文件传输助手") is None
    assert q.push_action("微信团队", "<reply></reply>") is None

# ---------------------------------------------------------------- 7) 标题 OCR 掉字
def test_verify_entered_tolerates_title_ocr_dropout():
    """真机实测：标题栏 OCR 读成"交流下(2026秋)(191)"（掉一个"一"），
    旧严格匹配判"未能进入会话"，白跑 4 次验证。"""
    dev = SearchDev()
    tools = make_tools(dev, lambda: None)
    tools._page_probe = lambda with_title=True: ("wechat_chat",
                                                 "交流下(2026秋)(191)")
    tools._in_search_page = lambda: False
    r = tools._verify_entered(TARGET)
    assert r.success


def test_loose_name_match_guards():
    from src.shared.name_match import _name_match_loose
    assert _name_match_loose("交流下(2026秋)(191)", TARGET)      # OCR 掉字
    assert _name_match_loose("Q 示例群C", TARGET)      # 噪声前缀
    assert not _name_match_loose("示例群J", TARGET)                # 不同群
    assert not _name_match_loose("阿毛", "阿猫")                  # 2 字不容错
    assert not _name_match_loose("交流二下", "交流一下")           # 同长度换字：拒绝
    assert not _name_match_loose("特高深", "示例群J")               # 同长度换字：拒绝

# ---------------------------------------------------------------- 8) 搜索结果页多一次 BACK
class NavDev:
    """页面状态机：back() 沿 pages 依次前进，Activity 跟随页面。"""

    def __init__(self, pages):
        self.pages = list(pages)
        self.i = 0
        self.backs = 0
        self.taps = []
        self.activity = "com.tencent.mm/.ui.chatting.ChattingUI"

    @property
    def page(self):
        return self.pages[min(self.i, len(self.pages) - 1)]

    def back(self):
        self.backs += 1
        if self.i < len(self.pages) - 1:
            self.i += 1
        self.activity = ("com.tencent.mm/plugin.fts.ui.FTSMainUI"
                         if self.page == "wechat_search"
                         else "com.tencent.mm/.ui.LauncherUI")

    def wait_random(self, a, b):
        pass

    def tap_rect(self, rect, **kw):
        self.taps.append(rect)

    def get_current_activity(self):
        return self.activity


def test_back_to_home_fast_presses_twice_when_landing_on_search():
    """真机实测：从搜索结果进入的会话，BACK 先落搜索结果页，再 BACK 才到首页。"""
    dev = NavDev(["wechat_chat", "wechat_search", "wechat_home"])
    tools = make_tools(dev, lambda: None)
    tools._page_probe = lambda with_title=True: (dev.page, "")
    assert tools._back_to_home_fast() is True
    assert dev.backs == 2


def test_enter_session_from_search_entered_chat_backs_twice():
    dev = NavDev(["wechat_chat", "wechat_search", "wechat_home"])
    tools = make_tools(dev, lambda: None,
                       verify=lambda name: ToolResult(success=True,
                                                      page="wechat_chat",
                                                      title=name))
    tools._page_probe = lambda with_title=True: (
        dev.page, "别的群" if dev.page == "wechat_chat" else "")
    tools._wechat_in_foreground = lambda: True
    tools._snap = lambda: {
        "page": {"type": dev.page, "title": ""},
        "elements": [{"type": "session_item", "label": TARGET, "partial": False,
                      "position": {"x": 100, "y": 300, "w": 800, "h": 120}}],
        "available_actions": []}
    r = tools._enter_session(TARGET)
    assert r.success
    assert dev.backs == 2                 # 会话 → 搜索结果页 → 首页


def test_back_tool_presses_again_when_landing_on_search_page():
    dev = NavDev(["wechat_chat", "wechat_search", "wechat_home"])
    tools = make_tools(dev, lambda: None)
    tools._snap = lambda: {"page": {"type": dev.page, "title": ""},
                           "elements": [], "available_actions": []}
    tools.back()
    assert dev.backs == 2


def test_navigator_back_to_home_from_search_entered_chat():
    from src.interaction.ports.android.action.navigator import Navigator
    dev = NavDev(["wechat_chat", "wechat_search", "wechat_home"])
    tools = make_tools(dev, lambda: None)
    tools._page_probe = lambda with_title=True: (dev.page, "")
    assert Navigator(tools).back_to_home() is True
    assert dev.backs == 2

# ---------------------------------------------------------------- 9) 审查修复回归
def test_back_to_home_fast_never_blind_back_on_unknown():
    """Activity 瞬断（读不到）时绝不能按 BACK——若在首页，一次 BACK 就退出微信。"""
    dev = SearchDev(activity="com.tencent.mm/.ui.LauncherUI")
    tools = make_tools(dev, lambda: None)
    reads = {"n": 0}

    def flaky_probe(with_title=True):
        reads["n"] += 1
        if reads["n"] == 1:
            return ("", "")            # 第一次读不到（实际在首页）
        return ("wechat_home", "")

    tools._page_probe = flaky_probe
    assert tools._back_to_home_fast() is True
    assert dev.backs == 0              # 没有盲按


def test_search_session_returns_home_on_total_failure():
    """搜索彻底失败时必须先回首页，_enter_session 的列表兜底才有机会。"""
    dev = SearchDev()
    tools = make_tools(dev, lambda: rows(("搜索指定内容", 200)),
                       verify=lambda name: ToolResult(success=False,
                                                      error="未进入"))
    homes = {"n": 0}
    orig = tools._back_to_home_fast

    def counting():
        homes["n"] += 1
        return orig()

    tools._back_to_home_fast = counting
    r = tools._search_session(TARGET)
    assert not r.success
    assert homes["n"] >= 1             # 失败返回前至少回了一次首页
