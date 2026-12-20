# -*- coding: utf-8 -*-
"""test_dbchain_p2.py — dbchain P2 单测（DbChainLoop 分发语义 + main.py 装配分支）。

覆盖（全 fake，不触真机/真 chatlog.db）：
a) run(once=True) 调了 mirror.initial_sync + ingest.poll_once
b) action 条目分发给 journey.process_entry
c) paused 时 action reinsert 不丢
d) allowlist 非白名单 action 挂起（reinsert + 不 dispatch）
e) notify 条目在 dbchain 模式丢弃（friend 保留走 journey）
f) set_on_log_updated 桥：ingest 回调 → 回调收到 LogUpdated 对象
   （session/version/mention_hint 字段对）
g) main.py 静态检查：dbchain 装配分支存在（ast 级，不做整机装配）
"""
import ast
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.interaction.dbchain.chain import DbChainLoop
from src.interaction.dbchain.ingest import DbchainIngest
from src.interaction.loop.unified_queue import UnifiedQueue
from src.shared.types import LogUpdated


# ================================================================ fakes
class FakeDev:
    def wake_and_dim(self):
        self.wake_calls = getattr(self, "wake_calls", 0) + 1

    def restore_screen(self):
        pass


class FakeTools:
    def __init__(self):
        self.dev = FakeDev()


class FakeMirror:
    def __init__(self):
        self.initial_sync_calls = 0
        self.close_calls = 0
        self.mirror_path = "/nonexistent/mirror.db"

    def initial_sync(self):
        self.initial_sync_calls += 1

    def poll_once(self):
        return []

    def close(self):
        self.close_calls += 1


class FakeIngest:
    """模拟 DbchainIngest：记录 poll_once，可手动触发 on_log_updated。"""

    def __init__(self):
        self.poll_calls = 0
        self.on_log_updated = None     # DbChainLoop 构造时会注入桥接回调
        self.identity = None

    def poll_once(self):
        self.poll_calls += 1
        return {"polled": 0, "inserted": 0, "sessions": []}

    def fire(self, session, version, mention_hint):
        """测试手动触发 ingest 的上行回调（模拟写库后回调）。"""
        self.on_log_updated(session, version, mention_hint)


class FakeJourney:
    def __init__(self):
        self.processed = []            # 记录 process_entry 调用
        self.current_entry = None

    def process_entry(self, entry):
        self.processed.append(entry)
        return True


class FakeConfig:
    """模拟 RuntimeConfig：dict 取值 + 热读属性。"""

    def __init__(self, **kv):
        self._kv = kv

    def get(self, key, default=None):
        return self._kv.get(key, default)


def make_loop(queue=None, config=None, journey=None, mirror=None, ingest=None):
    mirror = mirror or FakeMirror()
    ingest = ingest or FakeIngest()
    journey = journey or FakeJourney()
    loop = DbChainLoop(mirror=mirror, ingest=ingest, queue=queue,
                       journey=journey, tools=FakeTools(), config=config)
    return loop, mirror, ingest, journey


