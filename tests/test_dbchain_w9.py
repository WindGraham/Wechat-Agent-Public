# -*- coding: utf-8 -*-
"""test_dbchain_w9.py — W9 异常路径修复单测（R3 审查报告，全部 tmp，不触真机）。

覆盖 R3 的 11 项缺陷（每项至少一条复现测试）：
 1. [P1] seq 冲突不再静默丢消息（CursorConflict + 修游标后消息仍在）
 2. [P1] 双进程 transform_row 800/800（multiprocessing 真并发）
 3. [P1] 群聊无前缀 sender_wxid=''（不拿 talker 兜底造人）+ renormalize_senders
 4. [P1] harvest 头部缺文件不再饿死后面行（fetch_status='thumb_missing'）
 5. [P2] 跨线程调用不再 ProgrammingError
 6. [P2] harvest 设备 I/O 在全局锁外
 7. [P2] sync_identity 悬挂事务/异常后不抛事务错误
 8. [P2] ref_msg_id ORDER BY seq LIMIT 1 + miss 时 extra.ref_pending=1
 9. [P2] advance_cursor 不得低于 MAX(seq)（force 也不行）
10. [P2] fetch_status 单调升级（full_ok 不被 thumb_ok 覆盖）
11. [P3] 索引迁移幂等（老库 + 新库各跑两次）+ stats 实际 upsert 计数 +
    _owner_wxid 缓存失效

不碰真机、不碰 workspace/agentdb/agent.db（生产库只读）。
"""
import json
import os
import sqlite3
import sys
import threading
import time

import multiprocessing as mp
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.interaction.dbchain.agentdb import (
    AgentDB, CursorConflict, FETCH_FULL_OK, FETCH_THUMB_ERROR,
    FETCH_THUMB_MISSING, FETCH_THUMB_OK, _merge_fetch_status)
from src.interaction.dbchain.identity import IdentityBook
from src.interaction.dbchain.normalize import normalize_row

TALKER = "100@chatroom"
PRIVATE = "wxid_friend"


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
    """造最小 identity 假库（rcontact + chatroom），返回 IdentityBook。"""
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
                 (TALKER, rd, "猫猫群"))
    conn.commit()
    conn.close()
    return IdentityBook().load(str(path))


def norm(msg_id, talker=TALKER, content="wxid_friend:\n大家好", rtype=1,
         is_send=0, msg_svr_id=None, create_time=None, img_path=""):
    return normalize_row(msg_id, msg_svr_id if msg_svr_id is not None
                         else 1000 + msg_id, rtype, is_send,
                         create_time or (1700000000000 + msg_id),
                         talker, content, img_path)


def image_norm(msg_id, thumb, talker=TALKER, is_send=0, prefix=True):
    md5 = "b" * 32
    content = ("wxid_friend:\n" if (prefix and talker.endswith("@chatroom"))
               else "") + f'<msg><img md5="{md5}" aeskey="k" length="1024"/></msg>'
    return norm(msg_id, talker=talker, content=content, rtype=3, is_send=is_send,
                img_path=f"THUMBNAIL_DIRPATH://th_{thumb}")


def quote_norm(msg_id, ref_svrid, talker=TALKER, sender="wxid_friend"):
    content = (f"{sender}:\n" if talker.endswith("@chatroom") else "") + (
        f'<msg><appmsg><type>57</type><title>引用评论</title>'
        f'<refermsg><svrid>{ref_svrid}</svrid>'
        f'<displayname>主人</displayname><content>被引内容</content>'
        f'<type>1</type></refermsg></appmsg></msg>')
    return norm(msg_id, talker=talker, content=content, rtype=49)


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


def make_device_file(device_dir, thumb_md5, content=b"\xff\xd8\xffjpg"):
    d = os.path.join(device_dir, thumb_md5[0:2], thumb_md5[2:4])
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, f"th_{thumb_md5}"), "wb") as f:
        f.write(content)


def count_messages(db, where="1=1", args=()):
    return db.conn.execute(
        f"SELECT COUNT(*) c FROM messages WHERE {where}", args).fetchone()["c"]


