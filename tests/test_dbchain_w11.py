# -*- coding: utf-8 -*-
"""test_dbchain_w11.py — R4 执行层审查修复单测（W11：chain.py + main.py）。

覆盖（全 fake，不触真机 / 不碰生产 DB）：
  1. [P1 硬伤] time.sleep 单参：initial_sync 重试 + 主循环 poll 间隔
     两处都曾 `self._sleep(*2元组)` → TypeError（在 except 内抛出，run() 崩）
  2. [P0] allowlist 语义：talker ↔ 显示名双向命中（白名单配显示名不再挂死）
  3. [P1] collect 模式丢弃 action/friend（只采集不回话）
  4. [P1] 重同步指数退避 + 冷却 ≥10min + _resyncing 标志
  5. [P2] 重同步成功后重载 identity（名字/四元组快照跟随）
  6. [P2] 重启恢复（queue.restore）的 notify 条目补发一次 LogUpdated
  7. [P3] 主循环 sleep 分段：stop() 延迟不再等于 poll_interval
  8. [P3] paused 下 friend 与旧链路一致丢弃
  9. [P3] interaction_mode 启动期固化（按实际 loop 类型判定）
 10. reader 接线：dbchain → AgentDBReader（契约探测两路：静态检查 + fake reader）
 11. harvest 周期钩子（fake agentdb 统计调用次数）
"""
import json
import logging
import os
import sys
import threading
import time
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import src.main as main_mod
from src.interaction.dbchain.chain import (
    DbChainLoop, HARVEST_LIMIT, RESYNC_BACKOFF_BASE, RESYNC_COOLDOWN_S,
    STOP_CHECK_GRANULARITY,
)
from src.interaction.loop.unified_queue import UnifiedQueue
from src.shared.types import LogUpdated

MAIN_PY = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(
    __file__))), "src", "main.py")


def _main_src():
    with open(MAIN_PY, encoding="utf-8") as f:
        return f.read()


def _raiser(exc):
    def _f(*_a, **_k):
        raise exc
    return _f


# ================================================================ fakes
class FakeDev:
    def wake_and_dim(self):
        pass

    def restore_screen(self):
        pass


class FakeTools:
    def __init__(self):
        self.dev = FakeDev()


class FakeMirror:
    def __init__(self, mirror_path="", device=None, acct_dir=""):
        self.mirror_path = mirror_path
        self.device = device
        self.acct_dir = acct_dir
        self.initial_sync_calls = 0
        self.close_calls = 0

    def initial_sync(self):
        self.initial_sync_calls += 1

    def poll_once(self):
        return []

    def close(self):
        self.close_calls += 1


class FakeIngest:
    def __init__(self, agentdb=None, identity=None):
        self.poll_calls = 0
        self.on_log_updated = None      # DbChainLoop 构造时注入桥接回调
        self.identity = identity
        self.agentdb = agentdb

    def poll_once(self):
        self.poll_calls += 1
        return {"polled": 0, "inserted": 0, "sessions": []}


class FakeJourney:
    def __init__(self):
        self.processed = []
        self.current_entry = None

    def process_entry(self, entry):
        self.processed.append(entry)
        return True


class FakeConfig:
    def __init__(self, **kv):
        self._kv = kv

    def get(self, key, default=None):
        return self._kv.get(key, default)


