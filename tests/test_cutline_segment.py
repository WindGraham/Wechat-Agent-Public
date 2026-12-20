# -*- coding: utf-8 -*-
"""cutline_segment 的 ocr_items 复用测试：传入已有 OCR 结果时不再重复
调用 run_ocr，且识别结果与自行跑 OCR 完全等价。"""

import unittest
from unittest import mock

import numpy as np

from src.interaction.loop import cutline_segment as cs

CHAT_SLICER = "src.interaction.ports.android.perception.chat_slicer"


def _img_with_ts_box():
    """灰底图 + 时间戳位置的深色横条（模拟时间戳圆角矩形）。"""
    img = np.full((1200, 1080, 3), 245, np.uint8)
    img[290:350, 250:830] = 100
    return img


TS_ITEMS = [{"text": "12:30", "box": [400, 300, 480, 340], "cy": 320}]


class TimestampEdgesOcrReuseTest(unittest.TestCase):

    def test_ocr_items_skips_run_ocr(self):
        with mock.patch.object(cs, "run_ocr") as m_ocr:
            edges = cs.timestamp_edges(_img_with_ts_box(),
                                       ocr_items=TS_ITEMS)
        m_ocr.assert_not_called()
        self.assertEqual(edges, [290, 350])

    def test_ocr_items_equivalent_to_self_ocr(self):
        img = _img_with_ts_box()
        with mock.patch.object(cs, "run_ocr", return_value=TS_ITEMS):
            edges_self = cs.timestamp_edges(img)
        edges_passed = cs.timestamp_edges(img, ocr_items=TS_ITEMS)
        self.assertEqual(edges_passed, edges_self)


class SegmentCutlinesOcrReuseTest(unittest.TestCase):

    def _run(self, ocr_items):
        img = _img_with_ts_box()
        with mock.patch.object(cs, "run_ocr",
                               return_value=TS_ITEMS) as m_ocr, \
                mock.patch.object(cs, "avatar_top_lines",
                                  return_value=[100, 900]), \
                mock.patch(f"{CHAT_SLICER}.slice_chat",
                           return_value={"messages": []}) as m_slice:
            segs = cs.segment_cutlines(img, ocr_items=ocr_items)
        return segs, m_ocr, m_slice

    def test_ocr_items_skips_run_ocr(self):
        segs, m_ocr, m_slice = self._run(ocr_items=TS_ITEMS)
        m_ocr.assert_not_called()
        # 传入的 OCR 结果原样喂给内部 slice_chat
        self.assertIs(m_slice.call_args[0][1], TS_ITEMS)
        # cut = 头像线 {100,900} ∪ 时间戳边沿 {290,350} → 3 段
        self.assertEqual(len(segs), 3)

    def test_none_ocr_items_runs_ocr_as_before(self):
        # 不传 ocr_items 时维持原行为：timestamp_edges 一次 + 内部一次
        segs, m_ocr, m_slice = self._run(ocr_items=None)
        self.assertEqual(m_ocr.call_count, 2)


if __name__ == "__main__":
    unittest.main()
