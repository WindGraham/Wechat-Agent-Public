# -*- coding: utf-8 -*-
"""test_open_image_policy.py — 点开大图新策略（2026-09-09）离线单测。

覆盖用户定策后的三处并行改造（A1/A2/A3）的目标契约，全 fake / tmp 目录，
**不触真机、不做任何 adb 操作**：

- A2 media_handler：link/card 不再做设备动作（不 tap/long_press/save）、
  明确跳过；image 只"点开查看器→back"，不再走长按保存流，
  MediaResult.opened_viewer=True。
- A3 media_pass：MEDIA_TYPES 去掉 link/card；_apply_result 在
  result.content=='' 时不清空已存在的 media_path。
- A3 chain：DbChainLoop 新增 image_fetcher/image_tap_provider 依赖注入与
  _open_pending_images()，受 dbchain_open_images / dbchain_open_image_max /
  dbchain_open_image_interval_s 控制，异常不逃逸。
- A1 fetch：pull_full 对 wxgf 容器解码；FetchResult.decoded_path；
  AgentDBImageFetcher._on_pull_ok 回写 full_path（解码成功→decoded 路径 +
  full_ok；解码失败→raw 路径 + full_raw_wxgf + extra.wxgf_decode_failed）；
  非 wxgf 行为不变。

依赖未就绪时的失败语义：A1/A2/A3 尚未落地时，本文件的用例会以
**明确的断言失败 / TypeError**（DbChainLoop 无 image_fetcher 形参）体现，
见各用例 docstring 的「期望接口」。
"""

import hashlib
import json
import os
import subprocess
import sys

import cv2
import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.interaction.ports.android.perception import media_handler as mh
from src.interaction.loop import media_pass as mp
from src.interaction.dbchain.chain import DbChainLoop
from src.interaction.dbchain.agentdb import AgentDB
from src.interaction.dbchain.fetch import AgentDBImageFetcher, FetchResult

ACCT = "YOUR_ACCOUNT_MD5_DIR"
TALKER = "10000000001@chatroom"

# 实测 wxgf 容器头（前 32 字节），与 tests/test_wxgf.py 一致
_WXGF_HEAD = b"wxgf" + bytes.fromhex("130002010b01600000000000000000") + b"\x00" * 12


# ======================================================================
# 通用 fake
# ======================================================================
class _FakeDev:
    """记录 MediaHandler 会触发的全部设备动作（旧保存流/链接流 vs 新 viewer 流）。"""

    def __init__(self):
        self.taps = []
        self.long_presses = []
        self.backs = 0
        self.shell_calls = []
        self.pulls = []
        self.frame = None

    def tap(self, x, y):
        self.taps.append((x, y))

    def tap_rect(self, rect):
        self.taps.append(("rect", getattr(rect, "x", None),
                          getattr(rect, "y", None)))

    def long_press_rect(self, rect):
        self.long_presses.append(rect)

    def back(self):
        self.backs += 1

    def capture_bytes(self):
        return self.frame

    def wait_random(self, a, b):
        pass

    def _shell(self, cmd):
        self.shell_calls.append(cmd)
        return b""

    def _run(self, cmd):
        self.pulls.append(cmd)
        return ""

    def read_clipboard(self):
        return ""

    def clear_text(self):
        pass

    def get_current_activity(self):
        return "com.tencent.mm/.ui.chatting.ChattingUI"


def _task(msg_type, group="猫猫群", bbox=(100, 800, 300, 200)):
    return mh.MediaTask(msg_id="m1", msg_type=msg_type, bbox=bbox,
                        screen_path="", group_name=group)


