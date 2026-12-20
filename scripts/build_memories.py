#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""build_memories.py — 用 deepseek-v4-flash-vision-exp 高并发重建全部 memory。

数据源：workspace/agentdb/agent.db（已清洗的 AgentDB，全量历史，只读）
输出：workspace/memory/users/<wxid>.json / sessions/<talker>.json
     （与 MemoryStore 格式逐字段一致：{user|session, aliases, updated_at, facts[]}）

用法：
  .venv/bin/python scripts/build_memories.py                       # 全量
  .venv/bin/python scripts/build_memories.py --dry-run             # 只打印 prompt 与字符数
  .venv/bin/python scripts/build_memories.py --limit 20 --concurrency 8 --out /tmp/sbx
  .venv/bin/python scripts/build_memories.py --pick "10000000004@chatroom,wxid_friend0002"
  .venv/bin/python scripts/build_memories.py --only wxid_ownerplaceholder --resume

组装规则：
  群聊：该群全部历史（超 CHAR_CAP 按时间新→旧截断）
  个人：以他的每条消息为锚点 ±WIN 条语境窗口，同窗合并成对话段；
        引用链内联展开（↩引用原文在 DB extra.ref_content 里）；
        私信（talker=该 wxid）只补窗口未覆盖的 seq（按 seq 去重）；
        超限同样新→旧截断。

返回契约：仅 JSON {"memories": [{key, content, confidence}]}，可多条的。

R1 审查修复（P0/P1）：
  1 标签 `显示名(尾号) <wxid>`，system→系统，空 sender→未知成员（同名消歧）
  2/3 system prompt 硬锚定唯一主人 wxid_ownerplaceholder；指定对象块强制复述尾号
  4 解析失败不写文件；5 confidence 容错 + gather/单任务隔离 + manifest 追加
  6 --resume 判据 = 文件存在 且 facts 非空 且 JSON 合法
  7 私信段按 seq 去重；8 段头/群材料头带群名；9 用户表排除非人类 id
  10 链接带 title；11 kind 中文占位；12 CHAR_CAP 含 system+名册，默认 800k 并打印
  13 facts id 稳定 sha1[:8]；14 key 白名单；15 updated_at 按文件区分；16 aliases 去重
"""
import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
import sqlite3
import sys
import time

log = logging.getLogger("build_memories")
API_URL = "https://api.deepseek.com/chat/completions"
MODEL = "deepseek-v4-flash-vision-exp"
CHAR_CAP = 800_000          # 单次调用字符安全上限（system + 名册 + 材料）
WIN = 50                    # 个人语境窗口半径（前后各 50 条）
SUFFIX_LEN = 5              # 标签尾号长度（示例：主人(o0d22) <wxid_ownerplaceholder>）

MASTER_WXID = "wxid_ownerplaceholder"     # 本猫唯一主人：主人
MASTER_NAME = "主人"
SELF_WXID = "wxid_selfplaceholder"       # 库主（陈曦）
SELF_NAME = "陈曦"
SYSTEM_LABEL = "系统"
UNKNOWN_LABEL = "未知成员"

# 允许的 9 类 key（其余一律归 general）
MEM_KEYS = ("preference", "identity", "relation", "promise", "culture",
            "topic", "skill", "alias", "general")

# kind → 中文占位（不许出现英文 kind）
KIND_LABEL = {
    "image": "[图片]", "emoji": "[表情]", "file": "[文件]", "video": "[视频]",
    "voice": "[语音]", "redpacket": "[红包]", "chathistory": "[聊天记录]",
    "location": "[位置]", "card": "[名片]", "miniprogram": "[小程序]",
    "placeholder": "[不支持的消息]", "unknown": "[不支持的消息]",
    "voip": "[语音通话]",
}
# 带正文的 kind：占位后拼 text（文件名/标题/卡片名等）
KIND_WITH_TEXT = ("file", "chathistory", "location", "card", "miniprogram",
                  "redpacket")

# 非人类 id：系统号 / 公众号 / 服务号（@chatroom / gh_* / notifymessage / filehelper …）
NON_HUMAN_IDS = frozenset({
    "filehelper", "weixin", "weixinreminder", "mphelper",
    "weixinguanhaozhushou", "notifymessage", "officialaccounts",
    "service_officialaccounts", "appbrand_notify_message",
    "appbrandcustomerservicemsg", "opencustomerservicemsg",
    "conversationboxservice", "downloaderapp", "facebookapp", "feedsapp",
    "floatbottle", "fmessage", "lbsapp", "linkedinplugin", "masssendapp",
    "medianote", "newsapp", "qqfriend", "qqmail", "schedule_message",
    "shakeapp", "voiceinputapp", "voicevoipapp", "voipapp", "brandecstemplatemsg",
    "brandecstemplatemsg@fakeuser", "exmail_tool", "qqsync", "tmessage",
})

SYSTEM_PROMPT = """你是陈曦，一只住在微信里的猫娘。现在你在整理自己的记忆小本本。

