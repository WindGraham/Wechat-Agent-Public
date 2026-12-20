# -*- coding: utf-8 -*-
"""tests/test_view_image.py — P0-B 决策层 view_image 工具 + 提示词 + 附件段。

覆盖：
- ToolExecutor.exec 分发 view_image：未注入 → 固定文案 + journal 仍记录；
  注入桩 → attrs（img_idx 为主 / msg_id 备选）透传、结果原样回灌、
  异常转「取原图失败：...」；
- 工具文档 view_image.md 存在、以 img_idx（= 图#N）为主参数，经
  extra= 能力块装配进 dbchain 的 system prompt（builder 加载点）；
- media_enrich 附件段：有原图用原图；只有小缩略图 → 出现「看不清可调
  view_image」提示；长边 ≥150 → 不出现；runtime 开关可关。
"""

import os
import sys
import time

import cv2
import numpy as np
import pytest

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from src.decision.proxy.tool_executor import ToolExecutor
from src.decision.proxy import media_enrich as me


def _block(attrs: str):
    """造一个最小 <tool> 块（ToolExecutor.exec 只读 attrs/tag）。"""
    class _B:
        tag = "tool"
        self_closing = True
        raw_inner = ""
        valid = True
    b = _B()
    b.attrs = f" {attrs}"
    return b


def _executor(image_view_fn=None, journal=None):
    return ToolExecutor(
        memory_svc=None, reader=None,
        submit_bundle=lambda *a, **k: None,
        push_fn=lambda *a, **k: None,
        clock=time.time,
        journal_fn=journal or (lambda *a, **k: None),
        clip_fn=lambda t, limit=0: t,
        image_view_fn=image_view_fn)


# ================================================================== 工具执行
class TestViewImageTool:
    def test_no_fn_returns_fixed_text_and_journals(self):
        calls = []
        ex = _executor(image_view_fn=None,
                       journal=lambda *a, **k: calls.append((a, k)))
        out = ex.exec(_block('name="view_image" img_idx="3"'), "示例群H")
        assert out == "取原图能力未启用"
        assert calls and calls[-1][1]["tool"] == "view_image"

    def test_fn_receives_attrs_and_passes_result_back(self):
        seen = {}

        def fn(attrs, session):
            seen["attrs"] = attrs
            seen["session"] = session
            return "已取到原图，路径 workspace/agentdb/full/x_dec.jpg"

        ex = _executor(image_view_fn=fn)
        out = ex.exec(
            _block('name="view_image" img_idx="3" msg_id="901"'),
            "示例群H")
        assert out.startswith("已取到原图，路径 ")
        assert seen["attrs"]["img_idx"] == "3"
        assert seen["attrs"]["msg_id"] == "901"
        assert seen["session"] == "示例群H"

    def test_fn_exception_becomes_failure_text(self):
        def fn(attrs, session):
            raise RuntimeError("adb 掉线")

        ex = _executor(image_view_fn=fn)
        out = ex.exec(_block('name="view_image" img_idx="3"'), "")
        assert out.startswith("取原图失败：")
        assert "RuntimeError" in out and "adb 掉线" in out

    def test_unknown_tool_unchanged(self):
        ex = _executor()
        assert ex.exec(_block('name="no_such_tool"'), "") == \
            "未知工具: no_such_tool"


