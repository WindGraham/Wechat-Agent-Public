# -*- coding: utf-8 -*-
"""test_dbchain_w5.py — dbchain 冒烟脚本（scripts/dbchain_smoke.py）离线单测。

只覆盖可离线部分（不触真机、不碰生产 workspace/config）：
- 铁律护栏：沙箱路径判定、拒绝写仓库内路径、临时配置改写不动源文件
- 装配清单解析/差异分类/验收判定（dbchain vs ocrcv）
- --once 风险静态评估、--dry-run 命令行强制 --workspace 沙箱
- 总结表渲染
- ingest/agentdb 的离线核心（合成 mirror.db + 真 W1 模块，接口漂移即 skip）
- 真机部分（mirror/poll/ingest 真库/assembly CLI）由 --mode 手动跑，不在本文件。
"""
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import scripts.dbchain_smoke as S


REPO = S.REPO_ROOT


# ================================================================ 造数工具
def make_mirror_db(path, rows=None, contacts=None, chatrooms=None):
    """合成明文镜像库：message / rcontact / chatroom 三表（字段与真库一致）。"""
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE message (msgId INTEGER PRIMARY KEY, msgSvrId INTEGER,"
        " type INTEGER, isSend INTEGER, createTime INTEGER, talker TEXT,"
        " content TEXT, imgPath TEXT)")
    conn.execute("CREATE TABLE rcontact (username TEXT PRIMARY KEY,"
                 " conRemark TEXT, nickname TEXT, alias TEXT, type INTEGER)")
    conn.execute("CREATE TABLE chatroom (chatroomname TEXT PRIMARY KEY,"
                 " roomdata BLOB, displayname TEXT)")
    for r in (rows or []):
        conn.execute("INSERT INTO message VALUES(?,?,?,?,?,?,?,?)", r)
    for c in (contacts or []):
        conn.execute("INSERT INTO rcontact VALUES(?,?,?,?,?)", c)
    for g in (chatrooms or []):
        conn.execute("INSERT INTO chatroom VALUES(?,?,?)", g)
    conn.commit()
    conn.close()
    return path


def default_rows():
    return [
        (1, 101, 1, 0, 1700000000000, "1001@chatroom", "wxid_a:\n你好", ""),
        (2, 102, 1, 1, 1700000001000, "1001@chatroom", "我也好", ""),
        (3, 103, 1, 0, 1700000002000, "wxid_b", "私聊一条", ""),
        (4, 104, 3, 0, 1700000003000, "1001@chatroom",
         '<msg><img aeskey="k" md5="d41d8cd98f00b204e9800998ecf8427e"'
         ' length="1234" hdwidth="800" hdheight="600"/></msg>',
         "THUMBNAIL_DIRPATH://th_d41d8cd98f00b204e9800998ecf8427e"),
    ]


def default_contacts():
    return [
        ("wxid_a", "阿A备注", "阿A昵称", "alice", 4),
        ("wxid_b", "", "小B", "bb", 4),
        ("wxid_selfplaceholder", "", "陈曦", "owner", 1),
        ("1001@chatroom", "", "测试群", "", 4),
    ]


class FakeMirror:
    """哑 mirror：poll_once 按队列吐行；游标语义与真 mirror 一致。"""

    def __init__(self, batches, mirror_path, last_msg_id=0):
        self._batches = list(batches)
        self.mirror_path = mirror_path
        self.last_msg_id = last_msg_id
        self.saved = 0

    def poll_once(self):
        if not self._batches:
            return []
        out = self._batches.pop(0)
        for d in out:
            self.last_msg_id = max(self.last_msg_id, d["msgId"])
        return out

    def _save_state(self):
        self.saved += 1


def rows_to_dicts(rows):
    cols = ("msgId", "msgSvrId", "type", "isSend", "createTime", "talker",
            "content", "imgPath")
    return [dict(zip(cols, r)) for r in rows]


