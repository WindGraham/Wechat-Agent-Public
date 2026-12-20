# -*- coding: utf-8 -*-
"""test_dbchain_w1.py — W1 收口单测：AgentDB 增量 API + ingest 只写 AgentDB。

覆盖（全部 tmp_path，不触真机、不碰 workspace/chatlogs/chatlog.db 与
workspace/agentdb/agent.db）：

1. `AgentDB.incremental_ingest`：逐 talker 事务、统计结构、单 talker 失败隔离、
   幂等重放 inserted=0
2. `advance_cursor` / `get_seq_cursor` / `get_img_cursor` 配套语义
   （单调不回退、force 回退、无行时建行）
3. `harvest_thumbs` 增量（SQL LIMIT 截断、缺文件跳过、设备异常不炸）
4. `DbchainIngest` 新签名：chatlog_conn=None → chatlog 无新行（只写 AgentDB）
5. 双写开关：chatlog_conn 给了 → chatlog 有行 + dbchain_msgs 侧表映射
6. LogUpdated 回调参数：**session=显示名**（R5：journey/Navigator/人格/
   群配置/记忆全按显示名工作）/ seq 水位 / mention_hint=正文含 @owner_nick；
   talker 只出现在 stats 里（AgentDB 内部主键仍是 talker）
7. 幂等重放：第二次 poll inserted=0 且不回调
8. official/system 会话**永远入库**（全量纳入）；`ignore_official`
   （=runtime dbchain_ignore_official，已重新接线）只决定**是否触发决策**：
   False → 照常回调；True → 入库但不回调
9. kind==skip（isSend=2）过滤
10. `DbChainLoop`：initial_sync 后 identity.load → AgentDB 档案灌入；
    ingest 回调经链桥成 LogUpdated(session=talker)
11. main.py 静态检查：AgentDB/AgentDBReader/locator/fetcher 接线位存在
"""
import ast
import json
import os
import sqlite3
import sys

import pytest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.interaction.dbchain.agentdb import AgentDB
from src.interaction.dbchain.chain import DbChainLoop
from src.interaction.dbchain.identity import IdentityBook
from src.interaction.dbchain.ingest import DbchainIngest
from src.interaction.dbchain.normalize import normalize_row
from src.interaction.msglog import message_log
from src.interaction.loop.unified_queue import UnifiedQueue
from src.shared.types import LogUpdated


# ================================================================ 造数工具
def build_roomdata(entries):
    """构造 roomdata protobuf 字节：entries=[(wxid, 群昵称), ...]。"""
    def _varint(v):
        out = bytearray()
        while True:
            b = v & 0x7F
            v >>= 7
            if v:
                out.append(b | 0x80)
            else:
                out.append(b)
                break
        return bytes(out)

    def _field_bytes(fn, payload):
        return _varint((fn << 3) | 2) + _varint(len(payload)) + payload

    out = b""
    for wxid, nick in entries:
        sub = _field_bytes(1, wxid.encode()) + _field_bytes(2, nick.encode())
        out += _field_bytes(1, sub)
    return bytes(out)


def make_identity_db(path):
    """最小 identity 假库（rcontact + chatroom），返回 IdentityBook。"""
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE rcontact (username TEXT PRIMARY KEY,"
                 " conRemark TEXT, nickname TEXT, alias TEXT, type INTEGER)")
    conn.execute("CREATE TABLE chatroom (chatroomname TEXT PRIMARY KEY,"
                 " roomdata BLOB, displayname TEXT)")
    conn.executemany("INSERT INTO rcontact VALUES (?,?,?,?,?)", [
        ("wxid_self", "", "陈曦", "alias_self", 1),
        ("wxid_friend", "备注名", "昵称名", "alias_f", 4),
        ("wxid_stranger", "", "陌生人甲", "", 3),
        ("wxid_mp", "", "公众号乙", "", 0),
        ("wxid_sys", "", "系统号", "", 33),
    ])
    rd = build_roomdata([("wxid_self", "群昵称S"),
                         ("wxid_friend", "群昵称F")])
    conn.execute("INSERT INTO chatroom VALUES (?,?,?)",
                 ("100@chatroom", rd, "猫猫群"))
    conn.commit()
    conn.close()
    return IdentityBook().load(str(path))