# ================================================================ fixture
class _Env:
    def __init__(self, tmp_path, mirror, identity, db):
        self.tmp = tmp_path
        self.mirror = mirror
        self.identity = identity
        self.db = db


@pytest.fixture
def env(tmp_path):
    mirror = tmp_path / "mirror.db"
    identity = make_identity_db(mirror)
    db = AgentDB(str(tmp_path / "agent.db"))
    db.sync_identity(identity)
    yield _Env(tmp_path, mirror, identity, db)
    db.close()


# ================================================================ 1. seq 冲突
def test_seq_conflict_raises_and_message_recoverable(env):
    """[P1] 游标落后 → seq 冲突显式 raise（不再 return None 静默丢）。"""
    db = env.db
    for i in range(1, 6):
        db.transform_row(TALKER, norm(i))
    assert db.get_seq_cursor(TALKER) == 5
    # 制造坏水位（旧版 advance_cursor(force=True) 的后果）
    db.conn.execute("UPDATE sessions SET msg_cursor=2 WHERE talker=?", (TALKER,))
    db.conn.commit()

    with pytest.raises(CursorConflict) as ei:
        db.transform_row(TALKER, norm(2002))
    assert ei.value.talker == TALKER
    assert ei.value.seq == 3 and ei.value.wx_msg_id == 2002
    assert ei.value.msg_cursor == 2
    # 旧实现：返回 None（消息消失）。现在：异常可见 + 消息未半途落库
    assert count_messages(db, "wx_msg_id=2002") == 0
    assert count_messages(db) == 5
    # 异常后连接不留半开事务（写锁必须释放）
    assert db.conn.in_transaction is False

    # 修复游标到 MAX(seq) → 重放成功，消息不丢
    assert db.advance_cursor(TALKER) == (5, 0)
    rid = db.transform_row(TALKER, norm(2002))
    assert rid is not None
    row = db.conn.execute("SELECT * FROM messages WHERE id=?", (rid,)).fetchone()
    assert row["seq"] == 6 and row["wx_msg_id"] == 2002
    assert count_messages(db) == 6


def test_advance_cursor_never_below_max_seq_even_force(env):
    """[P2] R3 复现：advance_cursor(force=True) 回退 → 不再允许低于 MAX(seq)。"""
    db = env.db
    for i in range(1, 6):
        db.transform_row(TALKER, norm(i))
    # force 也修不回去：一律"修复到 MAX(seq)"
    assert db.advance_cursor(TALKER, seq=2, force=True) == (5, 0)
    assert db.get_seq_cursor(TALKER) == 5
    # 下一条新消息不再撞 seq（旧实现这里返回 None → 消息永久消失）
    rid = db.transform_row(TALKER, norm(2002))
    row = db.conn.execute("SELECT * FROM messages WHERE id=?", (rid,)).fetchone()
    assert row["seq"] == 6
    # 非 force 仍然拒绝回退（既有 w1 语义保留）
    assert db.advance_cursor(TALKER, seq=3) == (6, 0)
    # 前进/修复都允许
    assert db.advance_cursor(TALKER, seq=20) == (20, 0)


def test_replay_wins_over_seq_conflict(env):
    """重放（同 wx_msg_id）即使在游标落后时也返回既有行 id，不抛。"""
    db = env.db
    rid5 = db.transform_row(TALKER, norm(5))
    db.conn.execute("UPDATE sessions SET msg_cursor=1 WHERE talker=?", (TALKER,))
    db.conn.commit()
    assert db.transform_row(TALKER, norm(5)) == rid5       # 重放
    assert count_messages(db) == 1
    assert db.get_seq_cursor(TALKER) == 1                  # 重放不推进游标


def test_batch_seq_conflict_rolls_back(env):
    """批量撞 seq：抛 CursorConflict 且整批回滚（不半途落库）。"""
    db = env.db
    for i in range(1, 4):
        db.transform_row(TALKER, norm(i))
    db.conn.execute("UPDATE sessions SET msg_cursor=1 WHERE talker=?", (TALKER,))
    db.conn.commit()
    with pytest.raises(CursorConflict):
        db.transform_batch(TALKER, [norm(50), norm(51)])
    assert count_messages(db, "wx_msg_id IN (50,51)") == 0
    assert db.get_seq_cursor(TALKER) == 1
    assert db.conn.in_transaction is False


