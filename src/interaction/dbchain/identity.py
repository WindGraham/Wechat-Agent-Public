# -*- coding: utf-8 -*-
"""identity.py — 用户/群身份解析（移植 parse_names.py，已实测）。

三层名字系统（沿用旧 roster 语义，docs/DESIGN_DB_CHAIN.md §3.3）：
  1. 群昵称  -> chatroom.roomdata (protobuf: field1 子消息{field1=wxid, field2=群昵称})
  2. 备注    -> rcontact.conRemark
  3. 昵称    -> rcontact.nickname
  4. 微信号  -> rcontact.alias
  5. 兜底    -> wxid

⚠️ 坑：chatroom.displayname 只是截断预览（末尾字面量 "..."），不是完整对齐列表，
   不要用它解析群昵称（老教程在 8.0.76 上不成立）。

rcontact.type 语义：1=自己, 3=陌生人, 4=好友, 0=公众号, 33=系统。
"""
import logging
import re
import sqlite3

from ...shared.local_ids import self_wxids

log = logging.getLogger("interaction.dbchain.identity")

# 本机账号（同一自然人的两个微信账号，均视为"自己人"）：
# - 库主（rcontact.type=1）
# - 主人本人：同一人另一账号，在库中以陌生人身份出现
# 真实 wxid 不进仓库，取值见 shared.local_ids（workspace/runtime/identity.json）。
# 实盘证据：docs/DESIGN_DB_CHAIN.md §3.3 与 §十（77k 消息库实测）
SELF_WXIDS = self_wxids()


# ---------------------------------------------------------------- protobuf 字段解析
# 保留 parse_names.py 的自定义解析器（不依赖 protobuf 库，实测可解 roomdata）。
def _pv(b, i):
    """protobuf varint 解码：返回 (值, 新下标)。"""
    r = 0
    s = 0
    while True:
        x = b[i]
        i += 1
        r |= (x & 0x7F) << s
        if not (x & 0x80):
            break
        s += 7
    return r, i


def _fields(b):
    """protobuf 字段迭代：返回 [(field_no, 值)], 值 bytes 或 varint int。

    支持 wire type 0(varint)/1(64bit)/2(length-delimited)/5(32bit)；
    未知类型直接 break（与 parse_names 原实现一致，实测足够）。
    """
    i = 0
    out = []
    while i < len(b):
        key, i = _pv(b, i)
        fn, wt = key >> 3, key & 7
        if wt == 2:
            ln, i = _pv(b, i)
            out.append((fn, b[i:i + ln]))
            i += ln
        elif wt == 0:
            v, i = _pv(b, i)
            out.append((fn, v))
        elif wt == 5:
            out.append((fn, b[i:i + 4]))
            i += 4
        elif wt == 1:
            out.append((fn, b[i:i + 8]))
            i += 8
        else:
            break
    return out


def parse_roomdata(rd):
    """解析 chatroom.roomdata -> {成员wxid: 群昵称}。

    roomdata 结构：field1 为成员子消息，子消息内 field1=wxid、field2=群昵称、
    field3=标志、field4=邀请人（docs/DESIGN_DB_CHAIN.md §3.3）。
    """
    d = {}
    for fn, val in _fields(rd or b""):
        if fn != 1 or not isinstance(val, bytes):
            continue
        sub = {}
        for f2, v2 in _fields(val):
            if isinstance(v2, bytes):
                try:
                    sub[f2] = v2.decode("utf-8")
                except Exception:  # noqa: BLE001 — 非 utf-8 字段跳过
                    pass
            else:
                sub[f2] = v2
        if 1 in sub:
            d[sub[1]] = sub.get(2, "")
    return d


