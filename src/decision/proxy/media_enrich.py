# -*- coding: utf-8 -*-
"""proxy/media_enrich.py — prompt 多媒体增强（2026-08-27 用户定稿）。

决策 prompt 构造时扫描最近消息窗口（history 200 条 + 新消息）：
  - 链接消息（content_type=link，content 含 URL）→ 抓取网页正文，
    作为【链接内容】块追加到 user prompt 尾部（web_fetch 带磁盘缓存）；
  - 图片/表情消息（content_type ∈ image/sticker/media/video/**multimedia**
    且 full_path/thumb_path/media_path/crop_path 指向本地文件）→ 返回路径
    列表，由 decider 以 image_url 形式直发多模态模型。

聊天日志里只存 URL / 本地路径（轻），正文与图片像素不进日志。
任何单条失败只跳过该条，绝不影响决策主流程。
"""

import logging
import os
import re

log = logging.getLogger("decision.proxy.media_enrich")

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))))
WORKSPACE = os.path.join(PROJECT_ROOT, "workspace")
MEDIA_ROOT = os.path.join(WORKSPACE, "media")

_URL_RE = re.compile(r"https?://[^\s，。）)\]】\"']+")
# 多模态可直发的 content_type。**multimedia 必须在内**（P8）：dbchain 把
# video/file/voice 等 kind 统一映射成 multimedia，旧词表里没有它 → 这些
# 消息永远进不了多模态（实测 video 一条都发不出去）。
IMAGE_TYPES = {"image", "sticker", "media", "video", "multimedia"}
# kind → 图注文案（dbchain 行按 kind 取，legacy 行按 content_type 取）
_KIND_LABEL = {"image": "图片", "emoji": "表情包", "sticker": "表情包",
               "video": "视频", "voice": "语音", "file": "文件"}
_CTYPE_LABEL = {"image": "图片", "sticker": "表情包", "video": "视频"}

# P0-B：只有缩略图且长边小于该像素值时，图注追加"看不清可调 view_image"
# 提示（runtime `prompt_small_thumb_hint=False` 可整体关闭）。
SMALL_THUMB_LONG_SIDE = 150
SMALL_THUMB_HINT = "[缩略图过小，看不清可调 view_image]"


def _msg_text(m) -> str:
    return getattr(m, "content", "") or ""


def _extract_url(m):
    if getattr(m, "content_type", "") != "link":
        return None
    mt = _URL_RE.search(_msg_text(m))
    return mt.group(0) if mt else None


def _image_abs(m):
    """媒体消息的本地图片绝对路径（不存在返回 None）。

    legacy 行：media_path（段条带归档图）优先，crop_path（气泡级裁图）兜底，
    两者相对 workspace/media 或 workspace。
    dbchain 行（AgentMessage）：full_path（原图，已下载）/ thumb_path（缩略图）
    优先，media_path（reader 已合成 = full_path or thumb_path）兜底；路径相对
    **workspace 根**（如 agentdb/thumbs/<talker>/N_th_<md5>.jpg）。
    """
    if getattr(m, "content_type", "") not in IMAGE_TYPES:
        return None
    cands = [getattr(m, "full_path", None) or "",
             getattr(m, "thumb_path", None) or "",
             getattr(m, "media_path", None) or "",
             getattr(m, "crop_path", None) or ""]
    for p in cands:
        if not p:
            continue
        if os.path.isabs(p):
            if os.path.exists(p):
                return p
            continue
        # 相对路径两處都試：workspace/media（旧归档约定）与 workspace
        for root in (MEDIA_ROOT, WORKSPACE):
            cand = os.path.join(root, p)
            if os.path.exists(cand):
                return cand
    return None


def _rel_exists(p: str) -> bool:
    """相对/绝对路径是否确实落盘（workspace/media 与 workspace 两处都试）。"""
    if not p:
        return False
    if os.path.isabs(p):
        return os.path.exists(p)
    for root in (MEDIA_ROOT, WORKSPACE):
        if os.path.exists(os.path.join(root, p)):
            return True
    return False


def _full_path_exists(m) -> bool:
    """该图消息是否有可用原图（full_path 落盘；fetch 已把 _dec.jpg 写成它）。"""
    return _rel_exists((getattr(m, "full_path", "") or "").strip())