# ================================================================ 2. 双进程
def _mp_worker(db_path, mirror_path, msg_ids, queue):
    """子进程：逐条 transform_row；撞冲突/锁就重试（真实多进程写同一库）。"""
    identity = IdentityBook().load(mirror_path)
    db = AgentDB(db_path)
    db.sync_identity(identity)
    for mid in msg_ids:
        for _attempt in range(200):
            try:
                db.transform_row(TALKER, norm(mid))
                break
            except CursorConflict:
                time.sleep(0.005)
            except sqlite3.OperationalError as e:      # database is locked
                if "locked" not in str(e) and "busy" not in str(e):
                    queue.put(f"{mid}: {e}")
                    break
                time.sleep(0.02)
        else:
            queue.put(f"{mid}: retry exhausted")
    db.close()


def test_two_process_transform_row_800(tmp_path):
    """[P1] R3 复现：双进程各 400 条单条 API → 800 行全落库（旧实现 799）。"""
    db_path = str(tmp_path / "agent.db")
    mirror = str(tmp_path / "mirror.db")
    make_identity_db(mirror)
    AgentDB(db_path).close()      # 父进程先建库/建索引，避免并发建表

    ctx = mp.get_context("fork")
    queue = ctx.Queue()
    ids_a = list(range(1, 401))
    ids_b = list(range(401, 801))
    procs = [ctx.Process(target=_mp_worker,
                         args=(db_path, mirror, ids, queue))
             for ids in (ids_a, ids_b)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(180)
    assert [p.exitcode for p in procs] == [0, 0]
    errors = []
    while not queue.empty():
        errors.append(queue.get())
    assert errors == []

    db = AgentDB(db_path)
    try:
        assert count_messages(db) == 800
        seqs = [r["seq"] for r in db.conn.execute(
            "SELECT seq FROM messages WHERE talker=? ORDER BY seq",
            (TALKER,)).fetchall()]
        assert seqs == list(range(1, 801))              # 连续无洞
        ids = {r["wx_msg_id"] for r in db.conn.execute(
            "SELECT wx_msg_id FROM messages WHERE talker=?", (TALKER,)).fetchall()}
        assert ids == set(ids_a) | set(ids_b)           # 一条不少
        assert db.get_seq_cursor(TALKER) == 800
    finally:
        db.close()


# ================================================================ 3. sender 兜底
def test_group_no_prefix_sender_empty(env):
    """[P1] 群聊无前缀 → sender_wxid=''（旧实现兜底 talker，prompt 凭空造人）。"""
    db = env.db
    # system（真机 776 行）
    rid = db.transform_row(TALKER, norm(
        1, content="你撤回了一条消息", rtype=10000))
    row = db.conn.execute("SELECT * FROM messages WHERE id=?", (rid,)).fetchone()
    assert row["kind"] == "system"
    assert row["sender_wxid"] == ""
    assert row["sender_group_nick"] == "" and row["sender_nickname"] == ""
    assert row["sender_remark"] == ""
    assert row["is_mine"] == 0

    # placeholder（真机 1,494 行，appmsg type=62）
    rid = db.transform_row(TALKER, norm(
        2, content="<msg><appmsg><type>62</type>"
                   "<title>[不支持的消息]</title></appmsg></msg>", rtype=49))
    row = db.conn.execute("SELECT * FROM messages WHERE id=?", (rid,)).fetchone()
    assert row["kind"] == "placeholder"
    assert row["sender_wxid"] == ""

    # 图片无前缀（群）
    rid = db.transform_row(TALKER, image_norm(3, "aa" * 16, prefix=False))
    row = db.conn.execute("SELECT * FROM messages WHERE id=?", (rid,)).fetchone()
    assert row["kind"] == "image" and row["sender_wxid"] == ""

    # 绝不出现 sender_wxid == talker
    assert count_messages(db, "sender_wxid = talker") == 0


def test_prefixed_group_and_private_sender_unchanged(env):
    """有前缀的群消息 / 私聊：sender 快照语义不变（不误伤）。"""
    db = env.db
    rid = db.transform_row(TALKER, norm(1, content="wxid_friend:\n大家好"))
    row = db.conn.execute("SELECT * FROM messages WHERE id=?", (rid,)).fetchone()
    assert row["sender_wxid"] == "wxid_friend"
    assert row["sender_group_nick"] == "群昵称F"
    assert row["sender_nickname"] == "昵称名" and row["sender_remark"] == "备注名"

    rid = db.transform_row(PRIVATE, norm(2, talker=PRIVATE, content="私聊正文"))
    row = db.conn.execute("SELECT * FROM messages WHERE id=?", (rid,)).fetchone()
    assert row["sender_wxid"] == PRIVATE        # 私聊保持 talker
    assert row["sender_nickname"] == "昵称名"

    # isSend=1 无前缀仍归库主（w1/agentdb 既有语义）
    rid = db.transform_row(TALKER, norm(3, content="我直接发的", is_send=1))
    row = db.conn.execute("SELECT * FROM messages WHERE id=?", (rid,)).fetchone()
    assert row["sender_wxid"] == "wxid_self" and row["is_mine"] == 1


def test_renormalize_senders_explicit_only(env):
    """[P1] 历史脏行默认不回改；renormalize_senders() 显式修复。"""
    db = env.db
    # 造一条旧版脏行（sender_wxid=talker，快照从群 id 查出来）
    db.conn.execute(
        "INSERT INTO messages(talker, seq, wx_msg_id, msg_svr_id, ts,"
        " sender_wxid, sender_group_nick, sender_nickname, sender_remark,"
        " is_mine, kind, text, extra_json, img_idx, thumb_path, full_path,"
        " fetch_status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (TALKER, 1, 9001, 0, 1700000000000, TALKER, "", "示例群I", "",
         0, "placeholder", "[不支持的消息]", "{}", 0, "", "", ""))
    db.conn.execute("UPDATE sessions SET msg_cursor=1 WHERE talker=?", (TALKER,))
    db.conn.commit()
    # 新行照常写（不会顺手回改历史行）
    db.transform_row(TALKER, norm(2, content="wxid_friend:\n新消息"))
    row = db.conn.execute(
        "SELECT * FROM messages WHERE wx_msg_id=9001").fetchone()
    assert row["sender_wxid"] == TALKER        # 默认不回改（历史快照语义）

    st = db.renormalize_senders()
    assert st == {"scanned": 1, "fixed": 1}
    row = db.conn.execute(
        "SELECT * FROM messages WHERE wx_msg_id=9001").fetchone()
    assert row["sender_wxid"] == ""
    assert row["sender_nickname"] == "" and row["sender_group_nick"] == ""
    # 幂等：再跑一次无事可做
    assert db.renormalize_senders() == {"scanned": 0, "fixed": 0}
    # 只修群聊；私聊行不动
    db.transform_row(PRIVATE, norm(3, talker=PRIVATE, content="私聊"))
    assert db.renormalize_senders(talker=TALKER)["scanned"] == 0


