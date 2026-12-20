# -*- coding: utf-8 -*-
"""test_locate_media_blocks.py — P0-A 图片气泡几何定位单测（合成图，不碰真机）。

覆盖（WORKPACK_20260909 §A.5.1）：
- segment_content_blocks：分割、y 升序、深浅两种背景、比背景更暗的块；
- pick_media_blocks：头像排除 / 文字气泡（slicer/OCR）排除 / 极端比例 /
  partial 贴边块排除；
- locate_image_bubble：比例筛选、唯一候选直取（模板分不当门槛）、
  并列返回 None、比例全不匹配返回 None、比例未知退化到模板分。

全部用 numpy 合成屏幕，不依赖真机 / 真实 OCR / chat_slicer。
"""
import os
import sys

import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.interaction.dbchain.locate import (
    DbLocator,
    LocateTarget,
    pick_media_blocks,
    segment_content_blocks,
)

# 与 LC 标定一致（OnePlus 6T 1080x2340，深色模式）
W, H = 1080, 2340
Y0, Y1 = 200, 2110


def _make_screen(bg=18, blocks=()):
    """合成屏幕：bg 为灰度（int）或 RGB 三元组；blocks=[(x,y,w,h,color), ...]。"""
    bgv = bg if isinstance(bg, tuple) else (bg, bg, bg)
    img = np.full((H, W, 3), bgv, dtype=np.uint8)
    for (x, y, w, h, color) in blocks:
        img[y:y + h, x:x + w] = color
    return img


def _mk_target(img_w=0, img_h=0, thumb_md5=""):
    return LocateTarget(
        wx_msg_id=1, msg_svr_id=1, kind="image", exact_content="",
        sender_display="", create_time=0, thumb_md5=thumb_md5,
        msgs_from_bottom=0, est_screens=0.0, img_w=img_w, img_h=img_h)


def _iou(a, b):
    ax0, ay0, aw, ah = a
    bx0, by0, bw, bh = b
    ix0, iy0 = max(ax0, bx0), max(ay0, by0)
    ix1, iy1 = min(ax0 + aw, bx0 + bw), min(ay0 + ah, by0 + bh)
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    inter = float((ix1 - ix0) * (iy1 - iy0))
    return inter / float(aw * ah + bw * bh - inter)


@pytest.fixture
def locator():
    return DbLocator(None, None, lambda: "",
                     account_dir="YOUR_ACCOUNT_MD5_DIR")


# ---------------------------------------------------------------- 分割
def test_segment_finds_and_sorts_blocks():
    """深色背景两个块 → 按 y 升序返回，rect/aspect 正确。"""
    img = _make_screen(18, [
        (170, 800, 300, 200, (200, 120, 40)),      # aspect 1.5
        (170, 300, 240, 160, (40, 180, 180)),      # aspect 1.5
    ])
    blocks = segment_content_blocks(img)
    assert len(blocks) == 2
    assert [b["y"] for b in blocks] == [300, 800]
    assert [b["rect"] for b in blocks] == [[170, 300, 240, 160],
                                           [170, 800, 300, 200]]
    assert blocks[0]["aspect"] == pytest.approx(1.5, abs=1e-3)


def test_segment_detects_block_darker_than_background():
    """比背景更暗的块也必须被 absdiff 双向差检出（不能用 slicer 单向判据）。"""
    img = _make_screen(91, [(170, 600, 269, 540, (46, 46, 46))])
    blocks = segment_content_blocks(img)
    assert any(b["rect"] == [170, 600, 269, 540] for b in blocks)


def test_segment_light_background():
    """浅色背景（浅色模式）也能分割出暗块。"""
    img = _make_screen(230, [(170, 600, 269, 540, (60, 60, 60))])
    blocks = segment_content_blocks(img)
    assert any(b["rect"] == [170, 600, 269, 540] for b in blocks)


