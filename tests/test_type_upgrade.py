# -*- coding: utf-8 -*-
"""test_type_upgrade.py — 消息类型升级通道 + 跨类型去重的离线回归测试（不连真机）。

缺陷（2026-09-08 审计确认）：一条消息第 N 轮误判 text 入库，第 N+1 轮
（裁切线略变/OCR 变体/分类器改进）同位置段正确判成媒体时——
  ① history_collect._known 的 fuzzy 比较要求同 content_type，text 行与
     media 候选互不相认；
  ② phash 去重只比 media_hashes，text 行没有 phash；
  ③ 落库 msg_uid=(session, seq, align_key)，新行 seq 不同 UNIQUE 不拦截。
后果：同一物理消息存两行，新 media 行 media_status='' 被 media_pass 再处置
一次（重复点手机）。反向（媒体→text）同理产生重复行。

覆盖：
- text 行 + 后续同段媒体候选 → 不插新行，旧行升级为媒体类型、
  media_status=''、补 frame_phash、ts_captured 刷新
- quote 行同样具备被升级资格
- 媒体行 + 后续同段 text 候选 → 不插重复 text 行（媒体行不降级）
- quote 候选保守：不做跨类型跳过（含真实文本）
- 不同消息不误升级：aHash 汉明距大 / 发送人不同 → 不命中
- 升级行能被 media_pass._pending_media 的 since_ts 窗口捞到
- message_log.upgrade_to_media 字段级语义
"""

import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

import cv2
import numpy as np

from src.interaction.loop import history_collect as hc
from src.interaction.loop import media_pass as mp
from src.interaction.msglog import message_log as ml

RNG = np.random.default_rng(42)
FRAME = RNG.integers(0, 255, (2340, 1080, 3), dtype=np.uint8)  # 固定噪声屏
SEG_Y = (400, 700)          # 段在屏上的位置（两条路径共用）


class Entry:
    def __init__(self, sender, content, content_type="text",
                 frame_phash=None, crop_path=""):
        self.kind = "msg"
        self.sender = sender
        self.content = content
        self.content_type = content_type
        self.is_mine = False
        self.mentions = []
        self.ocr_conf = None
        self.complete = 1
        self.partial_top = False
        self.partial_bottom = False
        self.media_path = ""
        self.crop_path = crop_path
        if frame_phash is not None:
            self.frame_phash = frame_phash


class FakeDev:
    def capture_bytes(self):
        return FRAME.copy()

    def back(self):
        pass


def _seg(seg_type="media", content="", sender="张三"):
    return {"factor": "头像", "type": seg_type, "content": content,
            "y_top": SEG_Y[0], "y_bottom": SEG_Y[1],
            "avatar_cand": sender, "nickname": sender,
            "avatar_score": 0.9, "nick_score": 0.9}


class TypeUpgradeTestBase(unittest.TestCase):
    """collect_group_history 全链假机 harness（同 test_inline_media 风格）。"""

    def setUp(self):
        self._dir = tempfile.mkdtemp(prefix="type_upgrade_")
        self.conn = ml.connect(os.path.join(self._dir, "chatlog.db"))
        self.sid = ml.get_or_create_session(self.conn, "升级测试群", True)
        self.dev = FakeDev()
        self.group = "升级测试群"
        # 段裁图落盘（text 行的 crop_path），回读后取 aHash 作候选 phash 基准
        self.crop_file = os.path.join(self._dir, "seg_crop.jpg")
        cv2.imwrite(self.crop_file, FRAME[SEG_Y[0]:SEG_Y[1]])
        self.crop_ahash = hc._phash(cv2.imread(self.crop_file))

        patchers = [
            mock.patch(
                "src.interaction.loop.cutline_segment.segment_cutlines"),
            mock.patch(
                "src.interaction.ports.android.perception.chat_slicer"
                ".slice_chat", return_value={"messages": []}),
            mock.patch(
                "src.interaction.ports.android.perception.ocr_engine.run_ocr",
                return_value=[{"text": "升级测试群", "cy": 100}]),
            mock.patch(
                "src.interaction.ports.android.perception.page_detector"
                ".detect_pinned_bar_end", return_value=None),
            mock.patch(
                "src.interaction.ports.android.perception.page_detector"
                ".detect_input_bar_top", return_value=None),
            mock.patch.object(
                hc.RS, "save_crop",
                side_effect=lambda img, g, y0, y1, k:
                f"crops/t/{abs(hash(k))}.jpg"),
            mock.patch.object(hc.RS, "do_swipe", return_value=None),
            mock.patch("time.sleep", lambda *_a, **_k: None),
        ]
        started = [p.start() for p in patchers]
        self.addCleanup(lambda: [p.stop() for p in patchers])
        self.mock_segs = started[0]

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self._dir, ignore_errors=True)

    def _run(self):
        return hc.collect_group_history(
            self.dev, self.conn, self.group, max_rounds=1,
            stop_at_anchor=False, handle_media=False)

    def _rows(self):
        return self.conn.execute(
            "SELECT id, sender, content_type, content, media_status,"
            " frame_phash, crop_path, ts_captured FROM messages"
            " WHERE session_id=? ORDER BY id", (self.sid,)).fetchall()

    def _seed_text_row(self, sender="张三", ctype="text", content="早上好呀"):
        e = Entry(sender, content, ctype, crop_path=self.crop_file)
        ml.append_incremental(self.conn, self.sid, [e], gap_ok=True)
        return self._rows()[0]["id"]


