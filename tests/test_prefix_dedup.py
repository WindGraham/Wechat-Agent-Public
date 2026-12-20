# -*- coding: utf-8 -*-
"""test_prefix_dedup.py — 截断变体前缀去重 + cutline 双重处理通道回归（不连真机）。

事故（2026-09-08 真机）：journey 收尾 final sync 启动时手机停在第一次 sync
回滚一轮的位置，「第一屏=最新屏」前提被破坏，书签永远匹配不上，一路回滚
9 轮，途中把旧消息的屏幕边缘截断变体（完整版的前缀子串，fuzzy ratio≈0.7
< 0.85 绕过模糊去重）入库 10 行。

修复 2（前缀去重）：fuzzy 未命中后，同 sender、同 content_type、归一化文本
互为严格前缀且较短者 >= PREFIX_MIN_LEN(8) 字：
  方向A 候选是存量行前缀（更截断）→ 跳过不插；
  方向B 存量行是候选前缀（候选更完整）→ update_content 更新存量行，不插新行。

修复 3（双重处理通道）：cutline 分段成功但全部 dedup 掉（seg_entries==[]）
是正常重叠轮，回退条件看 segs 是否为 None/空，不再触发 slice_chat 回退。

覆盖：
- 方向A：截断候选跳过，存量行不动
- 方向B：完整候选触发存量行内容更新为完整版，不插新行
- 较短者 <8 字不合并（「好的」/「好的好的」类真消息保护）
- 不同 sender 不合并
- 不同 content_type 不合并
- 分段成功但全部 dedup → 不触发 slice_chat 回退
- 分段器返回空列表 → 正常触发 slice_chat 回退（对照）
"""

import os
import shutil
import tempfile
import unittest
from unittest import mock

import numpy as np

from src.interaction.loop import history_collect as hc
from src.interaction.msglog import message_log as ml

RNG = np.random.default_rng(42)
FRAME = RNG.integers(0, 255, (2340, 1080, 3), dtype=np.uint8)  # 固定噪声屏
SEG_Y = (400, 700)

FULL = "今天的会议改到下午三点在第二会议室举行"     # 18 字完整版
TRUNC = "今天的会议改到下午三点"                    # 11 字截断前缀（ratio≈0.76 < 0.85）


class Entry:
    def __init__(self, sender, content, content_type="text"):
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
        self.crop_path = ""


class FakeDev:
    def capture_bytes(self):
        return FRAME.copy()

    def back(self):
        pass


def _seg(content, sender="张三", seg_type="text"):
    return {"factor": "头像", "type": seg_type, "content": content,
            "y_top": SEG_Y[0], "y_bottom": SEG_Y[1],
            "avatar_cand": sender, "nickname": sender,
            "avatar_score": 0.9, "nick_score": 0.9}


class PrefixDedupTestBase(unittest.TestCase):
    """collect_group_history 全链假机 harness（同 test_type_upgrade 风格）。"""

    def setUp(self):
        self._dir = tempfile.mkdtemp(prefix="prefix_dedup_")
        self.conn = ml.connect(os.path.join(self._dir, "chatlog.db"))
        self.group = "前缀测试群"
        self.sid = ml.get_or_create_session(self.conn, self.group, True)
        self.dev = FakeDev()

        patchers = [
            mock.patch(
                "src.interaction.loop.cutline_segment.segment_cutlines"),
            mock.patch(
                "src.interaction.ports.android.perception.chat_slicer"
                ".slice_chat", return_value={"messages": []}),
            mock.patch(
                "src.interaction.ports.android.perception.ocr_engine.run_ocr",
                return_value=[{"text": self.group, "cy": 100}]),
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
            mock.patch.object(hc, "_classify_text_suspect",
                              return_value=("text", None)),
            mock.patch("time.sleep", lambda *_a, **_k: None),
        ]
        started = [p.start() for p in patchers]
        self.addCleanup(lambda: [p.stop() for p in patchers])
        self.mock_segs = started[0]
        self.mock_slice = started[1]

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self._dir, ignore_errors=True)

    def _run(self):
        return hc.collect_group_history(
            self.dev, self.conn, self.group, max_rounds=1,
            stop_at_anchor=False, handle_media=False)

    def _rows(self):
        return self.conn.execute(
            "SELECT id, sender, content_type, content FROM messages"
            " WHERE session_id=? ORDER BY id", (self.sid,)).fetchall()

    def _seed(self, content, sender="张三", ctype="text"):
        ml.append_incremental(self.conn, self.sid,
                              [Entry(sender, content, ctype)], gap_ok=True)