def test_segment_marks_partial_touching_edge():
    """顶部被屏幕切断的块 touches_edge=True（局部坐标 y==0）。"""
    img = _make_screen(18, [(0, Y0, W, 120, (200, 200, 200))])
    blocks = segment_content_blocks(img)
    assert len(blocks) == 1
    assert blocks[0]["touches_edge"] is True


def test_segment_min_side_filters_tiny_blocks():
    """小于 min_side 的块被过滤。"""
    img = _make_screen(18, [(500, 500, 40, 40, (200, 200, 200)),
                            (170, 800, 200, 150, (120, 60, 200))])
    blocks = segment_content_blocks(img)
    assert len(blocks) == 1
    assert blocks[0]["rect"][:2] == [170, 800]


# ---------------------------------------------------------------- pick_media_blocks
def test_pick_excludes_left_and_right_avatar():
    """左右两列头像（108 正方形贴边）被排除，图片块保留。"""
    img = _make_screen(18, [
        (32, 400, 108, 108, (90, 90, 90)),       # 左头像
        (940, 400, 108, 108, (90, 90, 90)),      # 右头像
        (170, 800, 269, 540, (150, 60, 40)),     # 图片 0.498
    ])
    blocks = segment_content_blocks(img)
    kept = pick_media_blocks(blocks)
    rects = [b["rect"] for b in kept]
    assert [170, 800, 269, 540] in rects
    assert [32, 400, 108, 108] not in rects
    assert [940, 400, 108, 108] not in rects


def test_pick_excludes_extreme_aspect():
    """宽扁文字块（aspect>6）被排除。"""
    img = _make_screen(18, [
        (32, 400, 784, 108, (100, 100, 100)),     # aspect 7.26
        (170, 800, 269, 540, (150, 60, 40)),
    ])
    kept = pick_media_blocks(segment_content_blocks(img))
    assert [b["rect"] for b in kept] == [[170, 800, 269, 540]]


def test_pick_excludes_partial_top_block():
    """满宽贴边块（被切断的消息）被排除；非满宽贴边块保留。"""
    img = _make_screen(18, [
        (170, Y0, 269, 540, (150, 60, 40)),         # 窄块贴顶 → 保留
        (0, 1990, W, 120, (120, 120, 120)),         # 满宽贴底 → 排除
    ])
    blocks = segment_content_blocks(img)
    # 满宽贴底块 touches_edge；窄贴顶块也 touches_edge，但宽度不足不算 partial
    assert any(b["rect"][0] == 0 and b["rect"][2] == W for b in blocks)
    kept = pick_media_blocks(blocks)
    assert [b["rect"] for b in kept] == [[170, Y0, 269, 540]]


def test_pick_excludes_slicer_text_overlap():
    """与 slicer 文字气泡 IoU>0.5 的块被排除。"""
    img = _make_screen(18, [(170, 800, 269, 540, (150, 60, 40))])
    blocks = segment_content_blocks(img)
    sliced = {"messages": [
        {"content_type": "text", "bubble_rect": [170, 800, 269, 540],
         "y": 800}]}
    assert pick_media_blocks(blocks, sliced=sliced) == []
    # image 段不算文字块，不排除
    sliced_img = {"messages": [
        {"content_type": "image", "bubble_rect": [170, 800, 269, 540],
         "y": 800}]}
    assert len(pick_media_blocks(blocks, sliced=sliced_img)) == 1


def test_pick_excludes_ocr_text_overlap():
    """宽扁目标（ta>=1.4）+ 与 OCR 文字行重叠超阈值（0.11）的块被排除。"""
    img = _make_screen(18, [(170, 800, 269, 540, (150, 60, 40))])
    blocks = segment_content_blocks(img)
    ocr = [{"text": "很长的一段文字", "box": (170, 800, 439, 1340)}]
    assert pick_media_blocks(blocks, ocr_items=ocr, target_aspect=2.0) == []