# ---------------------------------------------------------------- 档案
class IdentityBook:
    """wxid 全量档案 + 群成员/群名索引。从明文镜像一次性加载。"""

    def __init__(self):
        self._profiles = {}      # wxid -> {remark, nickname, alias, type}
        self._room_members = {}  # chatroom -> {成员wxid: 群昵称}
        self._room_names = {}    # chatroom -> 群名

    # ---------------------------------------------------------- 加载
    def load(self, db_path):
        """从明文镜像加载全部联系人+群成员。"""
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            for u, cr, nk, al, tp, vf in conn.execute(
                    "SELECT username,conRemark,nickname,alias,type,"
                    "       verifyFlag FROM rcontact"):
                self._profiles[u] = {
                    "remark": cr or "",
                    "nickname": nk or "",
                    "alias": al or "",
                    "type": tp if tp is not None else -1,
                    "verifyFlag": vf if vf is not None else 0,
                }
            for g, rd, dn in conn.execute(
                    "SELECT chatroomname,roomdata,displayname FROM chatroom"):
                self._room_members[g] = parse_roomdata(rd)
                self._room_names[g] = dn or ""
        finally:
            conn.close()
        log.info("identity 加载: %d 联系人, %d 群", len(self._profiles),
                 len(self._room_members))
        return self

    # ---------------------------------------------------------- 查询
    def profile(self, wxid):
        """返回 wxid 档案 dict；未知 wxid 返回全空档案。"""
        return self._profiles.get(wxid, {"remark": "", "nickname": "",
                                         "alias": "", "type": -1,
                                         "verifyFlag": 0})

    def is_official_account(self, wxid):
        """公众号/服务号：rcontact.type==0 或 verifyFlag 带公众号位(0x8)。

        旧口径只认 type==0，但真机有老号注册的公众号 type==3 +
        verifyFlag=1053（&8≠0）漏判成 private，被推必回规则抓去回复
        订阅号推送（2026-10-20 潇湘晨报事故）。
        """
        p = self._profiles.get(wxid)
        if not p:
            return False
        return p.get("type") == 0 or bool(p.get("verifyFlag", 0) & 8)

    def display_name(self, wxid, chatroom=None):
        """优先级：群昵称(给定 chatroom 时) > 备注 > 昵称 > 微信号 > wxid。"""
        if chatroom:
            gn = self._room_members.get(chatroom, {}).get(wxid)
            if gn:
                return gn
        p = self.profile(wxid)
        return p["remark"] or p["nickname"] or p["alias"] or wxid

    def is_self(self, wxid):
        """库主（rcontact.type=1）或硬编码自己人表。"""
        return wxid in SELF_WXIDS or self._profiles.get(wxid, {}).get("type") == 1

    def user_type(self, wxid):
        """rcontact.type：1=自己 3=陌生人 4=好友 0=公众号 33=系统；-1=未知。"""
        return self.profile(wxid)["type"]

    def chatroom_members(self, chatroom):
        """群成员 {wxid: 群昵称}（无群昵称的成员值为 ''）。"""
        return dict(self._room_members.get(chatroom, {}))

    def chatroom_name(self, chatroom):
        """群名。以 rcontact.nickname（@chatroom 行）为准——
        chatroom.displayname 是成员列表截断预览（"付林轩、Jiany、z..."），
        不是群名（parse_names 已警示的坑，2026-09-08 真机复核再次踩中）。"""
        p = self._profiles.get(chatroom, {})
        return p.get("nickname") or p.get("remark") or \
            self._room_names.get(chatroom, "")

    def all_chatrooms(self):
        return sorted(self._room_members.keys())


# ---------------------------------------------------------------- 群前缀拆分
# R5 审查 P1：旧实现无条件按首个 ":" 拆，把正文/系统消息拆错（实测 77,242 行
# 镜像库：40 条误拆，含 14 条置顶提示 content='"<_wc_custom_link_ href=...'
# 被拆出 sender='"<_wc_custom_link_ href=\'weixin'、以及 isSend=1 的表情冒号
# 格式 'wxid:ts:flag:md5::0' 被拆成 sender/body）。新规则见 split_sender_ex。
_SENDER_WXID_RE = re.compile(r"^wxid_[0-9a-z]+$")   # 标准 wxid
_SENDER_DIGIT_RE = re.compile(r"^\d{6,}$")          # 未加好友成员的纯数字 id
_SENDER_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.@-]{3,39}$")  # 微信号/别名形态
_SENDER_MAX_LEN = 40                                # 前缀长度上界（沿用旧值）