class PrefixDirectionATest(PrefixDedupTestBase):
    """方向A：候选是存量行的截断前缀 → 跳过不插。"""

    def test_truncated_candidate_skipped(self):
        self._seed(FULL)
        self.mock_segs.return_value = [_seg(TRUNC)]
        n = self._run()
        self.assertEqual(n, 0)
        rows = self._rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["content"], FULL)   # 存量行不动

    def test_exact_duplicate_still_deduped_by_key(self):
        """对照：完全相同的候选走精确键去重（不经前缀通道）。"""
        self._seed(FULL)
        self.mock_segs.return_value = [_seg(FULL)]
        n = self._run()
        self.assertEqual(n, 0)
        self.assertEqual(len(self._rows()), 1)


class PrefixDirectionBTest(PrefixDedupTestBase):
    """方向B：存量行是候选的前缀（历史截断行）→ 更新为完整版，不插新行。"""

    def test_full_candidate_updates_existing_row(self):
        self._seed(TRUNC)
        self.mock_segs.return_value = [_seg(FULL)]
        n = self._run()
        self.assertEqual(n, 0)                       # 不插新行
        rows = self._rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["content"], FULL)   # 截断行被修复为完整版
        self.assertEqual(rows[0]["sender"], "张三")


class PrefixGuardTest(PrefixDedupTestBase):
    """前缀合并的守卫条件。"""

    def test_short_prefix_not_merged(self):
        """较短者 <8 字不合并（防「好的」/「好的好的」类真消息误吞）。"""
        self._seed("今天天气很好")                    # 6 字 < PREFIX_MIN_LEN
        self.mock_segs.return_value = [_seg("今天天气很好啊真的是绝了")]
        n = self._run()
        self.assertEqual(n, 1)                       # 两条都保留
        rows = self._rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["content"], "今天天气很好")

    def test_different_sender_not_merged(self):
        self._seed(FULL, sender="李四")
        self.mock_segs.return_value = [_seg(TRUNC, sender="张三")]
        n = self._run()
        self.assertEqual(n, 1)
        self.assertEqual(len(self._rows()), 2)

    def test_different_content_type_not_merged(self):
        self._seed(FULL, ctype="quote")
        self.mock_segs.return_value = [_seg(TRUNC)]   # text 候选
        n = self._run()
        self.assertEqual(n, 1)
        rows = self._rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["content_type"], "quote")
        self.assertEqual(rows[0]["content"], FULL)

    def test_no_prefix_relation_inserts_normally(self):
        """对照：同 sender 但无前缀关系的长文本照常入库。"""
        self._seed(FULL)
        self.mock_segs.return_value = [_seg("周末团建的报名链接发到群里了")]
        n = self._run()
        self.assertEqual(n, 1)
        self.assertEqual(len(self._rows()), 2)


class CutlineFallbackTest(PrefixDedupTestBase):
    """修复 3：双重处理通道。"""

    def test_all_deduped_segments_no_slice_fallback(self):
        """分段成功但全部 dedup（正常重叠轮）→ 不触发 slice_chat 回退。"""
        self._seed("早上好呀")                        # 与候选精确同键
        self.mock_segs.return_value = [_seg("早上好呀")]
        n = self._run()
        self.assertEqual(n, 0)
        self.assertEqual(self.mock_slice.call_count, 0)   # 回退未触发
        self.assertEqual(len(self._rows()), 1)

    def test_empty_segments_still_fallback(self):
        """对照：分段器没分出段（空列表）→ 正常回退 slice_chat。"""
        self.mock_segs.return_value = []
        self._run()
        self.assertGreaterEqual(self.mock_slice.call_count, 1)

    def test_segmenter_exception_still_fallback(self):
        """对照：分段器抛异常 → 正常回退 slice_chat。"""
        self.mock_segs.side_effect = RuntimeError("boom")
        self._run()
        self.assertGreaterEqual(self.mock_slice.call_count, 1)


if __name__ == "__main__":
    unittest.main()