def make_row(msg_id, talker="100@chatroom", content="wxid_friend:\n大家好",
             rtype=1, is_send=0, create_time=None, img_path=""):
    """mirror.poll_once 的行格式（msgId/msgSvrId/type/isSend/…）。"""
    return {"msgId": msg_id, "msgSvrId": 1000 + msg_id, "type": rtype,
            "isSend": is_send,
            "createTime": create_time or (1700000000000 + msg_id),
            "talker": talker, "content": content, "imgPath": img_path}


def norm(msg_id, talker="100@chatroom", content="wxid_friend:\n大家好",
         rtype=1, is_send=0, img_path=""):
    r = make_row(msg_id, talker, content, rtype, is_send, img_path=img_path)
    return normalize_row(r["msgId"], r["msgSvrId"], r["type"], r["isSend"],
                         r["createTime"], r["talker"], r["content"],
                         r["imgPath"])


class FakeMirror:
    """模拟 WxMirror：喂固定增量行 + 记录 initial_sync/close。"""

    def __init__(self, rows=None, mirror_path=""):
        self.rows = list(rows or [])
        self.mirror_path = mirror_path
        self.poll_count = 0
        self.initial_sync_calls = 0
        self.close_calls = 0

    def poll_once(self):
        self.poll_count += 1
        return list(self.rows)

    def initial_sync(self):
        self.initial_sync_calls += 1

    def close(self):
        self.close_calls += 1


class FakeAdb:
    """模拟 AdbDevice：pull 从假设备目录取文件；shell 可注入异常。"""

    def __init__(self, device_dir, existing=None, shell_error=None):
        self.device_dir = device_dir
        self.existing = set(existing or [])
        self.shell_error = shell_error
        self.shell_calls = []
        self.pulled = []

    def shell(self, cmd):
        self.shell_calls.append(cmd)
        if self.shell_error:
            raise self.shell_error
        return ""

    def pull(self, remote, local):
        self.pulled.append((remote, local))
        name = remote.split("/")[-1]
        for root, _dirs, files in os.walk(self.device_dir):
            if name in files and name in self.existing:
                os.makedirs(os.path.dirname(local), exist_ok=True)
                with open(os.path.join(root, name), "rb") as f, \
                        open(local, "wb") as g:
                    g.write(f.read())
                return
        # 设备上没有 → 不产文件（模拟缺失）


class FakeJourney:
    def __init__(self):
        self.processed = []
        self.current_entry = None

    def process_entry(self, entry):
        self.processed.append(entry)
        return True


class FakeDev:
    def wake_and_dim(self):
        self.wake_calls = getattr(self, "wake_calls", 0) + 1

    def restore_screen(self):
        pass


class FakeTools:
    def __init__(self):
        self.dev = FakeDev()


# ================================================================ fixtures
@pytest.fixture
def env(tmp_path):
    """tmp AgentDB + tmp chatlog + 假 identity（全 tmp_path）。"""
    identity = make_identity_db(tmp_path / "mirror.db")
    agentdb = AgentDB(str(tmp_path / "agent.db"))
    agentdb.sync_identity(identity)
    chatlog_path = str(tmp_path / "chatlog.db")
    chatlog_conn = message_log.connect(chatlog_path)
    yield SimpleNamespace(tmp=tmp_path, identity=identity, agentdb=agentdb,
                          chatlog_path=chatlog_path, chatlog_conn=chatlog_conn)
    agentdb.close()
    chatlog_conn.close()


# ================================================================ 1. incremental_ingest
def test_incremental_ingest_stats_and_cursor(env):
    """逐 talker 落库 + 统计结构 + seq/img_cursor 水位。"""
    by_talker = {
        "100@chatroom": [norm(1, content="wxid_friend:\n一"),
                         norm(2, content="wxid_friend:\n二",
                              rtype=3,
                              img_path="THUMBNAIL_DIRPATH://th_" + "a" * 32)],
        "wxid_friend": [norm(3, talker="wxid_friend", content="私聊")],
    }
    res = env.agentdb.incremental_ingest(by_talker)
    assert res["inserted"] == 3
    assert res["talkers"] == 2
    assert "errors" not in res
    by_talker_out = {s["talker"]: s for s in res["sessions"]}
    assert by_talker_out["100@chatroom"]["inserted"] == 2
    assert by_talker_out["100@chatroom"]["seq"] == 2
    assert by_talker_out["100@chatroom"]["img_cursor"] == 1
    assert by_talker_out["100@chatroom"]["new_msg_ids"] == [1, 2]
    assert by_talker_out["wxid_friend"]["inserted"] == 1
    assert by_talker_out["wxid_friend"]["seq"] == 1

    cnt = env.agentdb.conn.execute(
        "SELECT COUNT(*) c FROM messages").fetchone()["c"]
    assert cnt == 3
    assert env.agentdb.get_seq_cursor("100@chatroom") == 2
    assert env.agentdb.get_img_cursor("100@chatroom") == 1


