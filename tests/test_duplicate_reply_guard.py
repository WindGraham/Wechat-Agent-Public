# -*- coding: utf-8 -*-
"""tests/test_duplicate_reply_guard.py — 重启后重复回复的三层防护。

2026-09-09 现场事故（用户报告"一样的句子重复回复了好几遍"）：
  1. SIGTERM 把"在途条目"重排回队列，那条正文其实已经发出去了 → 重启后
     '撤退保平安哈哈' / '这门课是真的硬…' / '嘿嘿，lsf这名儿我可记牢啦'
     各重发一次；
  2. 模型在历史窗口里看到早已答过的 @（#26729），每条新消息都重答一遍
     （实测被答 6 次）——因为"已回复"只按本轮新消息登记，答历史里的 @
     根本没有登记点。

本文件测三层防护，全程离线：
  A. 发送层：BundleSender 按**单条正文**判重（进程内缓存 + 注入的持久化判定）；
  B. 决策层：已回复 seq 标注（prompt 打 [已回]）+ ref 全命中已回复 → 丢弃块；
  C. 队列层：reinsert 不覆盖同会话更新条目（新行动不许丢）。
"""

import json
import os
import sqlite3
import sys

import pytest

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from src.decision.policy.rules import Policy, RepliedMentionStore
from src.decision.prompt.builder import ContextBuilder
from src.interaction.dbchain.agentdb import AgentDB
from src.interaction.dbchain.prompt_fmt import format_history
from src.interaction.loop.unified_queue import (
    QueueEntry, UnifiedQueue, cap_payload)
from src.interaction.sender.bundle_sender import BundleSender

TALKER = "10000000002@chatroom"


# ---------------------------------------------------------------- 假对象
class _Msg:
    """dbchain 行替身（builder.is_dbchain_rows 认 kind/talker/img_idx）。"""

    def __init__(self, seq, text="", sender="某人", mine=False, at=False,
                 ts=0, kind="text"):
        self.seq = seq
        self.text = text
        self.content = text
        self.sender = sender
        self.is_mine = mine
        self.kind = kind
        self.talker = TALKER
        self.img_idx = 0
        self.mentions = ["陈曦"] if at else []
        self.ts = ts
        self.ts_hint = ts
        self.content_type = "text"
        self.extra = {}

    @property
    def at_me(self):
        return bool(self.mentions)


class _Result:
    """ActionResult 替身（nav 要 success，decider 要 ok）。"""

    def __init__(self, success=True):
        self.success = success
        self.ok = success
        self.error = None
        self.retryable = False


class _Nav:
    def enter_session(self, s):
        return _Result()


class _Sender:
    def __init__(self):
        self.sent = []

    def send(self, session, text):
        self.sent.append((session, text))


class _Tools:
    class _Dev:
        pass

    dev = _Dev()


def _bs(guard=None):
    bs = BundleSender(_Sender(), _Nav(), _Tools())
    bs._sleep = lambda s: None
    bs._rand = lambda a, b: a
    if guard is not None:
        bs.set_sent_guard(guard)
    return bs


# ================================================================ A 发送层
def test_sender_skips_text_already_sent_in_db():
    """注入的持久化判重命中 → 该条正文不再发（重启后在途重排的主场景）。"""
    bs = _bs(guard=lambda session, text: text == "撤退保平安哈哈")
    r = bs.submit_bundle("群A", '<reply session="群A">'
                                 '<text>撤退保平安哈哈</text></reply>')
    assert r.ok
    assert bs._sender.sent == [], "已发过的正文不得重发"


def test_sender_sends_other_texts_in_same_block():
    """同一块里只有重复的那条被剔除，其余照发。"""
    bs = _bs(guard=lambda session, text: text == "撤退保平安哈哈")
    bs.submit_bundle("群A", '<reply session="群A">'
                           '<text>撤退保平安哈哈</text>'
                           '<text>这门课是真的硬，躲过一劫偷着乐吧</text>'
                           '</reply>')
    assert [t for _, t in bs._sender.sent] == ["这门课是真的硬，躲过一劫偷着乐吧"]


def test_sender_inprocess_cache_blocks_second_send():
    """同进程内连发两次同一正文：第二次被进程内缓存拦住。"""
    bs = _bs()
    xml = '<reply session="群A"><text>同一句话重复说</text></reply>'
    bs.submit_bundle("群A", xml)
    bs.submit_bundle("群A", xml)
    assert len(bs._sender.sent) == 1


