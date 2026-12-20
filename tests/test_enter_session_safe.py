# -*- coding: utf-8 -*-
"""enter_session 进会话安全性离线单测（P1-C）。

不碰真机：WeChatTools 用 object.__new__ 裸构造 + fake dev，_snap /
_verify_entered 按脚本注入。覆盖 WORKPACK C.3 的 5 个场景：
  ① 不在微信前台 -> open_wechat 且不按 BACK
  ② 已在首页 -> 不按 BACK
  ③ 在别的会话 -> 按 1 次 BACK 后重新判定
  ④ open_wechat 失败 -> 返回失败且不盲按
  ⑤ 原有成功路径回归（首页列表命中 -> 进入会话）

修复根因：旧 _enter_session 只盲按 3 次 BACK、从不 open_wechat，
手机停在通知栏/桌面时回不到微信；微信已在首页时按 BACK 会退出微信。
"""
import os
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.interaction.ports.android.action.wechat_tools import (
    WeChatTools, ToolResult, WECHAT_PKG, MAX_BACK_TO_HOME,
)

WECHAT_ACT = "com.tencent.mm/.ui.LauncherUI"
TARGET = "示例群H"


# ---------------------------------------------------------------- fake device
class FakeDev:
    """模拟 WeChatTools.dev 的前台判定 + open_wechat/back 副作用。"""

    def __init__(self, activity="", page="wechat_unknown", title=""):
        self.activity = activity
        self.page = page
        self.title = title
        self.backs = 0
        self.opens = 0
        self.taps = []
        self.open_raises = False

    def get_current_activity(self):
        return self.activity

    def open_wechat(self):
        self.opens += 1
        if self.open_raises:
            raise RuntimeError("monkey launch failed")
        self.activity = WECHAT_ACT
        self.page = "wechat_home"
        self.title = "微信"

    def back(self):
        self.backs += 1
        # 真实语义：微信内**非首页**的页面按 BACK 都是上跳回首页
        # （会话页 → 首页；搜索页/子页 → 首页）。首页按 BACK 会退出微信，
        # 所以生产代码在首页分支里根本不按 BACK。
        if self.page != "wechat_home":
            self.page = "wechat_home"
            self.title = "微信"

    def tap_rect(self, rect, **kw):
        self.taps.append(rect)

    def swipe_zone(self, *a, **kw):
        pass

    def wait_random(self, a, b):
        pass


def home_elements(names):
    return [
        {"type": "session_item", "label": n, "partial": False,
         "position": {"x": 100, "y": 200 + 150 * i, "w": 800, "h": 120}}
        for i, n in enumerate(names)
    ]


def state_of(dev):
    if dev.page == "wechat_home":
        elements = home_elements([TARGET, "别的群"])
    else:
        elements = []
    return {"page": {"type": dev.page, "title": dev.title},
            "elements": elements, "available_actions": []}


def make_tools(dev):
    tools = object.__new__(WeChatTools)
    tools.dev = dev
    tools._phone_lock = threading.RLock()
    tools._seen_msgs = {}
    tools._snap = lambda: state_of(dev)
    # 2026-09-09 导航提速：_enter_session 走 _page_probe（Activity+标题）
    # 而非 _snap；离线替身没有真 OCR，这里用假 dev 的 page/title 顶替。
    tools._page_probe = lambda with_title=True: (dev.page, dev.title)
    tools._verify_entered = lambda name: ToolResult(
        success=True, page="wechat_chat", title=name)
    return tools


def _raw_tools(dev):
    """不打桩 _verify_entered 的裸工具实例（验证 _verify_entered 本身用）。"""
    tools = object.__new__(WeChatTools)
    tools.dev = dev
    tools._phone_lock = threading.RLock()
    tools._seen_msgs = {}
    tools._snap = lambda: state_of(dev)
    tools._page_probe = lambda with_title=True: (dev.page, dev.title)
    return tools


# ---------------------------------------------------------------- 单测
def test_scenario1_not_foreground_opens_wechat_no_back():
    """① 不在微信前台（桌面/通知栏）：open_wechat 且不按 BACK。"""
    dev = FakeDev(activity="", page="wechat_unknown")
    tools = make_tools(dev)
    r = tools._enter_session(TARGET)
    assert r.success
    assert dev.opens >= 1          # 走了 open_wechat 拉起
    assert dev.backs == 0          # 绝没有盲按 BACK


def test_scenario2_already_home_no_back():
    """② 已在微信首页：不按 BACK、不 open_wechat，直接列表命中。"""
    dev = FakeDev(activity=WECHAT_ACT, page="wechat_home", title="微信")
    tools = make_tools(dev)
    r = tools._enter_session(TARGET)
    assert r.success
    assert dev.backs == 0
    assert dev.opens == 0
    assert len(dev.taps) == 1      # 只点了会话条目


def test_scenario3_other_chat_one_back_then_rejudge():
    """③ 在别的会话内：按 1 次 BACK 回首页后重新判定，再进入目标会话。"""
    dev = FakeDev(activity=WECHAT_ACT, page="wechat_chat", title="别的群")
    tools = make_tools(dev)
    r = tools._enter_session(TARGET)
    assert r.success
    assert dev.backs == 1          # 只按了 1 次（没有连按）
    assert len(dev.taps) == 1


