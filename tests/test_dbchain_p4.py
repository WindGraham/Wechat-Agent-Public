# -*- coding: utf-8 -*-
"""test_dbchain_p4.py — dbchain P4 单测（ImageFetcher 原图获取器，不触真机）。

覆盖：
- resolve：tmp 镜像库造 type=3 消息（imgPath/content XML）→ 字段解析正确；
  非图片 → None
- check_local：设备有/无文件两路
- pull_full：假 JPEG 字节（md5 匹配/不匹配两路）→ 落盘结构 + manifest 字段
  + fetched=1 写回（tmp chatlog 造 dbchain_msgs 表）
- wait_for_download：fake adb 第 N 次轮询才"出现"文件 → 命中；超时 → None
- fetch 编排：local 短路 / tapped 路径（tap_fn 被调用且等到文件）/ 无 tap_fn 报错

不碰真机、不碰真 chatlog.db（全部 tmp 目录 + FakeAdb dict 模拟设备文件）。
"""
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.interaction.dbchain.fetch import FetchResult, ImageFetcher

# ---------------------------------------------------------------- 常量
THUMB_MD5 = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
FULL_MD5 = "abcdef1234567890abcdef1234567890"
AESKEY = "aeskey123"
IMG_SIZE = 4096
TALKER = "100@chatroom"
ACCT = "YOUR_ACCOUNT_MD5_DIR"
DEVICE_DIR = (f"/data/data/com.tencent.mm/MicroMsg/{ACCT}/image2/"
              f"{THUMB_MD5[0:2]}/{THUMB_MD5[2:4]}")
FULL_NAME = f"{THUMB_MD5}.jpg"
FULL_DEV_PATH = f"{DEVICE_DIR}/{FULL_NAME}"

IMG_XML = (
    f'<msg><img md5="{FULL_MD5}" aeskey="{AESKEY}"'
    f' length="{IMG_SIZE}"/></msg>'
)
IMG_PATH = f"THUMBNAIL_DIRPATH://th_{THUMB_MD5}"


# ---------------------------------------------------------------- 造数工具
def make_mirror(path):
    """造最小镜像库（只含 message 表），返回连接。"""
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE message(msgId INTEGER PRIMARY KEY,"
                 " msgSvrId INTEGER, type INTEGER, isSend INTEGER,"
                 " createTime INTEGER, talker TEXT, content TEXT,"
                 " imgPath TEXT)")
    return conn


def insert_image(conn, msg_id=101):
    conn.execute("INSERT INTO message VALUES (?,?,?,?,?,?,?,?)",
                 (msg_id, 9000 + msg_id, 3, 0, 1700000000000 + msg_id,
                  TALKER, IMG_XML, IMG_PATH))
    conn.commit()


def insert_text(conn, msg_id=102):
    conn.execute("INSERT INTO message VALUES (?,?,?,?,?,?,?,?)",
                 (msg_id, 9000 + msg_id, 1, 0, 1700000000000 + msg_id,
                  TALKER, "wxid_x:\n你好", ""))
    conn.commit()


def make_chatlog(path):
    """造最小 chatlog 库（只含 dbchain_msgs 表），返回连接。"""
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE dbchain_msgs ("
                 " id INTEGER PRIMARY KEY,"
                 " chatlog_id INTEGER,"
                 " wx_msg_id INTEGER,"
                 " msg_svr_id INTEGER,"
                 " talker TEXT,"
                 " sender_wxid TEXT,"
                 " kind TEXT,"
                 " extra_json TEXT,"
                 " fetched INTEGER DEFAULT 0,"
                 " UNIQUE(talker, wx_msg_id))")
    conn.execute("INSERT INTO dbchain_msgs (id, wx_msg_id, talker, kind,"
                 " fetched) VALUES (1, 101, ?, 'image', 0)", (TALKER,))
    conn.commit()
    return conn