def test_sender_all_dupe_returns_ok_not_error():
    """整块都是重复内容 → ok（别让上层重排队列再发一遍），不是失败。"""
    bs = _bs(guard=lambda session, text: True)
    r = bs.submit_bundle("群A", '<reply session="群A"><text>重复的正文</text>'
                                '</reply>')
    assert r.ok, "全重复不是失败（失败会触发重排队列）"
    assert bs._sender.sent == []


def test_sender_guard_exception_does_not_block():
    """判重查询炸了 → 按"没发过"处理（宁多发不丢）。"""
    def boom(session, text):
        raise RuntimeError("db down")

    bs = _bs(guard=boom)
    bs.submit_bundle("群A", '<reply session="群A"><text>照常发出去</text></reply>')
    assert [t for _, t in bs._sender.sent] == ["照常发出去"]


def test_sender_short_text_not_deduped():
    """过短的正文（"嗯"）不判重，避免误伤正常对话。"""
    bs = _bs(guard=lambda session, text: True)
    bs.submit_bundle("群A", '<reply session="群A"><text>嗯</text></reply>')
    assert [t for _, t in bs._sender.sent] == ["嗯"]


# ================================================================ B 决策层
def test_store_seq_roundtrip(tmp_path):
    path = str(tmp_path / "replied_mentions.json")
    store = RepliedMentionStore(path=path)
    assert store.mark_replied_seq(TALKER, 26729) is True
    assert store.mark_replied_seq(TALKER, 26729) is False, "重复登记返回 False"
    assert store.is_replied_seq(TALKER, 26729) is True
    assert store.is_replied_seq(TALKER, 26730) is False
    assert store.replied_seq_set(TALKER) == {26729}
    # 持久化 + 旧哈希口径共存
    again = RepliedMentionStore(path=path)
    assert again.replied_seq_set(TALKER) == {26729}
    assert store.mark_replied_seq(TALKER, 0) is False, "seq<=0 不登记"


def test_store_legacy_hash_entries_still_work(tmp_path):
    """旧文件是 {session: [16位哈希]}，新增 seq 键不得破坏旧口径。"""
    path = str(tmp_path / "replied_mentions.json")
    store = RepliedMentionStore(path=path)
    store.mark_replied(TALKER, "某人", "你还有更新memory的能力吗")
    assert store.is_replied(TALKER, "某人", "你还有更新memory的能力吗") is True
    assert store.replied_seq_set(TALKER) == set()


def test_policy_marks_and_checks_seq(tmp_path):
    pol = Policy(owner="主人", owner_nick="陈曦",
                 store=RepliedMentionStore(path=str(tmp_path / "r.json")))
    m = _Msg(26729, "@陈曦 你还有更新memory的能力吗", at=True)
    assert pol.is_replied_msg(TALKER, m) is False
    assert pol.unreplied_mentions(TALKER, [m]) == [m]
    pol.mark_replied(TALKER, m)
    assert pol.is_replied_msg(TALKER, m) is True
    assert pol.unreplied_mentions(TALKER, [m]) == []


def test_format_history_marks_replied_rows():
    rows = [_Msg(26729, "@陈曦 问个事", at=True), _Msg(26730, "新的一句")]
    out = format_history(rows, "群", TALKER, max_rows=0,
                         replied_seqs={26729})
    assert "[已回] [@我] #26729" in out
    assert "[已回] #26730" not in out


def test_format_history_default_output_unchanged():
    """replied_seqs 缺省 → 输出与旧版逐字节一致（compat 契约）。"""
    rows = [_Msg(26729, "@陈曦 问个事", at=True)]
    assert format_history(rows, "群", TALKER, max_rows=0) == \
        format_history(rows, "群", TALKER, max_rows=0, replied_seqs=None)


def test_render_new_messages_marks_replied():
    rows = [_Msg(1, "@陈曦 问个事", at=True)]
    out = ContextBuilder.render_new_messages(rows, replied_seqs={1})
    assert out.startswith("[已回] [@我] m1")


def test_build_injects_replied_marker_into_prompt():
    b = ContextBuilder()
    msgs = b.build("群", True, "新消息", [_Msg(26729, "@陈曦 问个事", at=True)],
                   [_Msg(26730, "新消息一条")], talker=TALKER,
                   replied_seqs={26729})
    user = msgs[-1]["content"]
    assert "[已回]" in user, "prompt 必须告诉模型哪条已经回过"