# ================================================================ 4. harvest 饥饿
def test_harvest_missing_head_does_not_starve(env):
    """[P1] 头部缺文件 → 落 thumb_missing → 下一轮推进到后面的行。"""
    db = env.db
    md5s = [f"{i:02x}" * 16 for i in range(1, 6)]
    for i, m in enumerate(md5s, 1):
        db.transform_row(TALKER, image_norm(i, m))
    dev = str(env.tmp / "dev_image2")
    # 设备上只有第 4、5 张（头部 1/2/3 永久缺失）
    for m in md5s[3:]:
        make_device_file(dev, m)

    def _harvest(limit=2):
        return db.harvest_thumbs(
            FakeAdb(dev, existing={f"th_{m}" for m in md5s[3:]}), "acct",
            workspace=str(env.tmp), limit=limit)

    s1 = _harvest()
    assert (s1["total"], s1["ok"], s1["missing"]) == (2, 0, 2)
    # 旧实现：这两行 fetch_status 仍为 '' → 每轮都选同一批，后面的行永远轮不到
    rows = {r["img_idx"]: r for r in db.conn.execute(
        "SELECT img_idx, thumb_path, fetch_status FROM messages").fetchall()}
    assert rows[1]["fetch_status"] == FETCH_THUMB_MISSING
    assert rows[2]["fetch_status"] == FETCH_THUMB_MISSING
    assert rows[1]["thumb_path"] == "" and rows[2]["thumb_path"] == ""

    s2 = _harvest()          # 推进到第 3、4 行
    assert (s2["total"], s2["ok"], s2["missing"]) == (2, 1, 1)
    s3 = _harvest()          # 推进到第 5 行
    assert (s3["total"], s3["ok"], s3["missing"]) == (1, 1, 0)
    rows = {r["img_idx"]: r for r in db.conn.execute(
        "SELECT img_idx, thumb_path, fetch_status FROM messages").fetchall()}
    assert rows[4]["thumb_path"] != "" and rows[5]["thumb_path"] != ""
    assert rows[4]["fetch_status"] == FETCH_THUMB_OK
    assert rows[1]["fetch_status"] == FETCH_THUMB_MISSING
    # 全部有终态：默认再扫无事可做（不再每轮重扫同一批）
    assert _harvest(limit=0)["total"] == 0


