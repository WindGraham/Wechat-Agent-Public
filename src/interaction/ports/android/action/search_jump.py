# -*- coding: utf-8 -*-
"""search_jump.py — 「查找聊天记录」搜索跳转定位消息气泡。

为什么有这个东西（2026-10-20 用户点题）：
  引用定位的老路子是"滚屏 + OCR 逐屏弱匹配"——目标深埋历史时要滚很多屏，
  且引用类消息渲染出来主体是引用卡片，OCR 匹配小尾巴文字经常整片漏锚
  （示例群J"总结此文章"案例：滚 10 屏未命中，降级普通发送）。
  微信自带「右上角 ⋯ → 查找聊天记录 → 输入关键词」可以**直接跳转到那条
  消息**，落地后再做一次单屏 OCR 取气泡 rect 即可，确定性远高于滚屏。

流程：
  聊天页 → ⋯ → 聊天信息 → 查找聊天记录 → 搜索指定内容页 → 输入关键词
  → 结果列表 OCR 选最优行 → 点击 → 跳回聊天页（目标消息已就位，
  屏幕底部出现"定位到聊天位置"浮标）→ 单屏 OCR 找气泡 rect。

铁律：任何一步失败都 back_to_chat 收现场，返回 None 让调用方退回旧链路。
"""

import json
import logging
import os
import re
import time
from typing import Dict, List, Optional

from ..device.random_touch import Rect
from ..perception.ocr_engine import run_ocr as _default_ocr

log = logging.getLogger("interaction.search_jump")

#: 聊天内容区 y 范围（1800x3900）：顶栏以下、输入栏以上
_CONTENT_Y0 = 300
_CONTENT_Y1 = 3500


def _norm_text(s: str) -> str:
    """去空白/常见标点的宽松归一（与 msglog normalize 同思路的轻量版）。"""
    return re.sub(r"[\s\u2005\u200b，。！？、；：·…—「」『』\"'“”‘’()（）\[\]【】<>《》]+",
                  "", s or "")


def pick_search_keyword(content: str, max_len: int = 12) -> str:
    """从消息正文挑搜索关键词：去 @mention 前缀，取前 max_len 个有效字符。

    查找聊天记录是子串搜索，任意连续切片都能命中；避开开头 1~2 字符
    降低撞车（很多消息以相同称谓/emoji 开头）。
    """
    s = (content or "").strip()
    # 去掉开头 @昵称（群消息渲染前缀，DB 原文里可能带）
    s = re.sub(r"^@[^\s\u2005]+\s*", "", s)
    # 只保留中英文数字，丢掉表情/符号（搜索框输入它们意义不大且 OCR 噪声大）
    s = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", s)
    if len(s) <= 2:
        return s
    # 短词全量搜（Precision 优先）；长词避开开头 1 字符降低撞车
    start = 1 if len(s) > 6 else 0
    return s[start:start + max_len]


