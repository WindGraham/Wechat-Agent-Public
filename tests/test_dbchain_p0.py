# -*- coding: utf-8 -*-
"""test_dbchain_p0.py — dbchain P0 单测（mirror 纯函数 + identity 假库，不触真机）。

覆盖：
- identity：三层名字优先级（群昵称>备注>昵称>微信号>wxid）、陌生人/自己判定、
  群名解析、roomdata protobuf 构造与解析 round-trip
- mirror：WAL 校验和链验证（合法链/断裂链）、salt 过滤、page1 布局修补、
  用 cryptography 现场造 1024 页加密小库 + WAL 做 build/apply round-trip
- mirror 服务层：adb 交互 monkeypatch，验证 poll_once 增量游标与 salt 变化重同步
"""
import hashlib
import os
import sqlite3
import struct
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from src.interaction.dbchain import mirror, identity

PS = mirror.PAGE_SIZE          # 1024
RES = mirror.RESERVE           # 16
HDR = mirror.SQLITE_HDR
KEY_PASS = "testkey42"


# ================================================================ 造数工具
def _aes_enc(key, pt, iv):
    e = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return e.update(pt) + e.finalize()


SALT = b"\x01" * 16   # 固定 salt：密钥由它派生，密文页 1 前 16 字节存它


def encrypt_page(key, plain, pgno):
    """mirror.decrypt_page 的逆运算。返回 1024 字节密文页。

    page1 前 16 字节是 salt（真实格式中密钥由 salt 派生，这里用固定 SALT
    保证 build_mirror 从密文页 1 能派生出同一密钥）。
    """
    iv = os.urandom(RES)
    if pgno == 1:
        ct = _aes_enc(key, plain[16:PS - RES], iv)
        return SALT + ct + iv
    return _aes_enc(key, plain[:PS - RES], iv) + iv