# ======================================================================
# A2：media_handler link/card 跳过 + viewer 只点开
# ======================================================================
class TestMediaHandlerNewPolicy:
    def test_link_no_device_action_and_skipped(self, monkeypatch):
        """link 类型：不 tap/long_press/save、明确跳过（A2 删除链接流）。"""
        monkeypatch.setattr(mh, "run_ocr", lambda _img=None: [])
        dev = _FakeDev()
        h = mh.MediaHandler(dev)
        result = h.handle(_task("link"))
        assert dev.taps == [], "link 不应 tap（旧链接流已删除）"
        assert dev.long_presses == [], "link 不应长按"
        assert dev.backs == 0, "link 不应 back"
        assert dev.shell_calls == [], "link 不应触发保存/清空输入框等 shell"
        assert dev.pulls == [], "link 不应 pull"
        assert result.success is False          # 明确跳过 = 非成功
        assert not result.content               # content 空（URL/标题已在 DB）

    def test_link_card_label_mapping_skips_link(self):
        """link/card 任务映射：link 与 card(sub=link) 跳过；chat_record/file 卡仍处置。"""
        assert mh._handle_label("link", {}) is None
        assert mh._handle_label("card", {"sub": "link"}) is None
        assert mh._handle_label("card", {"sub": "chat_record"}) == "card"
        assert mh._handle_label("card", {"sub": "file"}) == "card"
        assert mh._handle_label("media", {}) == "media"

    def test_viewer_open_only_no_long_press_save(self, monkeypatch, tmp_path):
        """media（图片查看器）：确认已打开→等→back→成功，opened_viewer=True，
        不再长按/保存（A2 viewer 分支替换 _save_photo_or_video）。"""
        monkeypatch.setattr(mh, "MEDIA_ROOT", str(tmp_path / "media"))

        def fake_ocr(img=None):
            # verify_in_chat 裁 top 12%（矮图）→ 给群名通过校验；
            # 整屏（高图）→ 空 OCR → 黑屏判定 media_viewer。
            h = getattr(img, "shape", [0, 0])[0]
            if h and h < 500:
                return [{"text": "猫猫群", "cx": 500, "cy": 80, "h": 40,
                         "box": (100, 60, 900, 100)}]
            return []

        monkeypatch.setattr(mh, "run_ocr", fake_ocr)
        dev = _FakeDev()
        dev.frame = np.zeros((2340, 1080, 3), np.uint8)
        h = mh.MediaHandler(dev)
        result = h.handle(_task("media"))
        assert result.success is True
        assert getattr(result, "opened_viewer", False) is True, \
            "MediaResult.opened_viewer 未置 True（A2 未落地）"
        assert dev.backs >= 1, "点开查看器后应 back 归位"
        assert dev.long_presses == [], "viewer 流不应长按（旧保存流已删除）"
        assert dev.shell_calls == [], "viewer 流不应 ls 相册目录/删源文件"
        assert dev.pulls == [], "viewer 流不应 pull（微信自动下载原图）"


# ======================================================================
# A3：media_pass MEDIA_TYPES + _apply_result content=='' 保留 media_path
# ======================================================================
class TestMediaPassPolicy:
    def test_media_types_exclude_link_card(self):
        assert "link" not in mp.MEDIA_TYPES, "link 应从 MEDIA_TYPES 移除"
        assert "card" not in mp.MEDIA_TYPES, "card 应从 MEDIA_TYPES 移除"
        for keep in ("image", "video", "sticker", "media", "red_packet"):
            assert keep in mp.MEDIA_TYPES

    def test_apply_result_empty_content_preserves_media_path(self, tmp_path):
        """_apply_result：result.content=='' 时不清空已存在的 media_path。"""
        from src.interaction.msglog import message_log as ml
        from src.interaction.ports.android.perception.media_handler import MediaResult

        conn = ml.connect(os.path.join(str(tmp_path), "chatlog.db"))
        sid = ml.get_or_create_session(conn, "测试群", True)

        class E:
            kind = "msg"
            sender = "张三"
            is_mine = False
            content = "[图片]"
            content_type = "image"
            mentions = []
            ocr_conf = None
            complete = 1
            partial_top = False
            partial_bottom = False
            media_path = "/existing/full.jpg"
            crop_path = ""

        ml.append_incremental(conn, sid, [E()], gap_ok=True)
        msg_id = conn.execute(
            "SELECT id FROM messages WHERE session_id=? ORDER BY seq DESC",
            (sid,)).fetchone()["id"]
        before = conn.execute(
            "SELECT media_path FROM messages WHERE id=?", (msg_id,)).fetchone()[0]
        assert before == "/existing/full.jpg"

        mp._apply_result(conn, msg_id, MediaResult(
            msg_id=str(msg_id), msg_type="image", content="", success=True))
        row = conn.execute(
            "SELECT content, media_path, media_status FROM messages WHERE id=?",
            (msg_id,)).fetchone()
        assert row["media_path"] == "/existing/full.jpg", \
            "content=='' 时 media_path 被清空（A3 未落地）"
        assert row["content"] == "[图片]"
        assert row["media_status"] == "done"
        conn.close()