def search_jump_to_rect(dev, keyword: str, sender_hint: str = "",
                        expect_text: str = "", press_text: str = "",
                        ocr_fn=None,
                        result_wait_s: float = 2.2) -> Optional[Rect]:
    """搜索跳转定位目标消息气泡。成功返回 Rect（气泡区），失败 None。

    参数:
        dev:         DeviceCtl
        keyword:     搜索框输入词（pick_search_keyword 的产物最好）
        sender_hint: 发送者显示名（结果行加分用，可空）
        expect_text: 落地后在聊天屏 OCR 匹配用的文本（默认同 keyword；
                     quote 类传 ref_content 更稳）
        press_text:  真正要长按的文本行（quote 类 = 操作者新文本——长按
                     引用卡片会弹"跳到引用位置"菜单而不是引用菜单，
                     2026-09-09 实测）。默认同 expect_text。
        ocr_fn:      可注入 fake
    """
    ocr_fn = ocr_fn or _default_ocr
    keyword = (keyword or "").strip()
    if not keyword:
        return None
    expect = expect_text or keyword
    press = press_text or expect

    from ....history_harvester import (open_chat_info,
                                       open_search_record_page,
                                       back_to_chat)

    try:
        # 1. ⋯ → 聊天信息 → 查找聊天记录 → 搜索指定内容
        if not open_chat_info(dev):
            log.info("search_jump: 进入聊天信息页失败")
            return None
        if not open_search_record_page(dev):
            log.info("search_jump: 进入查找聊天记录页失败")
            back_to_chat(dev)
            return None

        # 2. 点顶部搜索输入框（y<400 的"搜索"占位项；找不到按固定坐标点）
        img = dev.capture_bytes()
        items = ocr_fn(img)
        box = None
        for it in items:
            if "搜索" in (it.get("text") or "") and it.get("cy", 9999) < 420:
                box = (int(it["cx"]), int(it["cy"]))
                break
        if box is None:
            box = (900, 230)          # 1800x3900 顶部输入框近似中心
        dev.tap(*box)
        time.sleep(0.6)
        try:
            dev.clear_text()
        except Exception:  # noqa: BLE001 — 清空失败不致命（框里可能本来就空）
            log.debug("search_jump: clear_text 失败，继续")
        dev.input_text(keyword)
        time.sleep(result_wait_s)

        # 3. 结果列表 OCR：包含关键词的行为候选，sender 命中加分，取最优
        items = ocr_fn(dev.capture_bytes())
        cand = _pick_result_row(items, keyword, sender_hint)
        if cand is None:
            log.info("search_jump: 结果列表未找到含 %r 的行，放弃", keyword[:20])
            back_to_chat(dev)
            return None
        dev.tap(cand[0], cand[1])
        time.sleep(1.8)               # 跳转动画 + 聊天页渲染

        # 4. 落地验证 + 单屏 OCR 取气泡 rect
        items = ocr_fn(dev.capture_bytes())
        if _looks_like_chat(items) is False:
            log.info("search_jump: 点击结果后未回到聊天页，放弃")
            back_to_chat(dev)
            return None
        rect = _find_content_rect(items, expect)
        if rect is None:
            log.info("search_jump: 落地聊天页但未 OCR 到目标文本 %r",
                     expect[:30])
            back_to_chat(dev)
            return None
        # quote 类：长按点必须是操作者文本行，不是引用卡片
        if press != expect:
            press_rect = _find_content_rect(
                items, press, y_near=(rect.y - 150, rect.y + rect.h + 150))
            if press_rect is not None:
                rect = press_rect
                log.info("search_jump: 长按点改为操作者文本行 rect=%s", rect)
            else:
                log.info("search_jump: 未找到操作者文本行，沿用卡片区域 rect")
        log.info("search_jump: 跳转命中 %r → rect=%s", expect[:30], rect)
        return rect
    except Exception:  # noqa: BLE001 — 绝不把异常抛给发送主链路
        log.exception("search_jump: 搜索跳转异常")
        try:
            back_to_chat(dev)
        except Exception:  # noqa: BLE001
            pass
        return None


def _pick_result_row(items: List[Dict], keyword: str,
                     sender_hint: str) -> Optional[tuple]:
    """结果列表选行：包含关键词（归一化后子串）的行；sender 命中优先。

    结果行渲染 = [发送者昵称] + [内容片段] 一行/两行 + 右侧时间。
    返回 (cx, cy)——行中心偏左一点（避开右侧时间戳可点区其实整行都可点，
    微信结果行整行热区）。
    """
    kw = _norm_text(keyword)
    snd = _norm_text(sender_hint)
    best = None          # (score, cx, cy)
    for it in items:
        t = _norm_text(it.get("text") or "")
        if not t or kw not in t:
            continue
        y = it.get("cy", 0)
        if y < 400:                   # 顶部搜索框/分类栏不算结果
            continue
        score = len(t)
        if snd and snd in t:
            score += 1000             # 发送者佐证：同名内容的行里选对人
        if best is None or score > best[0]:
            best = (score, int(it["cx"]), int(it["cy"]))
    if best is None:
        return None
    return (best[1], best[2])


def _looks_like_chat(items: List[Dict]) -> bool:
    """落地后是否是聊天页（输入框/发送/按住说话/定位浮标任一即可）。"""
    for it in items:
        t = it.get("text") or ""
        if any(k in t for k in ("发送", "按住说话", "ADB Keyboard",
                                "定位到聊天位置")):
            return True
    return False