class UpgradeByMediaCandidateTest(TypeUpgradeTestBase):
    """① text/quote 存量行 + 后续同段媒体候选 → 升级不插新行。"""

    def test_text_row_upgraded_to_media(self):
        rid = self._seed_text_row()
        ts_before = time.time()
        self.mock_segs.return_value = [_seg("media")]
        with mock.patch.object(
                hc, "_classify_media_seg",
                side_effect=lambda img, sg:
                ("image", "[图片]", self.crop_ahash)):
            n = self._run()
        self.assertEqual(n, 0)                       # 不插新行
        rows = self._rows()
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["id"], rid)               # 同一行被升级
        self.assertEqual(r["content_type"], "image")
        self.assertEqual(r["content"], "[图片]")
        self.assertEqual(r["media_status"], "")      # 留给 media_pass 处置
        self.assertEqual(int(r["frame_phash"], 16), self.crop_ahash)
        self.assertTrue(r["crop_path"].startswith("crops/t/"))  # 换本轮新裁图
        self.assertGreaterEqual(r["ts_captured"], ts_before)    # 时间戳刷新

    def test_quote_row_also_upgradable(self):
        rid = self._seed_text_row(ctype="quote", content="引用：昨天的会议纪要")
        self.mock_segs.return_value = [_seg("media")]
        with mock.patch.object(
                hc, "_classify_media_seg",
                side_effect=lambda img, sg:
                ("link", "[链接]", self.crop_ahash)):
            n = self._run()
        self.assertEqual(n, 0)
        rows = self._rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], rid)
        self.assertEqual(rows[0]["content_type"], "link")
        self.assertEqual(rows[0]["media_status"], "")

    def test_far_hamming_no_upgrade(self):
        """不同消息（aHash 汉明距 > 6）不误升级，媒体候选正常入库。"""
        rid = self._seed_text_row()
        far = self.crop_ahash ^ 0xFFFFFFFF00000000   # 翻转高 32 位
        self.assertGreater(hc._hamming(far, self.crop_ahash),
                           hc.MEDIA_DEDUP_HAMMING)
        self.mock_segs.return_value = [_seg("media")]
        with mock.patch.object(
                hc, "_classify_media_seg",
                side_effect=lambda img, sg: ("image", "[图片]", far)):
            n = self._run()
        self.assertEqual(n, 1)                       # 新行正常入库
        rows = self._rows()
        self.assertEqual(len(rows), 2)
        old = [r for r in rows if r["id"] == rid][0]
        self.assertEqual(old["content_type"], "text")   # 旧行不动
        self.assertEqual(old["content"], "早上好呀")

    def test_different_sender_no_upgrade(self):
        """发送人不同的段即使 aHash 相同也不升级（防异消息布局相似误判）。"""
        rid = self._seed_text_row(sender="李四")
        self.mock_segs.return_value = [_seg("media", sender="张三")]
        with mock.patch.object(
                hc, "_classify_media_seg",
                side_effect=lambda img, sg:
                ("image", "[图片]", self.crop_ahash)):
            n = self._run()
        self.assertEqual(n, 1)
        rows = self._rows()
        self.assertEqual(len(rows), 2)
        old = [r for r in rows if r["id"] == rid][0]
        self.assertEqual(old["content_type"], "text")


