# -*- coding: utf-8 -*-
"""test_media_converter.py — MediaConverter 图源筛选与写回的离线单测。

不连真机、不调真视觉模型：provider 用假 vision_file 记录收到的路径。
覆盖：
- needs_convert：crop_path 作为合法图源（media_path 为空时）；quote 不收；
  已标注跳过；两路径皆空跳过
- 图源优先级：media_path > crop_path；media_path 文件缺失时回落 crop_path
- 相对路径解析：media_path 相对 workspace/media，crop_path 相对 workspace
- convert_all：写回带 ANNOTATED_MARK 的描述并更新内存 content
"""

import os
import shutil
import tempfile
import unittest
from unittest import mock

import cv2
import numpy as np

from src.decision.proxy import media as media_mod
from src.decision.proxy.media import ANNOTATED_MARK, MediaConverter


class _Msg:
    def __init__(self, content="[图片]", content_type="image",
                 media_path="", crop_path="", sender="张三"):
        self.content = content
        self.content_type = content_type
        self.media_path = media_path
        self.crop_path = crop_path
        self.sender = sender


class _FakeProvider:
    def __init__(self, desc="一只猫"):
        self.desc = desc
        self.calls = []

    def vision_file(self, path, prompt):
        self.calls.append(path)
        return self.desc


def _make_img(path):
    cv2.imwrite(path, np.full((40, 60, 3), 128, dtype=np.uint8))


class NeedsConvertTest(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.mkdtemp(prefix="media_conv_")
        self.img = os.path.join(self._dir, "a.jpg")
        _make_img(self.img)
        self.conv = MediaConverter(_FakeProvider(), writer=lambda *a: None)

    def tearDown(self):
        shutil.rmtree(self._dir, ignore_errors=True)

    def test_crop_path_only_is_convertible(self):
        m = _Msg(crop_path=self.img)
        self.assertTrue(self.conv.needs_convert(m))

    def test_no_path_skipped(self):
        self.assertFalse(self.conv.needs_convert(_Msg()))

    def test_path_set_but_file_missing_skipped(self):
        m = _Msg(media_path="/nonexistent/x.png",
                 crop_path="/nonexistent/y.jpg")
        self.assertFalse(self.conv.needs_convert(m))

    def test_annotated_skipped(self):
        m = _Msg(content=f"[图片]{ANNOTATED_MARK}一只猫", crop_path=self.img)
        self.assertFalse(self.conv.needs_convert(m))

    def test_quote_not_accepted(self):
        """quote 不在 MEDIA_TYPES：引用裁图多为文字气泡+引用卡，不收。"""
        m = _Msg(content="引用了一句话", content_type="quote", crop_path=self.img)
        self.assertFalse(self.conv.needs_convert(m))

    def test_media_path_missing_falls_back_to_crop(self):
        m = _Msg(media_path="/nonexistent/gone.png", crop_path=self.img)
        self.assertTrue(self.conv.needs_convert(m))


class ResolveSourceTest(unittest.TestCase):
    """相对路径解析与 media_path > crop_path 优先级（tmp 目录冒充 workspace）。"""

    def setUp(self):
        self._dir = tempfile.mkdtemp(prefix="media_conv_ws_")
        self.ws = os.path.join(self._dir, "workspace")
        self.media_root = os.path.join(self.ws, "media")
        os.makedirs(os.path.join(self.media_root, "猫猫群"))
        os.makedirs(os.path.join(self.ws, "crops", "猫猫群"))
        self.strip = os.path.join(self.media_root, "猫猫群", "m1.png")
        self.crop = os.path.join(self.ws, "crops", "猫猫群", "c1.jpg")
        _make_img(self.strip)
        _make_img(self.crop)
        self._patches = [
            mock.patch.object(media_mod, "WORKSPACE", self.ws),
            mock.patch.object(media_mod, "MEDIA_ROOT", self.media_root),
        ]
        for p in self._patches:
            p.start()
        self.provider = _FakeProvider()
        self.conv = MediaConverter(self.provider, writer=lambda *a: None)

    def tearDown(self):
        for p in self._patches:
            p.stop()
        shutil.rmtree(self._dir, ignore_errors=True)

    def test_media_path_wins_over_crop(self):
        m = _Msg(media_path="猫猫群/m1.png", crop_path="crops/猫猫群/c1.jpg")
        self.assertEqual(self.conv.convert_all("猫猫群", [m]), 1)
        self.assertEqual(self.provider.calls, [self.strip])

    def test_relative_crop_resolved_under_workspace(self):
        m = _Msg(crop_path="crops/猫猫群/c1.jpg")
        self.assertEqual(self.conv.convert_all("猫猫群", [m]), 1)
        self.assertEqual(self.provider.calls, [self.crop])


class ConvertAllTest(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.mkdtemp(prefix="media_conv_")
        self.img = os.path.join(self._dir, "b.jpg")
        _make_img(self.img)
        self.writes = []
        self.provider = _FakeProvider(desc="一只打哈欠的猫")
        self.conv = MediaConverter(
            self.provider,
            writer=lambda s, sender, old, new: self.writes.append(
                (s, sender, old, new)))

    def tearDown(self):
        shutil.rmtree(self._dir, ignore_errors=True)

    def test_crop_converted_and_written_back(self):
        m = _Msg(crop_path=self.img)
        done = self.conv.convert_all("猫猫群", [m])
        self.assertEqual(done, 1)
        self.assertEqual(len(self.writes), 1)
        session, sender, old, new = self.writes[0]
        self.assertEqual((session, sender, old), ("猫猫群", "张三", "[图片]"))
        self.assertIn(ANNOTATED_MARK, new)
        self.assertIn("一只打哈欠的猫", new)
        self.assertEqual(m.content, new)          # 内存同步更新

    def test_empty_description_written_as_marker(self):
        """空响应重试 1 次后仍空 → 写回明确标记，绝不静默丢弃。"""
        self.provider.desc = "   "
        m = _Msg(crop_path=self.img)
        with mock.patch.object(media_mod.time, "sleep"):
            self.assertEqual(self.conv.convert_all("猫猫群", [m]), 1)
        self.assertEqual(len(self.provider.calls), 2)   # 空响应重试恰好 1 次
        self.assertEqual(len(self.writes), 1)
        new = self.writes[0][3]
        self.assertIn(ANNOTATED_MARK, new)
        self.assertIn(media_mod.EMPTY_RESPONSE_MARK, new)
        self.assertEqual(m.content, new)          # 内存同步更新为标记文案


if __name__ == "__main__":
    unittest.main()