def _decider(tmp_path, submitted, policy, output="<reply session='群' "
             "ref='m26729'><text>重复答案</text></reply>"):
    from src.decision.proxy.decider import Decider
    import threading

    class _Providers:
        def session_options(self, session):
            return {"include_memory": False, "include_history": True,
                    "goal": "", "mention_only": False}

        def provider_for(self, session):
            return self._p

        def mm_provider(self):
            return None

        def note_cache(self, p):
            pass

        _p = type("P", (), {
            "chat_full": staticmethod(lambda msgs: (output, "")),
            "chat": staticmethod(lambda msgs: output),
            "model": "stub", "cache_stats": staticmethod(lambda: {})})()

    class _Builder:
        def build(self, *a, **kw):
            return [{"role": "system", "content": "s"},
                    {"role": "user", "content": "u"}]

        def render_attachments(self, *a, **kw):
            return ""

    class _Reader:
        def last_is_group(self, s):
            return True

        def resolve_talker(self, s):
            return TALKER

        def get_new_since(self, s, last):
            return []

        def get_context(self, s, n=200):
            return [_Msg(26729, "@陈曦 问个事", at=True, ts=1e12)]

        def known_sessions(self, limit=15):
            return []

    class _Ledger:
        def running_for(self, s):
            return []

    def _submit(session, xml):
        submitted.append(xml)
        return _Result(True)

    dec = Decider(
        reader=_Reader(), submit_bundle=_submit,
        builder=_Builder(), policy=policy, media=None, ledger=_Ledger(),
        providers=_Providers(), memory_svc=None, tools=None, cli=None,
        search_feedback={}, clock=lambda: 1e12,
        rt=lambda k, d=None: d, sem=threading.Semaphore(1),
        session_lock_fn=lambda s: threading.RLock(),
        push_event=lambda *a, **kw: None,
        journal_fn=lambda *a, **kw: None, clip_fn=lambda s, n=100: s,
        watermarks_path=str(tmp_path / "wm.json"))
    return dec


def test_decider_drops_reply_block_targeting_replied_message(tmp_path):
    """模型无视 [已回] 标注、仍 ref 到已回复的消息 → 硬闸门丢弃该块。"""
    policy = Policy(owner="主人", owner_nick="陈曦",
                    store=RepliedMentionStore(path=str(tmp_path / "r.json")))
    policy.mark_replied(TALKER, _Msg(26729, "@陈曦 问个事", at=True))
    submitted = []
    dec = _decider(tmp_path, submitted, policy)
    ok = dec._llm_loop("群", True, "新消息",
                       [_Msg(26729, "@陈曦 问个事", at=True, ts=1e12)], [],
                       talker=TALKER)
    assert submitted == [], "已回复的消息不得再答一遍"
    assert ok is False


def test_decider_marks_answered_target_without_ref(tmp_path):
    """模型没写 ref 也要登记"答的是哪条"，否则那条 @ 永远被重答。"""
    policy = Policy(owner="主人", owner_nick="陈曦",
                    store=RepliedMentionStore(path=str(tmp_path / "r.json")))
    submitted = []
    dec = _decider(tmp_path, submitted, policy,
                   output="<reply session='群'><text>没有 ref 的回复</text></reply>")
    new = [_Msg(26730, "@陈曦 又问一次", at=True, ts=1e12)]
    dec._llm_loop("群", True, "新消息", [], new, talker=TALKER)
    assert len(submitted) == 1
    assert policy.is_replied_msg(TALKER, new[0]) is True, \
        "回复后必须按 seq 登记，否则下一轮还会重答"


# ================================================================ C 队列层
def test_reinsert_does_not_clobber_newer_action():
    q = UnifiedQueue(snapshot_path=None)
    fresh = q.push_action("群A", '<reply session="群A"><text>新行动</text></reply>')
    stale = QueueEntry(kind="action", session="群A", payload=
                       '<reply session="群A"><text>在途旧行动</text></reply>')
    q.reinsert(stale)
    got = q.snapshot()
    assert len(got) == 1
    assert "新行动" in got[0].payload, "新行动被旧条目覆盖 = 行动丢失"
    assert "在途旧行动" in got[0].payload, "在途正文也必须保留（正文级判重兜底）"