def test_incremental_ingest_replay_zero(env):
    """整批重放：inserted=0，行数不变，游标不推进。"""
    by_talker = {"100@chatroom": [norm(1, content="wxid_friend:\n一"),
                                 norm(2, content="wxid_friend:\n二")]}
    assert env.agentdb.incremental_ingest(by_talker)["inserted"] == 2
    res2 = env.agentdb.incremental_ingest(by_talker)
    assert res2["inserted"] == 0
    assert res2["sessions"][0]["inserted"] == 0
    assert res2["sessions"][0]["new_msg_ids"] == []
    assert env.agentdb.get_seq_cursor("100@chatroom") == 2
    assert env.agentdb.conn.execute(
        "SELECT COUNT(*) c FROM messages").fetchone()["c"] == 2


def test_incremental_ingest_isolates_failing_talker(env):
    """单 talker 失败不影响其他 talker（各自事务），错误进 errors。"""
    real_batch = env.agentdb.transform_batch

    def flaky(talker, rows, identity=None):
        if talker == "100@chatroom":
            raise sqlite3.OperationalError("boom")
        return real_batch(talker, rows, identity=identity)

    env.agentdb.transform_batch = flaky
    res = env.agentdb.incremental_ingest({
        "100@chatroom": [norm(1, content="wxid_friend:\n一")],
        "wxid_friend": [norm(2, talker="wxid_friend", content="私聊")],
    })
    assert res["inserted"] == 1
    assert [e["talker"] for e in res["errors"]] == ["100@chatroom"]
    assert env.agentdb.get_seq_cursor("wxid_friend") == 1
    assert env.agentdb.get_seq_cursor("100@chatroom") == 0


def test_incremental_ingest_empty(env):
    """空输入 → 零统计，不建任何行。"""
    assert env.agentdb.incremental_ingest({}) == {
        "inserted": 0, "talkers": 0, "sessions": []}
    assert env.agentdb.incremental_ingest({"x": []})["inserted"] == 0


# ================================================================ 2. 游标 API
def test_advance_cursor_monotonic_and_force(env):
    """advance_cursor：默认单调不回退；force=True 才允许回退。"""
    env.agentdb.transform_batch("100@chatroom",
                                [norm(1, content="wxid_friend:\n一")])
    assert env.agentdb.get_seq_cursor("100@chatroom") == 1
    # 前进
    assert env.agentdb.advance_cursor("100@chatroom", seq=9) == (9, 0)
    assert env.agentdb.get_seq_cursor("100@chatroom") == 9
    # 回退被拒
    assert env.agentdb.advance_cursor("100@chatroom", seq=3) == (9, 0)
    assert env.agentdb.get_seq_cursor("100@chatroom") == 9
    # force 回退
    assert env.agentdb.advance_cursor("100@chatroom", seq=3,
                                      force=True) == (3, 0)
    # img_cursor 独立推进
    assert env.agentdb.advance_cursor("100@chatroom", img_cursor=4) == (3, 4)
    assert env.agentdb.get_img_cursor("100@chatroom") == 4
    # messages 历史行不动
    assert env.agentdb.conn.execute(
        "SELECT COUNT(*) c FROM messages").fetchone()["c"] == 1


def test_advance_cursor_creates_session_row(env):
    """无 sessions 行的 talker：advance_cursor 按 identity 规则建行。"""
    env.agentdb.advance_cursor("wxid_friend", seq=7)
    row = env.agentdb.conn.execute(
        "SELECT * FROM sessions WHERE talker='wxid_friend'").fetchone()
    assert row["kind"] == "private"
    assert row["name"] == "备注名"
    assert row["msg_cursor"] == 7
    assert env.agentdb.get_seq_cursor("100@chatroom") == 0   # 未知 talker → 0
    assert env.agentdb.get_img_cursor("100@chatroom") == 0