class _Cursor:
    def __init__(self, rows):
        self._rows = list(rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _Conn:
    """极简只读 conn：只支持 chain.py / main.py 探测用到的两条 SELECT。"""

    def __init__(self, sessions):
        # sessions: [{"talker":..., "name":..., "msg_cursor":...}]
        self._sessions = list(sessions)

    def execute(self, sql, params=()):
        if "msg_cursor DESC" in sql:
            rows = sorted(self._sessions,
                          key=lambda r: -(r.get("msg_cursor") or 0))
            limit = int(params[0]) if params else len(rows)
            return _Cursor(rows[:limit])
        if "WHERE name=?" in sql:
            return _Cursor([r for r in self._sessions
                            if r.get("name") == params[0]])
        if "WHERE talker=?" in sql:
            return _Cursor([r for r in self._sessions
                            if r.get("talker") == params[0]])
        return _Cursor([])


class FakeAgentDB:
    """记录 harvest/sync_identity 调用；提供 allowlist 翻译用的最小查询面。"""

    def __init__(self, path="", names=None, cursors=None, sessions=None):
        self.path = path
        self.names = dict(names or {})          # talker → 显示名
        self.cursors = dict(cursors or {})      # talker → seq 水位
        self.session_rows = {s["talker"] for s in (sessions or [])}
        self.conn = _Conn(sessions or [])
        self.harvest_calls = []
        self.harvest_result = {"total": 0, "ok": 0, "missing": 0, "errors": 0}
        self.harvest_error = None
        self.sync_identity_calls = []

    def session_name(self, talker):
        return self.names.get(talker, "")

    def session_kind(self, talker):
        return "chatroom" if talker in self.session_rows else ""

    def get_seq_cursor(self, talker):
        return self.cursors.get(talker, 0)

    def sync_identity(self, identity):
        self.sync_identity_calls.append(identity)
        return {"users": 0, "chatrooms": 0, "members": 0, "sessions": 0}

    def harvest_thumbs(self, adb, acct_dir, limit=0, workspace=""):
        self.harvest_calls.append({"adb": adb, "acct_dir": acct_dir,
                                   "limit": limit, "workspace": workspace})
        if self.harvest_error is not None:
            raise self.harvest_error
        return dict(self.harvest_result)


class FakeIdentity:
    def __init__(self):
        self.loaded = []

    def load(self, path):
        self.loaded.append(path)


def _queue(tmp_path, name="queue.json"):
    return UnifiedQueue(snapshot_path=str(tmp_path / name))


def _loop(queue, config=None, mirror=None, ingest=None, journey=None,
          agentdb=None, collect=False):
    mirror = mirror if mirror is not None else FakeMirror()
    ingest = ingest if ingest is not None else FakeIngest(agentdb=agentdb)
    journey = journey if journey is not None else FakeJourney()
    loop = DbChainLoop(mirror=mirror, ingest=ingest, queue=queue,
                       journey=journey, tools=FakeTools(), config=config,
                       agentdb=agentdb, collect=collect)
    return loop, mirror, ingest, journey


# ================================================================ 1. time.sleep 单参
class TestSleepSingleArg:
    def test_initial_sync_retry_sleep_takes_one_positional_arg(self, tmp_path):
        """[P1] 旧 199 行 `self._sleep(*INITIAL_SYNC_RETRY_DELAY)` 必抛
        TypeError；修后每次调用只传 1 个位置参数。"""
        loop, mirror, ingest, _j = _loop(_queue(tmp_path))
        calls = []

        def rec_sleep(*a, **k):
            calls.append((a, k))

        loop._sleep = rec_sleep
        loop._rand = lambda a, b: 1.5
        mirror.initial_sync = _raiser(OSError("device offline"))
        with pytest.raises(RuntimeError):
            loop.run(once=True)
        assert len(calls) == 2                      # 3 次尝试 → 2 次等待
        assert all(len(a) == 1 and not k for a, k in calls)
        assert [a[0] for a, _ in calls] == [1.5, 1.5]
        assert ingest.poll_calls == 0               # sync 失败不进 poll

    def test_initial_sync_retry_with_real_time_sleep(self, tmp_path):
        """[P1] 不 stub _sleep（真 time.sleep）：旧实现在此必抛 TypeError。"""
        loop, mirror, _i, _j = _loop(_queue(tmp_path))
        assert loop._sleep is time.sleep
        loop._rand = lambda a, b: 0.0               # 真 sleep(0.0)，不真等
        n = {"c": 0}

        def flaky():
            n["c"] += 1
            if n["c"] < 3:
                raise OSError("device offline")

        mirror.initial_sync = flaky
        loop.run(once=True)                         # 旧实现：TypeError
        assert n["c"] == 3

    def test_main_loop_poll_sleep_takes_one_positional_arg(self, tmp_path):
        """[P1] 旧 241 行 `self._sleep(*self.poll_interval)` 同款硬伤
        （poll_interval 是 2 元组）——主循环路径也会崩。"""
        loop, _m, _i, _j = _loop(_queue(tmp_path))
        calls = []
        rand_args = []

        def rec_sleep(d):
            calls.append(d)
            loop._stop = True

        def rec_rand(a, b):
            rand_args.append((a, b))
            return b

        loop._sleep = rec_sleep
        loop._rand = rec_rand
        loop._main_loop()
        assert rand_args == [(1.0, 2.0)]            # 抖动区间按 poll_interval
        assert calls == [STOP_CHECK_GRANULARITY]    # 单参 + 首段即停

    def test_scalar_poll_interval_normalized(self, tmp_path):
        """[P1] poll_interval 配成标量（如 1.5）→ 归一为 (v,v)，_rand 恒 2 参。"""
        loop, _m, _i, _j = _loop(_queue(tmp_path),
                                 config=FakeConfig(dbchain_poll_interval=1.5))
        assert loop.poll_interval == (1.5, 1.5)
        rand_args = []

        def rec_rand(a, b):
            rand_args.append((a, b))
            loop._stop = True
            return a

        loop._rand = rec_rand
        loop._sleep = lambda d: None
        loop._main_loop()
        assert rand_args == [(1.5, 1.5)]

    def test_main_loop_with_real_time_sleep(self, tmp_path):
        """[P1] 主循环真 time.sleep（_rand→0.0）不抛 TypeError。"""
        loop, _m, _i, _j = _loop(_queue(tmp_path))
        loop._rand = lambda a, b: 0.0
        orig = loop._poll_ingest

        def poll_then_stop():
            orig()
            loop._stop = True

        loop._poll_ingest = poll_then_stop
        loop._main_loop()                           # 旧实现：TypeError


# ================================================================ 2. allowlist 语义
class TestAllowlistAliases:
    def test_display_name_allowlist_matches_talker_entry(self, tmp_path):
        """[P0] 白名单配显示名（"示例群H"），队列条目 session 是 talker
        → 必须放行（旧实现永久挂起）。"""
        q = _queue(tmp_path)
        q.push_action("12345@chatroom", "<reply>hi</reply>")
        adb = FakeAgentDB(names={"12345@chatroom": "示例群H"},
                          sessions=[{"talker": "12345@chatroom",
                                     "name": "示例群H", "msg_cursor": 5}])
        loop, _m, _i, journey = _loop(
            q, config=FakeConfig(paused=False,
                                 session_allowlist=["示例群H"]),
            agentdb=adb)
        loop.run(once=True)
        assert [e.session for e in journey.processed] == ["12345@chatroom"]
        assert q.snapshot() == []

    def test_talker_allowlist_matches_display_name_entry(self, tmp_path):
        """[P0] 反向：白名单配 talker，条目 session 是显示名 → 也放行。"""
        q = _queue(tmp_path)
        q.push_action("示例群H", "<reply>hi</reply>")
        adb = FakeAgentDB(names={"12345@chatroom": "示例群H"},
                          sessions=[{"talker": "12345@chatroom",
                                     "name": "示例群H", "msg_cursor": 5}])
        loop, _m, _i, journey = _loop(
            q, config=FakeConfig(paused=False,
                                 session_allowlist=["12345@chatroom"]),
            agentdb=adb)
        loop.run(once=True)
        assert [e.session for e in journey.processed] == ["示例群H"]

    def test_non_whitelisted_action_still_held(self, tmp_path):
        """[P0] 非白名单 action 仍挂起（reinsert 不丢，不 dispatch）。"""
        q = _queue(tmp_path)
        q.push_action("999@chatroom", "<reply>hi</reply>")
        adb = FakeAgentDB(names={"999@chatroom": "其他群"},
                          sessions=[{"talker": "999@chatroom",
                                     "name": "其他群", "msg_cursor": 1}])
        loop, _m, _i, journey = _loop(
            q, config=FakeConfig(paused=False,
                                 session_allowlist=["示例群H"]),
            agentdb=adb)
        loop.run(once=True)
        assert journey.processed == []
        snap = q.snapshot()
        assert len(snap) == 1 and snap[0].session == "999@chatroom"

    def test_allowlist_without_agentdb_degrades_to_exact_match(self, tmp_path):
        """[P0] 无 agentdb（旧装配）→ 退化为原样比对，不抛。"""
        q = _queue(tmp_path)
        q.push_action("猫猫群", "<reply>hi</reply>")
        loop, _m, _i, journey = _loop(
            q, config=FakeConfig(paused=False, session_allowlist=["猫猫群"]))
        loop.run(once=True)
        assert [e.session for e in journey.processed] == ["猫猫群"]


# ================================================================ 3. collect
class TestCollectMode:
    def test_collect_drops_action_and_friend(self, tmp_path):
        """[P1] collect=True：action/friend 丢弃（不真发消息、不通过好友）。"""
        q = _queue(tmp_path)
        q.push_action("猫猫群", "<reply>hi</reply>")
        q.push_friend(source="probe")
        loop, _m, _i, journey = _loop(q, config=FakeConfig(paused=False),
                                      collect=True)
        loop.run(once=True)
        assert journey.processed == []
        assert q.snapshot() == []

    def test_collect_off_dispatches_action_and_friend(self, tmp_path):
        """[P1] collect=False（默认）行为不变：action/friend 照常进旅程。"""
        q = _queue(tmp_path)
        q.push_action("猫猫群", "<reply>hi</reply>")
        q.push_friend(source="probe")
        loop, _m, _i, journey = _loop(q, config=FakeConfig(paused=False))
        loop.run(once=True)
        assert sorted(e.kind for e in journey.processed) == ["action", "friend"]

    def test_main_passes_collect_to_dbchain_loop(self):
        """[P1] main.py：DbChainLoop(..., collect=collect)；assemble 里
        collect=not with_decision（= args.collect）。"""
        src = _main_src()
        assert "collect=collect," in src
        assert "collect=not with_decision" in src
        assert 'DbChainLoop(mirror, ingest, queue, journey, tools,' in src


# ================================================================ 4. 重同步退避/冷却
class TestResyncBackoff:
    def _failing(self, loop, ingest):
        ingest.poll_once = _raiser(OSError("boom"))
        clock = {"t": 1000.0}
        loop._clock = lambda: clock["t"]
        return clock

    def test_cooldown_blocks_second_resync(self, tmp_path):
        """[P1] 重同步成功后冷却期内不再重同步（旧实现成功也每轮可重拉）。"""
        loop, mirror, ingest, _j = _loop(_queue(tmp_path))
        clock = self._failing(loop, ingest)
        calls = []
        mirror.initial_sync = lambda: calls.append(clock["t"])
        for _ in range(3):
            loop._poll_ingest()
        assert len(calls) == 1
        assert loop._poll_failures == 0            # 成败都重置计数
        for _ in range(6):                         # 冷却期内继续失败
            loop._poll_ingest()
        assert len(calls) == 1                     # 不再每轮全量拉 166MB
        clock["t"] += RESYNC_COOLDOWN_S + 1
        for _ in range(3):
            loop._poll_ingest()
        assert len(calls) == 2

    def test_failure_enters_exponential_backoff(self, tmp_path):
        """[P1] 重同步失败 → 计数重置 + 退避 1→2→4；冷却内不再全量。"""
        loop, mirror, ingest, _j = _loop(_queue(tmp_path))
        clock = self._failing(loop, ingest)
        attempts = []
        mirror.initial_sync = lambda: attempts.append(clock["t"]) or \
            (_ for _ in ()).throw(OSError("sync boom"))
        for _ in range(3):
            loop._poll_ingest()
        assert len(attempts) == 1
        assert loop.resync_backoff == RESYNC_BACKOFF_BASE * 2
        assert loop._poll_failures == 0            # 失败也重置（旧实现保持 ≥3）
        for _ in range(6):
            loop._poll_ingest()
        assert len(attempts) == 1
        clock["t"] += RESYNC_COOLDOWN_S + 1
        for _ in range(3):
            loop._poll_ingest()
        assert len(attempts) == 2
        assert loop.resync_backoff == RESYNC_BACKOFF_BASE * 4

    def test_success_resets_backoff(self, tmp_path):
        """[P1] 重同步成功 → 退避复位到起点。"""
        loop, mirror, ingest, _j = _loop(_queue(tmp_path))
        clock = self._failing(loop, ingest)
        mirror.initial_sync = _raiser(OSError("sync boom"))
        for _ in range(3):
            loop._poll_ingest()
        assert loop.resync_backoff == RESYNC_BACKOFF_BASE * 2
        clock["t"] += RESYNC_COOLDOWN_S + 1
        mirror.initial_sync = lambda: None
        for _ in range(3):
            loop._poll_ingest()
        assert loop.resync_backoff == RESYNC_BACKOFF_BASE

    def test_is_resyncing_flag_exposed(self, tmp_path):
        """[P1] 重同步在途 _resyncing=True（locate/fetch 可查，别读半截库）。"""
        loop, mirror, _i, _j = _loop(_queue(tmp_path))
        seen = []

        def sync():
            seen.append(loop.is_resyncing)

        mirror.initial_sync = sync
        assert loop.is_resyncing is False
        assert loop._maybe_resync("test") is True
        assert seen == [True]
        assert loop.is_resyncing is False


# ================================================================ 5. 重同步后重载 identity
class TestResyncReloadsIdentity:
    def test_success_reloads_identity(self, tmp_path):
        """[P2] 重同步成功后 identity.load + agentdb.sync_identity 被调用。"""
        ident = FakeIdentity()
        adb = FakeAgentDB(path=str(tmp_path / "agentdb" / "agent.db"))
        mirror = FakeMirror(mirror_path=str(tmp_path / "mirror.db"))
        ingest = FakeIngest(agentdb=adb, identity=ident)
        loop, _m, _i, _j = _loop(_queue(tmp_path), mirror=mirror,
                                 ingest=ingest, agentdb=adb)
        assert loop._maybe_resync("test") is True
        assert ident.loaded == [str(tmp_path / "mirror.db")]
        assert adb.sync_identity_calls == [ident]

    def test_failure_does_not_reload_identity(self, tmp_path):
        """[P2] 重同步失败不重载（沿用上次档案，不误清空）。"""
        ident = FakeIdentity()
        adb = FakeAgentDB()
        mirror = FakeMirror(mirror_path=str(tmp_path / "mirror.db"))
        mirror.initial_sync = _raiser(OSError("sync boom"))
        ingest = FakeIngest(agentdb=adb, identity=ident)
        loop, _m, _i, _j = _loop(_queue(tmp_path), mirror=mirror,
                                 ingest=ingest, agentdb=adb)
        assert loop._maybe_resync("test") is False
        assert ident.loaded == []
        assert adb.sync_identity_calls == []


# ================================================================ 6. 重启恢复 notify 补发
class TestRestoreOriginNotify:
    def test_restore_origin_notify_replays_log_updated(self, tmp_path):
        """[P2] 启动时既存的 notify（queue.restore 来源）补发一次
        LogUpdated（version=agentdb 水位），条目仍丢弃、不进 journey。"""
        q = _queue(tmp_path)
        q.push_notify("示例群H", mention=True, source="sweep")
        adb = FakeAgentDB(names={"12345@chatroom": "示例群H"},
                          cursors={"12345@chatroom": 42},
                          sessions=[{"talker": "12345@chatroom",
                                     "name": "示例群H", "msg_cursor": 42}])
        loop, _m, _i, journey = _loop(q, config=FakeConfig(paused=False),
                                      agentdb=adb)
        got = []
        loop.set_on_log_updated(got.append)
        loop.run(once=True)
        assert len(got) == 1
        assert isinstance(got[0], LogUpdated)
        assert got[0].session == "示例群H"
        assert got[0].version == 42
        assert got[0].mention_hint is True
        assert q.snapshot() == []                  # 条目仍丢弃
        assert journey.processed == []             # 不进旅程、不触设备

    def test_restore_origin_replay_only_once(self, tmp_path):
        """[P2] 同一会话只补发一次（幂等：决策层按水位差分）。"""
        q = _queue(tmp_path)
        q.push_notify("猫猫群", source="sweep")
        loop, _m, _i, _j = _loop(q, config=FakeConfig(paused=False))
        got = []
        loop.set_on_log_updated(got.append)
        loop._capture_restore_origin()
        loop._drain_queue()
        q.push_notify("猫猫群", source="sweep")    # 运行期新 notify
        loop._drain_queue()
        assert len(got) == 1
        assert got[0].version == 0                 # 无 agentdb → 水位 0

    def test_runtime_notify_still_dropped_silently(self, tmp_path):
        """[P2] 运行期新推的 notify 仍照旧静默丢弃（不补发）。"""
        q = _queue(tmp_path)
        loop, _m, _i, journey = _loop(q, config=FakeConfig(paused=False))
        got = []
        loop.set_on_log_updated(got.append)
        loop._capture_restore_origin()             # 空队列
        q.push_notify("新会话", mention=True)
        loop._drain_queue()
        assert got == []
        assert q.snapshot() == []
        assert journey.processed == []

    def test_restore_origin_talker_entry_reports_display_name(self, tmp_path):
        """[P2] 恢复条目是 talker → LogUpdated.session 翻成显示名
        （与 ingest 上报契约一致）。"""
        q = _queue(tmp_path)
        q.push_notify("12345@chatroom", mention=False, source="sweep")
        adb = FakeAgentDB(names={"12345@chatroom": "示例群H"},
                          cursors={"12345@chatroom": 7},
                          sessions=[{"talker": "12345@chatroom",
                                     "name": "示例群H", "msg_cursor": 7}])
        loop, _m, _i, _j = _loop(q, config=FakeConfig(paused=False),
                                 agentdb=adb)
        got = []
        loop.set_on_log_updated(got.append)
        loop.run(once=True)
        assert [u.session for u in got] == ["示例群H"]
        assert got[0].version == 7


# ================================================================ 7. 分段 sleep
class TestStopLatency:
    def test_sleep_interruptible_segments(self, tmp_path):
        """[P3] 分段粒度 ≤0.25s，总时长守恒。"""
        loop, _m, _i, _j = _loop(_queue(tmp_path))
        calls = []
        loop._sleep = calls.append
        loop._sleep_interruptible(2.0)
        assert len(calls) == int(2.0 / STOP_CHECK_GRANULARITY)
        assert all(c <= STOP_CHECK_GRANULARITY for c in calls)
        assert abs(sum(calls) - 2.0) < 1e-9

    def test_sleep_interruptible_breaks_on_stop(self, tmp_path):
        """[P3] _stop 置位后立刻返回（不再睡满）。"""
        loop, _m, _i, _j = _loop(_queue(tmp_path))
        calls = []

        def sleep_and_stop(d):
            calls.append(d)
            loop._stop = True

        loop._sleep = sleep_and_stop
        loop._sleep_interruptible(5.0)
        assert calls == [STOP_CHECK_GRANULARITY]

    def test_stop_returns_within_granularity(self, tmp_path):
        """[P3] 真 time.sleep + 真时钟：stop() 后 ≤~0.5s 返回
        （旧实现一次性睡满 poll_interval=2.0s）。"""
        loop, _m, _i, _j = _loop(_queue(tmp_path))
        loop._rand = lambda a, b: 2.0              # 区间上界，旧实现睡 2s

        def stopper():
            time.sleep(0.1)
            loop.stop()

        t = threading.Thread(target=stopper, daemon=True)
        t.start()
        t0 = time.time()
        loop._main_loop()
        elapsed = time.time() - t0
        t.join(1.0)
        assert 0.1 <= elapsed < 1.0


# ================================================================ 8. paused friend 丢弃
class TestPausedSemantics:
    def test_paused_drops_friend(self, tmp_path):
        """[P3] paused 下 friend 丢弃（旧链路语义），不再挂起。"""
        q = _queue(tmp_path)
        q.push_friend(source="probe")
        loop, _m, _i, journey = _loop(q, config=FakeConfig(paused=True))
        loop.run(once=True)
        assert journey.processed == []
        assert q.snapshot() == []

    def test_paused_requeues_action(self, tmp_path):
        """[P3] paused 下 action 仍原样 reinsert（承诺不丢）。"""
        q = _queue(tmp_path)
        q.push_action("猫猫群", "<reply>hi</reply>")
        loop, _m, _i, journey = _loop(q, config=FakeConfig(paused=True))
        loop.run(once=True)
        assert journey.processed == []
        snap = q.snapshot()
        assert len(snap) == 1 and snap[0].kind == "action"


# ================================================================ 9. mode 固化
class TestModeFreeze:
    def test_interaction_mode_of_uses_loop_type(self):
        """[P3] 模式按实际 loop 类型判定（不热读 runtime）。"""
        class DbChainLoop:  # noqa: N801 — 名字即判定依据
            pass

        class InteractionLoop:  # noqa: N801
            pass

        assert main_mod._interaction_mode_of(DbChainLoop()) == "dbchain"
        assert main_mod._interaction_mode_of(InteractionLoop()) == "ocrcv"

    def test_roster_mode_decision_table(self):
        """[P3] roster 判定表：mode 与 loop 一致按 loop；不一致时判定不变
        但给出警告（ocrcv loop 仍跑 sweep，dbchain loop 仍跳过）。"""
        class DbChainLoop:  # noqa: N801
            pass

        class InteractionLoop:  # noqa: N801
            pass

        ocrcv, db = InteractionLoop(), DbChainLoop()
        assert main_mod._resolve_roster_mode(ocrcv, FakeConfig(
            interaction_mode="ocrcv")) == (False, "")
        assert main_mod._resolve_roster_mode(db, FakeConfig(
            interaction_mode="dbchain")) == (True, "")
        got, warn = main_mod._resolve_roster_mode(
            ocrcv, FakeConfig(interaction_mode="dbchain"))
        assert got is False and "不一致" in warn
        got2, warn2 = main_mod._resolve_roster_mode(
            db, FakeConfig(interaction_mode="ocrcv"))
        assert got2 is True and "不一致" in warn2
        # 无 runtime → 只按 loop 判定，不警告
        assert main_mod._resolve_roster_mode(ocrcv, None) == (False, "")

    def test_main_static_mode_freeze_and_warning(self):
        """[P3] main() 以 _resolve_roster_mode(loop, runtime) 判定 + 不一致
        log 警告；装配期把 mode 记进 manifest。"""
        src = _main_src()
        assert ("_dbchain_mode, _mode_warn = _resolve_roster_mode("
                "loop, comp.get(\"runtime\"))") in src
        assert "不一致" in src
        assert "固化" in src
        assert "def _interaction_mode_of(loop):" in src
        assert "def _resolve_roster_mode(loop, runtime):" in src


# ================================================================ 10. reader 接线
class _ObjRow:
    """属性访问行（目标契约：决策层 m.seq / r.sender）。"""

    def __init__(self, seq=1, sender="我", content="hi"):
        self.seq = seq
        self.sender = sender
        self.content = content
        self.is_mine = False
        self.content_type = "text"
        self.ts_hint = 0.0
        self.mentions = []
        self.media_path = None


class _FakeNewReader:
    """满足目标契约的 fake reader。"""

    def __init__(self, rows=None):
        self.rows = rows if rows is not None else [_ObjRow()]

    def known_sessions(self, limit=15):
        return [("示例群H", True)]

    def get_context(self, session, n=200):
        return list(self.rows)[:n]

    def get_new_since(self, session, last_seq):
        return []

    def get_display_name(self, session):
        return session

    def last_is_group(self, session):
        return True


class _FakeOldReader:
    """旧契约（dict 行 / list[talker]）——必须被探测拒绝。"""

    def known_sessions(self, limit=15):
        return ["12345@chatroom"]

    def get_context(self, session, n=200):
        return [{"seq": 1, "sender": "我"}]

    def get_new_since(self, session, last_seq):
        return []


class TestDecisionReaderWiring:
    def test_probe_accepts_object_rows(self):
        """[10] 探测：known_sessions=[(name,is_group)] + 行有 .seq → 通过。"""
        ok, reason = main_mod._probe_agentdb_reader(_FakeNewReader())
        assert ok and reason == "ok"

    def test_probe_rejects_dict_rows(self):
        """[10] 探测：dict 行（旧契约）→ 拒绝，不盲接。"""
        ok, reason = main_mod._probe_agentdb_reader(_FakeOldReader())
        assert not ok and "known_sessions" in reason
        ok2, reason2 = main_mod._probe_agentdb_reader(
            _FakeNewReader(rows=[{"seq": 1}]))
        assert not ok2 and "dict" in reason2

    def test_probe_rejects_missing_methods_and_none(self):
        """[10] 探测：reader 为 None / 缺方法 → 拒绝。"""
        assert main_mod._probe_agentdb_reader(None)[0] is False

        class OnlyCtx:
            def get_context(self, s, n=200):
                return []

        ok, reason = main_mod._probe_agentdb_reader(OnlyCtx())
        assert not ok and reason.startswith("缺 ")
        assert "known_sessions" in reason or "get_new_since" in reason

    def test_probe_provisional_when_no_row_and_no_factory(self):
        """[10] 无数据且无行工厂 → provisional（方法契约成立，行契约待复核）。"""
        ok, reason = main_mod._probe_agentdb_reader(_FakeNewReader(rows=[]))
        assert ok and reason.startswith("provisional")

    def test_probe_synthetic_row_verifies_contract_without_data(self, tmp_path):
        """[10] agent.db 为空（首次启动/沙箱装配）→ 用表结构合成行验证契约。"""
        from src.interaction.dbchain.agentdb import AgentDB
        from src.interaction.dbchain.reader import AgentDBReader

        adb = AgentDB(str(tmp_path / "agent.db"))
        try:
            reader = AgentDBReader(lambda: str(tmp_path / "agent.db"))
            assert reader.known_sessions() == []        # 确实没有数据
            ok, reason = main_mod._probe_agentdb_reader(
                reader, (), adb.conn)
            assert ok and "合成行验证" in reason, reason
        finally:
            adb.close()

    def test_probe_rejects_synthetic_dict_rows(self, tmp_path):
        """[10] 行工厂返回 dict → 合成行路径也必须拒绝（不盲接）。"""
        class DictReader:
            def known_sessions(self, limit=15):
                return []

            def get_context(self, s, n=200):
                return []

            def get_new_since(self, s, last):
                return []

            def _row_to_message(self, row):
                return dict(row)

        import sqlite3
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE TABLE messages(seq INTEGER)")
            ok, reason = main_mod._probe_agentdb_reader(
                DictReader(), (), conn)
            assert not ok and "dict" in reason
        finally:
            conn.close()

    def test_select_reader_ocrcv_unchanged(self):
        """[10] ocrcv（comp 无 dbchain 键）：原样返回 session_reader，
        manifest 一行不加——与改造前逐字节等价。"""
        sentinel = object()
        comp = {"session_reader": sentinel}
        manifest = []
        assert main_mod._select_decision_reader(comp, manifest) is sentinel
        assert manifest == []

    def test_select_reader_dbchain_switches_on_contract(self):
        """[10] dbchain + 契约通过 → 换成 agentdb_reader 并记 manifest。"""
        sentinel = object()
        reader = _FakeNewReader()
        comp = {"session_reader": sentinel, "agentdb_reader": reader,
                "dbchain": {}}
        manifest = []
        assert main_mod._select_decision_reader(comp, manifest) is reader
        assert any("AgentDBReader" in m for m in manifest)

    def test_select_reader_dbchain_falls_back_with_warning(self):
        """[10] dbchain + 契约不满足 → 回退 chatlog reader + manifest 警告。"""
        sentinel = object()
        comp = {"session_reader": sentinel,
                "agentdb_reader": _FakeOldReader(), "dbchain": {}}
        manifest = []
        assert main_mod._select_decision_reader(comp, manifest) is sentinel
        assert any("契约探测未通过" in m for m in manifest)

    def test_probe_real_agentdb_reader_passes(self, tmp_path):
        """[10] 对 W6 落地版 AgentDBReader 做真契约探测（真 AgentDB 临时库）。"""
        from src.interaction.dbchain.agentdb import AgentDB
        from src.interaction.dbchain.reader import AgentDBReader

        adb = AgentDB(str(tmp_path / "agent.db"))
        try:
            talker = "12345@chatroom"
            adb.transform_row(talker, {
                "kind": "text", "text": "hi", "msg_id": 1, "msg_svr_id": 1,
                "create_time": 1700000000000, "is_send": 0,
                "sender_wxid": "wxid_a", "extra": {},
            })
            reader = AgentDBReader(lambda: str(tmp_path / "agent.db"))
            ok, reason = main_mod._probe_agentdb_reader(
                reader, main_mod._agentdb_sample_keys({"agentdb": adb}))
            assert ok, reason
            # 走完整选择器（含 _agentdb_sample_keys 抽样）
            sentinel = object()
            comp = {"session_reader": sentinel, "agentdb_reader": reader,
                    "agentdb": adb, "dbchain": {}}
            manifest = []
            assert main_mod._select_decision_reader(comp, manifest) is reader
            assert any("AgentDBReader" in m for m in manifest)
        finally:
            adb.close()

    def test_provisional_uses_guarded_reader_and_falls_back(self):
        """[10] provisional 接线：首行是 dict → 永久回退 chatlog reader。"""
        class ChatlogReader:
            """chatlog SessionReader 替身：两种取行都返回属性对象。"""

            def known_sessions(self, limit=15):
                return [("示例群H", True)]

            def get_context(self, session, n=200):
                return [_ObjRow(sender="chatlog-ctx")]

            def get_new_since(self, session, last_seq):
                return [_ObjRow(sender="chatlog-new")]

            def get_display_name(self, session):
                return session

        chatlog = ChatlogReader()

        class NoFactoryReader:
            def known_sessions(self, limit=15):
                return []

            def get_context(self, session, n=200):
                return [{"seq": 1}]          # dict 行（旧契约）

            def get_new_since(self, session, last_seq):
                return [{"seq": 2}]

        ok, reason = main_mod._probe_agentdb_reader(NoFactoryReader())
        assert ok and reason.startswith("provisional")
        comp = {"session_reader": chatlog, "agentdb_reader": NoFactoryReader(),
                "dbchain": {}}
        manifest = []
        reader = main_mod._select_decision_reader(comp, manifest)
        assert type(reader).__name__ == "_ContractGuardedReader"
        assert any("provisional" in m for m in manifest)
        rows = reader.get_context("任意会话", 10)      # 首行即复核
        assert reader.active is chatlog                # 已永久回退
        assert rows and rows[0].sender == "chatlog-ctx"
        assert reader.get_new_since("任意会话", 0)[0].sender == "chatlog-new"
        assert reader.get_display_name("x") == "x"     # 其余接口透传

    def test_guarded_reader_passes_through_when_contract_ok(self):
        """[10] provisional 但行契约实际成立 → 不回退，其余接口透传。"""
        primary = _FakeNewReader()
        chatlog = _FakeNewReader(rows=[_ObjRow(sender="chatlog")])
        reader = main_mod._ContractGuardedReader(primary, chatlog)
        assert reader.get_context("s", 1)[0].sender == "我"
        assert reader.active is primary
        assert reader.known_sessions() == [("示例群H", True)]
        assert reader.get_display_name is not None

    def test_guarded_reader_known_sessions_delegates(self):
        """[10] 守卫 reader 的 known_sessions 走当前生效 reader（名单渲染不炸）。"""
        class WithName:
            def known_sessions(self, limit=15):
                return [("群A", True)]

            def get_context(self, s, n=200):
                return []

            def get_new_since(self, s, last):
                return []

        g = main_mod._ContractGuardedReader(WithName(), object())
        assert g.known_sessions() == [("群A", True)]
        g2 = main_mod._ContractGuardedReader(object(), object())
        assert g2.known_sessions() == []               # 缺方法 → 空名单降级

    def test_main_static_reader_wiring(self):
        """[10] main.py 静态：决策层 reader 走 _select_decision_reader，
        且保留 comp["session_reader"]（BundleSender/Journey 仍用它）。"""
        src = _main_src()
        assert "decision_reader = _select_decision_reader(comp, manifest)" in src
        assert "reader=decision_reader," in src
        assert 'comp["decision_reader"] = decision_reader' in src
        assert 'comp["session_reader"] = session_reader' in src
        assert 'comp.get("dbchain") is None' in src


# ================================================================ 11. harvest 钩子
class TestHarvestHook:
    def _setup(self, tmp_path, **cfg):
        adb = FakeAgentDB(path=str(tmp_path / "agentdb" / "agent.db"))
        mirror = FakeMirror(device=object())
        config = FakeConfig(dbchain_account_dir="acct", **cfg)
        loop, _m, _i, _j = _loop(_queue(tmp_path), config=config,
                                 mirror=mirror, agentdb=adb)
        clock = {"t": 1000.0}
        loop._clock = lambda: clock["t"]
        return loop, adb, clock

    def test_harvest_once_per_interval(self, tmp_path):
        """[11] 每 interval 秒最多一次；limit=50；acct_dir 来自 config；
        workspace 由 agentdb.path 反推。"""
        loop, adb, clock = self._setup(tmp_path,
                                       dbchain_harvest_interval=60)
        loop._maybe_harvest()
        loop._maybe_harvest()
        assert len(adb.harvest_calls) == 1
        clock["t"] += 60
        loop._maybe_harvest()
        assert len(adb.harvest_calls) == 2
        call = adb.harvest_calls[-1]
        assert call["acct_dir"] == "acct"
        assert call["limit"] == HARVEST_LIMIT == 50
        assert call["workspace"] == str(tmp_path)
        assert call["adb"] is loop._mirror.device

    def test_harvest_interval_zero_runs_every_round(self, tmp_path):
        """[11] interval<=0 → 每轮都跑（测试/调试开关）。"""
        loop, adb, _c = self._setup(tmp_path, dbchain_harvest_interval=0)
        for _ in range(3):
            loop._maybe_harvest()
        assert len(adb.harvest_calls) == 3

    def test_harvest_called_in_run_once(self, tmp_path):
        """[11] 主循环钩子接在 _run_once/_main_loop 上。"""
        loop, adb, _c = self._setup(tmp_path, dbchain_harvest_interval=0)
        loop.run(once=True)
        assert len(adb.harvest_calls) == 1

    def test_harvest_error_does_not_break_loop(self, tmp_path):
        """[11] harvest 抛异常不影响主循环（只记日志）。"""
        loop, adb, _c = self._setup(tmp_path, dbchain_harvest_interval=0)
        adb.harvest_error = RuntimeError("device offline")
        loop.run(once=True)                        # 不抛

    def test_harvest_skipped_without_device_or_acct(self, tmp_path):
        """[11] 缺 mirror.device / acct_dir / agentdb → 静默跳过，不抛。"""
        loop, adb, _c = self._setup(tmp_path, dbchain_harvest_interval=0)
        loop._mirror.device = None
        loop._maybe_harvest()
        assert adb.harvest_calls == []
        loop._mirror.device = object()
        loop._mirror.acct_dir = ""
        loop._config = FakeConfig(dbchain_harvest_interval=0)
        loop._maybe_harvest()
        assert adb.harvest_calls == []
        loop._agentdb = None
        loop._maybe_harvest()                      # 不抛
        assert adb.harvest_calls == []

    def test_harvest_disabled_by_config(self, tmp_path):
        """[11] dbchain_harvest_thumbs=False → 完全不调用。"""
        loop, adb, _c = self._setup(tmp_path, dbchain_harvest_interval=0,
                                    dbchain_harvest_thumbs=False)
        loop._maybe_harvest()
        assert adb.harvest_calls == []


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))