# ======================================================================
# A3：DbChainLoop._open_pending_images()
# ======================================================================
class _FakeConfig:
    def __init__(self, **kv):
        self._kv = kv

    def get(self, key, default=None):
        return self._kv.get(key, default)


class _FakeFetcher:
    def __init__(self):
        self.calls = []        # [(wx_msg_id, tap_fn), ...]
        self.raise_on = None

    def fetch(self, wx_msg_id, tap_fn=None):
        self.calls.append((wx_msg_id, tap_fn))
        if self.raise_on is not None:
            raise self.raise_on
        return FetchResult(ok=True)


class _FakeMirror:
    pass


class _FakeIngest:
    pass


class _FakeQueue:
    pass


class _FakeJourney:
    pass


class _FakeTools:
    class _Dev:
        def back(self):
            pass

        def wait_random(self, a, b):
            pass

    def __init__(self):
        self.dev = self._Dev()
        self.enter_calls = []

    def enter_session(self, name):
        self.enter_calls.append(name)

        class _R:
            success = True
            error = None

        return _R()


def _make_loop(agentdb, fetcher, provider, config):
    """构造 DbChainLoop（期望接口：__init__ 接受 image_fetcher= 与
    image_tap_provider= 两个新 kwarg）。A3 未落地时此处 TypeError。"""
    return DbChainLoop(
        mirror=_FakeMirror(), ingest=_FakeIngest(), queue=_FakeQueue(),
        journey=_FakeJourney(), tools=_FakeTools(), config=config,
        agentdb=agentdb, image_fetcher=fetcher, image_tap_provider=provider)


def _seed_image(db, wx_msg_id, thumb_path, fetch_status, seq, kind="image"):
    db.conn.execute(
        "INSERT OR IGNORE INTO sessions(talker,kind,name,msg_cursor,img_cursor)"
        " VALUES(?,?,?,?,?)", (TALKER, "chatroom", "测试群", seq, seq))
    extra = json.dumps({"thumb_md5": f"{wx_msg_id:032x}"})
    db.conn.execute(
        "INSERT INTO messages(talker,seq,wx_msg_id,msg_svr_id,ts,sender_wxid,"
        " sender_group_nick,sender_nickname,sender_remark,is_mine,kind,text,"
        " extra_json,img_idx,thumb_path,full_path,fetch_status)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (TALKER, seq, wx_msg_id, 9000 + wx_msg_id, 1000 + seq, "", "", "", "",
         0, kind, "", extra, seq, thumb_path, "", fetch_status))
    db.conn.commit()