# ================================================================ 3. harvest_thumbs 增量
def test_harvest_thumbs_incremental_limit(env):
    """增量：limit 由 SQL LIMIT 截断；缺文件跳过不更新 thumb_path。"""
    md5_a, md5_b, md5_c = "aa" * 16, "bb" * 16, "cc" * 16
    dev_dir = env.tmp / "dev_image2"
    for md5 in (md5_a, md5_b, md5_c):
        d = dev_dir / md5[0:2] / md5[2:4]
        d.mkdir(parents=True, exist_ok=True)
        (d / f"th_{md5}").write_bytes(b"\xff\xd8\xffjpg")
    for i, md5 in enumerate((md5_a, md5_b, md5_c), 1):
        env.agentdb.transform_row("100@chatroom", norm(
            i, content='wxid_friend:\n<msg><img md5="%s" aeskey="k"'
                       ' length="9"/></msg>' % ("dd" * 16),
            rtype=3, img_path=f"THUMBNAIL_DIRPATH://th_{md5}"))
    adb = FakeAdb(str(dev_dir), existing={f"th_{md5_a}", f"th_{md5_b}"})
    stats = env.agentdb.harvest_thumbs(adb, "acct", limit=2,
                                       workspace=str(env.tmp))
    assert stats == {"total": 2, "ok": 2, "missing": 0, "errors": 0}
    # 第三条未处理（增量轮次下一轮再扫）
    row = env.agentdb.conn.execute(
        "SELECT thumb_path, fetch_status FROM messages WHERE img_idx=3"
    ).fetchone()
    assert row["thumb_path"] == ""
    assert row["fetch_status"] == ""
    # 再跑一次：已落盘的两条不再扫
    stats2 = env.agentdb.harvest_thumbs(
        FakeAdb(str(dev_dir), existing={f"th_{md5_c}"}), "acct",
        workspace=str(env.tmp))
    assert stats2["total"] == 1
    assert stats2["ok"] == 1


def test_harvest_thumbs_missing_and_errors_do_not_raise(env):
    """设备缺文件 → missing；adb 异常 → errors，均不抛（不阻塞主循环）。

    W9/R3 行为变更：确定性缺文件会落 fetch_status='thumb_missing'，默认扫描
    跳过它（防头部饿死）→ 想再试必须显式 retry_missing=True。
    """
    md5 = "ee" * 16
    env.agentdb.transform_row("100@chatroom", norm(
        1, content='wxid_friend:\n<msg><img md5="%s" aeskey="k"'
                   ' length="9"/></msg>' % ("dd" * 16),
        rtype=3, img_path=f"THUMBNAIL_DIRPATH://th_{md5}"))
    stats = env.agentdb.harvest_thumbs(
        FakeAdb(str(env.tmp), existing=set()), "acct", workspace=str(env.tmp))
    assert stats["missing"] == 1 and stats["ok"] == 0
    row = env.agentdb.conn.execute(
        "SELECT thumb_path, fetch_status FROM messages WHERE img_idx=1"
    ).fetchone()
    assert row["thumb_path"] == "" and row["fetch_status"] == "thumb_missing"
    # 默认再扫：thumb_missing 被跳过（不再每轮重扫同一批，防饿死）
    assert env.agentdb.harvest_thumbs(
        FakeAdb(str(env.tmp), existing=set()), "acct",
        workspace=str(env.tmp))["total"] == 0

    # 显式重试（retry_missing=True）+ adb 异常 → errors，不抛
    stats2 = env.agentdb.harvest_thumbs(
        FakeAdb(str(env.tmp), shell_error=OSError("device offline")),
        "acct", workspace=str(env.tmp), retry_missing=True)
    assert stats2["errors"] == 1


# ================================================================ 4-9. ingest 新签名
def _ingest(env, rows, owner_nick="陈曦", chatlog_conn=None,
            callbacks=None, agentdb=None, ignore_official=False):
    mirror = FakeMirror(rows)
    cb = None
    if callbacks is not None:
        cb = lambda s, v, m: callbacks.append((s, v, m))
    ing = DbchainIngest(
        mirror=mirror, identity=env.identity,
        agentdb=agentdb if agentdb is not None else env.agentdb,
        owner_nick=owner_nick, on_log_updated=cb,
        chatlog_conn=chatlog_conn, ignore_official=ignore_official)
    return ing, mirror