# ================================================================ 12. mirror 双水位契约
class FakeWatermarkMirror(FakeMirror):
    """模拟 W8 双水位契约：poll 只推内存读游标，commit_cursor 才落盘。"""

    def __init__(self, mirror_path="", last_msg_id=0, committed_msg_id=0,
                 has_commit=True):
        super().__init__(mirror_path)
        self.last_msg_id = last_msg_id
        self.committed_msg_id = committed_msg_id
        self.commit_calls = []
        self.close_calls = []
        self.watermark_calls = []
        if not has_commit:
            # 模拟旧版镜像：实例上没有可调用的 commit_cursor
            self.commit_cursor = None

    def commit_cursor(self, upto_msg_id, force=False):
        self.commit_calls.append((upto_msg_id, force))
        upto = int(upto_msg_id)
        if upto > self.last_msg_id or upto <= self.committed_msg_id:
            return False
        self.committed_msg_id = upto
        return True

    def commit_watermark(self, rows, agentdb=None, ingest_result=None,
                         force=False):
        self.watermark_calls.append((list(rows), ingest_result))
        return None

    @property
    def pending_msg_id_range(self):
        if self.last_msg_id > self.committed_msg_id:
            return (self.committed_msg_id, self.last_msg_id)
        return None

    def close(self, commit_pending=True):
        self.close_calls.append(commit_pending)
        if commit_pending and self.last_msg_id > self.committed_msg_id:
            self.committed_msg_id = self.last_msg_id