给你一段真实的聊天记录原材料，你要写下关于【指定对象】的记忆，供以后的自己查阅。

## 认人规则（最重要，先读这个）
- 原材料每行末尾的 <wxid> 是**唯一身份锚**。行首的显示名只是给人看的，
  同名/同群昵称可能对应不同的人，绝不能只看名字。
- **本猫的主人只有一个：主人，wxid 固定为 wxid_ownerplaceholder。**
  材料里只有带 <wxid_ownerplaceholder> 标签的行才是主人说的。
  材料里其他显示名同样是「主人」、但 wxid 不同的行，**都是别人、都不是主人**，
  绝不许把他们写成主人，也绝不许把他们的言行记到主人头上。
  就算某行里有人自称或被叫「主人」「主人」，只要 wxid 不是
  wxid_ownerplaceholder，那也不是主人。
- 同一个 wxid 才是同一个人：不同群昵称、改过昵称都还是同一个人。
- 写记忆提到人时，必须写成「显示名(尾号)」，尾号取 wxid 末尾 5 位，
  例如「主人(o0d22)」；同名多人时**禁止**只写昵称当主体称谓，必须带尾号
  或完整 wxid。
- 不确定某句话是谁说的，宁可不写；原材料里看不到的事实绝不许编。

## 口吻
- 用猫猫的口吻写：自称"本猫"，软乎乎但信息密度高，例如
  "本猫记得 Deke 追问过本猫怎么认出主人的，本猫没告诉他喵"
- 全部用第三人称指代对方（用TA的显示名(尾号)）

## 输出契约（严格遵守）
- 只输出一个 JSON 对象，不要任何前后文字、不要 markdown 代码围栏：
  {"memories": [{"key": "...", "content": "...", "confidence": 0.9}]}
- memories 可以多条（5~15 条，信息少就少写，不许编）
- key 从这里面选：preference(偏好忌讳) / identity(身份背景) / relation(人际关系) /
  promise(承诺约定) / culture(群体文化，仅群聊) / topic(近期关注) / skill(技能项目) /
  alias(外号别称) / general(其他值得记的)
- content 是一句完整的话，包含具体事实（谁、什么、何时/哪群），不要空泛
- confidence 0.5~1.0，没把握的推测写低点并注明"疑似"
"""

# ---------------------------------------------------------------- 小工具
def _g(row, key, default=""):
    """兼容 sqlite3.Row / dict 的取值（缺列不抛）。"""
    try:
        v = row[key]
    except (KeyError, IndexError, TypeError):
        return default
    return default if v is None else v


def _clean(s):
    return re.sub(r"\s+", " ", str(s or "")).strip()


def _suffix(wxid):
    wx = _clean(wxid)
    return wx[-SUFFIX_LEN:] if wx else "?"


def _sha8(s):
    return hashlib.sha1(str(s or "").encode("utf-8")).hexdigest()[:8]


def norm_key(k):
    """key 白名单：9 类之外（如 opinion）一律 general。"""
    k = _clean(k).lower()
    return k if k in MEM_KEYS else "general"


def _coerce_conf(v, default=0.8):
    """confidence 容错：None/'high'/'.'/nan/inf → default；越界裁剪，不抛。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    if f != f or f in (float("inf"), float("-inf")):
        return default
    return min(1.0, max(0.0, f))


def _fmt_ts(ms):
    try:
        ms = int(ms or 0)
    except (TypeError, ValueError):
        return "?"
    if ms <= 0:
        return "?"
    try:
        return time.strftime("%m-%d %H:%M", time.localtime(ms / 1000))
    except (OverflowError, OSError, ValueError):
        return "?"


def _is_human_id(wx, users=None):
    """非人类 id 过滤：群 id / 公众号 / 系统号 / 服务号 → False。"""
    wx = _clean(wx)
    if not wx or len(wx) > 40:
        return False
    if any(c in wx for c in '<>"'):
        return False
    low = wx.lower()
    if low.endswith(("@chatroom", "@app", "@fakeuser", "@openim")):
        return False
    if low.startswith(("gh_", "fake_")):
        return False
    if low in NON_HUMAN_IDS:
        return False
    u = (users or {}).get(wx) or {}
    alias = _clean(u.get("alias")).lower()
    # 老式公众号 id（如 a40067909/潇湘晨报 xxcbwx）：别名以 wx 结尾且 utype 为号类
    if alias.endswith("wx") and u.get("utype") in (0, 3):
        return False
    return True


