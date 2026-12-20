# -*- coding: utf-8 -*-
"""会话隔离的"绕过通道"回归测试（2026-09-16 审查）。

用户硬要求：**A 会话里知道的信息绝不进 B 会话**。注入闸门（fact_visible）
只挡住了一条路，审查时又找出几条能绕过去的通道，这里各配一条断言：

  1. `memory read key=...`（全局记忆里可能有别的会话学来的条目）；
  2. `MemoryInjector.build_memory_block()` / `MemoryService.block()` 的
     `strict` **默认值**——默认不严 = 忘传参数就跨会话注入；
  3. 记忆预热（warm_memory）走 `ToolExecutor.exec(auto=False)` → 能写
     `scope=global`（把某个群的事变成全站记忆）；
  4. 记忆整合（consolidate）把不同 source 的条目 merge 成一条
     （store.update 只换 content、不动 source → 内容跨会话）；
  5. `websearch` 本地段 `memory.search(scope="all")`（`session` 参数在
     scope=all 下不参与过滤）→ 把别的会话的记忆捞回当前会话。
"""
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.decision.memory import MemoryInjector, MemoryTool
from src.decision.memory.store import MemoryStore

GA = "111@chatroom"
GB = "222@chatroom"
NAME_A, NAME_B = "A群", "B群"


def msg(sender, wxid, seq=1):
    return SimpleNamespace(sender=sender, sender_wxid=wxid, is_mine=False,
                           kind="text", seq=seq)


@pytest.fixture()
def store(tmp_path):
    return MemoryStore(root=str(tmp_path))


# ---------------------------------------------------------------- 1) read
def test_memory_read_filters_other_session_global_fact(store):
    """全局记忆里 source=别的会话 的条目，read 也不许读出来。"""
    store.add(content="A群听来的事", key="general", scope="global", source=GA)
    tool = MemoryTool(store=store)
    out_b = tool.run({"name": "memory", "op": "read", "key": "general"},
                     current_session=GB, strict=True)
    assert "未找到" in out_b
    out_a = tool.run({"name": "memory", "op": "read", "key": "general"},
                     current_session=GA, strict=True)
    assert "A群听来的事" in out_a


def test_memory_read_seed_fact_still_visible(store):
    """种子人格记忆（我是谁/主人是谁）不受隔离影响。"""
    store.add(content="我是陈曦", key="identity", scope="global",
              source="seed_global_memory", pinned=True)
    out = MemoryTool(store=store).run(
        {"name": "memory", "op": "read", "key": "identity"},
        current_session=GB, strict=True)
    assert "我是陈曦" in out


# ---------------------------------------------------------------- 2) 默认值
def test_injector_default_is_strict(store):
    """不传 strict 时必须按严格隔离（默认值不能是宽松）。"""
    store.add(content="A群的事", scope="user", user="wxid_x", source=GA)
    inj = MemoryInjector(store)
    out = inj.build_memory_block(NAME_B, True, [msg("甲", "wxid_x")], [],
                                 talker=GB)          # ← 故意不传 strict
    assert "A群的事" not in out


def test_memory_service_default_is_strict(tmp_path):
    from src.decision.proxy.memory_service import MemoryService
    store = MemoryStore(root=str(tmp_path))
    store.add(content="A群的事", scope="global", source=GA)
    svc = MemoryService(extract_provider_fn=lambda: None,
                        push_fn=lambda ev: None)
    svc._store_inst = store
    out = svc.block(NAME_B, True, [], [], talker=GB)   # ← 故意不传 strict
    assert "A群的事" not in out


# ---------------------------------------------------------------- 3) 预热路径
def _tool_executor(tmp_path, store):
    from src.decision.proxy.memory_service import MemoryService
    from src.decision.proxy.tool_executor import ToolExecutor
    svc = MemoryService(extract_provider_fn=lambda: None,
                        push_fn=lambda ev: None)
    svc._store_inst = store

    class Reader:
        def last_is_group(self, s):
            return True

    return ToolExecutor(memory_svc=svc, reader=Reader(),
                        submit_bundle=lambda *a: None, push_fn=lambda *a: None,
                        clock=lambda: 1.0, journal_fn=lambda *a, **k: None,
                        clip_fn=lambda t, limit=0: t,
                        session_key_fn=lambda s: "111@chatroom",
                        user_resolver=lambda n: "")