def test_ocr_overlap_threshold_boundary():
    """OCR 重叠阈值 0.11：0.085（图内含字）保留，0.133（文字气泡）排除。"""
    from src.interaction.dbchain.locate import _ocr_overlap_ratio, _OCR_OVERLAP_MAX
    img = _make_screen(18, [(170, 800, 269, 540, (150, 60, 40))])
    blocks = segment_content_blocks(img)
    rect = blocks[0]["rect"]          # 面积 269*540 = 145260
    # 高度 46px → 269*46/145260 ≈ 0.085；高度 72px → 269*72/145260 ≈ 0.133
    lo = [{"text": "字", "box": (170, 800, 439, 846)}]
    hi = [{"text": "字", "box": (170, 800, 439, 872)}]
    assert _OCR_OVERLAP_MAX == 0.11
    assert _ocr_overlap_ratio(rect, lo) == pytest.approx(0.085, abs=0.01)
    assert _ocr_overlap_ratio(rect, hi) == pytest.approx(0.133, abs=0.01)
    # 宽扁目标：带字图片（0.085）保留；文字气泡（0.133）排除
    assert len(pick_media_blocks(blocks, ocr_items=lo, target_aspect=2.0)) == 1
    assert pick_media_blocks(blocks, ocr_items=hi, target_aspect=2.0) == []


def test_pick_no_hard_ocr_filter_for_portrait_target():
    """竖版/方形目标（ta<1.4）不硬过滤文字重叠——避免误杀"图里带字"的图。"""
    img = _make_screen(18, [(170, 800, 269, 540, (150, 60, 40))])
    blocks = segment_content_blocks(img)
    # 重叠 0.268（远超阈值，模拟 tong 方形表情包带字图）
    ocr = [{"text": "带字", "box": (170, 800, 439, 945)}]
    # 宽扁目标 → 硬过滤排除；竖版/方形目标 → 不硬过滤，保留
    assert pick_media_blocks(blocks, ocr_items=ocr, target_aspect=2.0) == []
    assert len(pick_media_blocks(blocks, ocr_items=ocr, target_aspect=1.0)) == 1


def test_pick_keeps_square_non_edge_image():
    """方形图不因 w==h 被误当表情包/头像排除：非边缘且尺寸大 → 保留。"""
    img = _make_screen(18, [(400, 800, 200, 200, (150, 60, 40))])
    kept = pick_media_blocks(segment_content_blocks(img))
    assert [b["rect"] for b in kept] == [[400, 800, 200, 200]]


# ---------------------------------------------------------------- locate_image_bubble
def test_locate_unique_candidate_direct_pick(locator):
    """比例筛选后唯一候选 → 直接采用，模板分绝不当门槛。"""
    img = _make_screen(18, [
        (32, 400, 108, 108, (90, 90, 90)),        # 头像
        (170, 800, 269, 540, (150, 60, 40)),      # 目标图（0.498）
    ])
    # 缩略图用纯色 dummy（与目标图完全不同）→ 模板分必然很低，
    # 但唯一候选仍被直接采用（关键行为变更）
    dummy = np.full((100, 100, 3), 128, np.uint8)
    hit = locator.locate_image_bubble(
        _mk_target(img_w=105, img_h=210), img, thumb_img=dummy)
    assert hit is not None
    assert _iou(hit["rect"], [170, 800, 269, 540]) > 0.6
    assert hit["method"] == "geom_aspect_order"
    assert hit["picked_reason"] == "唯一比例候选"
    assert hit["candidates"] == 1
    assert hit["aspect"] == pytest.approx(0.498, abs=0.01)
    assert hit["aspect_target"] == pytest.approx(0.5, abs=0.01)


def test_locate_aspect_no_match_returns_none(locator):
    """负例：DB 比例与屏上任何块都不符 → None（不误点）。"""
    img = _make_screen(18, [(170, 800, 269, 540, (150, 60, 40))])  # 0.498
    dummy = np.full((100, 100, 3), 128, np.uint8)
    assert locator.locate_image_bubble(
        _mk_target(img_w=300, img_h=100), img, thumb_img=dummy) is None  # 3.0