# ---------------------------------------------------------------- FakeAdb
class FakeAdb:
    """模拟 mirror.AdbDevice：设备文件用 dict 模拟，不触真机。

    files: {设备绝对路径: bytes}。shell 支持本 fetcher 用到的只读命令：
    - stat -c %s '<path>'   → 文件大小或空输出
    - ls -l '<dir>'         → 目录长列表（每轮可被测试改写）
    - cp/chmod/rm/mkdir     → 记录调用（pull 用 files 直接模拟）
    """

    def __init__(self, files=None):
        self.files = dict(files or {})
        self.shell_calls = []
        self.pull_calls = []

    def shell(self, cmd):
        self.shell_calls.append(cmd)
        if cmd.startswith("stat -c %s "):
            path = cmd[len("stat -c %s "):].split(" 2>/dev/null")[0]
            path = path.strip("'")
            data = self.files.get(path)
            return f"{len(data)}\n" if data is not None else ""
        if cmd.startswith("ls -l "):
            d = cmd[len("ls -l "):].split(" 2>/dev/null")[0].strip("'")
            out = []
            for p, data in self.files.items():
                if os.path.dirname(p) == d:
                    out.append(f"-rw------- 1 root root {len(data):>8} "
                               f"Jan  1 00:00 {os.path.basename(p)}")
            return "\n".join(out) + ("\n" if out else "")
        return ""

    def pull(self, remote, local):
        self.pull_calls.append((remote, local))
        # remote 形如 /data/local/tmp/dsh_dbchain_fetch/<name>
        name = remote.split("/")[-1]
        for p, data in self.files.items():
            if os.path.basename(p) == name:
                with open(local, "wb") as f:
                    f.write(data)
                return