def _block(attrs: str):
    from src.shared.xml_blocks import extract_blocks
    src = f'<tool name="memory" {attrs}/>'
    return [b for b in extract_blocks(src) if b.tag == "tool"][0]


def test_warm_path_cannot_write_global(tmp_path):
    """后台预热（auto=True）写 global → 降级进本会话，不进全局。"""
    store = MemoryStore(root=str(tmp_path))
    ex = _tool_executor(tmp_path, store)
    ex.exec(_block('op="add" scope="global" content="某群里听来的八卦"'),
            "A群", auto=True)
    assert all("八卦" not in f.get("content", "")
               for f in store.list_scope("global"))
    assert any("八卦" in f.get("content", "")
               for f in store.list_scope("session", session="111@chatroom"))


def test_live_path_still_allowed_to_write_global(tmp_path):
    """对话中 agent 主动调用（auto=False）仍可写 global（主人偏好这类设定）。"""
    store = MemoryStore(root=str(tmp_path))
    ex = _tool_executor(tmp_path, store)
    ex.exec(_block('op="add" scope="global" content="主人不喜欢表情包"'), "A群")
    assert any("主人不喜欢表情包" in f.get("content", "")
               for f in store.list_scope("global"))


def test_warm_memory_exec_passes_auto(tmp_path):
    """decider.warm_memory 必须把 auto=True 传下去（否则预热照样能写 global）。"""
    import threading
    from src.decision.proxy.decider import Decider
    calls = []

    class Tools:
        def exec(self, block, session, auto=False):
            calls.append(auto)
            return "已记录（id=x, key=, scope=global）"

    class Provider:
        def chat(self, messages, **kw):
            return ('<tool name="memory" op="add" scope="global" '
                    'content="某群的事"/>')

    d = object.__new__(Decider)
    d._sem = threading.Semaphore(1)
    d._session_lock = lambda s: threading.Lock()
    d._journal = lambda *a, **k: None
    d._builder = SimpleNamespace(
        build_warmup=lambda s, b: [{"role": "user", "content": "x"}])
    d._providers = SimpleNamespace(provider_for=lambda s: Provider())
    d._tools = Tools()
    d._clip = lambda t, limit=0: t
    d.warm_memory("A群", [msg("甲", "wxid_a")])
    assert calls == [True]


# ---------------------------------------------------------------- 4) 整合
def test_consolidation_groups_by_source(tmp_path):
    """整合按 source 分组：绝不把两个会话的条目丢进同一次 merge。"""
    from src.decision.memory.extractor import MemoryExtractor

    store = MemoryStore(root=str(tmp_path))
    store.add(content="A群的事1", scope="user", user="wxid_x", source=GA)
    store.add(content="A群的事2", scope="user", user="wxid_x", source=GA)
    store.add(content="B群的事1", scope="user", user="wxid_x", source=GB)
    store.add(content="B群的事2", scope="user", user="wxid_x", source=GB)

    prompts = []

    class Provider:
        def chat(self, messages, **kw):
            prompts.append(messages[-1]["content"])
            return ""            # 不改任何条目，只看分组

    ex = MemoryExtractor(store=store, provider=Provider())
    ex._consolidate_owner("user", "wxid_x")
    assert len(prompts) == 2, f"应分成两组各一次调用，实际 {len(prompts)} 次"
    for p in prompts:
        has_a = "A群的事1" in p or "A群的事2" in p
        has_b = "B群的事1" in p or "B群的事2" in p
        assert not (has_a and has_b), "同一次整合里混进了两个来源的条目"
        assert "【硬约束】" in p      # 明确告知来源，禁止跨来源压缩


def test_consolidation_rejects_add(tmp_path):
    """整合路径不许 add：add 无处安放会落成 sessions/<对象名>.json 垃圾文件。"""
    from src.decision.memory.extractor import MemoryExtractor

    store = MemoryStore(root=str(tmp_path))

    class Provider:
        def chat(self, messages, **kw):
            return ('<tool name="memory" op="add" scope="global" '
                    'content="整合时冒出来的新条目"/>')

    ex = MemoryExtractor(store=store, provider=Provider())
    n = ex._execute_memory_blocks(
        '<tool name="memory" op="add" scope="global" content="整合时冒出来的新条目"/>',
        "wxid_x", allow_add=False)
    assert n == 0
    assert not os.path.exists(os.path.join(str(tmp_path), "sessions",
                                           "wxid_x.json"))
    assert all("新条目" not in f.get("content", "")
               for f in store.list_scope("global"))


