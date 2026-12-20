# -*- coding: utf-8 -*-
"""人物记忆的会话隔离单测（2026-09-09 用户硬要求）。

要求：**A 会话里知道的信息，绝不能出现在 B 会话**（含群里/私聊之间），
同时保留来源标注能力（宽松模式）。

覆盖：
  1. 严格模式（默认）：A 群来源的人记忆**不进** B 群（含"只来自私聊"的）；
  2. 严格模式：来源就是本会话的人记忆正常注入；
  3. 全局人格记忆（seed）永不过滤；来源是别的会话的 global 条目不注入；
  4. 宽松模式（strict=False）：跨会话注入但带 `[来自私聊]`/`[来自其它群]`；
  5. `memory search` 在严格模式下过滤掉非本会话的记忆；
  6. 提取上下文在严格模式下只给本会话的已有记忆（防跨会话 merge）；
  7. 后台自动提取不能写 scope=global；对话中主动调用仍可写。
"""
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.decision.memory import MemoryInjector, MemoryTool
from src.decision.memory.store import MemoryStore

GA = "111@chatroom"          # A 群
GB = "222@chatroom"          # B 群
NAME_A, NAME_B = "A群", "B群"
P_WXID = "wxid_friend22"
P_NAME = "小风"


@pytest.fixture()
def store(tmp_path):
    return MemoryStore(root=str(tmp_path))


def msg(sender, wxid="", is_mine=False):
    return SimpleNamespace(sender=sender, sender_wxid=wxid, is_mine=is_mine,
                           kind="text", seq=1)


def block(store, session, talker, is_group=True, rows=(), strict=True):
    inj = MemoryInjector(store)
    return inj.build_memory_block(session, is_group, list(rows), [], talker,
                                  strict=strict)


# ---------------------------------------------------------------- 1) 硬隔离
def test_group_a_fact_invisible_in_group_b(store):
    store.add(content="小风在A群说他周末去爬山", scope="user", user=P_WXID,
              source=GA)
    rows = (msg(P_NAME, P_WXID),)
    assert "爬山" not in block(store, NAME_B, GB, rows=rows)      # B 群看不到
    assert "爬山" in block(store, NAME_A, GA, rows=rows)          # A 群看得到


def test_private_fact_invisible_in_group(store):
    """私聊里知道的关于小风的事，群里（任意群）都不能出现。"""
    store.add(content="小风私下说他要换工作", scope="user", user=P_WXID,
              source="私聊")
    rows = (msg(P_NAME, P_WXID),)
    assert "换工作" not in block(store, NAME_A, GA, rows=rows)
    assert "换工作" not in block(store, NAME_B, GB, rows=rows)
    # 与本人的私聊里可见（来源就是本会话）
    p = block(store, P_NAME, P_WXID, is_group=False, rows=rows)
    assert "换工作" in p


def test_private_fact_from_other_person_invisible_in_private_chat(store):
    """A 与小风的私聊内容，不能出现在与小美的私聊里。"""
    store.add(content="小风私下说他要换工作", scope="user", user=P_WXID,
              source="私聊")
    other = SimpleNamespace(sender="小美", sender_wxid="wxid_mei22",
                            is_mine=False, kind="text", seq=1)
    out = block(store, "小美", "wxid_mei22", is_group=False, rows=(other,))
    assert "换工作" not in out


def test_session_facts_isolated_per_talker(store):
    store.add(content="A群特有的梗", scope="session", session=GA, source=GA)
    store.add(content="B群特有的约定", scope="session", session=GB, source=GB)
    a, b = block(store, NAME_A, GA), block(store, NAME_B, GB)
    assert "A群特有的梗" in a and "B群特有的约定" not in a
    assert "B群特有的约定" in b and "A群特有的梗" not in b


# ---------------------------------------------------------------- 3) 全局层
def test_global_seed_fact_always_injected(store):
    store.add(content="我是陈曦，猫娘助手", scope="global",
              source="seed_global_memory", pinned=True)
    assert "猫娘助手" in block(store, NAME_A, GA)


def test_global_fact_from_other_session_not_injected(store):
    """从某群里学到、却被写成 global 的条目：严格模式下一律不注入。"""
    store.add(content="某群里听来的八卦", scope="global", source=GB)
    assert "八卦" not in block(store, NAME_A, GA)
    # 来源就是本会话时可以注入
    assert "八卦" in block(store, NAME_B, GB)


# ---------------------------------------------------------------- 4) 宽松模式
def test_relaxed_mode_injects_with_source_labels(store):
    store.add(content="小风在A群说他周末去爬山", scope="user", user=P_WXID,
              source=GA)
    store.add(content="小风私下说他要换工作", scope="user", user=P_WXID,
              source="私聊")
    rows = (msg(P_NAME, P_WXID),)
    b = block(store, NAME_B, GB, rows=rows, strict=False)
    assert "爬山" in b and "[来自其它群]" in b
    # 宽松模式下"只来自私聊"的条目在群里仍不注入（防私信外泄）
    assert "换工作" not in b


# ---------------------------------------------------------------- 5) 搜索
def test_memory_search_filtered_by_session(tmp_path):
    store = MemoryStore(root=str(tmp_path))
    tool = MemoryTool(store=store)
    store.add(content="小风在A群说他周末去爬山", scope="user", user=P_WXID,
              source=GA)
    out_b = tool.run({"name": "memory", "op": "search", "keyword": "爬山",
                      "scope": "all"}, current_session=GB, strict=True)
    assert "未找到" in out_b
    out_a = tool.run({"name": "memory", "op": "search", "keyword": "爬山",
                      "scope": "all"}, current_session=GA, strict=True)
    assert "爬山" in out_a


# ---------------------------------------------------------------- 6) 提取上下文
def test_extraction_context_only_same_session(tmp_path):
    store = MemoryStore(root=str(tmp_path))
    store.add(content="A群的事", scope="user", user=P_WXID, source=GA)
    store.add(content="B群的事", scope="user", user=P_WXID, source=GB)
    ctx = store.get_context_for_extraction(GB, [P_WXID], strict=True)
    contents = [f.get("content") for facts in ctx["user_memories"].values()
                for f in facts]
    assert "B群的事" in contents and "A群的事" not in contents
    ctx_all = store.get_context_for_extraction(GB, [P_WXID], strict=False)
    contents_all = [f.get("content")
                    for facts in ctx_all["user_memories"].values() for f in facts]
    assert "A群的事" in contents_all


# ---------------------------------------------------------------- 7) 自动提取
def test_auto_extraction_cannot_write_global(tmp_path):
    store = MemoryStore(root=str(tmp_path))
    tool = MemoryTool(store=store)
    tool.run({"name": "memory", "op": "add", "scope": "global",
              "content": "某群里听来的八卦"}, current_session=GA, auto=True)
    assert all("八卦" not in f.get("content", "")
               for f in store.list_scope("global"))
    assert any("八卦" in f.get("content", "")
               for f in store.list_scope("session", session=GA))


def test_manual_tool_call_still_allowed_to_write_global(tmp_path):
    store = MemoryStore(root=str(tmp_path))
    tool = MemoryTool(store=store)
    tool.run({"name": "memory", "op": "add", "scope": "global",
              "content": "主人不喜欢表情包"}, current_session=GA, auto=False)
    assert any("主人不喜欢表情包" in f.get("content", "")
               for f in store.list_scope("global"))