class FakeStatsIngest(FakeIngest):
    """poll_once 返回可编排的统计（含 errors/rows）。"""

    def __init__(self, stats=None, exc=None, agentdb=None):
        super().__init__(agentdb=agentdb)
        self.stats = stats if stats is not None else {
            "polled": 0, "inserted": 0, "sessions": []}
        self.exc = exc

    def poll_once(self):
        self.poll_calls += 1
        if self.exc is not None:
            raise self.exc
        return dict(self.stats)


class TestMirrorCommitContract:
    """W5【C】：mirror 双水位契约接进 chain（批提交 + 失败冻结 + close 保留）。"""

    def _loop(self, tmp_path, stats=None, exc=None, mirror=None):
        mirror = mirror if mirror is not None else FakeWatermarkMirror(
            last_msg_id=120, committed_msg_id=100)
        ingest = FakeStatsIngest(stats=stats, exc=exc)
        loop, _m, _i, _j = _loop(_queue(tmp_path), mirror=mirror,
                                 ingest=ingest)
        return loop, mirror, ingest

    def test_clean_batch_commits_last_msg_id(self, tmp_path):
        """成功批：commit_cursor(last_msg_id) 推进持久化游标。"""
        loop, mirror, _i = self._loop(
            tmp_path, stats={"polled": 5, "inserted": 5, "sessions": []})
        loop._poll_ingest()
        assert mirror.commit_calls == [(120, False)]
        assert mirror.committed_msg_id == 120
        assert loop.commit_blocked is False

    def test_batch_with_errors_skips_commit(self, tmp_path):
        """失败批（stats.errors 非空）：不提交，并冻结后续提交。"""
        loop, mirror, _i = self._loop(
            tmp_path, stats={"polled": 5, "inserted": 1, "sessions": [],
                             "errors": [{"talker": "1@chatroom",
                                         "error": "db locked"}]})
        loop._poll_ingest()
        assert mirror.commit_calls == []
        assert mirror.committed_msg_id == 100          # 水位不动
        assert loop.commit_blocked is True
        assert mirror.pending_msg_id_range == (100, 120)

    def test_failed_batch_not_acked_by_later_success(self, tmp_path):
        """失败批不会被后续成功批"顺带 ack"（commit_cursor 只能整体前进）。"""
        loop, mirror, ingest = self._loop(
            tmp_path, stats={"polled": 5, "inserted": 1, "sessions": [],
                             "errors": [{"talker": "1@chatroom",
                                         "error": "db locked"}]})
        loop._poll_ingest()
        mirror.last_msg_id = 140                       # 后续批次
        ingest.stats = {"polled": 3, "inserted": 3, "sessions": []}
        loop._poll_ingest()
        assert mirror.commit_calls == []               # 仍然不提交
        assert mirror.committed_msg_id == 100
        assert mirror.pending_msg_id_range == (100, 140)

    def test_close_keeps_pending_range_when_blocked(self, tmp_path):
        """冻结期间 close() 传 commit_pending=False → 未提交区间留待重启重投。"""
        loop, mirror, _i = self._loop(
            tmp_path, stats={"polled": 5, "inserted": 0, "sessions": [],
                             "errors": [{"talker": "1@chatroom",
                                         "error": "boom"}]})
        loop.run(once=True)
        assert mirror.close_calls == [False]           # 显式保留
        assert mirror.committed_msg_id == 100          # 没被 flush 成已投递
        assert mirror.pending_msg_id_range == (100, 120)

    def test_close_flushes_when_clean(self, tmp_path):
        """无失败批：close() 走默认 commit_pending=True（旧语义不变）。"""
        loop, mirror, _i = self._loop(
            tmp_path, stats={"polled": 5, "inserted": 5, "sessions": []})
        loop.run(once=True)
        assert mirror.close_calls == [True]
        assert mirror.committed_msg_id == 120

    def test_poll_exception_does_not_commit(self, tmp_path):
        """poll_once 抛异常：未知状态，绝不提交。"""
        loop, mirror, _i = self._loop(tmp_path, exc=OSError("device offline"))
        loop._poll_ingest()
        assert mirror.commit_calls == []
        assert loop.commit_blocked is False

    def test_empty_batch_no_commit_call(self, tmp_path):
        """polled=0：不调 commit_cursor（无意义写盘）。"""
        loop, mirror, _i = self._loop(
            tmp_path, stats={"polled": 0, "inserted": 0, "sessions": []})
        loop._poll_ingest()
        assert mirror.commit_calls == []

    def test_old_mirror_without_commit_cursor_degrades(self, tmp_path, caplog):
        """旧版 mirror（无 commit_cursor）→ 退化旧行为 + 警告一次，不抛。"""
        mirror = FakeWatermarkMirror(last_msg_id=120, committed_msg_id=100,
                                     has_commit=False)
        loop, mirror, _i = self._loop(
            tmp_path, stats={"polled": 5, "inserted": 5, "sessions": []},
            mirror=mirror)
        with caplog.at_level(logging.WARNING,
                             logger="interaction.dbchain.chain"):
            loop._poll_ingest()
            loop._poll_ingest()
        assert mirror.committed_msg_id == 100          # 退化为不提交
        warns = [r for r in caplog.records if "commit_cursor" in r.getMessage()]
        assert len(warns) == 1                         # 只警告一次

    def test_resync_success_clears_commit_block(self, tmp_path):
        """重同步成功 → 解除冻结（失败区间被重投后可再次提交）。"""
        loop, mirror, ingest = self._loop(
            tmp_path, stats={"polled": 5, "inserted": 0, "sessions": [],
                             "errors": [{"talker": "t", "error": "x"}]})
        loop._poll_ingest()
        assert loop.commit_blocked is True
        mirror.initial_sync = lambda: None
        assert loop._maybe_resync("test") is True
        assert loop.commit_blocked is False
        ingest.stats = {"polled": 2, "inserted": 2, "sessions": []}
        loop._poll_ingest()
        assert mirror.commit_calls == [(120, False)]

    def test_commit_watermark_preferred_when_rows_present(self, tmp_path):
        """ingest 带上本批行 + mirror 有 commit_watermark → 走精确部分提交。"""
        rows = [{"msgId": 110, "talker": "1@chatroom"},
                {"msgId": 120, "talker": "2@chatroom"}]
        loop, mirror, _i = self._loop(
            tmp_path, stats={"polled": 2, "inserted": 1, "sessions": [],
                             "rows": rows,
                             "errors": [{"talker": "2@chatroom",
                                         "error": "x"}]})
        loop._poll_ingest()
        assert len(mirror.watermark_calls) == 1
        assert mirror.watermark_calls[0][0] == rows
        assert mirror.commit_calls == []               # 不走整体提交
        assert loop.commit_blocked is False            # 精确路径无需冻结

    def test_main_manifest_declares_commit_contract(self):
        """main.py：装配清单声明双水位契约（W8 API：commit_watermark 归属 ingest）。"""
        src = _main_src()
        assert "双水位契约已接线" in src
        assert "commit_watermark" in src
        assert "无 commit_watermark" in src
        assert 'getattr(mirror, "commit_watermark", None)' in src


