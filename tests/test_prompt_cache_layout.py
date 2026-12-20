# -*- coding: utf-8 -*-
"""DeepSeek 缓存友好布局单测（2026-09-16）。

真机实测（真 API）：冻结日志 + 锚定窗口后，同一会话连续多轮的第 2 轮起
缓存命中率 97~98%（改前恒定 ~50%，只有 system 块命中）。这里把"让前缀
可缓存"的结构性质固化成离线断言，防回归：

  1. cache_friendly：结构固定为 [system, user(稳定头), user(日志尾)]，
     日志尾对同一会话是**纯追加**（相邻两轮 prompt 公共前缀 ≥95%）；
  2. 历史表头不许带条数（`（最近 N 条）` 里的 N 每轮都变，会让日志块
     从第一行就失配——这正是当时 50% 的根因）；
  3. 行内不再事后补 `[已回]`（回改历史=破坏缓存），改由尾部【已回过】承载；
  4. legacy（cache_friendly=False）保持"一条 user 消息 + 带条数表头"旧行为。
"""
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.decision.prompt import ContextBuilder, PromptLibrary, PersonaRenderer

TK = "1000@chatroom"
NAME = "测试群"


def row(seq, text, wxid="wxid_a", nick="甲", at=False, mine=False):
    return SimpleNamespace(
        seq=seq, talker=TK, kind="text", img_idx=0, text=text, content=text,
        content_type="text", sender=nick, sender_wxid=wxid, is_mine=mine,
        at_me=at, ts=1789540000 + seq, ref_content="", ref_is_raw=False)


def build(rows, new, t=1789541000, cf=True, replied=None):
    b = ContextBuilder(library=PromptLibrary(), personas=PersonaRenderer(),
                       owner="主人", clock=lambda: t, cache_friendly=cf)
    return b.build(session=NAME, is_group=True, trigger="新消息", history=rows,
                   new_messages=new, memory_block="【你是谁】\n- 我是陈曦",
                   talker=TK, known_sessions=[(NAME, True)],
                   replied_seqs=replied or set())


def joined(msgs):
    return "\n\n".join(m["content"] for m in msgs if m["role"] == "user")


def lcp(a, b):
    n = min(len(a), len(b))
    i = 0
    while i < n and a[i] == b[i]:
        i += 1
    return i


def test_structure_is_fixed_system_head_tail():
    rows = [row(i, f"消息{i}") for i in range(1, 11)]
    msgs = build(rows[:-1], rows[-1:])
    assert [m["role"] for m in msgs] == ["system", "user", "user"]
    assert "【会话信息】" in msgs[1]["content"]          # 稳定头
    assert "【历史记录】" in msgs[2]["content"]          # 日志尾
    assert "【当前时间】" in msgs[2]["content"]          # 时间在尾部


def test_tail_is_append_only_so_prefix_is_cacheable():
    """同一会话相邻两轮：公共前缀必须一直延伸到**新增那行之前**。

    这就是缓存能命中的结构：这轮多出来的内容全在尾部，前面的日志一个字不改。
    """
    rows = [row(i, f"消息{i}") for i in range(1, 41)]
    t1 = build(rows[:-1], rows[-1:], t=1789541000)
    t2 = build(rows, rows[-1:], t=1789541060)      # 窗口加一条 + 时间 +1 分钟
    a, b = joined(t1), joined(t2)
    n = lcp(a, b)
    head = a[:n]
    assert "#39 " in head, "前缀应覆盖到上一轮最后一条历史"
    assert "#40 " not in head, "新增行必须出现在失配点之后（纯追加）"
    assert n / len(a) >= 0.85, f"公共前缀只有 {n}/{len(a)}，说明中间被改写了"


def test_history_header_has_no_changing_count():
    rows = [row(i, f"消息{i}") for i in range(1, 21)]
    a = joined(build(rows[:-1], rows[-1:]))
    b = joined(build(rows, rows[-1:]))
    # 表头本身不含条数：出现"最近 1…条"这种每轮变化的字样即算回归
    import re
    assert not re.search(r"最近\s*\d+\s*条", a.split("\n")[0] + a[:200])
    assert "【历史记录】" in a and "【历史记录】" in b


def test_replied_marker_moved_to_tail_index():
    rows = [row(i, f"消息{i}") for i in range(1, 11)]
    msgs = build(rows[:-1], rows[-1:], replied={3, 4})
    head, tail = msgs[1]["content"], msgs[2]["content"]
    hist = tail.split("【新消息】")[0]
    # 行内不再挂 [已回] 标记（表头说明文字里出现 [已回] 一词不算）
    import re
    assert not re.search(r"\[已回\]\s*#", hist)
    assert "【已回过】" in tail and "#3" in tail and "#4" in tail


def test_legacy_layout_unchanged():
    rows = [row(i, f"消息{i}") for i in range(1, 11)]
    msgs = build(rows[:-1], rows[-1:], cf=False)
    assert [m["role"] for m in msgs] == ["system", "user"]   # 仍是一条 user
    assert "最近 9 条" in msgs[1]["content"]                 # 旧表头保留


# ---------------------------------------------------------------- 锚点/触发原因
def test_trigger_not_in_cached_prefix():
    """触发原因（"新消息" ↔ "有人@我"）也必须待在尾部易变区。

    放在头部会让整段日志（缓存主体）跟着失配——实测头部动态字段是命中率
    从 50% 掉到 0% 的元凶，所以只允许日志之后出现它。
    """
    rows = [row(i, f"消息{i}") for i in range(1, 41)]
    a = joined(build(rows[:-1], rows[-1:]))
    b = joined(build(rows[:-1], rows[-1:]))
    a = a.replace("【触发原因】新消息", "【触发原因】有人@我")     # 只改触发原因
    n = lcp(a, b)
    assert "#39 " in a[:n], "触发动了不该动的前缀（日志被顶掉了）"
    assert a.index("【触发原因】") > a.index("#39 "), "触发原因必须在日志之后"