class TextCandidateVsMediaRowTest(TypeUpgradeTestBase):
    """② 媒体存量行 + 后续同段 text 候选 → 跳过不插（媒体行不降级）。"""

    def _seed_media_row(self):
        ph = hc._phash(FRAME[SEG_Y[0]:SEG_Y[1]])     # 与候选段裁图同图
        e = Entry("张三", "[图片]", "image", frame_phash=f"{ph:016x}")
        ml.append_incremental(self.conn, self.sid, [e], gap_ok=True)

    def test_text_candidate_skipped(self):
        """短垃圾文本（媒体被误读成 text 的典型形态：4~6 字，>3 字走
        text_suspect 维持 text）+ 同 sender + 同图 → 跳过不插。"""
        self._seed_media_row()
        self.mock_segs.return_value = [
            _seg("text", content="噶嘎呱唧")]          # 媒体幻读出的垃圾短串
        with mock.patch.object(hc, "_classify_text_suspect",
                               return_value=("text", None)):
            n = self._run()
        self.assertEqual(n, 0)                       # 不插重复 text 行
        rows = self._rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["content_type"], "image")  # 媒体行不降级

    def test_long_text_candidate_not_skipped(self):
        """2026-09-08 事故回归：成句真文本即使裁图 aHash 撞车也绝不跳过
        （「在呢在呢，主人姐姐你好呀喵~」被误跳过事故）。"""
        self._seed_media_row()
        self.mock_segs.return_value = [
            _seg("text", content="在呢在呢，主人姐姐你好呀喵~")]
        with mock.patch.object(hc, "_classify_text_suspect",
                               return_value=("text", None)):
            n = self._run()
        self.assertEqual(n, 1)                       # 真文本必须入库
        rows = self._rows()
        self.assertEqual(len(rows), 2)

    def test_short_text_different_sender_not_skipped(self):
        """短垃圾文本但 sender 不同 → 不跳过（降级误判必然同人同位置）。"""
        self._seed_media_row()
        self.mock_segs.return_value = [
            _seg("text", content="噶嘎呱唧", sender="李四")]
        with mock.patch.object(hc, "_classify_text_suspect",
                               return_value=("text", None)):
            n = self._run()
        self.assertEqual(n, 1)

    def test_quote_candidate_not_skipped(self):
        """quote 候选保守：即使与存量媒体行同图也不跨类型跳过
        （quote 含真实文本，被误判成媒体的情况少，宁多存一条不丢文本）。"""
        self._seed_media_row()
        self.mock_segs.return_value = [_seg("quote")]
        with mock.patch.object(
                hc, "_classify_media_seg",
                side_effect=lambda img, sg: ("text", "引用的真实文本内容", None)):
            n = self._run()
        self.assertEqual(n, 1)                       # quote 照常入库
        rows = self._rows()
        self.assertEqual(len(rows), 2)


class PendingQueryTest(unittest.TestCase):
    """④ 升级行能被 media_pass._pending_media 的 since_ts 窗口捞到。"""

    def setUp(self):
        self._dir = tempfile.mkdtemp(prefix="type_upgrade_pending_")
        self.conn = ml.connect(os.path.join(self._dir, "chatlog.db"))
        self.sid = ml.get_or_create_session(self.conn, "升级测试群", True)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self._dir, ignore_errors=True)

    def test_upgraded_row_caught_by_since_ts_window(self):
        e = Entry("张三", "早上好呀", "text", crop_path="crops/t/old.jpg")
        ml.append_incremental(self.conn, self.sid, [e], gap_ok=True)
        rid = self._rows_id()
        # 旧行时间戳推到一小时前（模拟第 N 轮入库）
        self.conn.execute("UPDATE messages SET ts_captured=? WHERE id=?",
                          (time.time() - 3600, rid))
        self.conn.commit()
        sync_start = time.time()     # journey 传给 media_pass 的 since_ts
        ml.upgrade_to_media(self.conn, rid, "image", "[图片]",
                            frame_phash=f"{0xABCD:016x}")
        rows = mp._pending_media(self.conn, self.sid, 10, since_ts=sync_start)
        self.assertEqual([r["id"] for r in rows], [rid])   # 升级行捞得到

    def _rows_id(self):
        return self.conn.execute(
            "SELECT id FROM messages WHERE session_id=?",
            (self.sid,)).fetchone()["id"]