def _thumb_only(m) -> bool:
    """只有缩略图、没有可用原图（dbchain 行才有 thumb_path 概念）。

    legacy 行无 thumb_path → False，不会误加提示（其 media_path/crop_path
    是归档图/裁图，不是"缩略图"）。
    """
    thumb = (getattr(m, "thumb_path", "") or "").strip()
    if not thumb:
        return False
    return not _full_path_exists(m)


def _image_long_side(path: str):
    """本地图片长边（px）；读不出返回 None（不阻断主流程）。"""
    try:
        import cv2
        img = cv2.imread(path)
        if img is None:
            return None
        return max(img.shape[:2])
    except Exception:  # noqa: BLE001 — 尺寸只是提示辅助，失败静默降级
        log.debug("读图尺寸失败: %s", path, exc_info=True)
        return None


def collect_media(history, new_msgs, link_limit=3, image_limit=4,
                  image_types=IMAGE_TYPES, small_thumb_hint=True):
    """从窗口消息里选出要增强的链接 URL 与图片（时间序，最新优先截断）。

    返回 (urls, images)：urls 为 URL 字符串列表；images 为
    [(path, label, img_idx)]——label 形如「主人发的图片」（2026-09-01：不带
    标签时多图混排，视觉模型分不清哪张是新图，把新图说成旧图——实测）；
    img_idx 为 AgentDB 会话内图片序号（0=非 dbchain 行），供 attach_images
    与历史段的 `[图#N]` / [附件] 段共用同一编号（P12）。
    small_thumb_hint：只有缩略图且长边 < SMALL_THUMB_LONG_SIDE 时，在 label
    后追加"看不清可调 view_image"提示（runtime 可关）。
    """
    msgs = list(history or []) + list(new_msgs or [])
    urls, seen_url = [], set()
    images = []
    for m in reversed(msgs):   # 从新到旧挑，截断后恢复时间序
        if len(urls) < link_limit:
            u = _extract_url(m)
            if u and u not in seen_url:
                seen_url.add(u)
                urls.append(u)
        ct = getattr(m, "content_type", "")
        if len(images) < image_limit and ct in image_types:
            p = _image_abs(m)
            if p and p not in [i[0] for i in images]:
                sender = getattr(m, "sender", "") or "对方"
                kind = getattr(m, "kind", "") or ""
                kind_cn = (_KIND_LABEL.get(kind)
                           or _CTYPE_LABEL.get(ct, "媒体"))
                label = f"{sender}发的{kind_cn}"
                if small_thumb_hint and _thumb_only(m):
                    long_side = _image_long_side(p)
                    if long_side is not None \
                            and long_side < SMALL_THUMB_LONG_SIDE:
                        label += SMALL_THUMB_HINT
                images.append((p, label,
                               int(getattr(m, "img_idx", 0) or 0)))
    urls.reverse()
    images.reverse()
    return urls, images


_WEBVIEW_GARBAGE = [
    r'预览时标签不可点', r'不喜欢', r'微信扫一扫', r'关注该公众号', r'知道了',
    r'使用小程序', r'取消\s+允许(?:\s+取消\s+允许)*', r'[×xX]\s+分析',
    r'微信扫一扫可打开此内容[，,\s]*使用完整服务', r'[，,\s。]{4,}',
    r'轻点两下取消赞', r'轻点两下取消在看',
    r'视频\s+小程序\s+赞\s+在看\s+分享\s+留言\s+收藏\s+听过',
]


def _clean_webview(text: str) -> str:
    """剔除微信内置浏览器/webview 抓回来的 UI 控件垃圾文本。"""
    import re as _re
    for p in _WEBVIEW_GARBAGE:
        text = _re.sub(p, '', text)
    return _re.sub(r'\n{3,}', '\n\n', text).strip()