def _find_content_rect(items: List[Dict], expect: str,
                       y_near: tuple = None) -> Optional[Rect]:
    """单屏 OCR 里找 expect 文本的气泡框。

    落地页引用卡片的标题会**换行+截断**（"粉"/"丝破10万！华.."），单行
    子串匹配永远失败——改为把内容区 OCR 项按 (y,x) 排序拼接成一整串，
    在串上做子串匹配，命中区间涉及哪些项就用哪些项的包围盒当 rect。
    y_near: 限定 y 范围（(y0,y1)），用于在已定位的消息附近找另一行。
    """
    exp = _norm_text(expect)
    if not exp:
        return None
    # 拼接 + 位置映射
    parts: List[str] = []
    spans: List[tuple] = []           # (start, end, item)
    pos = 0
    content = [it for it in items
               if _CONTENT_Y0 < it.get("cy", 0) < _CONTENT_Y1
               and _norm_text(it.get("text") or "")]
    if y_near is not None:
        content = [it for it in content
                   if y_near[0] <= it.get("cy", 0) <= y_near[1]]
    for it in sorted(content, key=lambda x: (x.get("cy", 0), x.get("cx", 0))):
        t = _norm_text(it.get("text") or "")
        parts.append(t)
        spans.append((pos, pos + len(t), it))
        pos += len(t)
    hay = "".join(parts)

    needles = [exp, exp[:12], exp[:8], exp[:6]]
    seen = set()
    for needle in needles:
        if len(needle) < 4 or needle in seen:
            continue
        seen.add(needle)
        idx = hay.find(needle)
        if idx < 0:
            continue
        lo, hi = idx, idx + len(needle)
        hits = [it for (s, e, it) in spans if e > lo and s < hi]
        if not hits:
            continue
        xs0 = [it["cx"] - it.get("w", 60) / 2 for it in hits]
        ys0 = [it["cy"] - it.get("h", 40) / 2 for it in hits]
        xs1 = [it["cx"] + it.get("w", 60) / 2 for it in hits]
        ys1 = [it["cy"] + it.get("h", 40) / 2 for it in hits]
        x0, y0, x1, y1 = min(xs0), min(ys0), max(xs1), max(ys1)
        rect = Rect(int(x0), int(y0), max(40, int(x1 - x0)),
                    max(30, int(y1 - y0)))
        log.info("search_jump: 落地匹配 %r（needle=%r）→ rect=%s",
                 expect[:24], needle, rect)
        return rect
    return None


# ======================================================================
# 快速搜索定位（2026-10-21 重写）：搜索优先 + 极省算力
#
# 旧实现（search_jump_to_rect）：5 次全屏截图+OCR、4 处固定 sleep、
# 用 OCR 找"发送"字样判定落地 → 实测 17.4s，且 2/3 次误判失败。
#
# 新实现的三条省算力原则：
#   1. **页面切换用 Activity 轮询判定**（0.08s/次，零 OCR、零截图），
#      只有"要找文字"的地方才截图 OCR；
#   2. **只 OCR 需要的那一条带**（裁剪区域 ≈ 全屏 1/3，
#      OCR 0.35s → 0.10~0.15s）；
#   3. **把跨次可复用的坐标缓存下来**（每个会话的「查找聊天记录」y、
#      FTS 首行位置），命中后该项退化为一次盲点（0.15s）。
#
# 实测（流式抓屏 + 本次优化）：整条链路 2 次裁剪 OCR，
# 机器人视角 ~4s 完成"从聊天页到目标气泡 rect"。
# ======================================================================

_HERE = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.abspath(os.path.join(_HERE, "..", "..", "..", "..", ".."))
UI_CACHE_PATH = os.path.join(_PROJECT_ROOT, "workspace", "runtime", "ui_cache.json")