def test_reinsert_same_object_keeps_position():
    q = UnifiedQueue(snapshot_path=None)
    e = q.push_action("群A", '<reply session="群A"><text>甲</text></reply>')
    q.reinsert(e)
    got = q.snapshot()
    assert len(got) == 1 and got[0].payload.count("甲") == 1


# ================================================================ AgentDB 判重
def _agentdb(tmp_path):
    db = AgentDB(str(tmp_path / "agent.db"))
    db.conn.execute(
        "INSERT OR REPLACE INTO sessions(talker,name,kind,msg_cursor)"
        " VALUES(?,?,?,?)", (TALKER, "群A", "chatroom", 10))
    db.conn.execute(
        "INSERT INTO messages(talker,seq,wx_msg_id,ts,is_mine,kind,text)"
        " VALUES(?,?,?,?,?,?,?)",
        (TALKER, 10, 1001, 1788941446324, 1, "text", "撤退保平安哈哈"))
    db.conn.commit()
    return db


def test_agentdb_talker_for_name(tmp_path):
    db = _agentdb(tmp_path)
    assert db.talker_for_name("群A") == TALKER
    assert db.talker_for_name(TALKER) == TALKER
    assert db.talker_for_name("不存在") == ""


def test_agentdb_sent_text_recently(tmp_path):
    db = _agentdb(tmp_path)
    now = 1788941500000
    assert db.sent_text_recently(TALKER, "撤退保平安哈哈", now - 900_000) is True
    assert db.sent_text_recently(TALKER, "撤退保平安哈哈", now + 10) is False
    assert db.sent_text_recently(TALKER, "别的正文", 0) is False


# ================================================================ 入队堆积上限
def _reply(text, session="群A"):
    return f'<reply session="{session}"><text>{text}</text></reply>'


def test_cap_payload_keeps_newest_blocks():
    payload = "".join(_reply(f"第{i}句") for i in range(1, 6))
    out = cap_payload(payload, max_blocks=3)
    assert "第1句" not in out and "第2句" not in out
    assert out.count("<reply") == 3
    assert "第5句" in out and "第3句" in out


def test_cap_payload_noop_below_limit():
    payload = _reply("一") + _reply("二")
    assert cap_payload(payload) == payload
    assert cap_payload("") == ""


def test_push_action_caps_accumulated_payload():
    """同会话反复 push 不得让一条行动堆到 21 条正文（现场实测）。"""
    q = UnifiedQueue(snapshot_path=None)
    for i in range(1, 8):
        q.push_action("群A", _reply(f"第{i}句"))
    entry = q.snapshot()[0]
    assert entry.payload.count("<reply") == 3, entry.payload
    assert "第7句" in entry.payload, "必须保留最新的"


def test_prune_sent_drops_fully_sent_blocks():
    bs = _bs(guard=lambda session, text: text == "已经发过的")
    payload = _reply("已经发过的") + _reply("还没发的")
    out = bs.prune_sent("群A", payload)
    assert "已经发过的" not in out
    assert "还没发的" in out


def test_prune_sent_returns_empty_when_all_sent():
    """整条都在库里 → 空串（SIGTERM 时据此判定"不用重排"）。"""
    bs = _bs(guard=lambda session, text: True)
    assert bs.prune_sent("群A", _reply("第一句") + _reply("第二句")) == ""


def test_prune_sent_keeps_unparseable_block():
    bs = _bs(guard=lambda session, text: True)
    out = bs.prune_sent("群A", "<reply><text>坏块没闭合")
    assert out == "<reply><text>坏块没闭合" or out == ""


# ================================================================ 引用自动注入
def test_auto_quote_injected_for_history_seq_ref(tmp_path):
    """模型写 ref="m<seq>"（照抄历史行号）也要能注入引用。

    实测 flash 系模型自带 <quote> 比例 0%，引用只能靠系统注入。
    """
    policy = Policy(owner="主人", owner_nick="陈曦",
                    store=RepliedMentionStore(path=str(tmp_path / "r.json")))
    submitted = []
    dec = _decider(tmp_path, submitted, policy,
                   output="<reply session='群' ref='m26729'>"
                          "<text>回一句</text></reply>")
    dec._llm_loop("群", True, "新消息",
                  [_Msg(26729, "@陈曦 问个事", at=True, ts=1e12)], [],
                  talker=TALKER)
    assert len(submitted) == 1
    assert "<quote" in submitted[0], submitted[0]