def test_scenario4_open_wechat_fails_no_blind_back():
    """④ open_wechat 失败：返回失败、不盲按，错误文案是「微信不在前台」。"""
    dev = FakeDev(activity="", page="wechat_unknown")
    dev.open_raises = True
    tools = make_tools(dev)
    r = tools._enter_session(TARGET)
    assert not r.success
    assert r.error == "微信不在前台"
    assert dev.backs == 0
    assert dev.opens == 2          # open_wechat 重试了 1 次


def test_scenario5_original_success_path_regression():
    """⑤ 原有成功路径回归：首页列表命中，进入会话成功，耗时特征不变。"""
    dev = FakeDev(activity=WECHAT_ACT, page="wechat_home", title="微信")
    tools = make_tools(dev)
    r = tools._enter_session(TARGET)
    assert r.success and r.title == TARGET
    assert dev.backs == 0
    assert dev.opens == 0


def test_mid_loop_foreground_drop_recovers_via_open_wechat():
    """回归中微信掉出前台：open_wechat 自我恢复，不盲按 BACK。"""
    dev = FakeDev(activity=WECHAT_ACT, page="wechat_chat", title="别的群")
    tools = make_tools(dev)

    # 第一次 back 后 activity 掉出前台（模拟通知栏/桌面接管）
    orig_back = dev.back

    def back_then_drop():
        orig_back()
        dev.activity = ""
        dev.page = "wechat_unknown"
        dev.title = ""

    dev.back = back_then_drop
    r = tools._enter_session(TARGET)
    assert r.success
    assert dev.backs == 1          # 只按了那 1 次
    assert dev.opens >= 1          # 掉出前台后 open_wechat 恢复


def test_unknown_foreground_page_backs_out_once():
    """微信在前台但页面未知（搜索页/子页/误判）：BACK 上跳回首页，不 open_wechat。

    真机事故（2026-09-09）：搜索页 FTSMainUI 被识别成 wechat_popup_menu，
    旧实现用 open_wechat 兜底 → 它只能把已在前台的 Activity 栈拉到前面，
    **逃不出搜索页** → 循环耗尽报「无法回到微信首页」。
    """
    dev = FakeDev(activity=WECHAT_ACT, page="wechat_popup_menu",
                  title="Q文件传输助手")
    tools = make_tools(dev)
    r = tools._enter_session(TARGET)
    assert r.success
    assert dev.backs == 1          # 按 1 次 BACK 上跳
    assert dev.opens == 0          # 不用 open_wechat（它逃不出子页）


def test_cannot_back_to_home_error_preserved():
    """BACK 按了也回不到首页（异常设备）：保留「无法回到微信首页」。"""
    dev = FakeDev(activity=WECHAT_ACT, page="wechat_generic_list", title="设置")

    def stuck_back():              # BACK 无效（页面永远不是首页）
        dev.backs += 1

    dev.back = stuck_back
    tools = make_tools(dev)
    r = tools._enter_session(TARGET)
    assert not r.success
    assert r.error == "无法回到微信首页"
    assert dev.backs == MAX_BACK_TO_HOME


def test_wechat_in_foreground_helper():
    """前台判定 helper：com.tencent.mm 前缀才算在前台。"""
    tools = make_tools(FakeDev(activity=WECHAT_ACT, page="wechat_home"))
    assert tools._wechat_in_foreground() is True
    tools.dev.activity = "com.android.launcher/.Launcher"
    assert tools._wechat_in_foreground() is False
    tools.dev.activity = ""
    assert tools._wechat_in_foreground() is False


def test_wechat_in_foreground_helper_swallows_exception():
    """get_current_activity 抛异常：按不在前台保守处理，不抛异常。"""
    dev = FakeDev(activity=WECHAT_ACT, page="wechat_home")

    def boom():
        raise RuntimeError("dumpsys failed")

    dev.get_current_activity = boom
    tools = make_tools(dev)
    assert tools._wechat_in_foreground() is False


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))


def test_verify_entered_rejects_search_page():
    """搜索页（FTSMainUI）被页面识别误判成会话页：必须判为未进入。

    真机事故（2026-09-09）：搜索「示例群J」后停在搜索结果页，page.type 是
    wechat_chat、title 正好是「示例群J」→ 假成功，随后按搜索结果行坐标点击
    落到别的条目上。
    """
    dev = FakeDev(activity="com.tencent.mm/com.tencent.mm.plugin.fts.ui"
                           ".FTSMainUI",
                  page="wechat_chat", title=TARGET)
    tools = _raw_tools(dev)        # 不用 make_tools（它会把 _verify_entered 打桩）
    r = tools._verify_entered(TARGET)
    assert not r.success
    assert dev.backs == 1          # 卡在搜索页 → 退出回首页


def test_verify_entered_accepts_chatting_activity():
    """会话页可能在 ChattingUI（从搜索进入）或 LauncherUI（从列表进入）。"""
    for act in ("com.tencent.mm/com.tencent.mm.ui.chatting.ChattingUI",
                WECHAT_ACT):
        dev = FakeDev(activity=act, page="wechat_chat", title=TARGET)
        tools = _raw_tools(dev)
        r = tools._verify_entered(TARGET)
        assert r.success, act
        assert dev.backs == 0
