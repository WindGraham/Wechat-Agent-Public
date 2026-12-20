# -*- coding: utf-8 -*-
"""tests/test_quote_menu_robust.py — 长按菜单识别鲁棒性（2026-09-09 事故）。

现场：引用某条消息时长按后 OCR 只认出 4~5 个标签（严格阈值 6 判死），
`quote_reply` 一次判定失败就返回，**菜单留在屏上变 PopupWindow** → 之后
"微信不在前台"判定连挂、agent back/重进会话空转 5 分钟，一条都没发出去。

修法：
  1. 长按**一次**，之后最多 3 轮截屏识别（等 0.45~1.2s 再看）；
  2. 第一轮严格（>=6 标签），后续轮放宽到 4 标签；
  3. 最终仍识别不到 → 收现场（中性点/BACK 关掉菜单）再失败；
  4. `_close_menu_if_open` 同样支持放宽识别 + 复验 + BACK 兜底。
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.interaction.ports.android.action import quote_reply as qr
from src.interaction.ports.android.device.random_touch import Rect


def _items(labels, cy0=600, gap=150):
    """菜单标签 → OCR items（同一行，均匀分布）。"""
    out = []
    for i, lab in enumerate(labels):
        out.append({"text": lab, "cx": 120 + i * gap, "cy": cy0, "h": 44,
                    "x0": 100 + i * gap, "y0": cy0 - 22,
                    "x1": 140 + i * gap, "y1": cy0 + 22})
    return out


_FULL = ("复制", "转发", "收藏", "删除", "多选", "引用", "提醒", "翻译", "搜一搜")
_FIVE = ("复制", "转发", "收藏", "删除", "引用")


class _Dev:
    def __init__(self, frames):
        """frames: 每次 capture_bytes 返回一组 OCR items。"""
        self._frames = list(frames)
        self.long_presses = []
        self.taps = []
        self.backs = 0

    def capture_bytes(self):
        import numpy as np
        return np.zeros((2340, 1080, 3), np.uint8)

    def long_press_rect(self, rect, **kw):
        self.long_presses.append(rect)

    def tap_rect(self, rect, **kw):
        self.taps.append(rect)

    def back(self):
        self.backs += 1

    def wait_random(self, lo, hi):
        pass


def _ocr_from(frames):
    it = iter(frames)

    def _fn(_img):
        try:
            return next(it)
        except StopIteration:
            return []

    return _fn


def test_detect_menu_strict_vs_relaxed():
    img = object()
    assert qr.detect_longpress_menu(img, _items(_FULL)) is not None
    assert qr.detect_longpress_menu(img, _items(_FIVE)) is None, \
        "5 个标签过不了严格阈值"
    assert qr.detect_longpress_menu(img, _items(_FIVE), min_hits=4) is not None
    assert qr.detect_longpress_menu(img, _items(("复制", "转发"))) is None, \
        "2 个标签即便放宽也不能认"


def test_open_menu_retries_without_second_long_press():
    """第一轮没识别到 → 第二轮放宽命中；长按只发生一次。"""
    dev = _Dev([[], []])
    ocr = _ocr_from([[], _items(_FIVE)])
    menu, err = qr.open_longpress_menu(dev, Rect(300, 1600, 300, 100),
                                       ocr, time.sleep)
    assert menu is not None and "引用" in menu
    assert len(dev.long_presses) == 1, "重复长按会把菜单关掉"


def test_open_menu_returns_none_when_never_appears():
    """一直识别不到 → 返回 None；长按点会换位重试（0/-50/+50），最多 3 次。"""
    dev = _Dev([[], []])
    ocr = _ocr_from([])              # 永远空
    menu, err = qr.open_longpress_menu(dev, Rect(300, 1600, 300, 100),
                                       ocr, time.sleep, tries=2)
    assert menu is None and "未检测到菜单" in err
    assert 1 <= len(dev.long_presses) <= 3, dev.long_presses


def test_open_menu_survives_ocr_exception():
    """某轮 OCR 抛异常不放弃，下一轮命中。"""
    dev = _Dev([[], []])
    calls = {"n": 0}

    def ocr(_img):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("ocr boom")
        return _items(_FULL)

    menu, err = qr.open_longpress_menu(dev, Rect(300, 1600, 300, 100),
                                       ocr, time.sleep)
    assert menu is not None


def test_close_menu_uses_relaxed_and_back():
    """残留菜单：放宽识别 → 中性点 → 复验仍开 → BACK。"""
    dev = _Dev([None, None, None])
    # 第 1 次识别（中性点前）：5 标签 → 放宽命中
    # 第 2 次识别（中性点后）：仍 5 标签 → 复验仍开
    # 第 3 次识别（BACK 后）：空 → 关掉了
    ocr = _ocr_from([_items(_FIVE), _items(_FIVE), []])
    assert qr._close_menu_if_open(dev, ocr) is True
    assert dev.taps, "应点菜单外中性点"
    assert dev.backs == 1, "复验仍开着要 BACK 兜底"


def test_quote_reply_closes_menu_when_detect_fails():
    """三轮都没识别到 → 收现场（识别到残留菜单就点掉）后再失败。"""
    dev = _Dev([])
    # 重试 3 轮都空 → 收现场第 1 次识别到 5 标签（放宽）→ 点中性点 → 复验空
    # 3 个长按点 × 3 轮识别都空（9 次），第 10 次是收现场时的识别 → 命中 5 标签
    ocr = _ocr_from([[], [], [], [], [], [], [], [], [], _items(_FIVE), []])
    r = qr.quote_reply(dev, match_text="随便一句", reply_text="回复",
                       ocr_fn=ocr, sleep_fn=time.sleep,
                       target_rect=Rect(300, 1600, 300, 100))
    assert r["ok"] is False and r["step"] == "detect_menu"
    assert 1 <= len(dev.long_presses) <= 3, dev.long_presses
    assert dev.taps, "失败前必须尝试收掉残留菜单"


def test_quote_reply_proceeds_when_relaxed_detects():
    """严格阈值未中、放宽命中 → 继续走引用流程（不再一次判死）。"""
    dev = _Dev([])
    ocr = _ocr_from([[], _items(_FIVE)])
    r = qr.quote_reply(dev, match_text="随便一句", reply_text="回复",
                       ocr_fn=ocr, sleep_fn=time.sleep,
                       target_rect=Rect(300, 1600, 300, 100))
    assert r["step"] != "detect_menu", r