# ================================================================ 铁律护栏
class TestSandboxGuard(unittest.TestCase):
    def test_accepts_sandbox_paths(self):
        root = tempfile.mkdtemp(prefix="w5_guard_")
        p = S.sbox_paths(root)
        for key, val in p.items():
            self.assertEqual(S.assert_sandbox(val, root), os.path.realpath(val))

    def test_rejects_production_and_outside(self):
        root = tempfile.mkdtemp(prefix="w5_guard_")
        for bad in (os.path.join(REPO, "workspace", "chatlogs", "chatlog.db"),
                    os.path.join(REPO, "config", "runtime.json"),
                    "/etc/passwd", "/tmp/other_place/x.db"):
            with self.assertRaises(S.SandboxViolation, msg=bad):
                S.assert_sandbox(bad, root)

    def test_sbox_paths_all_inside_root(self):
        root = tempfile.mkdtemp(prefix="w5_guard_")
        for val in S.sbox_paths(root).values():
            self.assertTrue(S.assert_sandbox(val, root))

    def test_refuse_prod_write(self):
        with self.assertRaises(S.SandboxViolation):
            S._refuse_prod_write(os.path.join(REPO, "config", "x.json"))
        with self.assertRaises(S.SandboxViolation):
            S._refuse_prod_write(os.path.join(REPO, "workspace", "y.db"))
        tmp = os.path.join(tempfile.mkdtemp(prefix="w5_guard_"), "ok.json")
        self.assertEqual(S._refuse_prod_write(tmp), None)


# ================================================================ 临时配置
class TestTmpConfig(unittest.TestCase):
    def test_swap_mode_preserves_other_keys_and_source(self):
        tmp = tempfile.mkdtemp(prefix="w5_cfg_")
        src = os.path.join(tmp, "runtime.json")
        original = {"interaction_mode": "ocrcv", "paused": False,
                    "session_allowlist": ["示例群H"], "dbchain_poll_interval": [1.0, 2.0]}
        with open(src, "w", encoding="utf-8") as f:
            json.dump(original, f, ensure_ascii=False)
        before = S.sha256_file(src)
        out = os.path.join(tmp, "rt_dbchain.json")
        S.build_tmp_config(src, "dbchain", out)
        with open(out, encoding="utf-8") as f:
            got = json.load(f)
        self.assertEqual(got["interaction_mode"], "dbchain")
        for k, v in original.items():
            if k != "interaction_mode":
                self.assertEqual(got[k], v)
        self.assertEqual(S.sha256_file(src), before, "源配置必须逐字节不变")

    def test_refuses_repo_output_path(self):
        tmp = tempfile.mkdtemp(prefix="w5_cfg_")
        src = os.path.join(tmp, "runtime.json")
        with open(src, "w", encoding="utf-8") as f:
            json.dump({"interaction_mode": "ocrcv"}, f)
        with self.assertRaises(S.SandboxViolation):
            S.build_tmp_config(src, "dbchain",
                               os.path.join(REPO, "config", "runtime_tmp.json"))

    def test_real_repo_config_swappable_without_touching_it(self):
        before = S.sha256_file(S.REPO_CONFIG)
        tmp = tempfile.mkdtemp(prefix="w5_cfg_")
        for mode in ("dbchain", "ocrcv"):
            out = S.build_tmp_config(S.REPO_CONFIG, mode,
                                     os.path.join(tmp, f"rt_{mode}.json"))
            with open(out, encoding="utf-8") as f:
                self.assertEqual(json.load(f)["interaction_mode"], mode)
        self.assertEqual(S.sha256_file(S.REPO_CONFIG), before)


# ================================================================ 清单解析/差异
SAMPLE_DBCHAIN = """════ 装配清单 ════
  workspace: /tmp/x (chatlogs/locks 已就绪)
  ports: FrameBus / Reader / Navigator / Sender
  discovery: [dbchain] Scanner/NotifyWatcher/bridge 不装配（DB 镜像感知取代屏幕采集）
  loop: JourneyManager + DbChainLoop (dbchain 感知：WxMirror + DbchainIngest)
═══════════════════
[main] done
"""

