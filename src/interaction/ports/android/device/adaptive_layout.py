# -*- coding: utf-8 -*-
"""adaptive_layout.py — 跨设备自适应布局与语义特征动态定位引擎。

解决痛点：
  避免写死 1080x2340 绝对像素，支持手机、平板、折叠屏及任意 DPI/分辨率模式。
  采用「自底向上几何探测 + 语义特征锚定 + 分辨率等比缩放兜底」混合架构。

**2026-11-04 事故复盘（为什么这个文件必须被真正用起来）**
  生产层（layout.py）的 Rect 常量全是 1080x2340 的手工标定值，而设备实际跑在
  1800x3900。于是「点搜索图标」点到标题、「点输入框」点到消息气泡、「点发送」
  点到消息气泡——直接造成发错群 / 发不出 / 走错界面三连。
  本模块的 `LayoutScale` 是那次事故前就写好的正解（宽高比 1080/2340 =
  1800/3900 = 0.4615，单个 1.667 等比即可精确映射），但它当时只在
  `detect_home_search` 的最后一层兜底里被调用过一次，生产路径根本没用。
  现在 layout.py 通过模块级 `__getattr__` 统一走这里，**所有** Rect 自动缩放。

设计约定：
  - `scale()` 永远返回当前真实分辨率的等比缩放器（首次访问探测 wm size 并缓存）
  - `detect_*` 在**探测不出可信值时返回 None**，绝不编一个值出来——
    "猜错"比"报错"危险得多（猜错会点到别的界面上，报错只是慢一拍）
"""

import logging
import os
import re
import subprocess

import cv2
import numpy as np

from .random_touch import Rect

log = logging.getLogger("device.adaptive_layout")

# 标定设计基准（layout.py / layout_consts.py 的历史标定分辨率）
BASE_W, BASE_H = 1080, 2340

# 微信专属颜色参数
GREEN_H_LO, GREEN_H_HI = 60, 90
GREEN_S_MIN, GREEN_V_MIN = 80, 80

#: 深色模式下聊天页背景灰度（1800x3900 实测 17）
BG_MAX = 22.0
#: 输入栏/输入框亮带灰度（实测：输入框 30~41，ADB Keyboard 细条 68~90）
BAND_MIN = 26.0
#: IME 细条灰度下限（"ADB Keyboard {ON}" 条实测 68+）
IME_STRIP_MIN = 60.0
#: 纯黑（手势导航区/系统黑边，实测 mean=0）
PURE_BLACK = 6.0


# ------------------------------------------------------------------ 分辨率探测
_PROJECT_ROOT = os.path.abspath(os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "..", ".."))
_ADB_PATH = os.environ.get(
    "WECHAT_ADB", os.path.join(_PROJECT_ROOT, "tools", "platform-tools", "adb"))
_SERIAL = os.environ.get("WECHAT_SERIAL", "YOUR_DEVICE_SERIAL")

_screen = None          # (w, h) 缓存
_warned = False


def probe_screen_size(timeout=5.0):
    """读当前逻辑分辨率（`wm size` 的 Override size 优先）。

    优先级原因：这台机器 `Physical size: 1080x2340`，但 `Override size:
    1800x3900` —— 实际渲染与 adb tap 坐标都用 Override。只看 Physical 会
    把整套坐标算错，这正是本次事故的另一半。
    """
    try:
        out = subprocess.run(
            [_ADB_PATH, "-s", _SERIAL, "shell", "wm", "size"],
            capture_output=True, timeout=timeout).stdout.decode(errors="replace")
    except Exception:  # noqa: BLE001
        return None
    m = (re.search(r"Override size:\s*(\d+)x(\d+)", out)
         or re.search(r"Physical size:\s*(\d+)x(\d+)", out))
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def bind_screen(w, h):
    """外部已知分辨率时直接绑定（DeviceCtl / StreamCapture 已探测过就省一次 adb）。"""
    global _screen
    w, h = int(w), int(h)
    if w > 0 and h > 0:
        _screen = (w, h)


def screen_size():
    """当前分辨率 (w, h)；探测不到返回 None（不要用 BASE 冒充真实值）。"""
    global _screen, _warned
    if _screen is None:
        _screen = probe_screen_size()
        if _screen is None and not _warned:
            _warned = True
            log.warning("adaptive_layout: 探测不到屏幕分辨率，布局按 %dx%d 基准"
                        "（未缩放）处理", BASE_W, BASE_H)
    return _screen


class LayoutScale:
    """分辨率弹性缩放适配器（1080x2340 基准 → 实际分辨率）。"""

    def __init__(self, w: int, h: int):
        self.w = int(w)
        self.h = int(h)
        self.sx = self.w / float(BASE_W)
        self.sy = self.h / float(BASE_H)

    def rect(self, x: int, y: int, w: int, h: int) -> Rect:
        return Rect(int(round(x * self.sx)), int(round(y * self.sy)),
                    max(1, int(round(w * self.sx))),
                    max(1, int(round(h * self.sy))))

    def point(self, x: int, y: int) -> tuple:
        return int(round(x * self.sx)), int(round(y * self.sy))

    def num(self, v) -> int:
        return int(round(v * self.sy))

    def __repr__(self):
        return "LayoutScale(%dx%d, sx=%.3f, sy=%.3f)" % (
            self.w, self.h, self.sx, self.sy)


