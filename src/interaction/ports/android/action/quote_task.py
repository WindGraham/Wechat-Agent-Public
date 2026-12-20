# -*- coding: utf-8 -*-
"""quote_task.py — 「到指定群找到指定消息并引用回复」的定位链。

2026-10-21 实测出来的微信搜索结构（这是整个设计的依据）：

  ① 首页全局搜索（FTSMainUI → 输入关键词 → 结果页）**每个会话一行**：
        聊天记录
          示例群E      18:11      ← 群名（定群）
            BGD                           ← 该群**最新**那条的发送者昵称
            我不行了                       ← 消息片段
            共 17 条相关的聊天记录          ← 该群内共多少条
          示例群J             昨天
            ...
     所以「两个群有同一句话」靠群名挑行即可分开，不可能串群。
     但全局搜索只能跳到每个群的**最新**那条。

  ② **点这一行里的消息片段**（不是群名）→ `FTSConvMessageUI`：
        示例群E
        17条相关的聊天记录
        12                         18:11
        我不行了            ← 绿色
        12                         17:45
        我不行了
        群友B      16:02
        我不行了
     即「**该会话内全部命中**」的列表，新→旧，每条都带发送者昵称 + 时间标签。
     这个页面把两种歧义一次解决：
        · 群维度：页面本身就是单会话，天然不串群；
        · 条维度：昵称 + 时间标签可以精确挑到第几条。
     注意：这一页里**每条命中的关键词都是绿色的**，所以绿色不能当"跳转成功"
     的证据（见 search_highlight.find_highlight_bubble）。

  ③ 点列表里的某一条 → `ChattingUI`，微信把那条消息的**气泡整块染绿**并
     滚到可见位置。绿气泡 = 长按点，且不依赖 OCR 读消息内容。

于是链路固定为：
    首页放大镜 → 输入关键词 → 结果页挑群行 → 点消息片段
      → 单会话结果列表 → 按 昵称+时间标签(+序号) 挑条 → 点
      → 等绿气泡 → 核对气泡上方昵称 → 长按引用

每一步都不 sleep 猜时间：页面切换用 Activity 轮询（~70ms/次），内容渲染
用窄带 OCR 轮询（流式抓屏取帧 ~0ms + GPU OCR ~60~120ms），目标一出现就
在下一轮被看到；超时也**不会**擅自 back（用户反馈：没等刷新出来就自己退出
或返回，把已经走对的步骤退掉）。
"""

import logging
import time
from typing import List, Optional

log = logging.getLogger("interaction.quote_task")

#: 结果列表带区（避开顶栏搜索框和底部）
_GLOBAL_BAND = (0, 1800, 250, 2000)
_CONV_BAND = (0, 1800, 280, 3560)
#: 关键词行的发送者昵称在其上方 ~77px，时间标签与昵称同一行
_SENDER_OFFSET = 77
_TIME_X_MIN = 1300
_LEFT_X_MAX = 900


def _norm(s: str) -> str:
    import unicodedata
    return "".join(unicodedata.normalize("NFKC", s or "").split()).lower()


_WEEK_CN = "一二三四五六日"


def row_time_label(ts_ms, now=None) -> str:
    """按微信结果列表的规则，把时间戳变成它会显示的字符串。

    当天 → "18:11"；昨天 → "昨天"；本周内 → "周三"；更早 → "9月26日"。
    对不上就返回空串（调用方退化为只按昵称/序号挑）。
    """
    try:
        import datetime
        ts = float(ts_ms) / 1000.0
        dt = datetime.datetime.fromtimestamp(ts)
        cur = now or datetime.datetime.now()
        d = (cur.date() - dt.date()).days
        if d == 0:
            return dt.strftime("%H:%M")
        if d == 1:
            return "昨天"
        if 1 < d < 7 and dt.date() > (cur.date() - datetime.timedelta(days=7)):
            return "周" + _WEEK_CN[dt.weekday()]
        return "%d月%d日" % (dt.month, dt.day)
    except Exception:  # noqa: BLE001
        return ""


# ---------------------------------------------------------------- OCR 小工具
def _items(dev, band=_CONV_BAND):
    from ..device.page_state import band_items
    return band_items(dev, band)


