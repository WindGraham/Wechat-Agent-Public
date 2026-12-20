# -*- coding: utf-8 -*-
"""proxy/memory_service.py — MemoryService：记忆注入/提取/工具的统一入口。

从 Proxy 抽出的"记忆"职责：
  - MemoryStore 单例（injector/tool/extractor 共用，避免向量存储不一致）
  - 决策前记忆块注入（MemoryInjector）
  - 后置记忆提取（MemoryExtractor，异步事件）
  - 记忆工具（MemoryTool）
"""

import logging

log = logging.getLogger("decision.proxy.memory_service")


class MemoryService:
    """记忆子系统：store / injector / tool / extractor 的懒加载与编排。"""

    def __init__(self, extract_provider_fn, push_fn, clock=None,
                 id_resolver=None, strict_fn=None):
        self._extract_provider_fn = extract_provider_fn  # callable -> provider
        self._push = push_fn
        self._clock = clock
        self._id_resolver = id_resolver   # 显示名 → wxid（dbchain；P3）
        # 会话隔离开关（runtime memory_isolation_strict，默认 True）：
        # A 会话里知道的信息绝不注入/搜回到 B 会话。
        self._strict_fn = strict_fn or (lambda: True)
        self._store_inst = None
        self._tool = None
        self._injector = None
        self._extractor = None

    def strict(self) -> bool:
        """是否启用严格会话隔离（默认 True）。"""
        try:
            return bool(self._strict_fn())
        except Exception:  # noqa: BLE001 — 读配置失败按最严处理
            return True

    # ---------------------------------------------------------------- store
    def store(self):
        """懒加载 MemoryStore（共享实例，带向量存储 + wxid 解析器）。"""
        if self._store_inst is None:
            from ..memory import MemoryStore, VectorStore
            from ..memory.store import DEFAULT_MEMORY_ROOT, DEFAULT_VECTOR_ROOT
            vs = VectorStore(DEFAULT_VECTOR_ROOT)
            self._store_inst = MemoryStore(
                root=DEFAULT_MEMORY_ROOT, vector_store=vs,
                id_resolver=self._id_resolver)
        return self._store_inst

    def tool(self):
        """懒加载 MemoryTool（避免 import 开销，仅首次调用时构造）。"""
        if self._tool is None:
            from ..memory import MemoryTool
            self._tool = MemoryTool(store=self.store())
        return self._tool

    def block(self, session, is_group, history, new_msgs,
              talker: str = "", wxid_of=None, strict: bool = True) -> str:
        """决策前自动拼接【记忆】块：L0 全局 + 本群 + 在场人。
        任何异常降级为空串（记忆是增强，不是决策的硬依赖）。

        talker 非空 → dbchain 路径（按主键直取 sessions/<talker>.json /
        users/<wxid>.json）；空 → legacy 全库扫描路径（ocrcv 行为不变）。
        """
        try:
            if self._injector is None:
                from ..memory.injector import MemoryInjector
                self._injector = MemoryInjector(self.store())
            return self._injector.build_memory_block(
                session, is_group, history, new_msgs, talker=talker,
                wxid_of=wxid_of, strict=strict)
        except Exception:  # noqa: BLE001
            log.exception("memory 注入失败（降级空块）")
        return ""

    # ---------------------------------------------------------------- 提取
    def schedule_extraction(self, session: str, history, new_msgs: list,
                            talker: str = ""):
        """调度后置记忆提取事件（不阻塞当前决策）。

        talker: dbchain 会话主键（记忆落盘键；prompt 仍用显示名 session）。
        """
        lines = []
        context = (list(history[-10:]) if history else []) + list(new_msgs)
        for m in context:
            sender = getattr(m, "sender", "?")
            content = (getattr(m, "content", "") or "").replace("\n", " ")[:300]
            if getattr(m, "is_mine", False):
                sender = "我"
            lines.append(f"{sender}: {content}")

        user_names = list(set(
            getattr(m, "sender", "") for m in context
            if getattr(m, "sender", "") and getattr(m, "sender", "") != "我"
            and not getattr(m, "is_mine", False)
        ))
        # 显示名 → wxid（P3）：窗口行自带 sender_wxid，精确无歧义
        user_map = {}
        for m in context:
            if getattr(m, "is_mine", False):
                continue
            wxid = (getattr(m, "sender_wxid", "") or "").strip()
            display = (getattr(m, "sender", "") or "").strip()
            if wxid and display and display not in user_map:
                user_map[display] = wxid

        from .events import EV_MEMORY_EXTRACT
        self._push({
            "type": EV_MEMORY_EXTRACT,
            "session": session,
            "session_key": talker or session,
            "conversation_text": "\n".join(lines),
            "user_names": user_names,
            "user_map": user_map,
            "ts": self._clock() if self._clock else 0,
        })

    def extractor(self):
        """懒加载 MemoryExtractor（用提取专用/主 provider）。"""
        if self._extractor is None:
            from ..memory import MemoryExtractor
            self._extractor = MemoryExtractor(
                store=self.store(),
                provider=self._extract_provider_fn(),
                strict_fn=self.strict)
        return self._extractor

    def reset_extractor(self):
        """切换提取 provider 后重置 extractor（下次懒加载用新 provider）。"""
        self._extractor = None

    def extract(self, session: str, conversation_text: str, user_names: list,
                session_key: str = "", user_map: dict = None):
        """执行后置记忆提取（由 handler 调用）。同时触发定期整合检查。

        session_key: 记忆落盘键（dbchain = talker；空则同 session）。
        user_map: {显示名: wxid}（人物记忆落盘键）。
        """
        extractor = self.extractor()
        if extractor is None:
            return
        try:
            n = extractor.extract_from_conversation(
                session, conversation_text, user_names,
                session_key=session_key, user_map=user_map)
            if n:
                log.info("[%s] 后置记忆提取: %d 条", session, n)
        except Exception:
            log.exception("[%s] 后置记忆提取失败", session)

        try:
            extractor.maybe_consolidate(self._clock() if self._clock else 0)
        except Exception:
            log.exception("记忆整合检查失败")