def test_harvest_retry_missing_explicit(env):
    """retry_missing=True 显式重试 thumb_missing 行（设备补齐后能补回）。"""
    db = env.db
    md5 = "ee" * 16
    db.transform_row(TALKER, image_norm(1, md5))
    dev = str(env.tmp / "dev_image2")
    assert db.harvest_thumbs(FakeAdb(dev, existing=set()), "acct",
                             workspace=str(env.tmp))["missing"] == 1
    assert db.harvest_thumbs(FakeAdb(dev, existing=set()), "acct",
                             workspace=str(env.tmp))["total"] == 0
    # 设备侧补上文件 → 显式重试落盘
    make_device_file(dev, md5)
    stats = db.harvest_thumbs(
        FakeAdb(dev, existing={f"th_{md5}"}), "acct", workspace=str(env.tmp),
        retry_missing=True)
    assert (stats["total"], stats["ok"]) == (1, 1)
    row = db.conn.execute("SELECT * FROM messages WHERE img_idx=1").fetchone()
    assert row["thumb_path"] != "" and row["fetch_status"] == FETCH_THUMB_OK


def test_harvest_errors_are_retryable(env):
    """设备异常 → errors 计数 + fetch_status='thumb_error'（下一轮仍扫，不冻结）。"""
    db = env.db
    md5 = "ee" * 16
    db.transform_row(TALKER, image_norm(1, md5))
    dev = str(env.tmp / "dev_image2")
    stats = db.harvest_thumbs(
        FakeAdb(dev, shell_error=OSError("device offline")), "acct",
        workspace=str(env.tmp))
    assert stats["errors"] == 1 and stats["ok"] == 0
    row = db.conn.execute("SELECT * FROM messages WHERE img_idx=1").fetchone()
    assert row["fetch_status"] == FETCH_THUMB_ERROR
    assert row["thumb_path"] == ""
    # 默认扫描仍包含它（瞬时错误不落 thumb_missing）
    assert db.harvest_thumbs(FakeAdb(dev, existing=set()), "acct",
                             workspace=str(env.tmp))["total"] == 1


def test_harvest_device_io_outside_lock(env):
    """[P2] harvest 做设备 I/O 时不持全局锁（其它线程能照常读库）。"""
    db = env.db
    db.transform_row(TALKER, image_norm(1, "aa" * 16))
    started = threading.Event()
    release = threading.Event()

    class BlockingAdb:
        def shell(self, cmd):
            return ""

        def pull(self, remote, local):
            started.set()
            assert release.wait(10)
            os.makedirs(os.path.dirname(local), exist_ok=True)
            with open(local, "wb") as f:
                f.write(b"\xff\xd8\xffjpg")

    out = {}
    t = threading.Thread(
        target=lambda: out.update(db.harvest_thumbs(
            BlockingAdb(), "acct", workspace=str(env.tmp))))
    t.start()
    try:
        assert started.wait(10), "harvest 未开始设备 I/O"
        # pull 阻塞期间另一线程必须能拿到锁读库（旧实现 @_locked 全程持锁 → 卡死）
        done = threading.Event()

        def _probe():
            db.session_name(TALKER)
            done.set()

        threading.Thread(target=_probe, daemon=True).start()
        assert done.wait(5), "harvest 持全局锁做设备 I/O"
    finally:
        release.set()
        t.join(20)
    assert out.get("ok") == 1