class TestChainOpenPendingImages:
    def _db(self, tmp_path):
        return AgentDB(str(tmp_path / "agent.db"))

    def _call(self, loop):
        fn = getattr(loop, "_open_pending_images", None)
        assert fn is not None, "DbChainLoop._open_pending_images 未实现（依赖 A3）"
        return fn()

    def test_returns_immediately_when_fetcher_none(self, tmp_path):
        db = self._db(tmp_path)
        loop = _make_loop(db, None, None,
                          _FakeConfig(dbchain_open_images=True))
        self._call(loop)          # 不抛即满足

    def test_disabled_by_config(self, tmp_path):
        db = self._db(tmp_path)
        _seed_image(db, 100, "agentdb/thumbs/x.jpg", "thumb_ok", 1)
        fetcher = _FakeFetcher()
        loop = _make_loop(db, fetcher, lambda *a, **k: (lambda: True),
                          _FakeConfig(dbchain_open_images=False,
                                      dbchain_open_image_max=10))
        self._call(loop)
        assert fetcher.calls == [], "dbchain_open_images=False 应整段跳过"

    def test_only_qualifying_rows_fetched(self, tmp_path):
        """只开 kind=image 且 thumb_path!='' 且未 full_ok/full_raw_wxgf 的行。"""
        db = self._db(tmp_path)
        _seed_image(db, 100, "agentdb/thumbs/a.jpg", "thumb_ok", 1)
        _seed_image(db, 101, "agentdb/thumbs/b.jpg", "thumb_ok", 2)
        _seed_image(db, 102, "", "thumb_ok", 3)          # 无缩略图 → 跳过
        _seed_image(db, 103, "agentdb/thumbs/d.jpg", "full_ok", 4)   # 已完成
        _seed_image(db, 104, "agentdb/thumbs/e.jpg", "thumb_ok", 5,
                    kind="text")                          # 非图片
        fetcher = _FakeFetcher()
        loop = _make_loop(db, fetcher, lambda *a, **k: (lambda: True),
                          _FakeConfig(dbchain_open_images=True,
                                      dbchain_open_image_max=10))
        self._call(loop)
        assert {c[0] for c in fetcher.calls} == {100, 101}, \
            f"只应对符合条件行调用，实际 {[c[0] for c in fetcher.calls]}"
        assert all(callable(c[1]) for c in fetcher.calls)

    def test_max_limit(self, tmp_path):
        db = self._db(tmp_path)
        for i, wx in enumerate((100, 101, 102), 1):
            _seed_image(db, wx, f"agentdb/thumbs/{i}.jpg", "thumb_ok", i)
        fetcher = _FakeFetcher()
        loop = _make_loop(db, fetcher, lambda *a, **k: (lambda: True),
                          _FakeConfig(dbchain_open_images=True,
                                      dbchain_open_image_max=2))
        self._call(loop)
        assert 0 < len(fetcher.calls) <= 2, \
            f"应开图但受 dbchain_open_image_max=2 限制，实际 {len(fetcher.calls)}"

    def test_interval_prevents_immediate_retry(self, tmp_path):
        """同一张图在 dbchain_open_image_interval_s 内不重复开（期望接口：
        实现用 self._clock 记录上次开图时间戳）。"""
        db = self._db(tmp_path)
        _seed_image(db, 100, "agentdb/thumbs/a.jpg", "thumb_ok", 1)
        fetcher = _FakeFetcher()
        loop = _make_loop(db, fetcher, lambda *a, **k: (lambda: True),
                          _FakeConfig(dbchain_open_images=True,
                                      dbchain_open_image_max=10,
                                      dbchain_open_image_interval_s=600))
        clock = {"t": 1000.0}
        loop._clock = lambda: clock["t"]
        loop._sleep = lambda _s: None
        self._call(loop)
        self._call(loop)
        assert len(fetcher.calls) == 1, "间隔窗口内不应重复开同一张图"
        clock["t"] += 601
        self._call(loop)
        assert len(fetcher.calls) == 2, "超过间隔后应允许重开"

    def test_fetcher_exception_does_not_escape(self, tmp_path):
        db = self._db(tmp_path)
        _seed_image(db, 100, "agentdb/thumbs/a.jpg", "thumb_ok", 1)
        fetcher = _FakeFetcher()
        fetcher.raise_on = RuntimeError("device offline")
        loop = _make_loop(db, fetcher, lambda *a, **k: (lambda: True),
                          _FakeConfig(dbchain_open_images=True,
                                      dbchain_open_image_max=10))
        self._call(loop)          # 不抛即满足（异常被循环吞掉）