def _looks_like_sender(cand: str, talker: str = "") -> bool:
    """候选前缀是否像发送者标识。

    R5 给的形态（wxid_* / 纯数字 / 含 @ 且短）之外，真库实测还有微信号
    （alias）形态的前缀：msgId 21205 等 26 条群消息 content 前缀为
    'rijiushengqing735452:\\n'，该串在 rcontact.username 中存在。只认 R5
    三种形态会把这 26 条真实发送者判成未知；而放宽到"无空白/引号/尖括号/
    等号的 token"可覆盖全部 69,240 条真前缀（rcontact 校验 100%），同时仍
    拒绝 14 条置顶提示的 '"<_wc_custom_link_ href=\'weixin'。
    """
    if not cand or len(cand) >= _SENDER_MAX_LEN:
        return False
    if cand == talker:
        # 前缀就是群 id（sysmsg 的 'xxx@chatroom:\n' 形式，实测 138 条），
        # 不是发送者
        return False
    if _SENDER_WXID_RE.match(cand) or _SENDER_DIGIT_RE.match(cand):
        return True
    return bool(_SENDER_TOKEN_RE.match(cand))


def split_sender_ex(content, talker, is_send=None):
    """群消息 'wxid_xxx:\\n正文' -> (发送者, 正文, sender_unknown)。

    仅当全部条件满足才拆（R5 审查 P1 修正）：
      (a) isSend != 1 —— 自己发出的消息 content 无发送者前缀（群聊里
          isSend=1 的 content 可能是表情冒号格式或纯正文，旧实现会误拆）；
      (b) 冒号前片段匹配发送者形态（wxid_* / 纯数字 / 含 @ 且短 / 微信号
          token，且不等于群 id）—— 挡住 '"<_wc_custom_link_ href=\\'weixin'
          这类正文；
      (c) 冒号后紧跟 "\\n" 或冒号前长度 <40 —— 由 _SENDER_MAX_LEN 上界兜住，
          保留此项以显式表达"短前缀 + 无换行"也接受。

    不满足时不拆：sender 留空（群消息发送者未知，绝不退化成群 id），
    sender_unknown=True。注意 isSend=1 也走"留空 + sender_unknown"分支
    （条件 a 不满足），此时发送者由下游按 is_send==1 归库主，标记含义是
    "content 里没有可校验的发送者前缀"。私聊/非群会话不受影响，仍返回
    (talker, content, False)。
    """
    if not (talker and talker.endswith("@chatroom")):
        # 私聊：content 本无前缀，talker 即对方（发送者已知）
        return talker, content, False
    if not content:
        return "", content, True
    if is_send == 1:
        return "", content, True
    i = content.find(":")
    if not (0 < i < _SENDER_MAX_LEN):
        return "", content, True
    cand = content[:i]
    if not _looks_like_sender(cand, talker):
        return "", content, True
    rest = content[i + 1:]
    if not (rest.startswith("\n") or len(cand) < _SENDER_MAX_LEN):
        return "", content, True
    return cand, rest.lstrip(), False


def split_sender(content, talker, is_send=None):
    """群消息 content 形如 'wxid_xxx:\\n正文' -> (发送者, 正文)。

    向后兼容的二元组接口（locate.py / 既有测试按二元组解包）；
    需要 sender_unknown 标记时用 split_sender_ex()。
    """
    sender, body, _ = split_sender_ex(content, talker, is_send)
    return sender, body