_scale_cache = None


def scale(refresh=False):
    """当前分辨率的 LayoutScale（缓存；探测不到时退回 1.0 不改行为）。"""
    global _scale_cache
    if refresh or _scale_cache is None:
        sz = screen_size()
        _scale_cache = LayoutScale(*sz) if sz else LayoutScale(BASE_W, BASE_H)
        log.info("adaptive_layout: %r", _scale_cache)
    return _scale_cache


def reset():
    """分辨率变了（改 wm size / 换设备）后清缓存。"""
    global _screen, _scale_cache
    _screen = None
    _scale_cache = None


# ------------------------------------------------------------------ 输入栏 / 输入框
def _central_rows(img):
    """底部窄带的逐行均值（只取中间 x 段，避开两侧的语音/表情/加号图标）。"""
    h, w = img.shape[:2]
    gray = img if img.ndim == 2 else cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    x0, x1 = int(w * 0.20), int(w * 0.80)
    return gray[:, x0:x1]


def detect_input_bar(img):
    """自适应探测聊天页底部输入栏（返回 `(input_top_y, input_rect)`）。

    算法（2026-11-04 重写，旧版在这台机器上**必然返回错值**）：
      旧版从 `y=h-60` 往上扫，第一行 mean<25 就 break。而本机 y≥3766 是
      手势导航区，mean 恒为 0.00 —— 第一次迭代就 break，永远返回 y=3852
      （屏幕最底部、纯黑、什么都没有），且因为宽>200 通过了调用方的
      "检测成功"判断，于是**主动采用错坐标**，连兜底都不走。
      更隐蔽的是 y=3850 那 12 行白色手势条：它会骗过"找亮带"的写法。

    新版：在底部 16% 内找「背景(<=22) → 连续亮带(>=26)」的跃变，且
      ① 亮带必须连续 ≥ max(60, 2.5%h) 高（白色手势条只有 ~12 行，被排除）
      ② 跃变位置必须落在屏幕下 14%（y >= 0.86h），否则多半是消息气泡
      ③ 找不到就返回 (None, None) —— 让调用方退回缩放后的常量，
         **绝不再编一个看起来合理的值**。

    实测（1800x3900，ADB Keyboard 弹起）：返回 top=3537、rect y 3547~3708，
    与真机输入框 3550~3700 吻合。
    """
    h, w = img.shape[:2]
    gray = _central_rows(img)
    y_lo = int(h * 0.84)
    rows = gray[y_lo:h, :].mean(axis=1)
    n = len(rows)
    if n <= 0:
        return None, None

    min_run = max(60, int(h * 0.025))
    best = None
    for i in range(0, n - min_run):
        if rows[i] > BG_MAX:          # 需要一行"背景"作为跃变起点
            continue
        j = i + 1
        while j < n and rows[j] >= BAND_MIN:
            j += 1
        if j - i - 1 < min_run:       # 亮带太短（手势条/单个图标）
            continue
        y_top = y_lo + i + 2
        if y_top < int(h * 0.86):     # 太高：是气泡，不是输入栏
            continue
        # 输入栏下界：遇到 IME 细条或纯黑就截断
        y_bot = y_lo + j - 6
        for k in range(i + min_run, j):
            if rows[k] >= IME_STRIP_MIN:
                y_bot = y_lo + k - 6
                break
        best = (y_top, max(y_top + 40, y_bot))   # 取最靠下的可信跃变

    if best is None:
        log.debug("detect_input_bar: 底部无可信输入栏跃变（页面非聊天页/正过渡）")
        return None, None
    y_top, y_bot = best
    bx, bw = int(w * 0.14), int(w * 0.68)
    rect = Rect(bx, y_top + 10, bw, max(50, y_bot - y_top - 20))
    log.debug("detect_input_bar: top=%d rect=%r", y_top, rect)
    return y_top, rect