SAMPLE_OCRCV = """════ 装配清单 ════
  workspace: /tmp/x (chatlogs/locks 已就绪)
  ports: FrameBus / Reader / Navigator / Sender
  discovery: Scanner + NotifyWatcher → NotificationQueue →(bridge)→ UnifiedQueue
  loop: JourneyManager + InteractionLoop (config 热读取自 runtime)
═══════════════════
"""


class TestManifest(unittest.TestCase):
    def test_parse_manifest(self):
        lines = S.parse_manifest(SAMPLE_DBCHAIN)
        self.assertEqual(len(lines), 4)
        self.assertTrue(any("DbChainLoop" in ln for ln in lines))
        self.assertNotIn("[main] done", lines)

    def test_classify(self):
        cls = S.classify_manifest_lines(S.parse_manifest(SAMPLE_DBCHAIN),
                                        S.parse_manifest(SAMPLE_OCRCV))
        self.assertEqual(len(cls["common"]), 2)
        self.assertEqual(len(cls["dbchain_only"]), 2)
        self.assertEqual(len(cls["ocrcv_only"]), 2)
        self.assertTrue(all("dbchain" in ln or "DbChainLoop" in ln
                            for ln in cls["dbchain_only"]))

    def test_verdict_pass(self):
        ok, reasons = S.assembly_verdict(S.parse_manifest(SAMPLE_DBCHAIN),
                                         S.parse_manifest(SAMPLE_OCRCV))
        self.assertTrue(ok, reasons)

    def test_verdict_fails_when_branches_missing(self):
        same = S.parse_manifest(SAMPLE_OCRCV)
        ok, reasons = S.assembly_verdict(same, same)
        self.assertFalse(ok)
        self.assertTrue(any("DbChainLoop" in r for r in reasons))
        self.assertTrue(any("InteractionLoop" in r for r in reasons))

    def test_interaction_branch_lines_ignores_dryrun_skip(self):
        dry = ["workspace: /tmp/x", "queue: UnifiedQueue (max_attempts=2)",
               "device: [dry-run 跳过] Android 端口 (WeChatTools/DeviceCtl/"
               "FrameBus/Reader/Scanner/NotifyWatcher) 不初始化",
               "interaction: [dry-run 跳过] SessionReader/BundleSender/"
               "JourneyManager/InteractionLoop 不装配",
               "decision: [dry-run 跳过] Proxy 不装配"]
        self.assertEqual(S.interaction_branch_lines(dry), [])
        real = ["device: WeChatTools (DeviceCtl/adb 已连通)",
                "discovery: [dbchain] Scanner/NotifyWatcher/bridge 不装配",
                "loop: JourneyManager + DbChainLoop (dbchain 感知)",
                "agentdb: /tmp/x/agentdb/agent.db (唯一事实源；只写 AgentDB)"]
        self.assertEqual(len(S.interaction_branch_lines(real)), 3)

    def test_verdict_fails_on_leak(self):
        ok, reasons = S.assembly_verdict(S.parse_manifest(SAMPLE_OCRCV),
                                         S.parse_manifest(SAMPLE_OCRCV))
        self.assertFalse(ok)
        self.assertTrue(any("不该出现" in r for r in reasons))


# ================================================================ once 风险 / dry-run 命令
class TestOnceRisk(unittest.TestCase):
    def test_default_skip_mentions_device_and_send(self):
        risk = S.assess_once_risk(allow_device=False, gateway_running=False)
        self.assertTrue(risk["skip"])
        blob = " ".join(risk["reasons"])
        self.assertIn("WeChatTools", blob)
        self.assertIn("真发微信消息", blob)
        self.assertIn("wake_and_dim", blob)

    def test_gateway_running_adds_reason(self):
        a = S.assess_once_risk(False, False)
        b = S.assess_once_risk(False, True)
        self.assertGreater(len(b["reasons"]), len(a["reasons"]))
        self.assertIn("src.gateway", " ".join(b["reasons"]))

    def test_allow_device_forces_collect(self):
        risk = S.assess_once_risk(allow_device=True, gateway_running=True)
        self.assertFalse(risk["skip"])
        self.assertTrue(risk["collect"])


