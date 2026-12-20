# -*- coding: utf-8 -*-
"""test_wxgf.py — 微信原图容器（wxgf/HEVC）解码器回归。

用合成样本自证（不依赖设备、不依赖仓库二进制 fixture）：
  1) cv2 造图 → ffmpeg 编 HEVC → 前置 32 字节 wxgf 头 → 解码 → 尺寸一致
  2) magic/偏移识别、非 wxgf 直通、坏 payload 降级返回 ""
ffmpeg 或 libx265 缺失时相关用例 skip（解码器本身仍返回 ""，不抛异常）。
"""

import os
import shutil
import subprocess
import sys

import pytest

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

cv2 = pytest.importorskip("cv2")
np = pytest.importorskip("numpy")

from src.shared.wxgf import (  # noqa: E402
    decode_wxgf_bytes, decode_wxgf_file, ffmpeg_available, ffmpeg_bin,
    hevc_offset, is_wxgf, is_wxgf_file)

# 实测容器头（点开图片后设备落盘的 image2/<md5>.jpg 前 32 字节）
_WXGF_HEAD = b"wxgf" + bytes.fromhex("130002010b01600000000000000000") + b"\x00" * 12


def _hevc_payload(w=64, h=48):
    """cv2 造图 → ffmpeg 编裸 HEVC；ffmpeg/libx265 不可用返回 None。"""
    if not ffmpeg_available():
        return None
    png, hevc = "/tmp/_wxgf_t.png", "/tmp/_wxgf_t.hevc"
    img = np.zeros((h, w, 3), np.uint8)
    img[:, :] = (30, 120, 200)
    cv2.rectangle(img, (8, 8), (w - 8, h - 8), (255, 255, 255), -1)
    if not cv2.imwrite(png, img):
        return None
    p = subprocess.run(
        [ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-i", png,
         "-c:v", "libx265", "-x265-params", "log-level=error",
         "-f", "hevc", "-y", hevc], capture_output=True, timeout=60)
    if p.returncode != 0 or not os.path.exists(hevc):
        return None
    with open(hevc, "rb") as f:
        return f.read()


class TestWxgfDetect:
    def test_is_wxgf(self):
        assert is_wxgf(_WXGF_HEAD + b"payload")
        assert not is_wxgf(b"\xff\xd8\xff\xe0jpeg")
        assert not is_wxgf(b"")

    def test_hevc_offset(self):
        data = _WXGF_HEAD + b"\x00\x00\x00\x01" + b"\x40" * 10
        assert hevc_offset(data) == len(_WXGF_HEAD)
        assert hevc_offset(b"\xff\xd8\xff" + b"\x00" * 64) == -1
        # 三字节起始码兜底（头里不能出现 00000001 序列，否则优先命中四字节）
        d3 = b"wxgf" + b"\xaa" * 8 + b"\x00\x00\x01" + b"\x40" * 4
        assert hevc_offset(d3) == 12

    def test_is_wxgf_file(self, tmp_path):
        p = tmp_path / "a.jpg"
        p.write_bytes(_WXGF_HEAD + b"x")
        assert is_wxgf_file(str(p))
        assert not is_wxgf_file(str(tmp_path / "missing.jpg"))


class TestWxgfDecode:
    def test_roundtrip(self, tmp_path):
        payload = _hevc_payload(64, 48)
        if payload is None:
            pytest.skip("ffmpeg/libx265 不可用")
        src = tmp_path / "orig.jpg"          # 真实设备里原图就叫 *.jpg
        src.write_bytes(_WXGF_HEAD + payload)
        out = decode_wxgf_file(str(src))
        assert out and os.path.exists(out)
        im = cv2.imread(out)
        assert im is not None and im.shape[:2] == (48, 64)
        # 源文件不被改动、默认输出与源同目录
        assert src.read_bytes()[:4] == b"wxgf"
        assert os.path.dirname(out) == str(tmp_path)
        # 幂等：二次调用复用同一输出
        assert decode_wxgf_file(str(src)) == out

    def test_non_wxgf_returns_empty(self, tmp_path):
        p = tmp_path / "plain.jpg"
        img = np.zeros((10, 10, 3), np.uint8)
        cv2.imwrite(str(p), img)
        assert decode_wxgf_file(str(p)) == ""

    def test_bad_payload_returns_empty(self, tmp_path):
        if not ffmpeg_available():
            pytest.skip("ffmpeg 不可用")
        src = tmp_path / "bad.jpg"
        src.write_bytes(_WXGF_HEAD + b"\x00" * 64)
        assert decode_wxgf_file(str(src)) == ""

    def test_missing_file_returns_empty(self, tmp_path):
        assert decode_wxgf_file(str(tmp_path / "nope.jpg")) == ""

    def test_bytes_api(self, tmp_path):
        payload = _hevc_payload(32, 32)
        if payload is None:
            pytest.skip("ffmpeg/libx265 不可用")
        out = decode_wxgf_bytes(_WXGF_HEAD + payload,
                                str(tmp_path / "b.jpg"))
        assert out and cv2.imread(out) is not None
