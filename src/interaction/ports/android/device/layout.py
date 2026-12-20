# -*- coding: utf-8 -*-
"""layout.py — 组件 Rect 常量注册表（**1080x2340 基准**，运行时按真机分辨率等比缩放）。

2026-11-04 事故修复
------------------
本文件原先「OnePlus 6T 1080x2340 专用」的声明不只是注释，而是事实：里面
全是按 1080x2340 手工标定的绝对像素，而设备实际跑在 `Override size:
1800x3900`。于是每一次"兜底"都点到别的地方：

    HOME_SEARCH  (835,93)    → 点在标题「微信」上（真放大镜 1604,193）
    SEARCH_INPUT (120,100)   → 点在标题栏空白处
    CHAT_INPUT_BAR (132,2140)→ 点在聊天正中的消息气泡上
    SEND_BTN     (917,2033)  → 点在消息气泡上（真发送键 1736,3578）

直接后果：搜索页没打开、文字打进上一个聊天的输入框（= 发错群）、点发送点
到气泡（= 发不出），以及「验证看到自己刚打的字」判成功（= 假成功）。

为什么纯等比缩放就够：本机 `1080/2340 = 1800/3900 = 0.46154`，**宽高比完全
一致**，单个 1.667 的等比映射即可精确对应。实现方式见模块级 `__getattr__`：
所有未在全局命名空间里的常量名，都实时按 `adaptive_layout.scale()` 缩放返回，
所以**调用方一行都不用改**（`layout.SEND_BTN` 拿到的已经是缩放后的 Rect）。

数值来源：src/v2/layout_consts.py（样本标定）+ docs/V2_RESEARCH_NOTES.md
方向4 §5 初值，经真机截图核对修正（2026-08-04）。**改这里请改基准值**，
不要再按某台设备的分辨率手改。
"""

from . import adaptive_layout as _AL
from .random_touch import Rect

#: 基准分辨率（所有数值都按这个标定；运行时由 adaptive_layout 缩放）
BASE_W, BASE_H = _AL.BASE_W, _AL.BASE_H

# ------------------------------------------------------------------ 基准 Rect（1080x2340）
_BASE_RECTS = {
    # ---------------- 聊天页
    # 输入栏有两态（2026-08-04 真机实测）：未聚焦在底部 y2140~2230；聚焦后底部出现
    # "ADB Keyboard {ON}" 细条（y2130~2210），整条输入栏被顶起 ~115px。
    "CHAT_INPUT_BAR": (132, 2140, 708, 90),      # 输入框·未聚焦（点它聚焦）
    "CHAT_INPUT_BAR_FOCUSED": (132, 2015, 708, 105),   # 输入框·聚焦后（细条上方）
    "IME_STRIP": (0, 2130, 1080, 100),           # "ADB Keyboard {ON}" 细条
    "SEND_BTN": (917, 2033, 135, 86),            # 绿色"发送"按钮（聚焦有字时）
    "SEND_SCAN_ZONE": (860, 2000, 220, 140),     # 发送按钮绿掩膜扫描区（聚焦态）
    "CHAT_SCROLL_ZONE": (0, 300, 1080, 1650),    # 聊天页滑动区

    "CHAT_BACK": (3, 95, 110, 110),              # 返回箭头（中心 58,150）
    "CHAT_MORE": (950, 95, 110, 110),            # 更多 "..."
    "CHAT_VOICE": (11, 2130, 110, 110),          # 语音切换·未聚焦（中心 66,2185）
    "CHAT_EMOJI": (850, 2130, 110, 110),         # 表情·未聚焦（中心 905,2185）
    "CHAT_PLUS": (960, 2130, 110, 110),          # 扩展加号·未聚焦（中心 1015,2185）

    # ---------------- 首页
    "HOME_LIST_ZONE": (0, 250, 1080, 1850),      # 首页会话列表滑动区
    "HOME_SEARCH": (835, 93, 110, 110),          # 搜索图标（中心 890,148）
    "HOME_PLUS": (957, 93, 110, 110),            # 加号圆圈（中心 1012,148）

    # 底部四 Tab（图标行+文字行整体），中心 x = 135/405/675/945
    "TAB_WECHAT": (75, 2130, 120, 150),
    "TAB_CONTACTS": (345, 2130, 120, 150),
    "TAB_DISCOVER": (615, 2130, 120, 150),
    "TAB_ME": (885, 2130, 120, 150),

    # ---------------- 搜索页
    "SEARCH_INPUT": (120, 100, 840, 100),        # 搜索页输入框（中心 450,150）

    # ---------------- 朋友圈
    "MOMENTS_SCROLL_ZONE": (0, 350, 1080, 1650),
}

#: 基准整数常量（首页会话条目：ITEM_H=194，首条目顶 y=208，头像列 x30~190）
_BASE_INTS = {
    "HOME_ITEM_Y0": 208,
    "HOME_ITEM_H": 194,
}

_cache = {}
_cache_scale = None


def _scaled(name):
    """按当前分辨率缩放常量（带缓存；分辨率变了自动失效）。"""
    global _cache_scale
    sc = _AL.scale()
    if sc is not _cache_scale:
        _cache.clear()
        _cache_scale = sc
    if name in _cache:
        return _cache[name]
    if name in _BASE_RECTS:
        val = sc.rect(*_BASE_RECTS[name])
    else:
        val = sc.num(_BASE_INTS[name])
    _cache[name] = val
    return val


def __getattr__(name):
    """模块级惰性缩放：`layout.SEND_BTN` 返回**当前分辨率**下的 Rect。

    这样所有历史调用点（wechat_tools / quote_reply / scanner / run_loop …）
    不用改一行代码就自动获得跨分辨率能力；同时避免在 import 时就去探测
    设备（导入本模块的进程可能根本没有连接手机）。
    """
    if name in _BASE_RECTS or name in _BASE_INTS:
        return _scaled(name)
    raise AttributeError("module %r has no attribute %r" % (__name__, name))


def __dir__():
    return sorted(set(globals()) | set(_BASE_RECTS) | set(_BASE_INTS))


# ------------------------------------------------------------------ 工具函数
def refresh(w=None, h=None):
    """分辨率变化后刷新缓存；给了 w/h 就直接绑定（省一次 adb）。"""
    if w and h:
        _AL.bind_screen(w, h)
    _AL.reset()
    _cache.clear()
    return _AL.scale()


def scale_info():
    """当前生效的缩放器（排查用；启动日志里打一行就能立刻看出对不对）。"""
    return _AL.scale()


def base_rect(name):
    """取 1080x2340 基准值（调试/标定用，不参与实际点击）。"""
    if name in _BASE_RECTS:
        return Rect(*_BASE_RECTS[name])
    if name in _BASE_INTS:
        return _BASE_INTS[name]
    raise KeyError(name)


def home_item_rect(index, avatar_only=False):
    """首页第 index 条会话（0 起）的 Rect；avatar_only=True 只含头像列。"""
    y = HOME_ITEM_Y0 + HOME_ITEM_H * index
    if avatar_only:
        return Rect(30, y, 160, HOME_ITEM_H)
    return Rect(0, y, 1080, HOME_ITEM_H)
