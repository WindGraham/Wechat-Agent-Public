# -*- coding: utf-8 -*-
"""quote_reply.py — 长按消息菜单识别 + 引用回复流程（action 层）。

移植自旧仓库 src/v2/longpress_menu.py，适配新包路径：
- normalize:   interaction.msglog.message_log
- Rect:        ..device.random_touch
- 布局常量:    ..perception.layout_consts（INPUT_BAR_Y0 / SEND_SCAN_ZONE / 绿掩膜阈值）
- 聊天气泡解析: ..perception.chat_parser.parse_chat
- 发送按钮 Rect: ..device.layout.SEND_BTN（与旧 SEND_BTN_RECT 同值 917,2033,135,86）

长按一条消息浮出深色圆角面板，9 个选项两行排列（上排 复制/转发/收藏/删除/多选，
下排 引用/提醒/翻译/搜一搜），每项"图标在上 + 短标签在下"，面板位置随被按气泡变化。
本模块只认文字标签（图标不识别），点击点 = 标签文字中心。

- detect_longpress_menu(img, ocr_items)：OCR 项里找 9 个短标签，精确匹配优先、
  归一化模糊匹配兜底；>=6 个不同标签命中且通过面板聚类校验
  （y 聚成 1~2 行、行间距 ~200px、行内 x 均匀分布）才认定菜单展开。
- quote_reply(dev, ...)：找目标消息 -> 长按气泡 -> 验菜单 -> 点"引用" ->
  验输入栏引用预览条 -> 输入 -> 验发送按钮 -> 发送。每一步失败返回带原因的
  dict，绝不硬点。

dev 协议（可注入假 dev 测试）：
  必需：capture_bytes() -> BGR ndarray；input_text(text)
  点按：dev.tap_rect(Rect)（DeviceCtl 主 API）或 dev.tap(x, y)（假 dev）
  长按：dev.long_press_rect(Rect)（DeviceCtl 主 API）或
        dev.long_press(x, y, dwell_ms)（假 dev）
  可选：wait_random(lo_ms, hi_ms)
"""

import logging
import re
import random
import time
from difflib import SequenceMatcher

import cv2

from ....msglog.message_log import normalize
from ..device import layout
from ..device.random_touch import Rect
from ..device.adaptive_layout import detect_input_bar, detect_send_btn, detect_quote_preview_band
from ..perception import layout_consts as LC
from ..perception.chat_parser import parse_chat

log = logging.getLogger("action.quote_reply")

LONGPRESS_OPTIONS = ("复制", "转发", "收藏", "删除", "多选",
                     "引用", "提醒", "翻译", "搜一搜")

MENU_MIN_HITS = 6                 # 至少命中多少个不同标签才认定菜单展开
#: 放宽阈值：第一次识别失败后的重试轮用（4 个标签 + 面板几何校验）。
#: 2026-09-09 实测：菜单弹了但 OCR 只认出 4~5 个标签 → 旧逻辑一次判死，
#: 菜单留在屏上变 PopupWindow，之后"微信不在前台"判定全挂、空转 5 分钟。
MENU_MIN_HITS_RELAXED = 4
ROW_SAME_GAP = 110                # 同一行标签 cy 差上限（行内抖动/OCR 框高差）
PANEL_ROW_GAP = (120, 360)        # 两行面板的行间距（实测 ~200px）
COL_GAP = (40, 330)               # 同行相邻标签 cx 间距合理区间（均匀分布，实测 ~150）

# 引用预览条判定带：输入栏顶 (LC.INPUT_BAR_Y0) 附近；聚焦态输入栏被顶起 ~115px，
# 预览条贴输入栏上方，故向上多留余量。
_PREVIEW_BAND = (LC.INPUT_BAR_Y0 - 340, LC.INPUT_BAR_Y0 + 130)


# ------------------------------------------------------------------ 菜单识别
def _item_cxy(it):
    """兼容 run_ocr 格式 (cx/cy) 与样本 .ocr.json 格式 (center/bbox)。"""
    if "cx" in it and "cy" in it:
        return float(it["cx"]), float(it["cy"])
    if "center" in it:
        c = it["center"]
        return float(c["x"]), float(c["y"])
    b = it.get("bbox") or {}
    return float(b.get("x", 0) + b.get("w", 0) / 2), \
        float(b.get("y", 0) + b.get("h", 0) / 2)


def _fuzzy_label(text):
    """对已知标签集合做归一化模糊匹配（OCR 小错容错）。
    2 字标签允许错 1 字（ratio>=0.5），3 字允许错 1 字（ratio>=0.6）。"""
    nt = normalize(text)
    if not (2 <= len(nt) <= 4):
        return None
    best_label, best_r = None, 0.0
    for label in LONGPRESS_OPTIONS:
        nl = normalize(label)
        if abs(len(nt) - len(nl)) > 1:
            continue
        r = SequenceMatcher(None, nt, nl).ratio()
        if r > best_r:
            best_label, best_r = label, r
    if best_label is None:
        return None
    threshold = 0.5 if min(len(nt), len(normalize(best_label))) <= 2 else 0.6
    return best_label if best_r >= threshold else None


def _collect_hits(ocr_items):
    """OCR 项 -> 标签命中点列表 [{label, cx, cy, exact}]。精确优先：
    某标签有精确命中时丢弃它的模糊命中。"""
    hits = []
    for it in ocr_items:
        text = (it.get("text") or "").strip()
        if not text or len(text) > 4:
            continue
        cx, cy = _item_cxy(it)
        if text in LONGPRESS_OPTIONS:
            hits.append({"label": text, "cx": cx, "cy": cy, "exact": True})
            continue
        label = _fuzzy_label(text)
        if label:
            hits.append({"label": label, "cx": cx, "cy": cy, "exact": False})
    exact_labels = {h["label"] for h in hits if h["exact"]}
    return [h for h in hits if h["exact"] or h["label"] not in exact_labels]