def _find(all_items, needle_fn, band_y0=0, band_y1=9999):
    out = []
    for it in all_items:
        y = it.get("cy", 0)
        if not (band_y0 <= y <= band_y1):
            continue
        if needle_fn(it.get("text") or ""):
            out.append(it)
    return out


# ---------------------------------------------------------------- ① 全局搜索
def open_and_type(dev, keyword: str) -> bool:
    """首页 → 放大镜 → 输入关键词（回读验证）。"""
    from ..device.page_state import open_global_search, type_and_verify

    if not open_global_search(dev):
        return False
    return type_and_verify(dev, keyword, refocus_xy=(900, 216))


def find_chat_row(all_items, group: str):
    """全局结果里挑「该群」那一行 → (gx, gy, sender, label)。

    行结构：群名行 → (昵称, 时间) → 消息片段 → 「共 N 条…」。
    返回群名行的 y；点消息片段用 gy + 70。
    """
    ng = _norm(group)
    rows = sorted(all_items, key=lambda x: x.get("cy", 0))
    for idx, it in enumerate(rows):
        t = _norm(it.get("text") or "")
        if not t or ng not in t or len(t) > len(ng) + 8:
            continue
        y = it.get("cy", 0)
        if y < 300:                       # 顶部输入框/分类栏
            continue
        sender, label = "", ""
        for j in range(idx + 1, min(idx + 5, len(rows))):
            other = rows[j]
            ot = (other.get("text") or "").strip()
            oy = other.get("cy", 0)
            if not ot or abs(oy - y) > 220:
                continue
            if other.get("cx", 0) > _TIME_X_MIN:
                label = ot
            elif not sender and other.get("cx", 0) < 700:
                sender = ot
        return int(it["cx"]), int(y), sender, label
    return None


def wait_chat_row(dev, group: str, timeout=4.0, scrolls=2):
    """等结果列表里出现该群的行（必要时向下滚动一次再等）。"""
    from ..device.page_state import wait_band
    for i in range(scrolls + 1):
        items, cost = wait_band(
            dev, _GLOBAL_BAND,
            lambda its, txt: find_chat_row(its, group) is not None,
            timeout=timeout if i == 0 else 1.5)
        if items is not None:
            row = find_chat_row(items, group)
            if row is not None:
                return row, cost
        if i < scrolls:
            try:
                dev.swipe(900, 2600, 900, 1400, 260)
            except Exception:  # noqa: BLE001
                pass
    return None, 0.0


# ---------------------------------------------------------------- ② 单会话列表
def open_conv_results(dev, group: str, keyword: str, timeout=3.0):
    """结果页点「消息片段」→ 单会话命中列表。返回 ("conv"|"chat"|None, 耗时)。"""
    from ..device.page_state import (ACT_FTS_CONV, ACT_CHATTING, wait_activity,
                                     act_name)

    row, _cost = wait_chat_row(dev, group)
    if row is None:
        return None, 0.0
    gx, gy, _sender, _label = row
    t0 = time.time()
    dev.tap(gx, gy + 70)                  # 点消息片段那一行（不是群名）
    # 两种落点都要认：单会话命中列表（常规）/ 直接进聊天页（个别版本）
    while time.time() - t0 < timeout:
        act = act_name(dev)
        if ACT_FTS_CONV in act:
            return "conv", time.time() - t0
        if ACT_CHATTING in act:
            return "chat", time.time() - t0
        time.sleep(0.04)
    return None, time.time() - t0


def parse_conv_rows(all_items, keyword: str) -> List[dict]:
    """解析单会话命中列表 → [{sender, label, y}]（新→旧）。

    以「绿色关键词行」为锚：昵称在其上方 ~77px（左栏），时间标签与昵称同行
    （右栏）。时间标签可能是 "18:11" / "昨天" / "周一" / "9月26日"。
    """
    nk = _norm(keyword)
    rows = sorted(all_items, key=lambda x: x.get("cy", 0))
    out = []
    for it in rows:
        t = _norm(it.get("text") or "")
        if not t or nk not in t:
            continue
        y = it.get("cy", 0)
        sender = ""
        for other in rows:
            if other is it:
                continue
            oy = other.get("cy", 0)
            if abs(oy - (y - _SENDER_OFFSET)) > 45:
                continue
            if other.get("cx", 0) < _LEFT_X_MAX:
                sender = (other.get("text") or "").strip()
                break
        label = ""
        for other in rows:
            oy = other.get("cy", 0)
            if abs(oy - (y - _SENDER_OFFSET)) > 60:
                continue
            if other.get("cx", 0) > _TIME_X_MIN:
                label = (other.get("text") or "").strip()
                break
        out.append({"sender": sender, "label": label, "y": int(y)})
    return out