# ================================================================ 13. 真装配路径
class _StubPort:
    def __init__(self, *a, **k):
        pass


class _StubSessionReader(_StubPort):
    pass


class _StubBundleSender(_StubPort):
    def __init__(self, *a, **k):
        self.locator = "unset"

    def set_locator(self, locator):
        self.locator = locator


class _StubJourney(_StubPort):
    def __init__(self, *a, **k):
        self.current_entry = None

    def set_on_log_updated(self, cb):
        self.on_log_updated = cb

    def process_entry(self, entry):
        return True


class _StubInteractionLoop(_StubPort):
    def __init__(self, *a, **k):
        self.collect = bool(k.get("collect", False))

    def run(self, once=False):
        pass

    def stop(self):
        pass


class _StubProxy:
    """记录 Proxy 构造 kwargs（决策层其余部分不需要真跑）。"""

    last = None

    def __init__(self, **kw):
        self.kwargs = kw
        _StubProxy.last = self

    def set_extract_provider(self, p):
        self.extract_provider = p

    def run_forever(self):
        pass

    def notify_log_updated(self, ev):
        pass

    def provider_info(self):
        return {}


class _StubProvider:
    model = "stub-model"

    def set_token_limits(self, floor, ceiling):
        pass


def _stub_module(monkeypatch, name, **attrs):
    mod = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(mod, key, value)
    monkeypatch.setitem(sys.modules, name, mod)


