# -*- coding: utf-8 -*-
"""prompt/builder.py — ContextBuilder：把事件+历史+人设拼成 LLM messages。

输入格式契约见 docs/DECISION_LAYER.md §二。新消息编号 m1..mN 供输出 ref。
prompt 块拼接清单见 docs/PROXY_PROMPT_SPEC.md（system S1-S3 / user U1-U11）。

**两套历史渲染（P2，2026-09-09）**：
- dbchain 行（AgentDBReader.AgentMessage：有 kind/talker/img_idx）→
  `interaction.dbchain.prompt_fmt.format_history`，逐行
  `[@我] #{seq} {HH:MM} {显示名} <wxid> : {内容}`，并附 [附件] 段（U10）；
- 旧行（shared.types.Message）→ 本模块的 legacy 渲染（`{sender}: {content}`），
  行为与改造前逐字节一致（ocrcv 链路不动）。
检测按**行对象形态**而非 reader 类型：dbchain 行有 kind 且 talker 且 img_idx。
"""

import logging
import re
import time

from .library import PromptLibrary
from .persona import PersonaRenderer
from ...shared.local_ids import owner_wxid as _owner_wxid

log = logging.getLogger("decision.prompt.builder")

_WEEKDAYS = "一二三四五六日"

# dbchain 行（AgentDBReader.AgentMessage）的形态标记字段
_DBCHAIN_MARKERS = ("kind", "talker", "img_idx")

# 旧链路历史块的图例（逐字节保持，勿改）
_LEGACY_LEGEND = "，[我]=你自己，[@我]=@你的消息"
# dbchain 历史块的图例（prompt_fmt 的逐行格式）
_DBCHAIN_LEGEND = ("，#序号 时间 发送者<wxid> : 内容，[@我]=@你的消息，"
                   "↩回复#N=引用第 N 条，[已回]=你已经回复过这条")
# dbchain 专用提示行（只在新消息块里出现，且仅当窗口内有 [已回] 行）
_DBCHAIN_REPLIED_HINT = ("注意：下面标了 [已回] 的消息你已经回复过了，"
                         "不要重复回答（【已回过】里列出的编号同样是回过的）。")

def is_dbchain_rows(rows) -> bool:
    """行集是否来自 AgentDBReader（有 kind/talker/img_idx 三个字段）。"""
    for m in rows or []:
        return all(hasattr(m, f) for f in _DBCHAIN_MARKERS)
    return False


def _fmt_import():
    """惰性取 dbchain 格式化器（prompt_fmt 无重依赖，import 失败即降级 None）。

    决策层不 import 交互层实现，但 prompt_fmt 是**格式契约的唯一事实源**
    （docs/AGENTDB_DESIGN.md 块一 §4）：重复实现必然漂移，故按需惰性引用。
    """
    try:
        from ...interaction.dbchain import prompt_fmt
        return prompt_fmt
    except Exception:  # noqa: BLE001
        log.warning("prompt_fmt 不可用：dbchain 历史段降级为 legacy 渲染")
        return None


def est_tokens(text: str) -> int:
    """粗估 token 数（CJK 1 字≈1 token，ASCII ≈3.5 字符/token）。

    只用于预算裁剪（P10），不追求精确——偏差 20% 以内足够。
    """
    s = text or ""
    cjk = 0
    for ch in s:
        o = ord(ch)
        if (0x4E00 <= o <= 0x9FFF or 0x3000 <= o <= 0x303F
                or 0xFF00 <= o <= 0xFFEF or 0x3400 <= o <= 0x4DBF):
            cjk += 1
    other = len(s) - cjk
    return int(cjk + other / 3.5) + 1


# 记忆提取清单：告诉 LLM 具体该关注什么类型的信息
_EXTRACTION_CHECKLIST = (
    "  - 【偏好与忌讳】用户明确说的喜欢/不喜欢、习惯（如\"我不吃辣\"\"别发表情包\"）\n"
    "  - 【身份与背景】职业、学校、所在地、正在做的事（如考研、找工作、学车）\n"
    "  - 【人际关系】谁是谁的谁（如\"他是我哥\"\"我俩是室友\"），谁和谁关系好/不好\n"
    "  - 【承诺与约定】答应过的事、约定的时间（如\"下周给你答复\"\"周末去爬山\"）\n"
    "  - 【群内文化】本群特有的梗、约定、氛围（如\"本群爱复读\"\"大家叫 X 为 Y\"）\n"
    "  - 【技能与能力】谁会什么、在做什么项目、擅长什么\n"
    "  - 【近期关注】某人最近在追的事、在讨论的话题、在纠结的问题\n"
    "  - 【外号与别称】同一个人在不同场合被叫不同的名字 → 用 alias 登记"
)