def test_ingest_only_agentdb_no_chatlog_rows(env):
    """chatlog_conn=None（默认）：只写 AgentDB，chatlog 一行不写。"""
    rows = [make_row(1, content="wxid_friend:\n大家好"),
            make_row(2, talker="wxid_friend", content="私聊消息")]
    ing, _m = _ingest(env, rows)
    stats = ing.poll_once()
    assert stats["inserted"] == 2
    assert "chatlog_inserted" not in stats
    assert env.agentdb.conn.execute(
        "SELECT COUNT(*) c FROM messages").fetchone()["c"] == 2
    # chatlog 同库文件存在但零行（ingest 没碰它）
    assert env.chatlog_conn.execute(
        "SELECT COUNT(*) c FROM messages").fetchone()["c"] == 0
    assert env.chatlog_conn.execute(
        "SELECT COUNT(*) c FROM sessions").fetchone()["c"] == 0


def test_ingest_dual_write_chatlog_switch(env):
    """chatlog_conn 给了 → 额外双写 chatlog（messages + dbchain_msgs）。"""
    rows = [make_row(1, content="wxid_friend:\n大家好"),
            make_row(2, talker="wxid_friend", content="私聊消息")]
    ing, _m = _ingest(env, rows, chatlog_conn=env.chatlog_conn)
    stats = ing.poll_once()
    assert stats["inserted"] == 2
    assert stats["chatlog_inserted"] == 2
    assert env.agentdb.conn.execute(
        "SELECT COUNT(*) c FROM messages").fetchone()["c"] == 2
    assert env.chatlog_conn.execute(
        "SELECT COUNT(*) c FROM messages").fetchone()["c"] == 2
    assert env.chatlog_conn.execute(
        "SELECT COUNT(*) c FROM dbchain_msgs").fetchone()["c"] == 2
    # 双写也幂等：重放不重复写 chatlog
    ing2, _m2 = _ingest(env, rows, chatlog_conn=env.chatlog_conn)
    stats2 = ing2.poll_once()
    assert stats2["inserted"] == 0
    assert "chatlog_inserted" not in stats2
    assert env.chatlog_conn.execute(
        "SELECT COUNT(*) c FROM messages").fetchone()["c"] == 2


def test_ingest_log_updated_callback_args(env):
    """回调参数：session=显示名（R5）+ seq 水位 + mention_hint；talker 在 stats。"""
    rows = [
        make_row(1, content="wxid_friend:\n@陈曦 看一下"),
        make_row(2, content="wxid_friend:\n第二条"),
        make_row(3, talker="wxid_friend", content="私聊消息"),
    ]
    callbacks = []
    ing, _m = _ingest(env, rows, callbacks=callbacks)
    stats = ing.poll_once()
    assert len(callbacks) == 2
    by_session = {c[0]: c for c in callbacks}
    # 群：session 是显示名（不是 talker！R5 端到端审查结论）
    assert set(by_session) == {"猫猫群", "备注名"}
    assert "100@chatroom" not in by_session
    assert by_session["猫猫群"][1] == 2          # version = seq 水位
    assert by_session["猫猫群"][2] is True       # mention_hint
    assert by_session["备注名"][1] == 1
    assert by_session["备注名"][2] is False
    # AgentDB 内部主键仍是 talker：stats 同时给 talker 与显示名
    names = {s["talker"]: s["session"] for s in stats["sessions"]}
    assert names["100@chatroom"] == "猫猫群"
    assert names["wxid_friend"] == "备注名"
    assert all(s["notified"] for s in stats["sessions"])
    # 水位与 reader 的水位同源
    assert env.agentdb.get_seq_cursor("100@chatroom") == 2