# ================================================================ 5. 跨线程
def test_cross_thread_calls_no_programming_error(env):
    """[P2] 同一连接跨线程读写不再 sqlite3.ProgrammingError。"""
    db = env.db
    errors = []

    def _write(i):
        try:
            db.transform_row(TALKER, norm(i))
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=_write, args=(i,))
               for i in range(1, 21)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert errors == []
    assert count_messages(db) == 20
    # 读线程
    names = []

    def _read():
        try:
            names.append(db.session_name(TALKER))
            names.append(db.session_kind(TALKER))
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    t = threading.Thread(target=_read)
    t.start()
    t.join(10)
    assert errors == []
    assert names == ["猫猫群", "chatroom"]


# ================================================================ 6. sync_identity 事务
def test_sync_identity_survives_dangling_transaction(env):
    """[P2] 连接上有悬挂事务时 sync_identity 不再抛事务错误。"""
    db = env.db
    db.transform_row(TALKER, norm(1))
    # 悬挂事务（旧实现：BEGIN IMMEDIATE → "cannot start a transaction within
    # a transaction"）
    db.conn.execute("UPDATE users SET nickname='手工改' WHERE wxid=?", (PRIVATE,))
    assert db.conn.in_transaction is True
    stats = db.sync_identity(env.identity)      # 不抛
    assert stats["users_total"] == 5
    row = db.conn.execute("SELECT nickname FROM users WHERE wxid=?",
                          (PRIVATE,)).fetchone()
    assert row["nickname"] == "昵称名"          # 先收尾再灌入
    assert db.conn.in_transaction is False


def test_sync_identity_after_replay_and_conflict(env):
    """[P2] replay / CursorConflict 之后 sync_identity 仍能正常跑。"""
    db = env.db
    rows = [norm(1), norm(2)]
    db.transform_batch(TALKER, rows)
    assert db.transform_batch(TALKER, rows)["inserted"] == 0    # 整批重放
    stats = db.sync_identity(env.identity)                      # 不抛
    assert stats["users_total"] == 5

    # 冲突路径（事务已回滚）后同样能跑
    db.conn.execute("UPDATE sessions SET msg_cursor=1 WHERE talker=?", (TALKER,))
    db.conn.commit()
    with pytest.raises(CursorConflict):
        db.transform_batch(TALKER, [norm(3)])
    assert db.conn.in_transaction is False
    assert db.sync_identity(env.identity)["users_total"] == 5


# ================================================================ 7. ref_msg_id
def test_ref_msg_id_ordered_and_ref_pending(env):
    """[P2] ref 查询 ORDER BY seq LIMIT 1；miss 打 extra.ref_pending=1。"""
    db = env.db
    rid1 = db.transform_row(TALKER, norm(1, msg_svr_id=2000))
    rid2 = db.transform_row(TALKER, norm(2, msg_svr_id=2000))   # 同 svrid 重复行
    assert rid1 < rid2
    rid_q = db.transform_row(TALKER, quote_norm(3, 2000))
    extra = json.loads(db.conn.execute(
        "SELECT extra_json FROM messages WHERE id=?", (rid_q,)).fetchone()[0])
    assert extra["ref_msg_id"] == rid1        # 固定取 seq 最小那条
    assert "ref_pending" not in extra

    rid_miss = db.transform_row(TALKER, quote_norm(4, 999999))
    extra = json.loads(db.conn.execute(
        "SELECT extra_json FROM messages WHERE id=?", (rid_miss,)).fetchone()[0])
    assert extra["ref_msg_id"] is None
    assert extra["ref_pending"] == 1


