# -*- coding: utf-8 -*-
"""prompt_fmt.py — AgentDB prompt 历史段格式化器。

按 docs/AGENTDB_DESIGN.md 块一 §4 样式生成 prompt 历史段：
- 会话头：[会话: {name}({群聊/私聊}) {talker}]
- 每行：#{seq} {HH:MM} {label} : {内容}
- 附件段：[附件] 图#N = path (原图/原图未下载) {宽x高}

输入行兼容三种形态（取值统一走 _row_get）：AgentDBReader 的 AgentMessage、
dict、任何有同名属性的对象。

R5 端到端审查修复点：
1. 引用兜底条件从 ref_seq==0 改为"ref 不在打印窗口内"——被引行在窗口外时
   也展开 ↪引用「…」（否则窗口外的引用在 prompt 里彻底消失）。
2. 窗口归属由调用方决定：format_history(rows, ..., max_rows=N)，N=0 表示
   不截断（默认 50 保持旧调用行为）。reader 取数条数与打印条数应一致。
3. 附件段只收**当前打印窗口内**出现的 img_idx（传同一个 max_rows），
   无 thumb_path/full_path 时输出 (缩略图已失效，原图未下载) 并跳过空路径。
4. _format_content 优先读 extra.enrich（媒体富化/写回结果能进 prompt）。
5. _format_ts 跨天时带 MM-DD。
6. 正文里的换行折叠为空格，保证"一条消息一行"（脏数据不再把行劈开）。
7. 空 sender / 群 id 当 sender 的标签：`系统` / `未知成员 <talker>`
   （R3；绝不输出 `(陌生人) <>`，也不把群 id 当人名）。
8. link 正文统一 `[链接] {title} {url}`（R1；reader 侧共用 link_content）。
9. 附件路径是 **workspace 相对路径**（`agentdb/thumbs/...`），调用方自行拼
   workspace 根；附件段与历史段必须同窗口 → 用 format_history_and_attachments()
   或给两者传同一个 max_rows。
"""

import time

# 附件行状态文案（无路径时）
STATUS_EXPIRED = "缩略图已失效，原图未下载"

# 发送者标签兜底（与 scripts/build_memories.py 的 _label 同口径：
# system → 系统；空 sender / 群 id 当 sender → 未知成员，绝不回退成会话名）
LABEL_SYSTEM = "系统"
LABEL_UNKNOWN = "未知成员"


def _row_get(row, key, default=None):
    """取值：dict.get / 对象属性双兼容。

    AgentMessage 两者都有（优先 .get，语义与 dict 一致）；裸对象走 getattr。
    """
    g = getattr(row, "get", None)
    if callable(g):
        try:
            return g(key, default)
        except TypeError:
            pass
    return getattr(row, key, default)


def _one_line(s) -> str:
    """正文折叠为单行（\r\n/\n → 空格）：prompt 行契约是"一条消息一行"。"""
    return (s or "").replace("\r\n", " ").replace("\n", " ").replace("\r", " ")


def link_content(title, extra) -> str:
    """link 正文的唯一渲染口径：`[链接] {title} {url}`。

    title 取 text > extra.title（title 为空则只给 url；两者都空则 "[链接]"）。
    不使用 extra.des 兜底：des 常是多行简介（"UP主：…\\n播放：…"），会污染
    单行 prompt。

    reader.AgentMessage.content 与 prompt_fmt._format_content 共用本函数：
    R1 实测 store._build_content 对 link 只给 `[链接] {url}`，生产 2,411 条
    链接标题全丢——两侧必须同一口径，否则 prompt 与富化匹配再次漂移。
    """
    ex = extra or {}
    t = (title or "").strip() or (ex.get("title") or "").strip()
    url = (ex.get("url") or "").strip()
    parts = ["[链接]"]
    if t:
        parts.append(t)
    if url:
        parts.append(url)
    return " ".join(parts)