def encrypt_db(plain_path, enc_path, key):
    data = open(plain_path, "rb").read()
    assert len(data) % PS == 0
    with open(enc_path, "wb") as f:
        for i in range(len(data) // PS):
            f.write(encrypt_page(key, data[i * PS:(i + 1) * PS], i + 1))


def wal_cksum(data, s1, s2, le=True):
    return mirror.wal_checksum(data, s1, s2, le)


def make_wal(pages, salt=(0x1111, 0x2222), commit_last=True, corrupt_frame=None,
             frame_salt=None, ckpt=0):
    """构造合法 WAL 字节。pages=[(pgno, 密文页), ...]。

    corrupt_frame: 若给定下标，该帧校验和写坏（模拟撕裂）。
    frame_salt: 若给定，帧头 salt 用此值（模拟 salt 过滤）。
    ckpt: WAL 头里的 checkpoint 序号（每次 checkpoint 重置 WAL 时递增，
          R2 P1-1 的缺口判据）。
    """
    s1h, s2h = salt
    magic = 0x377F0682  # 偶数 → 小端校验和（与 wal_cksum 默认一致）
    hdr = struct.pack(">IIIIIIII", magic, 3007000, PS, ckpt, s1h, s2h, 0, 0)
    c1h, c2h = wal_cksum(hdr[:24], 0, 0)
    hdr = struct.pack(">IIIIIIII", magic, 3007000, PS, ckpt, s1h, s2h, c1h, c2h)
    out = bytearray(hdr)
    s1, s2 = c1h, c2h
    fs1, fs2 = frame_salt or salt
    for i, (pgno, page) in enumerate(pages):
        dbsize = len(pages) if (commit_last and i == len(pages) - 1) else 0
        fh = struct.pack(">IIIIII", pgno, dbsize, fs1, fs2, 0, 0)
        ns1, ns2 = wal_cksum(fh[:8], s1, s2)
        ns1, ns2 = wal_cksum(page, ns1, ns2)
        fc1, fc2 = ns1, ns2
        if corrupt_frame == i:
            fc1 ^= 0xDEAD
        fh = struct.pack(">IIIIII", pgno, dbsize, fs1, fs2, fc1, fc2)
        out += fh + page
        s1, s2 = ns1, ns2
    return bytes(out)


def make_plain_db(path, n_msgs=3):
    """造最小明文库（page_size=1024，只含 message 表），返回 msg_ids。

    只建 message 一张表：schema 必须完全落在 page1 前 1008 字节内
    （真实微信库页尾 16 字节是保留区，解密时补零；本测试库 reserve=0，
    但表足够小，页尾 16 字节本就空闲）。
    """
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA page_size=1024")
    conn.execute("PRAGMA journal_mode=DELETE")   # 保证主库是完整镜像（无 WAL）
    conn.execute("CREATE TABLE message(msgId INTEGER PRIMARY KEY,msgSvrId INTEGER,"
                 "type INTEGER,isSend INTEGER,createTime INTEGER,talker TEXT,"
                 "content TEXT,imgPath TEXT)")
    base = {"msgSvrId": 100, "type": 1, "isSend": 0, "createTime": 1700000000000,
            "talker": "wxid_a", "content": "hi", "imgPath": ""}
    ids = []
    for i in range(1, n_msgs + 1):
        conn.execute("INSERT INTO message VALUES (?,?,?,?,?,?,?,?)",
                     (i, base["msgSvrId"] + i, base["type"], base["isSend"],
                      base["createTime"] + i, base["talker"],
                      base["content"] + str(i), base["imgPath"]))
        ids.append(i)
    conn.commit()
    conn.close()
    # 模拟真实微信库页尾 16 字节保留区：改 header 保留字节=16 再 VACUUM 重排，
    # 使 SQLite 不再把数据放在每页最后 16 字节（与 decrypt_page 补零兼容）。
    with open(path, "r+b") as f:
        f.seek(20)
        f.write(b"\x10")
    conn = sqlite3.connect(path)
    conn.execute("VACUUM")
    conn.close()
    return ids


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
    return out


# ================================================================ identity 测试
class IdentityTest(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.mkdtemp(prefix="dbchain_id_")
        self.db = os.path.join(self._dir, "mirror.db")
        conn = sqlite3.connect(self.db)
        conn.execute("CREATE TABLE rcontact (username TEXT PRIMARY KEY, conRemark TEXT,"
                     " nickname TEXT, alias TEXT, type INTEGER)")
        conn.execute("CREATE TABLE chatroom (chatroomname TEXT PRIMARY KEY,"
                     " roomdata BLOB, displayname TEXT)")
        rows = [
            # (wxid, 备注, 昵称, 微信号, type)
            ("wxid_self",   "",       "我自己",   "alias_self", 1),
            ("wxid_friend", "备注名",  "昵称名",   "alias_f",    4),
            ("wxid_nonick", "备注X",   "",        "",           4),
            ("wxid_alias",  "",        "",        "only_alias", 3),
            ("wxid_stranger", "",      "陌生人甲", "",           3),
            ("wxid_mp",     "",        "公众号乙", "",           0),
            ("wxid_sys",    "",        "系统",     "",           33),
            # 群在 rcontact 里也有行：nickname 才是真群名（2026-09-08 真机复核：
            # chatroom.displayname 是成员截断预览，曾误当群名）
            ("300@chatroom", "",       "真群名",   "",           4),
        ]
        conn.executemany("INSERT INTO rcontact VALUES (?,?,?,?,?)", rows)
        rd = build_roomdata([
            ("wxid_friend", "群昵称F"),
            ("wxid_stranger", "群昵称S"),
        ])
        conn.execute("INSERT INTO chatroom VALUES (?,?,?)",
                     ("100@chatroom", rd, "猫猫群"))
        conn.execute("INSERT INTO chatroom VALUES (?,?,?)",
                     ("200@chatroom", b"", "空群"))
        conn.execute("INSERT INTO chatroom VALUES (?,?,?)",
                     ("300@chatroom", b"", "付林轩、Jiany、z、Alaina..."))
        conn.commit()
        conn.close()
        self.book = identity.IdentityBook().load(self.db)

    def tearDown(self):
        import shutil
        shutil.rmtree(self._dir, ignore_errors=True)

    def test_priority_group_nick_first(self):
        # 有群昵称且给了 chatroom → 群昵称赢过备注
        self.assertEqual(self.book.display_name("wxid_friend", "100@chatroom"), "群昵称F")
        # 不给 chatroom → 备注优先
        self.assertEqual(self.book.display_name("wxid_friend"), "备注名")

    def test_priority_remark_over_nickname(self):
        self.assertEqual(self.book.display_name("wxid_nonick"), "备注X")

    def test_priority_alias_then_wxid(self):
        self.assertEqual(self.book.display_name("wxid_alias"), "only_alias")
        self.assertEqual(self.book.display_name("wxid_unknown"), "wxid_unknown")

    def test_stranger_and_self(self):
        self.assertTrue(self.book.is_self("wxid_self"))           # type=1 库主
        self.assertTrue(self.book.is_self("wxid_selfplaceholder"))  # 硬编码自己人
        self.assertTrue(self.book.is_self("wxid_ownerplaceholder"))  # 硬编码自己人
        self.assertFalse(self.book.is_self("wxid_stranger"))
        self.assertEqual(self.book.user_type("wxid_stranger"), 3)
        self.assertEqual(self.book.user_type("wxid_friend"), 4)
        self.assertEqual(self.book.user_type("wxid_mp"), 0)
        self.assertEqual(self.book.user_type("wxid_sys"), 33)
        self.assertEqual(self.book.user_type("wxid_unknown"), -1)

    def test_chatroom(self):
        members = self.book.chatroom_members("100@chatroom")
        self.assertEqual(members["wxid_friend"], "群昵称F")
        self.assertEqual(members["wxid_stranger"], "群昵称S")
        self.assertEqual(self.book.chatroom_name("100@chatroom"), "猫猫群")
        self.assertEqual(self.book.chatroom_name("200@chatroom"), "空群")
        self.assertEqual(self.book.all_chatrooms(),
                         ["100@chatroom", "200@chatroom", "300@chatroom"])
        # 空群无成员
        self.assertEqual(self.book.chatroom_members("200@chatroom"), {})

    def test_chatroom_name_prefers_rcontact_over_displayname(self):
        # rcontact.nickname 是真群名；chatroom.displayname 是成员预览，不可用
        self.assertEqual(self.book.chatroom_name("300@chatroom"), "真群名")
        # rcontact 无行时回退 displayname（老库兼容）
        self.assertEqual(self.book.chatroom_name("100@chatroom"), "猫猫群")

    def test_parse_roomdata_roundtrip(self):
        rd = build_roomdata([("wxid_a", "甲"), ("wxid_b", "")])
        d = identity.parse_roomdata(rd)
        self.assertEqual(d, {"wxid_a": "甲", "wxid_b": ""})
        # 空字节不炸
        self.assertEqual(identity.parse_roomdata(b""), {})

    def test_split_sender(self):
        s, body = identity.split_sender("wxid_x:\n正文", "1@chatroom")
        self.assertEqual((s, body), ("wxid_x", "正文"))
        # 私聊不拆
        s, body = identity.split_sender("直接正文", "wxid_x")
        self.assertEqual((s, body), ("wxid_x", "直接正文"))


# ================================================================ mirror 纯函数测试
class MirrorCryptoTest(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.mkdtemp(prefix="dbchain_mir_")
        self.plain = os.path.join(self._dir, "plain.db")
        self.enc = os.path.join(self._dir, "EnMicroMsg.db")
        self.mirror_path = os.path.join(self._dir, "mirror.db")
        self.ids = make_plain_db(self.plain)
        self.key = mirror.derive_key(KEY_PASS, SALT)

    def tearDown(self):
        import shutil
        shutil.rmtree(self._dir, ignore_errors=True)

    def _encrypt_current_plain(self):
        encrypt_db(self.plain, self.enc, self.key)

    def test_page1_layout_patch(self):
        page = b"\xAA" * 16 + b"X" * (PS - 16)
        patched = mirror.patch_page1_layout(page)
        self.assertEqual(patched[:16], HDR)
        self.assertEqual(patched[16:], page[16:])

    def test_decrypt_page1_roundtrip(self):
        plain_data = open(self.plain, "rb").read()
        p1 = plain_data[:PS]
        ct = encrypt_page(self.key, p1, 1)
        # 密文页前 16 字节是 salt（不再是文件头）
        self.assertNotEqual(ct[:16], HDR)
        dec = mirror.decrypt_page(self.key, ct, 1)
        # 解密后前 16 字节必须是 SQLite 文件头（布局修补），数据区一致
        self.assertEqual(dec[:16], HDR)
        self.assertEqual(dec[16:PS - RES], p1[16:PS - RES])
        # 页尾 16 字节补零
        self.assertEqual(dec[PS - RES:], b"\x00" * RES)

    def test_build_mirror_roundtrip(self):
        self._encrypt_current_plain()
        k, n = mirror.build_mirror(self.enc, self.mirror_path, KEY_PASS)
        self.assertEqual(k, self.key)
        self.assertGreaterEqual(n, 1)
        out = open(self.mirror_path, "rb").read()
        src = open(self.plain, "rb").read()
        self.assertEqual(len(out), len(src))
        # 除页尾保留区外内容一致
        for i in range(n):
            a, b = out[i * PS:(i + 1) * PS], src[i * PS:(i + 1) * PS]
            self.assertEqual(a[:PS - RES], b[:PS - RES])
        # 镜像可读
        conn = sqlite3.connect(self.mirror_path)
        cnt = conn.execute("SELECT count(*) FROM message").fetchone()[0]
        conn.close()
        self.assertEqual(cnt, len(self.ids))

    def test_wal_checksum_chain_valid(self):
        self._encrypt_current_plain()
        plain_data = open(self.plain, "rb").read()
        pages = [(i + 1, encrypt_page(self.key, plain_data[i * PS:(i + 1) * PS], i + 1))
                 for i in range(len(plain_data) // PS)]
        wal = make_wal(pages)
        open(self.enc + "-wal", "wb").write(wal)
        frames, last, salt, stat = mirror.parse_wal(self.enc + "-wal")
        self.assertEqual(stat[0], len(pages))
        self.assertEqual(stat[1], len(pages))
        self.assertEqual(last, len(pages) - 1)   # 末帧是提交帧
        self.assertIsNotNone(salt)
        # 应用后镜像 == 明文原库
        mirror.build_mirror(self.enc, self.mirror_path, KEY_PASS)
        mirror.apply_frames(self.mirror_path, frames, last, self.key)
        out = open(self.mirror_path, "rb").read()
        for i in range(len(plain_data) // PS):
            self.assertEqual(out[i * PS:(i + 1) * PS][:PS - RES],
                             plain_data[i * PS:(i + 1) * PS][:PS - RES])

    def test_wal_checksum_chain_broken(self):
        self._encrypt_current_plain()
        plain_data = open(self.plain, "rb").read()
        pages = [(i + 1, encrypt_page(self.key, plain_data[i * PS:(i + 1) * PS], i + 1))
                 for i in range(len(plain_data) // PS)]
        wal = make_wal(pages, corrupt_frame=1)
        open(self.enc + "-wal", "wb").write(wal)
        frames, last, salt, stat = mirror.parse_wal(self.enc + "-wal")
        self.assertEqual(stat[1], 1)      # 只保留断裂前的帧
        self.assertEqual(last, -1)        # 无提交帧（第 0 帧 dbsize=0）

    def test_wal_salt_filter(self):
        self._encrypt_current_plain()
        plain_data = open(self.plain, "rb").read()
        pages = [(i + 1, encrypt_page(self.key, plain_data[i * PS:(i + 1) * PS], i + 1))
                 for i in range(len(plain_data) // PS)]
        # 帧 salt 与头 salt 不一致 → 帧全部过滤
        wal = make_wal(pages, salt=(0x1111, 0x2222), frame_salt=(0x9999, 0x8888))
        open(self.enc + "-wal", "wb").write(wal)
        frames, last, salt, stat = mirror.parse_wal(self.enc + "-wal")
        self.assertEqual(stat[1], 0)
        self.assertEqual(frames, [])

    def test_wal_bad_header(self):
        open(self.enc + "-wal", "wb").write(b"\x00" * 40)
        frames, last, salt, stat = mirror.parse_wal(self.enc + "-wal")
        self.assertEqual(frames, [])
        self.assertIsNone(salt)


# ================================================================ mirror 服务层测试（mock adb）
class FakeAdb:
    """模拟 AdbDevice：shell/pull 全部本地文件操作，不触真机。

    支持 mirror 真正用到的设备侧命令：
    - `find_db` 的候选枚举（`for d in .../MicroMsg/*/` + stat）
    - `stat -c '%s %Y' <path>`（WAL 指纹）
    - `stat -c %s <path>`（pull 后校验）
    pull 失败（远端不存在）抛 RuntimeError —— 与真实 AdbDevice 一致。
    """

    def __init__(self, device_dir, work_dir, acct_dir="YOUR_ACCOUNT_MD5_DIR",
                 fail_pull=False):
        self.device_dir = device_dir
        self.work_dir = work_dir
        self.acct_dir = acct_dir
        self.fail_pull = fail_pull
        self.shell_calls = []
        self.pull_calls = []

    # ---------------------------------------------------------------- 路径映射
    def _local(self, remote):
        """设备路径 → 本地假设备文件路径。"""
        base = remote.split("/")[-1]
        if base.startswith("dsh_dbchain"):     # 中转文件：<staging>.wal
            base = "EnMicroMsg.db-wal"
        return os.path.join(self.device_dir, base)

    def find_db(self, acct_dir):
        return os.path.join(self.device_dir, "EnMicroMsg.db")

    def shell(self, cmd):
        self.shell_calls.append(cmd)
        if "MicroMsg/*/" in cmd:
            # 模拟 find_db 的枚举：只列本账号目录下的库
            p = os.path.join(self.device_dir, "EnMicroMsg.db")
            if os.path.exists(p):
                return f"{os.path.getsize(p)} {p}\n"
            return ""
        if "stat -c %s\\ %Y\\ %y" in cmd:
            path = cmd.split('"')[1]
            local = self._local(path)
            if os.path.exists(local):
                st = os.stat(local)
                return (f"{st.st_size} {int(st.st_mtime)} "
                        f"{int(st.st_mtime_ns % 1_000_000_000):09d}\n")
            return ""
        if "stat -c %s" in cmd:
            path = cmd.split("stat -c %s", 1)[1].strip()
            path = path.strip('"\'').split('"')[0].split(" 2>/dev/null")[0]
            local = self._local(path)
            if os.path.exists(local):
                return f"{os.path.getsize(local)}\n"
            return ""
        return ""

    def stat_size(self, path):
        out = self.shell(f"stat -c %s \"{path}\" 2>/dev/null").strip()
        try:
            return int(out.splitlines()[0])
        except (ValueError, IndexError):
            return None

    def pull(self, remote, local):
        self.pull_calls.append((remote, local))
        if self.fail_pull:
            raise RuntimeError(f"adb pull 失败 rc=1: {remote}")
        name = remote.split("/")[-1]
        if name == ".":
            for f in os.listdir(self.device_dir):
                src = os.path.join(self.device_dir, f)
                if os.path.isfile(src):
                    import shutil as _s
                    _s.copyfile(src, os.path.join(self.work_dir, f))
        else:
            src = self._local(remote)
            if not os.path.exists(src):
                raise RuntimeError(f"adb pull 失败 rc=1: {remote}（远端不存在）")
            import shutil as _s
            _s.copyfile(src, local)
        return True



class MirrorServiceTest(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.mkdtemp(prefix="dbchain_svc_")
        self.dev = os.path.join(self._dir, "dev")
        self.work = os.path.join(self._dir, "work")
        os.makedirs(self.dev)
        os.makedirs(self.work)
        # 设备侧明文库 → 加密
        self.plain_src = os.path.join(self._dir, "plain_src.db")
        self.msg_ids = make_plain_db(self.plain_src)
        self.key = mirror.derive_key(KEY_PASS, SALT)
        encrypt_db(self.plain_src, os.path.join(self.dev, "EnMicroMsg.db"), self.key)
        # 初始无 WAL
        self.adb = FakeAdb(self.dev, self.work)
        self.m = mirror.WxMirror(adb_path="/nonexistent/adb", work_dir=self.work,
                                 key=KEY_PASS, adb=self.adb)

    def tearDown(self):
        import shutil
        shutil.rmtree(self._dir, ignore_errors=True)

    WAL_SALT = (0x1111, 0x2222)

    def _write_device_wal(self):
        """把当前 plain_src 全页写成设备侧 WAL（模拟微信持续写 WAL）。"""
        plain_data = open(self.plain_src, "rb").read()
        pages = [(i + 1, encrypt_page(self.key, plain_data[i * PS:(i + 1) * PS], i + 1))
                 for i in range(len(plain_data) // PS)]
        wal = make_wal(pages, salt=self.WAL_SALT)
        open(os.path.join(self.dev, "EnMicroMsg.db-wal"), "wb").write(wal)

    def _append_device_msg(self, msg_id):
        """往设备侧明文库追加一条消息：整库重加密 + 重写 WAL（帧内容更新）。"""
        conn = sqlite3.connect(self.plain_src)
        conn.execute("INSERT INTO message VALUES (?,?,?,?,?,?,?,?)",
                     (msg_id, 1000 + msg_id, 1, 0, 1700000000000 + msg_id,
                      "wxid_a", "new" + str(msg_id), ""))
        conn.commit()
        conn.close()
        encrypt_db(self.plain_src, os.path.join(self.dev, "EnMicroMsg.db"), self.key)
        self._write_device_wal()

    def test_initial_sync_and_poll_incremental(self):
        self._write_device_wal()      # 初始即有 WAL（salt 固定）
        self.m.initial_sync()
        self.assertEqual(self.m.last_msg_id, max(self.msg_ids))
        # 无新消息：R2 P2 起查询为 `msgId >= 水位`，只返回水位行（幂等重放）
        self.assertEqual([d["msgId"] for d in self.m.poll_once()],
                         [max(self.msg_ids)])
        # 设备侧来 2 条新消息（WAL 帧内容更新，salt 不变）
        self._append_device_msg(4)
        self._append_device_msg(5)
        msgs = self.m.poll_once()
        self.assertEqual([d["msgId"] for d in msgs], [3, 4, 5])
        self.assertEqual(msgs[0]["talker"], "wxid_a")
        self.assertIn("content", msgs[0])
        self.assertIn("imgPath", msgs[0])
        self.assertEqual(self.m.last_msg_id, 5)
        # R5 新语义：poll_once 只推读取游标，不落盘（投递确认后才提交）
        import json
        st = json.load(open(os.path.join(self.work, "state.json")))
        self.assertEqual(st["lastMsgId"], max(self.msg_ids))
        self.assertEqual(self.m.committed_msg_id, max(self.msg_ids))
        self.assertEqual(self.m.pending_msg_id_range, (max(self.msg_ids), 5))
        # 投递确认 → 才落盘
        self.assertTrue(self.m.commit_cursor(5))
        st = json.load(open(os.path.join(self.work, "state.json")))
        self.assertEqual(st["lastMsgId"], 5)
        # 再来一轮无新增：R2 P2 起用 `msgId >= 水位` 查询，水位行会被重返回
        # （下游幂等去重），因此这里只有水位行 5 自己。
        rows2 = self.m.poll_once()
        self.assertEqual([r["msgId"] for r in rows2], [5])

    def test_salt_change_triggers_resync(self):
        self.m.initial_sync()
        salt_before = self.m._salt
        # 构造一个 salt 不同的 WAL → poll 检测到 salt 变化 → 自动重同步
        self._write_device_wal()
        self.m.initial_sync()
        plain_data = open(self.plain_src, "rb").read()
        pages = [(1, encrypt_page(self.key, plain_data[:PS], 1))]
        wal = make_wal(pages, salt=(0xAAAA, 0xBBBB))
        open(os.path.join(self.dev, "EnMicroMsg.db-wal"), "wb").write(wal)
        # 双读一致性：FakeAdb pull 是即时的，两次 md5 相同，直接通过
        msgs = self.m.poll_once()
        # R2 P1-1：干净 WAL 重置**不再触发全量重同步**——只更新 salt 基线，
        # 游标不动（原来会被抬到新库 max，把积压全跳过）。
        self.assertEqual(self.m.last_msg_id, max(self.msg_ids))
        self.assertEqual(self.m._salt, (0xAAAA, 0xBBBB))
        self.assertEqual([r["msgId"] for r in msgs], [max(self.msg_ids)])

    def test_run_loop_callback_and_recovery(self):
        self.m.poll_interval = 0.05
        got = []
        stop = mock.Mock()
        stop.is_set.side_effect = [False, False, True]   # 跑 2 轮后停
        self.m.initial_sync = mock.Mock(wraps=self.m.initial_sync)
        self.m.poll_once = mock.Mock(side_effect=[
            [{"msgId": 9, "msgSvrId": 1, "type": 1, "isSend": 0,
              "createTime": 1, "talker": "t", "content": "c", "imgPath": ""}],
            RuntimeError("镜像损坏"),   # 第二轮抛异常 → 应自恢复
        ])
        # R5：异常恢复只重建镜像本体，不再调 initial_sync（避免重同步掩盖丢消息）
        self.m._rebuild_mirror = mock.Mock(wraps=self.m._rebuild_mirror)
        self.m.run(lambda ms: got.extend(ms), stop)
        self.assertEqual(len(got), 1)
        self.assertEqual(self.m.initial_sync.call_count, 1)   # 只启动时一次
        self.assertGreaterEqual(self.m._rebuild_mirror.call_count, 1)

    def test_close_saves_state(self):
        self.m.initial_sync()
        self.m.last_msg_id = 42
        self.m.close()
        import json
        st = json.load(open(os.path.join(self.work, "state.json")))
        self.assertEqual(st["lastMsgId"], 42)


if __name__ == "__main__":
    unittest.main()