def test_locate_aspect_tolerance_env_override(locator, monkeypatch):
    """WECHAT_IMG_ASPECT_TOL 覆盖默认容差；过窄容差会漏掉近比例块。"""
    img = _make_screen(18, [(170, 800, 269, 540, (150, 60, 40))])  # 0.498
    dummy = np.full((100, 100, 3), 128, np.uint8)
    # 默认容差 0.28：0.498 vs 0.5 → 命中
    assert locator.locate_image_bubble(
        _mk_target(img_w=105, img_h=210), img, thumb_img=dummy) is not None
    # 收紧到 0.01：0.498 vs 0.5 的 |log| ≈ 0.004 仍在容差内，仍命中
    monkeypatch.setenv("WECHAT_IMG_ASPECT_TOL", "0.01")
    assert locator.locate_image_bubble(
        _mk_target(img_w=105, img_h=210), img, thumb_img=dummy) is not None
    # 比例明显不符（0.498 vs 0.6 → |log| ≈ 0.186 > 0.01）→ None
    assert locator.locate_image_bubble(
        _mk_target(img_w=120, img_h=200), img, thumb_img=dummy) is None


def test_locate_tie_returns_none(locator):
    """两个同比例、同内容的候选 → 比例并列且模板分并列 → None（宁缺毋滥）。"""
    img = _make_screen(18, [
        (170, 400, 200, 200, (150, 60, 40)),
        (170, 900, 200, 200, (150, 60, 40)),      # 与上一个完全一样
    ])
    dummy = np.full((100, 100, 3), 128, np.uint8)
    assert locator.locate_image_bubble(
        _mk_target(img_w=200, img_h=200), img, thumb_img=dummy) is None


def test_locate_closest_aspect_wins(locator):
    """多个候选：比例最接近者胜出。"""
    img = _make_screen(18, [
        (170, 400, 200, 160, (150, 60, 40)),      # 1.25
        (170, 900, 200, 200, (40, 150, 200)),     # 1.0  ← 目标
    ])
    dummy = np.full((100, 100, 3), 128, np.uint8)
    hit = locator.locate_image_bubble(
        _mk_target(img_w=200, img_h=200), img, thumb_img=dummy)
    assert hit is not None
    assert _iou(hit["rect"], [170, 900, 200, 200]) > 0.6
    assert hit["picked_reason"] == "比例最接近"


def test_locate_aspect_unknown_degrades_to_template(locator):
    """比例未知（img_w/img_h=0）→ 退化为顺序+模板分（method 保持旧标识）。"""
    img = _make_screen(18, [
        (170, 400, 200, 160, (150, 60, 40)),
        (170, 900, 200, 200, (40, 150, 200)),
    ])
    # 缩略图与第一块内容一致 → 模板分命中第一块
    thumb = np.full((200, 160, 3), (150, 60, 40), np.uint8)
    hit = locator.locate_image_bubble(
        _mk_target(img_w=0, img_h=0), img, thumb_img=thumb, threshold=0.5)
    assert hit is not None
    assert hit["method"].startswith("thumb_template")
    assert _iou(hit["rect"], [170, 400, 200, 160]) > 0.6


def test_locate_fallback_when_segmentation_empty(locator, monkeypatch):
    """分割为空时兜底走 slicer 候选，返回值带 fallback=1。"""
    img = _make_screen(18, [(170, 800, 300, 200, (150, 60, 40))])
    thumb = np.full((300, 200, 3), (150, 60, 40), np.uint8)
    # 强制分割返回空，模拟分割失败
    monkeypatch.setattr("src.interaction.dbchain.locate.segment_content_blocks",
                        lambda *_a, **_k: [])
    hit = locator.locate_image_bubble(
        _mk_target(img_w=0, img_h=0), img, thumb_img=thumb,
        slicer_fn=lambda _im: {"messages": [
            {"content_type": "image", "bubble_rect": [170, 800, 300, 200],
             "y": 800}]})
    assert hit is not None
    assert hit["fallback"] == 1
    assert _iou(hit["rect"], [170, 800, 300, 200]) > 0.6