def test_ingest_replay_no_callback(env):
    """幂等重放：inserted=0、不回调、AgentDB 行数不变。"""
    rows = [make_row(1, content="wxid_friend:\n大家好")]
    callbacks = []
    ing, mirror = _ingest(env, rows, callbacks=callbacks)
    assert ing.poll_once()["inserted"] == 1
    assert len(callbacks) == 1
    stats2 = ing.poll_once()
    assert stats2["inserted"] == 0
    assert stats2["sessions"] == []
    assert len(callbacks) == 1
    assert env.agentdb.conn.execute(
        "SELECT COUNT(*) c FROM messages").fetchone()["c"] == 1


def _official_rows():
    return [
        make_row(1, talker="gh_abc123", content="公众号推送"),
        make_row(2, talker="filehelper", content="文件助手"),
        make_row(3, talker="wxid_mp", content="服务号消息"),
        make_row(4, talker="wxid_sys", content="系统消息"),
        make_row(5, content="wxid_friend:\n正常群消息"),
    ]


def test_ingest_official_stored_and_notified_when_enabled(env):
    """ignore_official=False：official/system 全量入库 + 照常触发决策。"""
    callbacks = []
    ing, _m = _ingest(env, _official_rows(), callbacks=callbacks)
    stats = ing.poll_once()
    assert stats["inserted"] == 5          # 全量纳入，一条不丢
    kinds = {r["talker"]: r["kind"] for r in env.agentdb.conn.execute(
        "SELECT talker, kind FROM sessions").fetchall()}
    assert kinds["gh_abc123"] == "official"
    assert kinds["filehelper"] == "official"
    assert kinds["wxid_mp"] == "official"
    assert kinds["wxid_sys"] == "system"
    # 回调 session = 显示名（无档案的公众号/系统号退化为 talker 本身）
    assert sorted(c[0] for c in callbacks) == sorted(
        ["猫猫群", "filehelper", "gh_abc123", "公众号乙", "系统号"])


def test_ingest_ignore_official_rewired_blocks_decision_only(env):
    """ignore_official=True（runtime dbchain_ignore_official 默认值）：
    official/system **仍然入库**（全量纳入），只是不触发决策。"""
    callbacks = []
    ing, _m = _ingest(env, _official_rows(), callbacks=callbacks,
                      ignore_official=True)
    stats = ing.poll_once()
    assert stats["inserted"] == 5          # 数据层一条不丢
    assert [c[0] for c in callbacks] == ["猫猫群"]     # 只有正常群触发
    by_talker = {s["talker"]: s for s in stats["sessions"]}
    for talker in ("gh_abc123", "filehelper", "wxid_mp", "wxid_sys"):
        assert by_talker[talker]["inserted"] == 1
        assert by_talker[talker]["notified"] is False
    assert by_talker["100@chatroom"]["notified"] is True
    # 公众号/系统号的消息行确实在 AgentDB 里（agent 读得到）
    cnt = env.agentdb.conn.execute(
        "SELECT COUNT(*) c FROM messages WHERE talker IN"
        " ('gh_abc123','filehelper','wxid_mp','wxid_sys')").fetchone()["c"]
    assert cnt == 4


def test_ingest_skip_filtered(env):
    """isSend=2（发送中瞬态）不入库、不回调。"""
    rows = [make_row(1, content="wxid_friend:\n发送中", is_send=2),
            make_row(2, content="wxid_friend:\n正常消息")]
    callbacks = []
    ing, _m = _ingest(env, rows, callbacks=callbacks)
    stats = ing.poll_once()
    assert stats["polled"] == 2
    assert stats["inserted"] == 1
    assert len(callbacks) == 1
    assert env.agentdb.conn.execute(
        "SELECT COUNT(*) c FROM messages").fetchone()["c"] == 1


def test_ingest_empty_poll(env):
    """空轮：零统计、零回调。"""
    callbacks = []
    ing, _m = _ingest(env, [], callbacks=callbacks)
    stats = ing.poll_once()
    assert stats == {"polled": 0, "inserted": 0, "talkers": 0, "sessions": []}
    assert callbacks == []


def test_ingest_requires_agentdb_or_chatlog(env):
    """两者都不给 → 构造即报错（避免静默丢消息）。"""
    with pytest.raises(ValueError):
        DbchainIngest(mirror=FakeMirror(), identity=env.identity)


