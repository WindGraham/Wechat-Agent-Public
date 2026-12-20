# -*- coding: utf-8 -*-
"""normalize.py — 微信 message 行 → 标准消息 dict（dbchain P1 核心）。

输入：mirror 明文库 message 表行（msgId/msgSvrId/type/isSend/createTime/
talker/content/imgPath）。
输出：NormalizedMsg（dict），kind 全表见 KIND_* 常量。

设计依据：docs/DESIGN_DB_CHAIN.md §3/§十一/§十三/§十四（全部本机实测）。
- type 高 16 位是标志位，类型 = type & 0xFFFF（原始值存 extra.raw_type）
- 群聊 content 前缀 "发送者wxid:\n正文"（私聊无前缀）；前缀需形态校验，
  否则 sender 留空并标 extra.sender_unknown=True（R5 P1）
- isSend: 0=收到 1=我发出 2=发送中；NULL 保留为 None（extra.is_send_unknown）
  下游 store/agentdb 用 `if is_send` 判定，None 与 0 同效（按"收到"处理），
  需要区分时读 extra.is_send_unknown
- isSend=2 仅对普通消息跳过；type 10000/10002 的系统消息正常归一为 system
  （extra.sending_sys=True，R5 P2）
- quote 的 refermsg.svrid 可 99.8% 回 join 同会话原消息
- quote refermsg.content 落库前扁平化（去 XML 标签 + 压空白 + 截 500 字），
  原含 XML 时 extra.ref_is_raw=True（R5 P1：1,311/8,942 条含换行/XML）

草稿验证记录（/tmp/dbchain_draft/normalize.py，77,242 条真实数据）：
- unknown 仅 6 条（0.008%），为 appmsg 子类型 1/63/25/124 的稀有新卡片；
- image.thumb_md5 / quote.ref_svrid / link.url 提取率 100%；
- emoji.md5 提取率 99.7%（15 条为冒号格式，R5 P2 已补兜底正则 → 100%）。
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from typing import Optional

# 从 identity 复用 split_sender_ex（identity.py 已暴露同名函数，避免重复定义）
from .identity import split_sender_ex

# ---- kind 全表 ----
KIND_TEXT = "text"
KIND_IMAGE = "image"
KIND_VOICE = "voice"
KIND_VIDEO = "video"
KIND_EMOJI = "emoji"
KIND_LINK = "link"          # appmsg 5 + 4(带 appid 的分享)
KIND_QUOTE = "quote"        # appmsg 57（refermsg 含 svrid 回链）
KIND_FILE = "file"          # appmsg 6
KIND_CHATHISTORY = "chathistory"  # appmsg 19
KIND_REDPACKET = "redpacket"
KIND_MINIPROGRAM = "miniprogram"  # appmsg 33/36
KIND_LOCATION = "location"        # type 48
KIND_VOIP = "voip"                # type 50
KIND_CARD = "card"                # type 42 名片
KIND_SYSTEM = "system"            # 10000/10002 + sysmsgtemplate
KIND_PLACEHOLDER = "placeholder"  # appmsg 62/51/8（微信自身"不支持展示"）
KIND_PAT = "pat"  # appmsg 62 拍一拍（patMsg 结构，2026-10-21 起解析）
KIND_SKIP = "skip"                # isSend=2 发送中
KIND_UNKNOWN = "unknown"

# 公众号/系统 talker（§7.2 dbchain_ignore_official 用）
OFFICIAL_RE = re.compile(r"^(gh_|filehelper$|notifymessage$|newsapp$|fmessage$|"
                         r"floatbottle$|qmessage$|qqsync$|weixin$|weibo$|"
                         r"qqmail$|tmessage$|medianote$)")


def is_official(talker: str) -> bool:
    return bool(OFFICIAL_RE.search(talker or ""))


def _xt(root: Optional[ET.Element], path: str) -> str:
    if root is None:
        return ""
    e = root.find(path)
    return (e.text or "").strip() if e is not None and e.text else ""


_TAG_RE = re.compile(r"<[^>]+>")
_CDATA_RE = re.compile(r"<!\[CDATA\[|\]\]>")   # 反解后的 CDATA 残留标记
_WS_RE = re.compile(r"\s+")
_EMOJI_COLON_RE = re.compile(r"^[^:]+:\d+:\d+:([0-9a-fA-F]{32}):")
_REF_MAX = 500


def _parse_patmsg(app) -> "dict | None":
    """从 appmsg 树提取拍一拍（<patMsg><record>）。

    返回 {"from_wxid", "patted_wxid", "text"}；无 patMsg 结构返回 None。
    text 用模板原文（"${wxid}" 占位符保留，渲染层按生产链换昵称——与
    历史发送者解析同一优先级：群昵称>备注>昵称，禁止另起映射）。
    """
    pat = app.find("patMsg")
    if pat is None:
        # 有的版本挂在 msg 根下
        return None
    rec = pat.find("records/record")
    if rec is None:
        return None
    from_wxid = (rec.findtext("fromUser") or "").strip()
    patted = (rec.findtext("pattedUser") or "").strip()
    template = (rec.findtext("template") or "").strip()
    if not template:
        template = '"${%s}" 拍了拍 "${%s}"' % (from_wxid, patted)
    return {"from_wxid": from_wxid, "patted_wxid": patted, "text": template}


def _flatten_ref(raw: str) -> tuple:
    """quote refermsg.content 扁平化 -> (扁平文本, 原含 XML 标志)。

    R5 P1：ref_content 含换行/XML 会污染旧契约 content——store._build_content
    拼 "ref_name:ref_content\\n引用者正文"，旧 builder 按 "\\n" 切分时把 XML
    当正文。落库前统一去标签（含 CDATA 残留）+ 压空白 + 截 500 字；原含 XML
    时标记 ref_is_raw。
    """
    raw = raw or ""
    is_raw = bool(_TAG_RE.search(raw) or _CDATA_RE.search(raw))
    flat = _CDATA_RE.sub(" ", _TAG_RE.sub(" ", raw))
    flat = _WS_RE.sub(" ", flat).strip()
    return flat[:_REF_MAX], is_raw


def normalize_row(msg_id, msg_svr_id, rtype, is_send, create_time,
                  talker, content, img_path) -> dict:
    """message 表行 → 标准 dict。纯函数，无 IO。

    is_send 三态：0/1/2 原样保留，原始 NULL → None（extra.is_send_unknown=True）。
    下游 store._build_content / agentdb._sender_snapshot 均以 `if is_send` 判定
    "我发出"，None 与 0 同效（按"收到"处理）；需要区分 NULL 时读 extra。
    """
    t = (rtype or 0) & 0xFFFF
    sender, body, sender_unknown = split_sender_ex(content, talker, is_send)
    out = {
        "msg_id": msg_id, "msg_svr_id": msg_svr_id, "talker": talker,
        "sender_wxid": sender,
        # 三态保留：None 表示源库 isSend 为 NULL（R5 P1，10 条 type=10000
        # 语音通话事件实测），不再静默压成 0
        "is_send": is_send if is_send in (0, 1, 2) else None,
        "create_time": create_time, "kind": KIND_UNKNOWN,
        "text": "", "extra": {},
    }
    # 高位标志位：type 低 16 位是消息类型，高位是标志（13,196 行实测 >65535）
    out["extra"]["raw_type"] = rtype if rtype is not None else 0
    if sender_unknown:
        out["extra"]["sender_unknown"] = True
    if is_send is None:
        out["extra"]["is_send_unknown"] = True
    # isSend=2 且系统消息（10000/10002）：不再当"发送中"丢弃（R5 P2，
    # 实测 6 条 type=10002 sysmsgtemplate 已完成通知被 KIND_SKIP 误伤）
    sending_sys = is_send == 2 and t in (10000, 10002)
    if is_send == 2 and not sending_sys:
        out["kind"] = KIND_SKIP
        return out
    if sending_sys:
        out["extra"]["sending_sys"] = True
    if t == 1:
        out.update(kind=KIND_TEXT, text=body)
        return out
    if t == 3:
        out["kind"] = KIND_IMAGE
        try:
            img = ET.fromstring(body).find("img")
            if img is not None:
                # update 而非覆盖：保留 raw_type/sender_unknown 等元信息
                out["extra"].update({
                    "md5": img.get("md5") or "",
                    "aeskey": img.get("aeskey") or "",
                    "size": int(img.get("length") or 0),
                    # 原图尺寸：优先 hdwidth/hdheight，回退缩略图尺寸
                    # （文档 §2 承诺 image{w,h}，E4 走查 P1）
                    "w": int(img.get("hdwidth") or img.get("cdnthumbwidth") or 0),
                    "h": int(img.get("hdheight") or img.get("cdnthumbheight") or 0),
                    "thumb_md5": (img_path or "").rsplit("th_", 1)[-1]
                                 if "th_" in (img_path or "") else "",
                })
        except ET.ParseError:
            pass
        return out
    if t == 34:
        out["kind"] = KIND_VOICE
        m = re.search(r'voicelength="(\d+)"', body)
        if m:
            out["extra"]["voice_ms"] = int(m.group(1))
        # R5 P3：语音 XML 属性补全（实测 47/47 条含 voiceformat+aeskey）
        m = re.search(r'voiceformat="([^"]*)"', body)
        if m:
            out["extra"]["voice_format"] = m.group(1)
        m = re.search(r'aeskey="([^"]*)"', body)
        if m:
            out["extra"]["aeskey"] = m.group(1)
        return out
    if t == 43:
        out["kind"] = KIND_VIDEO
        return out
    if t == 47:
        out["kind"] = KIND_EMOJI
        m = re.search(r'md5="([0-9a-fA-F]{32})"', body)
        if m:
            out["extra"]["md5"] = m.group(1).lower()
        else:
            # R5 P2：自己发的表情 content 是冒号格式
            # 'wxid:ts:flag:<32hex>::0'（实测 15 条无 md5="..."），补兜底
            m = _EMOJI_COLON_RE.match(body or "")
            if m:
                out["extra"]["md5"] = m.group(1).lower()
        return out
    if t == 48:
        out["kind"] = KIND_LOCATION
        m = re.search(r'label="([^"]*)"', body)
        out["text"] = m.group(1) if m else ""
        # R5 P3：补 x/y/scale（实测 13/13 条齐全）
        for key in ("x", "y"):
            m = re.search(r'\b%s="([^"]*)"' % key, body)
            if m:
                try:
                    out["extra"][key] = float(m.group(1))
                except ValueError:
                    out["extra"][key] = m.group(1)
        m = re.search(r'\bscale="([^"]*)"', body)
        if m:
            try:
                out["extra"]["scale"] = int(float(m.group(1)))
            except ValueError:
                out["extra"]["scale"] = m.group(1)
        return out
    if t == 50:
        out["kind"] = KIND_VOIP
        m = re.search(r"<!\[CDATA\[(.*?)\]\]>", body, re.S)
        out["text"] = (m.group(1) if m else "")[:100]
        return out
    if t == 42:
        out["kind"] = KIND_CARD
        m = re.search(r'nickname="([^"]*)"', body)
        out["text"] = m.group(1) if m else ""
        # R5 P3：补 username/alias（实测 6/6 条含 username，alias 可为空）
        m = re.search(r'\busername="([^"]*)"', body)
        if m:
            out["extra"]["username"] = m.group(1)
        m = re.search(r'\balias="([^"]*)"', body)
        if m:
            out["extra"]["alias"] = m.group(1)
        return out
    if t in (10000, 10002) or "sysmsgtemplate" in body[:200]:
        out.update(kind=KIND_SYSTEM, text=re.sub(r"<[^>]+>", "", body)[:200])
        return out
    if t == 49:
        return _normalize_appmsg(out, body)
    return out


def _normalize_appmsg(out: dict, body: str) -> dict:
    body = (body or "").strip()
    # 若 body 为空或未就绪（如只有前缀、缺少 XML 标签），标记为 skip，
    # 避免提前入库为 unknown，等待微信将完整 XML 写入后再消费
    if not body or not body.startswith("<"):
        out["kind"] = KIND_SKIP
        return out
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        # XML 不完整（可能处于微信分段写入中间态），暂缓入库
        out["kind"] = KIND_SKIP
        return out
    app = root.find("appmsg")
    if app is None:
        app = root
    sub = _xt(app, "type")
    title = _xt(app, "title")
    if sub in ("5", "4"):
        out.update(kind=KIND_LINK, text=title)
        out["extra"].update({
            "url": _xt(app, "url"), "des": _xt(app, "des"),
            "source": _xt(app, "sourcedisplayname")
            or _xt(app, "mmreader/publisher/nickname")})
    elif sub == "57":
        out.update(kind=KIND_QUOTE, text=title)
        ref = app.find("refermsg")
        if ref is not None:
            ref_content, ref_is_raw = _flatten_ref(_xt(ref, "content"))
            out["extra"].update({
                "ref_svrid": _xt(ref, "svrid"),
                "ref_name": _xt(ref, "displayname"),
                "ref_type": _xt(ref, "type"),
                "ref_content": ref_content,
                "ref_is_raw": ref_is_raw,
            })
    elif sub == "6":
        out.update(kind=KIND_FILE, text=title)
        out["extra"]["size"] = _xt(app, "appattach/totallen")
    elif sub == "19":
        out.update(kind=KIND_CHATHISTORY, text=title)
    elif sub in ("33", "36"):
        out.update(kind=KIND_MINIPROGRAM, text=title)
    elif sub in ("2001", "2002") or "wcpayinfo" in body:
        out["kind"] = KIND_REDPACKET
    elif sub in ("62", "51", "8", ""):
        # 拍一拍（patMsg）：appmsg 62/51/8 里绝大多数是拍一拍，真实结构在
        # <patMsg><record><fromUser>/<pattedUser>/<template>。解析成可读
        # 文本 + 归正发送者（fromUser），不再显示"未知成员的不支持的消息"
        # （2026-10-21：全库 602 条全是拍一拍，本群 88 条，占比 15% 噪音）。
        pat = _parse_patmsg(app)
        if pat is not None:
            out.update(kind=KIND_PAT, text=pat["text"])
            out["extra"].update({
                "pat_from": pat["from_wxid"],
                "pat_patted": pat["patted_wxid"],
            })
            if pat["from_wxid"]:
                out["sender_wxid"] = pat["from_wxid"]
        else:
            out.update(kind=KIND_PLACEHOLDER, text=title[:100])
    else:
        out.update(kind=KIND_UNKNOWN, text=title[:100])
        out["extra"]["appmsg_sub"] = sub
    return out