def _seed_agentdb(ws):
    """在沙箱 workspace 预置一条 AgentDB 消息（模拟生产已有历史）。"""
    from src.interaction.dbchain.agentdb import AgentDB
    os.makedirs(os.path.join(ws, "agentdb"), exist_ok=True)
    adb = AgentDB(os.path.join(ws, "agentdb", "agent.db"))
    try:
        adb.transform_row("12345@chatroom", {
            "kind": "text", "text": "历史消息", "msg_id": 1, "msg_svr_id": 1,
            "create_time": 1700000000000, "is_send": 0,
            "sender_wxid": "wxid_a", "extra": {}})
    finally:
        adb.close()


def _run_assembly(tmp_path, monkeypatch, mode="dbchain", collect=False,
                  seed=False):
    """跑真 src.main.assemble（端口/决策层打桩，不触真机/不触生产库）。"""
    ws = str(tmp_path / "ws")
    cfg = str(tmp_path / f"runtime_{mode}.json")
    with open(cfg, "w", encoding="utf-8") as f:
        json.dump({"interaction_mode": mode, "paused": False,
                   "session_allowlist": [], "owner_nick": "陈曦"}, f)
    if seed:
        _seed_agentdb(ws)

    for name, attrs in (
        ("src.interaction.ports.android.action.navigator",
         {"Navigator": _StubPort}),
        ("src.interaction.ports.android.action.sender",
         {"Sender": _StubPort}),
        ("src.interaction.ports.android.perception.frame_bus",
         {"FrameBus": _StubPort}),
        ("src.interaction.ports.android.perception.reader",
         {"Reader": _StubPort}),
        ("src.interaction.ports.android.perception.scanner",
         {"Scanner": _StubPort}),
        ("src.interaction.ports.android.device.notify_watcher",
         {"NotifyWatcher": _StubPort, "NotificationQueue": _StubPort,
          "dump_wechat_notifications": lambda *a, **k: []}),
        ("src.interaction.ports.android.device.device_ctl",
         {"ADB_PATH": "adb", "SERIAL": None}),
        ("src.interaction.reader.session_reader",
         {"SessionReader": _StubSessionReader}),
        ("src.interaction.sender.bundle_sender",
         {"BundleSender": _StubBundleSender}),
        ("src.interaction.loop.journey",
         {"JourneyManager": _StubJourney}),
        ("src.interaction.loop.run_loop",
         {"InteractionLoop": _StubInteractionLoop}),
        ("src.decision",
         {"create_provider": lambda prefer=None, model=None: _StubProvider(),
          "Proxy": _StubProxy}),
    ):
        _stub_module(monkeypatch, name, **attrs)

    monkeypatch.setattr(main_mod, "init_device_with_retry",
                        lambda *a, **k: _StubPort())
    _StubProxy.last = None
    comp, manifest = main_mod.assemble(ws, cfg, with_device=True,
                                       with_decision=not collect)
    return comp, manifest, _StubProxy.last


class TestRealAssemblyWiring:
    """真装配路径（_assemble_interaction + 决策接线段）验证 reader 接线。"""

    def test_dbchain_proxy_gets_agentdb_reader(self, tmp_path, monkeypatch):
        """[10] dbchain 装配：Proxy.reader = AgentDBReader（comp['session_reader']
        仍保留给 BundleSender/Journey）。"""
        comp, manifest, proxy = _run_assembly(tmp_path, monkeypatch,
                                              mode="dbchain")
        assert proxy is not None
        assert comp["decision_reader"] is comp["agentdb_reader"]
        assert proxy.kwargs["reader"] is comp["agentdb_reader"]
        assert comp["session_reader"] is not comp["agentdb_reader"]
        assert type(comp["agentdb_reader"]).__name__ == "AgentDBReader"
        blob = "\n".join(manifest)
        assert "reader=AgentDBReader" in blob
        # 沙箱 agent.db 为空 → 走合成行验证（严格验证的等价物）
        assert ("合成行验证" in blob) or ("契约探测通过" in blob)
        assert "双水位契约已接线" in blob

    def test_dbchain_assembly_with_populated_db_strict_probe(
            self, tmp_path, monkeypatch):
        """[10] 生产形态（agent.db 已有历史）：走真实抽样行 → 严格探测通过。"""
        comp, manifest, proxy = _run_assembly(tmp_path, monkeypatch,
                                              mode="dbchain", seed=True)
        assert comp["decision_reader"] is comp["agentdb_reader"]
        assert proxy.kwargs["reader"] is comp["agentdb_reader"]
        blob = "\n".join(manifest)
        assert "契约探测通过" in blob
        assert "provisional" not in blob

    def test_ocrcv_proxy_keeps_chatlog_reader(self, tmp_path, monkeypatch):
        """ocrcv 装配：Proxy.reader = chatlog SessionReader，清单无 AgentDBReader。"""
        comp, manifest, proxy = _run_assembly(tmp_path, monkeypatch,
                                              mode="ocrcv")
        assert proxy is not None
        assert proxy.kwargs["reader"] is comp["session_reader"]
        assert "agentdb_reader" not in comp
        blob = "\n".join(manifest)
        assert "AgentDBReader" not in blob
        assert "Scanner + NotifyWatcher" in blob

    def test_dbchain_collect_reaches_loop(self, tmp_path, monkeypatch):
        """[3] --collect（with_decision=False）→ 真 DbChainLoop.collect=True。"""
        comp, _man, _p = _run_assembly(tmp_path, monkeypatch, mode="dbchain",
                                       collect=True)
        assert comp["loop"].collect is True
        assert comp["loop"]._collect is True
        assert comp.get("proxy") is None

    def test_dbchain_harvest_keys_default_in_config(self):
        """[11] harvest 周期键已在 RuntimeConfig DEFAULTS（60s / 50 / True）。"""
        from src.shared.runtime import DEFAULTS
        assert DEFAULTS["dbchain_harvest_interval"] == 60
        assert DEFAULTS["dbchain_harvest_limit"] == 50
        assert DEFAULTS["dbchain_harvest_thumbs"] is True


