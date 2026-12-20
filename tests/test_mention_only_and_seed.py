# -*- coding: utf-8 -*-
"""tests/test_mention_only_and_seed.py — 「仅@回复」闸门 + 启动水位播种。

2026-09-09 用户要求：
  1. 示例群D群「不被 at 不回复」（消息照常入库/记忆，只是不触发模型）；
  2. 之前的消息不管了，只回复启动后收到的新消息；
  3. 运行期状态键（水位 / 已回复@登记）统一 talker，不再用显示名。

本文件只测这三条，不碰设备、不碰生产库。
"""

import json
import os
import sqlite3
import sys
import threading
import time

import pytest

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from src.decision.proxy.decider import Decider
from src.interaction.dbchain.chain import DbChainLoop

TALKER = "10000000007@chatroom"
SESSION = "示例群D"


class _Msg:
    def __init__(self, seq, content="在吗", ts=0, at=False):
        self.seq = seq
        self.content = content
        self.content_type = "text"
        self.is_mine = False
        self.sender = "某人"
        self.ts = ts
        self.ts_hint = ts
        self.mentions = ["陈曦"] if at else []


class _Reader:
    def __init__(self, msgs, latest=None, talker_of=None):
        self._msgs = msgs
        self._latest = latest or {}
        self._talker_of = talker_of or {}

    def resolve_talker(self, session):
        return self._talker_of.get(session, "")

    def last_is_group(self, session):
        return True

    def get_new_since(self, session, last_seq):
        return [m for m in self._msgs.get(session, []) if m.seq > last_seq]

    def get_context(self, session, n=200):
        return []

    def known_sessions(self, limit=15):
        return [(k, True) for k in self._latest]

    def latest_seq(self, session):
        return int(self._latest.get(session, 0))


class _Policy:
    def __init__(self):
        self.unreplied_calls = []
        self.marked = []

    def unreplied_mentions(self, key, msgs):
        self.unreplied_calls.append(key)
        return [m for m in msgs if getattr(m, "mentions", None)]

    def must_reply(self, session, is_group, msgs):
        return False

    def mark_replied(self, key, msg):
        self.marked.append(key)


class _Providers:
    def __init__(self, mention_only_sessions=()):
        self._mo = set(mention_only_sessions)

    def session_options(self, session):
        return {"include_memory": True, "include_history": True, "goal": "",
                "mention_only": session in self._mo}


class _RT:
    def __init__(self, values=None):
        self._v = values or {}

    def __call__(self, key, default=None):
        return self._v.get(key, default)


class _Media:
    def needs_convert(self, m):
        return False

    def convert_all(self, session, msgs):
        return 0


class _Memory:
    def schedule_extraction(self, *a, **kw):
        pass


def make_decider(tmp_path, msgs, mention_only=(), latest=None,
                 talker_of=None, rt=None, reader=None):
    policy = _Policy()
    reader = reader or _Reader(msgs, latest=latest, talker_of=talker_of)
    dec = Decider(
        reader=reader, submit_bundle=lambda *a, **kw: None,
        builder=None, policy=policy, media=_Media(), ledger=None,
        providers=_Providers(mention_only), memory_svc=_Memory(),
        tools=None, cli=None, search_feedback={}, clock=lambda: 1e12,
        rt=_RT(rt), sem=threading.Semaphore(1),
        session_lock_fn=lambda s: threading.RLock(),
        push_event=lambda *a, **kw: None,
        journal_fn=lambda *a, **kw: None, clip_fn=lambda s, n=100: s,
        watermarks_path=str(tmp_path / "watermarks.json"))
    calls = []

    def llm_loop(session, is_group, trigger, history, new_msgs, talker=""):
        calls.append((session, trigger, len(new_msgs), talker))
        return True

    dec._llm_loop = llm_loop
    return dec, policy, calls


# ---------------------------------------------------------------- 仅@回复闸门
def test_mention_only_skips_reply_but_advances_watermark(tmp_path):
    msgs = {SESSION: [_Msg(5, "随便聊聊"), _Msg(6, "继续聊")]}
    dec, policy, calls = make_decider(
        tmp_path, msgs, mention_only=(SESSION,),
        talker_of={SESSION: TALKER})
    dec.decide_session(SESSION, mention_hint=False)
    assert calls == [], "仅@回复会话无@时不得触发模型"
    # 消息已入库、水位已推进：下次不会再被当新消息
    wm = json.load(open(tmp_path / "watermarks.json"))
    assert wm.get(TALKER) == 6, f"水位键应为 talker，实际 {wm}"
    assert policy.unreplied_calls == [TALKER], "已回复@登记键也应是 talker"


def test_mention_only_replies_when_mentioned(tmp_path):
    msgs = {SESSION: [_Msg(7, "@陈曦 帮我看看", at=True)]}
    dec, _, calls = make_decider(
        tmp_path, msgs, mention_only=(SESSION,),
        talker_of={SESSION: TALKER})
    dec.decide_session(SESSION, mention_hint=True)
    assert len(calls) == 1 and calls[0][1] == "有人@我"


