# -*- coding: utf-8 -*-
"""decision/memory/injector.py — 记忆自动拼接（决策前注入）。

两条路径（按 talker 是否存在分流，见 docs/PROXY_PROMPT_SPEC.md U3）：

**dbchain 路径（talker 非空，P1）**——按主键直取，不做全库扫描：
  【你是谁】       L0 全局记忆（`workspace/memory/global.json`，全量）
  【本群记忆】     `sessions/<talker>.json` 全量 facts
  【在场人物记忆】 窗口里每个 sender_wxid → `users/<wxid>.json`，每人 ≤15 条
  【在场人名单】   显示名 + wxid（同名人物靠 wxid 区分）

**legacy 路径（ocrcv，talker 为空）**——行为与改造前逐字节一致：
  【你是谁】/【当前所在群】/【你的世界】三块，按 `list_scope("all")` 全库扫描。

注入哲学：
  - 相关上下文（当前群+在场人）→ 全量注入，不丢失细节
  - 世界认知（其他群/人）→ 轻量概览，知道存在即可
  - 需要深挖时 → agent 主动调 memory 工具搜索

渲染成【记忆】块，带来源标注。
"""

import logging
from collections import OrderedDict

log = logging.getLogger("decision.memory.injector")

# 注入上限（防御性）
MAX_PER_USER = 15           # 每用户最多注入多少条（按 updated_at 倒序取最新）
MAX_PER_SCOPE = 500         # 全局/会话记忆上限（防御性；0 = 不截断）
SUMMARY_LEN = 40            # 世界概览中每条摘要截断长度
MAX_PRESENT = 12            # dbchain：最多注入多少位在场人的记忆（按最近发言排序）


# ---------------------------------------------------------------- 会话隔离
# 2026-09-09 用户要求：不同会话之间不要串历史——不能把 A 的私信内容或别的群
# 的事说给当前会话的人。做法：注入时按 fact.source 判定来源，**只标注 + 过滤**，
# 不动存储（记忆仍是全量留存，需要深挖时 agent 自己用 memory 工具搜）。
_GROUP_SUFFIX = "@chatroom"


def _src_list(source: str) -> list:
    """fact.source → 来源列表（store 合并条目时会把多个来源用逗号拼起来）。"""
    return [x.strip() for x in (source or "").split(",") if x.strip()]


def _is_private_src(src: str) -> bool:
    """来源是不是"私聊"。

    只认两种：旧路径写的字面量 `私聊`，以及私聊 talker（`wxid_*`）。
    `seed_global_memory` 这类系统来源既不是私聊也不是群（走"来源不明"分支）。
    """
    if not src:
        return False
    return src == "私聊" or src.startswith("wxid_")


def _senders_of(history, new_messages) -> set:
    """从历史窗口 + 新消息提取会话中出现的人（非"我"的 sender）。"""
    seen = OrderedDict()
    for rows in (history or [], new_messages or []):
        for m in rows:
            sender = getattr(m, "sender", "")
            if not sender or sender in ("我", "self", "system"):
                continue
            seen.setdefault(sender, True)
    return set(seen.keys())


def _present_people(history, new_messages, wxid_of=None) -> "OrderedDict":
    """dbchain：窗口里在场的人 → OrderedDict{key: {"display","wxid","seq"}}。

    key 优先用 wxid（同名不同人必须分开）；拿不到 wxid 时退化为显示名。
    排序按"最后一次发言"的 seq 倒序（最近说话的人记忆最相关）。
    """
    people = OrderedDict()
    rows = list(history or []) + list(new_messages or [])
    for i, m in enumerate(rows):
        if getattr(m, "is_mine", False):
            continue
        kind = getattr(m, "kind", "") or ""
        if kind == "system":
            continue
        wxid = (getattr(m, "sender_wxid", "") or "").strip()
        display = (getattr(m, "sender", "") or "").strip()
        if not wxid and display and wxid_of is not None:
            try:
                wxid = (wxid_of(display) or "").strip()
            except Exception:  # noqa: BLE001
                wxid = ""
        if not wxid and not display:
            continue
        key = wxid or display
        rec = people.get(key)
        if rec is None:
            people[key] = {"display": display or wxid, "wxid": wxid,
                           "order": i}
        else:
            rec["order"] = i
            if not rec["display"] and display:
                rec["display"] = display
    # 最近发言的人排前面
    return OrderedDict(sorted(people.items(),
                              key=lambda kv: -kv[1]["order"]))