# ======================================================================
# A1：fetch 的 wxgf 解码 + FetchResult.decoded_path + 回写语义
# ======================================================================
def _hevc_payload(w=64, h=48):
    """cv2 造图 → ffmpeg 编裸 HEVC（与 tests/test_wxgf.py 同款合成法）。"""
    from src.shared.wxgf import ffmpeg_available, ffmpeg_bin
    if not ffmpeg_available():
        return None
    png = f"/tmp/_openimg_{os.getpid()}_t.png"
    hevc = f"/tmp/_openimg_{os.getpid()}_t.hevc"
    img = np.zeros((h, w, 3), np.uint8)
    img[:, :] = (30, 120, 200)
    cv2.rectangle(img, (8, 8), (w - 8, h - 8), (255, 255, 255), -1)
    if not cv2.imwrite(png, img):
        return None
    p = subprocess.run(
        [ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-i", png,
         "-c:v", "libx265", "-x265-params", "log-level=error",
         "-f", "hevc", "-y", hevc], capture_output=True, timeout=60)
    if p.returncode != 0 or not os.path.exists(hevc):
        return None
    with open(hevc, "rb") as f:
        return f.read()


class _DecodeAdb:
    """fake adb：pull 把 files 里同名文件写到本地；shell 一律空输出。"""

    def __init__(self, files):
        self.files = dict(files)

    def shell(self, cmd):
        return ""

    def pull(self, remote, local):
        name = remote.split("/")[-1]
        for p, data in self.files.items():
            if os.path.basename(p) == name:
                with open(local, "wb") as f:
                    f.write(data)
                return


def _wxgf_fetcher(tmp_path, thumb_md5, data):
    """造 AgentDB + AgentDBImageFetcher；data 落 fake 设备原图路径。"""
    db = AgentDB(str(tmp_path / "agent.db"))
    extra = {"thumb_md5": thumb_md5, "md5": hashlib.md5(data).hexdigest(),
             "aeskey": "k", "size": len(data)}
    db.conn.execute(
        "INSERT INTO sessions(talker,kind,name,msg_cursor,img_cursor)"
        " VALUES(?,?,?,?,?)", (TALKER, "chatroom", "测试群", 1, 1))
    db.conn.execute(
        "INSERT INTO messages(talker,seq,wx_msg_id,msg_svr_id,ts,sender_wxid,"
        " sender_group_nick,sender_nickname,sender_remark,is_mine,kind,text,"
        " extra_json,img_idx,thumb_path,full_path,fetch_status)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (TALKER, 1, 500, 9500, 1000, "", "", "", "", 0, "image", "",
         json.dumps(extra), 1, f"agentdb/thumbs/{TALKER}/1_th_{thumb_md5}.jpg",
         "", "thumb_ok"))
    db.conn.commit()
    dev_path = (f"/data/data/com.tencent.mm/MicroMsg/{ACCT}/image2/"
                f"{thumb_md5[0:2]}/{thumb_md5[2:4]}/{thumb_md5}.jpg")
    adb = _DecodeAdb({dev_path: data})
    media_root = str(tmp_path / "workspace" / "media")
    fetcher = AgentDBImageFetcher(adb=adb, acct_dir=ACCT,
                                  mirror_path_provider=lambda: "",
                                  media_root=media_root, agentdb=db)
    return fetcher, db, dev_path, media_root