def _is_done(path):
    """--resume 判据：文件存在 且 JSON 合法 且 facts 非空。"""
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return False
    return isinstance(doc, dict) and bool(doc.get("facts"))


# ---------------------------------------------------------------- 标签/渲染
def _display(wxid, users, members, talker, row=None):
    gn = _clean(_g(row, "sender_group_nick")) if row is not None else ""
    gn = gn or _clean((members or {}).get((talker, wxid), ""))
    u = (users or {}).get(wxid) or {}
    name = gn or _clean(u.get("remark")) or _clean(u.get("nickname"))
    return name or wxid


def _label(row, users, members, talker):
    """材料行标签：显示名(尾号) <wxid>；system→系统；空 sender→未知成员。"""
    kind = _clean(_g(row, "kind"))
    wx = _clean(_g(row, "sender_wxid"))
    if kind == "system":
        return SYSTEM_LABEL
    if _g(row, "is_mine", 0):
        return f"我({SELF_NAME}) <{SELF_WXID}>"
    if not wx:
        return UNKNOWN_LABEL
    if wx.endswith("@chatroom") or wx.endswith("@openim"):
        return SYSTEM_LABEL
    return f"{_display(wx, users, members, talker, row)}({_suffix(wx)}) <{wx}>"


def _render_body(row):
    """单行正文：kind → 中文占位；link 带 title。"""
    kind = _clean(_g(row, "kind"))
    text = _clean(_g(row, "text"))
    raw_ex = _g(row, "extra_json", "{}")
    if isinstance(raw_ex, dict):
        ex = raw_ex
    else:
        try:
            ex = json.loads(raw_ex or "{}")
        except (ValueError, TypeError):
            ex = {}
    if not isinstance(ex, dict):
        ex = {}
    if kind == "text":
        return text
    if kind == "system":
        return text
    if kind == "quote":
        ref = re.sub(r"<[^>]+>", " ", str(ex.get("ref_content", "")))
        ref = _clean(ref)
        who = _clean(ex.get("ref_name", ""))
        return f"↩引用({who}: {ref[:60]}) {text}" if ref else text
    if kind == "link":
        title = text or _clean(ex.get("title")) or _clean(ex.get("des"))
        url = _clean(ex.get("url"))
        return f"[链接] {title} {url}".strip()
    label = KIND_LABEL.get(kind)
    if label is None:
        return text or "[不支持的消息]"
    if text and kind in KIND_WITH_TEXT:
        return f"{label} {text}"
    return label


def _render_rows(rows, users, members, talker):
    """渲染成 `#seq HH:MM 标签 <wxid> : 内容`。"""
    out = []
    for r in rows:
        body = _render_body(r)
        if not body:
            continue
        out.append(f"#{_g(r, 'seq')} {_fmt_ts(_g(r, 'ts'))} "
                   f"{_label(r, users, members, talker)} : {body}")
    return out


def _cap_newest(lines, cap):
    """超字符上限：从旧到新丢（保留最新）。"""
    total, keep = 0, []
    for ln in reversed(lines):
        total += len(ln) + 1
        if total > cap:
            break
        keep.append(ln)
    keep.reverse()
    if not keep and lines and cap > 0:
        keep = [lines[-1]]
    return keep, len(lines) - len(keep)


# ---------------------------------------------------------------- 材料组装
def build_group_material(db, talker, users, members, names, cap=CHAR_CAP):
    rows = db.execute(
        "SELECT seq, ts, sender_wxid, sender_group_nick, is_mine, kind, text,"
        " extra_json FROM messages WHERE talker=? ORDER BY seq",
        (talker,)).fetchall()
    name = _clean((names or {}).get(talker)) or talker
    lines = _render_rows(rows, users, members, talker)
    keep, dropped = _cap_newest(lines, max(200, cap))
    header = f"【群聊：{name}({talker}) 共 {len(rows)} 行"
    header += (f"，因长度省略最旧 {dropped} 行】" if dropped else "】")
    return "\n".join([header] + keep)