# ================================================================ 10. chain 接线
def test_chain_reload_identity_syncs_agentdb_and_bridges_logupdated(env, tmp_path):
    """DbChainLoop：initial_sync → identity.load → AgentDB 档案灌入；
    ingest 回调经链桥成 LogUpdated(session=talker)。"""
    # 全新的 AgentDB（未灌档案），验证 chain 自己灌
    fresh = AgentDB(str(tmp_path / "chain_agent.db"))
    assert fresh.stats()["users"] == 0
    mirror = FakeMirror([make_row(1, content="wxid_friend:\n大家好")],
                        mirror_path=str(tmp_path / "mirror.db"))
    ing = DbchainIngest(mirror=mirror, identity=env.identity, agentdb=fresh,
                        owner_nick="陈曦")
    queue = UnifiedQueue(snapshot_path=str(tmp_path / "queue.json"))
    loop = DbChainLoop(mirror=mirror, ingest=ing, queue=queue,
                       journey=FakeJourney(), tools=FakeTools(),
                       config=None, agentdb=fresh)
    received = []
    loop.set_on_log_updated(received.append)
    loop.run(once=True)
    # 档案已灌入（users/chatrooms/members + 群 session 预建）
    assert fresh.stats()["users"] == 5
    assert fresh.stats()["chatrooms"] == 1
    assert fresh.stats()["chatroom_members"] == 2
    # 消息落库 + 四元组快照（先档案后消息，群昵称不为空）
    row = fresh.conn.execute(
        "SELECT sender_group_nick, sender_nickname FROM messages").fetchone()
    assert row["sender_group_nick"] == "群昵称F"
    assert row["sender_nickname"] == "昵称名"
    # LogUpdated 桥：session=talker
    assert len(received) == 1
    assert isinstance(received[0], LogUpdated)
    assert received[0].session == "猫猫群"      # 显示名（R5）
    assert received[0].version == 1
    assert received[0].mention_hint is False
    # 单轮收尾
    assert mirror.initial_sync_calls == 1
    assert mirror.close_calls == 1
    fresh.close()


def test_chain_agentdb_from_ingest_attribute(tmp_path):
    """未显式传 agentdb：从 ingest.agentdb 取（旧装配兼容）。"""
    identity = make_identity_db(tmp_path / "mirror.db")
    adb = AgentDB(str(tmp_path / "agent.db"))
    ing = DbchainIngest(mirror=FakeMirror(mirror_path=str(tmp_path / "mirror.db")),
                        identity=identity, agentdb=adb, owner_nick="陈曦")
    loop = DbChainLoop(mirror=ing.mirror, ingest=ing, queue=None,
                       journey=FakeJourney(), tools=FakeTools(), config=None)
    assert loop._agentdb is adb
    adb.close()


# ================================================================ 12. main 接线位不炸
class _FakeRuntime:
    def __init__(self, **kv):
        self._kv = kv

    def get(self, key, default=None):
        return self._kv.get(key, default)


class _FakeBundleSender:
    def __init__(self):
        self.locator = "unset"

    def set_locator(self, locator):
        self.locator = locator


def _wire(env, tmp_path, chatlog_conn=None, import_stub=None, monkeypatch=None):
    """跑 main._wire_dbchain_actions：locator/fetcher 接线位。"""
    import src.main as main_mod
    if import_stub is not None:
        monkeypatch.setattr(main_mod, "_try_import_module", import_stub)
    mirror = FakeMirror(mirror_path=str(tmp_path / "mirror.db"))
    ing = DbchainIngest(mirror=mirror, identity=env.identity,
                        agentdb=env.agentdb, owner_nick="陈曦",
                        chatlog_conn=chatlog_conn)
    comp = {"dbchain": {"mirror": mirror, "ingest": ing,
                        "agentdb": env.agentdb}}
    manifest = []
    bs = _FakeBundleSender()
    main_mod._wire_dbchain_actions(
        comp, manifest, FakeTools(), _FakeRuntime(), {"media": str(tmp_path)},
        env.agentdb, env.identity, chatlog_conn or env.chatlog_conn, bs)
    return comp, manifest, bs


