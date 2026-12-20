# -*- coding: utf-8 -*-
"""proxy/decider.py — Decider：单会话决策循环（生成 → 解析 → 路由）。

从 Proxy 抽出的"决策执行"职责：
  - decide_session：一个会话的一次决策（信号量 + 会话锁 + 水位）
  - llm_loop：LLM 生成 → 解析 → 路由，tool 块回灌续生成
  - warm_memory：冷启动记忆预热
  - start_task / handle_task_done：任务委派与回执再决策
  - handle_search_done：搜索结果回灌再决策

依赖全部构造注入（reader/submit_bundle/builder/policy/media/ledger/
providers/memory_svc/tools/cli + 并发原语 + 水位 + 事件推送 + journal）。
"""

import json
import logging
import os
import threading
import time

from ...shared.types import TaskBrief
from ...shared.xml_blocks import extract_blocks, parse_attrs
from ..policy import Policy

log = logging.getLogger("decision.proxy.decider")

MAX_TOOL_CALLS = 3            # 工具调用每轮上限(协议保留)
MAX_REPLY_BLOCKS = 3          # 一轮最多 3 个 <reply>（防刷屏）
MAX_TASK_BLOCKS = 1           # 一轮最多 1 个 <task>


def _text_of(content) -> str:
    """把 OpenAI 消息 content 抽成纯文本（仅用于 prompt 日志/journal）。

    多模态消息的 content 是 list（[{"type":"text","text":...},
    {"type":"image_url",...}, ...]）：只拼接 text 部分，非文本块用
    [image] 占位，避免把 base64 图糊进日志。str/None 原样返回。
    **只影响日志**，绝不改变真正发给模型的消息。
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(item.get("text") or "")
            else:
                parts.append("[image]")
        return "\n".join(parts)
    return str(content)


# 工具层简报 preamble：向 CLI 核心说明处境与输出格式
TASK_BRIEF_PREAMBLE = """\
你是微信人格 agent「陈曦」的后台执行核心。她在微信里陪用户聊天，
自己没有操作电脑的能力；凡是需要动手的事（找图、下载、做文件、
查资料、跑程序、处理数据），她都委派给你独立完成后回传结果。

你运行在她的电脑上，可以用终端做几乎任何事：联网搜索/下载、
运行脚本、处理图片与文件、读写代码、调用本机已有工具。

工作约定：
- 当前目录就是你的专属工作目录，交付物一律保存到 ./files/ 子目录
- 图片/文件务必下载落盘，不要只给网络链接（她打不开链接）
- 拿不准的结果宁可说不确定，不许编造