class TestFetchWxgfDecode:
    def test_wxgf_decoded_and_full_path_writeback(self, tmp_path):
        """wxgf 原图：decoded_path 有值、full_path 指向可读 jpg、raw 保留。"""
        payload = _hevc_payload(64, 48)
        if payload is None:
            pytest.skip("ffmpeg/libx265 不可用")
        thumb = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
        data = _WXGF_HEAD + payload
        fetcher, db, dev_path, _media = _wxgf_fetcher(tmp_path, thumb, data)
        r = fetcher.pull_full(500, dev_path)
        assert r.ok and r.md5_verified

        decoded = getattr(r, "decoded_path", "")
        assert decoded, "A1 未实现：FetchResult.decoded_path 缺失/为空"
        assert os.path.isfile(decoded)
        assert cv2.imread(decoded) is not None, "decoded_path 应可被 cv2 读取"
        # raw 原文件与 decoded 同目录同前缀：<img_idx>_<thumb>.jpg（wxgf 原样留存）
        raw = decoded[: -len("_dec.jpg")] + ".jpg"
        assert os.path.isfile(raw), f"raw 原文件应留存: {raw}"
        assert open(raw, "rb").read(4) == b"wxgf"

        row = db.conn.execute(
            "SELECT full_path, fetch_status, extra_json FROM messages"
            " WHERE wx_msg_id=500").fetchone()
        assert row["fetch_status"] == "full_ok"
        assert row["full_path"].endswith("_dec.jpg"), \
            f"解码成功 full_path 应指向可读 jpg，实际 {row['full_path']}"
        extra = json.loads(row["extra_json"])
        assert extra.get("raw_full_path"), "extra.raw_full_path 应保留原图路径"

    def test_wxgf_decode_failure_keeps_raw_and_marks_full_raw(self, tmp_path):
        """wxgf 但 payload 解码失败：full_path=raw、full_raw_wxgf、wxgf_decode_failed。"""
        thumb = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
        data = _WXGF_HEAD + b"\x00\x00\x00\x01" + b"\x00" * 64   # 无有效 HEVC
        fetcher, db, dev_path, _media = _wxgf_fetcher(tmp_path, thumb, data)
        r = fetcher.pull_full(500, dev_path)
        assert r.ok and r.md5_verified            # md5 校验过（容器完整性 OK）
        assert getattr(r, "decoded_path", None) == "", \
            "解码失败 decoded_path 应为空"

        row = db.conn.execute(
            "SELECT full_path, fetch_status, extra_json FROM messages"
            " WHERE wx_msg_id=500").fetchone()
        assert row["fetch_status"] == "full_raw_wxgf", \
            f"解码失败应标 full_raw_wxgf，实际 {row['fetch_status']}"
        assert row["full_path"].endswith(".jpg") and \
            not row["full_path"].endswith(".decoded.jpg"), \
            "解码失败 full_path 应指向 raw wxgf"
        extra = json.loads(row["extra_json"])
        assert bool(extra.get("wxgf_decode_failed")), "extra.wxgf_decode_failed 缺失"
        assert extra.get("raw_full_path"), "extra.raw_full_path 应保留 raw 路径"

    def test_non_wxgf_behavior_unchanged(self, tmp_path):
        """非 wxgf（普通 JPEG）：decoded_path 空、full_path=raw、无 raw_full_path。"""
        thumb = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
        data = b"\xff\xd8\xff\xe0" + b"plain-jpeg-body" * 8 + b"\xff\xd9"
        fetcher, db, dev_path, _media = _wxgf_fetcher(tmp_path, thumb, data)
        r = fetcher.pull_full(500, dev_path)
        assert r.ok
        assert getattr(r, "decoded_path", None) == "", "非 wxgf 不应解码"
        row = db.conn.execute(
            "SELECT full_path, fetch_status, extra_json FROM messages"
            " WHERE wx_msg_id=500").fetchone()
        assert row["fetch_status"] == "full_ok"
        assert row["full_path"].endswith(".jpg") and \
            not row["full_path"].endswith(".decoded.jpg")
        extra = json.loads(row["extra_json"])
        assert "raw_full_path" not in extra, "非 wxgf 行为不变，不应新增 raw_full_path"