# ================================================================== 提示词
class TestViewImagePromptDoc:
    def test_doc_exists_and_loaded_via_extra_block(self):
        root = _PROJECT_ROOT
        doc = os.path.join(root, "config", "prompts", "system", "tools",
                           "view_image.md")
        assert os.path.exists(doc), "view_image.md 必须存在"
        text = open(doc, encoding="utf-8").read()
        assert "view_image" in text and "能看清就别用" in text
        # 参数口径：img_idx 为主（N = 图#N），msg_id / seq 备选
        # （seq 已由交互层 view.py::_resolve_row 解析，2026-09-09 接线）
        assert "img_idx" in text and "图#N" in text
        assert "msg_id" in text
        assert "seq" in text

        # 能力附加块：不进 order.txt / tools.md（否则 ocrcv 旧 prompt 会变）
        order = open(os.path.join(root, "config", "prompts",
                                  "order.txt"), encoding="utf-8").read()
        assert "system/tools/view_image.md" not in order
        tools_md = open(os.path.join(root, "config", "prompts", "system",
                                     "tools.md"), encoding="utf-8").read()
        assert "view_image" not in tools_md

        # 能力块经 system_extra_fn 注入（main.py 权威来源）；不注入 → 不出现，
        # 即使 dbchain talker 非空也不出现（compat 自证 legacy 逐字节不变）
        from src.decision.prompt.builder import ContextBuilder
        from src.decision.prompt.library import PromptLibrary
        lib = PromptLibrary()
        base = lib.system_blocks(persona="P")
        with_extra = lib.system_blocks(
            extra=("system/tools/view_image.md",), persona="P")
        assert len(with_extra) == len(base) + 1
        assert "view_image" in with_extra[-1]

        legacy = ContextBuilder().build("s", True, "新消息", [], [],
                                        talker="1000@chatroom")
        assert "view_image" not in legacy[0]["content"]

        with_fn = ContextBuilder(
            system_extra_fn=lambda: ("system/tools/view_image.md",)
        ).build("s", True, "新消息", [], [])
        assert "view_image" in with_fn[0]["content"]
        assert "按需取原图" in with_fn[0]["content"]
        # 附加块排在静态块（moments）之后
        assert with_fn[0]["content"].find("## moments") < \
            with_fn[0]["content"].find("## view_image")


# ================================================================== 附件段
class _ImgMsg:
    def __init__(self, sender="叮咚", kind="image", img_idx=3,
                 content_type="image", full_path="", thumb_path="",
                 media_path="", crop_path=""):
        self.sender = sender
        self.kind = kind
        self.img_idx = img_idx
        self.content_type = content_type
        self.full_path = full_path
        self.thumb_path = thumb_path
        self.media_path = media_path
        self.crop_path = crop_path


class TestSmallThumbHint:
    def _img(self, tmp_path, name, w, h):
        p = str(tmp_path / name)
        cv2.imwrite(p, np.full((h, w, 3), 128, dtype=np.uint8))
        return p

    def test_full_path_preferred_no_hint(self, tmp_path):
        full = self._img(tmp_path, "full.jpg", 400, 300)
        thumb = self._img(tmp_path, "thumb.jpg", 100, 80)
        m = _ImgMsg(full_path=full, thumb_path=thumb)
        _, images = me.collect_media([], [m])
        assert images[0][0] == full            # 有原图用原图
        assert me.SMALL_THUMB_HINT not in images[0][1]

    def test_small_thumb_gets_hint(self, tmp_path):
        thumb = self._img(tmp_path, "small.jpg", 100, 80)   # 长边 100 < 150
        m = _ImgMsg(thumb_path=thumb)
        _, images = me.collect_media([], [m])
        assert images[0][0] == thumb
        assert images[0][1].endswith(me.SMALL_THUMB_HINT)

    def test_large_thumb_no_hint(self, tmp_path):
        thumb = self._img(tmp_path, "large.jpg", 200, 100)  # 长边 200 ≥ 150
        m = _ImgMsg(thumb_path=thumb)
        _, images = me.collect_media([], [m])
        assert me.SMALL_THUMB_HINT not in images[0][1]

    def test_hint_toggle_off(self, tmp_path):
        thumb = self._img(tmp_path, "small.jpg", 100, 80)
        m = _ImgMsg(thumb_path=thumb)
        _, images = me.collect_media([], [m], small_thumb_hint=False)
        assert me.SMALL_THUMB_HINT not in images[0][1]

    def test_legacy_rows_not_flagged(self, tmp_path):
        """legacy 行（无 thumb_path）不该被当缩略图加提示。"""
        media = self._img(tmp_path, "media.jpg", 80, 60)
        m = _ImgMsg(media_path=media, thumb_path="")
        _, images = me.collect_media([], [m])
        assert images[0][0] == media
        assert me.SMALL_THUMB_HINT not in images[0][1]

    def test_enrich_runtime_toggle(self, tmp_path):
        thumb = self._img(tmp_path, "small.jpg", 100, 80)
        m = _ImgMsg(thumb_path=thumb)
        rt = lambda k, d=None: {"prompt_small_thumb_hint": False}.get(k, d)
        _, images = me.enrich([], [m], rt)
        assert me.SMALL_THUMB_HINT not in images[0][1]