def format_sender_label(row) -> str:
    """发送者标签：显示名 <wxid>。

    - 我 → "我 <wxid>"（wxid 缺失则 "我"）
    - 否则：显示名(首个非空: group_nick>remark>nickname) + " <wxid>"
    - 四元组全空 → "wxid(陌生人) <wxid>"
    - **system → "系统"；空 sender / 群 id 当 sender → "未知成员 <talker>"**
      （R3：W9 前 sender_wxid 被兜底成 talker，users 表里又有群 id 的昵称行
      → 渲染成 "示例群I <10000000002@chatroom>"，群名被当成人名。这里
      显式拦住：群 id 绝不是人，绝不回退成 talker 的显示名）
    """
    wxid = (_row_get(row, "sender_wxid", "") or "").strip()
    talker = (_row_get(row, "talker", "") or "").strip()
    kind = _row_get(row, "kind", "") or ""
    is_mine = _row_get(row, "is_mine", False)

    if kind == "system":
        # 撤回/入群/群公告：不是人发的，永远不给人名
        return LABEL_SYSTEM
    if is_mine:
        return f"我 <{wxid}>" if wxid else "我"

    # 未知发送者：空 sender，或群 id 被当成发送者
    # （群聊里 sender_wxid == talker 说明这行没有真实发送者；私聊里
    #   sender_wxid == talker 是正常的"对方"，不能误判）
    unknown = (not wxid) or wxid.endswith("@chatroom") or (
        talker.endswith("@chatroom") and wxid == talker)
    if unknown:
        return f"{LABEL_UNKNOWN} <{talker}>" if talker else LABEL_UNKNOWN

    group_nick = _row_get(row, "sender_group_nick", "") or ""
    remark = _row_get(row, "sender_remark", "") or ""
    nickname = _row_get(row, "sender_nickname", "") or ""

    display = group_nick or remark or nickname
    if not display:
        # 四元组全空：陌生人
        display = f"{wxid}(陌生人)"

    return f"{display} <{wxid}>"


def is_at_me(row) -> bool:
    """该行是否 @我（旧链路 builder 的 [@我] 标记，P2 保留）。

    AgentMessage.at_me 属性优先（reader 已把 mentions 收敛为"是否 @我"）；
    裸 dict/其它对象回退 mentions / 正文含 @所有人。
    """
    v = _row_get(row, "at_me", None)
    if v is not None:
        return bool(v)
    if _row_get(row, "mentions", None):
        return True
    return "@所有人" in (_row_get(row, "content", "") or "")


def _format_ts(ts_hint: float, ref_ts: float = 0) -> str:
    """ts_hint（秒 epoch）→ 本地时间。

    ref_ts 为上一行的时刻：跨天时带 MM-DD（只给 HH:MM 会丢掉日期，
    长历史窗口里 agent 无法判断"昨天/今天"）。
    """
    if not ts_hint:
        return "--:--"
    t = time.localtime(ts_hint)
    if ref_ts and time.localtime(ref_ts)[:3] != t[:3]:
        return time.strftime("%m-%d %H:%M", t)
    return time.strftime("%H:%M", t)


def _format_content(row, ref_seq: int = 0) -> str:
    """按 kind 格式化消息内容。

    使用 row["text"]（AgentDB 原始正文列），非 row["content"]（旧词表格式化）。
    ref_seq: quote 的 ref 物化命中且落在打印窗口内时的会话 seq（0=不在窗口）。
    extra.enrich（媒体富化/写回结果）优先——富化后 prompt 要看到富化内容。
    """
    kind = _row_get(row, "kind", "") or ""
    text = _row_get(row, "text", "") or ""
    extra = _row_get(row, "extra", None) or {}
    img_idx = _row_get(row, "img_idx", 0) or 0

    if kind == "image":
        base = f"[图#{img_idx}]"
    elif kind == "emoji":
        md5 = (extra.get("md5", "") or "")[:6]
        base = f"[表情#md5:{md5}]"
    elif kind == "link":
        # 标题必须保留（R1：2,411 条标题曾被丢掉）；与 reader.content 同口径
        base = link_content(text, extra)
    elif kind == "quote":
        # quote: 显示 "↩回复#{ref_seq} : {text}"；ref 不在窗口时只显示 text
        # （↪引用「…」兜底行由 format_history 追加）
        base = f"↩回复#{ref_seq} : {text}" if ref_seq > 0 else text
    elif kind == "system":
        base = text
    else:
        # file/video/voice/redpacket/location/card/miniprogram 等占位
        _PLACEHOLDERS = {
            "file": "[文件]",
            "video": "[视频]",
            "voice": "[语音]",
            "redpacket": "[红包]",
            "location": "[位置]",
            "card": "[名片]",
            "miniprogram": "[小程序]",
            "voip": "[语音通话]",
            "chathistory": "[聊天记录]",
            "placeholder": "[不支持的消息]",
            "unknown": "[未知消息]",       # 与 store._KIND_TO_PLACEHOLDER 对齐
        }
        base = _PLACEHOLDERS.get(kind, text)

    enrich = (extra.get("enrich") or "").strip()
    if enrich:
        # 富化结果优先：text/system 直接替换；媒体/链接保留标记后追加描述
        if kind in ("text", "system"):
            return enrich
        return f"{base} {enrich}" if base else enrich
    return base