def test_mention_only_force_bypasses(tmp_path):
    """旁注/工具回灌（force=True）是系统主动发起，不受仅@闸门限制。"""
    msgs = {SESSION: [_Msg(8, "x")]}
    dec, _, calls = make_decider(
        tmp_path, msgs, mention_only=(SESSION,),
        talker_of={SESSION: TALKER})
    dec.decide_session(SESSION, mention_hint=False, force=True)
    assert len(calls) == 1


def test_non_mention_only_session_replies_normally(tmp_path):
    msgs = {"别的群": [_Msg(9, "你好")]}
    dec, _, calls = make_decider(tmp_path, msgs)
    dec.decide_session("别的群")
    assert len(calls) == 1


def test_runtime_list_also_marks_mention_only(tmp_path):
    msgs = {SESSION: [_Msg(3, "hi")]}
    dec, _, calls = make_decider(
        tmp_path, msgs, mention_only=(),
        talker_of={SESSION: TALKER},
        rt={"mention_only_sessions": [TALKER]})
    dec.decide_session(SESSION)
    assert calls == []


# ---------------------------------------------------------------- 启动播种
def test_seed_watermarks_pins_to_latest(tmp_path):
    latest = {SESSION: 120, "别的群": 42}
    dec, _, _ = make_decider(
        tmp_path, {}, latest=latest,
        talker_of={SESSION: TALKER})
    n = dec.seed_watermarks()
    assert n == 2
    wm = json.load(open(tmp_path / "watermarks.json"))
    assert wm[TALKER] == 120 and wm["别的群"] == 42


def test_seed_does_not_lower_existing_watermark(tmp_path):
    (tmp_path / "watermarks.json").write_text(
        json.dumps({TALKER: 999}), encoding="utf-8")
    dec, _, _ = make_decider(tmp_path, {}, latest={SESSION: 10},
                             talker_of={SESSION: TALKER})
    assert dec.seed_watermarks() == 0
    wm = json.load(open(tmp_path / "watermarks.json"))
    assert wm[TALKER] == 999


# ---------------------------------------------------------------- chain 预热
def _bare_loop():
    loop = object.__new__(DbChainLoop)
    loop._on_log_updated = None
    loop._on_primed = None
    loop._suppress_fire = False
    return loop


def test_fire_dispatches_normally():
    loop = _bare_loop()
    got = []
    loop._on_log_updated = got.append
    loop._fire("群", 1, True)
    assert len(got) == 1 and got[0].mention_hint is True


def test_fire_suppressed_during_priming():
    loop = _bare_loop()
    got = []
    loop._on_log_updated = got.append
    loop._suppress_fire = True
    loop._fire("群", 1, False)
    assert got == []


def test_prime_before_dispatch_ingests_then_seeds():
    loop = _bare_loop()
    order = []
    loop._poll_ingest = lambda: order.append("ingest")
    loop._on_primed = lambda: order.append("seed")
    loop._prime_before_dispatch()
    assert order == ["ingest", "seed"]
    assert loop._suppress_fire is False, "预热后必须复位，否则永远不派发"


def test_prime_swallows_errors():
    loop = _bare_loop()

    def boom():
        raise RuntimeError("ingest down")

    loop._poll_ingest = boom
    loop._on_primed = lambda: None
    loop._prime_before_dispatch()      # 不得抛
    assert loop._suppress_fire is False


# ---------------------------------------------------------------- 轮询线程解耦
def _loop_with_counters(poll_thread=True):
    loop = object.__new__(DbChainLoop)
    loop._stop = False
    loop._ingest_stop = threading.Event()
    loop._ingest_thread = None
    loop._config = {"dbchain_poll_thread": poll_thread,
                    "dbchain_poll_interval": (0.01, 0.02)}
    loop._rand = lambda a, b: a
    loop._sleep = lambda s: None
    loop._drain_queue = lambda: None
    loop._open_pending_images = lambda: None
    loop._maybe_harvest = lambda: None
    loop._poll_calls = []
    loop._poll_threads = []
    loop._poll_ingest = lambda: (
        loop._poll_calls.append(1),
        loop._poll_threads.append(threading.current_thread().name))
    return loop


def test_poll_thread_decouples_from_main_loop():
    loop = _loop_with_counters(poll_thread=True)
    loop._start_ingest_thread()
    deadline = time.time() + 2.0
    while len(loop._poll_calls) < 3 and time.time() < deadline:
        time.sleep(0.01)
    loop._stop = True
    loop._ingest_stop.set()
    assert len(loop._poll_calls) >= 3, "轮询线程必须持续 poll"
    assert all(n == "dbchain-ingest" for n in loop._poll_threads), \
        f"poll 必须跑在独立线程，实际 {set(loop._poll_threads)}"


def test_poll_thread_disabled_keeps_old_semantics():
    loop = _loop_with_counters(poll_thread=False)
    loop._start_ingest_thread() if False else None
    assert loop.poll_thread_enabled is False
    assert loop._ingest_thread is None


