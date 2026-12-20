# -*- coding: utf-8 -*-
"""test_media_vision.py — 视觉空响应重试 + 低清图诚实提示的单测。

不连真机、不调真视觉模型：假 provider 按序返回预设响应，覆盖四种情况
（返回 ""、返回 "   "、抛异常、正常），断言调用次数、最终文案与日志；
并断言 PROMPT 含"看不清/禁止编造"硬约束。
"""

import shutil
import tempfile
import unittest
from unittest import mock

import cv2
import numpy as np

from src.decision.proxy import media as media_mod
from src.decision.proxy.media import (
    ANNOTATED_MARK,
    EMPTY_RESPONSE_MARK,
    FAILURE_MARK,
    PROMPT,
    _vision_with_retry,
    MediaConverter,
)

_PATH = "/fake/image.jpg"


class _SeqProvider:
    """按序返回的假 provider：responses 逐个弹出；Exception 项则抛出。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def vision_file(self, path, prompt):
        self.calls.append(path)
        if not self.responses:
            raise AssertionError("provider 被多调了")
        resp = self.responses.pop(0)
        if isinstance(resp, Exception):
            raise resp
        return resp


class VisionRetryTest(unittest.TestCase):
    """_vision_with_retry 的调用次数 / 最终文案 / 日志。"""

    def test_empty_retries_once_then_marker(self):
        with mock.patch.object(media_mod.time, "sleep") as sleep:
            out = _vision_with_retry(_SeqProvider(["", ""]), _PATH, PROMPT)
        self.assertEqual(out, EMPTY_RESPONSE_MARK)
        sleep.assert_called_once_with(media_mod.VISION_RETRY_BACKOFF)

    def test_empty_call_count_exactly_two(self):
        p = _SeqProvider(["", ""])
        with mock.patch.object(media_mod.time, "sleep"):
            _vision_with_retry(p, _PATH, PROMPT)
        self.assertEqual(len(p.calls), 2)   # 空响应总调用恰好 2 次

    def test_whitespace_treated_as_empty(self):
        p = _SeqProvider(["   ", "\t  "])
        with mock.patch.object(media_mod.time, "sleep"):
            out = _vision_with_retry(p, _PATH, PROMPT)
        self.assertEqual(len(p.calls), 2)
        self.assertEqual(out, EMPTY_RESPONSE_MARK)

    def test_exception_returns_failure_mark_no_retry(self):
        p = _SeqProvider([RuntimeError("boom")])
        with mock.patch.object(media_mod, "log") as mlog:
            out = _vision_with_retry(p, _PATH, PROMPT)
        self.assertEqual(len(p.calls), 1)
        self.assertEqual(out, FAILURE_MARK)
        mlog.exception.assert_called_once()

    def test_normal_no_retry(self):
        p = _SeqProvider(["一只打哈欠的猫"])
        with mock.patch.object(media_mod.time, "sleep") as sleep:
            out = _vision_with_retry(p, _PATH, PROMPT)
        self.assertEqual(len(p.calls), 1)
        self.assertEqual(out, "一只打哈欠的猫")
        sleep.assert_not_called()

    def test_empty_then_success(self):
        p = _SeqProvider(["", "重试后识别出的内容"])
        with mock.patch.object(media_mod.time, "sleep"):
            out = _vision_with_retry(p, _PATH, PROMPT)
        self.assertEqual(len(p.calls), 2)
        self.assertEqual(out, "重试后识别出的内容")

    def test_empty_logs_retry_and_marker(self):
        with mock.patch.object(media_mod.time, "sleep"), \
                mock.patch.object(media_mod, "log") as mlog:
            _vision_with_retry(_SeqProvider(["", ""]), _PATH, PROMPT)
        warns = [c[0][0] for c in mlog.warning.call_args_list]
        self.assertTrue(any("空响应，重试" in w for w in warns), warns)
        self.assertTrue(any("重试仍空" in w for w in warns), warns)

    def test_exception_logs_traceback(self):
        with mock.patch.object(media_mod, "log") as mlog:
            _vision_with_retry(_SeqProvider([RuntimeError("boom")]),
                               _PATH, PROMPT)
        self.assertTrue(mlog.exception.called)


class PromptConstraintTest(unittest.TestCase):
    """PROMPT 必须含"看不清/禁止编造"类硬约束。"""

    def test_prompt_has_visible_only_constraint(self):
        self.assertIn("只描述看得见", PROMPT)
        self.assertIn("看不清", PROMPT)

    def test_prompt_has_no_fabrication_constraint(self):
        self.assertIn("禁止编造", PROMPT)
        self.assertIn("禁止推测", PROMPT)

    def test_prompt_has_length_limit(self):
        self.assertIn("字数不超过", PROMPT)


class _Msg:
    def __init__(self, content="[图片]", crop_path=""):
        self.content = content
        self.content_type = "image"
        self.media_path = ""
        self.crop_path = crop_path
        self.sender = "张三"


class ConvertAllMarkerTest(unittest.TestCase):
    """convert_all 空响应不再静默丢弃：最终写回明确标记。"""

    def setUp(self):
        self._dir = tempfile.mkdtemp(prefix="media_vision_")
        self.img = self._dir + "/a.jpg"
        cv2.imwrite(self.img, np.full((40, 60, 3), 128, dtype=np.uint8))
        self.writes = []

    def tearDown(self):
        shutil.rmtree(self._dir, ignore_errors=True)

    def test_empty_never_reaches_upper_layer_as_empty(self):
        conv = MediaConverter(
            _SeqProvider(["", ""]),
            writer=lambda s, sender, old, new: self.writes.append(new))
        m = _Msg(crop_path=self.img)
        with mock.patch.object(media_mod.time, "sleep"):
            done = conv.convert_all("猫猫群", [m])
        self.assertEqual(done, 1)
        self.assertEqual(len(self.writes), 1)
        self.assertIn(ANNOTATED_MARK, self.writes[0])
        self.assertIn(EMPTY_RESPONSE_MARK, self.writes[0])
        self.assertIn(EMPTY_RESPONSE_MARK, m.content)

    def test_exception_writes_failure_marker(self):
        conv = MediaConverter(
            _SeqProvider([RuntimeError("boom")]),
            writer=lambda s, sender, old, new: self.writes.append(new))
        m = _Msg(crop_path=self.img)
        done = conv.convert_all("猫猫群", [m])
        self.assertEqual(done, 1)
        self.assertIn(FAILURE_MARK, self.writes[0])


if __name__ == "__main__":
    unittest.main()
