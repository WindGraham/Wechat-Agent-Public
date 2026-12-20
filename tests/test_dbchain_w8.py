# -*- coding: utf-8 -*-
"""test_dbchain_w8.py — R5 修复：mirror 游标「投递确认后才提交」（不触真机）。

覆盖的丢消息缺陷（R5 审查）：
- 旧实现 poll_once 一返回就 _save_state() 推进 last_msgId → 下游任一步失败
  （ingest 逐 talker 捕获异常只记 log / 回调抛错 / 进程被杀）⇒ 该批永久丢失；
  chain 连续 3 轮失败又 initial_sync() 把水位抬到 max(msgId)，积压全部跳过。
- 新实现：读取游标（内存 last_msg_id）与持久化游标（state.json lastMsgId =
  committed_msg_id）分离；poll_once 只推读取游标，commit_cursor() 才落盘；
  重启时 initial_sync() 把读取游标回退到持久化游标（绝不抬到 max），
  未投递区间因此被重投。

全部用 FakeAdb + 本地加密小库（复用 test_dbchain_p0 的造数工具），不碰真机。
"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.interaction.dbchain import mirror
from tests.test_dbchain_p0 import (FakeAdb, KEY_PASS, SALT, encrypt_db,
                                   encrypt_page, make_plain_db, make_wal, PS)

MSG_KEYS = set(mirror.SELECT_COLS)


class _StubDevice:
    """只统计调用的设备桩：用于「投递失败不得重建镜像」的断言。"""

    def __init__(self, inner):
        self.inner = inner
        self.find_db_calls = 0
        self.pull_calls = 0
        self.full_pull_calls = 0      # 整库 pull（_pull_full）＝镜像重建标志

    def find_db(self, acct_dir):
        self.find_db_calls += 1
        return self.inner.find_db(acct_dir)

    def shell(self, cmd):
        return self.inner.shell(cmd)

    def pull(self, remote, local):
        self.pull_calls += 1
        if remote.endswith("/."):     # _pull_full 的整库拉取
            self.full_pull_calls += 1
        return self.inner.pull(remote, local)


class MirrorCursorTestBase(unittest.TestCase):
    """公共夹具：设备侧加密库 + 可选 WAL，work_dir 可复用（模拟进程重启）。"""

    WAL_SALT = (0x1111, 0x2222)

    def setUp(self):
        self._dir = tempfile.mkdtemp(prefix="dbchain_w8_")
        self.dev = os.path.join(self._dir, "dev")
        self.work = os.path.join(self._dir, "work")
        os.makedirs(self.dev)
        os.makedirs(self.work)
        self.plain_src = os.path.join(self._dir, "plain_src.db")
        self.msg_ids = make_plain_db(self.plain_src)          # [1, 2, 3]
        self.key = mirror.derive_key(KEY_PASS, SALT)
        self._reencrypt_device_db()
        self.adb = FakeAdb(self.dev, self.work)
        self.instances = []

    def tearDown(self):
        shutil.rmtree(self._dir, ignore_errors=True)

    # ---------------------------------------------------------------- 造数
    def _reencrypt_device_db(self):
        encrypt_db(self.plain_src, os.path.join(self.dev, "EnMicroMsg.db"), self.key)

    def _write_device_wal(self):
        """把当前明文库全页写成设备侧 WAL（模拟微信持续写 WAL，salt 固定）。"""
        plain_data = open(self.plain_src, "rb").read()
        pages = [(i + 1, encrypt_page(self.key, plain_data[i * PS:(i + 1) * PS], i + 1))
                 for i in range(len(plain_data) // PS)]
        open(os.path.join(self.dev, "EnMicroMsg.db-wal"), "wb").write(
            make_wal(pages, salt=self.WAL_SALT))

    def _append_device_msg(self, msg_id):
        """设备侧追加一条消息：整库重加密 + 重写 WAL（salt 不变 → 增量帧）。"""
        import sqlite3
        conn = sqlite3.connect(self.plain_src)
        conn.execute("INSERT INTO message VALUES (?,?,?,?,?,?,?,?)",
                     (msg_id, 1000 + msg_id, 1, 0, 1700000000000 + msg_id,
                      "wxid_a", "new" + str(msg_id), ""))
        conn.commit()
        conn.close()
        self._reencrypt_device_db()
        self._write_device_wal()

    def _append_device_msgs(self, upto):
        for mid in range(max(self.msg_ids) + 1, upto + 1):
            self._append_device_msg(mid)
        return list(range(max(self.msg_ids) + 1, upto + 1))

    # ---------------------------------------------------------------- 实例
    def new_mirror(self):
        """新建实例 = 模拟进程重启（同 work_dir，重新读 state.json）。

        「重启」前先释放旧实例的 work_dir 锁（真实进程退出会释放 flock，
        测试里旧实例仍存活，必须显式释放才能模拟重启）。
        """
        for prev in self.instances:
            prev._release_lock()
        m = mirror.WxMirror(adb_path="/nonexistent/adb", work_dir=self.work,
                            key=KEY_PASS, adb=self.adb)
        self.instances.append(m)
        return m

    def state_on_disk(self):
        with open(os.path.join(self.work, "state.json"), encoding="utf-8") as f:
            return json.load(f)["lastMsgId"]

    def state_exists(self):
        return os.path.exists(os.path.join(self.work, "state.json"))

    def state_value(self):
        """盘上水位（无 state.json 返回 None）。"""
        return self.state_on_disk() if self.state_exists() else None

    def assert_rows(self, rows, expect_ids, watermark=None):
        """断言 poll 返回的 msgId 序列。

        R2 P2 起查询用 `msgId >= 水位`（rowid 复用不漏消息），因此**水位那一行
        会被重复返回**（下游幂等去重）。传 watermark 时把这一行计入期望。
        """
        ids = [r["msgId"] for r in rows]
        expect = list(expect_ids)
        if watermark is not None:
            self.assertTrue(ids and ids[0] == watermark,
                            f"首行应为水位行 {watermark}，实得 {ids}")
            expect = [watermark] + expect
        self.assertEqual(ids, expect)
        for r in rows:
            self.assertEqual(set(r.keys()), MSG_KEYS)


class CursorCommitSemanticsTest(MirrorCursorTestBase):
    """正常轮次：poll → commit → 重启不重投；未 commit 重启必重投。"""

    def test_poll_does_not_persist_cursor_until_commit(self):
        """poll_once 只推读取游标，绝不写 state.json。"""
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        self.assertEqual(m.committed_msg_id, max(self.msg_ids))
        self.assertEqual(self.state_on_disk(), max(self.msg_ids))  # 首次水位初始化

        self._append_device_msgs(5)                    # 设备侧来 4、5
        rows = m.poll_once()
        self.assert_rows(rows, [4, 5], watermark=3)
        self.assertEqual(m.last_msg_id, 5)             # 读取游标前进
        self.assertEqual(m.committed_msg_id, 3)        # 持久化游标不动
        self.assertEqual(self.state_on_disk(), 3)      # ← 关键：没落盘
        self.assertEqual(m.pending_msg_id_range, (3, 5))

        self.assertTrue(m.commit_cursor(5))            # 投递确认
        self.assertEqual(self.state_on_disk(), 5)
        self.assertIsNone(m.pending_msg_id_range)
        self.assertFalse(m.commit_cursor(5))           # 幂等：重复提交不写盘

    def test_normal_round_commit_then_restart_no_replay(self):
        """正常轮次：poll → commit → 重启（新实例读 state.json）→ 不重投。"""
        self._write_device_wal()
        m1 = self.new_mirror()
        m1.initial_sync()
        self._append_device_msgs(5)
        self.assert_rows(m1.poll_once(), [4, 5], watermark=3)
        m1.commit_cursor(5)
        m1.close()

        m2 = self.new_mirror()                          # 重启
        self.assertEqual(m2.committed_msg_id, 5)
        m2.initial_sync()
        self.assertEqual(m2.last_msg_id, 5)
        self.assert_rows(m2.poll_once(), [], watermark=5)   # 无新消息（仅水位行）
        self.assert_rows(m2.poll_once(), [], watermark=5)

    def test_delivery_failure_replays_uncommitted_tail(self):
        """核心场景：10 条只 commit 前 4 条 → 重启后重新返回后 6 条（不丢）。"""
        self._write_device_wal()
        m1 = self.new_mirror()
        m1.initial_sync()
        self._append_device_msgs(10)
        rows = m1.poll_once()
        self.assert_rows(rows, [4, 5, 6, 7, 8, 9, 10], watermark=3)

        # 下游只成功投递了前 4 条（4/5/6/7），其余 3 条失败 → 只 commit 到 7
        self.assertTrue(m1.commit_cursor(7))
        self.assertEqual(self.state_on_disk(), 7)
        self.assertEqual(m1.pending_msg_id_range, (7, 10))
        # 旧实现此时 state.json 已是 10 → 后 3 条永久丢失

        m2 = self.new_mirror()                          # 模拟进程重启
        self.assertEqual(m2.committed_msg_id, 7)        # 只恢复已确认水位
        m2.initial_sync()
        self.assertEqual(m2.last_msg_id, 7)             # 不抬到 max(msgId)=10
        replay = m2.poll_once()
        self.assert_rows(replay, [8, 9, 10], watermark=7)            # ← 未投递区间重投，不丢
        m2.commit_cursor(10)
        self.assertEqual(self.state_on_disk(), 10)
        m3 = self.new_mirror()
        m3.initial_sync()
        self.assert_rows(m3.poll_once(), [], watermark=10)  # 重投后不再重复

    def test_close_without_commit_replays_on_restart(self):
        """未 commit 就 close → 重启 → 重投（close 的 pending 语义）。"""
        self._write_device_wal()
        m1 = self.new_mirror()
        m1.initial_sync()
        self._append_device_msgs(6)
        self.assert_rows(m1.poll_once(), [4, 5, 6], watermark=3)
        self.assertEqual(self.state_on_disk(), 3)
        m1.close(commit_pending=False)                  # 投递未确认
        self.assertEqual(self.state_on_disk(), 3)       # 盘上水位没动
        self.assertEqual(m1.pending_msg_id_range, (3, 6))

        m2 = self.new_mirror()
        m2.initial_sync()
        self.assertEqual(m2.last_msg_id, 3)
        self.assert_rows(m2.poll_once(), [4, 5, 6], watermark=3)     # 重投

    def test_close_default_flushes_after_delivery(self):
        """兼容语义：close() 默认 flush 已投递区间（调用方保证已投递）。"""
        self._write_device_wal()
        m1 = self.new_mirror()
        m1.initial_sync()
        self._append_device_msgs(6)
        self.assert_rows(m1.poll_once(), [4, 5, 6], watermark=3)
        m1.close()                                      # 默认 commit_pending=True
        self.assertEqual(self.state_on_disk(), 6)
        m2 = self.new_mirror()
        m2.initial_sync()
        self.assert_rows(m2.poll_once(), [], watermark=6)   # 已 flush，不重投

    def test_commit_cursor_no_backward_without_force(self):
        """commit_cursor 回退保护：不 force 不回退，force 才允许。"""
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        self._append_device_msgs(8)
        self.assert_rows(m.poll_once(), [4, 5, 6, 7, 8], watermark=3)
        self.assertTrue(m.commit_cursor(8))
        self.assertEqual(self.state_on_disk(), 8)

        self.assertFalse(m.commit_cursor(5))            # 回退被拒
        self.assertEqual(m.committed_msg_id, 8)
        self.assertEqual(self.state_on_disk(), 8)
        self.assertTrue(m.commit_cursor(5, force=True))  # 显式 force 才回退
        self.assertEqual(m.committed_msg_id, 5)
        self.assertEqual(self.state_on_disk(), 5)
        # force 回退后重启从 5 重投 6/7/8
        m2 = self.new_mirror()
        m2.initial_sync()
        self.assert_rows(m2.poll_once(), [6, 7, 8], watermark=5)

    def test_commit_cursor_rejects_beyond_read_cursor(self):
        """不能提交没投递过的水位（防老病根复发）。"""
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        self._append_device_msgs(5)
        self.assert_rows(m.poll_once(), [4, 5], watermark=3)
        self.assertFalse(m.commit_cursor(99))           # 超过读取游标 5 → 拒绝
        self.assertEqual(m.committed_msg_id, 3)
        self.assertEqual(self.state_on_disk(), 3)


class InitialSyncRollbackTest(MirrorCursorTestBase):
    """initial_sync 的游标语义：回退到持久化水位，且不因投递失败而重建。"""

    def test_initial_sync_does_not_rebuild_on_delivery_failure(self):
        """投递失败后 initial_sync 只恢复游标，不重建镜像（不掩盖丢消息）。"""
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        self._append_device_msgs(6)
        self.assert_rows(m.poll_once(), [4, 5, 6], watermark=3)
        m.commit_cursor(4)                              # 只投递成功 4
        stub = _StubDevice(self.adb)
        m.device = stub
        m.initial_sync = mock.Mock(wraps=m.initial_sync)   # 统计调用次数

        rebuilt = m.initial_sync()                      # chain 连续失败后的重同步
        self.assertFalse(rebuilt)
        self.assertEqual(stub.full_pull_calls, 0)       # 没重建镜像（未拉整库）
        self.assertEqual(stub.find_db_calls, 1)         # 只定位设备库路径
        self.assertEqual(m.committed_msg_id, 4)         # 水位没被抬高
        self.assertEqual(m.last_msg_id, 4)              # 读取游标回退到持久化水位
        self.assert_rows(m.poll_once(), [5, 6], watermark=4)         # 积压可重投
        self.assertEqual(m.initial_sync.call_count, 1)

    def test_initial_sync_force_rebuilds_but_keeps_cursor(self):
        """镜像损坏时 force 重建，但游标仍回退到持久化水位（不跳积压）。"""
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        self._append_device_msgs(6)
        self.assert_rows(m.poll_once(), [4, 5, 6], watermark=3)
        m.commit_cursor(4)
        stub = _StubDevice(self.adb)
        m.device = stub

        self.assertTrue(m.initial_sync(force=True))     # 镜像损坏 → 重建
        self.assertEqual(stub.find_db_calls, 1)
        self.assertEqual(m.committed_msg_id, 4)
        self.assertEqual(m.last_msg_id, 4)
        self.assert_rows(m.poll_once(), [5, 6], watermark=4)         # 重建后积压仍在

    def test_first_run_initializes_watermark(self):
        """首次运行（无 state.json）才把水位初始化到 max(msgId)，不灌全历史。"""
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        self.assertEqual(self.state_on_disk(), max(self.msg_ids))
        self.assertEqual(m.committed_msg_id, max(self.msg_ids))
        self.assertEqual(m.last_msg_id, max(self.msg_ids))
        self.assert_rows(m.poll_once(), [], watermark=3)

    def test_cursor_clamped_when_mirror_shrinks(self):
        """镜像回退（设备库被换/重建）→ 水位下调到镜像 max，否则积压永远查不到。"""
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        self._append_device_msgs(9)
        self.assert_rows(m.poll_once(), [4, 5, 6, 7, 8, 9], watermark=3)
        m.commit_cursor(9)
        self.assertEqual(self.state_on_disk(), 9)

        # 设备侧库回退到只有 msgId 1..5（且无 WAL）
        import sqlite3
        conn = sqlite3.connect(self.plain_src)
        conn.execute("DELETE FROM message WHERE msgId > 5")
        conn.commit()
        conn.close()
        self._reencrypt_device_db()
        os.remove(os.path.join(self.dev, "EnMicroMsg.db-wal"))

        m2 = self.new_mirror()
        m2.initial_sync(force=True)
        self.assertEqual(m2.committed_msg_id, 5)
        self.assertEqual(m2.last_msg_id, 5)
        self.assertEqual(self.state_on_disk(), 5)
        # 设备侧已无 WAL → poll 直接返回 []（不查库、无水位行）
        self.assertEqual(m2.poll_once(), [])

    def test_salt_change_rebuild_keeps_cursor_no_replay_gap(self):
        """salt 变化（微信 checkpoint）→ 只重建镜像，游标不动，不跳积压。"""
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        self._append_device_msgs(5)
        self.assert_rows(m.poll_once(), [4, 5], watermark=3)
        m.commit_cursor(4)                              # 5 未确认投递
        self.assertEqual(m.last_msg_id, 5)

        # 设备侧 WAL 换 salt（checkpoint 换 WAL）
        plain_data = open(self.plain_src, "rb").read()
        pages = [(i + 1, encrypt_page(self.key, plain_data[i * PS:(i + 1) * PS], i + 1))
                 for i in range(len(plain_data) // PS)]
        open(os.path.join(self.dev, "EnMicroMsg.db-wal"), "wb").write(
            make_wal(pages, salt=(0xAAAA, 0xBBBB)))

        self.assert_rows(m.poll_once(), [], watermark=5)  # 本轮重建，无增量
        self.assertEqual(m.committed_msg_id, 4)         # 持久化游标没动
        self.assertEqual(m.last_msg_id, 5)              # 读取游标也没回退（同会话）
        self.assert_rows(m.poll_once(), [], watermark=5)  # salt 已同步，无新行
        self.assertEqual(m._salt, (0xAAAA, 0xBBBB))

    def test_restart_salt_baseline_follows_device_wal(self):
        """重启 + 设备库指纹变化（停机期间 checkpoint）→ **重建**，盐随新 WAL。

        2026-09-09 策略变更：旧策略"重启不重建、只跟盐基线"在真机上把镜像搞成
        malformed——checkpoint 把 WAL 帧搬进主库后我们拿不到那些帧，照旧套用新
        WAL 就自相矛盾。现在启动时只要设备库指纹变了就重建（≈6s），
        未确认投递的水位语义不变（重建后仍从 committed 差分重投）。
        """
        self._write_device_wal()
        m1 = self.new_mirror()
        m1.initial_sync()
        self._append_device_msgs(5)
        self.assert_rows(m1.poll_once(), [4, 5], watermark=3)
        m1.commit_cursor(4)
        m1.close(commit_pending=False)

        # 设备侧换 salt（checkpoint）
        plain_data = open(self.plain_src, "rb").read()
        pages = [(i + 1, encrypt_page(self.key, plain_data[i * PS:(i + 1) * PS], i + 1))
                 for i in range(len(plain_data) // PS)]
        open(os.path.join(self.dev, "EnMicroMsg.db-wal"), "wb").write(
            make_wal(pages, salt=(0xAAAA, 0xBBBB)))

        m2 = self.new_mirror()
        rebuilt = m2.initial_sync()
        self.assertTrue(rebuilt, "设备库指纹变化 → 启动即重建（安全优先）")
        # state 里存的盐可能陈旧（设备已 checkpoint）；首轮 poll 必须刷新基线，
        # 且**不能**空转一轮（积压延后）
        rows = m2.poll_once()
        self.assertEqual(m2._salt, (0xAAAA, 0xBBBB))
        self.assert_rows(rows, [5], watermark=4)

    def test_restart_after_salt_change_replays_uncommitted(self):
        """salt 变化 + 重启：未确认投递的 5 仍会重投。"""
        self._write_device_wal()
        m1 = self.new_mirror()
        m1.initial_sync()
        self._append_device_msgs(5)
        self.assert_rows(m1.poll_once(), [4, 5], watermark=3)
        m1.commit_cursor(4)
        m1.close(commit_pending=False)

        plain_data = open(self.plain_src, "rb").read()
        pages = [(i + 1, encrypt_page(self.key, plain_data[i * PS:(i + 1) * PS], i + 1))
                 for i in range(len(plain_data) // PS)]
        open(os.path.join(self.dev, "EnMicroMsg.db-wal"), "wb").write(
            make_wal(pages, salt=(0xAAAA, 0xBBBB)))

        m2 = self.new_mirror()
        m2.initial_sync()
        self.assertEqual(m2.last_msg_id, 4)
        self.assert_rows(m2.poll_once(), [5], watermark=4)           # 重投未确认的那条


class RunLoopAutoCommitTest(MirrorCursorTestBase):
    """run(callback, stop_event) 的自动 commit 语义与失败不提交。"""

    def _stop(self, n):
        stop = mock.Mock()
        stop.is_set.side_effect = [False] * (n - 1) + [True]
        return stop

    def _presync(self, m):
        """先建立镜像+游标基线（run() 自己也会调 initial_sync，这里模拟基线已就绪）。"""
        m.initial_sync = mock.Mock(wraps=m.initial_sync)
        m.initial_sync()
        return m

    def test_run_auto_commits_after_callback_returns(self):
        self._write_device_wal()
        m = self.new_mirror()
        m.poll_interval = 0.01
        self._presync(m)
        self._append_device_msgs(5)
        got = []
        m.run(lambda ms: got.extend(ms), self._stop(2))
        self.assertEqual([x["msgId"] for x in got], [3, 4, 5])  # 首行是水位行
        self.assertEqual(m.committed_msg_id, 5)         # callback 返回 → 自动 commit
        self.assertEqual(self.state_on_disk(), 5)
        m2 = self.new_mirror()
        m2.initial_sync()
        self.assert_rows(m2.poll_once(), [], watermark=5)  # 重启不重投

    def test_run_does_not_commit_when_callback_raises(self):
        """callback 抛异常（投递失败）→ 不提交，该批留待重投。"""
        self._write_device_wal()
        m = self.new_mirror()
        m.poll_interval = 0.01
        self._presync(m)
        self._append_device_msgs(5)
        seen = []

        def bad(msgs):
            seen.extend(x["msgId"] for x in msgs)
            raise RuntimeError("投递失败")

        m.run(bad, self._stop(2))
        self.assertEqual(seen, [3, 4, 5])          # 首行是水位行
        self.assertEqual(m.committed_msg_id, 3)         # 没提交
        self.assertEqual(self.state_on_disk(), 3)

        m2 = self.new_mirror()                          # 重启重投
        m2.initial_sync()
        self.assert_rows(m2.poll_once(), [4, 5], watermark=3)

    def test_run_recovery_does_not_rebuild_mirror_on_callback_failure(self):
        """连续投递失败 → run 的重建路径不得抬高游标（fake 统计重建次数）。"""
        self._write_device_wal()
        m = self.new_mirror()
        m.poll_interval = 0.01
        self._presync(m)
        self._append_device_msgs(5)
        stub = _StubDevice(self.adb)
        m.device = stub

        def bad(msgs):
            raise RuntimeError("投递失败")

        with mock.patch.object(mirror, "REBUILD_MIN_INTERVAL_S", 0.0):
            m.run(bad, self._stop(4))                   # 3 轮投递失败 + 1 轮退出判定
        self.assertGreaterEqual(stub.full_pull_calls, 1)  # 重建只发生在镜像侧
        self.assertEqual(m.committed_msg_id, 3)         # 游标没被抬高
        self.assertEqual(self.state_on_disk(), 3)
        self.assertEqual(m.last_msg_id, 5)
        m2 = self.new_mirror()
        m2.initial_sync()
        self.assert_rows(m2.poll_once(), [4, 5], watermark=3)   # 积压可重投

    def test_run_stop_return_false_commits_before_stop(self):
        """callback 返回 False 请求停止：先提交再停，不重投已投递批。"""
        self._write_device_wal()
        m = self.new_mirror()
        m.poll_interval = 0.01
        self._presync(m)
        self._append_device_msgs(5)
        m.run(lambda ms: False, self._stop(3))
        self.assertEqual(m.committed_msg_id, 5)
        self.assertEqual(self.state_on_disk(), 5)


class BackwardCompatTest(MirrorCursorTestBase):
    """兼容性：旧调用点（poll_once 返回行 + run 自动 commit）行为不变。"""

    def test_poll_once_signature_and_row_shape_unchanged(self):
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        self._append_device_msgs(5)
        rows = m.poll_once()
        self.assertIsInstance(rows, list)
        self.assert_rows(rows, [4, 5], watermark=3)
        self.assertEqual(rows[0]["talker"], "wxid_a")
        self.assertIn("content", rows[0])
        self.assertIn("imgPath", rows[0])

    def test_poll_once_requires_initial_sync(self):
        m = self.new_mirror()
        with self.assertRaises(RuntimeError):
            m.poll_once()

    def test_new_instance_loads_state_in_constructor(self):
        """新实例构造即读 state.json（未 initial_sync 也能拿到持久化水位）。"""
        self._write_device_wal()
        m1 = self.new_mirror()
        m1.initial_sync()
        self._append_device_msgs(5)
        self.assert_rows(m1.poll_once(), [4, 5], watermark=3)
        m1.commit_cursor(5)
        m2 = self.new_mirror()
        self.assertEqual(m2.committed_msg_id, 5)


if __name__ == "__main__":
    unittest.main()


class _FakeAgentDb:
    """极简 AgentDB 桩：只提供 commit_watermark 需要的 conn/messages 表。"""

    def __init__(self, path, stored=()):
        import sqlite3
        self.conn = sqlite3.connect(path)
        self.conn.execute("CREATE TABLE IF NOT EXISTS messages("
                          "talker TEXT, wx_msg_id INTEGER)")
        for talker, mid in stored:
            self.conn.execute("INSERT INTO messages VALUES (?,?)", (talker, mid))
        self.conn.commit()


class CommitWatermarkTest(MirrorCursorTestBase):
    """ingest 层应调的 API：按「投递成功范围」提交水位（部分 talker 失败）。"""

    def _rows(self, m):
        self._write_device_wal()
        m.initial_sync()
        self._append_device_msgs(10)
        return m.poll_once()

    def _agentdb(self, stored=()):
        return _FakeAgentDb(os.path.join(self._dir, "agent.db"), stored)

    def test_full_success_commits_whole_batch(self):
        m = self.new_mirror()
        rows = self._rows(m)
        db = self._agentdb()
        upto = m.commit_watermark(rows, agentdb=db, ingest_result={"sessions": []})
        self.assertEqual(upto, 10)
        self.assertEqual(self.state_on_disk(), 10)
        self.assertIsNone(m.pending_msg_id_range)

    def test_failed_talker_all_rows_blocks_commit(self):
        """失败 talker 这批一条没落库 → 本批不提交（整批重投，不丢）。"""
        m = self.new_mirror()
        rows = self._rows(m)
        db = self._agentdb()                     # 库里没有任何 wxid_a 行
        upto = m.commit_watermark(
            rows, agentdb=db,
            ingest_result={"errors": [{"talker": "wxid_a", "error": "boom"}]})
        self.assertIsNone(upto)
        self.assertEqual(m.committed_msg_id, 3)  # 水位停在初始
        self.assertEqual(self.state_on_disk(), 3)
        # 重启后整批重投
        m2 = self.new_mirror()
        m2.initial_sync()
        self.assert_rows(m2.poll_once(), [4, 5, 6, 7, 8, 9, 10], watermark=3)

    def test_partially_stored_talker_commits_only_stored(self):
        """失败 talker 只落了前几行 → 只提交到已落库水位，之后的行重投。"""
        m = self.new_mirror()
        rows = self._rows(m)
        db = self._agentdb([("wxid_a", 4), ("wxid_a", 5), ("wxid_a", 6)])
        upto = m.commit_watermark(
            rows, agentdb=db,
            ingest_result={"errors": [{"talker": "wxid_a", "error": "boom"}]})
        self.assertEqual(upto, 6)
        self.assertEqual(self.state_on_disk(), 6)
        m2 = self.new_mirror()
        m2.initial_sync()
        self.assert_rows(m2.poll_once(), [7, 8, 9, 10], watermark=6)   # 未落库的重投

    def test_mixed_talkers_min_boundary(self):
        """多 talker：水位取 min（失败 talker 卡住它之后的所有行）。"""
        m = self.new_mirror()
        self._write_device_wal()
        m.initial_sync()
        import sqlite3
        conn = sqlite3.connect(self.plain_src)
        for mid in range(4, 11):
            talker = "wxid_a" if mid <= 6 else "wxid_b"
            conn.execute("INSERT INTO message VALUES (?,?,?,?,?,?,?,?)",
                         (mid, 1000 + mid, 1, 0, 1700000000000 + mid, talker,
                          "c" + str(mid), ""))
        conn.commit()
        conn.close()
        self._reencrypt_device_db()
        self._write_device_wal()
        rows = m.poll_once()
        db = self._agentdb([("wxid_b", 7), ("wxid_b", 8), ("wxid_b", 9),
                            ("wxid_b", 10)])
        upto = m.commit_watermark(
            rows, agentdb=db,
            ingest_result={"errors": [{"talker": "wxid_a", "error": "boom"}]})
        self.assertIsNone(upto)        # wxid_a 全失败 → 本批整体不提交
        self.assertEqual(m.committed_msg_id, 3)
        self.assertEqual(self.state_on_disk(), 3)

    def test_no_errors_commits_max(self):
        m = self.new_mirror()
        rows = self._rows(m)
        upto = m.commit_watermark(rows)          # 无 agentdb/无 errors
        self.assertEqual(upto, 10)
        self.assertEqual(self.state_on_disk(), 10)

    def test_empty_rows_noop(self):
        m = self.new_mirror()
        self._write_device_wal()
        m.initial_sync()
        self.assertIsNone(m.commit_watermark([]))
        self.assertEqual(m.committed_msg_id, 3)


# ================================================================ R2 深审修复
class StaleLocalWalTest(MirrorCursorTestBase):
    """R2 P0：本地陈旧 WAL 绝不能被应用到新镜像（自伤循环）。"""

    def _poison_local_wal(self):
        """放一份「指向镜像外页号」的本地 WAL：一旦被 apply 立即 malformed。"""
        plain = open(self.plain_src, "rb").read()
        pages = [(161223, encrypt_page(self.key, plain[:PS], 161223))]
        wal = make_wal(pages, salt=(0xAAAA, 0xBBBB))
        open(os.path.join(self.work, "EnMicroMsg.db-wal"), "wb").write(wal)
        return wal

    def test_rebuild_ignores_stale_local_wal_when_device_has_none(self):
        """设备侧无 WAL + 本地有旧 WAL → 重建必须成功（旧实现 malformed）。"""
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        os.remove(os.path.join(self.dev, "EnMicroMsg.db-wal"))   # 设备侧 checkpoint
        self._poison_local_wal()

        m.initial_sync(force=True)          # 旧实现这里抛 malformed
        ok, detail = m._mirror_health(force=True)
        self.assertTrue(ok, detail)
        self.assertFalse(os.path.exists(os.path.join(self.work, "EnMicroMsg.db-wal")))
        self.assertEqual(m._mirror_max_msg_id(), max(self.msg_ids))
        self.assertEqual(m.poll_once(), [])          # 设备无 WAL → 无增量

    def test_poll_clears_local_wal_when_device_wal_disappears(self):
        """poll 时设备 WAL 消失 → 本地副本被清掉，不再 parse 旧帧。"""
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        self.assert_rows(m.poll_once(), [], watermark=3)
        os.remove(os.path.join(self.dev, "EnMicroMsg.db-wal"))
        self.assertEqual(m.poll_once(), [])          # no_wal 分支
        self.assertFalse(os.path.exists(os.path.join(self.work, "EnMicroMsg.db-wal")))
        # 本地副本已清 → 重新拉一次会得到 no_wal（salt 基线随之清空）
        status, _, dev_stat = m._pull_wal_stable(f"{m._device_db}-wal")
        self.assertEqual(status, "no_wal")
        self.assertIsNone(dev_stat)

    def test_pull_full_reports_wal_absence(self):
        self._write_device_wal()
        m = self.new_mirror()
        db = os.path.join(self.dev, "EnMicroMsg.db")
        self.assertTrue(m._pull_full(db)["wal"])
        os.remove(os.path.join(self.dev, "EnMicroMsg.db-wal"))
        self.assertFalse(m._pull_full(db)["wal"])


class PullFailureTest(MirrorCursorTestBase):
    """R2 P1-2：pull 失败必须抛错，绝不静默空转。"""

    def test_poll_raises_when_pull_fails(self):
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        self._append_device_msgs(5)
        self.adb.fail_pull = True
        with self.assertRaises(RuntimeError) as ctx:
            m.poll_once()
        self.assertIn("WAL", str(ctx.exception))
        self.assertEqual(m.committed_msg_id, 3)      # 游标没动
        self.adb.fail_pull = False
        self.assert_rows(m.poll_once(), [4, 5], watermark=3)

    def test_pull_wal_stable_returns_failed_status(self):
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        m._last_wal_applied = None                    # 逼它真去 pull
        self.adb.fail_pull = True
        status, why, _ = m._pull_wal_stable(f"{m._device_db}-wal")
        self.assertEqual(status, "failed")
        self.assertTrue(why)

    def test_rebuild_raises_when_pull_fails(self):
        self._write_device_wal()
        m = self.new_mirror()
        self.adb.fail_pull = True
        with self.assertRaises(RuntimeError):
            m.initial_sync(force=True)


class WalResetNotResyncTest(MirrorCursorTestBase):
    """R2 P1-1：WAL reset（checkpoint）不触发全量重同步；缺口才重建+限流。"""

    def _rewrite_device_wal(self, salt, ckpt=0, n_msgs=None):
        """重写设备 WAL：可指定 salt/ckpt/消息数（模拟 checkpoint 重置）。"""
        plain = open(self.plain_src, "rb").read()
        pages = [(i + 1, encrypt_page(self.key, plain[i * PS:(i + 1) * PS], i + 1))
                 for i in range(len(plain) // PS)]
        open(os.path.join(self.dev, "EnMicroMsg.db-wal"), "wb").write(
            make_wal(pages, salt=salt, ckpt=ckpt))

    def _touch_device_db(self, msg_id):
        """改设备库本体（重加密）→ 设备库 stat 变化（W5：重建的必要条件）。"""
        import sqlite3
        conn = sqlite3.connect(self.plain_src)
        conn.execute("INSERT INTO message VALUES (?,?,?,?,?,?,?,?)",
                     (msg_id, 7000 + msg_id, 1, 0, 1700000007000 + msg_id,
                      "wxid_a", "dbchg" + str(msg_id), ""))
        conn.commit()
        conn.close()
        self._reencrypt_device_db()
        self._write_device_wal()

    def test_clean_wal_reset_does_not_rebuild(self):
        """ckpt 前进 + 已跟平 → 只更新基线，不拉整库（旧实现每 61s 拉 160MB）。"""
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        self.assert_rows(m.poll_once(), [], watermark=3)
        stub = _StubDevice(self.adb)
        m.device = stub
        self._rewrite_device_wal((0xAAAA, 0xBBBB), ckpt=1)   # checkpoint 重置

        rows = m.poll_once()
        self.assertEqual(stub.full_pull_calls, 0)     # 没重建
        self.assertEqual(stub.find_db_calls, 0)
        self.assertEqual(m._salt, (0xAAAA, 0xBBBB))   # 基线已更新
        self.assertEqual([r["msgId"] for r in rows], [3])   # 水位行
        self.assertEqual(m.meta["wal_resets"], 1)

    def test_ckpt_regression_detects_gap_and_rebuilds(self):
        """ckpt 倒退（WAL 头被重写/撕裂）→ 判缺口 → 重建（游标不动）。"""
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        self.assert_rows(m.poll_once(), [], watermark=3)
        m.meta["wal_ckpt"] = 7                        # 假装上次 ckpt=7
        stub = _StubDevice(self.adb)
        m.device = stub
        self._touch_device_db(100)                    # 设备库指纹变化（必要条件）
        self._rewrite_device_wal((0xAAAA, 0xBBBB), ckpt=2)   # 倒退

        with mock.patch.object(mirror, "REBUILD_MIN_INTERVAL_S", 0.0):
            m.poll_once()
        self.assertEqual(stub.full_pull_calls, 1)     # 检出缺口 → 重建
        self.assertEqual(m.committed_msg_id, 3)

    def test_rebuild_throttled_within_interval(self):
        """缺口重建被限流：REBUILD_MIN_INTERVAL_S 内不重复拉整库。"""
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        stub = _StubDevice(self.adb)
        m.device = stub
        with mock.patch.object(mirror, "REBUILD_MIN_INTERVAL_S", 0.0):
            m.meta["wal_ckpt"] = 7                    # 第一次缺口：允许重建
            self._touch_device_db(100)                # 设备库指纹变化
            self._rewrite_device_wal((0xAAAA, 0xBBBB), ckpt=2)
            m.poll_once()
            self.assertEqual(stub.full_pull_calls, 1)
        # 恢复限流后再来一次缺口：被限流，不再拉整库
        m.meta["wal_ckpt"] = 9
        self._touch_device_db(101)
        self._rewrite_device_wal((0xCCCC, 0xDDDD), ckpt=1)
        m.poll_once()
        self.assertEqual(stub.full_pull_calls, 1)     # 仍然只有 1 次
        # 限流窗口过后允许重建
        m._last_rebuild_ts = 0
        m.meta["wal_ckpt"] = 9
        self._touch_device_db(102)
        self._rewrite_device_wal((0xEEEE, 0xFFFF), ckpt=1)
        m.poll_once()
        self.assertEqual(stub.full_pull_calls, 2)

    def test_unreadable_wal_is_not_salt_change(self):
        """短/空 WAL → 按「不可读」跳过，不误判 salt 变化、不重建。"""
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        self.assert_rows(m.poll_once(), [], watermark=3)
        stub = _StubDevice(self.adb)
        m.device = stub
        # 设备侧 WAL 被截成 8 字节（撕裂）
        with open(os.path.join(self.dev, "EnMicroMsg.db-wal"), "wb") as f:
            f.write(b"\x00" * 8)
        self.assertEqual(m.poll_once(), [])
        self.assertEqual(stub.full_pull_calls, 0)
        self.assertEqual(m._salt, (0x1111, 0x2222))   # 基线没被污染


class CheapPollTest(MirrorCursorTestBase):
    """R2 P2：设备 WAL 未变时跳过 cp+pull；quick_check 降频。"""

    def test_unchanged_device_wal_skips_pull(self):
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        self.assert_rows(m.poll_once(), [], watermark=3)
        before = len(self.adb.pull_calls)
        self.assert_rows(m.poll_once(), [], watermark=3)   # 设备 WAL 没变
        self.assertEqual(len(self.adb.pull_calls), before)  # 没有 cp/pull
        # 设备 WAL 变了 → 恢复拉取
        self._append_device_msgs(5)
        self.assert_rows(m.poll_once(), [4, 5], watermark=3)
        self.assertGreater(len(self.adb.pull_calls), before)

    def test_quick_check_is_rate_limited(self):
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        calls = {"n": 0}
        real_query = m._query

        def counting(sql, args=()):
            if sql.startswith("PRAGMA quick_check"):
                calls["n"] += 1
            return real_query(sql, args)

        m._query = counting
        for _ in range(3):
            m.poll_once()
        self.assertEqual(calls["n"], 0)              # 首轮后 5 分钟内不再跑
        m._last_quick_check_ts = 0
        m.poll_once()
        self.assertEqual(calls["n"], 1)              # 到期后跑一次


class RobustnessTest(MirrorCursorTestBase):
    """R2 P2：state 损坏保守处理、rowid 复用、find_db 精确匹配、锁、分块。"""

    def test_corrupt_state_falls_back_to_mirror_max(self):
        """state.json 损坏 → 沿用镜像 max（不归零重放、不跳过停机期消息）。"""
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        self._append_device_msgs(9)
        self.assert_rows(m.poll_once(), [4, 5, 6, 7, 8, 9], watermark=3)
        m.commit_cursor(9)
        m.close()
        with open(os.path.join(self.work, "state.json"), "w") as f:
            f.write("{ 这不是 json")

        m2 = self.new_mirror()                        # 重启
        self.assertEqual(m2.committed_msg_id, 9)      # 镜像 max
        m2.initial_sync()
        self.assertEqual(m2.last_msg_id, 9)
        self.assert_rows(m2.poll_once(), [], watermark=9)

    def test_rowid_reuse_not_missed(self):
        """R2 P2：删最大行后新消息复用该 msgId → `>=` 查询仍能取到。"""
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        self._append_device_msgs(9)
        self.assert_rows(m.poll_once(), [4, 5, 6, 7, 8, 9], watermark=3)
        m.commit_cursor(9)                            # 水位 9

        import sqlite3
        conn = sqlite3.connect(self.plain_src)
        conn.execute("DELETE FROM message WHERE msgId = 9")   # 最大行被删
        conn.commit()
        conn.close()
        self._reencrypt_device_db()
        self._write_device_wal()
        # 复用 msgId=9 的新消息（旧实现 `> 9` 会永久漏掉）
        conn = sqlite3.connect(self.plain_src)
        conn.execute("INSERT INTO message VALUES (9,9999,1,0,1700000009999,"
                     "'wxid_b','reused','')")
        conn.commit()
        conn.close()
        self._reencrypt_device_db()
        self._write_device_wal()

        rows = m.poll_once()
        ids = [r["msgId"] for r in rows]
        self.assertIn(9, ids)
        self.assertEqual(rows[ids.index(9)]["talker"], "wxid_b")

    def test_find_db_requires_exact_account(self):
        from src.interaction.dbchain.mirror import AdbDevice
        dev = AdbDevice("/nonexistent/adb")
        dev.shell = lambda cmd: ("100 /data/data/com.tencent.mm/MicroMsg/aaa/EnMicroMsg.db\n"
                                 "200 /data/data/com.tencent.mm/MicroMsg/bbb/EnMicroMsg.db\n")
        with self.assertRaises(RuntimeError):
            dev.find_db("ccc")                        # 找不到指定账号 → 报错
        with self.assertRaises(RuntimeError):
            dev.find_db("")                           # 多账号且未指定 → 拒绝猜
        self.assertTrue(dev.find_db("bbb").endswith("/MicroMsg/bbb/EnMicroMsg.db"))

    def test_shell_detects_device_offline(self):
        from src.interaction.dbchain.mirror import AdbDevice
        dev = AdbDevice("/nonexistent/adb")
        dev._base = lambda: ["echo"]
        import subprocess
        from unittest import mock
        fake = mock.Mock(returncode=0, stdout="", stderr="error: device offline")
        with mock.patch.object(subprocess, "run", return_value=fake):
            with self.assertRaises(RuntimeError) as ctx:
                dev.shell("ls")
        self.assertIn("设备不可用", str(ctx.exception))

    def test_staging_dir_is_pid_scoped(self):
        m = self.new_mirror()
        self.assertTrue(m.staging_dir().endswith(f".{os.getpid()}"))
        self.assertTrue(m.staging_dir().startswith(mirror.DEVICE_STAGING))

    def test_work_dir_lock_excludes_second_instance(self):
        m1 = self.new_mirror()
        with self.assertRaises(RuntimeError) as ctx:
            mirror.WxMirror(adb_path="/nonexistent/adb", work_dir=self.work,
                            key=KEY_PASS, adb=self.adb)
        self.assertIn("已被其他进程占用", str(ctx.exception))
        m1.close()                                    # 释放锁
        m2 = self.new_mirror()                        # 现在可以了
        self.assertIsNotNone(m2)

    def test_log_throttled(self):
        m = self.new_mirror()
        n = []
        m._log_ts = {}
        m._log_throttled("k", 20, "第一次")
        m._log_throttled("k", 20, "第二次")           # 被节流
        self.assertIn("k", m._log_ts)
        m._log_ts["k"] = 0                            # 窗口过期
        m._log_throttled("k", 20, "第三次")
        self.assertGreater(m._log_ts["k"], 0)

    def test_build_mirror_chunked_roundtrip(self):
        """分块解密结果与整库读入一致（R2 P2：1–4GB 库不再 OOM）。"""
        enc = os.path.join(self.dev, "EnMicroMsg.db")
        out = os.path.join(self._dir, "mirror_chunked.db")
        k1, n1 = mirror.build_mirror(enc, out, KEY_PASS, chunk=2048)
        out2 = os.path.join(self._dir, "mirror_whole.db")
        k2, n2 = mirror.build_mirror(enc, out2, KEY_PASS, chunk=64 * 1024 * 1024)
        self.assertEqual((k1, n1), (k2, n2))
        self.assertEqual(open(out, "rb").read(), open(out2, "rb").read())

    def test_mirror_sanity_detects_corruption(self):
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        ok, detail = mirror.mirror_sanity(m.mirror_path)
        self.assertTrue(ok, detail)
        with open(m.mirror_path, "r+b") as f:         # 破坏文件头
            f.seek(0)
            f.write(b"NOTSQLITE")
        ok, detail = mirror.mirror_sanity(m.mirror_path)
        self.assertFalse(ok)
        self.assertIn("文件头", detail)

    def test_read_change_counter(self):
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        cc = mirror.read_change_counter(m.mirror_path)
        self.assertIsNotNone(cc)
        self.assertGreaterEqual(cc, 1)
        self.assertIsNone(mirror.read_change_counter("/nonexistent/x.db"))

    def test_wal_header_info(self):
        self._write_device_wal()
        info = mirror.wal_header_info(os.path.join(self.dev, "EnMicroMsg.db-wal"))
        self.assertEqual(info["salt"], self.WAL_SALT)
        self.assertEqual(info["ckpt"], 0)
        self.assertEqual(info["n_frames"], 2)
        self.assertTrue(info["magic_ok"])
        self.assertIsNone(mirror.wal_header_info("/nonexistent/x.wal"))


class RebuildKeepsCursorTest(MirrorCursorTestBase):
    """R2 附加不变量：重建绝不推进持久化水位（否则又变成丢消息）。"""

    def test_gap_rebuild_never_advances_committed_cursor(self):
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        self._append_device_msgs(6)
        self.assert_rows(m.poll_once(), [4, 5, 6], watermark=3)
        m.commit_cursor(4)                            # 5、6 未确认投递
        self.assertEqual(m.pending_msg_id_range, (4, 6))

        # 制造缺口（ckpt 倒退）→ poll 内部重建
        m.meta["wal_ckpt"] = 9
        plain = open(self.plain_src, "rb").read()
        pages = [(i + 1, encrypt_page(self.key, plain[i * PS:(i + 1) * PS], i + 1))
                 for i in range(len(plain) // PS)]
        open(os.path.join(self.dev, "EnMicroMsg.db-wal"), "wb").write(
            make_wal(pages, salt=(0xAAAA, 0xBBBB), ckpt=1))
        with mock.patch.object(mirror, "REBUILD_MIN_INTERVAL_S", 0.0):
            m.poll_once()

        self.assertEqual(m.committed_msg_id, 4)       # 水位没被重建推高
        self.assertEqual(self.state_on_disk(), 4)
        # 重启后 5、6 仍会重投
        m2 = self.new_mirror()
        m2.initial_sync()
        self.assertEqual(m2.last_msg_id, 4)
        self.assert_rows(m2.poll_once(), [5, 6], watermark=4)

    def test_rebuild_on_first_run_initializes_watermark(self):
        """重建路径首次运行（无 state.json）也要把水位初始化到镜像 max。"""
        self._write_device_wal()
        m = self.new_mirror()
        m._rebuild_mirror(reason="test-first-run")     # 直接走 persist 分支
        self.assertEqual(self.state_on_disk(), max(self.msg_ids))
        self.assertEqual(m.committed_msg_id, max(self.msg_ids))


class RestartResumeTest(MirrorCursorTestBase):
    """W5 要求：进程重启必须续跑，不得触发全量重建。"""

    def _spy(self, m):
        m._rebuild_mirror = mock.Mock(wraps=m._rebuild_mirror)
        return m

    def test_restart_with_complete_state_does_not_rebuild(self):
        """state 完整 + 设备库未变 → 重启不重建，直接续跑 WAL 增量。"""
        self._write_device_wal()
        m1 = self.new_mirror()
        m1.initial_sync()
        self.assert_rows(m1.poll_once(), [], watermark=3)
        m1.commit_cursor(3)
        m1.close()

        m2 = self._spy(self.new_mirror())
        rebuilt = m2.initial_sync()
        self.assertFalse(rebuilt)
        self.assertEqual(m2._rebuild_mirror.call_count, 0)   # ← 不重建
        self.assertEqual(m2.meta.get("device_db_changed"), False)
        self.assertIsNotNone(m2._salt)                       # 盐已恢复
        # 重启后设备侧来了新消息 → 只走 WAL 增量
        self._append_device_msgs(6)
        self.assert_rows(m2.poll_once(), [4, 5, 6], watermark=3)
        self.assertEqual(m2._rebuild_mirror.call_count, 0)   # 依然不重建

    def test_restart_restores_read_cursor_from_state(self):
        """`read_msg_id` 持久化：重启后读游标不是 0，不会重放全库。"""
        self._write_device_wal()
        m1 = self.new_mirror()
        m1.initial_sync()
        self._append_device_msgs(9)
        self.assert_rows(m1.poll_once(), [4, 5, 6, 7, 8, 9], watermark=3)
        m1.commit_cursor(6)                                   # 7/8/9 未投递
        m1.close(commit_pending=False)
        st = json.load(open(os.path.join(self.work, "state.json")))
        self.assertEqual(st["lastMsgId"], 6)
        self.assertEqual(st["read_msg_id"], 9)                # 读游标已持久化
        self.assertEqual(st["salt"], [0x1111, 0x2222])

        m2 = self.new_mirror()
        m2.initial_sync()
        self.assertEqual(m2.committed_msg_id, 6)
        self.assertEqual(m2.last_msg_id, 6)                   # 回退到已投递水位
        self.assert_rows(m2.poll_once(), [7, 8, 9], watermark=6)

    def test_restart_rebuilds_when_mirror_missing(self):
        self._write_device_wal()
        m1 = self.new_mirror()
        m1.initial_sync()
        m1.commit_cursor(3)
        m1.close()
        os.remove(os.path.join(self.work, "mirror.db"))       # 镜像丢了

        m2 = self._spy(self.new_mirror())
        self.assertTrue(m2.initial_sync())                    # 必须重建
        self.assertGreaterEqual(m2._rebuild_mirror.call_count, 1)

    def test_restart_rebuilds_when_mirror_corrupt(self):
        self._write_device_wal()
        m1 = self.new_mirror()
        m1.initial_sync()
        m1.commit_cursor(3)
        m1.close()
        with open(os.path.join(self.work, "mirror.db"), "r+b") as f:
            f.seek(0)
            f.write(b"BROKEN!!")                              # 破坏文件头

        m2 = self._spy(self.new_mirror())
        self.assertTrue(m2.initial_sync())                    # 必须重建
        self.assertGreaterEqual(m2._rebuild_mirror.call_count, 1)
        ok, detail = m2._mirror_health(force=True)
        self.assertTrue(ok, detail)

    def test_restart_rebuilds_when_state_missing(self):
        self._write_device_wal()
        m1 = self.new_mirror()
        m1.initial_sync()
        m1.commit_cursor(3)
        m1.close()
        os.remove(os.path.join(self.work, "state.json"))      # 状态丢了

        m2 = self._spy(self.new_mirror())
        self.assertTrue(m2.initial_sync())                    # 首次运行 → 重建
        self.assertGreaterEqual(m2._rebuild_mirror.call_count, 1)
        self.assertEqual(m2.committed_msg_id, max(self.msg_ids))

    def test_gap_without_device_db_change_does_not_rebuild(self):
        """缺口但设备库指纹未变 → 不重建（只更新盐基线续跑）。"""
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        self.assert_rows(m.poll_once(), [], watermark=3)
        stub = _StubDevice(self.adb)
        m.device = stub
        m.meta["wal_ckpt"] = 7
        plain = open(self.plain_src, "rb").read()
        pages = [(i + 1, encrypt_page(self.key, plain[i * PS:(i + 1) * PS], i + 1))
                 for i in range(len(plain) // PS)]
        open(os.path.join(self.dev, "EnMicroMsg.db-wal"), "wb").write(
            make_wal(pages, salt=(0xAAAA, 0xBBBB), ckpt=2))   # ckpt 倒退=缺口

        rows = m.poll_once()
        self.assertEqual(stub.full_pull_calls, 0)             # 没重建
        self.assertEqual(m._salt, (0xAAAA, 0xBBBB))           # 基线更新
        self.assertEqual([r["msgId"] for r in rows], [3])     # 水位行
        self.assertEqual(m.committed_msg_id, 3)


class PreallocatedWalTailTest(MirrorCursorTestBase):
    """2026-09-09 上线实测修复：设备 WAL 被预分配（尾部是无效帧）时，
    "seen_frames（按文件大小）!= applied_frames（有效帧）"会**永久误判缺口**
    → 每 10 分钟重建一次镜像、期间完全不摄取消息。

    真机证据：`mirror 重建: 164167 页镜像 + 500 WAL 帧(有效 96, 提交至 95)`，
    之后每轮 poll 都报「重置前未跟平（seen=500 applied=96）」并被限流。
    """

    def _append_invalid_tail(self, frames=10):
        """在设备 WAL 尾部追加无效帧（模拟 512KB 预分配）。"""
        wal = os.path.join(self.dev, "EnMicroMsg.db-wal")
        with open(wal, "ab") as f:
            f.write(b"\x00" * (24 + PS) * frames)

    def test_preallocated_tail_keeps_seen_applied_same(self):
        self._write_device_wal()
        self._append_invalid_tail()
        m = self.new_mirror()
        m.initial_sync()
        m.poll_once()
        self.assertEqual(m.meta["seen_frames"], m.meta["applied_frames"],
                         "seen/applied 必须同口径（都是有效帧数）")

    def test_preallocated_tail_then_clean_reset_no_rebuild(self):
        self._write_device_wal()
        self._append_invalid_tail()
        m = self.new_mirror()
        m.initial_sync()
        m.poll_once()
        stub = _StubDevice(self.adb)
        m.device = stub
        # 干净 checkpoint 重置（ckpt 前进）：不得判缺口、不得重建
        plain = open(self.plain_src, "rb").read()
        pages = [(i + 1, encrypt_page(self.key, plain[i * PS:(i + 1) * PS], i + 1))
                 for i in range(len(plain) // PS)]
        open(os.path.join(self.dev, "EnMicroMsg.db-wal"), "wb").write(
            make_wal(pages, salt=(0xAAAA, 0xBBBB), ckpt=1))
        m.poll_once()
        self.assertEqual(stub.full_pull_calls, 0, "预分配尾部不得导致重建")


class MirrorHealthToleranceTest(MirrorCursorTestBase):
    """2026-09-09 上线修复：quick_check 的良性输出不得触发重建；
    真损坏必须**绕过限流**立刻重建。"""

    def test_never_used_pages_are_not_fatal(self):
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        # 伪造：quick_check 只报 never used（良性）
        m._query = lambda sql, args=(): [
            ("*** in database main ***\nPage 7: never used\nPage 9: never used",)]
        ok, detail = m._mirror_health(force=True)
        self.assertTrue(ok, f"never used 不应判坏：{detail}")
        self.assertIn("非致命", detail)

    def test_index_entry_mismatch_is_not_fatal(self):
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        m._query = lambda sql, args=(): [
            ("wrong # of entries in index messageTalkerTypeIndex",)]
        ok, _ = m._mirror_health(force=True)
        self.assertTrue(ok, "索引条目数不符不影响主键读，不应触发重建")

    def test_page_corruption_is_fatal(self):
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        m._query = lambda sql, args=(): [
            ("*** in database main ***\nTree 170 page 164400: "
             "btreeInitPage() returns error code 11",)]
        ok, detail = m._mirror_health(force=True)
        self.assertFalse(ok)
        self.assertIn("致命", detail)

    def test_urgent_reason_bypasses_rebuild_throttle(self):
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        stub = _StubDevice(self.adb)
        m.device = stub
        m._last_rebuild_ts = time.time()          # 刚重建过 → 正常会被限流
        self.assertFalse(m._rebuild_throttled("例行重建"))   # 限流生效
        self.assertEqual(stub.full_pull_calls, 0)
        self.assertTrue(m._rebuild_throttled("镜像校验失败: malformed"))
        self.assertEqual(stub.full_pull_calls, 1, "完整性故障必须立刻重建")


class GapHeuristicNoFalsePositiveTest(MirrorCursorTestBase):
    """2026-09-09：删掉「seen != applied」判据。

    真机实测持久化出 (seen=54, applied=82) 自相矛盾的组合（两处写入非原子 +
    设备 WAL 预分配），导致每轮 poll 误判缺口、每 10 分钟白拉一次 160MB。
    真正的丢帧由 quick_check 检出 + 绕过限流立即重建兜底。
    """

    def test_inconsistent_seen_applied_does_not_report_gap(self):
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        whdr = mirror.wal_header_info(
            os.path.join(self.dev, "EnMicroMsg.db-wal")) or {}
        m.meta["seen_frames"] = 54
        m.meta["applied_frames"] = 82
        gap, detail = m._wal_gap_detected(whdr, (500, 82))
        self.assertFalse(gap, f"不该再因 seen/applied 不一致判缺口：{detail}")

    def test_ckpt_regression_still_reports_gap(self):
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        whdr = mirror.wal_header_info(
            os.path.join(self.dev, "EnMicroMsg.db-wal")) or {}
        m.meta["wal_ckpt"] = 999
        whdr = dict(whdr)
        whdr["ckpt"] = 5
        gap, detail = m._wal_gap_detected(whdr, (500, 82))
        self.assertTrue(gap, "ckpt 倒退仍必须判缺口")


class ShmCrosscheckTest(MirrorCursorTestBase):
    """2026-09-09：用设备 `-shm`（SQLite 权威 wal-index）交叉校验是否跟丢。"""

    @staticmethod
    def _shm_bytes(mx_frame=58, n_page=100, salt=(1, 2), sz_page=1024):
        import struct as _s
        b = bytearray(48)
        _s.pack_into("<III", b, 0, 3007000, 0, 7)      # iVersion/unused/iChange
        b[12] = 1                                       # isInit
        b[13] = 0                                       # bigEndCksum
        _s.pack_into("<HIII", b, 14, sz_page, mx_frame, n_page, 3)
        _s.pack_into("<II", b, 28, *salt)
        return bytes(b)

    def test_parse_shm_reads_authoritative_numbers(self):
        import tempfile
        with tempfile.NamedTemporaryFile(suffix="-shm", delete=False) as f:
            f.write(self._shm_bytes(mx_frame=123, n_page=456, salt=(9, 8)))
            path = f.name
        info = mirror.parse_shm(path)
        self.assertIsNotNone(info)
        self.assertEqual(info["mxFrame"], 123)
        self.assertEqual(info["nPage"], 456)
        self.assertEqual(info["salt"], (9, 8))

    def test_parse_shm_rejects_garbage_and_missing(self):
        import tempfile
        self.assertIsNone(mirror.parse_shm("/nonexistent/x-shm"))
        with tempfile.NamedTemporaryFile(suffix="-shm", delete=False) as f:
            f.write(b"\x00" * 48)          # isInit=0
            path = f.name
        self.assertIsNone(mirror.parse_shm(path))
        with tempfile.NamedTemporaryFile(suffix="-shm", delete=False) as f:
            f.write(self._shm_bytes(sz_page=4096))   # 页大小不符
            path = f.name
        self.assertIsNone(mirror.parse_shm(path))

    def test_mirror_behind_npage_triggers_rebuild(self):
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        stub = _StubDevice(self.adb)
        m.device = stub
        pages = os.path.getsize(m.mirror_path) // mirror.PAGE_SIZE
        # 设备说"应该有 pages+2048 页"（远超安全阀）→ 立即重建
        with mock.patch.object(mirror, "REBUILD_MIN_INTERVAL_S", 0.0):
            self.assertTrue(m._shm_crosscheck(
                {"nPage": pages + mirror._SHM_PAGE_BIG}))
        self.assertEqual(stub.full_pull_calls, 1)

    def test_transient_deficit_does_not_trigger_rebuild(self):
        """实测：落后 44→21→0 十几秒内自愈 → 不得重建。"""
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        stub = _StubDevice(self.adb)
        m.device = stub
        pages = os.path.getsize(m.mirror_path) // mirror.PAGE_SIZE
        with mock.patch.object(mirror, "REBUILD_MIN_INTERVAL_S", 0.0):
            self.assertFalse(m._shm_crosscheck({"nPage": pages + 44}))
            self.assertFalse(m._shm_crosscheck({"nPage": pages + 21}))
            self.assertFalse(m._shm_crosscheck({"nPage": pages}))  # 追平 → 计时清零
        self.assertEqual(stub.full_pull_calls, 0)

    def test_persistent_deficit_triggers_rebuild(self):
        """永久落后（真丢帧）→ 持续超阈值后重建。"""
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        stub = _StubDevice(self.adb)
        m.device = stub
        pages = os.path.getsize(m.mirror_path) // mirror.PAGE_SIZE
        with mock.patch.object(mirror, "REBUILD_MIN_INTERVAL_S", 0.0):
            self.assertFalse(m._shm_crosscheck({"nPage": pages + 8}))
            m._shm_behind_since = time.time() - 999      # 假装已经落后很久
            self.assertTrue(m._shm_crosscheck({"nPage": pages + 8}))
        self.assertEqual(stub.full_pull_calls, 1)

    def test_huge_deficit_rebuilds_immediately(self):
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        stub = _StubDevice(self.adb)
        m.device = stub
        pages = os.path.getsize(m.mirror_path) // mirror.PAGE_SIZE
        with mock.patch.object(mirror, "REBUILD_MIN_INTERVAL_S", 0.0):
            self.assertTrue(m._shm_crosscheck(
                {"nPage": pages + mirror._SHM_PAGE_BIG}))
        self.assertEqual(stub.full_pull_calls, 1)

    def test_mirror_not_behind_is_fine(self):
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        stub = _StubDevice(self.adb)
        m.device = stub
        pages = os.path.getsize(m.mirror_path) // mirror.PAGE_SIZE
        self.assertFalse(m._shm_crosscheck({"nPage": pages - 10}))
        self.assertEqual(stub.full_pull_calls, 0)


class PeriodicRecalibrateTest(MirrorCursorTestBase):
    """定期主库校准：到点用主库重建；重建不动读取水位（零丢消息）。"""

    def test_recalibrate_triggers_after_interval(self):
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        stub = _StubDevice(self.adb)
        m.device = stub
        m.recalibrate_interval_s = 1.0
        m._last_rebuild_ts = time.time() - 5
        self.assertTrue(m._maybe_recalibrate())
        self.assertEqual(stub.full_pull_calls, 1)

    def test_recalibrate_skipped_before_interval(self):
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        stub = _StubDevice(self.adb)
        m.device = stub
        m.recalibrate_interval_s = 900.0
        m._last_rebuild_ts = time.time()
        self.assertFalse(m._maybe_recalibrate())
        self.assertEqual(stub.full_pull_calls, 0)

    def test_recalibrate_disabled_when_zero(self):
        self._write_device_wal()
        m = self.new_mirror()
        m.initial_sync()
        m.recalibrate_interval_s = 0
        m._last_rebuild_ts = time.time() - 99999
        self.assertFalse(m._maybe_recalibrate())
