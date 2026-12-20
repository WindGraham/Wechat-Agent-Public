# -*- coding: utf-8 -*-
"""test_locate_fixture.py — P0-A 真实 fixture 回归（workspace/fixtures/media_locate）。

覆盖（WORKPACK_20260909 §A.5.2/A.5.3）：
- 真实截图（1080×2340）+ LocateTarget(img_w/img_h 取自 DB/ground-truth 比例）
  → locate_image_bubble 返回 rect 与已知 ground truth 的 IoU ≥ 0.6；
- 负例：给一个 DB 比例与屏上任何块都不符的目标 → 必须返回 None。

fixture 文件不存在 → 整模块 skip（真机/采样环境无 fixture 也不炸）。
"""
import os
import sys

import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.interaction.dbchain.locate import DbLocator, LocateTarget

FIX = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "workspace", "fixtures", "media_locate")
WS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                  "workspace")

# fixture → (img_w, img_h, 期望 rect)
# fh/tong 的 img_w/img_h 取自 AgentDB extra.w/h；tgk 取 ground-truth 气泡比例
# （DB 精确映射见报告说明——模板匹配不可靠，恰是本包根因 A.2 的印证）；
# 218/yousaobi 无 DB 行，按主 agent 口径构造「块比例的等比数」。
CASES = {
    "fh_chat.png": (322, 432, [509, 347, 401, 540]),
    "tong_chat.png__img": (105, 210, [170, 636, 269, 540]),
    "tong_chat.png__emoji": (210, 210, [170, 1682, 405, 405]),
    "tgk_20260901_s00.jpg": (356, 288, [170, 745, 356, 288]),
    "tgk_20260901_s01.jpg": (324, 366, [170, 1022, 324, 366]),
    "tgk_20260901_s04.jpg": (324, 366, [170, 1081, 324, 366]),
    "218_224637_s00.jpg": (356, 288, [170, 821, 356, 288]),
    "yousaobi_212149_s00.jpg": (394, 397, [170, 1306, 394, 397]),
}

# 缩略图（fh/tong 用真实 DB 落盘件；tgk 用真实 tgk 缩略图占位——模板分
# 在比例已知路径绝不当门槛，只作日志信号）
THUMBS = {
    "fh_chat.png": os.path.join(
        WS, "agentdb", "thumbs", "filehelper",
        "1_th_89e644b1345bfc6325f94f50e4819cae.jpg"),
    "tong_chat.png__img": os.path.join(
        WS, "agentdb", "thumbs", "wxid_friend0003",
        "1_th_23fde2c6384e0ec38c7f198aa95c7db5.jpg"),
    "tong_chat.png__emoji": os.path.join(
        WS, "agentdb", "thumbs", "wxid_friend0003",
        "2_th_f31ff71438be288c1d9ab3f77097cf98.jpg"),
    "tgk_20260901_s00.jpg": os.path.join(
        WS, "agentdb", "thumbs", "10000000003@chatroom",
        "404_th_1acde1aed67aeaa4f41a9f1e989aa7ea.jpg"),
    "tgk_20260901_s04.jpg": os.path.join(
        WS, "agentdb", "thumbs", "10000000003@chatroom",
        "368_th_ca985fa38504395a14dc4fc6160b736c.jpg"),
}

HAVE_FIXTURES = all(os.path.isfile(os.path.join(FIX, k.split("__")[0]))
                    for k in CASES)

pytestmark = pytest.mark.skipif(
    not HAVE_FIXTURES, reason="workspace/fixtures/media_locate 缺失")


def _read(path):
    import cv2
    return cv2.imread(path)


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


def _target(img_w, img_h):
    return LocateTarget(
        wx_msg_id=1, msg_svr_id=1, kind="image", exact_content="",
        sender_display="", create_time=0, thumb_md5="",
        msgs_from_bottom=0, est_screens=0.0, img_w=img_w, img_h=img_h)


@pytest.mark.parametrize("key", sorted(CASES))
def test_locate_fixture_rect_iou(key, locator):
    img_w, img_h, gt = CASES[key]
    shot_name = key.split("__")[0]
    screen = _read(os.path.join(FIX, shot_name))
    assert screen is not None, f"fixture 读不到 {shot_name}"
    # 有真实 DB 缩略图用真实件；无（218/yousaobi 无 DB 行）用 dummy——
    # 比例已知路径模板分绝不当门槛，只作日志信号。
    thumb = (_read(THUMBS[key])
             if key in THUMBS and os.path.isfile(THUMBS[key])
             else np.full((100, 100, 3), 128, np.uint8))
    hit = locator.locate_image_bubble(
        _target(img_w, img_h), screen, thumb_img=thumb)
    assert hit is not None, f"{key} 未定位到图片气泡（比例筛选后无候选）"
    assert _iou(hit["rect"], gt) >= 0.6, \
        f"{key} rect={hit['rect']} 期望 {gt} IoU={_iou(hit['rect'], gt):.3f}"
    assert hit["method"] == "geom_aspect_order"
    assert hit["aspect_target"] == pytest.approx(img_w / img_h, abs=0.01)


def test_locate_fixture_negative_returns_none(locator):
    """负例：给一个屏上任何块都不符的比例 → None。"""
    screen = _read(os.path.join(FIX, "fh_chat.png"))
    thumb = _read(THUMBS["fh_chat.png"]) if os.path.isfile(
        THUMBS["fh_chat.png"]) else None
    hit = locator.locate_image_bubble(
        _target(300, 100), screen, thumb_img=thumb)   # aspect 3.0，屏上无此块
    assert hit is None


@pytest.mark.parametrize("key,img_w,img_h", [
    ("218_224637_s00.jpg", 300, 100),        # 3.0，屏上无此块
    ("yousaobi_212149_s00.jpg", 105, 210),   # 0.5，屏上无此块
])
def test_locate_fixture_new_negative_returns_none(key, img_w, img_h, locator):
    """新 fixture 的比例不符负例：不误点。"""
    screen = _read(os.path.join(FIX, key))
    dummy = np.full((100, 100, 3), 128, np.uint8)
    assert locator.locate_image_bubble(
        _target(img_w, img_h), screen, thumb_img=dummy) is None