class TestDryRunCmd(unittest.TestCase):
    def test_cmd_always_points_workspace_into_sandbox(self):
        root = tempfile.mkdtemp(prefix="w5_cmd_")
        ws = os.path.join(root, "ws")
        cmd = S.build_dry_run_cmd(sys.executable, "/tmp/x.json", ws,
                                  pin_prefix=[])
        self.assertIn("--dry-run", cmd)
        self.assertIn("--workspace", cmd)
        self.assertEqual(cmd[cmd.index("--workspace") + 1], ws)
        self.assertNotIn(os.path.join(REPO, "workspace"), cmd)

    def test_cpu_pin_prefix_and_parse(self):
        self.assertEqual(S.parse_cpu_list("0-3"), {0, 1, 2, 3})
        self.assertEqual(S.parse_cpu_list("0-1,4"), {0, 1, 4})
        self.assertEqual(S.parse_cpu_list(""), set())
        self.assertEqual(S.parse_cpu_list("junk"), set())
        prefix = S.cpu_pin_prefix("0-3")
        if shutil.which("taskset"):
            self.assertEqual(prefix[:2], [shutil.which("taskset"), "-c"])
            self.assertEqual(prefix[2], "0-3")
        else:
            self.assertEqual(prefix, [])
        self.assertEqual(S.cpu_pin_prefix(""), [])

    def test_dry_run_cmd_carries_cpu_pin(self):
        cmd = S.build_dry_run_cmd(sys.executable, "/tmp/x.json", "/tmp/ws",
                                  pin_prefix=["taskset", "-c", "0-3"])
        self.assertEqual(cmd[:3], ["taskset", "-c", "0-3"])
        self.assertEqual(cmd[3:5], [sys.executable, "-m"])

    def test_self_affinity_never_raises(self):
        self.assertIsInstance(S.apply_self_affinity("0-1"), str)
        self.assertIsInstance(S.apply_self_affinity(""), str)


# ================================================================ 总结表
class TestSummary(unittest.TestCase):
    def test_render_summary(self):
        rs = [S.StepResult("mirror", ok=True, elapsed=1.5,
                           metrics={"消息条数": 10, "增量条数": 0}),
              S.StepResult("ingest", ok=False, elapsed=2.0,
                           error="AssertionError: 未写入"),
              S.StepResult("once-check", ok=True, skipped=True)]
        text = S.render_summary(rs)
        self.assertIn("[PASS] mirror", text)
        self.assertIn("[FAIL] ingest", text)
        self.assertIn("[SKIP] once-check", text)
        self.assertIn("FAIL 1", text)
        self.assertIn("消息条数=10", text)

    def test_status_property(self):
        self.assertEqual(S.StepResult("x", ok=True).status, "PASS")
        self.assertEqual(S.StepResult("x", ok=False).status, "FAIL")
        self.assertEqual(S.StepResult("x", skipped=True).status, "SKIP")


class TestStatHelpers(unittest.TestCase):
    def test_stat_get_tolerates_renames_and_objects(self):
        self.assertEqual(S._stat_get({"polled": 3}, "polled"), 3)
        self.assertEqual(S._stat_get({"fetched": 5}, "polled", "fetched"), 5)
        self.assertEqual(S._stat_get({"rows_written": 7},
                                     "inserted", "rows_written"), 7)

        class O:
            inserted = 9
        self.assertEqual(S._stat_get(O(), "inserted"), 9)
        self.assertEqual(S._stat_get({}, "nope", default=-1), -1)

    def test_force_rewind(self):
        m = FakeMirror([], "/tmp/x/mirror.db", last_msg_id=100)
        old, new = S.force_rewind(m, 8)
        self.assertEqual((old, new), (100, 92))
        self.assertEqual(m.last_msg_id, 92)
        self.assertEqual(m.saved, 1)
        old, new = S.force_rewind(m, 0)
        self.assertEqual((old, new), (92, 92))
        old, new = S.force_rewind(m, 1000)
        self.assertEqual(new, 0)