class ContextBuilder:
    """组装决策 prompt。所有输入都是纯数据（契约类型），不依赖交互层实现。"""

    def __init__(self, library: PromptLibrary = None,
                 personas: PersonaRenderer = None, owner: str = "",
                 clock=time.time, system_extra_fn=None,
                 cache_friendly: bool = False):
        self._lib = library or PromptLibrary()
        self._personas = personas or PersonaRenderer()
        self._owner = owner
        self._clock = clock
        # 能力附加 system 块的**外部权威来源**（main.py 注入：交互层真的
        # 接上了 image_view 才返回该块）。未注入 → 不附加任何块。
        self._system_extra_fn = system_extra_fn
        # DeepSeek 硬盘缓存友好布局（2026-09-16，仅 dbchain 打开）：
        # 把"每分钟都在变"的时间从 prompt **开头**挪到**结尾**。缓存按前缀
        # 整段匹配，时间放开头会让每次请求从第一行就失配；放到结尾后，
        # 同一会话相邻两次请求的公共前缀 = 会话信息+记忆+历史，
        # 命中价格是未命中的 1/50（0.02 vs 1 元/百万 tokens）。
        # legacy/ocrcv 保持 False → prompt 逐字节不变。
        self._cache_friendly = cache_friendly

    def _extra_blocks(self) -> tuple:
        """运行期能力附加 system 块（system_extra_fn 为唯一权威来源）。

        未注入 → 空 tuple；注入后调用它，失败吞掉回退空 tuple
        （# noqa: BLE001 —— 附加块失败只丢提示，不得炸决策主流程）。
        """
        if self._system_extra_fn is None:
            return ()
        try:
            return tuple(self._system_extra_fn() or ())
        except Exception:  # noqa: BLE001 — 探测失败不得炸决策
            log.exception("system_extra_fn 失败，按无附加块处理")
            return ()

    # ---------------------------------------------------------------- 渲染辅助
    @staticmethod
    def _render_content(m) -> str:
        """消息内容 → 决策层可见文本（legacy 行；dbchain 行走 prompt_fmt）。

        - link（P5）：extra/title 是 AgentDB 口径时统一走 prompt_fmt.link_content
          （`[链接] {标题} {url}`）；旧 Message 的 content 本身已是
          `[链接] {url}`，无 extra 时原样返回（不得被空 extra 覆盖成 "[链接]"）。
        - quote（P4）：结构化 `extra.ref_name/ref_content` 优先——旧实现按
          `\\n` 切 content，被引用正文含换行时会被 XML/分片吞掉（R1 实测 27%）。
          旧链路（无 extra）保持逐字兼容。
        """
        content = (getattr(m, "content", "") or "").strip()
        ctype = getattr(m, "content_type", "text")
        extra = getattr(m, "extra", None) or {}
        if ctype == "link":
            text = (getattr(m, "text", "") or "").strip()
            pf = _fmt_import() if (extra or text) else None
            if pf is not None:
                return pf.link_content(text, extra)[:300]
            return content.replace("\n", " ")[:300]
        if ctype != "quote" or not content:
            return content.replace("\n", " ")[:300]
        ref_content = (extra.get("ref_content") or "").strip()
        if ref_content:
            ref_name = (extra.get("ref_name") or "").strip()
            who = f"{ref_name}: " if ref_name else ""
            body = (getattr(m, "text", "") or "").strip()
            if not body:
                # legacy 行没有 text 列：正文仍是 content 的第 2..n 段
                parts = content.split("\n")
                body = " ".join(p.strip() for p in parts[1:] if p.strip())
            if not body:
                return f"[引用「{who}{ref_content}」]（本条只有引用，无正文）"
            return f"[引用「{who}{ref_content}」] {body}"
        parts = content.split("\n")
        quoted = parts[0].strip()
        body = " ".join(p.strip() for p in parts[1:] if p.strip())
        if not body:
            return f"[引用「{quoted}」]（本条只有引用，无正文）"
        return f"[引用「{quoted}」] {body}"

    @staticmethod
    def render_history(rows, session_name: str = "", talker: str = "",
                       max_rows: int = 0, mark_at_me: bool = True,
                       replied_seqs=None) -> str:
        """消息历史 → 文本（dbchain 行走 prompt_fmt，legacy 行按旧样式）。

        dbchain（P2）：`[@我] #{seq} {HH:MM} {显示名} <wxid> : {内容}`，
        带 [图#N]/[表情#md5]/[链接] 标题/[↩回复#N]/引用兜底；窗口 max_rows
        与 reader 取数条数一致（0=不截断）。
        legacy：[我]/[@我] 标记 + `{sender}: {content}`，行为逐字节不变。
        """
        if is_dbchain_rows(rows):
            pf = _fmt_import()
            if pf is not None:
                return pf.format_history(
                    rows, session_name or talker, talker or session_name,
                    max_rows=max_rows, mark_at_me=mark_at_me,
                    replied_seqs=replied_seqs)
        lines = []
        for m in rows:
            content = ContextBuilder._render_content(m)
            ctype = getattr(m, "content_type", "text")
            if ctype == "time_divider":
                lines.append(f"—— {content} ——")
                continue
            sender = getattr(m, "sender", "?")
            if getattr(m, "is_mine", False):
                sender = "我"
                content = re.sub(r"^哈哈+", "", content)
            at = "[@我] " if getattr(m, "at_me", False) else ""
            done = "[已回] " if (replied_seqs
                               and getattr(m, "seq", 0) in replied_seqs) else ""
            lines.append(f"{done}{at}{sender}: {content}")
        return "\n".join(lines)

    @staticmethod
    def render_attachments(rows, max_rows: int = 0) -> str:
        """[附件] 段（U10）：只对 dbchain 行生效，legacy 行返回空串。

        max_rows 必须与 render_history 传同一个值（同一次 prompt 的窗口一致，
        否则附件段会多出历史里没打印的 图#N）。
        """
        if not is_dbchain_rows(rows):
            return ""
        pf = _fmt_import()
        if pf is None:
            return ""
        return pf.format_attachments(rows, max_rows=max_rows)

    @staticmethod
    def render_new_messages(new_messages, ref_rows=None,
                            replied_seqs=None) -> str:
        """新消息编号 m1..mN（ref_map 的键）。

        dbchain 行：与历史段同一口径（`[@我] m{i} 显示名 <wxid> : 内容`，
        图号用 `[图#N]`、引用用 `↩回复#seq`），ref_rows 传历史窗口用于
        解析引用目标。legacy 行：`m{i} {sender}: {content}` 逐字节不变。
        """
        if is_dbchain_rows(new_messages):
            pf = _fmt_import()
            if pf is not None:
                pool = list(ref_rows or []) + list(new_messages)
                lines = []
                for i, m in enumerate(new_messages, 1):
                    kind = getattr(m, "kind", "") or ""
                    ref_seq = 0
                    ref_row = None
                    if kind == "quote":
                        ref_row = pf.find_ref_row(pool, m)
                        if ref_row is not None:
                            ref_seq = pf.row_get(ref_row, "seq", 0) or 0
                    content = pf.one_line(pf.format_content(m, ref_seq=ref_seq))
                    at = "[@我] " if pf.is_at_me(m) else ""
                    done = ("[已回] " if (replied_seqs and
                                          (pf.row_get(m, "seq", 0)
                                           in replied_seqs)) else "")
                    lines.append(f"{done}{at}m{i} "
                                 f"{pf.format_sender_label(m)} : {content}")
                    if kind == "quote" and not ref_seq:
                        ex = getattr(m, "extra", None) or {}
                        ref_content = (ex.get("ref_content") or "").strip()
                        if not ref_content and ref_row is not None:
                            ref_content = (pf.row_get(ref_row, "text", "")
                                           or "").strip()
                        if ref_content:
                            ref_name = (ex.get("ref_name") or "").strip()
                            who = f"{ref_name}: " if ref_name else ""
                            lines.append(
                                f"    ↪引用「{who}{pf.one_line(ref_content)[:60]}」")
                return "\n".join(lines)
        lines = []
        for i, m in enumerate(new_messages, 1):
            sender = getattr(m, "sender", "?")
            content = ContextBuilder._render_content(m)
            done = ("[已回] " if (replied_seqs and
                                  getattr(m, "seq", 0) in replied_seqs) else "")
            lines.append(f"{done}m{i} {sender}: {content}")
        return "\n".join(lines)

    @staticmethod
    def render_known_sessions(pairs) -> str:
        """已知会话名单 → 文本行（[(name, is_group)]）。"""
        return "\n".join(f"- {name}（{'群聊' if g else '私聊'}）"
                         for name, g in pairs)

    @staticmethod
    def render_running_tasks(running_tasks) -> str:
        """执行中任务台账 → 实时板块文本行。"""
        if not running_tasks:
            return "无"
        lines = []
        now = time.time()
        for t in running_tasks:
            elapsed = int(now - t.get("started_at", now))
            mins, secs = divmod(elapsed, 60)
            dur = f"{mins}分{secs}秒" if mins else f"{secs}秒"
            lines.append(f"- {t.get('task_id', '?')}：{t.get('desc') or '（无描述）'}"
                         f"（已进行 {dur}）")
        return "\n".join(lines)

    # ---------------------------------------------------------------- 预算（P10）
    @staticmethod
    def _fit_budget(parts: list, budget: int, system: str = "",
                    min_history: int = 20, min_memory: int = 8) -> list:
        """超预算时的分层降级：已知会话 → 历史（丢最旧）→ 记忆（丢尾部）。

        parts: [(name, text)]，name ∈ {session_info, goal, memory,
        known_sessions, history, new_messages, running_tasks, tool_feedback}。
        **绝不裁剪** session_info / goal / new_messages / running_tasks /
        tool_feedback / system（少了这些模型没法正确回话）；宁可超预算。
        """
        def total(ps):
            return est_tokens(system) + sum(est_tokens(t) for _, t in ps)

        before = total(parts)
        if budget <= 0 or before <= budget:
            return parts
        out = list(parts)
        # 1. 已知会话名单（跨会话投递用，非必需）
        out = [(n, t) for n, t in out if n != "known_sessions"]
        # 2. 历史：从最旧开始按 10% 步长丢，保留至少 min_history 行
        for _ in range(40):
            if total(out) <= budget:
                break
            idx = next((i for i, (n, _) in enumerate(out) if n == "history"),
                       None)
            if idx is None:
                break
            lines = out[idx][1].split("\n")
            if len(lines) <= min_history:
                break
            keep = max(min_history, int(len(lines) * 0.9))
            dropped = len(lines) - keep
            out[idx] = ("history",
                        f"（更早的 {dropped} 行历史因长度预算已省略）\n"
                        + "\n".join(lines[-keep:]))
        # 3. 记忆块：从尾部丢行（尾部=人物记忆，L0 人格在头部）
        for _ in range(40):
            if total(out) <= budget:
                break
            idx = next((i for i, (n, _) in enumerate(out) if n == "memory"),
                       None)
            if idx is None:
                break
            lines = out[idx][1].split("\n")
            if len(lines) <= min_memory:
                break
            keep = max(min_memory, int(len(lines) * 0.9))
            out[idx] = ("memory",
                        "\n".join(lines[:keep])
                        + "\n（记忆因长度预算截断）")
        after = total(out)
        if after < before:
            log.warning("prompt 超预算：估算 %d token > %d，分层裁剪后 %d",
                        before, budget, after)
        return out

    # ---------------------------------------------------------------- 主构建
    def build(self, session: str, is_group: bool, trigger: str,
              history, new_messages, tool_feedback: str = "",
              running_tasks=None, memory_block: str = "",
              known_sessions=None, goal: str = "",
              talker: str = "", token_budget: int = 0,
              replied_seqs=None, session_policy: str = "") -> list:
        """返回 [{"role": "system", ...}, {"role": "user", ...}]。

        running_tasks: 该会话执行中的后台任务台账记录列表（实时板块，
        防重复委派 + 让 LLM 知道"已经派人去办了"）。
        memory_block: 自动注入的记忆块文本（proxy 用 MemoryInjector 拼好
        传入；空串则不注入）。对应【记忆】块（L0全局+L2会话+L1在场人）。
        known_sessions: [(name, is_group)] 已知会话名单（跨会话投递时
        提供准确会话名；空/None 则不注入）。
        goal: 本会话目标/任务提示（网关按会话配置，构建 prompt 时注入
        【本群目标】块，让模型按目标工作；空串则不注入）。
        talker: dbchain 会话主键（U1【会话信息】里显示，同名会话/同名人物
        靠它区分；legacy 链路传空串，输出逐字节不变）。
        token_budget: >0 时启用 P10 分层裁剪（0=不限，legacy 调用不受影响）。
        """
        persona_text = self._personas.render(session)
        system_parts = self._lib.system_blocks(
            persona=persona_text, extra=self._extra_blocks(),
            owner_wxid=_owner_wxid())
        system = "\n\n".join(p for p in system_parts if p)

        lt = time.localtime(self._clock())
        weekday = _WEEKDAYS[lt.tm_wday]
        kind = "群聊" if is_group else "私聊"

        talker_line = f" talker={talker}" if talker else ""
        clock_text = time.strftime("%Y-%m-%d %H:%M", lt)
        if self._cache_friendly:
            # 时间不进 prompt 头部（缓存友好），改用结尾的【当前时间】块
            info = self._lib.user_block(
                "session_info_cache", session=session, kind=kind,
                talker_line=talker_line)
        else:
            info = self._lib.user_block(
                "session_info", session=session, kind=kind,
                time=clock_text, weekday=f"周{weekday}", trigger=trigger,
                talker_line=talker_line)
        if talker_line and talker_line not in info:
            # 兜底：session_info.md 没带 {talker_line} 占位符（旧模板）时补一行
            info += f"\n【会话 ID】talker={talker}"

        parts = [("session_info", info)]
        # 本群目标：紧随会话信息（模型先看到任务再读背景）
        if goal:
            parts.append(("goal", self._lib.user_block("goal", goal=goal)))
        # 会话策略（V3 动态层）：mention_only/no_reply 显式写在 prompt 里，
        # 模型自己知道"这个群该不该开口"，不再只靠代码层硬拦
        if session_policy:
            parts.append(("session_policy",
                          f"【会话策略】{session_policy}"))
        # 记忆块在历史之前注入（LLM 先看到记忆背景，再看历史与新消息）
        if memory_block:
            parts.append(("memory", memory_block))
        # 已知会话名单：跨会话投递（<reply session="X">）时提供准确名称
        if known_sessions and not self._cache_friendly:
            parts.append(("known_sessions", self._lib.user_block(
                "known_sessions",
                lines=self.render_known_sessions(known_sessions))))
        if history:
            dbchain = is_dbchain_rows(history)
            if self._cache_friendly:
                # 冻结日志（缓存关键）：表头**不能带条数**——`（最近 200 条）`
                # 里的 n 每轮都变，会让日志块从第一行就失配；同时行内不再事后
                # 补 [已回]（那等于回改历史）。改由尾部【已回过】索引承载。
                parts.append(("history", self._lib.user_block(
                    "history_frozen",
                    legend=_DBCHAIN_LEGEND if dbchain else _LEGACY_LEGEND,
                    history=self.render_history(
                        history, session_name=session,
                        talker=talker or session, max_rows=len(history),
                        replied_seqs=None))))

            else:
                parts.append(("history", self._lib.user_block(
                    "history", n=len(history),
                    legend=_DBCHAIN_LEGEND if dbchain else _LEGACY_LEGEND,
                    history=self.render_history(
                        history, session_name=session,
                        talker=talker or session,
                        max_rows=len(history), replied_seqs=replied_seqs))))
        if new_messages:
            body = self.render_new_messages(
                new_messages, ref_rows=history, replied_seqs=replied_seqs)
            # [已回] 提示行只加在 dbchain 行上（legacy 行渲染逐字节不变）
            if replied_seqs and (is_dbchain_rows(new_messages)
                                 or is_dbchain_rows(history)):
                body = (_DBCHAIN_REPLIED_HINT + "\n" + body)
            parts.append(("new_messages", self._lib.user_block(
                "new_messages", new_messages=body)))
        parts.append(("running_tasks", self._lib.user_block(
            "running_tasks",
            lines=self.render_running_tasks(running_tasks))))
        if tool_feedback:
            parts.append(("tool_feedback",
                          f"【工具返回】\n{tool_feedback.strip()}"))
        if self._cache_friendly:
            # 已知会话名单：按"最近活跃"排序（别的群一来消息就重排），
            # 留在头部会把整段日志的缓存前缀顶掉 → 挪到日志之后
            if known_sessions:
                parts.append(("known_sessions", self._lib.user_block(
                    "known_sessions",
                    lines=self.render_known_sessions(known_sessions))))
            # 触发原因同样每轮可能变（"新消息" ↔ "有人@我"）→ 尾部
            parts.append(("trigger", self._lib.user_block(
                "trigger", trigger=trigger)))
            # 已回过索引（原先是行内 [已回] 标记；行内标记=回改历史=破坏缓存）
            if replied_seqs:
                seqs = " ".join(f"#{s}" for s in sorted(set(replied_seqs))[-40:])
                parts.append(("replied_index", self._lib.user_block(
                    "replied_index", seqs=seqs)))
            # 唯一"每请求都变"的块放最末尾：前面全是可缓存前缀
            parts.append(("current_time", self._lib.user_block(
                "current_time", time=clock_text, weekday=f"周{weekday}")))

        parts = self._fit_budget(parts, token_budget, system=system)

        # ---- 消息结构（2026-09-16 DeepSeek 缓存优化）----
        # 原来是"一条超长 user 消息"。DeepSeek 硬盘缓存按前缀整段匹配，而
        # 每轮重拼的那条消息里【会话信息】每轮都在变（时间、触发原因…），
        # 于是整条 user 都吃不到缓存（真机实测只有 system 块命中 ~50%）。
        # 现在把 parts 拆成**结构固定的两条 user 消息**：
        #   user#1 = 稳定头（会话信息 / 本群目标 / 记忆 / 已知会话名单）
        #   user#2 = 会长的日志尾（历史 / 新消息 / 运行中任务 / 工具返回 / 时间）
        # 消息条数与角色序列每轮完全一致，只有最后一条的内容变长 →
        # system + user#1 + user#2 的稳定前缀可被缓存单元完整匹配。
        # legacy 链路（cache_friendly=False）保持"一条 user"逐字节不变。
        # 稳定头：只有这几块进 user#1。known_sessions 虽在 parts 里排前面，
        # 但它按"最近活跃"排序、会随别的群活动重排 → 必须留在尾部易变区。
        head_names = ("session_info", "session_info_cache", "goal",
                      "session_policy", "memory")
        if self._cache_friendly:
            head = "\n\n".join(p for n, p in parts if p and n in head_names)
            tail = "\n\n".join(p for n, p in parts if p and n not in head_names)
            msgs = [{"role": "system", "content": system}]
            if head:
                msgs.append({"role": "user", "content": head})
            if tail:
                msgs.append({"role": "user", "content": tail})
            return msgs
        return [
            {"role": "system", "content": system},
            {"role": "user", "content": "\n\n".join(
                p for _, p in parts if p)},
        ]

    def build_warmup(self, session: str, history_batch) -> list:
        """冷启动记忆预热的专用 prompt。

        与正常决策的区别：强制"只输出 memory 操作，不回复"——
        系统只需从历史提取记忆，不需要 agent 回复用户。
        history_batch: 消息列表（Message 或含 sender/content 的对象）。
        """
        # 渲染批次历史为文本行
        lines = []
        for m in history_batch:
            sender = getattr(m, "sender", "?")
            content = (getattr(m, "content", "") or "").replace("\n", " ")[:300]
            if getattr(m, "is_mine", False):
                sender = "我"
            lines.append(f"{sender}: {content}")
        batch_text = "\n".join(lines)

        system = (
            "# 记忆提取任务\n\n"
            "你是微信人格 agent 的后台记忆整理模块。系统会把一批历史聊天记录"
            "交给你，你要从中提取**值得长期记住**的信息，输出 memory 工具块。\n\n"
            "## 硬性要求\n"
            "1. **只输出 <tool name=\"memory\" .../> 块**，绝对不要输出 "
            "<reply>/<task>/<silent/>——这是后台整理，不需要回复任何人\n"
            "2. **严格格式模板**（每个块必须完整, 缺一不可）：\n"
            "   - 记一条个人记忆（op=add, scope=user）**必须带 user 属性**：\n"
            "     <tool name=\"memory\" op=\"add\" scope=\"user\" user=\"人名\" content=\"关于这个人的具体信息\"/>\n"
            "   - 记一条群聊记忆（op=add, scope=session）**必须带 session 属性**：\n"
            "     <tool name=\"memory\" op=\"add\" scope=\"session\" content=\"本群的具体信息\"/>\n"
            "   - 记一条全局记忆（op=add, scope=global）：\n"
            "     <tool name=\"memory\" op=\"add\" scope=\"global\" content=\"通用信息\"/>\n"
            "   - 登记别名（op=alias）：\n"
            "     <tool name=\"memory\" op=\"alias\" user=\"主称呼\" alias=\"别的称呼\"/>\n"
            "3. **属性规则（违反会被丢弃）**：\n"
            "   - 内容一律放 **content 属性**（不要用 value，不要放标签体里）\n"
            "   - scope=user 时 **user 必填**；scope=session 时 **session 必填**；"
            "scope 缺省按当前会话记\n"
            "   - user/session 属性值是**对话里出现的准确称呼**，不要自己造\n"
            "4. 提取准则（scope 与粒度）：\n"
            "   - **某个人**的偏好/经历/身份 → op=add scope=user（content 里描述这个人）\n"
            "   - 群聊的约定/氛围/固定梗 → op=add scope=session\n"
            "   - 跨会话通用的事实/重要背景 → op=add scope=global\n"
            "   - 同一个人多个称呼 → op=alias（user=主称呼, alias=别的称呼）\n"
            "5. **宁可多记，不遗漏**：记错了可以 update/delete，漏了就没了。"
            "每次提取至少输出 3-5 条记忆（除非对话真的毫无信息量）。\n"
            "6. 一次可输出多个 memory 块，按顺序执行\n\n"
            "## 具体该关注什么（逐类检查，每类都扫一遍）\n\n"
            + _EXTRACTION_CHECKLIST
        )
        user = (
            f"【目标会话】{session}\n"
            f"【这批聊天记录（{len(history_batch)} 条）】\n{batch_text}"
        )
        return [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]

    def build_task_receipt(self, session: str, is_group: bool,
                           receipt: dict, history, talker: str = "") -> list:
        """任务完成回调的 prompt：触发原因+新消息替换为【任务回执】。"""
        persona_text = self._personas.render(session)
        system_parts = self._lib.system_blocks(
            persona=persona_text, extra=self._extra_blocks(),
            owner_wxid=_owner_wxid())
        system = "\n\n".join(p for p in system_parts if p)

        lt = time.localtime(self._clock())
        kind = "群聊" if is_group else "私聊"
        talker_line = f" talker={talker}" if talker else ""
        info = self._lib.user_block(
            "session_info", session=session, kind=kind,
            time=time.strftime("%Y-%m-%d %H:%M", lt),
            weekday=f"周{_WEEKDAYS[lt.tm_wday]}",
            trigger="任务完成回调", talker_line=talker_line)
        if talker_line and talker_line not in info:
            info += f"\n【会话 ID】talker={talker}"
        user_parts = [
            info,
            self._lib.user_block(
                "task_receipt",
                task_id=receipt.get("task_id", "?"),
                session=session,
                ref=receipt.get("ref", "?"),
                ref_brief=receipt.get("ref_brief", ""),
                desc=receipt.get("desc", ""),
                result=receipt.get("result", ""),
                deliverables=receipt.get("deliverables", "（无）")),
        ]
        if history:
            dbchain = is_dbchain_rows(history)
            user_parts.append(self._lib.user_block(
                "history", n=len(history),
                legend=_DBCHAIN_LEGEND if dbchain else _LEGACY_LEGEND,
                history=self.render_history(
                    history, session_name=session, talker=talker or session,
                    max_rows=len(history))))
        return [
            {"role": "system", "content": system},
            {"role": "user", "content": "\n\n".join(
                p for p in user_parts if p)},
        ]

    # ---------------------------------------------------------------- special
    def build_special(self, prompt_name: str, context: dict) -> list:
        """组装特殊 prompt 的 messages。"""
        spec = self._lib.load_special(prompt_name)
        if spec is None:
            return []

        system = spec["system"]
        for k, v in (context or {}).items():
            system = system.replace("{" + k + "}", str(v))

        user_lines = []
        for k, v in (context or {}).items():
            if k in ("time", "prompt_name"):
                continue
            if isinstance(v, list) and v:
                user_lines.append(f"## {k}")
                for item in v[:50]:
                    if isinstance(item, dict):
                        user_lines.append(
                            f"- [{item.get('source', '?')}] "
                            f"{item.get('content', str(item))}")
                    else:
                        user_lines.append(f"- {item}")
            elif isinstance(v, str) and v.strip():
                user_lines.append(f"## {k}\n{v}")
        user = "\n".join(user_lines) if user_lines else "(无额外上下文)"

        return [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