# ---------------------------------------------------------------- 公开小工具
# builder.render_new_messages 复用同一口径（新消息段与历史段必须是同一套
# 图号/引用/发送者标签，否则 [图#N] 与 [附件] 的编号对不上）。
def row_get(row, key, default=None):
    return _row_get(row, key, default)


def one_line(s) -> str:
    return _one_line(s)


def format_content(row, ref_seq: int = 0) -> str:
    return _format_content(row, ref_seq=ref_seq)


def find_ref_row(rows, row):
    return _find_ref_row(rows, row)


def window_rows(rows, max_rows: int = 0) -> list:
    """打印窗口切片：max_rows>0 取尾部 N 条；0/负数 = 不截断。

    历史段与附件段必须传同一个 max_rows，否则两段窗口不一致
    （附件段会出现历史里根本没打印的 图#N）。
    """
    if not rows:
        return []
    if max_rows and max_rows > 0 and len(rows) > max_rows:
        return list(rows[-max_rows:])
    return list(rows)


def _find_ref_row(rows, row):
    """quote 行的被引行：先 ref_msg_id（ETL 物化的 messages.id），
    再 ref_svrid（msg_svr_id）。找不到返回 None。

    注意：ref_msg_id 不是 msg_svr_id（E4 走查 P0：字段错配导致 ↩回复#N
    永不出现）。
    """
    ex = _row_get(row, "extra", None) or {}
    ref_msg_id = ex.get("ref_msg_id") or 0
    ref_svrid = str(ex.get("ref_svrid") or "")
    if not ref_msg_id and not ref_svrid:
        return None
    for r in rows:
        if ref_msg_id and _row_get(r, "id") == ref_msg_id:
            return r
        if (not ref_msg_id and ref_svrid
                and str(_row_get(r, "msg_svr_id", "")) == ref_svrid):
            return r
    return None


def format_history(rows, session_name: str, talker: str,
                   max_rows: int = 50, mark_at_me: bool = True,
                   replied_seqs=None) -> str:
    """生成 prompt 历史段。

    会话头：[会话: {name}({群聊/私聊}) {talker}]
    每行：#{seq} {HH:MM} {label} : {内容}（跨天首行带 MM-DD）

    max_rows: 打印窗口条数。0 = 不截断。**窗口归属由调用方决定**：
    调用方从 reader 取了多少条就打印多少条（reader n 与 max_rows 传同一个
    值），附件段也应传同一个 max_rows 以保证两段窗口一致。

    mark_at_me: @我 的行前置 `[@我] `（旧 builder.render_history 的同款标记，
    决策层不能因为换渲染器就丢掉"哪条在叫我"）。传 False 关闭。

    replied_seqs: 已回复过的 seq 集合 → 行前置 `[已回] `（2026-09-09 重复
    回复事故：模型在历史窗口里看到早已答过的 @，每条新消息都重答一遍）。
    None/空 = 不标注，输出与旧版逐字节一致（compat_check_ocrcv_prompt）。

    行契约是"一条消息一行"：正文里的换行折叠为空格（与
    ContextBuilder._render_content 同款处理），否则脏数据里的 \n 会把
    一行劈成两行、破坏 "#seq 时间 标签 : 内容" 的逐行可解析性。
    """
    if not rows:
        return ""

    # 判断群聊/私聊：talker 含 @chatroom（与 reader.last_is_group 同口径）
    is_group = "@chatroom" in (talker or "")

    lines = []
    header = f"[会话: {session_name}({'群聊' if is_group else '私聊'}) {talker}]"
    lines.append(header)

    recent = window_rows(rows, max_rows)
    window_seqs = {_row_get(r, "seq", 0) for r in recent}
    prev_ts = 0

    for row in recent:
        seq = _row_get(row, "seq", 0)
        ts = _row_get(row, "ts_hint", 0) or 0
        ts_str = _format_ts(ts, prev_ts)
        prev_ts = ts or prev_ts
        label = format_sender_label(row)
        kind = _row_get(row, "kind", "") or ""

        if kind == "system":
            # 系统消息：#{seq} {HH:MM} 系统 : {text}
            content = _one_line(_row_get(row, "text", "") or "")
            lines.append(f"#{seq} {ts_str} 系统 : {content}")
            continue

        # quote：只有被引行落在打印窗口内才写 ↩回复#N
        ref_seq = 0
        ref_row = None
        if kind == "quote":
            ref_row = _find_ref_row(rows, row)
            cand = _row_get(ref_row, "seq", 0) if ref_row is not None else 0
            if cand and cand in window_seqs:
                ref_seq = cand

        content = _one_line(_format_content(row, ref_seq=ref_seq))
        at = "[@我] " if (mark_at_me and is_at_me(row)) else ""
        done = "[已回] " if (replied_seqs and seq in replied_seqs) else ""
        lines.append(f"{done}{at}#{seq} {ts_str} {label} : {content}")

        # 引用兜底（P2）：ref 不在打印窗口内（或全窗口都没物化命中）时，
        # 用 extra.ref_content / 被引行正文补一行摘要，agent 不至于看不到
        # 被引内容。
        if kind == "quote" and not ref_seq:
            ex = _row_get(row, "extra", None) or {}
            ref_content = (ex.get("ref_content") or "").strip()
            if not ref_content and ref_row is not None:
                ref_content = (_row_get(ref_row, "text", "") or
                               _row_get(ref_row, "content", "") or "").strip()
            if ref_content:
                ref_name = (ex.get("ref_name") or "").strip()
                who = f"{ref_name}: " if ref_name else ""
                lines.append(f"    ↪引用「{who}{_one_line(ref_content)[:60]}」")

    return "\n".join(lines)