def test_locate_conservative_without_ocr_text_band(locator):
    """OCR 不可用且目标比例落在文字可伪装区(>=1.45) → 保守放弃（宁缺毋滥）。"""
    img = _make_screen(18, [
        (32, 400, 108, 108, (90, 90, 90)),        # 头像
        (170, 800, 400, 200, (150, 60, 40)),      # 目标图 aspect 2.0
    ])
    dummy = np.full((100, 100, 3), 128, np.uint8)
    # ocr_items=None（OCR 不可用）→ aspect 2.0 >= 1.45 → 保守 None
    assert locator.locate_image_bubble(
        _mk_target(img_w=400, img_h=200), img, thumb_img=dummy) is None
    # ocr_items=[]（OCR 跑完无字）→ 文字排除可用 → 唯一候选直取
    hit = locator.locate_image_bubble(
        _mk_target(img_w=400, img_h=200), img, thumb_img=dummy, ocr_items=[])
    assert hit is not None
    assert _iou(hit["rect"], [170, 800, 400, 200]) > 0.6


def test_locate_portrait_ok_without_ocr(locator):
    """OCR 不可用但目标为竖图（比例<1.45，文字气泡伪装不了）→ 正常直取。"""
    img = _make_screen(18, [
        (32, 400, 108, 108, (90, 90, 90)),        # 头像
        (170, 800, 269, 540, (150, 60, 40)),      # 目标图 aspect 0.498
    ])
    dummy = np.full((100, 100, 3), 128, np.uint8)
    hit = locator.locate_image_bubble(
        _mk_target(img_w=105, img_h=210), img, thumb_img=dummy)
    assert hit is not None
    assert _iou(hit["rect"], [170, 800, 269, 540]) > 0.6


def test_locate_square_target_with_text_inside_not_missed(locator):
    """方形目标 + 块内大量文字（重叠 1.0）→ 不硬过滤，仍命中（MISS→HIT）。

    复现主 agent 反例：tong 方形表情包带字 ovl=0.268，若无条件 ovl<0.11
    硬过滤会把它排除 → MISS。ta<1.4 时不做文字硬过滤。
    """
    img = _make_screen(18, [
        (32, 400, 108, 108, (90, 90, 90)),        # 头像
        (170, 800, 400, 400, (150, 60, 40)),      # 方形目标图（带字）
    ])
    dummy = np.full((100, 100, 3), 128, np.uint8)
    ocr = [{"text": "文字", "box": (170, 800, 570, 1200)}]  # 覆盖整块
    hit = locator.locate_image_bubble(
        _mk_target(img_w=400, img_h=400), img, thumb_img=dummy, ocr_items=ocr)
    assert hit is not None
    assert _iou(hit["rect"], [170, 800, 400, 400]) > 0.6
    assert hit["picked_reason"] == "唯一比例候选"


# ---------------------------------------------------------------- img_w/img_h 填充
def test_adb_target_fills_img_w_h(monkeypatch):
    """AgentDBLocator._adb_target 从 extra_json 的 w/h 填 img_w/img_h。"""
    import json
    from src.interaction.dbchain.locate import AgentDBLocator

    class _Row:
        def __init__(self, d):
            self._d = d

        def __getitem__(self, k):
            return self._d[k]

    loc = AgentDBLocator.__new__(AgentDBLocator)
    loc._identity = None
    loc._msgs_per_screen = 7
    monkeypatch.setattr(loc, "_rows", lambda sql, params=(): [{"n": 0}])
    monkeypatch.setattr(loc, "_session_is_group", lambda talker: True)
    row = _Row({"extra_json": json.dumps({"w": 322, "h": 432}),
                "text": "", "kind": "image", "wx_msg_id": 1, "msg_svr_id": 0,
                "sender_wxid": "", "sender_group_nick": "", "sender_remark": "",
                "sender_nickname": "", "is_mine": 0, "seq": 1, "ts": 0,
                "thumb_path": "", "img_idx": 1})
    t = loc._adb_target("t@chatroom", row)
    assert t.img_w == 322 and t.img_h == 432
