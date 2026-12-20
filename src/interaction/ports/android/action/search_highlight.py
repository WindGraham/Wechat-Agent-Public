# -*- coding: utf-8 -*-
"""search_highlight.py — 用「搜索结果跳转后的绿色高亮」定位目标消息。

用户点题（2026-10-21）：微信从搜索结果跳进聊天页后，**命中的那条消息会变
绿色**（绿色文字，实测 HSV H≈60 S≈91 V≈163，BGR ≈ [34,107,35]）。

这比 OCR 文本匹配可靠得多：
  * 不依赖 OCR 能不能把那条消息读出来（引用卡片、图片、表情、超长文本都行）；
  * 天然消歧——同文异人/同文多条里，微信只高亮**你点的那一条**；
  * 成本极低：一次颜色阈值 + 连通域，~5ms，零 OCR。

用法：搜索跳转落地后 `find_highlight_point(img)` → 长按那个点即可。
"""

import logging
import os
from typing import Optional, Tuple

import numpy as np

log = logging.getLogger("interaction.search_highlight")

#: 高亮绿色在 HSV 下的范围（实测中位 H=60 S=91 V=163，留足余量）
_HSV_LO = (45, 45, 90)
_HSV_HI = (85, 255, 255)
#: 聊天内容区（避开顶栏、底栏）
CONTENT_Y0 = 300
CONTENT_Y1 = 3560
#: 绿色像素太少认为没有高亮
MIN_PIXELS = 60


def find_highlight_point(img, x0: int = 0, x1: Optional[int] = None,
                         y0: int = CONTENT_Y0, y1: int = CONTENT_Y1):
    """在截图里找搜索高亮的绿色文字，返回 (cx, cy, bbox) 或 None。

    bbox = (x, y, w, h) 为高亮文字的包围盒（不是整个气泡），但**点一定落在
    气泡内部**，直接用来长按即可。
    """
    if img is None:
        return None
    try:
        import cv2
    except Exception:  # noqa: BLE001
        return None
    h, w = img.shape[:2]
    x1 = w if x1 is None else min(x1, w)
    y0 = max(0, y0)
    y1 = min(y1, h)
    if y1 - y0 < 20 or x1 - x0 < 20:
        return None
    roi = img[y0:y1, x0:x1]
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, _HSV_LO, _HSV_HI)
    if int(np.count_nonzero(mask)) < MIN_PIXELS:
        return None
    # 字的笔画是断的，先膨胀把它们连成一块，再按块挑最大
    kernel = np.ones((11, 11), np.uint8)
    mask = cv2.dilate(mask, kernel, iterations=1)
    n, _labels, stats, cents = cv2.connectedComponentsWithStats(mask, 8)
    if n <= 1:
        return None
    best = None
    for i in range(1, n):
        area = int(stats[i][4])
        bw, bh = int(stats[i][2]), int(stats[i][3])
        # 一条消息通常「宽 > 高」，太细长或太小的块跳过（图标、状态栏绿点等）
        if area < 400 or bh < 20 or bw < 30:
            continue
        if bh > 400:                  # 竖直条带多半不是气泡文字
            continue
        if best is None or area > best[0]:
            best = (area, i)
    if best is None:
        return None
    _area, idx = best
    bx, by, bw, bh = (int(stats[idx][0]), int(stats[idx][1]),
                      int(stats[idx][2]), int(stats[idx][3]))
    cx = x0 + bx + bw // 2
    cy = y0 + by + bh // 2
    return cx, cy, (x0 + bx, y0 + by, bw, bh)


def find_highlight_rect(img, pad_x: int = 40, pad_y: int = 24):
    """返回一个可用于长按的 Rect（高亮文字包围盒外扩一点）。"""
    hit = find_highlight_point(img)
    if hit is None:
        return None
    cx, cy, (bx, by, bw, bh) = hit
    return (max(0, bx - pad_x), max(0, by - pad_y),
            bw + pad_x * 2, bh + pad_y * 2)


# ======================================================================
# 气泡高亮（2026-10-21 修正）：只认聊天页里被染绿的**整块气泡**
#
# 上一版把「绿色文字」当高亮，结果在 `FTSConvMessageUI`（单会话搜索结果列表）
# 上误判——那一页里**每一条命中的关键词本身**就是绿色的，实测填充率 0.23、
# 单块 175x51（细体字），于是"跳转成功"的判据在列表页恒成立 → 长按的是列表
# 行 → 引用到搜索结果的残影（用户实测反馈"点快了就点错"）。
#
# 真正的跳转高亮是**实心绿气泡**：实测 bbox 298x106、未膨胀绿色占比 0.73。
# 两者靠「填充率 + 绝对面积」即可一刀切开：
#      列表页绿字   175x51   fill≈0.23  raw≈2013
#      聊天页绿气泡 298x106  fill≈0.73  raw≈23056
# ======================================================================

BUBBLE_MIN_FILL = 0.50
BUBBLE_MIN_RAW_AREA = 2500
BUBBLE_MIN_W = 60
#: 最多对几个候选做 OCR 文本核对（强的候选优先）
BUBBLE_MAX_CANDIDATES = 4


def _norm_text(s):
    import unicodedata
    return "".join(unicodedata.normalize("NFKC", s or "").split()).lower()