# ================================================================ 14. 真 mirror 集成
class TestRealMirrorCommitContract:
    """用**真 WxMirror**（假 adb，不触设备）验证 W5【C】的持久化后果。"""

    def _mirror(self, tmp_path, last=120, committed=100):
        """先写 state.json（模拟上次运行已提交到 committed），再构造真镜像。"""
        from src.interaction.dbchain.mirror import WxMirror
        work = tmp_path / "wxdb"
        work.mkdir(parents=True, exist_ok=True)
        with open(work / "state.json", "w", encoding="utf-8") as f:
            json.dump({"lastMsgId": committed, "meta": {}}, f)
        m = WxMirror(adb_path="adb", work_dir=str(work),
                     adb=object(), lock=False)
        assert m.committed_msg_id == committed
        m.last_msg_id = last            # 本批已返回（poll 只推内存读游标）
        return m

    def _state(self, tmp_path):
        path = tmp_path / "wxdb" / "state.json"
        if not path.exists():
            return None
        with open(path, encoding="utf-8") as f:
            return json.load(f)

    def test_clean_batch_persists_watermark(self, tmp_path):
        """① 稳态：成功批把持久化游标写进 state.json（旧实现永不推进）。"""
        mirror = self._mirror(tmp_path)
        ingest = FakeStatsIngest(
            stats={"polled": 5, "inserted": 5, "sessions": []})
        loop, _m, _i, _j = _loop(_queue(tmp_path), mirror=mirror,
                                 ingest=ingest)
        loop._poll_ingest()
        assert mirror.committed_msg_id == 120
        assert self._state(tmp_path)["lastMsgId"] == 120

    def test_failed_batch_keeps_state_and_close_does_not_flush(self, tmp_path):
        """② 失败批：state.json 不动；close() 不把它 flush 成已投递；
        重启后未提交区间会重投（新实例从 committed 起步）。"""
        mirror = self._mirror(tmp_path)
        ingest = FakeStatsIngest(stats={
            "polled": 5, "inserted": 1, "sessions": [],
            "errors": [{"talker": "1@chatroom", "error": "db locked"}]})
        loop, _m, _i, _j = _loop(_queue(tmp_path), mirror=mirror,
                                 ingest=ingest)
        loop._poll_ingest()
        loop._close_mirror()                     # finally 里的关闭路径
        assert mirror.committed_msg_id == 100
        assert mirror.pending_msg_id_range == (100, 120)
        state = self._state(tmp_path)
        assert state is None or state["lastMsgId"] == 100

        # 模拟重启：新实例从 state.json 读持久化游标（未提交区间待重投）
        from src.interaction.dbchain.mirror import WxMirror
        restarted = WxMirror(adb_path="adb",
                             work_dir=str(tmp_path / "wxdb"),
                             adb=object(), lock=False)
        assert restarted.committed_msg_id == 100
        # initial_sync 会把读取游标回退到持久化水位 → 下次 poll_once 的查询
        # 边界是 `msgId > 100`（101..120 重投，下游幂等吸收）
        restarted.last_msg_id = restarted.committed_msg_id
        assert restarted.last_msg_id == 100
        assert restarted.pending_msg_id_range is None   # 已对齐，无未提交区间


# ================================================================ 15. W8 新游标 API
def _raw_row(msg_id, talker="wxid_a", is_send=0, content="你好", mtype=1):
    """mirror.poll_once() 原始行（normalize_row 的入参口径）。"""
    return {"msgId": msg_id, "msgSvrId": msg_id, "type": mtype,
            "isSend": is_send, "createTime": 1700000000000,
            "talker": talker, "content": content, "imgPath": None}


class _FakeIngestMirror:
    """ingest 侧 fake mirror：记录 commit_watermark 调用参数。"""

    def __init__(self, rows=None, has_commit=True, raise_on_commit=False):
        self.rows = list(rows or [])
        self.commit_calls = []
        self.raise_on_commit = raise_on_commit
        if not has_commit:
            self.commit_watermark = None

    def poll_once(self):
        return list(self.rows)

    def commit_watermark(self, rows, agentdb=None, ingest_result=None,
                         force=False):
        if self.raise_on_commit:
            raise RuntimeError("state.json 写失败")
        self.commit_calls.append({"rows": list(rows), "agentdb": agentdb,
                                  "ingest_result": ingest_result,
                                  "force": force})
        return 42


class _FakeIngestAgentDB:
    """只接 incremental_ingest 的 fake（ingest 侧断言用）。"""

    def __init__(self, res=None):
        self.res = res if res is not None else {
            "inserted": 1, "talkers": 1, "sessions": [], "errors": []}
        self.calls = []

    def incremental_ingest(self, by_talker, identity=None):
        self.calls.append({"by_talker": dict(by_talker), "identity": identity})
        return dict(self.res)


class TestIngestCommitWatermark:
    """W8 §1：ingest.poll_once 落库后调 mirror.commit_watermark。"""

    def _ingest(self, mirror, agentdb):
        from src.interaction.dbchain.identity import IdentityBook
        from src.interaction.dbchain.ingest import DbchainIngest
        return DbchainIngest(mirror=mirror, identity=IdentityBook(),
                             agentdb=agentdb, owner_nick="陈曦")

    def test_calls_commit_watermark_with_rows_and_result(self):
        """落库后调 commit_watermark(rows, agentdb=…, ingest_result=res)。"""
        rows = [_raw_row(110), _raw_row(120, talker="wxid_b")]
        mirror = _FakeIngestMirror(rows=rows)
        res = {"inserted": 1, "talkers": 2, "sessions": [],
               "errors": [{"talker": "wxid_b", "error": "db locked"}]}
        adb = _FakeIngestAgentDB(res=res)
        ing = self._ingest(mirror, adb)
        assert ing.commits_watermark is True
        ing.poll_once()
        assert len(mirror.commit_calls) == 1
        call = mirror.commit_calls[0]
        assert call["rows"] == rows
        assert call["agentdb"] is adb
        assert call["ingest_result"] == res          # 失败 talker 信息透传
        assert call["force"] is False

    def test_skip_rows_excluded_from_commit_rows(self):
        """kind==skip（isSend=2 瞬态）不计入提交水位（否则最终版本不再重投）。"""
        rows = [_raw_row(110), _raw_row(111, is_send=2)]
        mirror = _FakeIngestMirror(rows=rows)
        ing = self._ingest(mirror, _FakeIngestAgentDB())
        ing.poll_once()
        assert [r["msgId"] for r in mirror.commit_calls[0]["rows"]] == [110]

    def test_no_commit_api_degrades(self):
        """旧版 mirror（无 commit_watermark）→ 不提交、不抛。"""
        mirror = _FakeIngestMirror(rows=[_raw_row(110)], has_commit=False)
        ing = self._ingest(mirror, _FakeIngestAgentDB())
        assert ing.commits_watermark is False
        stats = ing.poll_once()
        assert stats["inserted"] == 1

    def test_commit_failure_is_swallowed(self):
        """commit_watermark 抛异常 → 只记日志，poll_once 正常返回（留待重投）。"""
        mirror = _FakeIngestMirror(rows=[_raw_row(110)],
                                   raise_on_commit=True)
        ing = self._ingest(mirror, _FakeIngestAgentDB())
        stats = ing.poll_once()
        assert stats["polled"] == 1
        assert mirror.commit_calls == []

    def test_real_mirror_partial_commit_on_failed_talker(self, tmp_path):
        """真 mirror + 真 AgentDB：失败 talker 之前的行照常提交、之后的保留重投。"""
        from src.interaction.dbchain.agentdb import AgentDB
        from src.interaction.dbchain.mirror import WxMirror

        work = tmp_path / "wxdb"
        work.mkdir(parents=True, exist_ok=True)
        with open(work / "state.json", "w", encoding="utf-8") as f:
            json.dump({"lastMsgId": 100, "meta": {}}, f)

        class RowMirror(WxMirror):
            def poll_once(self):
                for r in self._rows:
                    self.last_msg_id = max(self.last_msg_id, r["msgId"])
                return list(self._rows)

        class FailingAgentDB(AgentDB):
            fail_talker = "wxid_b"

            def transform_batch(self, talker, rows, identity=None):
                if talker == self.fail_talker:
                    raise RuntimeError("db locked")
                return super().transform_batch(talker, rows, identity=identity)

        adb = FailingAgentDB(str(tmp_path / "agent.db"))
        try:
            # B 的 115 已落库（上一批成功），本批 B 失败 → 提交水位应停在 115
            adb.transform_row("wxid_b", {
                "kind": "text", "text": "旧消息", "msg_id": 115,
                "msg_svr_id": 115, "create_time": 1700000000000,
                "is_send": 0, "sender_wxid": "wxid_b", "extra": {}})
            mirror = RowMirror(adb_path="adb", work_dir=str(work),
                               adb=object(), lock=False)
            mirror._rows = [_raw_row(110, talker="wxid_a"),
                            _raw_row(115, talker="wxid_b"),
                            _raw_row(120, talker="wxid_b")]
            ing = self._ingest(mirror, adb)
            stats = ing.poll_once()
            assert stats["errors"], "B 应当报错"
            assert mirror.committed_msg_id == 115        # 110 照常提交
            assert mirror.pending_msg_id_range == (115, 120)  # 115..120 保留重投
            with open(work / "state.json", encoding="utf-8") as f:
                assert json.load(f)["lastMsgId"] == 115
        finally:
            adb.close()