# ================================================================ 测试
class DbChainLoopTest(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.mkdtemp(prefix="dbchain_p2_")
        self.queue = UnifiedQueue(
            snapshot_path=os.path.join(self._dir, "queue.json"))

    # ---------------------------------------------------------- a) once 模式
    def test_run_once_calls_initial_sync_and_poll(self):
        """run(once=True)：initial_sync + ingest.poll_once 都被调用。"""
        loop, mirror, ingest, _j = make_loop(queue=self.queue)
        loop.run(once=True)
        self.assertEqual(mirror.initial_sync_calls, 1)
        self.assertEqual(ingest.poll_calls, 1)
        # finally 里 close 被调
        self.assertEqual(mirror.close_calls, 1)

    def test_run_once_initial_sync_retry_then_raise(self):
        """initial_sync 连续失败 3 次后抛 RuntimeError。"""
        loop, mirror, ingest, _j = make_loop(queue=self.queue)
        calls = {"n": 0}

        def failing_sync():
            calls["n"] += 1
            raise OSError("device offline")

        mirror.initial_sync = failing_sync
        loop._sleep = lambda *_a, **_k: None    # 跳过重试等待
        with self.assertRaises(RuntimeError):
            loop.run(once=True)
        self.assertEqual(calls["n"], 3)
        self.assertEqual(ingest.poll_calls, 0)  # sync 失败不进 poll

    # ---------------------------------------------------------- b) action 分发
    def test_action_dispatched_to_journey(self):
        """白名单空 + 非暂停：action 条目走 journey.process_entry。"""
        self.queue.push_action("猫猫群", "<reply>hi</reply>")
        loop, _m, _i, journey = make_loop(queue=self.queue,
                                          config=FakeConfig(paused=False))
        loop.run(once=True)
        self.assertEqual(len(journey.processed), 1)
        self.assertEqual(journey.processed[0].session, "猫猫群")
        self.assertEqual(journey.processed[0].kind, "action")

    # ---------------------------------------------------------- c) paused reinsert
    def test_paused_action_reinserted_not_lost(self):
        """paused=True：action 原样 reinsert，journey 不收到，队列仍保留。"""
        self.queue.push_action("猫猫群", "<reply>hi</reply>")
        loop, _m, _i, journey = make_loop(queue=self.queue,
                                          config=FakeConfig(paused=True))
        loop.run(once=True)
        self.assertEqual(journey.processed, [])
        snap = self.queue.snapshot()
        self.assertEqual(len(snap), 1)
        self.assertEqual(snap[0].session, "猫猫群")
        self.assertEqual(snap[0].kind, "action")

    # ---------------------------------------------------------- d) allowlist hold
    def test_allowlist_holds_non_whitelisted_action(self):
        """session_allowlist 非空且会话不在其中：action 挂起（reinsert），
        journey 不收到。"""
        self.queue.push_action("非白名单群", "<reply>hi</reply>")
        self.queue.push_action("白名单群", "<reply>ok</reply>")
        loop, _m, _i, journey = make_loop(
            queue=self.queue,
            config=FakeConfig(paused=False,
                              session_allowlist=["白名单群"]))
        loop.run(once=True)
        # 只有白名单群的 action 被 dispatch
        self.assertEqual(len(journey.processed), 1)
        self.assertEqual(journey.processed[0].session, "白名单群")
        # 非白名单 action 仍在队列里（挂起不丢）
        snap = self.queue.snapshot()
        self.assertEqual(len(snap), 1)
        self.assertEqual(snap[0].session, "非白名单群")

    # ---------------------------------------------------------- e) notify 丢弃
    def test_notify_dropped_friend_kept(self):
        """dbchain：notify 条目直接丢弃；friend 条目保留走 journey。"""
        self.queue.push_notify(session="猫猫群", mention=False, source="sweep")
        self.queue.push_friend(source="probe_backstop")
        loop, _m, _i, journey = make_loop(queue=self.queue,
                                          config=FakeConfig(paused=False))
        loop.run(once=True)
        # notify 被丢弃：journey 只收到 friend
        self.assertEqual(len(journey.processed), 1)
        self.assertEqual(journey.processed[0].kind, "friend")
        # 队列清空
        self.assertEqual(len(self.queue.snapshot()), 0)

    # ---------------------------------------------------------- f) LogUpdated 桥
    def test_log_updated_bridge(self):
        """ingest.on_log_updated 触发 → set_on_log_updated 回调收到
        LogUpdated 对象，session/version/mention_hint 字段对。"""
        loop, _m, ingest, _j = make_loop(queue=self.queue)
        received = []
        loop.set_on_log_updated(received.append)
        # 模拟 ingest 写库后回调（经 DbChainLoop 构造时注入的桥接 lambda）
        ingest.fire("猫猫群", 7, True)
        self.assertEqual(len(received), 1)
        upd = received[0]
        self.assertIsInstance(upd, LogUpdated)
        self.assertEqual(upd.session, "猫猫群")
        self.assertEqual(upd.version, 7)
        self.assertTrue(upd.mention_hint)

    def test_log_updated_bridge_no_cb_logs_only(self):
        """未 set_on_log_updated 时：ingest 回调不抛（只记日志）。"""
        loop, _m, ingest, _j = make_loop(queue=self.queue)
        ingest.fire("猫猫群", 1, False)  # 不应抛异常

    def test_bridge_installed_on_real_ingest(self):
        """真 DbchainIngest 配 FakeMirror：DbChainLoop 构造时把桥接回调
        注入 ingest.on_log_updated（不改 ingest.py 的关键手法）。"""
        from src.interaction.dbchain.identity import IdentityBook
        import sqlite3
        db = os.path.join(self._dir, "chatlog.db")
        from src.interaction.msglog import message_log
        from src.interaction.dbchain import store
        conn = message_log.connect(db)
        store.init_dbchain_tables(conn)
        identity = IdentityBook()
        real_ingest = DbchainIngest(
            mirror=FakeMirror(), identity=identity, conn=conn,
            owner_nick="陈曦", on_log_updated=None)
        loop, _m, _i, _j = make_loop(queue=self.queue, ingest=real_ingest)
        # 构造后 ingest.on_log_updated 已被替换为桥接回调
        self.assertTrue(callable(real_ingest.on_log_updated))
        received = []
        loop.set_on_log_updated(received.append)
        real_ingest.on_log_updated("测试会话", 3, False)
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0].session, "测试会话")
        self.assertEqual(received[0].version, 3)
        conn.close()

    # ---------------------------------------------------------- 轮询失败重同步
    def test_poll_failure_triggers_resync_after_n(self):
        """ingest.poll_once 连续失败 N 次后触发 mirror.initial_sync()。"""
        loop, mirror, ingest, _j = make_loop(queue=self.queue)
        sync_calls = {"n": mirror.initial_sync_calls}

        def counting_sync():
            sync_calls["n"] += 1

        mirror.initial_sync = counting_sync
        ingest.poll_once = lambda: (_ for _ in ()).throw(OSError("boom"))
        for _ in range(3):
            loop._poll_ingest()
        # 第 3 次失败后触发重同步（RESYNC_AFTER_FAILURES=3）
        self.assertGreaterEqual(sync_calls["n"], 1)