# ------------------------------------------------------------------ 发送按钮
def detect_send_btn(img, ocr_items=None) -> Rect | None:
    """自适应寻找聊天页右下角绿色发送按钮。

    双通道检测：
      1. 截取屏幕右下角区域，OCR 检索'发送'两字；
      2. 提取微信绿色 (#07C160) 连通域质心。
    找不到返回 None（调用方必须自己决定怎么办，不要盲点一个常量）。
    """
    h, w = img.shape[:2]
    y0, x0 = int(h * 0.80), int(w * 0.65)
    crop = img[y0:, x0:]

    # 1) OCR 检索"发送"
    if ocr_items is not None:
        for it in ocr_items:
            if "发送" in (it.get("text") or ""):
                cx, cy = it.get("cx", 0), it.get("cy", 0)
                if cx > x0 and cy > y0:
                    return Rect(int(cx) - 60, int(cy) - 40, 120, 80)

    # 2) 绿色掩膜连通域
    try:
        hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
    except Exception:  # noqa: BLE001
        return None
    hh, ss, vv = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
    green = ((hh >= GREEN_H_LO) & (hh <= GREEN_H_HI)
             & (ss > GREEN_S_MIN) & (vv > GREEN_V_MIN)).astype(np.uint8)
    n, _labels, stats, cents = cv2.connectedComponentsWithStats(green)
    best, best_area = None, 0
    for k in range(1, n):
        area = stats[k, cv2.CC_STAT_AREA]
        if area > best_area:
            best, best_area = k, area

    if best is not None and best_area > 300:
        cx = int(cents[best][0]) + x0
        cy = int(cents[best][1]) + y0
        bw = max(80, int(stats[best, cv2.CC_STAT_WIDTH] * 1.1))
        bh = max(60, int(stats[best, cv2.CC_STAT_HEIGHT] * 1.1))
        return Rect(cx - bw // 2, cy - bh // 2, bw, bh)

    return None


# ------------------------------------------------------------------ 首页
def detect_home_tabs(img, ocr_items=None) -> tuple:
    """自适应探测首页底部 Tab 栏（微信/通讯录/发现/我）。

    不依赖绝对高度，在屏幕底部 18% 区间内动态检索 Tab 文字与位置。
    返回: (is_home, tabs_dict)
    """
    h, w = img.shape[:2]
    if ocr_items is None:
        try:
            from ..perception.ocr_engine import run_ocr
            ocr_items = run_ocr(img)
        except Exception:  # noqa: BLE001
            return False, {}

    tab_names = ("微信", "通讯录", "发现", "我")
    found_tabs = {}
    for it in ocr_items:
        cy = it.get("cy", 0)
        cx = it.get("cx", 0)
        if cy > h * 0.82:
            text = (it.get("text") or "").strip()
            for name in tab_names:
                if text == name or (name in text and len(text) <= 4):
                    found_tabs[name] = (float(cx), float(cy))
                    break

    # 只要在底部区域捕获到 >=2 个标准 Tab 名字，即可确认为微信首页
    is_home = len(found_tabs) >= 2
    return is_home, found_tabs


def detect_home_search(img) -> Rect:
    """自适应探测首页右上角搜索放大镜图标。

    注意：这台机器上轮廓检测经常把标题栏当噪声，返回值可能偏左（实测中心
    (1482,246) vs 真实放大镜 (1604,193)）——所以**首页搜索一律走
    page_state.open_global_search()**（它用手工实测坐标 + Activity 校验 +
    同点重试），本函数只在没有 page_state 的场合当兜底。
    """
    h, w = img.shape[:2]
    # 右上角标题栏区域（避开顶部状态栏）
    y_min = int(h * 0.03)
    y_max = int(h * 0.10)
    x_min = int(w * 0.70)
    top_right = img[y_min:y_max, x_min:]
    gray = cv2.cvtColor(top_right, cv2.COLOR_BGR2GRAY)

    _, thresh = cv2.threshold(gray, 180, 255, cv2.THRESH_BINARY)
    contours, _ = cv2.findContours(thresh, cv2.RETR_EXTERNAL,
                                   cv2.CHAIN_APPROX_SIMPLE)

    cands = []
    for c in contours:
        x, y, cw, ch = cv2.boundingRect(c)
        if 15 < cw < 150 and 15 < ch < 150 and (cw * ch) > 300:
            cands.append((x + cw // 2, y + ch // 2, cw, ch))

    # 按 X 排序
    cands.sort(key=lambda item: item[0])
    if len(cands) >= 2:
        # 左侧为搜索图标，右侧为加号图标
        cx = cands[-2][0] + x_min
        cy = cands[-2][1] + y_min
        return Rect(cx - 50, cy - 50, 100, 100)
    elif len(cands) == 1:
        cx = cands[0][0] + x_min
        cy = cands[0][1] + y_min
        return Rect(cx - 50, cy - 50, 100, 100)

    # 比例兜底
    return scale().rect(835, 93, 110, 110)


def detect_quote_preview_band(img, input_bar_rect=None) -> tuple:
    """自适应计算引用预览条的垂直检测带 (y_start, y_end)。

    动态锚定在输入框顶部上方 0~350px 范围（旧常量按 1080x2340 校准，
    在 1800x3900 上整条带会落空）。输入栏探测不到时返回 None。
    """
    if input_bar_rect is None:
        top_y, _ = detect_input_bar(img)
    else:
        top_y = input_bar_rect.y

    if top_y is None:
        return None
    band_h = int(img.shape[0] * 0.09)
    return max(0, top_y - band_h), top_y + 30