def highlight_candidates(img, x0: int = 0, x1: Optional[int] = None,
                         y0: int = CONTENT_Y0, y1: Optional[int] = None,
                         limit: int = BUBBLE_MAX_CANDIDATES):
    """列出所有"像高亮气泡"的绿色块，按可信度排序 → [(cx, cy, bbox)].

    排序不看面积（照片/表情包可能更"大"），而看：
      * 填充率高（实心圆角矩形）
      * 横长条（气泡里那行字本身就是横排的）
      * 高宽比别太大（`我还没学刹车（）` 实测 561x99 ≈ 5.7:1）
    """
    if img is None:
        return []
    try:
        import cv2
    except Exception:  # noqa: BLE001
        return []
    h, w = img.shape[:2]
    x1 = w if x1 is None else min(x1, w)
    y1 = CONTENT_Y1 if y1 is None else min(y1, h)
    y0 = max(0, y0)
    if y1 - y0 < 20 or x1 - x0 < 20:
        return []
    roi = img[y0:y1, x0:x1]
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, _HSV_LO, _HSV_HI)
    if int(np.count_nonzero(mask)) < BUBBLE_MIN_RAW_AREA:
        return []
    dil = cv2.dilate(mask, np.ones((9, 9), np.uint8), iterations=1)
    n, _labels, stats, _cents = cv2.connectedComponentsWithStats(dil, 8)
    cands = []
    for i in range(1, n):
        bx, by, bw, bh = (int(stats[i][0]), int(stats[i][1]),
                          int(stats[i][2]), int(stats[i][3]))
        if bw < BUBBLE_MIN_W or bh < 30:
            continue
        raw = int(np.count_nonzero(mask[by:by + bh, bx:bx + bw]))
        if raw < BUBBLE_MIN_RAW_AREA:
            continue
        fill = raw / float(bw * bh)
        if fill < BUBBLE_MIN_FILL:
            continue
        aspect = bw / float(bh)
        score = fill * 2.0 - abs(aspect - 4.0) * 0.05
        cands.append((score, x0 + bx + bw // 2, y0 + by + bh // 2,
                      (x0 + bx, y0 + by, bw, bh)))
    cands.sort(key=lambda c: -c[0])
    return [(c[1], c[2], c[3]) for c in cands[:limit]]


def _text_in_bbox(img, bbox, pad: int = 32):
    """OCR 一个小绿块，返回归一化文本（用于"这块绿是不是那条消息"）。

    pad 必须给够（实测 8px 时 OCR 什么都读不出，32px 时同一块读出
    `我还没学刹车` conf=1.00：文字贴着裁剪边界就检不出文本框）。
    """
    try:
        from ..perception.ocr_engine import run_ocr
    except Exception:  # noqa: BLE001
        return ""
    bx, by, bw, bh = bbox
    h, w = img.shape[:2]
    crop = img[max(0, by - pad):min(h, by + bh + pad),
               max(0, bx - pad):min(w, bx + bw + pad)]
    if crop.size == 0:
        return ""
    items = run_ocr(crop) or []
    return _norm_text(" ".join((it.get("text") or "") for it in items))


def find_highlight_bubble(img, keyword: str = "",
                          x0: int = 0, x1: Optional[int] = None,
                          y0: int = CONTENT_Y0, y1: Optional[int] = None):
    """找被搜索高亮的**实心绿气泡**，返回 (cx, cy, bbox) 或 None。

    2026-10-21 二次修正（录屏复盘的坑）：聊天气泡区里**照片/表情包本身**
    可能就是一大片绿（实测一张台球桌照片 346x277、raw 52k、hue 一致性
    2.3，比高亮气泡还"像"）。单靠颜色+面积必然挑错块。
    但有一点是确定的：我们**是搜关键词搜过来的**，被高亮的那条消息必然
    包含该关键词。于是给定 keyword 时，逐个候选用 OCR 读出块内文本，
    命中关键词的才算；一个都对不上就返回 None（宁可失败，也不长按错消息）。
    """
    cands = highlight_candidates(img, x0=x0, x1=x1, y0=y0, y1=y1)
    if os.environ.get("HL_DEBUG"):
        try:
            import cv2
            import time as _t
            cv2.imwrite("/tmp/hl_dbg_%.2f.png" % _t.time(), img)
        except Exception:  # noqa: BLE001
            pass
    if not cands:
        return None
    if not keyword:
        return cands[0]
    nk = _norm_text(keyword)
    head = nk[:max(2, min(len(nk), 4))]
    any_text = False
    _dbg = []
    for cx, cy, bbox in cands:
        txt = _text_in_bbox(img, bbox)
        _dbg.append((bbox, txt))
        if not txt:
            continue
        any_text = True
        if nk in txt or (head and head in txt):
            log.info("高亮命中: shape=%s bbox=%s ocr=%r cands=%d",
                     img.shape, bbox, txt[:24], len(cands))
            return (cx, cy, bbox)
    log.info("高亮候选明细（图 %s）: %s", img.shape[:2], _dbg)
    if any_text:
        # 有候选能读出文字，但都对不上关键词 → 一定是跳错了/挑错块。
        # 宁可返回 None 让上层失败重来，也绝不长按错消息（用户红线）。
        log.warning("候选绿块都读得到字但不含关键词 %r，拒绝猜", keyword)
        return None
    # 所有候选都读不出文字（图片/表情包消息）：只能按几何最强候选
    log.info("候选绿块均无可读文本（图片/表情类消息），按几何最优取 %s",
             cands[0][2])
    return cands[0]


def sender_above(img, bbox, band_h: int = 130):
    """截取高亮气泡正上方的窄条（群聊里那一行是发送者昵称）。

    单聊没有昵称行，会返回空列表——调用方应把"空"当作"无法核对"而不是失败。
    """
    if img is None or bbox is None:
        return []
    try:
        from ..perception.ocr_engine import run_ocr
    except Exception:  # noqa: BLE001
        return []
    _x, y, _w, _h = bbox
    y1 = max(0, y - 6)
    y0 = max(0, y1 - band_h)
    if y1 - y0 < 20:
        return []
    return run_ocr(img[y0:y1, 0:1400]) or []