def build_user_material(db, wxid, users, members, names, cap=CHAR_CAP):
    """±WIN 窗口合并 + 私信（只补未覆盖的 seq）。"""
    segs = []
    covered = {}
    sessions = [r[0] for r in db.execute(
        "SELECT DISTINCT talker FROM messages WHERE sender_wxid=?", (wxid,))]
    for talker in sessions:
        my_seqs = [r[0] for r in db.execute(
            "SELECT seq FROM messages WHERE talker=? AND sender_wxid=?"
            " ORDER BY seq", (talker, wxid))]
        if not my_seqs:
            continue
        maxseq = db.execute(
            "SELECT max(seq) FROM messages WHERE talker=?",
            (talker,)).fetchone()[0] or 0
        ivs = []
        for s in my_seqs:
            lo, hi = max(1, s - WIN), min(maxseq, s + WIN)
            if ivs and lo <= ivs[-1][1] + 1:
                ivs[-1][1] = max(ivs[-1][1], hi)
            else:
                ivs.append([lo, hi])
        cov = covered.setdefault(talker, set())
        name = _clean((names or {}).get(talker)) or talker
        for lo, hi in ivs:
            rows = db.execute(
                "SELECT seq, ts, sender_wxid, sender_group_nick, is_mine,"
                " kind, text, extra_json FROM messages"
                " WHERE talker=? AND seq BETWEEN ? AND ? ORDER BY seq",
                (talker, lo, hi)).fetchall()
            if not rows:
                continue
            cov.update(_g(r, "seq") for r in rows)
            lines = _render_rows(rows, users, members, talker)
            segs.append((_g(rows[-1], "ts"),
                         f"【{name}({talker}) 对话段 #{lo}-#{hi}】\n"
                         + "\n".join(lines)))
    # 私信：talker 就是该 wxid（与库主的 1:1）；窗口已覆盖的 seq 不再重复
    priv = db.execute(
        "SELECT seq, ts, sender_wxid, sender_group_nick, is_mine, kind, text,"
        " extra_json FROM messages WHERE talker=? ORDER BY seq",
        (wxid,)).fetchall()
    cov = covered.setdefault(wxid, set())
    fresh = [r for r in priv if _g(r, "seq") not in cov]
    if fresh:
        lines = _render_rows(fresh, users, members, wxid)
        if lines:
            name = _clean((names or {}).get(wxid)) or _display(
                wxid, users, members, wxid)
            segs.append((_g(fresh[-1], "ts"),
                         f"【私信：{name}({wxid}) 共 {len(fresh)} 行】\n"
                         + "\n".join(lines)))
    segs.sort(key=lambda x: x[0] or 0)
    parts = [s[1] for s in segs]
    keep, total = [], 0
    for seg in reversed(parts):
        if keep and total + len(seg) + 2 > cap:
            break
        total += len(seg) + 2
        keep.append(seg)
    keep.reverse()
    body = "\n\n".join(keep)
    if len(keep) < len(parts):
        body += f"\n\n（更早的 {len(parts) - len(keep)} 段因长度省略）"
    return body


def build_roster(talker, users, members):
    lines = []
    for (t, w), g in (members or {}).items():
        if t != talker:
            continue
        u = (users or {}).get(w) or {}
        name = (_clean(g) or _clean(u.get("remark"))
                or _clean(u.get("nickname")) or w)
        lines.append(
            f"  {name}({_suffix(w)}) <{w}> → 群昵称:{_clean(g) or '-'}"
            f" 昵称:{_clean(u.get('nickname')) or '-'}"
            f" 备注:{_clean(u.get('remark')) or '-'}")
    lines.sort()
    if not lines:
        return ""
    return (f"【成员名册】（{len(lines)} 人；认人只认 <wxid>，"
            f"同名不同 wxid 是不同的人）\n" + "\n".join(lines) + "\n")


# ---------------------------------------------------------------- prompt
def assemble_prompt(system, prefix, material, cap=CHAR_CAP):
    """把 system + 前缀（指定对象+名册）+ 材料拼进 cap；返回 (prompt, 总字符数)。"""
    budget = cap - len(system) - len(prefix)
    if budget < 200:
        budget = 200
    notice = "（更早的材料因长度省略）\n"
    if len(material) > budget:
        tail = material[-max(1, budget - len(notice)):]
        nl = tail.find("\n")
        if nl != -1:
            tail = tail[nl + 1:]
        material = notice + tail
    up = prefix + material
    return up, len(system) + len(up)


def group_prompt_prefix(talker, disp, roster_txt):
    return (f"【指定对象】群聊「{disp}」（{talker}）。"
            f"请整理这个群的群聊记忆（氛围/文化/关键成员/近期话题/内部梗）。\n\n"
            + (roster_txt + "\n" if roster_txt else ""))