# ---------------------------------------------------------------- 5) websearch
def test_websearch_local_memory_respects_isolation(tmp_path):
    from src.decision.search.backend import SearchService

    store = MemoryStore(root=str(tmp_path))
    store.add(content="小风在A群说他周末去爬山", scope="user", user="wxid_f",
              source=GA)
    svc = SearchService(memory_store=store, reader=None,
                        visible_fn=lambda f, s: store.fact_visible(f, s, True))
    assert "爬山" in svc.search_local("爬山", session=GA)
    assert "爬山" not in svc.search_local("爬山", session=GB)


def test_websearch_without_visible_fn_unchanged(tmp_path):
    """没注入闸门（ocrcv/老调用方）时行为不变——只做加法，不破坏旧路径。"""
    from src.decision.search.backend import SearchService

    store = MemoryStore(root=str(tmp_path))
    store.add(content="小风在A群说他周末去爬山", scope="user", user="wxid_f",
              source=GA)
    svc = SearchService(memory_store=store, reader=None)
    assert "爬山" in svc.search_local("爬山", session=GB)


# ---------------------------------------------------------------- 6) 其它边界
def test_multisource_fact_never_visible(store):
    """多来源（历史遗留被合并过）的条目：两边都不注入，绝不"意外可见"。"""
    store.add(content="A和B混在一起的事", scope="user", user="wxid_x",
              source=f"{GA},{GB}")
    inj = MemoryInjector(store)
    rows = [msg("甲", "wxid_x")]
    assert "混在一起" not in inj.build_memory_block(NAME_A, True, rows, [],
                                                   talker=GA)
    assert "混在一起" not in inj.build_memory_block(NAME_B, True, rows, [],
                                                   talker=GB)


def test_auto_add_without_session_never_writes_unnamed(tmp_path):
    """auto=True 且没有会话可归属时必须拒写，不能落进 users/unnamed.json。"""
    store = MemoryStore(root=str(tmp_path))
    out = MemoryTool(store=store).run(
        {"name": "memory", "op": "add", "scope": "global",
         "content": "无归属的自动记忆"}, current_session="", auto=True)
    assert "必须带 user" in out or "未记录" in out or "失败" in out
    assert not os.path.exists(os.path.join(str(tmp_path), "users",
                                           "unnamed.json"))


def test_cache_stats_reads_deepseek_fields():
    """cache_stats 必须读 DeepSeek 的真实字段（旧实现只读顶层 cached_tokens
    → 1023 次调用、1940 万输入 token 全记成 0 命中）。"""
    from src.decision.provider.base import LLMProvider

    p = LLMProvider("k", "m", "http://x")

    class _D:  # 只借 cache_stats，不真发请求
        _last_usage = {}
    p._last_usage = {"prompt_tokens": 1000,
                     "prompt_cache_hit_tokens": 800,
                     "prompt_cache_miss_tokens": 200}
    st = p.cache_stats()
    assert st["cached_tokens"] == 800 and st["miss_tokens"] == 200
    assert st["hit_rate"] == 0.8

    p._last_usage = {"prompt_tokens": 1000,
                     "prompt_tokens_details": {"cached_tokens": 600}}
    st = p.cache_stats()
    assert st["cached_tokens"] == 600 and st["miss_tokens"] == 400

    p._last_usage = {"prompt_tokens": 1000, "cached_tokens": 100}   # 老中转站
    assert p.cache_stats()["cached_tokens"] == 100
    p._last_usage = {"prompt_tokens": 1000}                          # 无明细
    st = p.cache_stats()
    assert st["cached_tokens"] == 0 and st["miss_tokens"] == 1000
    p._last_usage = {}
    assert p.cache_stats() == {"cached_tokens": 0, "miss_tokens": 0,
                               "prompt_tokens": 0, "total": 0, "hit_rate": 0.0}