def test_wire_actions_no_locator_without_dual_write(env, tmp_path):
    """只写 AgentDB（无 chatlog 双写）→ 接 **AgentDB 版** locator
    （不依赖 chatlog.wxid_map）；fetcher 用镜像版接上；全程不抛。

    2026-09-09 断言更新（W2 落地 AgentDBLocator 后，跨 worker 影响）：
    旧断言假设"AgentDB 版缺失 → 不接 locator"，现
    `AgentDBLocator(agentdb=…, identity=…)` 可构造 → locator 已接线，
    BundleSender 不再回退旧 OCR 逻辑。
    """
    comp, manifest, bs = _wire(env, tmp_path, chatlog_conn=None)
    assert bs.locator is comp["dbchain"]["locator"]
    wired = next(m for m in manifest if "locator 已接线" in m)
    assert "AgentDBLocator" in wired
    # fetcher 已接线（AgentDB 版缺失 → 镜像版兜底）
    assert "fetcher" in comp["dbchain"]
    assert any("fetcher 已接线" in m for m in manifest)


def test_wire_actions_dual_write_wires_chatlog_locator(env, tmp_path):
    """chatlog 双写开着 → 旧 DbLocator 可接（wxid_map 有数据），
    并调 bundle_sender.set_locator。"""
    comp, manifest, bs = _wire(env, tmp_path,
                               chatlog_conn=env.chatlog_conn)
    assert "locator" in comp["dbchain"]
    assert bs.locator is comp["dbchain"]["locator"]
    assert any("locator 已接线" in m for m in manifest)


def test_wire_actions_import_failure_only_warns(env, tmp_path, monkeypatch):
    """locate/fetch 模块 import 失败 → 只记 manifest 警告，不抛。"""
    comp, manifest, bs = _wire(
        env, tmp_path, import_stub=lambda dotted: (None, ImportError("boom")),
        monkeypatch=monkeypatch)
    assert "locator" not in comp["dbchain"]
    assert "fetcher" not in comp["dbchain"]
    assert sum("未接线" in m for m in manifest) == 2
    assert bs.locator == "unset"


# ================================================================ 11. main.py 静态检查
def _main_src():
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "src", "main.py")
    with open(path, encoding="utf-8") as f:
        return f.read()


def test_main_assembles_agentdb_and_reader():
    """dbchain 分支装配 AgentDB(workspace/agentdb/agent.db) + AgentDBReader。"""
    src = _main_src()
    assert 'os.path.join(workspace_root, "agentdb")' in src
    assert 'os.path.join(agentdb_dir, "agent.db")' in src
    assert "agentdb = AgentDB(agentdb_path)" in src
    assert "agentdb_reader = AgentDBReader(lambda: agentdb_path)" in src
    assert 'comp["agentdb_reader"] = agentdb_reader' in src
    assert 'comp["agentdb"] = agentdb' in src


def test_main_ingest_new_signature_and_config_rewired():
    """DbchainIngest 用新签名（agentdb=）；dbchain 分支不再传 chatlog conn=；
    dbchain_ignore_official 重新接线（只抑制触发，不抑制入库）。"""
    src = _main_src()
    assert "ingest = DbchainIngest(" in src
    assert "agentdb=agentdb," in src
    assert 'ignore_official = bool(runtime.get("dbchain_ignore_official"' in src
    assert "ignore_official=ignore_official," in src
    assert "conn=conn," not in src.split("ingest = DbchainIngest(")[1].split(")")[0]
    # manifest 说明该键语义（全量入库 + 是否触发决策）
    assert "官方/系统会话全量入库" in src
    # DbChainLoop 拿到 agentdb（identity 重载后灌档案）
    assert "config=runtime, agentdb=agentdb)" in src


def test_main_locator_fetcher_slots_reserved():
    """locator/fetcher 接线位预留：可选件不可用只记 manifest 警告。"""
    src = _main_src()
    assert "_wire_dbchain_actions(" in src
    assert "AgentDBLocator" in src
    assert "AgentDBImageFetcher" in src
    assert "_construct_first" in src
    assert "bundle_sender.set_locator(locator)" in src


def test_main_ocrcv_branch_untouched():
    """ocrcv 路径条件化保留（Scanner/NotifyWatcher/bridge 与 InteractionLoop）。"""
    src = _main_src()
    assert "if not dbchain_mode:" in src
    assert "loop = InteractionLoop(scanner, watcher, queue, journey, tools," in src
    assert 'comp.get("bridge")' in src
    assert 'comp.get("bridge_stop")' in src


def test_main_py_parses_and_imports():
    src = _main_src()
    ast.parse(src)
    import src.main  # noqa: F401