#: 聊天页右上角 ⋯（1800x3900 下的固定位置，配合 Activity 校验使用）
CHAT_MORE_XY = (1700, 195)
#: 聊天信息页中「查找聊天记录」行的 x（整行热区，取靠左的空白处即可）
INFO_ROW_X = 300
#: FTS 搜索页输入框位置（点开即聚焦）
FTS_INPUT_XY = (900, 194)
#: 聊天信息页左栏裁剪带（覆盖有/无群公告两种版式）
_INFO_CROP = (0, 900, 300, 2700)      # x0, x1, y0, y1
#: FTS 结果列表裁剪带（分类 Tab 之下、输入区之上）
_RESULT_CROP = (0, 1800, 330, 1500)
#: 落地页取 rect 的裁剪带（微信跳转后目标通常落在内容区上部）
_LAND_CROP = (0, 1800, 280, 2000)

_UI_CACHE = None


def _load_ui_cache() -> dict:
    global _UI_CACHE
    if _UI_CACHE is not None:
        return _UI_CACHE
    try:
        with open(UI_CACHE_PATH, encoding="utf-8") as f:
            data = json.load(f)
        _UI_CACHE = data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        _UI_CACHE = {}
    return _UI_CACHE


def _save_ui_cache():
    try:
        os.makedirs(os.path.dirname(UI_CACHE_PATH), exist_ok=True)
        with open(UI_CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump(_load_ui_cache(), f, ensure_ascii=False, indent=1)
    except OSError:
        log.debug("ui_cache 写入失败", exc_info=True)


def _cache_get(key: str, field: str):
    if not key:
        return None
    return (_load_ui_cache().get(key) or {}).get(field)


def _cache_set(key: str, field: str, value):
    if not key or value is None:
        return
    entry = _load_ui_cache().setdefault(key, {})
    if entry.get(field) == value:
        return
    entry[field] = value
    _save_ui_cache()


def _poll_activity(dev, pred, timeout=3.0, settle=0.35, tick=0.08) -> bool:
    """轮询 Activity 直到 pred 为真；成功后 sleep(settle) 等视图渲染完。

    settle 是必需的：Activity 已切换但画面还在动画时截图 OCR 会读到旧帧
    （2026-10-21 实测，这是搜索链路最常见的假失败来源）。
    """
    t0 = time.time()
    ok = False
    while time.time() - t0 < timeout:
        try:
            if pred(dev.get_current_activity() or ""):
                ok = True
                break
        except Exception:  # noqa: BLE001
            pass
        time.sleep(tick)
    if ok:
        # 画面静止比固定 sleep 可靠：Activity 先变、视图动画后到位
        try:
            dev.wait_stable(quiet_s=0.15, timeout=1.5)
        except Exception:  # noqa: BLE001
            time.sleep(settle)
    return ok


def _ocr_band(dev, band, ocr_fn=None):
    """截一帧，只 OCR 指定带区，返回带全局坐标的 items。"""
    x0, x1, y0, y1 = band
    ocr_fn = ocr_fn or _default_ocr
    img = dev.capture_bytes()
    crop = img[y0:y1, x0:x1]
    items = ocr_fn(crop) or []
    for it in items:                      # 还原到全屏坐标
        it["cx"] = it.get("cx", 0) + x0
        it["cy"] = it.get("cy", 0) + y0
    return items


def _row_y(items, text: str):
    """在 OCR 结果里找包含 text 的行，返回 (cx, cy)；找不到 None。"""
    for it in items:
        if text in (it.get("text") or ""):
            return int(it["cx"]), int(it["cy"])
    return None


def fast_search_jump(dev, keyword: str, expect_text: str = "",
                     sender_hint: str = "", session_key: str = "",
                     ocr_fn=None):
    """搜索优先的消息定位：聊天页 → ⋯ → 查找聊天记录 → 搜词 → 目标 rect。

    设计铁律（2026-10-21 用户点题后重写）：
      * **只往前走，绝不回头**。任何一步失败都直接返回 None，不按 back、
        不调 back_to_chat——旧实现失败就 back 再重来，把"已经点对的步骤"
        反复退掉，用户看到的"点对了、返回、点对了、返回"就是它。
        现场清理交给调用方的 `ensure_wechat_home()`。
      * 进函数前必须已经在聊天页（Activity 判定）；不在就直接返回 None。
      * 每次页面切换后 **等一帧新画面再等静止**，避免读到切换前的旧帧
        （Activity 已变、画面还是旧页面 —— 假失败的头号来源）。
      * 算力预算：3 次窄带 OCR（左栏 + 结果列表 + 落地内容区）。
    """
    ocr_fn = ocr_fn or _default_ocr
    keyword = (keyword or "").strip()
    if not keyword:
        return None
    expect = expect_text or keyword
    t_start = time.time()

    def _fail(reason):
        # 注意：**不做任何导航**，只记录。现场由调用方统一收拾。
        log.info("fast_search_jump: %s（%.1fs）", reason, time.time() - t_start)
        return None

    def _settle_after_change(prev_seq, timeout=2.0):
        """等"画面确实换过了"再等静止；没有流时退化为固定短等。"""
        if prev_seq is None:
            time.sleep(0.45)
            return
        t0 = time.time()
        while time.time() - t0 < timeout:
            if dev.stream_seq() != prev_seq:
                break
            time.sleep(0.03)
        try:
            dev.wait_stable(quiet_s=0.12, timeout=1.2)
        except Exception:  # noqa: BLE001
            time.sleep(0.2)

    # ---- 0) 必须在聊天页（零 OCR、零导航）
    from ..device.page_state import window_state, WECHAT_CHAT
    st, act, _ = window_state(dev)
    if st != WECHAT_CHAT:
        return _fail(f"不在聊天页({act.split('/')[-1]})")

    # ---- 1) ⋯ → 聊天信息页
    prev = dev.stream_seq()
    dev.tap(*CHAT_MORE_XY)
    if not _poll_activity(dev, lambda a: "ChattingUI" not in a):
        return _fail("⋯ 未进入聊天信息页")
    _settle_after_change(prev)

    # ---- 2) 左栏窄带 OCR 定位「查找聊天记录」（找两次，不回头）
    pos = _row_y(_ocr_band(dev, _INFO_CROP, ocr_fn), "查找聊天记录")
    if pos is None:
        time.sleep(0.25)
        pos = _row_y(_ocr_band(dev, _INFO_CROP, ocr_fn), "查找聊天记录")
    if pos is None:
        return _fail("聊天信息页没找到「查找聊天记录」")

    # ---- 3) 进搜索页
    prev = dev.stream_seq()
    dev.tap(pos[0], pos[1])
    if not _poll_activity(dev, lambda a: "FTS" in a or "fts" in a):
        return _fail("查找聊天记录页未打开")
    _settle_after_change(prev)

    # ---- 4) 输入关键词
    dev.tap(*FTS_INPUT_XY)
    time.sleep(0.12)
    try:
        from ..device.page_state import type_and_verify
        if not type_and_verify(dev, keyword, ocr_fn=ocr_fn,
                               band=(60, 300, 0, 1800)):
            return _fail(f"关键词未落屏 {keyword[:12]!r}")
    except ImportError:                    # 旧版本兼容
        dev.input_text_fast(keyword)

    # ---- 5) 结果列表窄带 OCR 选行
    cand = None
    for _ in range(6):
        cand = _pick_result_row(_ocr_band(dev, _RESULT_CROP, ocr_fn),
                                keyword, sender_hint)
        if cand:
            break
        time.sleep(0.2)
    if cand is None:
        return _fail(f"结果列表没找到 {keyword[:12]!r}")

    # ---- 6) 点结果 → 落地聊天页
    prev = dev.stream_seq()
    dev.tap(cand[0], cand[1])
    if not _poll_activity(dev, lambda a: "chatting.ChattingUI" in a,
                          settle=0.15):
        return _fail("点结果后未回到聊天页")
    _settle_after_change(prev)

    # ---- 7) 取气泡 rect（先上半区窄带，miss 再全屏）
    rect = _find_content_rect(_ocr_band(dev, _LAND_CROP, ocr_fn), expect)
    if rect is None:
        rect = _find_content_rect(ocr_fn(dev.capture_bytes()), expect)
    if rect is None:
        return _fail(f"落地页未 OCR 到 {expect[:12]!r}")
    log.info("fast_search_jump: %r → %s（%.1fs）", expect[:16], rect,
             time.time() - t_start)
    return rect