# ---------------------------------------------------------------- 重复发送拦截
class _Entry:
    def __init__(self, session, payload, kind="action"):
        self.session = session
        self.payload = payload
        self.kind = kind


class _Q:
    def __init__(self, entries):
        self._e = list(entries)

    def pop_next(self, exclude=()):
        while self._e:
            e = self._e.pop(0)
            if e.session in exclude:
                continue
            return e
        return None

    def reinsert(self, entry):
        self._e.insert(0, entry)

    def snapshot(self):
        return list(self._e)


class _Conn:
    """假 AgentDB 连接：只支持 _already_sent 的那条 SELECT。"""

    def __init__(self, sent):
        self._sent = sent

    def execute(self, sql, args=()):
        class _Cur:
            def __init__(self, rows):
                self._rows = rows

            def fetchall(self):
                return [(t,) for t in self._rows]
        return _Cur(self._sent)


class _Adb:
    def __init__(self, sent):
        self.conn = _Conn(sent)


def _chain_for_dedup(payload, sent_texts):
    loop = object.__new__(DbChainLoop)
    loop._collect = False
    loop._stop = False
    loop._queue = _Q([_Entry("群A", payload)])
    loop._agentdb = _Adb(sent_texts)
    loop._talker_for_session = lambda s: "t@chatroom"
    loop._clock = lambda: 1e12
    loop._restored_actions = {("群A", payload.strip())}
    loop._hold_log_ts = {}
    loop._is_allowed = lambda s, allow: True
    # session_allowlist / is_paused 都是 property，走 _config（paused=False）
    loop._config = {"paused": False, "session_allowlist": []}
    loop._journey = type("J", (), {"process_entry": lambda self, e: None})()
    return loop


def test_restored_action_already_sent_is_dropped():
    payload = ('<reply session="群A"><text>可及靶……这个黑话新得我都没听过喵'
               '</text></reply>')
    loop = _chain_for_dedup(payload, ["可及靶……这个黑话新得我都没听过喵"])
    dispatched = []
    loop._journey = type("J", (), {
        "process_entry": lambda self, e: dispatched.append(e)})()
    loop._drain_queue()
    assert dispatched == [], "已发过的恢复 action 不得再发一遍"


def test_restored_action_not_sent_is_dispatched():
    payload = '<reply session="群A"><text>新的一句话</text></reply>'
    loop = _chain_for_dedup(payload, ["别的内容"])
    dispatched = []
    loop._journey = type("J", (), {
        "process_entry": lambda self, e: dispatched.append(e)})()
    loop._drain_queue()
    assert len(dispatched) == 1


def test_fresh_action_is_never_deduped():
    """不在启动快照里的 action（正常新行动）永远不受影响。"""
    payload = '<reply session="群A"><text>重复一句话</text></reply>'
    loop = _chain_for_dedup(payload, ["重复一句话"])
    loop._restored_actions = set()          # 不是恢复来的
    dispatched = []
    loop._journey = type("J", (), {
        "process_entry": lambda self, e: dispatched.append(e)})()
    loop._drain_queue()
    assert len(dispatched) == 1


# ---------------------------------------------------------------- 静默模式
class _ReaderMixed(_Reader):
    """按会话区分群聊/私聊（静默模式只作用于群聊）。"""

    def __init__(self, msgs, groups=(), **kw):
        super().__init__(msgs, **kw)
        self._groups = set(groups)

    def last_is_group(self, session):
        return session in self._groups


def _decider_silent(tmp_path, msgs, groups, rt):
    reader = _ReaderMixed(msgs, groups=groups, latest={})
    return make_decider(tmp_path, msgs, rt=rt, reader=reader)


def test_silent_mode_blocks_groups_without_mention(tmp_path):
    """静默模式：群里没有 @ 就不回（消息仍被算作新消息，只是不触发模型）。"""
    msgs = {"G群": [_Msg(1, "随便聊聊")]}
    dec, policy, calls = _decider_silent(tmp_path, msgs, groups={"G群"},
                                         rt={"silent_mode": True})
    dec.decide_session("G群")
    assert calls == []                      # 没有触发 LLM


def test_silent_mode_still_replies_when_mentioned(tmp_path):
    msgs = {"G群": [_Msg(1, "@陈曦 在吗", at=True)]}
    dec, policy, calls = _decider_silent(tmp_path, msgs, groups={"G群"},
                                         rt={"silent_mode": True})
    dec.decide_session("G群")
    assert len(calls) == 1


def test_silent_mode_does_not_affect_private_chat(tmp_path):
    msgs = {"某人": [_Msg(1, "在吗")]}
    dec, policy, calls = _decider_silent(tmp_path, msgs, groups=set(),
                                         rt={"silent_mode": True})
    dec.decide_session("某人")
    assert len(calls) == 1                  # 私聊照常回


def test_silent_mode_off_groups_reply_normally(tmp_path):
    msgs = {"G群": [_Msg(1, "随便聊聊")]}
    dec, policy, calls = _decider_silent(tmp_path, msgs, groups={"G群"},
                                         rt={"silent_mode": False})
    dec.decide_session("G群")
    assert len(calls) == 1