# ================================================================ ingest 离线核心
class TestIngestOffline(unittest.TestCase):
    """合成 mirror.db + 真 W1 DbchainIngest（接口漂移 → skip，不假绿）。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="w5_ingest_")
        self.mirror_path = make_mirror_db(
            os.path.join(self.tmp, "mirror.db"), rows=default_rows(),
            contacts=default_contacts())
        try:
            from src.interaction.dbchain.identity import IdentityBook
            from src.interaction.dbchain.ingest import DbchainIngest
            from src.interaction.msglog import message_log
        except Exception as e:  # noqa: BLE001
            self.skipTest(f"W1 模块不可导入：{e}")
        self.IdentityBook = IdentityBook
        self.DbchainIngest = DbchainIngest
        self.message_log = message_log

    def test_poll_once_writes_rows_and_fires_callback(self):
        conn = self.message_log.connect(os.path.join(self.tmp, "chatlog.db"))
        identity = self.IdentityBook().load(self.mirror_path)
        mirror = FakeMirror([rows_to_dicts(default_rows())], self.mirror_path)
        events = []
        ing = S._construct(self.DbchainIngest, mirror=mirror, identity=identity,
                           conn=conn, owner_nick="陈曦", ignore_official=True,
                           on_log_updated=lambda *a, **k: events.append(a))
        if getattr(ing, "on_log_updated", None) is None and \
                hasattr(ing, "set_on_log_updated"):
            ing.set_on_log_updated(lambda *a, **k: events.append(a))
        before = S._chatlog_counts(conn)
        stats = ing.poll_once()
        after = S._chatlog_counts(conn)
        inserted = int(S._stat_get(stats, "inserted", "written"))
        self.assertEqual(inserted, 4, f"应写入 4 行，stats={stats}")
        self.assertEqual(after["dbchain_msgs"] - before["dbchain_msgs"], 4)
        self.assertEqual(after["src_dbchain"] - before["src_dbchain"], 4)
        self.assertTrue(events, "LogUpdated 回调未触发")
        self.assertGreater(after["wxid_map"], before["wxid_map"])
        maxver = conn.execute(
            "SELECT COALESCE(MAX(sync_version),0) FROM sessions").fetchone()[0]
        self.assertGreater(maxver, 0)

    def test_replay_is_idempotent(self):
        conn = self.message_log.connect(os.path.join(self.tmp, "chatlog.db"))
        identity = self.IdentityBook().load(self.mirror_path)
        rows = rows_to_dicts(default_rows())
        mirror = FakeMirror([rows, rows], self.mirror_path)
        ing = S._construct(self.DbchainIngest, mirror=mirror, identity=identity,
                           conn=conn, owner_nick="陈曦", ignore_official=True,
                           on_log_updated=lambda *a, **k: None)
        ing.poll_once()
        before = S._chatlog_counts(conn)
        ing.poll_once()          # 重放同一批
        after = S._chatlog_counts(conn)
        self.assertEqual(after["dbchain_msgs"], before["dbchain_msgs"],
                         "重放不应重复写入")

    def test_agentdb_dual_write_shape(self):
        """生产形态：agentdb= + chatlog_conn= 双写（AgentDB 为主，chatlog 并行）。"""
        try:
            from src.interaction.dbchain.agentdb import AgentDB
        except Exception as e:  # noqa: BLE001
            self.skipTest(f"AgentDB 不可导入：{e}")
        agent_path = os.path.join(self.tmp, "agent_ingest.db")
        agentdb = AgentDB(agent_path)
        conn = self.message_log.connect(os.path.join(self.tmp, "chatlog2.db"))
        identity = self.IdentityBook().load(self.mirror_path)
        agentdb.sync_identity(identity)
        mirror = FakeMirror([rows_to_dicts(default_rows())], self.mirror_path)
        events = []
        ing = S._construct(self.DbchainIngest, mirror=mirror, identity=identity,
                           agentdb=agentdb, conn=conn, chatlog_conn=conn,
                           owner_nick="陈曦", ignore_official=False,
                           on_log_updated=lambda *a, **k: events.append(a))
        self.assertIsNotNone(getattr(ing, "chatlog_conn", None),
                             "双写形态未生效（W1 可能已去掉 chatlog_conn）")
        before_agent = S._agent_rows(agent_path)
        before_chat = S._chatlog_counts(conn)
        stats = ing.poll_once()
        inserted = int(S._stat_get(stats, "inserted", "written"))
        chat_ins = S._stat_get(stats, "chatlog_inserted", default=None)
        self.assertEqual(S._agent_rows(agent_path) - before_agent, inserted)
        self.assertEqual(inserted, 4, f"stats={stats}")
        if chat_ins is not None:
            after = S._chatlog_counts(conn)
            self.assertEqual(after["dbchain_msgs"] - before_chat["dbchain_msgs"],
                             int(chat_ins))
        self.assertTrue(events)
        # 回调首参是 talker（AGENTDB_DESIGN §Proxy 改造点 3）
        self.assertTrue(all(a and a[0] for a in events))

    def test_rewind_then_poll_writes_again(self):
        """无新增 → force_rewind → 再 poll（冒烟脚本的确定性增量手法）。"""
        conn = self.message_log.connect(os.path.join(self.tmp, "chatlog.db"))
        identity = self.IdentityBook().load(self.mirror_path)
        allrows = rows_to_dicts(default_rows())
        mirror = FakeMirror([allrows], self.mirror_path)
        ing = S._construct(self.DbchainIngest, mirror=mirror, identity=identity,
                           conn=conn, owner_nick="陈曦", ignore_official=True,
                           on_log_updated=lambda *a, **k: None)
        ing.poll_once()
        self.assertEqual(mirror.poll_once(), [])       # 没有新行
        old, new = S.force_rewind(mirror, 2)
        self.assertEqual((old, new), (4, 2))
        mirror._batches.append([r for r in allrows if r["msgId"] > new])
        before = S._chatlog_counts(conn)
        ing.poll_once()
        self.assertEqual(S._chatlog_counts(conn)["dbchain_msgs"],
                         before["dbchain_msgs"], "已入库行应幂等跳过")


# ================================================================ agentdb 离线核心
class TestAgentDBOffline(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="w5_agentdb_")
        self.mirror_path = make_mirror_db(
            os.path.join(self.tmp, "mirror.db"), rows=default_rows(),
            contacts=default_contacts())
        try:
            from src.interaction.dbchain.agentdb import AgentDB
            from src.interaction.dbchain.identity import IdentityBook
            from src.interaction.dbchain.reader import AgentDBReader
            from src.interaction.dbchain import prompt_fmt
        except Exception as e:  # noqa: BLE001
            self.skipTest(f"W1 模块不可导入：{e}")
        self.AgentDB, self.IdentityBook = AgentDB, IdentityBook
        self.AgentDBReader, self.prompt_fmt = AgentDBReader, prompt_fmt

    def test_etl_and_prompt(self):
        db = self.AgentDB(os.path.join(self.tmp, "agent.db"))
        identity = self.IdentityBook().load(self.mirror_path)
        stats = S.etl_agentdb(db, self.mirror_path, identity)
        self.assertEqual(stats["talkers"], 2)
        self.assertEqual(stats["inserted"], 4)
        counts = db.stats()
        self.assertEqual(counts["messages"], 4)
        self.assertGreater(counts["users"], 0)

        reader = self.AgentDBReader(lambda: os.path.join(self.tmp, "agent.db"))
        talker = "1001@chatroom"
        name = reader.get_display_name(talker)
        rows = reader.get_context(talker, 30)
        self.assertTrue(rows)
        prompt = self.prompt_fmt.format_history(rows, name, talker, max_rows=30)
        self.assertTrue(prompt.startswith("[会话:"), prompt[:60])
        self.assertIn("#1", prompt)
        self.assertIn("我", prompt)          # isSend=1 → 我

    def test_etl_uses_injected_db(self):
        """etl_agentdb 必须只通过注入的 db 对象操作（W1 换实现也能测）。"""
        calls = {"sync": 0, "batch": 0}

        class FakeDB:
            def sync_identity(self, identity):
                calls["sync"] += 1
                return {"users": 1}

            def transform_batch(self, talker, rows, identity=None):
                calls["batch"] += 1
                return {"inserted": len(rows), "skipped": 0}

        identity = self.IdentityBook().load(self.mirror_path)
        stats = S.etl_agentdb(FakeDB(), self.mirror_path, identity)
        self.assertEqual(calls["sync"], 1)
        self.assertEqual(calls["batch"], 2)
        self.assertEqual(stats["inserted"], 4)


# ================================================================ 装配分支（离线，真 main.py）
class TestAssemblyBranchOffline(unittest.TestCase):
    """进程内跑真实 _assemble_interaction（哑设备端口，不触真机）。"""

    @classmethod
    def setUpClass(cls):
        try:
            import src.main  # noqa: F401
            from src.shared.runtime import RuntimeConfig  # noqa: F401
        except (ImportError, ModuleNotFoundError) as e:
            raise unittest.SkipTest(f"main/端口依赖不可用：{e}")

    def _run(self, mode):
        tmp = tempfile.mkdtemp(prefix="w5_asm_")
        cfg = S.build_tmp_config(S.REPO_CONFIG, mode,
                                 os.path.join(tmp, "runtime.json"))
        man, comp = S.inprocess_assembly(cfg, os.path.join(tmp, "ws"), tmp)
        return man, comp

    def test_dbchain_branch_lines(self):
        man, comp = self._run("dbchain")
        blob = "\n".join(man)
        self.assertIn("DbChainLoop", blob)
        self.assertIn("[dbchain]", blob)
        self.assertNotIn("Scanner + NotifyWatcher", blob)
        self.assertNotIn("InteractionLoop", blob)
        self.assertIn("dbchain", comp)
        self.assertIn("loop", comp)

    def test_ocrcv_branch_lines(self):
        man, _ = self._run("ocrcv")
        blob = "\n".join(man)
        self.assertIn("Scanner + NotifyWatcher", blob)
        self.assertIn("InteractionLoop", blob)
        self.assertNotIn("DbChainLoop", blob)

    def test_two_modes_differ(self):
        man_dc, _ = self._run("dbchain")
        man_oc, _ = self._run("ocrcv")
        ok, reasons = S.assembly_verdict(man_dc, man_oc)
        self.assertTrue(ok, reasons)
        cls = S.classify_manifest_lines(man_dc, man_oc)
        self.assertTrue(cls["dbchain_only"])
        self.assertTrue(cls["ocrcv_only"])


# ================================================================ 装配告警
class TestWiringWarnings(unittest.TestCase):
    def test_detects_reader_not_swapped(self):
        # 2026-09-09 W11 接线后：选择结果在 comp["decision_reader"]；
        # 若它不是 agentdb_reader → 告警（契约探测未通过/回退）。
        comp = {"session_reader": object(), "agentdb_reader": object(),
                "decision_reader": object(), "loop": object(),
                "dbchain": {"agentdb": object()}}
        warns = S.wiring_warnings(comp)
        self.assertTrue(any("AgentDBReader" in w or "上下文源" in w
                            for w in warns))
        self.assertTrue(any("locator" in w for w in warns))
        self.assertTrue(any("fetcher" in w for w in warns))

    def test_clean_when_fully_wired(self):
        reader = object()
        comp = {"session_reader": object(), "agentdb_reader": reader,
                "decision_reader": reader, "loop": object(),
                "dbchain": {"agentdb": object(), "locator": object(),
                            "fetcher": object()}}
        self.assertEqual(S.wiring_warnings(comp), [])

    def test_missing_agentdb_and_loop(self):
        warns = S.wiring_warnings({"dbchain": {}})
        self.assertTrue(any("agentdb" in w for w in warns))
        self.assertTrue(any("DbChainLoop" in w for w in warns))


# ================================================================ 投递确认契约
class TestCommitContract(unittest.TestCase):
    def test_warns_when_caller_not_wired(self):
        warns = S.commit_contract_warnings(True, False)
        self.assertEqual(len(warns), 1)
        self.assertIn("commit_cursor", warns[0])

    def test_silent_when_wired_or_old_mirror(self):
        self.assertEqual(S.commit_contract_warnings(True, True), [])
        self.assertEqual(S.commit_contract_warnings(False, False), [])

    def test_commit_mirror_no_api(self):
        class Old:
            last_msg_id = 5
        self.assertIsNone(S.commit_mirror(Old(), 5))

    def test_commit_mirror_calls_api(self):
        calls = []

        class New:
            def commit_cursor(self, upto, force=False):
                calls.append(upto)
                return upto == 7
        self.assertTrue(S.commit_mirror(New(), 7))
        self.assertEqual(calls, [7])

    def test_commit_mirror_swallows_exception(self):
        class Bad:
            def commit_cursor(self, upto, force=False):
                raise RuntimeError("boom")
        self.assertFalse(S.commit_mirror(Bad(), 1))

    def test_attach_aligns_read_cursor_from_committed(self):
        """新 mirror 双水位：_load_state 只填 committed，读取游标需对齐。"""
        class FakeMirror:
            def __init__(self):
                self._key = None
                self._salt = None
                self._device_db = None
                self.committed_msg_id = 0
                self.last_msg_id = 0
                self.key_passphrase = "YOUR_WECHAT_DB_KEY"
                self.acct_dir = "x"
                self.work_dir = ""
                self.mirror_path = ""

            def _load_state(self):
                self.committed_msg_id = 78013
                # 新 mirror 故意不碰 last_msg_id

        work_dir = tempfile.mkdtemp(prefix="w5_attach_")
        with open(os.path.join(work_dir, "EnMicroMsg.db"), "wb") as f:
            f.write(b"0123456789abcdef" + bytes(16))
        with open(S.mirror_sidecar_path(work_dir), "w", encoding="utf-8") as f:
            json.dump({"device_db": "/dev/EnMicroMsg.db", "salt": [1, 2]}, f)

        class Mod:
            derive_key = staticmethod(lambda pw, salt: b"k" * 32)
        m = FakeMirror()
        ok, why = S.attach_mirror(m, work_dir, Mod, work_dir)
        self.assertTrue(ok, why)
        self.assertEqual(m.committed_msg_id, 78013)
        self.assertEqual(m.last_msg_id, 78013, "读取游标必须对齐持久化水位")
        self.assertEqual(m._salt, (1, 2))
        self.assertEqual(m._device_db, "/dev/EnMicroMsg.db")


# ================================================================ CLI
class TestCli(unittest.TestCase):
    def test_all_modes_parse(self):
        for mode in ("mirror", "ingest", "agentdb", "assembly", "full"):
            args = S.parse_args(["--mode", mode, "--sandbox", "/tmp/dbchain_smoke"])
            self.assertEqual(args.mode, mode)
            self.assertFalse(args.once_check)

    def test_defaults(self):
        args = S.parse_args([])
        self.assertEqual(args.mode, "full")
        self.assertEqual(args.polls, 3)
        self.assertEqual(args.rewind, 8)
        self.assertEqual(args.prompt_lines, 30)
        self.assertFalse(args.allow_device)

    def test_once_check_flag(self):
        args = S.parse_args(["--once-check"])
        self.assertTrue(args.once_check)


if __name__ == "__main__":
    unittest.main()