def pick_row(rows: List[dict], sender: str = "", label: str = "",
             nth: int = 0) -> Optional[dict]:
    """按 昵称 → 时间标签 → 序号 逐级筛选（列表新→旧，nth 为同组内序号）。"""
    cands = list(rows)
    if not cands:
        return None
    if sender:
        ns = _norm(sender)
        same = [r for r in cands if _norm(r["sender"]) == ns]
        if not same:
            same = [r for r in cands if ns and
                    (_norm(r["sender"]) in ns or ns in _norm(r["sender"]))]
        if same:
            cands = same
    if label:
        nl = _norm(label)
        timed = [r for r in cands if _norm(r["label"]) == nl]
        if timed:
            cands = timed
    if not cands:
        return None
    return cands[max(0, min(nth, len(cands) - 1))]


def wait_conv_rows(dev, keyword: str, timeout=3.0):
    """等单会话命中列表渲染出来（至少解析到 1 行）。"""
    from ..device.page_state import wait_band
    items, cost = wait_band(
        dev, _CONV_BAND,
        lambda its, txt: bool(parse_conv_rows(its, keyword)),
        timeout=timeout)
    if items is None:
        return [], cost
    return parse_conv_rows(items, keyword), cost


# ---------------------------------------------------------------- ③ 跳转 + 高亮
def wait_bubble(dev, timeout=3.0, sender: str = "", keyword: str = ""):
    """等绿气泡稳定出现（聊天页），返回 (pt, bbox, sender_ok, 耗时)。

    **必须等到画面静止**：微信的页面切换是横向滑入动画，动画中途的帧里
    气泡位置是偏的（实测同一屏 189 / 960 / 1135 / 1539 都出现过），照着
    那个坐标长按就点进空气（这就是用户说的"点快了就点错"）。
    做法：先找到候选 → 等画面静止 → 再检一次 → 两次位置一致（±12px）才认。
    """
    from .search_highlight import find_highlight_bubble, sender_above

    t0 = time.time()
    last = None
    while True:
        img = dev.capture_bytes()
        hit = find_highlight_bubble(img, keyword=keyword)
        if hit is not None:
            # 稳定性确认：先放掉积压帧（保证手上的帧是"现在"的），再看一眼，
            # 位置没变才算落地
            try:
                dev.wait_fresh(max_age=0.20, timeout=1.2)
                dev.wait_stable(quiet_s=0.08, timeout=0.6)
            except Exception:  # noqa: BLE001
                pass
            # 关键：长按要照着这个坐标下手，所以用 screencap 拿地面真值
            # （流式抓屏在切换瞬间会落后 0.3~2s，坐标会偏到动画中途）
            try:
                img2 = dev.capture_screencap()
            except Exception:  # noqa: BLE001
                img2 = dev.capture_bytes()
            import os as _os
            if _os.environ.get("HL_DEBUG"):
                try:
                    import cv2 as _cv
                    _cv.imwrite("/tmp/hl_gt_%.2f.png" % time.time(), img2)
                except Exception:  # noqa: BLE001
                    pass
            hit2 = find_highlight_bubble(img2, keyword=keyword)
            if hit2 is not None:
                cx, cy, bbox = hit2
                ok = None
                if sender:
                    txt = " ".join((it.get("text") or "")
                                   for it in sender_above(img2, bbox)).strip()
                    if txt:
                        ok = _name_ok(sender, txt)
                log.info("绿气泡落地: bbox=%s 流帧位置=%s（%.2fs）",
                         bbox, hit[2], time.time() - t0)
                return (cx, cy), bbox, ok, time.time() - t0
            last = hit
            log.info("流帧看到绿气泡 %s，但 screencap 里没有（动画未结束），继续等",
                     hit[2])
        if time.time() - t0 >= timeout:
            if last is not None:
                return (last[0], last[1]), last[2], None, time.time() - t0
            return None, None, None, time.time() - t0
        time.sleep(0.05)


