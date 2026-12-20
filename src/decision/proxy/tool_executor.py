# -*- coding: utf-8 -*-
"""proxy/tool_executor.py — ToolExecutor：决策层内联工具的分发与执行。

从 Proxy 抽出的"工具执行"职责：
  - memory / websearch / emoji / moments / view_image 五种工具的分发
  - emoji 检索（模糊+词义匹配）
  - websearch 分流（本地段同步 + 网络段异步回灌）
  - moments 发圈（存文案 → 写 memory → submit_bundle 投交互层）

依赖全部构造注入（journal_fn / clip_fn / push_fn 等），不依赖 Proxy 实例。
"""

import logging
import os
import threading
import time

from ...shared.xml_blocks import parse_attrs

log = logging.getLogger("decision.proxy.tool_executor")


class _ResolverMap(dict):
    """dict 外观 + 缺失键回退到解析器（P3：memory 工具的显示名 → wxid）。

    MemoryTool 只调用 `.get(name)`；这里先查显式映射（窗口行给的精确
    wxid），miss 时再问 reader 的 resolve_wxid（撞名自动返回空串 → 不硬猜）。
    """

    def __init__(self, resolver=None):
        super().__init__()
        self._resolver = resolver

    def get(self, key, default=None):
        v = super().get(key)
        if v:
            return v
        if self._resolver is None:
            return default
        try:
            return self._resolver(key) or default
        except Exception:  # noqa: BLE001 — 解析失败不得影响 memory 工具
            log.exception("user_resolver 失败: %r", key)
            return default