def format_attachments(rows, max_rows: int = 0) -> str:
    """生成 [附件] 段：只收**打印窗口内** kind=image 的行。

    图#{img_idx} = {full_path or thumb_path} ({原图|原图未下载}) {宽x高} {发送者} {HH:MM}
    窗口内无图返回空串。

    **路径口径（W4 实测确认，设计如此）**：输出的路径是 AgentDB 原样值，
    **相对 workspace 根**（如 `agentdb/thumbs/<talker>/N_th_<md5>.jpg`，与
    旧链路 `media_path` = `<session>/<media_id>.png` 同一约定）。文档 §4 示例
    写成 `workspace/agentdb/...` 只是"workspace 根下的相对路径"的示意。
    **调用方需自行拼 workspace 根**（`os.path.join(WORKSPACE, path)`）才能
    得到可读文件；本函数不做绝对化，也不校验文件存在。

    **窗口参数（W4 实测：漏传会多出 12 条窗口外的图）**：max_rows 必须与
    同一次 prompt 的 format_history 传同一个值（0=全量，保持旧调用行为）。
    只想"两段天然一致"就直接用 format_history_and_attachments()。
    无 thumb_path/full_path 的行输出 (缩略图已失效，原图未下载) 且不带空路径。
    """
    window = window_rows(rows, max_rows)
    image_rows = [r for r in window
                  if _row_get(r, "kind") == "image"
                  and (_row_get(r, "img_idx", 0) or 0) > 0]
    if not image_rows:
        return ""

    lines = ["[附件]"]
    for row in image_rows:
        img_idx = _row_get(row, "img_idx", 0)
        full_path = _row_get(row, "full_path", "") or ""
        thumb_path = _row_get(row, "thumb_path", "") or ""
        extra = _row_get(row, "extra", None) or {}

        if full_path:
            path, status = full_path, "原图"
        elif thumb_path:
            path, status = thumb_path, "原图未下载"
        else:
            path, status = "", STATUS_EXPIRED

        w = extra.get("w", 0) or 0
        h = extra.get("h", 0) or 0
        dims = f" {w}x{h}" if w and h else ""
        # 发送者+时间（文档 §4 元数据承诺，E4 走查 P1）
        meta = f" {format_sender_label(row)} {_format_ts(_row_get(row, 'ts_hint', 0))}"

        if path:
            lines.append(f"图#{img_idx} = {path} ({status}){dims}{meta}")
        else:
            # 空路径不占位（"= " 后面什么都不写会让模型以为路径丢了）
            lines.append(f"图#{img_idx} ({status}){dims}{meta}")

    return "\n".join(lines)


def format_history_and_attachments(rows, session_name: str, talker: str,
                                   max_rows: int = 50):
    """一次拿到历史段与附件段，**保证两段同一窗口**（推荐入口）。

    返回 (history_text, attachments_text)。等价于
    `format_history(rows, session_name, talker, max_rows)` +
    `format_attachments(rows, max_rows)`，但调用方无法把 max_rows 传漏/传错
    （W4 实测：漏传会多出 12 条窗口外的图）。窗口归属仍由调用方决定：
    reader 取多少条就传多少 max_rows；0=不截断。
    """
    return (format_history(rows, session_name, talker, max_rows=max_rows),
            format_attachments(rows, max_rows=max_rows))