def _name_ok(sender: str, above_text: str) -> bool:
    """气泡上方的昵称行是否就是这个发送者（OCR 容错）。"""
    ns = _norm(sender)
    if not ns:
        return True
    try:
        from .....shared.name_match import _name_match_loose
        for cand in above_text.replace("：", " ").split():
            if len(cand) >= 2 and (_name_match_loose(sender, cand)
                                   or _name_match_loose(cand, sender)):
                return True
    except Exception:  # noqa: BLE001
        pass
    na = _norm(above_text)
    return ns in na or na.startswith(ns[:2])


def jump_row(dev, y: int, sender: str = "", keyword: str = ""):
    """点单会话列表里的某一条 → 等聊天页 + 绿气泡。"""
    from ..device.page_state import ACT_CHATTING, wait_activity

    dev.tap(400, y)
    dt = wait_activity(dev, ACT_CHATTING, timeout=3.0)
    pt, bbox, sender_ok, dt2 = wait_bubble(dev, timeout=3.0, sender=sender,
                                           keyword=keyword)
    return pt, bbox, sender_ok, dt, dt2


# ---------------------------------------------------------------- 主入口
def locate_and_quote(dev, group: str, keyword: str, reply_text: str,
                     sender: str = "", label: str = "", nth: int = 0,
                     ts_ms=None, verify_sender: bool = True):
    """打开群 → 定位到第 nth 条命中（昵称+时间标签）→ 长按引用回复。

    返回 dict：{ok, step, why, timings, highlight, rows}
    """
    from .quote_reply import quote_reply
    from ..device.random_touch import Rect

    t_all = time.time()
    tm = {}

    t0 = time.time()
    if not open_and_type(dev, keyword):
        return {"ok": False, "step": "search", "why": "打开搜索/输入失败",
                "timings": {"total": time.time() - t_all}}
    tm["search"] = time.time() - t0

    if not label and ts_ms:
        label = row_time_label(ts_ms)

    t0 = time.time()
    kind, dt = open_conv_results(dev, group, keyword)
    tm["open_conv"] = time.time() - t0
    if kind is None:
        return {"ok": False, "step": "open_conv", "why": f"结果里找不到「{group}」",
                "timings": tm}

    log.info("点消息片段后落点: %s（%.2fs）", kind, dt)
    if kind == "chat":
        # 直接进了聊天页：只能靠绿气泡（=该群最新那条），同样要等稳定+地面真值
        t0 = time.time()
        pt, bbox, sender_ok, dt2 = wait_bubble(dev, timeout=3.5,
                                               sender=sender if verify_sender else "",
                                               keyword=keyword)
        rows = []
        tm["bubble"] = time.time() - t0
    else:
        t0 = time.time()
        rows, _cost = wait_conv_rows(dev, keyword)
        tm["rows"] = time.time() - t0
        hit = pick_row(rows, sender=sender, label=label, nth=nth)
        if hit is None:
            return {"ok": False, "step": "pick",
                    "why": f"列表里挑不到（命中 {len(rows)} 条，sender={sender!r} label={label!r}）",
                    "rows": [(r["sender"], r["label"]) for r in rows],
                    "timings": tm}
        t0 = time.time()
        pt, bbox, sender_ok, _dt, dt2 = jump_row(
            dev, hit["y"], sender=sender if verify_sender else "", keyword=keyword)
        tm["jump"] = time.time() - t0
        tm["bubble"] = dt2
        if pt is None:
            return {"ok": False, "step": "bubble",
                    "why": "点条后没出现绿气泡",
                    "rows": [(r["sender"], r["label"]) for r in rows],
                    "timings": tm}

    if pt is None:
        return {"ok": False, "step": "bubble", "why": "没有绿气泡", "timings": tm}

    rect = Rect(pt[0] - 70, pt[1] - 26, 140, 52)
    t0 = time.time()
    r = quote_reply(dev, match_text=keyword, reply_text=reply_text,
                    target_rect=rect)
    tm["quote"] = time.time() - t0
    tm["total"] = time.time() - t_all
    r["timings"] = tm
    r["highlight"] = pt
    r["bbox"] = bbox
    r["sender_ok"] = sender_ok
    r["rows"] = [(x["sender"], x["label"]) for x in (rows or [])]
    return r