class ToolExecutor:
    """执行 <tool> 块（decision 层内联工具）。"""

    def __init__(self, memory_svc, reader, submit_bundle, push_fn, clock,
                 journal_fn, clip_fn, emoji_index=None,
                 session_key_fn=None, user_resolver=None,
                 image_view_fn=None, harvest_media_fn=None):
        self._memory_svc = memory_svc          # MemoryService（tool + store）
        self._reader = reader                  # is_group / 本地段检索
        self._submit_bundle = submit_bundle    # moments 动作出口
        self._push = push_fn                   # 事件推送（websearch 异步回灌）
        self._clock = clock
        self._journal = journal_fn             # callable(event_type, **data)
        self._clip = clip_fn                   # callable(text, limit) -> str
        self._emoji_idx = emoji_index          # 可注入测试实例，None 懒加载
        self._websearch = None                 # 懒加载 WebSearchTool
        # dbchain：显示名 → talker / wxid（legacy 不注入 → 行为逐字节不变）
        self._session_key_fn = session_key_fn
        self._user_resolver = user_resolver
        # view_image 工具出口：fn(attrs, current_session) -> str，由 main.py
        # 注入交互层实现；未注入 → 固定文案"取原图能力未启用"（legacy 不变）
        self._image_view_fn = image_view_fn
        # harvest_media 工具出口：fn(attrs, current_session) -> str
        self._harvest_media_fn = harvest_media_fn

    # ---------------------------------------------------------------- 分发
    def exec(self, block, current_session: str = "",
             auto: bool = False) -> str:
        """执行 <tool> 块（决策层内联工具分发）。

        当前工具：memory / websearch / emoji / moments / view_image。
        current_session: 当前决策会话（memory scope 缺省时按此推断）。
        auto: True = **后台自动**路径（记忆预热等），memory 写入不允许
              scope=global——否则从某个群的历史里就能造出跨会话全局记忆，
              绕过"自动提取禁写 global"的闸门（2026-09-16 审查发现）。
        """
        attrs = parse_attrs(block.attrs)
        name = attrs.get("name", "")
        op = attrs.get("op", attrs.get("query", ""))
        t0 = time.time()
        result = ""
        if name == "memory":
            is_group = None
            try:
                if current_session:
                    is_group = self._reader.last_is_group(current_session)
            except Exception:  # noqa: BLE001
                is_group = None
            # 会话落盘键：dbchain 用 talker（sessions/<talker>.json，P3）
            key = current_session
            if current_session and self._session_key_fn is not None:
                try:
                    key = self._session_key_fn(current_session) \
                        or current_session
                except Exception:  # noqa: BLE001
                    log.exception("session_key_fn 失败: %s", current_session)
            strict_fn = getattr(self._memory_svc, "strict", None)
            result = self._memory_svc.tool().run(
                attrs, current_session=key, is_group=is_group,
                user_map=self._user_map_for(current_session, key),
                strict=bool(strict_fn()) if callable(strict_fn) else True,
                auto=auto)
        elif name == "websearch":
            result = self.exec_websearch(attrs, current_session)
        elif name == "emoji":
            result = self.exec_emoji_search(attrs)
        elif name == "moments":
            result = self.exec_moments_tool(attrs)
        elif name == "view_image":
            result = self.exec_view_image(attrs, current_session)
        elif name == "fetch_url":
            result = self.exec_fetch_url(attrs)
        elif name == "harvest_media" or name == "update_media":
            result = self.exec_harvest_media(attrs, current_session)
        else:
            result = f"未知工具: {name}"
        self._journal("tool_call", session=current_session,
                      tool=name, op=op[:60],
                      attrs={k: str(v)[:120] for k, v in attrs.items()},
                      result=self._clip(str(result)),
                      elapsed_ms=int((time.time() - t0) * 1000))
        return result

    # ---------------------------------------------------------------- emoji
    def _user_map_for(self, display: str, key: str) -> "_ResolverMap":
        """memory 工具的 显示名 → 落盘键 映射（P3）。

        私聊（talker 不是 @chatroom 群 id）时，会话显示名**就是**对方，
        talker 就是他的 wxid——即使昵称撞名（7 个"主人"）也精确无歧义，
        直接塞进显式映射；群聊/未解析时回退 reader 的 resolve_wxid。
        """
        m = _ResolverMap(self._user_resolver)
        if display and key and display != key and "@" not in key:
            m[display] = key
        return m

    def emoji_index(self):
        """懒加载表情索引（shared 层，与交互层发送共用同一数据源）。"""
        if self._emoji_idx is None:
            from ...shared.emoji_index import EmojiIndex
            self._emoji_idx = EmojiIndex()
        return self._emoji_idx

    def exec_emoji_search(self, attrs: dict) -> str:
        """emoji 工具：检索表情库候选，同步返回候选文本（LLM 按 seq 精确发）。"""
        query = (attrs.get("query") or "").strip()
        if not query:
            return "emoji 缺 query 属性"
        try:
            from ...shared.emoji_index import format_candidates
            index = self.emoji_index()
            emojis = index.search_semantic(query, exclude_real=True, limit=10)
            return format_candidates(emojis, query)
        except Exception as e:  # noqa: BLE001
            log.exception("emoji 检索失败: %s", query)
            return f"emoji 检索失败: {type(e).__name__}: {e}"

    # ---------------------------------------------------------------- websearch
    def websearch_tool(self):
        """懒加载 WebSearchTool（注入 memory_store/reader 供本地段）。"""
        if self._websearch is None:
            from ..memory import MemoryStore
            from ..search import SearchService, WebSearchTool
            store = MemoryStore()
            strict_fn = getattr(self._memory_svc, "strict", None)
            strict = bool(strict_fn()) if callable(strict_fn) else True

            def _visible(fact, session):
                """本地段记忆的会话隔离判定（与注入/搜索同一把闸门）。"""
                try:
                    return store.fact_visible(fact, session, strict)
                except Exception:  # noqa: BLE001 — 判定失败按不可见（安全侧）
                    log.exception("websearch 记忆可见性判定失败")
                    return not strict
            self._websearch = WebSearchTool(
                search_service=SearchService(memory_store=store,
                                             reader=self._reader,
                                             visible_fn=_visible))
        return self._websearch

    def exec_websearch(self, attrs: dict, session: str = "") -> str:
        """websearch 分流：local 段同步回灌；web 段起子线程异步。"""
        query = attrs.get("query", "")
        if not query:
            return "websearch 缺 query 属性"
        scope = attrs.get("scope", "all")
        tool = self.websearch_tool()

        local_text = ""
        if scope in ("local", "all"):
            # 传 talker 而不是显示名：记忆条目的 source 是 talker，
            # 用显示名比对会让隔离判定永远失配（把本会话的记忆也滤掉）
            key = session
            if session and self._session_key_fn is not None:
                try:
                    key = self._session_key_fn(session) or session
                except Exception:  # noqa: BLE001
                    log.exception("websearch: session_key_fn 失败: %s", session)
            local_text = tool.run_local(attrs, session=key)

        if scope in ("web", "all"):
            from .events import EV_SEARCH_DONE

            def _work():
                try:
                    results = tool.run_web(attrs)
                    self._push({
                        "type": EV_SEARCH_DONE, "session": session,
                        "query": query, "results": results,
                        "ts": self._clock()})
                except Exception as e:  # noqa: BLE001
                    log.warning("websearch '%s' 失败: %s", query, e)
                    self._push({
                        "type": EV_SEARCH_DONE, "session": session,
                        "query": query, "error": f"{type(e).__name__}: {e}",
                        "ts": self._clock()})
            threading.Thread(target=_work, daemon=True,
                             name=f"websearch-{query[:10]}").start()
            tail = "\n[网络搜索进行中，结果回来后会通知你]"
        else:
            tail = ""

        return (local_text + tail).strip() or "（无本地记录）"

    # ---------------------------------------------------------------- fetch_url
    def exec_fetch_url(self, attrs: dict) -> str:
        """fetch_url 工具：抓取网页/公众号推文正文文本（同步回灌）。"""
        url = (attrs.get("url") or "").strip()
        if not url:
            return "fetch_url 缺少 url 属性"
        if not url.startswith(("http://", "https://")):
            return f"无效的 URL 协议: {url}"
        try:
            from ..search.web_fetch import fetch_text
            text = fetch_text(url, max_chars=3000)
            if not text:
                return f"未能获取到网页正文（可能页面不可访问或需要登录验证）: {url}"
            return text
        except Exception as e:  # noqa: BLE001
            log.warning("fetch_url 失败 %s: %s", url, e)
            return f"抓取失败: {type(e).__name__}: {e}"

    # ---------------------------------------------------------------- moments
    def exec_moments_tool(self, attrs: dict) -> str:
        """moments 工具：发纯文字朋友圈（走契约通道，不直接操作设备）。

        三步：存文案文件 → 写 memory → submit_bundle 投 <moments-post>
        进交互层统一队列（实际发布由 BundleSender 持屏幕锁执行）。
        """
        text = (attrs.get("text") or "").strip()
        if not text:
            return "moments 缺 text 属性"

        # 1. 保存文案文件（先存：即使发圈失败也不丢文案）
        from ..memory.store import DEFAULT_MEMORY_ROOT
        diary_dir = os.path.join(DEFAULT_MEMORY_ROOT, "cat_diary")
        os.makedirs(diary_dir, exist_ok=True)
        date_str = time.strftime("%Y-%m-%d", time.localtime(self._clock()))
        diary_path = os.path.join(diary_dir, f"{date_str}.md")
        with open(diary_path, "a", encoding="utf-8") as f:
            f.write(f"\n---\n{text}\n")
        log.info("[moments] 文案已保存: %s", diary_path)

        # 2. 写 memory（先于发圈：即使发圈失败也不丢日记）
        ts_str = time.strftime("%Y-%m-%d %H:%M", time.localtime(self._clock()))
        try:
            self._memory_svc.store().add(
                content=f"[{ts_str}] 猫娘日记：{text}",
                key="猫娘日记", scope="global",
                source="cat_diary", confidence=1.0)
        except Exception:
            log.debug("日记 memory 写入失败", exc_info=True)

        # 3. 投递交互层（契约通道：XML bundle 进统一队列，BundleSender 执行）
        esc = (text.replace("&", "&amp;").replace("<", "&lt;")
               .replace(">", "&gt;").replace('"', "&quot;"))
        xml = f'<moments-post text="{esc}"/>'
        result = self._submit_bundle("__moments__", xml)
        if result.ok:
            log.info("[moments] 朋友圈发布已投递")
            return "朋友圈发布已投递（实际发布由交互层执行）"
        return f"朋友圈发布投递失败: {result.error}"

    # ---------------------------------------------------------------- view_image
    def exec_view_image(self, attrs: dict, current_session: str = "") -> str:
        """view_image 工具：按需取原图（模型主动要才取，禁止盲开）。

        未注入 image_view_fn → 返回固定文案，不抛异常（legacy 行为不变）。
        注入后调用 fn(attrs, current_session) -> str：成功给可用路径，
        失败给可行动原因；异常吞掉转成"取原图失败：..."（不阻断主流程）。
        """
        if self._image_view_fn is None:
            return "取原图能力未启用"
        try:
            result = self._image_view_fn(attrs, current_session)
            return str(result) if result else "取原图失败：无返回"
        except Exception as e:  # noqa: BLE001 — 工具失败必须变文案，不炸决策线程
            log.exception("view_image 执行失败: %s", e)
            return f"取原图失败：{type(e).__name__}: {e}"

    # ---------------------------------------------------------------- harvest_media
    def exec_harvest_media(self, attrs: dict, current_session: str = "") -> str:
        """harvest_media 工具：通过查找聊天记录更新照片/文件。"""
        if self._harvest_media_fn is None:
            return "更新照片/文件能力未启用（未注入 harvest_media_fn）"
        try:
            result = self._harvest_media_fn(attrs, current_session)
            return str(result) if result else "更新多媒体：已执行"
        except Exception as e:
            log.exception("harvest_media 执行失败: %s", e)
            return f"更新照片/文件失败：{type(e).__name__}: {e}"
