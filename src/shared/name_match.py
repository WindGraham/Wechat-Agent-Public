# -*- coding: utf-8 -*-
"""name_match.py — 会话名/昵称匹配（OCR 容错）。

从 action/wechat_tools 下沉到 shared：perception(scanner) 与 action 都用，
消除 perception → action 的反向依赖。

判定层级：
1. 归一化（去空白、去括号成员数）后相等或互为包含
2. 省略号分段按序匹配（聊天页标题栏长名字被微信省略成 '前段...后段'）
3. OCR 易混字符 fold（0/O→o，小写化）后再判相等/包含
"""

import re


def _norm(s):
    """名字匹配归一化：NFKC（全角→半角，OCR 偶发把"？"读成"?"）+
    去空白和括号成员数。"""
    import unicodedata
    if not s:
        return ""
    s = unicodedata.normalize("NFKC", str(s))
    s = "".join(s.split())
    for sep in ("(", "（"):
        if sep in s:
            s = s.split(sep)[0]
    return s


def _fold(s):
    """OCR 易混字符折叠（实测："Doo" 被识别成 "Do0"）：0/O->o，小写化。"""
    return s.lower().replace("0", "o")


def _elide_match(elided, full):
    """聊天页标题栏长名字会被微信省略成 '前段..后段'：分段按序匹配全文。
    OCR 可能把省略号读成单个 '.'（2026-08-04 实测 '怨憎会爱别离要.风要雨得雨'），
    因此单个点也按省略处理。"""
    parts = [p for p in re.split(r"\.+|…", elided) if p]
    if len(parts) < 2:
        return False
    pos = 0
    for p in parts:
        i = full.find(p, pos)
        if i < 0:
            return False
        pos = i + len(p)
    return True


def _name_match(a, b):
    a, b = _norm(a), _norm(b)
    if not a or not b:
        return False
    if a == b or a in b or b in a:
        return True
    if "." in a or "." in b or "…" in a or "…" in b:
        return _elide_match(a, b) or _elide_match(b, a)
    fa, fb = _fold(a), _fold(b)          # OCR 混淆容错
    return fa == fb or fa in fb or fb in fa

def _subseq_gap_le1(short, long_):
    """short 是 long_ 的子序列，且 long_ 至多比 short 多 1 个字符。

    = 只允许"掉一个字 / 多一个字"（OCR 丢字、重复字），**不允许同长度换字**
    （换字意味着很可能是另一个群名，不能算匹配）。
    """
    if len(long_) - len(short) > 1:
        return False
    i = 0
    for ch in long_:
        if i < len(short) and ch == short[i]:
            i += 1
    return i == len(short)


def _name_match_loose(a, b):
    """更宽容的名字匹配（仅容忍 OCR 掉字/多字，不 tolera 换字）。

    真机实测（2026-09-09）：群标题栏 OCR 把"交流一下(2026秋)(191)"读成
    "交流下(2026秋)(191)"（掉了一个"一"），严格匹配失败 → 明明已经进了
    会话却判"未能进入会话"，白跑 4 次验证再回首页重搜。

    在严格匹配（相等/互为子串，已覆盖"Q 交流一下"这类噪声前缀）基础上，
    只追加一条：**一方比另一方少/多一个字**（子序列 + 长度差 ≤1）。
    刻意**不**接受同长度换字（"交流二下" vs "交流一下"、"示例群J" vs "特高深"）——
    那更像另一个群名，误判会导致把消息发到错群；这类情况宁可判失败重试。
    2 字以内的名字不容错（太容易撞）。
    """
    if _name_match(a, b):
        return True
    na, nb = _fold(_norm(a)), _fold(_norm(b))
    if not na or not nb or min(len(na), len(nb)) < 3:
        return False
    short, long_ = (na, nb) if len(na) <= len(nb) else (nb, na)
    if _subseq_gap_le1(short, long_):
        return True
    # 针对群标题栏 OCR 常见形近字混淆（如"群"常被 OCR 误识为"君"、"髃"等；"课"被误识为"锞"等）
    # 当名字长度 >= 3 且只有一个字符不同时，若不同字符为已知 OCR 形近字混淆，则判定匹配
    if len(na) == len(nb) and len(na) >= 3:
        diffs = [(ca, cb) for ca, cb in zip(na, nb) if ca != cb]
        if len(diffs) == 1:
            ca, cb = diffs[0]
            _CONFUSED_PAIRS = {
                ("群", "君"), ("君", "群"),
                ("课", "锞"), ("锞", "课"),
                ("班", "斑"), ("斑", "班"),
                ("馆", "绾"), ("绾", "馆"),
            }
            if (ca, cb) in _CONFUSED_PAIRS:
                return True
    return False