def user_prompt_prefix(wxid, disp, user_row, gnicks):
    u = user_row or {}
    gnick_s = "/".join(sorted({g for g in (gnicks or []) if g}))
    head = (f"【指定对象】用户 {disp}（wxid: {wxid}，"
            f"昵称: {_clean(u.get('nickname'))}，"
            f"备注: {_clean(u.get('remark'))}，"
            f"微信号: {_clean(u.get('alias'))}，群昵称: {gnick_s}）。\n")
    warn = (f"⚠️ 材料里只有带 <{wxid}> 标签的行才是这个人说的；"
            f"同名不同 wxid 是别人，别记到TA头上。\n"
            f"⚠️ 写关于这个人的每条记忆都必须复述尾号："
            f"{disp}({_suffix(wxid)})，禁止只用昵称指代。\n")
    if _clean(wxid) == MASTER_WXID:
        owner = (f"⚠️ 这个人就是本猫唯一的主人（{MASTER_NAME}，"
                 f"wxid 固定 {MASTER_WXID}）。\n")
    else:
        owner = (f"⚠️ 这个人的 wxid 是 {wxid}，**不是** {MASTER_WXID}，"
                 f"所以TA**不是主人**；禁止把TA写成主人，"
                 f"也禁止把主人的事记到TA头上。\n")
    return head + warn + owner + "\n"


def user_prompt(wxid, disp, user_row, gnicks, material):
    return user_prompt_prefix(wxid, disp, user_row, gnicks) + material


def group_prompt(talker, disp, roster_txt, material):
    return group_prompt_prefix(talker, disp, roster_txt) + material


# ---------------------------------------------------------------- LLM 调用
async def call_llm(session, sem, key, system, user, task_id, retries=4):
    import aiohttp
    payload = {"model": MODEL, "max_tokens": 16384,
               "messages": [{"role": "system", "content": system},
                            {"role": "user", "content": user}]}
    delay = 2.0
    for attempt in range(retries):
        try:
            async with sem, session.post(
                    API_URL, json=payload,
                    headers={"Authorization": f"Bearer {key}"},
                    timeout=aiohttp.ClientTimeout(total=300)) as resp:
                if resp.status in (429, 500, 502, 503, 504):
                    raise RuntimeError(f"HTTP {resp.status}")
                resp.raise_for_status()
                data = await resp.json()
                content = data["choices"][0]["message"].get("content")
                if not (content or "").strip():
                    # 空回复（reasoning 吃满 token / 瞬时抽风）→ 当失败重试，
                    # 否则会静默丢成"解析失败不写文件"
                    raise RuntimeError("empty content")
                return content
        except Exception as e:
            if attempt == retries - 1:
                return {"error": f"{type(e).__name__}: {e}"}
            log.warning("[%s] 第%d次失败(%s)，%.1fs后重试",
                        task_id, attempt + 1, e, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)
    return {"error": "unreachable"}


# ---------------------------------------------------------------- 解析
def _iter_balanced_objects(s, max_len=500_000):
    """扫出所有花括号配平的子串（跳过字符串内的括号）。"""
    if not isinstance(s, str) or len(s) > max_len:
        return
    for start, ch in enumerate(s):
        if ch != "{":
            continue
        depth, instr, esc = 0, False, False
        for i in range(start, len(s)):
            c = s[i]
            if instr:
                if esc:
                    esc = False
                elif c == "\\":
                    esc = True
                elif c == '"':
                    instr = False
                continue
            if c == '"':
                instr = True
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    yield s[start:i + 1]
                    break


def _json_candidates(raw):
    """候选 JSON 文本：整串 / ```围栏 / 花括号配平片段。"""
    s = raw.strip()
    yield s
    for m in re.finditer(r"```(?:json)?\s*(.*?)```", s, re.S):
        yield m.group(1).strip()
    for cand in _iter_balanced_objects(s):
        if cand != s:
            yield cand


def _load_memories_obj(raw):
    if not isinstance(raw, str):
        return None
    for cand in _json_candidates(raw):
        try:
            obj = json.loads(cand)
        except ValueError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("memories"), list):
            return obj
    return None


def parse_memories(raw):
    """合法 JSON 且含 memories 列表 → 列表（可为空）；否则 None（=fail）。"""
    obj = _load_memories_obj(raw)
    if obj is None:
        return None
    out = []
    for it in obj["memories"]:
        if not isinstance(it, dict):
            continue
        c = it.get("content")
        if c is None:
            continue
        c = str(c).strip()
        if not c:
            continue
        out.append({"key": norm_key(it.get("key")),
                    "content": c,
                    "confidence": _coerce_conf(it.get("confidence"))})
    return out