class MemoryInjector:
    """把 MemoryStore 的记忆拼成 prompt 块文本。"""

    def __init__(self, store):
        self._store = store

    # ---------------------------------------------------------------- 入口
    def build_memory_block(self, session: str, is_group: bool,
                           history, new_messages, talker: str = "",
                           wxid_of=None, strict: bool = True) -> str:
        """拼【记忆】块文本。

        session: 当前会话名（显示名）
        talker: dbchain 会话主键（非空 → 走按主键直取的 dbchain 路径）
        wxid_of: 显示名 → wxid 的兜底解析器（dbchain 路径用；可空）
        strict: True（默认，runtime `memory_isolation_strict`）= **只注入来源
                就是本会话**的记忆——A 会话里知道的信息绝不进 B 会话；
                False = 跨会话记忆照注入但**带来源标签**（`[来自私聊]`/
                `[来自其它群]`），由 system 的会话隔离规则约束"不主动说"。
        """
        if talker:
            return self._build_dbchain(session, talker, history, new_messages,
                                       wxid_of=wxid_of, is_group=is_group,
                                       strict=strict)
        return self._build_legacy(session, is_group, history, new_messages)

    # ------------------------------------------------------- 来源标签/过滤
    def _fact_tag(self, fact: dict, session: str, talker: str, is_group: bool,
                  strict: bool, keep_global: bool = False):
        """返回 (是否注入, 标签文本)。

        可见性统一走 `MemoryStore.fact_visible`（严格模式=只认来源就是本会话
        的条目；私聊会话里可见"私聊"类来源）；标签只在宽松模式下产生，
        提示模型"这不是这里的事"。
        """
        visible = self._store.fact_visible(
            fact, (talker, session), strict, is_private=not is_group)
        if not visible:
            return False, ""
        srcs = _src_list(fact.get("source", ""))
        same = bool(srcs) and all(x in (talker, session) for x in srcs)
        if same or not srcs:
            return True, ""
        if strict:
            # 严格模式下能进来的只有本会话/私聊自身来源，正常不带标签
            return True, ""
        priv = [x for x in srcs if _is_private_src(x) or x.startswith("私聊:")]
        groups = [x for x in srcs if x.endswith(_GROUP_SUFFIX)]
        if keep_global:
            if priv and not groups:
                return True, "[来自私聊] "
            if any(x != talker for x in groups):
                return True, "[来自其它群] "
            return True, ""
        if is_group:
            if not groups:
                # 群里绝不注入"只来自私聊"的人记忆——这是硬隐私线，宽松模式也不放
                return False, ""
            return True, "[来自其它群] "
        if any(x != talker for x in groups):
            return True, "[来自其它群] "
        if priv:
            return True, "[来自私聊] "
        return True, ""

    def _render(self, facts, session, talker, is_group, strict,
                keep_global=False) -> list:
        out = []
        dropped = 0
        for f in facts:
            keep, tag = self._fact_tag(f, session, talker, is_group, strict,
                                       keep_global=keep_global)
            if not keep:
                dropped += 1
                continue
            out.append(f"- {tag}{f.get('content', '')}")
        if dropped:
            # 可观测性：被会话隔离挡掉的条数（严格模式下多来源综合条目最常见）
            log.debug("会话隔离：%s 过滤掉 %d/%d 条非本会话记忆",
                      session or talker, dropped, len(facts))
        return out

    # ---------------------------------------------------------------- dbchain
    def _facts(self, scope: str, user: str = "", session: str = "",
               limit: int = 0) -> list:
        """按 scope 取 facts（limit=0 不截断；异常降级空列表）。"""
        try:
            return self._store.list_scope(scope, user=user, session=session,
                                          limit=limit)
        except Exception:  # noqa: BLE001
            log.exception("记忆读取失败 scope=%s user=%s session=%s",
                          scope, user, session)
            return []

    def _build_dbchain(self, session: str, talker: str, history,
                       new_messages, wxid_of=None, is_group: bool = True,
                       strict: bool = True) -> str:
        parts = []

        # 1. 【你是谁】— L0 全局/人格记忆，全量（不过滤，来源是别处时标注）
        globals_ = self._facts("global")
        if globals_:
            lines = self._render(globals_, session, talker, is_group, strict,
                                 keep_global=True)
            if lines:
                parts.append("【你是谁】\n" + "\n".join(lines))

        # 2. 【本群记忆】— sessions/<talker>.json 全量（本来就是本会话的）
        group_facts = self._facts("session", session=talker)
        if group_facts:
            lines = self._render(group_facts, session, talker, is_group, strict)
            if lines:
                parts.append(f"【本群记忆】（{session} / {talker}）\n"
                             + "\n".join(lines))

        # 3. 【在场人物记忆】— 每人 users/<wxid>.json ≤15 条
        people = _present_people(history, new_messages, wxid_of=wxid_of)
        if people:
            blocks = []
            for key, rec in list(people.items())[:MAX_PRESENT]:
                facts = self._facts("user", user=rec["wxid"] or key,
                                    limit=MAX_PER_USER)
                if not facts:
                    continue
                facts = sorted(facts, key=lambda f: -f.get("updated_at", 0))
                body = self._render(facts, session, talker, is_group, strict)
                if not body:
                    continue        # 过滤后没剩下任何可注入的条目
                head = f"### {rec['display']}"
                if rec["wxid"]:
                    head += f" <{rec['wxid']}>"
                blocks.append(head + "\n" + "\n".join(body))
            if blocks:
                parts.append("【在场人物记忆】\n" + "\n".join(blocks))
            # 4. 在场人名单（显示名 + wxid；同名人物靠 wxid 区分）
            roster = []
            for key, rec in list(people.items())[:MAX_PRESENT * 2]:
                roster.append(f"- {rec['display']}"
                              + (f" <{rec['wxid']}>" if rec["wxid"] else ""))
            if roster:
                parts.append("【在场人名单】\n" + "\n".join(roster))

        if not parts:
            return ""
        return "\n\n".join(parts)

    # ---------------------------------------------------------------- legacy
    def _build_legacy(self, session: str, is_group: bool, history,
                      new_messages) -> str:
        parts = []

        all_facts = self._store.list_scope("all") \
            if hasattr(self._store, "list_scope") else []

        # ---- 按 scope 分组
        globals_ = [f for f in all_facts if f.get("scope") == "global"]
        session_facts = [f for f in all_facts if f.get("scope") == "session"]
        user_facts = [f for f in all_facts if f.get("scope") == "user"]

        # 按用户分组
        by_user = {}
        for f in user_facts:
            uname = f.get("_file", "unknown")
            by_user.setdefault(uname, []).append(f)

        # 当前窗口内在场的人
        present = _senders_of(history, new_messages)

        # ============================================================
        # 1. 【你是谁】— 全局记忆，全量（agent 核心身份）
        # ============================================================
        if globals_:
            lines = [f"- {f.get('content', '')}" for f in globals_[:MAX_PER_SCOPE]]
            parts.append("【你是谁】\n" + "\n".join(lines))

        # ============================================================
        # 2. 【当前所在群】— 本群记忆 + 在场人的完整记忆
        # ============================================================
        current_lines = []

        # 2a. 本群会话记忆
        cur_session = [f for f in session_facts
                       if f.get("_file") == session]
        for f in cur_session:
            current_lines.append(f"- [本群] {f.get('content', '')}")

        # 2b. 在场人的完整记忆（支持别名反查）
        for display in sorted(present):
            resolved = self._store.resolve_user(display) \
                if hasattr(self._store, "resolve_user") else (None, None)
            canonical, _path = resolved
            user_key = canonical or display
            facts = by_user.get(user_key, [])
            if not facts:
                continue
            # 按 updated_at 倒序取最新 MAX_PER_USER 条
            facts = sorted(facts, key=lambda f: -f.get("updated_at", 0))
            facts = facts[:MAX_PER_USER]
            label = display if display == user_key else f"{display}(即{user_key})"
            for f in facts[:MAX_PER_USER]:
                src = f.get("source", "")
                current_lines.append(
                    f"- [{label}" + (f" 来自{src}" if src else "") + "] "
                    + f.get('content', ''))
        if current_lines:
            parts.append("【当前所在群】\n" + "\n".join(current_lines))

        # ============================================================
        # 3. 【你的世界】— 所有群/人的轻量概览
        #    其他群：群名 + 最新一条记忆摘要
        #    不在场的人：只列名字
        # ============================================================
        world_lines = []

        # 3a. 其他群的概览
        by_session = {}
        for f in session_facts:
            sname = f.get("_file", "?")
            by_session.setdefault(sname, []).append(f)

        if len(by_session) > 1 or (len(by_session) == 1
                                    and session not in by_session):
            world_lines.append("你参与的群：")
            for sname in sorted(by_session, key=lambda s:
                                (s != session, s)):
                marker = "★" if sname == session else " "
                facts = by_session[sname]
                # 取最近一条作为摘要
                latest = max(facts, key=lambda f: f.get("updated_at", 0))
                summary = latest.get("content", "")
                if len(summary) > SUMMARY_LEN:
                    summary = summary[:SUMMARY_LEN] + "…"
                n = len(facts)
                extra = f" ({n}条记忆)" if n > 1 else ""
                world_lines.append(f"  {marker} {sname} — {summary}{extra}")

        # 3b. 不在场的人（只列名字）
        known_users = set(by_user.keys())
        others = known_users - present
        # 也处理别名：如果 display 通过别名反查找到了用户，display 也算"在场"
        # 这里简单处理：不在场的人中排除已注入的
        if others:
            names = sorted(others)
            world_lines.append(f"你认识但不在场的人：{', '.join(names)}")

        if world_lines:
            parts.append("【你的世界】\n" + "\n".join(world_lines))

        if not parts:
            return ""
        return "\n\n".join(parts)
