# -*- coding: utf-8 -*-
"""tests/test_system_extra_block.py — 能力附加 system 块的兼容不变量。

背景（2026-09-09）：`view_image` 的说明文档一度被写进静态装配清单
`config/prompts/order.txt`，导致 **ocrcv 旧链路的 system prompt 也变了**，
`scripts/compat_check_ocrcv_prompt.py` 11/11 用例逐字节对拍失败。

不变量（本文件就是它的回归防线）：
1. `system_blocks()`（不传 extra）与历史装配**逐块一致**；
2. 附加块只经 `extra=` 出现，且排在静态块之后；
3. 附加块文件缺失/为空时不留下空块；
4. `order.txt` 里**不得**出现 `system/tools/view_image.md`（否则旧链路又变）。
"""

import os

import pytest

from src.decision.prompt.library import PromptLibrary

PROMPTS_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "config", "prompts")
VIEW_DOC = "system/tools/view_image.md"


def test_legacy_blocks_unchanged_without_extra():
    lib = PromptLibrary()
    base = lib.system_blocks(persona="P")
    assert lib.system_blocks(extra=(), persona="P") == base
    assert lib.system_blocks(extra=None, persona="P") == base


def test_order_txt_has_no_capability_block():
    lib = PromptLibrary()
    assert VIEW_DOC not in lib.order(), \
        "能力附加块不得写进静态 order.txt（会改 ocrcv 旧 prompt）"


def test_extra_block_appended_last():
    lib = PromptLibrary()
    if not os.path.exists(os.path.join(PROMPTS_DIR, VIEW_DOC)):
        pytest.skip("view_image.md 未落地（包 B 未完成）")
    base = lib.system_blocks(persona="P")
    with_extra = lib.system_blocks(extra=(VIEW_DOC,), persona="P")
    assert len(with_extra) == len(base) + 1
    assert with_extra[:-1] == base, "附加块必须排在静态块之后，且不动前面"
    assert "view_image" in with_extra[-1]


def test_missing_extra_block_adds_nothing():
    lib = PromptLibrary()
    base = lib.system_blocks(persona="P")
    assert lib.system_blocks(
        extra=("system/tools/__nope__.md",), persona="P") == base


def test_tools_md_does_not_list_view_image():
    """tools.md 里不得出现 view_image 条目（它随能力块一起出现）。"""
    lib = PromptLibrary()
    tools = lib.render("system/tools.md", persona="P")
    assert "view_image" not in tools


# ---------------------------------------------------------------- 外部权威来源
def _builder(extra_fn):
    from src.decision.prompt.builder import ContextBuilder
    return ContextBuilder(system_extra_fn=extra_fn)


def _system_text(builder, **kw):
    return builder.build("s", True, "新消息", [], [], **kw)[0]["content"]


def test_injected_fn_wins_over_dbchain_default():
    """注入的 system_extra_fn 是权威：返回空 → 即使 dbchain 也不注入。"""
    b = _builder(lambda: ())
    assert "view_image" not in _system_text(b, talker="1000@chatroom")


def test_injected_fn_can_add_block_without_dbchain_rows():
    """能力已接线（返回块）→ 即使没有 dbchain 行也注入。"""
    b = _builder(lambda: (VIEW_DOC,))
    assert "view_image" in _system_text(b)


def test_failing_fn_does_not_break_build():
    def _boom():
        raise RuntimeError("probe failed")
    b = _builder(_boom)
    assert "view_image" not in _system_text(b, talker="1000@chatroom")