def salvage_memories(raw):
    """截断 JSON 打捞：抽出所有完整对象里的 content（返回 [] 表示没救）。"""
    if not isinstance(raw, str) or '"content"' not in raw:
        return []
    out, seen = [], set()
    for cand in _iter_balanced_objects(raw):
        if '"content"' not in cand:
            continue
        try:
            obj = json.loads(cand)
        except ValueError:
            continue
        if not isinstance(obj, dict) or isinstance(obj.get("memories"), list):
            continue
        content = str(obj.get("content") or "").strip()
        if not content or content in seen:
            continue
        seen.add(content)
        out.append({"key": norm_key(obj.get("key")), "content": content,
                    "confidence": _coerce_conf(obj.get("confidence"))})
    if not out:   # 最后手段：截断在对象中间，正则抓完整 content
        for m in re.finditer(r'"content"\s*:\s*"((?:[^"\\]|\\.)*)"', raw):
            try:
                content = json.loads('"' + m.group(1) + '"').strip()
            except ValueError:
                continue
            if content and content not in seen:
                seen.add(content)
                out.append({"key": "general", "content": content,
                            "confidence": 0.8})
    return out


def decide_memories(raw):
    """返回 (mems, status)；status: ok | empty | fail。
    fail 时不写任何文件（raw 不是 dict 错误、也不是能解析出 memories 的 JSON）。"""
    mems = parse_memories(raw)
    if mems is None:
        salv = salvage_memories(raw)
        if salv:
            log.info("完整 JSON 解析失败，打捞回 %d 条", len(salv))
            return salv, "ok"
        return None, "fail"
    if not mems:
        return [], "empty"
    return mems, "ok"


# ---------------------------------------------------------------- 写盘
def _facts_of(mems, prefix, scope, source, base_ts):
    facts = []
    for i, m in enumerate(mems):
        ts = base_ts + i * 1e-6          # 同文件内递增；不同文件 base 不同
        facts.append({"id": f"{prefix}_{i + 1}",
                      "key": norm_key(m.get("key")),
                      "content": str(m.get("content", "")).strip(),
                      "scope": scope,
                      "source": source,
                      "ts": ts, "updated_at": ts,
                      "confidence": _coerce_conf(m.get("confidence"))})
    return facts


def _write_json(path, doc):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def write_user_mem(path, wxid, display, aliases, mems, sources, base_ts):
    facts = _facts_of(mems, f"u_{_sha8(wxid)}", "user",
                      ",".join(sorted(set(sources)))[:200], base_ts)
    doc = {"user": wxid, "display": display,
           "aliases": sorted({_clean(a) for a in (aliases or []) if _clean(a)}),
           "updated_at": base_ts, "facts": facts}
    _write_json(path, doc)


def write_session_mem(path, talker, name, mems, base_ts):
    facts = _facts_of(mems, f"s_{_sha8(talker)}", "session", talker, base_ts)
    doc = {"session": talker, "name": name,
           "updated_at": base_ts, "facts": facts}
    _write_json(path, doc)


def _out_path(out, kind, key_):
    sub = "sessions" if kind == "group" else "users"
    return os.path.join(out, sub, f"{key_}.json")