def _row_group(hits):
    """按 cy 聚行：相邻点 cy 差 <= ROW_SAME_GAP 归同一行。返回 [ [hit...], ... ]。"""
    rows = []
    for h in sorted(hits, key=lambda h: h["cy"]):
        if rows and h["cy"] - rows[-1][-1]["cy"] <= ROW_SAME_GAP:
            rows[-1].append(h)
        else:
            rows.append([h])
    return rows


def _trim_row_x(row):
    """行内按 cx 排序，在间距异常处断开，保留最长均匀段（剔除非面板的同名杂点）。"""
    pts = sorted(row, key=lambda h: h["cx"])
    best, cur = [], []
    for h in pts:
        if cur and not (COL_GAP[0] <= h["cx"] - cur[-1]["cx"] <= COL_GAP[1]):
            if len(cur) > len(best):
                best = cur
            cur = []
        cur.append(h)
    if len(cur) > len(best):
        best = cur
    return best


def _dedupe_labels(pts):
    """同名歧义：保留精确命中；都是精确/都是模糊时保留先出现的。"""
    by_label = {}
    for h in pts:
        cur = by_label.get(h["label"])
        if cur is None or (h["exact"] and not cur["exact"]):
            by_label[h["label"]] = h
    return by_label


def detect_longpress_menu(img, ocr_items, min_hits=MENU_MIN_HITS):
    """识别长按菜单是否展开。返回 {label: {"center": (cx, cy)}} 或 None。

    img 当前不参与判定（标签全靠 OCR），保留以便后续加面板底色校验。
    min_hits: 命中标签数门槛（默认 MENU_MIN_HITS=6；重试轮用
    MENU_MIN_HITS_RELAXED=4 放宽）。"""
    del img
    hits = _collect_hits(ocr_items)
    if len({h["label"] for h in hits}) < min_hits:
        return None
    rows = _row_group(hits)

    # 候选面板：单行，或行间距 ~200px 的相邻两行
    candidates = [[r] for r in rows]
    for r1, r2 in zip(rows, rows[1:]):
        med1 = sorted(h["cy"] for h in r1)[len(r1) // 2]
        med2 = sorted(h["cy"] for h in r2)[len(r2) // 2]
        if PANEL_ROW_GAP[0] <= med2 - med1 <= PANEL_ROW_GAP[1]:
            candidates.append([r1, r2])

    best = None
    for cand in candidates:
        pts = []
        for row in cand:
            pts.extend(_trim_row_x(row))
        by_label = _dedupe_labels(pts)
        n = len(by_label)
        if n < min_hits:
            continue
        if len(cand) == 2:      # 两行面板每行至少 2 项（实测 5+4）
            row_labels = [{h["label"] for h in _trim_row_x(row)} for row in cand]
            if min(len(s) for s in row_labels) < 2:
                continue
        if best is None or n > len(best):
            best = by_label
    if best is None:
        return None
    return {label: {"center": (h["cx"], h["cy"])} for label, h in best.items()}


def _offset_items(items, dy, dx=0):
    """把裁剪图 OCR 出来的坐标加回全屏偏移（菜单/预览条判定用绝对坐标）。"""
    out = []
    for it in items or []:
        it2 = dict(it)
        for k in ("cx", "cy", "x0", "x1", "y0", "y1"):
            if isinstance(it2.get(k), (int, float)):
                it2[k] = it2[k] + (dy if k in ("cy", "y0", "y1") else dx)
        out.append(it2)
    return out


def _ocr_crop(dev, ocr_fn, y0, y1, dx=0, dy=None):
    """裁剪一段屏再 OCR，坐标加回全屏（2026-09-09 提速）。

    全屏 OCR 1.7s，裁 400px 带只要 0.3~0.8s；菜单/预览条判定只关心局部。
    """
    img = dev.capture_bytes()
    h = img.shape[0]
    y0 = max(0, min(h - 1, int(y0)))
    y1 = max(y0 + 1, min(h, int(y1)))
    crop = img[y0:y1, :]
    return _offset_items(ocr_fn(crop), dy if dy is not None else y0, dx)


def open_longpress_menu(dev, rect, ocr_fn, sleep_fn, tries=3):
    """长按气泡 → 多轮截屏识别菜单（提高鲁棒性）。返回 (menu, err)。

    只长按**一次**（重复长按会把菜单关掉）；之后最多 tries 轮"等一会 →
    截屏 → OCR → 识别"，第一轮严格（>=6 标签），后续轮放宽到 4 标签。
    识别不到就返回 (None, 原因)，由调用方负责收现场。
    """
    last_err = "长按后未检测到菜单展开（长按未生效？）"
    # 长按点可能有偏差（OCR 框中心 vs 真实气泡）：第一轮按原位，失败后
    # 再上/下各偏 50px 各试一次（2026-09-09 实测同一目标偶发不弹菜单）。
    # 但"长按被识别为双击"（返回特征错误）时停止偏移重按——预览页刚
    # Back 回来，继续按只会再点出预览（2026-10-20）。
    for dy in (0, -50, 50):
        press = rect if dy == 0 else Rect(rect.x, rect.y + dy, rect.w, rect.h)
        menu, err = _press_and_read_menu(dev, press, ocr_fn, sleep_fn, tries)
        if menu is not None:
            return menu, ""
        last_err = err or last_err
        if err and err.startswith("长按被识别为双击"):
            break
    return None, last_err


def _press_and_read_menu(dev, rect, ocr_fn, sleep_fn, tries):
    """长按一次 + 多轮截屏识别菜单（返回 (menu, err)）。"""
    _dev_long_press(dev, rect)
    last_err = "长按后未检测到菜单展开（长按未生效？）"
    # 菜单只可能在按下气泡的上下附近（两行 9 项，高度约 400px）——裁一条
    # 900px 带 OCR（0.6s）而不是全屏（1.7s）。裁剪 OCR 失败退回全屏。
    band0 = int(rect.y) - 520
    band1 = int(rect.y) + int(rect.h) + 420
    for i in range(max(1, tries)):
        # 2026-10-21：菜单弹出动画实测 ~200ms，旧的首轮 450~800ms 白等。
        # 现在首轮 220~360ms，靠后续轮（300~450ms）兜底——识别失败才等，
        # 成功路径直接省下 0.3~0.5s。用户点题：别把时间花在"猜"上。
        _dev_wait(dev, sleep_fn, 220 if i == 0 else 300,
                  360 if i == 0 else 450)
        try:
            try:
                items = _ocr_crop(dev, ocr_fn, band0, band1)
            except Exception:      # 裁剪 OCR 失败退回全屏
                log.debug("open_longpress_menu: 裁剪 OCR 失败，退回全屏")
                img = dev.capture_bytes()
                items = ocr_fn(img)
        except Exception as e:  # noqa: BLE001 — OCR/截图失败不放弃，继续重试
            last_err = f"截图/OCR 失败: {type(e).__name__}: {e}"
            log.warning("open_longpress_menu: %s（第 %d/%d 轮）",
                        last_err, i + 1, tries)
            continue
        menu = detect_longpress_menu(None, items)
        if menu is not None:
            if i:
                log.info("open_longpress_menu: 第 %d 轮命中（严格阈值未中，"
                         "放宽后识别到 %d 个标签）", i + 1, len(menu))
            return menu, ""
        menu = detect_longpress_menu(None, items,
                                     min_hits=MENU_MIN_HITS_RELAXED)
        if menu is not None:
            log.info("open_longpress_menu: 第 %d 轮放宽阈值命中（%d 个标签）",
                     i + 1, len(menu))
            return menu, ""
        # 菜单没识别到：先排除"长按被拆成双击"——双击消息会进全屏预览页
        # （TextPreviewUI），这时再按上下偏移只会往预览页里瞎点。Back
        # 收回聊天页并向上层报特征错误（2026-10-20 用户复盘）。
        act = _dev_current_activity(dev)
        if _PREVIEW_UI_MARK in act:
            log.warning("open_longpress_menu: 长按触发了双击（%s），"
                        "Back 返回聊天页", act)
            _dev_back(dev)
            _dev_wait(dev, sleep_fn, 400, 700)
            return None, "长按被识别为双击（消息预览页），已 Back 返回"
        log.info("open_longpress_menu: 第 %d/%d 轮未识别到菜单"
                 "（带内 OCR 前 8 条：%s）", i + 1, tries,
                 [ (it.get("text") or "")[:12] for it in items[:8] ])
    return None, last_err


# ------------------------------------------------------------------ dev 适配
def _dev_tap(dev, x, y, half=22):
    """点按 (x,y)；half = 点按框半边长（菜单项/小图标给大一点更稳）。"""
    if hasattr(dev, "tap_rect"):
        return dev.tap_rect(Rect(int(x) - half, int(y) - half,
                                 half * 2, half * 2))
    return dev.tap(int(x), int(y))


def _dev_tap_rect(dev, x, y, half=22):
    """显式点按（语义同上，供引用流程用更大的容错框）。"""
    return _dev_tap(dev, x, y, half=half)


def _dev_long_press(dev, rect):
    """长按气泡。DeviceCtl.long_press_rect 内置 1000~1500ms 随机按压
    （必须明显超过长按阈值，临界时长会被微信判成双击 → 全屏预览页）；
    假 dev 用 long_press(x, y, dwell_ms) 1000~1400ms 随机。"""
    if hasattr(dev, "long_press_rect"):
        return dev.long_press_rect(rect)
    cx, cy = rect.center
    return dev.long_press(int(cx), int(cy), random.randint(1000, 1400))


def _dev_current_activity(dev):
    """当前 Activity 全名；设备不支持/读失败返回 ""（调用方按未知处理）。"""
    fn = getattr(dev, "get_current_activity", None)
    if not callable(fn):
        return ""
    try:
        return fn() or ""
    except Exception:  # noqa: BLE001 — 读不到不阻塞主流程
        return ""


def _dev_back(dev):
    """按一次返回键。设备不支持返回 False。"""
    fn = getattr(dev, "back", None)
    if callable(fn):
        try:
            fn()
            return True
        except Exception:  # noqa: BLE001
            return False
    fn = getattr(dev, "key_event", None)
    if callable(fn):
        try:
            fn("KEYCODE_BACK")
            return True
        except Exception:  # noqa: BLE001
            return False
    return False


#: 微信"双击消息 = 全屏预览"页的 Activity 特征。长按被拆成两次点按时
#: 就会跳进这个页，后续菜单 OCR/引用/发送全部错位（2026-10-20 事故）。
_PREVIEW_UI_MARK = "TextPreviewUI"


def _dev_wait(dev, sleep_fn, lo_ms, hi_ms):
    if hasattr(dev, "wait_random"):
        dev.wait_random(lo_ms, hi_ms)
    else:
        sleep_fn(random.uniform(lo_ms, hi_ms) / 1000.0)


def _default_ocr(img):
    from ..perception.ocr_engine import run_ocr
    return run_ocr(img)


# ------------------------------------------------------------------ 校验辅助
def _title_from_items(ocr_items):
    """标题栏文本（跳过左上角未读数胶囊），供 parse_chat 当 raw_title 用。"""
    parts = [it for it in ocr_items
             if 90 <= _item_cxy(it)[1] <= 190 and 300 <= _item_cxy(it)[0] <= 780]
    parts.sort(key=lambda it: _item_cxy(it)[0])
    return "".join((it.get("text") or "").strip() for it in parts)


def _looks_like_quote_bubble(e):
    """判断气泡是不是"引用回复气泡"（长按它的引用条弹的是另一套菜单）。

    两种识别口径（2026-09-09 实测）：
      1) parse_chat 明确标了 content_type="quote"；
      2) 内容形如 `被引原文\n陈曦：正文` —— 引用气泡的 content 是
         quote_text + "\n" + 正文，第二行以"发送者："开头。
    """
    if (e.get("content_type") or "") == "quote":
        return True
    content = e.get("content") or ""
    if "\n" not in content:
        return False
    _head, _, tail = content.partition("\n")
    return bool(re.match(r"^[^：\n]{1,20}：", tail.strip()))


def _find_target(elements, match_text, match_sender):
    """按 content 包含 match_text、sender 匹配 match_sender 过滤，取最后一条命中。

    2026-09-09 修复（"找到了消息却点不了引用"）：引用气泡的 content 里带着
    被引原文（`quote_text + "\n" + 正文`），所以搜原消息时会先命中"引用了它的
    那条消息"。长按引用气泡的**引用条**弹出的是"跳到引用位置"菜单（没有
    "引用"项）→ 判定失败。这里优先取非引用气泡；实在只有引用气泡命中才退回。
    """
    nt = normalize(match_text) if match_text else ""
    ns = normalize(match_sender) if match_sender else ""
    best_exact = None       # 归一化后完全相等（最可信）
    best_plain = None       # 普通气泡（非引用气泡）
    best_quote = None       # 引用气泡兜底
    for e in elements:
        if e.get("type") != "message_bubble":
            continue
        if match_text:
            nc = normalize(e.get("content") or "")
            hit = (nt in nc) if nt else (match_text in (e.get("content") or ""))
            if not hit:
                continue
        if match_sender:
            fields = [e.get("sender") or "", e.get("sender_nickname") or ""]
            if not any(ns and (ns in normalize(f) or normalize(f) in ns and normalize(f))
                       for f in fields):
                continue
        nc = normalize(e.get("content") or "")
        if nt and nc == nt:
            best_exact = e
        elif _looks_like_quote_bubble(e):
            best_quote = e
        else:
            best_plain = e
    return best_exact or best_plain or best_quote


def _quote_preview_visible(ocr_items, target_content, band=None):
    """输入栏上方是否出现引用预览条：判定带内 OCR 文本与被引用内容有重合。

    band: 判定带 (y0, y1)。调用方若已按自适应带（detect_quote_preview_band）
    裁剪 OCR，必须把该带传进来——本函数默认的旧常量 _PREVIEW_BAND 是按
    1080x2340 校准的（LC.INPUT_BAR_Y0=2110），在 1800x3900 上预览条实际
    渲染在 y≈3600，旧带会把所有候选项过滤掉 → 永远判 False
    （2026-10-20 真机定位：引用流程"点引用未生效"连续失败的根因）。
    """
    tn = normalize((target_content or "").split("\n")[0])
    if len(tn) < 2:
        return False
    y0, y1 = band if band is not None else _PREVIEW_BAND
    head = tn[:8]
    for it in ocr_items:
        cx, cy = _item_cxy(it)
        if not (y0 <= cy <= y1):
            continue
        itn = normalize(it.get("text") or "")
        if not itn or itn == normalize("发送消息"):
            continue
        if head in itn or (len(itn) >= 2 and itn in tn):
            log.info("quote preview matched: %r", it.get("text"))
            return True
    return False


def _find_send_btn_crop(dev, ocr_fn):
    """裁剪式找发送按钮（约 0.3~0.5s），找不到退回全屏。

    发送按钮永远在右下角（聚焦/引用态会顶起几十像素），裁 40%×20% 区域
    OCR 就够；全屏 OCR 1.7s。
    """
    try:
        import cv2
        import numpy as np
        img = dev.capture_bytes()
        h, w = img.shape[:2]
        y0, x0 = int(h * 0.80), int(w * 0.62)
        crop = img[y0:, x0:]
        # 1) OCR 找"发送"（裁剪图内任意位置）
        for it in ocr_fn(crop):
            if "发送" in (it.get("text") or ""):
                cx, cy = _item_cxy(it)
                return int(cx) + x0, int(cy) + y0
        # 2) 绿色掩膜兜底（**在裁剪图上做**，不能复用 _find_send_btn——
        #    它按全屏坐标硬编码 green[1800:2280, 850:1080]，喂裁剪图会切出
        #    空数组 → OpenCV 段错误，2026-09-09 实测）
        hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
        hh, ss, vv = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
        green = ((hh >= LC.GREEN_H_LO) & (hh <= LC.GREEN_H_HI)
                 & (ss > LC.GREEN_S_MIN)
                 & (vv > LC.GREEN_V_MIN)).astype(np.uint8)
        n, _labels, stats, cents = cv2.connectedComponentsWithStats(green)
        best, best_area = None, 0
        for k in range(1, n):
            area = stats[k, cv2.CC_STAT_AREA]
            if area > best_area:
                best, best_area = k, area
        if best is not None and best_area > 400:
            return (int(cents[best][0]) + x0, int(cents[best][1]) + y0)
    except Exception:  # noqa: BLE001
        log.debug("_find_send_btn_crop 失败，退回全屏")
    img = dev.capture_bytes()
    return _find_send_btn(img, ocr_fn(img))


def _send_btn_visible(img, ocr_items):
    """发送按钮存在性校验（宽区域版）。"""
    return _find_send_btn(img, ocr_items) is not None


def _find_send_btn(img, ocr_items):
    """动态定位发送按钮中心 (cx, cy)。

    引用预览条/输入栏聚焦会把按钮顶起不同高度，固定坐标必偏
    （2026-08-08 实测：引用态下 SEND_BTN 标定点按空）。
    OCR "发送" 文字优先（区域：右下 x>850, y 1850~2280），绿色掩膜兜底。"""
    # 1) OCR "发送" 文字
    for it in ocr_items:
        cx, cy = _item_cxy(it)
        if "发送" in (it.get("text") or "") and cx > 850 and 1800 < cy < 2280:
            return int(cx), int(cy)
    # 2) 绿色掩膜最大连通域中心
    if img is not None:
        import numpy as np
        hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
        h, s, v = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
        green = ((h >= LC.GREEN_H_LO) & (h <= LC.GREEN_H_HI)
                 & (s > LC.GREEN_S_MIN) & (v > LC.GREEN_V_MIN)).astype(np.uint8)
        region = green[1800:2280, 850:1080]
        n, _labels, stats, cents = cv2.connectedComponentsWithStats(region)
        best, best_area = None, 0
        for k in range(1, n):
            area = stats[k, cv2.CC_STAT_AREA]
            if area > best_area:
                best, best_area = k, area
        if best is not None and best_area > 400:    # 按钮级面积（防噪点）
            cx = int(cents[best][0]) + 850
            cy = int(cents[best][1]) + 1800
            log.info("send btn green mask center: (%d, %d) area=%d",
                     cx, cy, best_area)
            return cx, cy
    return None


# ------------------------------------------------------------------ 预览条清理
# 预览 pill 的 × 是小图标，OCR 读不出来（2026-08-08 真机实测）。
# 多行引用时 pill 变高、× 垂直居中漂移，固定坐标/固定文字带都不稳
# （用户实测多行引用卡输入框）——× 圆圈图标本身大小形态不变，
# 用模板匹配定位（assets/icon_templates/quote_close_x.png，TM_CCOEFF_NORMED
# 实测：有预览 1.00，无预览 <=0.51，阈值 0.75 宽裕）。
_CLOSE_TPL = None
_CLOSE_TPL_TRIED = False
_CLOSE_TPL_THRESH = 0.75
_CLOSE_ROI = (620, 1850, 860, 2300)      # x0, y0, x1, y1（× 只在这一带出没：
                                         # 聚焦/未聚焦/语音模式 pill 位置不同，
                                         # 多行引用还会再漂移，纵向放全）


def _close_template():
    global _CLOSE_TPL, _CLOSE_TPL_TRIED
    if not _CLOSE_TPL_TRIED:
        _CLOSE_TPL_TRIED = True
        from ..perception.icon_templates import load_templates
        all_tpls = load_templates()
        # 文件名按最后一段拆 variant：quote_close_x.png 会归到 "quote_close"
        tpls = all_tpls.get("quote_close_x") or all_tpls.get("quote_close") or []
        if tpls:
            _CLOSE_TPL = cv2.cvtColor(tpls[0], cv2.COLOR_BGR2GRAY) \
                if tpls[0].ndim == 3 else tpls[0]
    return _CLOSE_TPL


def find_preview_close_by_tpl(img):
    """模板匹配找引用预览条的 × 中心 (cx, cy)；找不到/模板缺失返回 None。"""
    tpl = _close_template()
    if tpl is None or img is None:
        return None
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
    x0, y0, x1, y1 = _CLOSE_ROI
    roi = gray[y0:y1, x0:x1]
    if roi.shape[0] < tpl.shape[0] or roi.shape[1] < tpl.shape[1]:
        return None
    res = cv2.matchTemplate(roi, tpl, cv2.TM_CCOEFF_NORMED)
    _, mx, _, ml = cv2.minMaxLoc(res)
    if mx < _CLOSE_TPL_THRESH:
        return None
    return (ml[0] + x0 + tpl.shape[1] // 2,
            ml[1] + y0 + tpl.shape[0] // 2)


# pill 文字带（兜底路径用）：预览条无论聚焦/未聚焦都贴输入栏地带，
# 正常聊天消息不会出现在这个高度
_PREVIEW_PILL_BAND = (1950, 2160)
_PREVIEW_CLOSE_X = 728
_PREVIEW_IGNORE = ("ADB Keyboard", "按住说话", "发送")


def find_quote_preview_close(ocr_items, band=None, close_x=None):
    """引用预览条关闭按钮中心 (cx, cy, pill_text)；无预览返回 None。

    兜底路径（模板缺失时用）：检测 pill 文字。pill_text 用于点完后复验
    （同文消失才算点掉，防止对无关 OCR 噪声补点误触输入框）。
    band/close_x 自适应（旧常量按 1080x2340 校准，1800x3900 上 pill 在
    y≈3642、× 在 x≈1553，2026-10-20 实测）。
    """
    y0, y1 = band if band is not None else _PREVIEW_PILL_BAND
    cx_def = close_x if close_x is not None else _PREVIEW_CLOSE_X
    for it in ocr_items:
        cx, cy = _item_cxy(it)
        if not (y0 <= cy <= y1):
            continue
        raw = (it.get("text") or "").strip()
        if not raw or any(k in raw for k in _PREVIEW_IGNORE):
            continue
        return cx_def, int(cy), raw
    return None


def dismiss_quote_preview(dev, ocr_fn=None):
    """存在引用预览条则点 × 关掉（发送失败后的状态清理）。
    模板匹配主路径（多行 pill 也稳）；模板缺失退 pill 文字法。
    点完复验，最多补点一次。返回是否清除。"""
    ocr_fn = ocr_fn or _default_ocr
    use_tpl = _close_template() is not None
    pill = None
    for attempt in range(2):
        try:
            img = dev.capture_bytes()
        except Exception:
            log.exception("dismiss_quote_preview capture failed")
            return False
        if use_tpl:
            pos = find_preview_close_by_tpl(img)
            if pos is None:
                return attempt > 0 or pill is None
            _dev_tap(dev, pos[0], pos[1])
            _dev_wait(dev, time.sleep, 300, 700)
            log.info("quote preview × tapped (tpl) @%s attempt %d", pos, attempt)
            continue
        # 兜底：pill 文字法（自适应带 + 自适应 × 坐标：带取输入栏上方，
        # × 取输入栏右缘内侧——旧常量是 1080x2340 的坐标，新分辨率下
        # 点到虚空，2026-10-20 实测）
        try:
            items = ocr_fn(img)
        except Exception:
            log.exception("dismiss_quote_preview ocr failed")
            return False
        try:
            from ..device.adaptive_layout import detect_input_bar
            _bar_top, bar_rect = detect_input_bar(img)
            band = (max(0, _bar_top - 350), _bar_top + 30)
            close_x = int(bar_rect.x + bar_rect.w - 60) if bar_rect \
                else None
        except Exception:  # noqa: BLE001 — 自适应失败退回旧常量
            band = close_x = None
        found = find_quote_preview_close(items, band=band, close_x=close_x)
        if found is None:
            return pill is not None or attempt > 0
        if pill is not None and normalize(found[2]) != normalize(pill):
            return True                 # 原 pill 已消失，残留的是别的噪声
        pill = found[2]
        _dev_tap(dev, found[0] + attempt * 30, found[1])
        _dev_wait(dev, time.sleep, 300, 700)
        log.info("quote preview close tapped @(%d,%d) (attempt %d)",
                 found[0], found[1], attempt)
    # 最后确认一次
    try:
        img = dev.capture_bytes()
        if use_tpl:
            return find_preview_close_by_tpl(img) is None
        items = ocr_fn(img)
        try:
            from ..device.adaptive_layout import detect_input_bar
            _bar_top, bar_rect = detect_input_bar(img)
            band = (max(0, _bar_top - 350), _bar_top + 30)
            close_x = int(bar_rect.x + bar_rect.w - 60) if bar_rect \
                else None
        except Exception:  # noqa: BLE001
            band = close_x = None
        return find_quote_preview_close(items, band=band,
                                        close_x=close_x) is None
    except Exception:
        return False


def _sent_visible(ocr_items, reply_text, input_bar_y=None):
    """轻验证：内容区出现回复文本（不判失败，仅标记——防重复发送，同
    wechat_tools._send_once 先例）。

    input_bar_y: 输入栏顶 y（自适应）；缺省用 LC.INPUT_BAR_Y0——那是
    1080x2340 的旧值，新分辨率下会跳过 2110~3700 的一大片内容区。
    """
    rn = normalize(reply_text)
    if not rn:
        return False
    y_cut = input_bar_y if input_bar_y is not None else LC.INPUT_BAR_Y0
    head = rn[:8]
    for it in ocr_items:
        if _item_cxy(it)[1] >= y_cut:
            continue
        itn = normalize(it.get("text") or "")
        if head in itn or (itn and itn in rn):
            return True
    return False


def _voice_mode_item(ocr_items):
    """语音模式的"按住说话"项（cy>1900）。引用预览条会把栏顶起/压下，
    位置不固定，全底部扫描而不是固定裁剪带。找不到返回 None。"""
    for it in ocr_items:
        t = it.get("text") or ""
        if "按住" in t and "说话" in t and _item_cxy(it)[1] > 1900:
            return it
    return None


def _close_menu_if_open(dev, ocr_fn):
    """长按菜单还开着就收掉（点菜单外右侧空白，气泡很少伸到 x>1000）。

    失败清理用：菜单残留会挡住后续页面判定和导航（2026-09-09 实测
    PopupWindow 让"微信不在前台"判定连挂，agent 空转数分钟）。

    加强：严格+放宽两档识别 → 中性点点掉 → 复验；复验仍开着就 BACK。
    """
    def _menu_open():
        try:
            img = dev.capture_bytes()
            items = ocr_fn(img)
        except Exception:
            log.exception("close menu check failed")
            return False
        return bool(detect_longpress_menu(img, items)
                    or detect_longpress_menu(img, items,
                                             min_hits=MENU_MIN_HITS_RELAXED))

    if not _menu_open():
        return False
    _dev_tap(dev, 1010, 600)
    _dev_wait(dev, time.sleep, 300, 600)
    if not _menu_open():
        log.info("longpress menu closed by neutral tap")
        return True
    try:
        dev.back()
        _dev_wait(dev, time.sleep, 300, 600)
    except Exception:
        log.exception("close menu: back failed")
    still = _menu_open()
    log.info("longpress menu closed by back（仍开着=%s）", still)
    return not still


# ------------------------------------------------------------------ 引用回复流程
def quote_reply(dev, match_text=None, match_sender=None, reply_text=None,
                ocr_fn=None, sleep_fn=None, target_rect=None, budget_s=12.0):
    """引用某条消息回复：当前聊天屏找目标 -> 长按 -> 点"引用" -> 输入 -> 发送。

    target_rect: 可选 Rect。调用方（dbchain 迭代定位：缩略图/弱匹配已确认
    目标气泡位置）直接传入时**跳过 find_target 的重新解析**，直接对该 rect
    长按——避免"定位到了却又找不到、随后朝反方向滚走"（R4 P1）。此时
    match_text 仅用于引用预览条的校验，请一并传入。

    返回 dict：成功 {"ok": True, "step": "sent", "verified": bool, "target": ...,
    "quote_tap": (x, y)}；失败 {"ok": False, "step": <失败步骤>, "error": <原因>}，
    失败后会尽力清理现场（收菜单/关预览条/清输入残留），不留脏状态。
    """
    t_start = time.time()

    def _left():
        """剩余预算（秒）。用户点题：不许无限重试，到点就收手报失败。"""
        return max(0.0, budget_s - (time.time() - t_start))

    def fail(step, error):
        log.warning("quote_reply fail @%s: %s（用时 %.1fs）",
                    step, error, time.time() - t_start)
        return {"ok": False, "step": step, "error": error,
                "elapsed": round(time.time() - t_start, 2)}

    def cleanup():
        """失败现场清理：收长按菜单 → 关引用预览条 → 清输入框残留。"""
        _close_menu_if_open(dev, ocr_fn)
        dismiss_quote_preview(dev, ocr_fn)
        try:
            dev.clear_text()
        except Exception:
            pass
        # 收尾兜底：若还停在双击放大出的全屏预览页，Back 回聊天——
        # 否则后续降级发送/下一条旅程都在错误的页面上操作（2026-10-20）。
        act = _dev_current_activity(dev)
        if _PREVIEW_UI_MARK in act:
            log.warning("cleanup: 仍在消息预览页（%s），Back 返回", act)
            _dev_back(dev)
            _dev_wait(dev, sleep_fn, 400, 700)

    # 开场清场：上一轮失败可能留下引用预览条。若不清，点"引用"后
    # 判据看到的是**旧预览**，会把完全没生效的操作判成成功，
    # 接着输入/发送就引用到了上一条消息（用户红线：宁失败不引错）。
    try:
        if dismiss_quote_preview(dev, ocr_fn):
            log.info("quote_reply: 开场清掉残留的引用预览条")
    except Exception:  # noqa: BLE001
        pass

    if not reply_text or not reply_text.strip():
        return fail("args", "reply_text 不能为空")
    if target_rect is None and not (match_text and match_text.strip()) \
            and not (match_sender and match_sender.strip()):
        return fail("args", "match_text / match_sender 至少给一个")
    ocr_fn = ocr_fn or _default_ocr
    sleep_fn = sleep_fn or time.sleep

    # 1. 找目标消息（给了 target_rect 就跳过重新解析，直接用调用方确认的位置）
    if target_rect is not None:
        rect = target_rect
        target = {"sender": match_sender or "", "content": match_text or ""}
        log.info("quote_reply 用调用方注入的 rect 长按: %r content=%r",
                 rect, (match_text or "")[:40])
    else:
        img = dev.capture_bytes()
        items = ocr_fn(img)
        _title, elements, _input_area, _actions, _extra = \
            parse_chat(img, items, _title_from_items(items))
        target = _find_target(elements, match_text, match_sender)
        if target is None:
            return fail("find_target",
                        f"当前屏未找到目标消息 match_text={match_text!r} "
                        f"match_sender={match_sender!r}")
        pos = target["position"]
        rect = Rect(pos["x"], pos["y"], pos["w"], pos["h"])
        if _looks_like_quote_bubble(target) and rect.h > 90:
            # 引用气泡上半是引用条（长按弹"跳到引用位置"菜单）→ 按正文区
            rect = Rect(rect.x, rect.y + int(rect.h * 0.45), rect.w,
                        max(60, int(rect.h * 0.55)))
            log.info("quote_reply: 目标是引用气泡，长按点下移到正文区 %r", rect)
        log.info("quote_reply target: sender=%r content=%r rect=%r",
                 target["sender"], target["content"][:40], rect)

    # 2+3. 长按气泡中心 → 多轮识别菜单（一次长按，最多 3 轮截屏识别；
    #      严格阈值未中时放宽到 4 个标签）。识别不到就收现场再失败——
    #      菜单残留会变 PopupWindow，挡住后续所有导航（2026-09-09 实测）。
    menu, menu_err = open_longpress_menu(dev, rect, ocr_fn, sleep_fn)
    if menu is None:
        closed = _close_menu_if_open(dev, ocr_fn)
        log.warning("quote_reply: 菜单未识别（%s），收现场=%s",
                    menu_err, closed)
        return fail("detect_menu", menu_err)
    if "引用" not in menu:
        cleanup()
        return fail("detect_menu", "菜单中无“引用”选项（该消息类型不支持引用）")
    qcx, qcy = menu["引用"]["center"]

    # 4+5. 点「引用」→ 验预览条（2026-10-21 重写：像素门 + 一次 OCR + 一次重试）
    #
    # 旧逻辑是「sleep 0.7~1.1s 判一次」×4 轮 + 补点 ×3 → 失败时要烧 12s。
    # 用户点题「不能让它总是失败总是重试」。改成分两层：
    #   * 只有"底部条带**像素变了**"才值得 OCR（变化检测 ~1ms，30Hz 轮询）
    #   * OCR 只做一次内容核对；对不上就检查菜单是否还开着，开着才补点一次，
    #     否则立刻收手（不盲点，防双击放大）
    # 最坏 3.5s，成功通常 0.5~0.9s。
    def _preview_band_img():
        img = dev.capture_bytes()
        h = int(img.shape[0])
        y0, y1 = int(h * 0.86), int(h * 0.97)
        return img[y0:y1, :], y0, y1

    def _band_changed(cur, base, thresh=40, min_px=300):
        import numpy as np
        if cur is None or base is None or cur.shape != base.shape:
            return True
        d = np.abs(cur.astype(np.int16) - base.astype(np.int16)).max(axis=2)
        return int((d > thresh).sum()) >= min_px

    def _alnum(x):
        return "".join(ch for ch in (x or "") if ch.isalnum())

    def _preview_check(y0, y1):
        """OCR 底部条带并核对引用内容（全/半角标点不敏感）。"""
        try:
            items = _ocr_crop(dev, ocr_fn, y0, y1)
        except Exception:  # noqa: BLE001
            items = ocr_fn(dev.capture_bytes())
            y0, y1 = _PREVIEW_BAND
        if _quote_preview_visible(items, target["content"], band=(y0, y1)):
            return True, items
        head = _alnum((target["content"] or "").split("\n")[0])[:8]
        if head:
            for it in items:
                itn = _alnum(it.get("text") or "")
                if head and head in itn and ("：" in it.get("text", "")
                                             or ":" in it.get("text", "")):
                    log.info("quote preview matched: %r", it.get("text"))
                    return True, items
        return False, items

    def _wait_preview(timeout=2.0):
        """等预览条出现：像素变化门 → OCR 核对 → 命中即返回。"""
        t0 = time.time()
        changed_at = None
        items = []
        while time.time() - t0 < timeout:
            cur, y0, y1 = _preview_band_img()
            if changed_at is None:
                if not _band_changed(cur, base_band):
                    time.sleep(0.04)
                    continue
                changed_at = time.time()
            ok, items = _preview_check(y0, y1)
            if ok:
                log.info("引用预览条命中（点后 %.2fs）", time.time() - t0)
                return True, items
            if time.time() - changed_at > 0.9:
                break
            time.sleep(0.05)
        return False, items

    base_band, _by0, _by1 = _preview_band_img()
    _dev_tap_rect(dev, qcx, qcy, half=32)
    ok_prev, items3 = _wait_preview(min(2.0, max(0.5, _left())))
    if not ok_prev:
        # 补点前必须确认菜单还开着：菜单若已关，(qcx,qcy) 就是气泡正文，
        # 再点一下 = 双击 → 微信把消息放大成全屏预览页（2026-10-20 事故）。
        act = _dev_current_activity(dev)
        if _PREVIEW_UI_MARK in act:
            log.warning("点引用后进入消息预览页（%s），Back 返回并放弃引用", act)
            _dev_back(dev)
            _dev_wait(dev, sleep_fn, 300, 500)
            cleanup()
            return fail("quote_preview", "点引用触发双击（消息预览页），已 Back 返回")
        menu_now = None
        try:
            menu_now = detect_longpress_menu(
                None, _ocr_crop(dev, ocr_fn, qcy - 500, qcy + 400))
        except Exception:  # noqa: BLE001
            menu_now = None
        if menu_now is not None and "引用" in menu_now:
            log.info("预览条未出现但菜单仍开着 → 补点一次「引用」")
            _dev_tap_rect(dev, qcx, qcy, half=32)
            ok_prev, items3 = _wait_preview(min(1.2, max(0.4, _left())))
        if not ok_prev:
            cleanup()
            log.warning("点引用后既没预览条、也没有可补点的菜单 → 快速放弃")
            return fail("quote_preview", "输入栏未出现引用预览条（点引用未生效）")

    # 5.5 确保文本输入框聚焦：
    # - 语音模式没有文本框，广播必然不上屏；且此时整个栏被预览条压下，
    #   语音切换钮/输入框都不在固定坐标——按"按住说话"实测行高定位
    #   （2026-08-09 用户实测"卡在引用之后输入不了信息"就是这个态）
    # - 文本模式未聚焦：点未聚焦坐标聚焦（预览条在上方，不冲突）
    # - 文本模式已聚焦（点引用自动聚焦）：不补点，保持现状
    voice = _voice_mode_item(items3)
    if voice is not None:
        cy = int(_item_cxy(voice)[1])
        # 语音切换钮/输入框的 x 按屏宽等比缩放（66/486 是 1080 宽坐标）
        try:
            _w = dev.capture_bytes().shape[1]
        except Exception:  # noqa: BLE001
            _w = 1080
        _xs = _w / 1080.0
        log.info("引用流程检测到语音模式（行高 %d），切文本模式并聚焦", cy)
        _dev_tap(dev, int(66 * _xs), cy)     # 语音/键盘切换钮与"按住说话"同行同高
        _dev_wait(dev, sleep_fn, 700, 1100)
        _dev_tap(dev, int(486 * _xs), cy)    # 文本输入框出现在同一行位置
        _dev_wait(dev, sleep_fn, 400, 800)
    elif not any("ADB Keyboard" in (it.get("text") or "") for it in items3):
        # 优先自适应定位输入框
        try:
            _, in_rect = detect_input_bar(dev.capture_bytes())
            dev.tap_rect(in_rect)
        except Exception:
            if hasattr(dev, "tap_rect"):
                dev.tap_rect(layout.CHAT_INPUT_BAR)
            else:
                _dev_tap(dev, 486, 2185)
        _dev_wait(dev, sleep_fn, 400, 800)

    # 6. 输入回复文本（现有输入链：ADBKeyBoard 分块广播，封装在 dev.input_text）
    # 预算护栏：打字本身要 1.5~3s（广播→落屏），剩余预算不够就别开始，
    # 免得打到一半超时、留下"有预览条但没内容"的脏状态。
    if _left() < 3.0:
        cleanup()
        return fail("input_budget", "剩余时间不足（%.1fs），放弃输入发送" % _left())
    dev.input_text(reply_text)
    _dev_wait(dev, sleep_fn, 250, 450)

    # 7. 验证发送按钮出现后点发送（动态定位：引用预览条会把按钮顶高）
    btn = _find_send_btn_crop(dev, ocr_fn)
    if btn is None:
        # 补一次聚焦+重输（首次聚焦未生效的兜底），仍不行再清理失败
        log.info("quote 输入未上屏，补聚焦重试一次")
        if hasattr(dev, "tap_rect"):
            dev.tap_rect(layout.CHAT_INPUT_BAR)
        else:
            _dev_tap(dev, 486, 2185)
        _dev_wait(dev, sleep_fn, 400, 700)
        dev.input_text(reply_text)
        _dev_wait(dev, sleep_fn, 500, 900)
        btn = _find_send_btn_crop(dev, ocr_fn)
    if btn is None:
        cleanup()
        return fail("send_button", "输入后发送按钮未出现（文本未上屏？）")
    _dev_tap(dev, *btn)
    _dev_wait(dev, sleep_fn, 400, 800)

    # 8. 轻验证（不判失败：发送按钮已点下，判失败会导致上层重发刷屏）
    try:
        _img = dev.capture_bytes()
        _bar_top, _bar_rect = detect_input_bar(_img)
        _verified = _sent_visible(ocr_fn(_img), reply_text,
                                  input_bar_y=int(_bar_top))
    except Exception:  # noqa: BLE001 — 验证失败不判错
        _verified = _sent_visible(ocr_fn(dev.capture_bytes()), reply_text)
    return {"ok": True, "step": "sent", "verified": _verified,
            "target": {"sender": target["sender"],
                       "content": target["content"]},
            "quote_tap": (qcx, qcy)}