def _window_decider(rows, n=5, buf=2):
    """裸构造 Decider 只测 _history_window（不碰其它依赖）。"""
    from types import SimpleNamespace as NS
    from src.decision.proxy.decider import Decider
    d = object.__new__(Decider)
    d._hist_anchor = {}
    d._rt = lambda k, default=None: {"history_size": n,
                                     "history_buffer": buf,
                                     "interaction_mode": "dbchain",
                                     "prompt_cache_friendly": True}.get(k, default)
    d._reader = NS(
        get_context=lambda session, n=0: list(rows)[-n:],
        # seq > last_seq（与 AgentDBReader.get_new_since 同语义）
        get_new_since=lambda session, last_seq:
            [r for r in rows if r.seq > last_seq])
    return d


def _rows(hi, lo=1):
    from types import SimpleNamespace as NS
    return [NS(seq=i) for i in range(lo, hi + 1)]


def test_history_window_is_append_only_between_shifts():
    """落锚后窗口只追加；超过 n+buffer 才整块前移一次。"""
    from types import SimpleNamespace as NS
    rows = _rows(5)
    d = _window_decider(rows)
    assert [r.seq for r in d._history_window("S")] == [1, 2, 3, 4, 5]
    assert d._hist_anchor["S"] == 1
    for hi in (6, 7):
        rows.append(NS(seq=hi))
        assert [r.seq for r in d._history_window("S")] == list(range(1, hi + 1))
    rows.append(NS(seq=8))                   # 8 > n+buf(7) → 整块前移
    got = [r.seq for r in d._history_window("S")]
    assert got == [4, 5, 6, 7, 8], got
    assert d._hist_anchor["S"] == 4
    rows.append(NS(seq=9))
    assert [r.seq for r in d._history_window("S")] == [4, 5, 6, 7, 8, 9]


def test_history_window_resets_stale_anchor():
    """锚点已不在最新窗口里（镜像重建/会话清空）时必须丢锚重来，不能给空历史。"""
    rows = _rows(10)
    d = _window_decider(rows)
    d._hist_anchor["S"] = 999              # 比最新 seq 还大 → 锚点之后读不到行
    got = [r.seq for r in d._history_window("S")]
    assert got, "锚点失效时返回了空历史（模型会看不到任何上下文）"
    assert d._hist_anchor["S"] <= 10       # 已重新落锚，不是那个失效的 999


def test_real_window_plus_builder_keeps_prefix_stable():
    """真实组合（decider._history_window + ContextBuilder）连续多轮：前缀稳定。

    2026-09-16 审查修复的正是这条：原 `_history_window` 每次都用
    `get_context(n+buf)` 取数（读取端已截断），`len(rows) > n+buf` 永不成立
    → 锚点形同虚设、日志每轮滑一格，prompt 公共前缀只有 ~2%（真 API 上就是
    日志那段全部 cache miss）。改成按锚点取数后应稳定在 90%+。
    """
    base = [row(i, f"消息{i}的内容稍微长一点以便占据字符数") for i in range(1, 201)]
    rows = list(base)
    d = _window_decider(rows, n=100, buf=20)
    prompts = []
    for k in range(4):
        rows.append(row(1000 + k, f"本轮新消息{k}"))
        win = d._history_window(NAME)
        prompts.append(joined(build(win[:-1], win[-1:])))
    ratios = [lcp(prompts[i], prompts[i + 1]) / len(prompts[i])
              for i in range(len(prompts) - 1)]
    assert min(ratios) >= 0.8, f"公共前缀不稳：{[f'{r:.0%}' for r in ratios]}"
    # 结构性断言：失配点必须在"上一轮最后一条日志"之后（纯追加）
    n = lcp(prompts[0], prompts[1])
    assert "#199 " in prompts[0][:n]


def test_known_sessions_churn_does_not_break_prefix():
    """已知会话名单按"最近活跃"排序——别的群来条消息就重排，不能放在头部。"""
    rows = [row(i, f"消息{i}") for i in range(1, 41)]
    a = joined(build(rows[:-1], rows[-1:]))
    b_msgs = build(rows[:-1], rows[-1:])
    # 只改名单顺序/内容（模拟别的群刚活跃）
    import src.decision.prompt.builder as B
    b = "\n\n".join(m["content"] for m in b_msgs if m["role"] == "user")
    b = b.replace("- 测试群（群聊）", "- 测试群（群聊）\n- 另一个群（群聊）")
    n = lcp(a, b)
    assert "#39 " in a[:n], "名单变了却把日志前缀顶掉（名单必须在日志之后）"
    assert a.index("【已知会话】") > a.index("#39 "), "【已知会话】必须在日志之后"


def test_anchoring_only_in_cache_layout():
    """锚定窗口只在 dbchain + prompt_cache_friendly 下启用（旧链路行为不变）。"""
    rows = _rows(30)
    d = _window_decider(rows, n=5, buf=2)
    d._rt = lambda k, default=None: {"history_size": 5, "history_buffer": 2,
                                     "interaction_mode": "ocrcv"}.get(k, default)
    assert [r.seq for r in d._history_window("S")] == [26, 27, 28, 29, 30]
    assert d._hist_anchor == {}, "旧链路不该落锚（会改变窗口取数行为）"