def _append_manifest(out_dir, record):
    """manifest 追加每次 run（不覆盖历史）。"""
    path = os.path.join(out_dir, "build_manifest.json")
    data = {"runs": []}
    try:
        with open(path, encoding="utf-8") as f:
            old = json.load(f)
        if isinstance(old, dict) and isinstance(old.get("runs"), list):
            data = old
        elif isinstance(old, dict):
            data["runs"] = [old]
    except (OSError, ValueError):
        pass
    data["runs"].append(record)
    data["latest"] = record
    os.makedirs(out_dir, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


# ---------------------------------------------------------------- Runner
class Runner:
    """一个 run 的上下文：组装 prompt、调 LLM、解析、写盘（单任务异常隔离）。"""

    def __init__(self, db, users, members, names, out,
                 key="", http=None, concurrency=1, now=None):
        self.db = db
        self.users = users or {}
        self.members = members or {}
        self.names = names or {}
        self.out = out
        self.api_key = key
        self.http = http
        self.sem = asyncio.Semaphore(max(1, int(concurrency)))
        self.results = {"ok": 0, "empty": 0, "fail": []}
        self.now = time.time() if now is None else now
        self.t0 = time.time()

    def build_prompt(self, kind, key_, disp):
        """返回 (user_prompt, 总字符数, 材料字符数)。"""
        if kind == "group":
            roster = build_roster(key_, self.users, self.members)
            prefix = group_prompt_prefix(key_, disp, roster)
            budget = max(200, CHAR_CAP - len(SYSTEM_PROMPT) - len(prefix))
            mat = build_group_material(self.db, key_, self.users, self.members,
                                       self.names, cap=budget)
        else:
            u = self.users.get(key_) or {}
            gnicks = sorted({g for (t, w), g in self.members.items()
                             if w == key_ and g})
            prefix = user_prompt_prefix(key_, disp, u, gnicks)
            budget = max(200, CHAR_CAP - len(SYSTEM_PROMPT) - len(prefix))
            mat = build_user_material(self.db, key_, self.users, self.members,
                                      self.names, cap=budget)
        up, total = assemble_prompt(SYSTEM_PROMPT, prefix, mat, CHAR_CAP)
        return up, total, len(mat)

    def _sources(self, wxid):
        return {r[0] for r in self.db.execute(
            "SELECT DISTINCT talker FROM messages WHERE sender_wxid=?",
            (wxid,))}

    async def one(self, kind, key_, disp, idx):
        try:
            up, total, mat_len = self.build_prompt(kind, key_, disp)
            log.info("[%s:%s] 材料 %d 字符 / prompt 合计 %d 字符 (cap %d)",
                     kind, key_, mat_len, total, CHAR_CAP)
            raw = await call_llm(self.http, self.sem, self.api_key,
                                 SYSTEM_PROMPT, up, f"{kind}:{key_}")
            mems, status = decide_memories(raw)
            if status == "fail":
                self.results["fail"].append((kind, key_, str(raw)[:200]))
                log.warning("[%s:%s] 解析失败，不写文件", kind, key_)
                return
            if status == "empty" or not mems:
                self.results["empty"] += 1
                log.info("[%s:%s] 空记忆，不写文件", kind, key_)
                return
            base_ts = self.now - idx * 0.001     # 不同文件不同 ts
            path = _out_path(self.out, kind, key_)
            if kind == "group":
                write_session_mem(path, key_, disp, mems, base_ts)
            else:
                u = self.users.get(key_) or {}
                aliases = [x for x in (u.get("nickname"), u.get("remark"),
                                       u.get("alias")) if x]
                gnicks = [g for (t, w), g in self.members.items()
                          if w == key_ and g]
                write_user_mem(path, key_, disp, aliases + gnicks, mems,
                               self._sources(key_), base_ts)
            self.results["ok"] += 1
            log.info("[%s:%s] %d 条记忆 (%.0fs)",
                     kind, key_, len(mems), time.time() - self.t0)
        except Exception as e:   # 单任务失败不拖垮全局
            self.results["fail"].append(
                (kind, key_, f"{type(e).__name__}: {e}"))
            log.exception("[%s:%s] 任务异常，已隔离", kind, key_)

    async def run_tasks(self, tasks):
        out = await asyncio.gather(
            *(self.one(k, w, d, i) for i, (k, w, d) in enumerate(tasks)),
            return_exceptions=True)
        for (k, w, _d), res in zip(tasks, out):
            if isinstance(res, BaseException):
                self.results["fail"].append(
                    (k, w, f"gather:{type(res).__name__}: {res}"))
                log.error("[%s:%s] gather 捕获异常: %r", k, w, res)
        return self.results


# ---------------------------------------------------------------- 主流程
def _load_key():
    key = os.environ.get("DEEPSEEK_API_KEY", "")
    if key:
        return key
    envf = os.path.expanduser("~/.dsh/.env")
    try:
        with open(envf, encoding="utf-8") as f:
            for ln in f:
                if ln.startswith("DEEPSEEK_API_KEY="):
                    return ln.strip().split("=", 1)[1]
    except OSError:
        pass
    return ""


def _collect_tasks(db, users, args):
    names = {}
    for r in db.execute("SELECT talker, name FROM chatrooms"):
        if _clean(r["name"]):
            names[r["talker"]] = _clean(r["name"])
    for r in db.execute("SELECT talker, name FROM sessions"):
        if _clean(r["name"]):
            names[r["talker"]] = _clean(r["name"])
    groups, users_tasks = [], []
    if not args.users_only:
        for r in db.execute(
                "SELECT s.talker, s.name, count(m.id) c FROM sessions s"
                " LEFT JOIN messages m ON m.talker=s.talker"
                " WHERE s.kind='chatroom' GROUP BY s.talker"):
            if r["c"] > 0:
                groups.append(("group", r["talker"],
                               _clean(r["name"]) or names.get(r["talker"])
                               or r["talker"]))
    if not args.groups_only:
        for (wx,) in db.execute(
                "SELECT DISTINCT sender_wxid FROM messages"
                " WHERE sender_wxid!=''"):
            if not _is_human_id(wx, users):    # 排除 @chatroom/gh_*/系统号
                continue
            u = users.get(wx) or {}
            disp = _clean(u.get("remark")) or _clean(u.get("nickname")) or wx
            users_tasks.append(("user", wx, disp))
    return names, groups + users_tasks


def _select(tasks, all_tasks, args):
    picked = list(tasks)
    only = [s.strip() for s in (args.only or "").split(",") if s.strip()]
    if only:
        picked = [t for t in picked if t[1] in only]
    if args.max_groups > 0:
        kept, n = [], 0
        for t in picked:
            if t[0] == "group":
                if n >= args.max_groups:
                    continue
                n += 1
            kept.append(t)
        picked = kept
    pick = [s.strip() for s in (args.pick or "").split(",") if s.strip()]
    if pick:
        by_id = {t[1]: t for t in all_tasks}
        missing = [i for i in pick if i not in by_id]
        if missing:
            log.warning("--pick 未找到: %s", missing)
        picked = [by_id[i] for i in pick if i in by_id]
    if args.resume:
        before = len(picked)
        picked = [t for t in picked
                  if not _is_done(_out_path(args.out, t[0], t[1]))]
        log.info("resume: 跳过已完成 %d，剩 %d", before - len(picked),
                 len(picked))
    if args.limit:
        picked = picked[:args.limit]
    return picked


async def run(args):
    import aiohttp
    key = _load_key()
    if not key:
        sys.exit("找不到 DEEPSEEK_API_KEY（env 或 ~/.dsh/.env）")

    db = sqlite3.connect(f"file:{args.agentdb}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    users = {r["wxid"]: dict(r) for r in db.execute(
        "SELECT wxid, nickname, remark, alias, utype, is_self FROM users")}
    members = {(r["talker"], r["wxid"]): r["group_nick"]
               for r in db.execute(
                   "SELECT talker, wxid, group_nick FROM chatroom_members")}

    names, all_tasks = _collect_tasks(db, users, args)
    tasks = _select(all_tasks, all_tasks, args)
    log.info("任务数: %d（并发上限 %d，cap %d）",
             len(tasks), args.concurrency, CHAR_CAP)
    if not tasks:
        log.info("没有任务，退出")
        return

    if args.dry_run:
        r = Runner(db, users, members, names, args.out, concurrency=1)
        for kind, key_, disp in tasks:
            up, total, mat_len = r.build_prompt(kind, key_, disp)
            print(f"\n{'=' * 20} {kind} {key_} ({disp}) {'=' * 20}")
            print(f"[材料 {mat_len} 字符 | system {len(SYSTEM_PROMPT)} + "
                  f"user {len(up)} = {total} 字符 | cap {CHAR_CAP}]")
            print(up[:2500])
        return

    os.makedirs(os.path.join(args.out, "users"), exist_ok=True)
    os.makedirs(os.path.join(args.out, "sessions"), exist_ok=True)
    runner = Runner(db, users, members, names, args.out, key=key,
                    concurrency=args.concurrency)
    t0 = time.time()
    async with aiohttp.ClientSession() as session:
        runner.http = session
        await runner.run_tasks(tasks)

    results = runner.results
    log.info("完成: 成功 %d, 空记忆 %d, 失败 %d, 总耗时 %.0fs",
             results["ok"], results["empty"], len(results["fail"]),
             time.time() - t0)
    if results["fail"]:
        log.info("失败清单: %s", [(k, w) for k, w, _ in results["fail"]])
    _append_manifest(args.out, {
        "ts": runner.now, "finished_at": time.time(), "model": MODEL,
        "char_cap": CHAR_CAP, "out": os.path.abspath(args.out),
        "concurrency": args.concurrency,
        "tasks": [{"kind": k, "id": w, "display": d}
                  for k, w, d in tasks],
        "results": {"ok": results["ok"], "empty": results["empty"],
                    "fail": [list(x) for x in results["fail"]]},
    })


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--agentdb", default="workspace/agentdb/agent.db")
    ap.add_argument("--out", default="workspace/memory")
    ap.add_argument("--concurrency", type=int, default=2000)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--only", default="", help="逗号分隔的 wxid/talker 白名单")
    ap.add_argument("--pick", default="",
                    help="逗号分隔的精确任务 id（群 talker 或 wxid），按给定顺序")
    ap.add_argument("--max-groups", type=int, default=0,
                    help="最多取几个群任务（0=不限）")
    ap.add_argument("--groups-only", action="store_true")
    ap.add_argument("--users-only", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--resume", action="store_true",
                    help="跳过输出文件已存在且 facts 非空且 JSON 合法的任务")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(message)s")
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