def test_auto_quote_injected_without_ref_when_at_triggered(tmp_path):
    """块没有 ref、但本轮由 @我 触发 → 引用那条 @我 消息。"""
    policy = Policy(owner="主人", owner_nick="陈曦",
                    store=RepliedMentionStore(path=str(tmp_path / "r.json")))
    submitted = []
    dec = _decider(tmp_path, submitted, policy,
                   output="<reply session='群'><text>没写 ref 的回话</text></reply>")
    dec._llm_loop("群", True, "有人@我", [],
                  [_Msg(26730, "@陈曦 再问一次", at=True, ts=1e12)],
                  talker=TALKER)
    assert len(submitted) == 1 and "<quote" in submitted[0]


def test_no_quote_when_nothing_at_me(tmp_path):
    """窗口里没有 @我 → 不注入引用（避免无脑引用刷屏）。"""
    policy = Policy(owner="主人", owner_nick="陈曦",
                    store=RepliedMentionStore(path=str(tmp_path / "r.json")))
    submitted = []
    dec = _decider(tmp_path, submitted, policy,
                   output="<reply session='群'><text>随口接一句</text></reply>")
    dec._llm_loop("群", True, "新消息", [],
                  [_Msg(26731, "今天天气不错", at=False, ts=1e12)],
                  talker=TALKER)
    assert len(submitted) == 1 and "<quote" not in submitted[0]


def test_model_quote_preserved(tmp_path):
    """模型自己写了 <quote> → 不覆盖、不重复注入。"""
    policy = Policy(owner="主人", owner_nick="陈曦",
                    store=RepliedMentionStore(path=str(tmp_path / "r.json")))
    submitted = []
    dec = _decider(tmp_path, submitted, policy,
                   output='<reply session="群" ref="m26729">'
                          '<quote match="问个事"/><text>自己带的引用</text></reply>')
    dec._llm_loop("群", True, "有人@我", [],
                  [_Msg(26729, "@陈曦 问个事", at=True, ts=1e12)],
                  talker=TALKER)
    assert len(submitted) == 1
    assert submitted[0].count("<quote") == 1, submitted[0]


# ================================================================ 重启恢复超龄丢弃
def test_restore_drops_stale_actions(tmp_path):
    """重启恢复时超龄行动直接丢弃（只回启动后的新消息）。"""
    import time as _t
    snap = tmp_path / "queue.json"
    now = _t.time()
    snap.write_text(json.dumps([
        {"kind": "action", "session": "旧群", "ts": now - 3600,
         "payload": _reply("一小时前的回复")},
        {"kind": "action", "session": "新群", "ts": now - 10,
         "payload": _reply("十秒前的回复")},
        {"kind": "notify", "session": "通知群", "ts": now - 3600},
    ], ensure_ascii=False), encoding="utf-8")
    q = UnifiedQueue(snapshot_path=str(snap))
    n = q.restore(max_age_s=1800)
    sessions = {e.session for e in q.snapshot()}
    assert "旧群" not in sessions, "超龄行动必须丢弃"
    assert "新群" in sessions
    assert "通知群" in sessions, "notify 不受超龄影响（由 dbchain 层决定去向）"
    assert n == 2


def test_restore_without_max_age_keeps_everything(tmp_path):
    import time as _t
    snap = tmp_path / "queue.json"
    snap.write_text(json.dumps([
        {"kind": "action", "session": "旧群", "ts": _t.time() - 99999,
         "payload": _reply("很久以前的回复")}], ensure_ascii=False),
        encoding="utf-8")
    q = UnifiedQueue(snapshot_path=str(snap))
    assert q.restore() == 1
    assert len(q.snapshot()) == 1


# ================================================================ 同文不同条
def test_same_text_different_seq_is_not_treated_replied(tmp_path):
    """同一人把同样的话说两次：第二次必须还能回（哈希撞键回归）。

    2026-09-09 实测：主人 17:37:32 发「@陈曦」(seq 13808，已回)、
    17:49:55 又发一模一样的「@陈曦」(seq 13816) → 旧逻辑按哈希判"已回过"，
    主人的 @ 被重复闸门拦掉，三次都没回。
    """
    pol = Policy(owner="主人", owner_nick="陈曦",
                 store=RepliedMentionStore(path=str(tmp_path / "r.json")))
    first = _Msg(13808, "@陈曦", sender="主人", at=True)
    second = _Msg(13816, "@陈曦", sender="主人", at=True)
    pol.mark_replied(TALKER, first)
    assert pol.is_replied_msg(TALKER, first) is True
    assert pol.is_replied_msg(TALKER, second) is False, "同文不同条不能被判已回"
    assert pol.unreplied_mentions(TALKER, [second]) == [second]