最终回复格式（硬性要求，程序会解析你的最后一条消息）：
1. 一句话总结：成了什么 / 没成什么
2. 每个交付物单独一行：DELIVERABLE: <本机绝对路径>
3. 需要她转达给用户的话（一两句口语，她会说微信里）
做不到就直说做不到并说明卡在哪，不许假装成功。"""


class Decider:
    """决策循环。所有协作对象经构造注入，不依赖 Proxy 实例。"""

    def __init__(self, reader, submit_bundle, builder, policy, media, ledger,
                 providers, memory_svc, tools, cli, search_feedback, clock,
                 rt, sem, session_lock_fn, push_event, journal_fn, clip_fn,
                 watermarks_path):
        self._reader = reader
        self._submit_bundle = submit_bundle
        self._builder = builder
        self._policy = policy
        self._media = media
        self._ledger = ledger
        self._providers = providers
        self._memory_svc = memory_svc
        self._tools = tools
        self._cli = cli
        self._search_feedback = search_feedback
        self._clock = clock
        self._rt = rt
        self._sem = sem
        self._session_lock = session_lock_fn
        self._push_event = push_event
        self._journal = journal_fn
        self._clip = clip_fn
        self._watermarks_path = watermarks_path
        self._watermarks = self._load_watermarks()
        # 历史窗口锚点 {session: seq}：缓存友好窗口用（见 _history_window）
        self._hist_anchor = {}

    # ================================================================== 水位
    def _load_watermarks(self) -> dict:
        try:
            with open(self._watermarks_path, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, json.JSONDecodeError):
            return {}

    def _save_watermarks(self):
        os.makedirs(os.path.dirname(self._watermarks_path), exist_ok=True)
        tmp = self._watermarks_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._watermarks, f)
        os.replace(tmp, self._watermarks_path)

    # ================================================================== 记忆预热
    def warm_memory(self, session: str, history_batch: list):
        """冷启动记忆预热：从一批历史提取值得记的记忆（不回复）。"""
        if not history_batch:
            log.warning("[%s] memory warm: 空批次，跳过", session)
            return
        with self._sem, self._session_lock(session):
            t0 = time.monotonic()
            self._journal("memory_warm_start", session=session,
                          batch=len(history_batch))
            try:
                messages = self._builder.build_warmup(session, history_batch)
                provider = self._providers.provider_for(session)
                if hasattr(provider, "chat_full"):
                    out, thinking = provider.chat_full(messages)
                else:
                    out, thinking = provider.chat(messages), ""
            except Exception as e:  # noqa: BLE001
                log.warning("[%s] memory warm LLM 调用失败: %s: %s",
                            session, type(e).__name__, e)
                return
            self._journal("llm_output", session=session, round="warm",
                          output=self._clip(out),
                          thinking=self._clip(thinking) if thinking else "")
            executed = 0
            for b in extract_blocks(out):
                if b.valid and b.tag == "tool" \
                        and parse_attrs(b.attrs).get("name") == "memory":
                    # auto=True：冷启动预热是"后台自动提取"，同样不许写 global
                    # （build_warmup 的 prompt 里本来就列了 scope=global 的例子，
                    #  不拦的话预热一次就能把某个群的事变成全站记忆）
                    result = self._tools.exec(b, session, auto=True)
                    if not result.startswith("未知"):
                        executed += 1
                    log.info("[%s] memory warm: %s", session, result)
            self._journal("memory_warm_end", session=session,
                          batch=len(history_batch), executed=executed,
                          elapsed_ms=int((time.monotonic() - t0) * 1000))
            log.info("[%s] memory warm 完成: %d 条历史, 执行 %d 个 memory 操作",
                     session, len(history_batch), executed)

    def _token_budget(self, talker: str) -> int:
        """prompt token 预算（P10）。

        - runtime 显式设了 `prompt_token_budget` → 用它（0=关闭）；
        - 未设且是 dbchain 会话（talker 非空）→ 默认 30000；
        - 未设且是 ocrcv 会话 → 0（**不裁剪**，旧链路行为逐字节不变）。
        """
        raw = self._rt("prompt_token_budget", None)
        if raw is None:
            return 30000 if talker else 0
        try:
            return max(0, int(raw))
        except (TypeError, ValueError):
            return 30000 if talker else 0

    # ================================================================== 会话键
    def _talker_of(self, session: str) -> str:
        """dbchain：显示名 → talker 主键（reader 无此能力时返回 ""）。

        LogUpdated.session 契约是显示名，而 AgentDB 主键是 talker；prompt 的
        U1【会话信息】要显示 talker，记忆也要按 talker 落盘/取用。legacy
        reader 没有 resolve_talker → 返回空串，走旧路径（行为不变）。
        """
        fn = getattr(self._reader, "resolve_talker", None)
        if not callable(fn):
            return ""
        try:
            return fn(session) or ""
        except Exception:  # noqa: BLE001
            log.exception("resolve_talker 失败（按 legacy 处理）: %s", session)
            return ""

    # ================================================================== 历史窗口
    def _cache_layout(self) -> bool:
        """缓存友好布局是否生效。

        与 `proxy` 构造 ContextBuilder 的条件保持一致（dbchain +
        `prompt_cache_friendly`）。锚定窗口是这套布局的一部分：旧链路
        （ocrcv）不该被它改变窗口取数行为。
        """
        return (self._rt("interaction_mode", "") == "dbchain"
                and bool(self._rt("prompt_cache_friendly", True)))

    def _history_window(self, session: str) -> list:
        """按会话取历史窗口（缓存友好版）。

        DeepSeek 硬盘缓存按前缀整段匹配：原来每次取"最后 N 条"，来一条新消息
        窗口头部就整体挪一格 → prompt 从历史块第一行起全部失配（实测相邻两轮
        公共前缀仅 0.6%）。改成**锚定窗口**：第一次落锚后，之后按
        `get_new_since(anchor-1)` 取"锚点之后的全部"，窗口头部不再移动
        （纯追加），只有超过 N+buffer 才整块前移一次。
        命中价 0.02 vs 未命中 1 元/百万 tokens。
        `history_buffer` = 允许超出 N 的缓冲条数（0 = 关闭，退回旧行为）。

        2026-09-16 审查修复：原实现每次都是 `get_context(n+buf)`（读取端已经
        截到 n+buf 条），`len(rows) > n+buf` 分支永远不成立 → 锚点形同虚设、
        窗口照样一格格滑动。改成按锚点取数，锚点才真正生效。
        """
        n = int(self._rt("history_size", 200))
        buf = int(self._rt("history_buffer", max(0, n // 4)))
        if buf <= 0 or n <= 0 or not self._cache_layout():
            return self._reader.get_context(session, n=n)
        anchor_seq = self._hist_anchor.get(session)
        try:
            if anchor_seq:
                rows = self._reader.get_new_since(session, anchor_seq - 1)
                if not rows:
                    # 锚点之后读不到任何行（镜像重建 / 会话被清空 / 换号）：
                    # 丢锚退回滑动窗口，否则这一轮会拿到空历史、模型看不到上下文
                    log.info("[%s] 历史窗口锚点失效（seq>=%s 读不到行），重置锚点",
                             session, anchor_seq)
                    self._hist_anchor.pop(session, None)
                    anchor_seq = None       # 同一次调用里就地重新落锚
                    rows = self._reader.get_context(session, n=n + buf)
            else:
                rows = self._reader.get_context(session, n=n + buf)
        except Exception:  # noqa: BLE001 — 兜底：取不到就按旧行为
            log.exception("历史窗口读取失败，退回 %d 条", n)
            return self._reader.get_context(session, n=n)
        if not rows:
            return rows
        if len(rows) > n + buf:
            # 超限：整块前移，只保留最新 n 条（下次再等 buf 条才动）
            cut = rows[-n:]
            if len(self._hist_anchor) > 500:
                # 会话数远小于此；纯防御，防长期运行下无限堆积
                self._hist_anchor.clear()
            self._hist_anchor[session] = getattr(cut[0], "seq", 0) or 0
            rows = cut
        elif not anchor_seq and len(rows) >= n:
            # 首次落锚：**直接从最新 n 条起锚**（而不是 n+buf 条的头部），
            # 否则下一次调用会因为"锚点之后有 n+buf+1 条 > 上限"立刻整块前移
            # 一次，白白丢一轮缓存（2026-09-16 实测第一跳 1.5% → 现在起手即稳定）
            rows = rows[-n:]
            self._hist_anchor.setdefault(
                session, getattr(rows[0], "seq", 0) or 0)
        return rows

    # ================================================================== 决策入口

    def _policy_text(self, session: str) -> str:
        """会话策略文本（V3 动态层块）：mention_only/no_reply 显式化。"""
        try:
            cfg = self._providers.session_config(session) or {}
        except Exception:  # noqa: BLE001
            return ""
        if cfg.get("no_reply"):
            return "本群禁言：不回复任何消息（只入库不发言），输出 <silent/>"
        if cfg.get("mention_only"):
            return "本群仅@回复：没被@也没主人说话时，输出 <silent/>"
        if cfg.get("low_initiative"):
            return ("本群少主动接话：默认潜水，只有被@、主人说话、"
                    "或话题确实需要你说两句时才开口；一般闲聊一律 <silent/>")
        return ""

    def _is_mention_only(self, session: str, talker: str = "") -> bool:
        """该会话是否「不 @ 我不回复」（2026-09-09 用户要求：游泳馆群）。

        来源：session_config.json 的 `mention_only`（热改即生效）或 runtime
        `mention_only_sessions` 名单（显示名 / talker 都认）。
        """
        try:
            if self._providers.session_options(session).get("mention_only"):
                return True
        except Exception:  # noqa: BLE001 — 读配置失败按非 mention_only
            log.exception("读取 session_options 失败: %s", session)
        names = self._rt("mention_only_sessions", []) or []
        if not names:
            return False
        keys = {str(n).strip() for n in names if str(n).strip()}
        return session in keys or (bool(talker) and talker in keys)

    def seed_watermarks(self) -> int:
        """启动播种：把每个已知会话的水位线推到**当前最新**。

        为什么：用户要求"之前的消息不管了，只回复启动后收到的新消息"。
        只靠 `reply_max_age_h`（6h）不够——重启首次仍会把最近 6h 的积压当
        新消息触发回复（2026-08-27 218 事故同源）。这里在 loop 启动前把水位
        钉到最新，之后只有真正新到的消息才会触发决策。
        返回播种的会话数（reader 不支持 latest_seq 时返回 0，不报错）。
        """
        latest = getattr(self._reader, "latest_seq", None)
        if not callable(latest):
            log.warning("seed_watermarks: reader 无 latest_seq，跳过播种")
            return 0
        n = 0
        for name, _is_group in self.known_sessions():
            if not name:
                continue
            try:
                seq = int(latest(name) or 0)
            except Exception:  # noqa: BLE001 — 单个会话失败不影响其它
                log.exception("seed_watermarks: latest_seq 失败 %s", name)
                continue
            if seq <= 0:
                continue
            key = self._talker_of(name) or name
            if seq > int(self._watermarks.get(key, 0) or 0):
                self._watermarks[key] = seq
                n += 1
        if n:
            self._save_watermarks()
        log.info("seed_watermarks: 播种 %d 个会话水位（只回启动后的新消息）", n)
        return n

    def decide_session(self, session: str, mention_hint: bool = False,
                       force: bool = False, extra_msgs: list = None):
        """一个会话的一次决策（信号量 + 会话锁）。"""
        with self._sem, self._session_lock(session):
            talker = self._talker_of(session)
            # 运行期状态键统一 talker（wxid）：显示名会变/会撞名，talker 不会。
            # 旧 watermarks.json / replied_mentions.json 是显示名键，迁移脚本
            # scripts/align_records_wxid.py 负责换算。
            wm_key = talker or session
            # 公众号/系统号整轮跳过：它们的"消息"是推送不是对话，私聊必回
            # 规则不该抓它（2026-10-20 潇湘晨报事故：订阅号推送被抓去回复，
            # 还在手机上一顿找会话）。消息照常入库/沉淀记忆，只是不触发模型。
            kind_fn = getattr(self._reader, "session_kind", None)
            if not force and callable(kind_fn):
                try:
                    if kind_fn(session) == "official":
                        log.info("[%s] 公众号会话，整轮跳过（推送不入决策）",
                                 session)
                        self._journal("decision_skip", session=session,
                                      reason="official_account")
                        return
                except Exception:  # noqa: BLE001 — 读不到 kind 不阻塞决策
                    log.exception("读取 session_kind 失败: %s", session)
            is_group = self._reader.last_is_group(session)
            if is_group is None:
                is_group = True

            last_seq = self._watermarks.get(wm_key, 0)
            all_new = self._reader.get_new_since(session, last_seq)
            if all_new:
                self._watermarks[wm_key] = max(m.seq for m in all_new)
                self._save_watermarks()
            # 会话级硬禁言（2026-10-21 用户定）：session_config 标 no_reply 的
            # 会话**任何情况都不回**——被@、主人说话、必回规则全让路。比
            # mention_only 更强（那个被@会放行）。放在水位推进**之后**，
            # 保证禁言群的水位照常前进（否则每轮都重扫历史消息）。消息照
            # 常入库/沉淀记忆。
            try:
                _cfg = self._providers.session_config(session)
                if isinstance(_cfg, dict) and _cfg.get("no_reply"):
                    log.info("[%s] 会话禁言（no_reply），整轮跳过", session)
                    self._journal("decision_skip", session=session,
                                  reason="no_reply")
                    return
            except Exception:  # noqa: BLE001 — 读配置失败不阻塞决策
                log.exception("读取 no_reply 配置失败: %s", session)
            new_msgs = [m for m in all_new
                        if not getattr(m, "is_mine", False)
                        and getattr(m, "content_type", "text")
                        not in ("time_divider", "system")]
            # 超龄消息不作回复触发（2026-08-27 218 事故：重启深采把 8/11
            # 的 231 条积压当新消息，回复了两周前的 @我）。判定用发送时刻
            # ts_hint（时间分割线解析），缺失回退采集时刻；超龄消息仍进
            # 历史/记忆，只是不触发回复。阈值热控 reply_max_age_h（默认 6h）。
            max_age_s = float(self._rt("reply_max_age_h", 6)) * 3600
            now = self._clock()
            fresh = []
            n_stale = 0
            for m in new_msgs:
                mt = getattr(m, "ts_hint", 0) or getattr(m, "ts", 0)
                if mt and now - mt > max_age_s:
                    n_stale += 1
                else:
                    fresh.append(m)
            if n_stale:
                log.info("[%s] %d 条超龄消息（>%.0fh）不作回复触发",
                         session, n_stale, max_age_s / 3600)
            new_msgs = fresh
            if extra_msgs:
                new_msgs = new_msgs + list(extra_msgs)

            unreplied = self._policy.unreplied_mentions(wm_key, new_msgs)
            if not new_msgs and not mention_hint and not unreplied \
                    and not force:
                log.info("[%s] 无新消息，跳过", session)
                return

            # 「不 @ 我不回复」会话（如游泳馆群）：没有 @ 就整轮跳过——消息已经
            # 入库（水位在上面已推进）、历史/记忆照常沉淀，只是不触发模型。
            # force=True（旁注/工具回灌）例外：那是系统主动发起，不是"群里随便
            # 说了句话"。
            # 静默模式（runtime `silent_mode`）：**所有群聊**无 @ 不回复；
            # 私聊不受影响。与 mention_only 同一个闸门——消息照常入库、
            # 历史/记忆照常沉淀，只是不触发模型。
            silent_block = bool(self._rt("silent_mode", False)) and is_group
            if not (mention_hint or unreplied or force) \
                    and (silent_block
                         or self._is_mention_only(session, talker)):
                log.info("[%s] %s，本轮无@ → 跳过回复（%d 条已入库）",
                         session,
                         "静默模式（群聊无@不回）" if silent_block
                         else "仅@回复会话",
                         len(new_msgs))
                self._journal("decision_skip", session=session,
                              reason=("silent_mode" if silent_block
                                      else "mention_only"),
                              new_messages=len(new_msgs))
                return

            if self._rt("prompt_attach_images", True):
                # 图片直发多模态（_llm_loop 里 media_enrich 附带 image_url），
                # 不再做 vision→文字描述写回（2026-08-27 用户定稿）
                pass
            else:
                n_targets = sum(1 for m in new_msgs
                                if self._media.needs_convert(m))
                n_converted = self._media.convert_all(session, new_msgs)
                if n_targets:
                    self._journal("media_convert", session=session,
                                  ok=n_converted, total=n_targets)

            history = self._history_window(session)
            trigger = "有人@我" if (mention_hint or unreplied) else "新消息"
            t0 = time.monotonic()
            self._journal("decision_start", session=session, trigger=trigger,
                          new_messages=len(new_msgs))

            reply_sent = self._llm_loop(session, is_group, trigger, history,
                                        new_msgs, talker=talker)

            if not reply_sent and self._policy.must_reply(
                    session, is_group, new_msgs):
                log.warning("[%s] 必回但未回复，重试一次", session)
                reply_sent = self._llm_loop(
                    session, is_group, trigger + "（必须回复）",
                    history, new_msgs, talker=talker)
                if not reply_sent:
                    self._submit_bundle(
                        session, Policy.fallback_bundle(session))
            if reply_sent:
                for m in unreplied:
                    self._policy.mark_replied(wm_key, m)
            self._journal("decision_end", session=session,
                          replied=bool(reply_sent),
                          elapsed_ms=int((time.monotonic() - t0) * 1000))

            if reply_sent and new_msgs:
                self._memory_svc.schedule_extraction(
                    session, history, new_msgs, talker=talker)

    # ================================================================== LLM 循环
    @staticmethod
    def _supports_image_chat(provider) -> bool:
        """provider 的 chat 是否支持 image_url 直发图片。

        两层判定：① 模型能力标记 supports_images（DeepSeek 全系 False——
        接受 OpenAI content 数组格式但模型拒绝必 400，2026-09-01 实测）；
        ② API 格式：GeminiProvider 走 generateContent（content 数组不支持）
        → False；Kimi 等 OpenAI 兼容 provider（provider.base 模块）→ True。
        """
        if getattr(provider, "supports_images", True) is False:
            return False
        return type(provider).__module__.endswith("provider.base")

    def _llm_loop(self, session, is_group, trigger, history, new_msgs,
                  talker: str = "") -> bool:
        """LLM 调用循环：生成 → 解析 → 路由；tool 块回灌续生成。"""
        tool_feedback = ""
        replied = False
        # 已回复登记键（与 decide_session 同口径：talker 优先）
        wm_key = talker or session
        replied_seqs = self._replied_seqs(wm_key)
        fb = self._search_feedback.pop(session, "")
        if fb:
            tool_feedback = fb
        provider = self._providers.provider_for(session)
        opts = self._providers.session_options(session)
        memory_block = (self._memory_svc.block(
            session, is_group, history, new_msgs, talker=talker,
            strict=bool(self._rt("memory_isolation_strict", True)))
            if opts["include_memory"] else "")
        hist_prompt = history if opts["include_history"] else []
        known_sessions = self.known_sessions()

        # prompt 多媒体增强（2026-08-27 用户定稿）：链接正文追加到 prompt
        # 尾部（带磁盘缓存）；图片以 image_url 直发多模态模型。
        from .media_enrich import enrich, attach_images
        tail_text, image_paths = enrich(hist_prompt, new_msgs, self._rt)
        # U10 [附件] 段（dbchain）：与历史段同一窗口，图#N 编号与 [图#N] 对齐
        attach_block = ""
        if hist_prompt:
            try:
                attach_block = self._builder.render_attachments(
                    hist_prompt, max_rows=len(hist_prompt))
            except Exception:  # noqa: BLE001
                log.exception("[%s] 附件段渲染失败（跳过）", session)
        if attach_block:
            tail_text = (tail_text + "\n\n" + attach_block
                         if tail_text else attach_block)
        # 主 provider 不支持图片而窗口里有图 → 切多模态 provider
        # （2026-09-01：DeepSeek 文本模型吃图必 400，官方视觉模型
        # deepseek-v4-flash-vision-exp 上线后走它；见 providers.mm_provider）
        if image_paths and not self._supports_image_chat(provider):
            mm = self._providers.mm_provider()
            if mm is not None and self._supports_image_chat(mm):
                log.info("[%s] 窗口含 %d 张图，决策切多模态 provider (%s)",
                         session, len(image_paths), getattr(mm, "model", "?"))
                provider = mm
        attach_ok = bool(self._rt("prompt_attach_images", True)) \
            and bool(image_paths) and self._supports_image_chat(provider)

        def _call(msgs):
            if hasattr(provider, "chat_full"):
                return provider.chat_full(msgs)
            return provider.chat(msgs), ""

        for _round in range(MAX_TOOL_CALLS + 2):
            messages = self._builder.build(
                session, is_group, trigger, hist_prompt, new_msgs,
                tool_feedback=tool_feedback,
                running_tasks=self._ledger.running_for(session),
                memory_block=memory_block,
                known_sessions=known_sessions,
                goal=opts["goal"], talker=talker,
                token_budget=self._token_budget(talker),
                replied_seqs=replied_seqs,
                session_policy=self._policy_text(session))
            if tail_text:
                messages[-1]["content"] = \
                    (messages[-1].get("content") or "") + "\n\n" + tail_text
            attached = 0
            if attach_ok:
                messages, attached = attach_images(messages, image_paths)
            self._journal("prompt", session=session, round=_round,
                          system=self._clip("\n\n".join(
                              _text_of(m.get("content")) for m in messages
                              if m.get("role") == "system")),
                          user=self._clip("\n\n".join(
                              _text_of(m.get("content")) for m in messages
                              if m.get("role") == "user")))
            try:
                out, thinking = _call(messages)
            except Exception as e:  # noqa: BLE001
                if attached:
                    # 非多模态模型/图片超限：去图重建降级重试一次，
                    # 本次决策后续 round 不再带图
                    log.warning("[%s] 带图调用失败(%s: %s)，去图降级重试",
                                session, type(e).__name__, e)
                    attach_ok = False
                    messages = self._builder.build(
                        session, is_group, trigger, hist_prompt, new_msgs,
                        tool_feedback=tool_feedback,
                        running_tasks=self._ledger.running_for(session),
                        memory_block=memory_block,
                        known_sessions=known_sessions,
                        goal=opts["goal"], talker=talker,
                        token_budget=self._token_budget(talker),
                        replied_seqs=replied_seqs,
                        session_policy=self._policy_text(session))
                    if tail_text:
                        messages[-1]["content"] = \
                            (messages[-1].get("content") or "") \
                            + "\n\n" + tail_text
                    try:
                        out, thinking = _call(messages)
                    except Exception as e2:  # noqa: BLE001
                        log.warning("[%s] LLM 调用失败: %s: %s",
                                    session, type(e2).__name__, e2)
                        return replied
                else:
                    log.warning("[%s] LLM 调用失败: %s: %s",
                                session, type(e).__name__, e)
                    return replied
            self._providers.note_cache(provider)
            self._journal("llm_output", session=session, round=_round,
                          output=self._clip(out),
                          thinking=self._clip(thinking) if thinking else "",
                          cache=provider.cache_stats(),
                          model=getattr(provider, "model", "?"))
            blocks = [b for b in extract_blocks(out) if b.valid]
            if not blocks:
                log.warning("[%s] 输出无合法块，重试一次", session)
                tool_feedback += ("\n[系统提示] 上次输出不是合法的 XML 动作块，"
                                  "请只输出协议规定的块。")
                continue

            reply_blocks, task_blocks = [], []
            had_tool = False
            for b in blocks:
                if b.tag == "reply":
                    reply_blocks.append(b)
                elif b.tag == "task":
                    task_blocks.append(b)
                elif b.tag == "tool":
                    tool_feedback += "\n[工具返回] " + self._tools.exec(b, session)
                    had_tool = True
                elif b.tag == "silent":
                    pass

            ref_map = {f"m{i + 1}": m for i, m in enumerate(new_msgs)}
            by_seq = {}
            for m in list(history or []) + list(new_msgs or []):
                sq = getattr(m, "seq", 0)
                if sq:
                    by_seq[int(sq)] = m
            # 本轮"最近一条 @我"：块没有 ref 时的引用兜底目标
            at_fallback = None
            for pool in (new_msgs, history):
                for m in reversed(list(pool or [])):
                    if not getattr(m, "is_mine", False) \
                            and self._policy.is_at_me(m):
                        at_fallback = m
                        break
                if at_fallback is not None:
                    break
            deliveries = []
            for b in reply_blocks[:MAX_REPLY_BLOCKS]:
                targets = self._resolve_refs(b, ref_map, by_seq)
                # 硬闸门（2026-09-09 重复回复事故）：ref 指向的消息**全部**
                # 已回复过 → 这是模型在历史窗口里重答旧消息，直接丢弃该块。
                # 提示词里已经标了 [已回]，这里是模型无视标注时的兜底。
                if targets and all(self._policy.is_replied_msg(wm_key, t)
                                   for t in targets):
                    log.info("[%s] 重复回复拦截：ref=%r 指向的消息都已回复过，"
                             "丢弃该 reply 块", session, self._refs_of(b))
                    self._journal("reply_dedup", session=session,
                                  refs=self._refs_of(b))
                    continue
                self._inject_quote_for_at(b, ref_map, by_seq=by_seq,
                                          fallback=at_fallback)
                xml = self.block_to_xml(b, session)
                target = parse_attrs(b.attrs).get("session") or session
                ok = self._submit_bundle(target, xml).ok
                deliveries.append({"session": target, "ok": bool(ok)})
                if ok:
                    replied = True
                    replied_seqs |= self._mark_answered(
                        wm_key, b, targets, new_msgs, history)
            for b in task_blocks[:MAX_TASK_BLOCKS]:
                self.start_task(session, b)
            self._journal("route", session=session,
                          blocks=[b.tag for b in blocks], deliveries=deliveries)

            if had_tool:
                continue
            return replied or bool(task_blocks)
        return replied

    # ================================================================== 已回复登记
    def _replied_seqs(self, wm_key: str) -> set:
        """该会话已回复过的 seq 集合（失败退化为空集，不影响决策）。"""
        try:
            return set(self._policy.replied_seq_set(wm_key))
        except Exception:  # noqa: BLE001
            log.exception("replied_seq_set 失败: %s", wm_key)
            return set()

    @staticmethod
    def _refs_of(block) -> str:
        """取 reply 块的 ref 属性（容错单引号：parse_attrs 只认双引号）。

        2026-09-09：模型偶尔写 `ref='m1'`，共享解析器按字面处理会丢 ref，
        重复回复闸门就失效了。这里只为本闸门做一次宽松兜底，不动共享契约。
        """
        refs = (parse_attrs(block.attrs).get("ref", "") or "").strip()
        if refs:
            return refs
        import re as _re
        m = _re.search(r"""ref\s*=\s*["']([^"']*)["']""", block.attrs or "")
        return (m.group(1) if m else "").strip()

    @staticmethod
    def _resolve_refs(block, ref_map: dict, by_seq: dict) -> list:
        """reply 块的 ref → 目标消息列表。

        支持两种编号：`m1..mN`（【新消息】序号，ref_map）和 `m<seq>`/
        `#<seq>`（历史行里的 #序号，模型常直接照抄）。解析不出来就空列表。
        """
        refs = Decider._refs_of(block)
        if not refs:
            return []
        out, seen = [], set()
        for tok in refs.split("+"):
            tok = tok.strip()
            if not tok:
                continue
            m = ref_map.get(tok)
            if m is None and tok[:1] in ("m", "#"):
                num = tok[1:]
                if num.isdigit():
                    m = by_seq.get(int(num))
            if m is not None and id(m) not in seen:
                seen.add(id(m))
                out.append(m)
        return out

    def _mark_answered(self, wm_key: str, block, targets, new_msgs,
                       history) -> set:
        """登记"这次回复实际答的是哪条"，返回本次新登记的 seq 集合。

        没有 ref 的块（模型常见的省略写法）按"答的是最近一条别人说的话"
        处理——否则那条 @ 永远不进登记表，下一轮又被重答一遍（事故根因）。
        """
        marked = list(targets)
        if not marked and not self._refs_of(block):
            for pool in (new_msgs, history):
                for m in reversed(list(pool or [])):
                    if not getattr(m, "is_mine", False):
                        marked = [m]
                        break
                if marked:
                    break
        done = set()
        for m in marked:
            seq = int(getattr(m, "seq", 0) or 0)
            try:
                self._policy.mark_replied(wm_key, m)
            except Exception:  # noqa: BLE001 — 登记失败只影响下一轮判定
                log.exception("mark_replied 失败: %s", wm_key)
                continue
            if seq:
                done.add(seq)
        return done

    # ================================================================== 块处理
    def _inject_quote_for_at(self, block, ref_map: dict, by_seq: dict = None,
                             fallback=None):
        """reply 的 ref 指向 @我 消息且块内无 <quote> 时，注入引用标记。

        2026-09-09（用户反馈"引用回复明显变少"）：引用不能指望模型自己写。
        实测各模型自带 <quote> 的比例——deepseek-v4-flash / v4-flash-vision-exp
        0%（当日 254 个 reply 块 0 个），deepseek-v4-pro 42.9%（08-27 样本），
        gemini-3.1-pro 91.7%（08-12 样本）。主模型换成 flash 系之后引用几乎
        消失，所以系统注入是唯一可靠路径。本次把注入判据放宽到三种：
          1. ref 命中本轮新消息里的 @我（原行为）；
          2. ref 写的是历史行号 `m<seq>`/`#<seq>`（模型常照抄，原来解析不到）；
          3. 块没有 ref，但本轮就是被某条 @我 触发的 → 引用那条 @我。
        """
        if "<quote" in block.raw_inner:
            return
        targets = self._resolve_refs(block, ref_map, by_seq or {})
        target = next((t for t in targets
                       if self._policy.is_at_me(t)), None)
        if target is None and not self._refs_of(block) \
                and fallback is not None \
                and self._policy.is_at_me(fallback):
            target = fallback
        if target is None:
            return
        # 引用锚点优先用 text（dbchain 的 content 是 "[图片]"/"[链接] …" 等
        # 渲染词，屏上定位弱匹配会锚不到；text 才是屏上真实文字）
        # 片段长度 12 → 20（2026-09-09）：这段既是 DB 目标解析的指纹，也是
        # 屏上 OCR 定位的锚点。12 字在"同文异人/更晚同文"场景容易指错，
        # 20 字既够弱匹配（weak_match 短文本阈值更严）又不会抄进表情符号。
        snippet = (getattr(target, "text", "") or
                   getattr(target, "content", "") or "")[:20]
        if not snippet:
            return
        esc = (snippet.replace("&", "&amp;").replace("<", "&lt;")
               .replace(">", "&gt;").replace('"', "&quot;"))
        block.raw_inner = f'<quote match="{esc}"/>' + block.raw_inner
        log.info("为 @我 消息 #%s 的回复自动注入引用（ref=%r）",
                 getattr(target, "seq", "?"), self._refs_of(block))

    @staticmethod
    def _norm_session_attr(attr_session: str, current: str) -> str:
        """归一化块上的 session 属性（剥 LLM 抄来的类型后缀）。"""
        import re as _re
        from ...shared.name_match import _name_match
        s = _re.sub(r"[（(][^）)]*[）)]$", "", (attr_session or "").strip())
        if not s:
            return current
        return current if _name_match(s, current) else s

    def block_to_xml(self, block, current_session: str = "") -> str:
        """Block → 原始 XML 文本（用 raw_inner 原样转发）。"""
        attrs = block.attrs.rstrip()
        if current_session:
            norm = self._norm_session_attr(
                parse_attrs(attrs).get("session", ""), current_session)
            if "session=" in attrs:
                import re as _re
                attrs = _re.sub(r'session="[^"]*"', f'session="{norm}"', attrs)
            else:
                attrs = f'{attrs} session="{norm}"'
        if block.self_closing:
            return f"<{block.tag}{attrs}/>"
        return f"<{block.tag}{attrs}>{block.raw_inner}</{block.tag}>"

    # ================================================================== 搜索回灌
    def handle_search_done(self, session: str, query: str,
                           results=None, error=None):
        """搜索结果回灌：把结果作为工具反馈，触发该会话再决策一轮。"""
        from ..search.backend import SearchService
        if error:
            feedback = f"\n[工具返回] websearch('{query}') 失败: {error}"
        else:
            feedback = (f"\n[工具返回] websearch('{query}') 结果:\n"
                        + SearchService.format_results(results or []))
        self._journal("tool_result", session=session, tool="websearch",
                      op=query[:60], ok=not bool(error), error=error or "",
                      result=self._clip(feedback))
        self._search_feedback[session] = feedback
        log.info("[%s] websearch 结果回灌: query=%s", session, query)
        self.decide_session(session, mention_hint=False, force=True)

    # ================================================================== 会话名单
    def known_sessions(self) -> list:
        """已知会话名单（[(name, is_group)]）。查询失败降级空列表。"""
        try:
            fn = getattr(self._reader, "known_sessions", None)
            return fn() if callable(fn) else []
        except Exception:  # noqa: BLE001
            log.exception("known_sessions 查询失败（降级空名单）")
            return []

    # ================================================================== 任务
    def start_task(self, session: str, block):
        """<task> 块 → 登记台账 → 后台 subprocess 执行 → 完成回执入队。"""
        attrs = parse_attrs(block.attrs)
        refs = [r for r in (attrs.get("ref") or "").split("+") if r]
        brief_text = block.inner.strip()
        dup = self._ledger.find_similar(session, attrs.get("desc", ""))
        if dup is not None:
            log.info("[%s] 相似任务 %s(%s) 已存在，跳过重复委派: %s",
                     session, dup["task_id"], dup["status"],
                     (attrs.get("desc") or "")[:30])
            self._journal("task_dup_skipped", session=session,
                          desc=attrs.get("desc", ""), dup_of=dup["task_id"])
            return
        task = self._ledger.register(
            session=session, refs=refs, ref_briefs=[],
            desc=attrs.get("desc", ""), deliver=attrs.get("deliver", "reply"))
        self._journal("task_start", task_id=task["task_id"], session=session,
                      desc=task["desc"])
        brief = TaskBrief(goal=brief_text,
                          context=self._brief_context(session),
                          deliver=attrs.get("deliver", "reply"))

        def _work():
            full_brief = (f"{TASK_BRIEF_PREAMBLE}\n\n"
                          f"【本次任务】\n{brief.goal}\n\n"
                          f"【相关背景】\n{brief.context}")
            mm = parse_attrs(block.attrs).get("mm") == "1"
            model = self._rt("tool_model_mm", "deepseek/deepseek-v4-flash-vision-exp") \
                if mm else self._rt("tool_model_text", "deepseek/deepseek-v4-flash")
            result = self._cli.run(full_brief, task["workdir"], model=model,
                                   timeout_s=self._rt("task_timeout_s", 1800))
            self._ledger.finish(task["task_id"], result.ok,
                                result.cli_session_id)
            with open(os.path.join(task["workdir"], "result.txt"),
                      "w", encoding="utf-8") as f:
                f.write(result.summary)
            self._push_event({"type": "task_done",
                              "task_id": task["task_id"],
                              "session": session, "ts": self._clock()})

        threading.Thread(target=_work, name=f"task-{task['task_id']}",
                         daemon=True).start()
        log.info("[%s] 任务已启动: %s", session, task["task_id"])

    def _brief_context(self, session: str, n: int = 20) -> str:
        try:
            rows = self._reader.get_context(session, n=n)
            return "\n".join(f"{r.sender}: {(r.content or '')[:100]}"
                             for r in rows)
        except Exception:  # noqa: BLE001
            return ""

    def handle_task_done(self, task_id: str):
        """任务完成：拼回执 → 再决策一轮 → 人格化告诉用户。"""
        task = self._ledger.get(task_id)
        if not task:
            return
        session = task["session"]
        self._journal("task_done", task_id=task_id, session=session,
                      desc=task.get("desc", ""), ok=task["status"] == "done")
        try:
            with open(os.path.join(task["workdir"], "result.txt"),
                      encoding="utf-8") as f:
                summary = f.read()
        except OSError:
            summary = ""
        deliverables = [ln.split("DELIVERABLE:", 1)[1].strip()
                        for ln in summary.splitlines()
                        if "DELIVERABLE:" in ln]
        brief_text = "\n".join(ln for ln in summary.splitlines()
                               if "DELIVERABLE:" not in ln)
        receipt = {
            "task_id": task_id, "ref": "+".join(task["refs"]),
            "ref_brief": "; ".join(task["ref_briefs"]),
            "desc": task["desc"],
            "result": ("成功。" if task["status"] == "done" else "失败。")
                      + brief_text[:300],
            "deliverables": "\n".join(deliverables) or "（无）",
        }
        with self._sem, self._session_lock(session):
            is_group = self._reader.last_is_group(session)
            history = self._reader.get_context(
                session, n=self._rt("history_size", 200))
            messages = self._builder.build_task_receipt(
                session, bool(is_group), receipt, history,
                talker=self._talker_of(session))
            self._journal("prompt", session=session, round="receipt",
                          system=self._clip("\n\n".join(
                              _text_of(m.get("content")) for m in messages
                              if m.get("role") == "system")),
                          user=self._clip("\n\n".join(
                              _text_of(m.get("content")) for m in messages
                              if m.get("role") == "user")))
            provider = self._providers.provider_for(session)
            if hasattr(provider, "chat_full"):
                out, thinking = provider.chat_full(messages)
            else:
                out, thinking = provider.chat(messages), ""
            self._providers.note_cache(provider)
            self._journal("llm_output", session=session, round="receipt",
                          output=self._clip(out),
                          thinking=self._clip(thinking) if thinking else "",
                          cache=provider.cache_stats(),
                          model=getattr(provider, "model", "?"))
            delivered = []
            for b in extract_blocks(out):
                if b.valid and b.tag == "reply":
                    xml = self.block_to_xml(b, session)
                    target = parse_attrs(b.attrs).get("session") or session
                    ok = self._submit_bundle(target, xml).ok
                    delivered.append({"session": target, "ok": bool(ok)})
            self._journal("route", session=session, blocks=["receipt_reply"],
                          deliveries=delivered)