class UpgradeToMediaSqlTest(unittest.TestCase):
    """message_log.upgrade_to_media 字段级语义。"""

    def setUp(self):
        self._dir = tempfile.mkdtemp(prefix="type_upgrade_sql_")
        self.conn = ml.connect(os.path.join(self._dir, "chatlog.db"))
        self.sid = ml.get_or_create_session(self.conn, "升级测试群", True)
        e = Entry("张三", "原始文本", "text", crop_path="crops/t/old.jpg")
        ml.append_incremental(self.conn, self.sid, [e], gap_ok=True)
        self.rid = self.conn.execute(
            "SELECT id FROM messages WHERE session_id=?",
            (self.sid,)).fetchone()["id"]

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self._dir, ignore_errors=True)

    def test_fields_updated(self):
        ts_before = time.time()
        n = ml.upgrade_to_media(self.conn, self.rid, "link", "[链接]",
                                frame_phash=f"{0x1234:016x}",
                                crop_path="crops/t/new.jpg")
        self.assertEqual(n, 1)
        r = self.conn.execute(
            "SELECT content_type, content, content_norm, media_status,"
            " frame_phash, crop_path, ts_captured FROM messages WHERE id=?",
            (self.rid,)).fetchone()
        self.assertEqual(r["content_type"], "link")
        self.assertEqual(r["content"], "[链接]")
        self.assertEqual(r["content_norm"], ml.normalize("[链接]"))
        self.assertEqual(r["media_status"], "")
        self.assertEqual(r["frame_phash"], f"{0x1234:016x}")
        self.assertEqual(r["crop_path"], "crops/t/new.jpg")
        self.assertGreaterEqual(r["ts_captured"], ts_before)

    def test_optional_fields_untouched(self):
        ml.update_media(self.conn, self.rid, media_status="done")
        ml.upgrade_to_media(self.conn, self.rid, "image", "[图片]")
        r = self.conn.execute(
            "SELECT frame_phash, crop_path, media_status FROM messages"
            " WHERE id=?", (self.rid,)).fetchone()
        self.assertIsNone(r["frame_phash"])          # 未给则不写
        self.assertEqual(r["crop_path"], "crops/t/old.jpg")
        self.assertEqual(r["media_status"], "")      # done 被复位（重新处置）


class CropAhashCacheTest(unittest.TestCase):
    """_crop_ahash 惰性读图 + 缓存语义（纯函数，无 db）。"""

    def setUp(self):
        self._dir = tempfile.mkdtemp(prefix="type_upgrade_hash_")

    def tearDown(self):
        shutil.rmtree(self._dir, ignore_errors=True)

    def test_cache_and_missing_file(self):
        path = os.path.join(self._dir, "a.jpg")
        cv2.imwrite(path, FRAME[100:300])
        cache = {}
        h1 = hc._crop_ahash(path, cache)
        self.assertEqual(h1, hc._phash(cv2.imread(path)))
        os.remove(path)                              # 缓存后不再读盘
        self.assertEqual(hc._crop_ahash(path, cache), h1)
        self.assertIsNone(
            hc._crop_ahash(os.path.join(self._dir, "gone.jpg"), cache))

    def test_upgrade_match_helpers(self):
        path = os.path.join(self._dir, "b.jpg")
        cv2.imwrite(path, FRAME[100:300])
        h = hc._phash(cv2.imread(path))
        rows = [(1, "张三", path)]
        self.assertEqual(hc._upgrade_match(h, "张三", rows, {}), 1)
        self.assertIsNone(hc._upgrade_match(h ^ 0xFFFFFFFF00000000,
                                            "张三", rows, {}))
        self.assertIsNone(hc._upgrade_match(h, "李四", rows, {}))
        self.assertIsNone(hc._upgrade_match(None, "张三", rows, {}))


if __name__ == "__main__":
    unittest.main()