def build_link_block(urls, max_chars=800, fetch_fn=None) -> str:
    """抓取链接正文 → 【链接内容】块文本。全部失败返回空串。

    max_chars 默认 800（2026-10-21 V3 截断版）：长文只给开头，需要全文
    时 agent 用 harvest_media 主动取（system 已声明）。正文先过
    _clean_webview 清洗。"""
    if fetch_fn is None:
        from ..search.web_fetch import fetch_text
        fetch_fn = fetch_text
    parts = []
    for u in urls:
        try:
            text = fetch_fn(u, max_chars=max_chars)
        except Exception:  # noqa: BLE001
            log.exception("链接正文抓取异常: %s", u)
            text = None
        if text:
            text = _clean_webview(text)
            if len(text) > max_chars:
                text = text[:max_chars] + "\n…（已截断，需要全文可调工具读取）"
            parts.append(f"🔗 {u}\n{text}")
    if not parts:
        return ""
    return "【链接内容】\n" + "\n\n".join(parts)


def enrich(history, new_msgs, rt) -> tuple:
    """一站式增强：返回 (tail_text, image_paths)。

    rt: runtime 配置读取 callable(key, default)。涉及键：
      prompt_crawl_links (True) / link_crawl_per_prompt (3) /
      link_crawl_max_chars (3000) / prompt_attach_images_max (4) /
      prompt_small_thumb_hint (True)
    """
    crawl = bool(rt("prompt_crawl_links", True))
    urls, images = collect_media(
        history, new_msgs,
        link_limit=int(rt("link_crawl_per_prompt", 3)) if crawl else 0,
        image_limit=int(rt("prompt_attach_images_max", 4)),
        small_thumb_hint=bool(rt("prompt_small_thumb_hint", True)))
    tail = build_link_block(
        urls, max_chars=int(rt("link_crawl_max_chars", 800))) if urls else ""
    return tail, images


# ------------------------------------------------------------------ 图片直发
def encode_image_b64(path: str, max_px: int = 768):
    """本地图片 → base64 JPEG（长边 ≤max_px）。失败返回 None。"""
    try:
        import base64
        import cv2
        img = cv2.imread(path)
        if img is None:
            return None
        h, w = img.shape[:2]
        scale = max_px / max(h, w)
        if scale < 1.0:
            img = cv2.resize(img, (max(1, int(w * scale)),
                                   max(1, int(h * scale))),
                             interpolation=cv2.INTER_AREA)
        ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])
        if not ok:
            return None
        return base64.b64encode(buf.tobytes()).decode("ascii")
    except Exception:  # noqa: BLE001
        log.exception("图片编码失败: %s", path)
        return None


def attach_images(messages, image_paths, max_px: int = 768) -> tuple:
    """把最后一条 user 消息的 content 转成 OpenAI content 数组
    （text + （图注 + image_url）×N），图片直发多模态模型。

    image_paths 元素可为 str（无图注）或 (path, label) 或
    (path, label, img_idx)——带图注时每张图前插一条文本块标注来源。
    **编号口径（P12）**：有 img_idx（dbchain 行）时用 `【图#N：…】`，与
    历史段 `[图#N]` / [附件] 段 `图#N` 完全一致；否则退化为附图顺序号
    `【图N：…】`（legacy 行为）。
    返回 (new_messages, n_attached)；无可用图片/无 user 消息时原样返回 0。
    """
    img_parts = []
    n = 0
    for item in image_paths:
        if isinstance(item, tuple):
            p = item[0]
            label = item[1] if len(item) > 1 else None
            img_idx = int(item[2]) if len(item) > 2 and item[2] else 0
        else:
            p, label, img_idx = item, None, 0
        b64 = encode_image_b64(p, max_px=max_px)
        if b64:
            n += 1
            if label:
                num = f"#{img_idx}" if img_idx else f"{n}"
                img_parts.append({"type": "text",
                                  "text": f"【图{num}：{label}】"})
            img_parts.append({
                "type": "image_url",
                "image_url": {"url": f"data:image/jpeg;base64,{b64}",
                              "detail": "auto"}})
    if not img_parts:
        return messages, 0
    out = [dict(m) for m in messages]
    for i in range(len(out) - 1, -1, -1):
        if out[i].get("role") == "user":
            text = out[i].get("content") or ""
            if not isinstance(text, str):
                return messages, 0
            out[i]["content"] = [{"type": "text", "text": text}] + img_parts
            return out, n
    return messages, 0