def test_legacy_rows_still_use_hash(tmp_path):
    """旧链路行没有 seq，仍按哈希判（行为不变）。"""
    pol = Policy(owner="主人", owner_nick="陈曦",
                 store=RepliedMentionStore(path=str(tmp_path / "r.json")))
    legacy = {"sender": "主人", "content": "@陈曦 在吗", "is_mine": False,
              "mentions": ["陈曦"]}
    assert pol.is_replied_msg("示例群J", legacy) is False
    pol.mark_replied("示例群J", legacy)
    assert pol.is_replied_msg("示例群J", legacy) is True


# ================================================================ 会话让位公平性
def _journey_with_queue(actions, max_groups=3):
    """构造只测"连续组数上限 + 让位"的 JourneyManager（假 reader/nav/sender）。"""
    from src.interaction.loop.journey import JourneyManager
    from src.interaction.loop.unified_queue import UnifiedQueue

    q = UnifiedQueue(snapshot_path=None)
    for session, payload in actions:
        q.push_action(session, payload)

    class _Nav:
        def enter_session(self, s):
            return type("R", (), {"success": True, "error": None})()

        def back_to_home(self):
            pass

    class _Reader:
        def sync_session(self, *a, **k):
            return None

    class _RT:
        def get(self, k, d=None):
            return max_groups if k == "journey_max_groups_per_visit" else d

    j = JourneyManager(q, _Reader(), None, _Nav(), config=_RT(),
                       sync_enabled=False)
    executed = []
    j._detect_is_group = lambda s, t="": True
    j._execute_actions = lambda s, e: (executed.append((s, e.payload)),
                                       True)[1]
    j._safe_back_home = lambda s: None
    j._scroll_to_latest_safe = lambda s: None
    return j, q, executed


def _qreply(text, session):
    return f'<reply session="{session}"><text>{text}</text></reply>'


def test_visit_caps_consecutive_groups():
    """一个会话一次最多连续 3 组（1 组 = 一个 action 包，不是一句话）。

    同会话的新行动由"执行期间决策层再入队"产生（queue 对同会话是合并，
    所以只能这样构造 follow-up）。
    """
    j, q, executed = _journey_with_queue([("A", _qreply("第1句", "A"))])

    def exec_actions(session, entry):
        executed.append((session, entry.payload))
        if len(executed) < 8:       # 一直有新行动，考验上限
            q.push_action(session, _qreply(f"第{len(executed) + 1}句", session))
        return True

    j._execute_actions = exec_actions
    j.process_entry(q.pop_next())
    assert len(executed) == 3, f"应只处理 3 组，实际 {len(executed)}"
    assert q.pending_sessions() == {"A"}, "剩余行动必须留在队列"


def test_visit_yields_when_others_wait():
    """其他会话有行动：处理满 3 组就让位，B 的条目一条没动。"""
    j, q, executed = _journey_with_queue(
        [("A", _qreply("a1", "A")), ("B", _qreply("b1", "B"))])

    def exec_actions(session, entry):
        executed.append((session, entry.payload))
        if len(executed) < 8:
            q.push_action(session, _qreply(f"a{len(executed) + 1}", session))
        return True

    j._execute_actions = exec_actions
    j.process_entry(q.pop_next())
    assert len(executed) == 3
    assert q.pending_sessions() == {"A", "B"}, "A 剩余行动 + B 未动"


def test_visit_config_defaults_to_three():
    from src.interaction.loop.journey import MAX_GROUPS_PER_VISIT
    assert MAX_GROUPS_PER_VISIT == 3


def test_queue_pending_sessions():
    from src.interaction.loop.unified_queue import UnifiedQueue
    q = UnifiedQueue(snapshot_path=None)
    q.push_action("A", _qreply("x", "A"))
    q.push_action("B", _qreply("y", "B"))
    assert q.pending_sessions() == {"A", "B"}