class TestChainCloseAndResync:
    """W8 §2/§3：close(commit_pending) 绑定投递状态；纯投递失败绝不 force 重建。"""

    def _loop(self, tmp_path, ingest, mirror):
        loop, _m, _i, _j = _loop(_queue(tmp_path), mirror=mirror,
                                 ingest=ingest)
        return loop

    def test_chain_skips_own_commit_when_ingest_owns_it(self, tmp_path):
        """ingest 接了 commit_watermark → chain 不再整体 commit_cursor。"""
        mirror = FakeWatermarkMirror(last_msg_id=120, committed_msg_id=100)
        ingest = FakeStatsIngest(
            stats={"polled": 5, "inserted": 5, "sessions": []})
        ingest.commits_watermark = True
        loop = self._loop(tmp_path, ingest, mirror)
        loop._poll_ingest()
        assert mirror.commit_calls == []             # 不越权 ack 重投区间
        assert mirror.committed_msg_id == 100

    def test_chain_fallback_commit_for_old_ingest(self, tmp_path):
        """旧版 ingest（无该属性）→ 保持 chain 兜底提交（行为不倒退）。"""
        mirror = FakeWatermarkMirror(last_msg_id=120, committed_msg_id=100)
        ingest = FakeStatsIngest(
            stats={"polled": 5, "inserted": 5, "sessions": []})
        loop = self._loop(tmp_path, ingest, mirror)
        assert loop._ingest_commits is False
        loop._poll_ingest()
        assert mirror.commit_calls == [(120, False)]

    def test_close_commit_pending_false_on_poll_failure(self, tmp_path):
        """_poll_failures > 0 → close(commit_pending=False)。"""
        mirror = FakeWatermarkMirror(last_msg_id=120, committed_msg_id=100)
        ingest = FakeStatsIngest(exc=OSError("device offline"))
        loop = self._loop(tmp_path, ingest, mirror)
        loop._poll_ingest()
        assert loop._poll_failures == 1
        loop._close_mirror()
        assert mirror.close_calls == [False]

    def test_close_commit_pending_false_when_pending_range(self, tmp_path):
        """无失败但 mirror 仍有未提交区间（ingest 部分提交）→ 不 flush。"""
        mirror = FakeWatermarkMirror(last_msg_id=120, committed_msg_id=100)
        ingest = FakeStatsIngest(
            stats={"polled": 5, "inserted": 5, "sessions": []})
        ingest.commits_watermark = True              # 由 ingest 提交（此处不提交）
        loop = self._loop(tmp_path, ingest, mirror)
        loop._poll_ingest()
        assert loop._poll_failures == 0
        assert mirror.pending_msg_id_range == (100, 120)
        loop._close_mirror()
        assert mirror.close_calls == [False]

    def test_close_flushes_when_clean_and_nothing_pending(self, tmp_path):
        """无失败 + 无未提交区间 → 维持旧语义 close()（flush 兜底）。"""
        mirror = FakeWatermarkMirror(last_msg_id=120, committed_msg_id=100)
        ingest = FakeStatsIngest(
            stats={"polled": 5, "inserted": 5, "sessions": []})
        loop = self._loop(tmp_path, ingest, mirror)
        loop._poll_ingest()                          # chain 兜底提交 → 120
        assert mirror.pending_msg_id_range is None
        loop._close_mirror()
        assert mirror.close_calls == [True]

    def test_delivery_failure_never_forces_rebuild(self, tmp_path):
        """纯投递失败：initial_sync 不带 force（只回退游标重投）。"""
        class KwMirror(FakeWatermarkMirror):
            def __init__(self, **kw):
                super().__init__(**kw)
                self.sync_calls = []

            def initial_sync(self, *a, **k):
                self.sync_calls.append((a, k))

        mirror = KwMirror(last_msg_id=120, committed_msg_id=100)
        ingest = FakeStatsIngest(exc=OSError("delivery failed"))
        loop = self._loop(tmp_path, ingest, mirror)
        for _ in range(3):
            loop._poll_ingest()                      # 第 3 次触发重同步
        assert mirror.sync_calls == [((), {})]       # 无 force、无位置参数
        assert loop._resyncing is False

    def test_startup_initial_sync_not_forced(self, tmp_path):
        """启动 initial_sync 同样不 force（默认只在镜像损坏时重建）。"""
        class KwMirror(FakeWatermarkMirror):
            def __init__(self, **kw):
                super().__init__(**kw)
                self.sync_calls = []

            def initial_sync(self, *a, **k):
                self.sync_calls.append((a, k))

        mirror = KwMirror(last_msg_id=120, committed_msg_id=100)
        loop = self._loop(tmp_path, FakeStatsIngest(), mirror)
        loop.run(once=True)
        assert mirror.sync_calls == [((), {})]

    def test_real_flow_ingest_commits_chain_does_not_override(self, tmp_path):
        """真 mirror + 真 AgentDB + 真 ingest + 真 chain：部分提交水位不被越权抬高。"""
        from src.interaction.dbchain.agentdb import AgentDB
        from src.interaction.dbchain.identity import IdentityBook
        from src.interaction.dbchain.ingest import DbchainIngest
        from src.interaction.dbchain.mirror import WxMirror

        work = tmp_path / "wxdb"
        work.mkdir(parents=True, exist_ok=True)
        with open(work / "state.json", "w", encoding="utf-8") as f:
            json.dump({"lastMsgId": 100, "meta": {}}, f)

        class RowMirror(WxMirror):
            def poll_once(self):
                for r in self._rows:
                    self.last_msg_id = max(self.last_msg_id, r["msgId"])
                return list(self._rows)

        class FailingAgentDB(AgentDB):
            fail_talker = "wxid_b"

            def transform_batch(self, talker, rows, identity=None):
                if talker == self.fail_talker:
                    raise RuntimeError("db locked")
                return super().transform_batch(talker, rows, identity=identity)

        adb = FailingAgentDB(str(tmp_path / "agent.db"))
        try:
            adb.transform_row("wxid_b", {
                "kind": "text", "text": "旧", "msg_id": 115, "msg_svr_id": 115,
                "create_time": 1700000000000, "is_send": 0,
                "sender_wxid": "wxid_b", "extra": {}})
            mirror = RowMirror(adb_path="adb", work_dir=str(work),
                               adb=object(), lock=False)
            mirror._rows = [_raw_row(110, talker="wxid_a"),
                            _raw_row(115, talker="wxid_b"),
                            _raw_row(120, talker="wxid_b")]
            ingest = DbchainIngest(mirror=mirror, identity=IdentityBook(),
                                   agentdb=adb, owner_nick="陈曦")
            loop = DbChainLoop(mirror=mirror, ingest=ingest,
                               queue=_queue(tmp_path), journey=FakeJourney(),
                               tools=FakeTools(), agentdb=adb)
            assert loop._ingest_commits is True
            loop._poll_ingest()
            # 若 chain 越权整体提交，这里会是 120（把失败区间 ack 掉）
            assert mirror.committed_msg_id == 115
            assert mirror.pending_msg_id_range == (115, 120)
            loop._close_mirror()
            with open(work / "state.json", encoding="utf-8") as f:
                assert json.load(f)["lastMsgId"] == 115
        finally:
            adb.close()