# ================================================================ 8. fetch_status
def test_fetch_status_monotonic_merge():
    """[P2] 状态单调升级：full_ok 不被 thumb_ok 覆盖，missing 可被 ok 升级。"""
    assert _merge_fetch_status("", FETCH_THUMB_OK) == FETCH_THUMB_OK
    assert _merge_fetch_status(FETCH_FULL_OK, FETCH_THUMB_OK) == FETCH_FULL_OK
    assert _merge_fetch_status(FETCH_FULL_OK, FETCH_THUMB_MISSING) == FETCH_FULL_OK
    assert _merge_fetch_status(FETCH_THUMB_OK, FETCH_THUMB_MISSING) == FETCH_THUMB_OK
    assert _merge_fetch_status(FETCH_THUMB_MISSING, FETCH_THUMB_OK) == FETCH_THUMB_OK
    assert _merge_fetch_status("", FETCH_THUMB_MISSING) == FETCH_THUMB_MISSING
    assert _merge_fetch_status(FETCH_THUMB_MISSING, FETCH_THUMB_MISSING) == \
        FETCH_THUMB_MISSING


def test_harvest_keeps_full_ok(env):
    """harvest 落缩略图时不把 full_ok 降级成 thumb_ok（fetch.py 已拉原图）。"""
    db = env.db
    md5 = "aa" * 16
    db.transform_row(TALKER, image_norm(1, md5))
    db.conn.execute("UPDATE messages SET fetch_status=? WHERE img_idx=1",
                    (FETCH_FULL_OK,))
    db.conn.commit()
    dev = str(env.tmp / "dev_image2")
    make_device_file(dev, md5)
    stats = db.harvest_thumbs(
        FakeAdb(dev, existing={f"th_{md5}"}), "acct", workspace=str(env.tmp))
    assert stats["ok"] == 1
    row = db.conn.execute("SELECT * FROM messages WHERE img_idx=1").fetchone()
    assert row["thumb_path"] != ""
    assert row["fetch_status"] == FETCH_FULL_OK      # 单调，不降级


# ================================================================ 9. 索引迁移
_OLD_MESSAGES_DDL = """CREATE TABLE IF NOT EXISTS messages (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  talker      TEXT NOT NULL,
  seq         INTEGER NOT NULL,
  wx_msg_id   INTEGER NOT NULL,
  msg_svr_id  INTEGER NOT NULL DEFAULT 0,
  ts          INTEGER NOT NULL,
  sender_wxid TEXT NOT NULL DEFAULT '',
  sender_group_nick TEXT NOT NULL DEFAULT '',
  sender_nickname  TEXT NOT NULL DEFAULT '',
  sender_remark    TEXT NOT NULL DEFAULT '',
  is_mine     INTEGER NOT NULL DEFAULT 0,
  kind        TEXT NOT NULL,
  text        TEXT NOT NULL DEFAULT '',
  extra_json  TEXT NOT NULL DEFAULT '{}',
  img_idx     INTEGER NOT NULL DEFAULT 0,
  thumb_path  TEXT NOT NULL DEFAULT '',
  full_path   TEXT NOT NULL DEFAULT '',
  fetch_status TEXT NOT NULL DEFAULT '',
  UNIQUE (talker, wx_msg_id),
  UNIQUE (talker, seq)
)"""