# ---------------------------------------------------------------- 基类
class FetcherTestBase(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.mkdtemp(prefix="dbchain_p4_")
        self.mirror_db = os.path.join(self._dir, "mirror.db")
        self.chatlog_db = os.path.join(self._dir, "chatlog.db")
        self.media_root = os.path.join(self._dir, "media")
        os.makedirs(self.media_root)
        self.mconn = make_mirror(self.mirror_db)
        self.cconn = make_chatlog(self.chatlog_db)
        self.adb = FakeAdb()
        self.fetcher = ImageFetcher(
            adb=self.adb, acct_dir=ACCT,
            mirror_path_provider=lambda: self.mirror_db,
            media_root=self.media_root, chatlog_conn=self.cconn)

    def tearDown(self):
        self.mconn.close()
        self.cconn.close()
        import shutil
        shutil.rmtree(self._dir, ignore_errors=True)


# ---------------------------------------------------------------- resolve
class ResolveTest(FetcherTestBase):
    def test_image_fields(self):
        insert_image(self.mconn)
        info = self.fetcher.resolve(101)
        self.assertIsNotNone(info)
        self.assertEqual(info["msg_id"], 101)
        self.assertEqual(info["msg_svr_id"], 9101)
        self.assertEqual(info["talker"], TALKER)
        self.assertEqual(info["thumb_md5"], THUMB_MD5)
        self.assertEqual(info["full_md5"], FULL_MD5)
        self.assertEqual(info["aeskey"], AESKEY)
        self.assertEqual(info["size"], IMG_SIZE)
        self.assertEqual(info["create_time"], 1700000000101)

    def test_non_image_returns_none(self):
        insert_text(self.mconn)
        self.assertIsNone(self.fetcher.resolve(102))

    def test_unknown_msg_returns_none(self):
        self.assertIsNone(self.fetcher.resolve(999))

    def test_image_without_imgpath_returns_none(self):
        # type=3 但 imgPath 无 th_ → thumb_md5 为空 → None
        self.mconn.execute("INSERT INTO message VALUES (?,?,?,?,?,?,?,?)",
                           (103, 9103, 3, 0, 1700000000103, TALKER,
                            IMG_XML, ""))
        self.mconn.commit()
        self.assertIsNone(self.fetcher.resolve(103))


# ---------------------------------------------------------------- check_local
class CheckLocalTest(FetcherTestBase):
    def test_exists(self):
        insert_image(self.mconn)
        self.adb.files[FULL_DEV_PATH] = b"\xff\xd8\xff fake jpeg"
        self.assertEqual(self.fetcher.check_local(101), FULL_DEV_PATH)

    def test_missing(self):
        insert_image(self.mconn)
        self.assertIsNone(self.fetcher.check_local(101))

    def test_zero_size(self):
        insert_image(self.mconn)
        self.adb.files[FULL_DEV_PATH] = b""
        self.assertIsNone(self.fetcher.check_local(101))

    def test_non_image(self):
        insert_text(self.mconn)
        self.assertIsNone(self.fetcher.check_local(102))


# ---------------------------------------------------------------- pull_full
class PullFullTest(FetcherTestBase):
    JPEG = b"\xff\xd8\xff\xe0" + b"fake-jpeg-body" * 8 + b"\xff\xd9"

    def _run(self, data, xml_md5=None):
        insert_image(self.mconn)
        # 默认把 XML 里的 md5 改成数据的实际 md5（匹配路）；
        # 显式传 xml_md5 则走不匹配路。
        if xml_md5 is None:
            xml_md5 = hashlib.md5(data).hexdigest()
        if xml_md5 != FULL_MD5:
            self.mconn.execute(
                "UPDATE message SET content=? WHERE msgId=101",
                (IMG_XML.replace(FULL_MD5, xml_md5),))
            self.mconn.commit()
        self.adb.files[FULL_DEV_PATH] = data
        return self.fetcher.pull_full(101, FULL_DEV_PATH)

    def test_md5_match(self):
        data = self.JPEG
        r = self._run(data)
        self.assertTrue(r.ok)
        self.assertEqual(r.error, "")
        self.assertTrue(r.md5_verified)
        self.assertEqual(r.source, "")          # source 由 fetch 编排填
        # 落盘结构：media/image/<msgId>_<ts>/<thumb_md5>.jpg + manifest.json
        out_dir = r.path
        self.assertTrue(os.path.isdir(out_dir))
        self.assertEqual(os.path.dirname(out_dir),
                         os.path.join(self.media_root, "image"))
        jpg = os.path.join(out_dir, FULL_NAME)
        self.assertEqual(open(jpg, "rb").read(), data)
        m = json.load(open(os.path.join(out_dir, "manifest.json")))
        self.assertEqual(m["msg_id"], "101")
        self.assertEqual(m["type"], "image")
        self.assertEqual(m["talker"], TALKER)
        self.assertEqual(m["thumb_md5"], THUMB_MD5)
        actual = hashlib.md5(data).hexdigest()
        self.assertEqual(m["md5"], actual)       # XML md5 已改写为实际值
        self.assertEqual(m["md5_actual"], actual)
        self.assertTrue(m["md5_verified"])
        self.assertEqual(m["aeskey"], AESKEY)
        self.assertEqual(m["size"], IMG_SIZE)
        self.assertEqual(m["device_path"], FULL_DEV_PATH)
        self.assertIn(jpg, m["files"])
        self.assertTrue(m["success"])
        # chatlog 回写 fetched=1
        row = self.cconn.execute(
            "SELECT fetched FROM dbchain_msgs WHERE wx_msg_id=101").fetchone()
        self.assertEqual(row[0], 1)

    def test_md5_mismatch_still_saved(self):
        """md5 不匹配：文件仍落盘，但 ok=False 且不回写 fetched=1（R4 P2）。

        R4 审查：旧实现 ok=True + fetched=1 把坏文件当已完成，上层没有
        重试路径（半截文件/转码失败都算成功）。现在标失败以便重试，
        文件保留供排查，manifest 记 md5_verified=False + 实际 md5。
        """
        data = self.JPEG
        actual = hashlib.md5(data).hexdigest()
        # XML 里写另一个 md5 → 校验失败；manifest 记实际值
        r = self._run(data, xml_md5="0" * 32)
        self.assertFalse(r.ok)                   # R4 P2：校验失败不算成功
        self.assertFalse(r.md5_verified)
        self.assertIn("md5 不匹配", r.error)
        self.assertIn("重试", r.error)
        out_dir = r.path
        jpg = os.path.join(out_dir, FULL_NAME)
        self.assertTrue(os.path.exists(jpg))     # 文件保留供排查
        m = json.load(open(os.path.join(out_dir, "manifest.json")))
        self.assertFalse(m["md5_verified"])
        self.assertFalse(m["success"])           # manifest.success 同步为 False
        self.assertEqual(m["md5_actual"], actual)
        self.assertIn("md5 不匹配", m["error"])
        # fetched 不写回（留着重试），行仍在但 fetched=0
        row = self.cconn.execute(
            "SELECT fetched FROM dbchain_msgs WHERE wx_msg_id=101").fetchone()
        self.assertEqual(row[0], 0)

    def test_pull_failure(self):
        insert_image(self.mconn)
        # 设备无文件 → pull 不到 → ok=False
        r = self.fetcher.pull_full(101, FULL_DEV_PATH)
        self.assertFalse(r.ok)
        self.assertIn("pull 失败", r.error)


# ---------------------------------------------------------------- wait_for_download
class WaitForDownloadTest(FetcherTestBase):
    def test_appears_on_nth_poll(self):
        insert_image(self.mconn)
        data = b"\xff\xd8\xff\xe0" + b"x" * 100
        calls = {"n": 0}

        orig_shell = self.adb.shell

        def shell_late(cmd):
            calls["n"] += 1
            if calls["n"] >= 3:                  # 第 3 次轮询文件才"出现"
                self.adb.files[FULL_DEV_PATH] = data
            return orig_shell(cmd)

        self.adb.shell = shell_late
        path = self.fetcher.wait_for_download(101, timeout_s=10)
        self.assertEqual(path, FULL_DEV_PATH)
        self.assertGreaterEqual(calls["n"], 3)

    def test_timeout(self):
        insert_image(self.mconn)
        # 假 sleep：不真等；timeout_s=0 → 立即超时
        path = self.fetcher.wait_for_download(101, timeout_s=0)
        self.assertIsNone(path)

    def test_skips_cursor_suffix_files(self):
        insert_image(self.mconn)
        # 目录里只有 ⌖ 异常态文件 → 不应命中
        self.adb.files[f"{DEVICE_DIR}/{THUMB_MD5}.jpg⌖abc"] = b"x" * 50
        path = self.fetcher.wait_for_download(101, timeout_s=0)
        self.assertIsNone(path)

    def test_non_image(self):
        insert_text(self.mconn)
        self.assertIsNone(self.fetcher.wait_for_download(102, timeout_s=5))


# ---------------------------------------------------------------- fetch 编排
class FetchOrchestrationTest(FetcherTestBase):
    def test_local_shortcircuit(self):
        insert_image(self.mconn)
        data = b"\xff\xd8\xff\xe0" + b"y" * 64
        # 让 md5 匹配：直接改镜像 content 里的 md5 为实际值
        actual = hashlib.md5(data).hexdigest()
        self.mconn.execute("UPDATE message SET content=? WHERE msgId=101",
                           (IMG_XML.replace(FULL_MD5, actual),))
        self.mconn.commit()
        self.adb.files[FULL_DEV_PATH] = data
        tapped = []
        r = self.fetcher.fetch(101, tap_fn=lambda: tapped.append(1))
        self.assertTrue(r.ok)
        self.assertEqual(r.source, "local")
        self.assertEqual(tapped, [])             # local 短路，不点屏
        self.assertTrue(r.md5_verified)

    def test_tapped_path(self):
        insert_image(self.mconn)
        data = b"\xff\xd8\xff\xe0" + b"z" * 64
        actual = hashlib.md5(data).hexdigest()
        self.mconn.execute("UPDATE message SET content=? WHERE msgId=101",
                           (IMG_XML.replace(FULL_MD5, actual),))
        self.mconn.commit()
        tapped = []

        def tap_fn():
            tapped.append(1)
            self.adb.files[FULL_DEV_PATH] = data   # 点开后文件出现
            return True     # locate.make_tap_fn 语义：True=已点开

        r = self.fetcher.fetch(101, tap_fn=tap_fn)
        self.assertTrue(r.ok)
        self.assertEqual(r.source, "tapped")
        self.assertEqual(tapped, [1])            # tap_fn 被调用
        self.assertTrue(r.md5_verified)

    def test_no_tap_fn(self):
        insert_image(self.mconn)
        r = self.fetcher.fetch(101)
        self.assertFalse(r.ok)
        self.assertEqual(r.source, "")
        self.assertIn("无 tap_fn", r.error)

    def test_tap_timeout(self):
        insert_image(self.mconn)
        tapped = []
        r = self.fetcher.fetch(101, tap_fn=lambda: tapped.append(1),
                               ) if False else None
        # timeout_s 默认 20s 太久：直接调 wait 超时分支已由
        # WaitForDownloadTest 覆盖；这里用短超时走编排
        f = self.fetcher
        orig_wait = f.wait_for_download
        f.wait_for_download = lambda mid, timeout_s=20: None
        try:
            r = f.fetch(101, tap_fn=lambda: (tapped.append(1), True)[1])
        finally:
            f.wait_for_download = orig_wait
        self.assertFalse(r.ok)
        self.assertIn("超时", r.error)
        self.assertEqual(tapped, [1])


if __name__ == "__main__":
    unittest.main()