# ================================================================ main.py 静态检查
class MainAssemblyStaticTest(unittest.TestCase):
    """main.py dbchain 装配分支静态检查（不做整机装配，不触设备）。"""

    def _source(self):
        main_py = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "src", "main.py")
        with open(main_py, encoding="utf-8") as f:
            return f.read()

    def test_dbchain_branch_present(self):
        """_assemble_interaction 里存在 interaction_mode == "dbchain" 分支。"""
        src = self._source()
        self.assertIn('"dbchain"', src)
        self.assertIn("dbchain_mode", src)

    def test_dbchain_components_assembled(self):
        """dbchain 分支装配 WxMirror/IdentityBook/DbchainIngest/DbChainLoop，
        并放入 comp['dbchain']。"""
        src = self._source()
        for name in ("WxMirror", "IdentityBook", "DbchainIngest",
                     "DbChainLoop"):
            self.assertIn(name, src)
        self.assertIn('comp["dbchain"]', src)

    def test_no_scanner_watcher_in_dbchain(self):
        """dbchain 分支不创建 scanner/watcher/bridge（条件化保护）。"""
        src = self._source()
        self.assertIn("if not dbchain_mode:", src)

    def test_loop_log_updated_wiring(self):
        """决策接线段对 comp['loop'] 做 hasattr set_on_log_updated 探测接线。"""
        src = self._source()
        self.assertIn('hasattr(comp["loop"], "set_on_log_updated")', src)

    def test_roster_sweep_skipped_in_dbchain(self):
        """main() roster_sweep 段有 dbchain 模式跳过逻辑。"""
        src = self._source()
        self.assertIn("跳过 roster sweep", src)
        self.assertIn('interaction_mode") == "dbchain"', src)

    def test_bridge_guarded(self):
        """bridge.start()/bridge_stop.set() 用 comp.get(...) 守卫
        （dbchain 模式无 bridge）。"""
        src = self._source()
        self.assertIn('comp.get("bridge")', src)
        self.assertIn('comp.get("bridge_stop")', src)

    def test_main_py_parses(self):
        """main.py ast 解析通过（import 不炸的最低保证）。"""
        ast.parse(self._source())

    def test_import_main(self):
        """import src.main 不抛（模块级语法/import 依赖完整）。"""
        import src.main  # noqa: F401


if __name__ == "__main__":
    unittest.main()