def _index_names(db):
    return {r["name"] for r in db.conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index'")}


def test_index_migration_new_db_idempotent(tmp_path):
    """[P3] 新库：无冗余索引、有部分索引；重复初始化幂等。"""
    path = str(tmp_path / "agent.db")
    db = AgentDB(path)
    names = _index_names(db)
    assert "idx_msg_talker_seq" not in names
    assert "idx_msg_thumb_pending" in names
    sql = db.conn.execute(
        "SELECT sql FROM sqlite_master WHERE name='idx_msg_thumb_pending'"
    ).fetchone()["sql"]
    assert "WHERE kind='image' AND thumb_path=''" in sql
    db._init_schema()
    db._init_schema()
    db.close()
    db2 = AgentDB(path)                       # 二次打开仍幂等
    names2 = _index_names(db2)
    assert "idx_msg_talker_seq" not in names2
    assert "idx_msg_thumb_pending" in names2
    # UNIQUE(talker,seq) 仍在（删的只是重复索引）
    cons = [r["name"] for r in db2.conn.execute(
        "PRAGMA index_list('messages')") if r["origin"] == "u"]
    assert len(cons) == 2
    with pytest.raises(sqlite3.IntegrityError):
        db2.conn.execute(
            "INSERT INTO messages(talker, seq, wx_msg_id, ts, kind)"
            " VALUES('t', 1, 1, 0, 'text')")
        db2.conn.execute(
            "INSERT INTO messages(talker, seq, wx_msg_id, ts, kind)"
            " VALUES('t', 1, 2, 0, 'text')")
    db2.close()


def test_index_migration_old_db(tmp_path):
    """[P3] 老库（带 idx_msg_talker_seq）打开即升级，数据不动、幂等。"""
    path = str(tmp_path / "old.db")
    conn = sqlite3.connect(path)
    conn.execute(_OLD_MESSAGES_DDL)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_msg_talker_seq"
                 " ON messages(talker, seq)")
    conn.execute("INSERT INTO messages(talker, seq, wx_msg_id, ts, kind)"
                 " VALUES('100@chatroom', 1, 42, 1700000000000, 'text')")
    conn.commit()
    conn.close()

    db = AgentDB(path)
    names = _index_names(db)
    assert "idx_msg_talker_seq" not in names          # 老索引已删
    assert "idx_msg_thumb_pending" in names           # 新部分索引已建
    assert count_messages(db) == 1                    # 数据不动
    assert db.conn.execute("SELECT wx_msg_id FROM messages").fetchone()[0] == 42
    db.close()
    db2 = AgentDB(path)                               # 再打开一次幂等
    names2 = _index_names(db2)
    assert "idx_msg_talker_seq" not in names2
    assert "idx_msg_thumb_pending" in names2
    assert count_messages(db2) == 1
    db2.close()


# ================================================================ 10. stats/缓存
def test_sync_identity_users_count_is_actual_upserts(env):
    """[P3] stats['users'] = 实际 upsert 行数（值没变的重放计 0）。"""
    # 空库首灌 → 全部是插入
    db = AgentDB(str(env.tmp / "fresh.db"))
    try:
        st1 = db.sync_identity(env.identity)
        assert st1["users"] == 5 and st1["users_total"] == 5
        assert st1["chatrooms"] == 1 and st1["members"] == 2
        # 值没变 → 不写、不计（旧实现无脑计数=5）
        st2 = db.sync_identity(env.identity)
        assert st2["users"] == 0 and st2["users_total"] == 5
        assert st2["chatrooms"] == 0
        # 只改了一个昵称 → 只算 1 行
        conn = sqlite3.connect(str(env.mirror))
        conn.execute("UPDATE rcontact SET nickname='新昵称名' WHERE username=?",
                     (PRIVATE,))
        conn.commit()
        conn.close()
        st3 = db.sync_identity(IdentityBook().load(str(env.mirror)))
        assert st3["users"] == 1 and st3["users_total"] == 5
        row = db.conn.execute("SELECT nickname FROM users WHERE wxid=?",
                              (PRIVATE,)).fetchone()
        assert row["nickname"] == "新昵称名"
    finally:
        db.close()


def test_owner_wxid_cache_invalidated_on_sync(env):
    """[P3] _owner_wxid 结果缓存 + sync_identity（identity 重载）后失效。"""
    db = env.db
    assert db._owner_wxid() == "wxid_self"
    # 缓存命中（不再查库）：直接改库也不影响本次缓存值
    db.conn.execute("UPDATE users SET utype=4 WHERE wxid='wxid_self'")
    db.conn.execute("UPDATE users SET utype=1 WHERE wxid=?", (PRIVATE,))
    db.conn.commit()
    assert db._owner_wxid() == "wxid_self"       # 仍是缓存值
    db.invalidate_owner_cache()
    assert db._owner_wxid() == PRIVATE           # 失效后重新解析

    # identity 重载（sync_identity）自动失效
    db.conn.execute("UPDATE users SET utype=4 WHERE wxid=?", (PRIVATE,))
    db.conn.execute("UPDATE users SET utype=1 WHERE wxid='wxid_self'")
    db.conn.commit()
    assert db._owner_wxid() == PRIVATE
    db.sync_identity(env.identity)               # 档案重载 → 缓存失效
    assert db._owner_wxid() == "wxid_self"


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
