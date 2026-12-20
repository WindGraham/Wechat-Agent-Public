# -*- coding: utf-8 -*-
"""wxgf.py — 微信原图容器（wxgf / HEVC）解码。

背景（2026-09-09 真机实测）：点开微信图片后，设备侧落盘的"原图"是
`image2/<m[0:2]>/<m[2:4]>/<md5>.jpg`，其 magic 是 `wxgf`（不是 JPEG），
视觉模型读不了。容器结构实测：

    偏移 0   : b"wxgf"
    偏移 4..31: 容器头（含版本/尺寸等元数据，实测 32 字节）
    偏移 32+ : 裸 HEVC 码流（Annex-B / 4 字节起始码）

`ffmpeg -f hevc -i <payload> -frames:v 1` 可解出完整分辨率图像
（实测 1080x2440 原图 → 117KB JPEG，PIL/cv2 均可读）。

本模块只做"容器 → 可读 JPEG"，不依赖设备：
- 不改变源文件；输出到调用方指定路径（默认源文件同目录 `*.decoded.jpg`）
- ffmpeg 缺失 / 解码失败 / 超时 → 返回 ""，只记 warning，绝不抛异常
  （调用方自行决定降级：保留 raw 路径 + fetch_status 标记）
- 环境变量：`WECHAT_WXGF_FFMPEG`（默认 "ffmpeg"）、
  `WECHAT_WXGF_TIMEOUT`（默认 20 秒）
"""

import logging
import os
import shutil
import subprocess
import tempfile

log = logging.getLogger("shared.wxgf")

MAGIC = b"wxgf"
HEADER_MAX = 4096          # 头长度上限（扫描起始码用）
DEFAULT_TIMEOUT = 20.0


def ffmpeg_bin() -> str:
    """ffmpeg 可执行文件路径（env 覆盖优先；找不到返回 ""）。"""
    exe = os.environ.get("WECHAT_WXGF_FFMPEG", "ffmpeg") or "ffmpeg"
    if os.path.sep in exe:
        return exe if os.path.exists(exe) else ""
    return shutil.which(exe) or ""


def ffmpeg_available() -> bool:
    return bool(ffmpeg_bin())


def is_wxgf(data: bytes) -> bool:
    """bytes 是否为 wxgf 容器（只看 magic）。"""
    return bool(data) and data[:4] == MAGIC


def is_wxgf_file(path: str) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(4) == MAGIC
    except OSError:
        return False


def hevc_offset(data: bytes) -> int:
    """wxgf 容器内 HEVC 码流起始偏移；找不到返回 -1。

    优先扫 4 字节起始码 `00 00 00 01`（实测偏移 32）；退化接受 3 字节
    `00 00 01`（部分版本）。只扫头部 HEADER_MAX 字节，避免把图像数据里的
    偶然字节序列当成起始码。
    """
    if not is_wxgf(data):
        return -1
    head = data[:HEADER_MAX]
    i = head.find(b"\x00\x00\x00\x01", 4)
    if i >= 0:
        return i
    i = head.find(b"\x00\x00\x01", 4)
    return i if i >= 0 else -1


def _run_ffmpeg(payload: bytes, dst_path: str, timeout_s: float) -> bool:
    """裸 HEVC → JPEG（stdin 管道，不落中间文件）。成功且文件非空返回 True。"""
    exe = ffmpeg_bin()
    if not exe:
        log.warning("wxgf 解码跳过：找不到 ffmpeg（可用 WECHAT_WXGF_FFMPEG 指定）")
        return False
    cmd = [exe, "-hide_banner", "-loglevel", "error", "-f", "hevc",
           "-i", "pipe:0", "-frames:v", "1", "-f", "image2", "-y", dst_path]
    try:
        p = subprocess.run(cmd, input=payload, capture_output=True,
                           timeout=timeout_s)
    except subprocess.TimeoutExpired:
        log.warning("wxgf 解码超时（%.1fs）: %s", timeout_s, dst_path)
        return False
    except OSError:
        log.exception("wxgf 解码无法启动 ffmpeg")
        return False
    if p.returncode != 0:
        log.warning("wxgf 解码失败 rc=%d: %s", p.returncode,
                    (p.stderr or b"")[-200:].decode("utf-8", "replace"))
        return False
    try:
        if os.path.getsize(dst_path) <= 0:
            log.warning("wxgf 解码输出为空: %s", dst_path)
            return False
    except OSError:
        return False
    return True


def default_dst(src_path: str) -> str:
    """默认输出路径：`<src>.decoded.jpg`（与源文件同目录，便于相对路径复用）。"""
    return src_path + ".decoded.jpg"


def decode_wxgf_bytes(data: bytes, dst_path: str,
                      timeout_s: float = DEFAULT_TIMEOUT) -> str:
    """wxgf bytes → JPEG 文件；成功返回 dst_path，失败返回 ""。"""
    off = hevc_offset(data)
    if off < 0:
        log.info("wxgf 解码跳过：容器内未找到 HEVC 起始码（len=%d）", len(data or b""))
        return ""
    if not dst_path:
        return ""
    os.makedirs(os.path.dirname(os.path.abspath(dst_path)), exist_ok=True)
    if not _run_ffmpeg(data[off:], dst_path, timeout_s):
        return ""
    return dst_path


def decode_wxgf_file(src_path: str, dst_path: str = "",
                     timeout_s: float = DEFAULT_TIMEOUT) -> str:
    """wxgf 文件 → 可读 JPEG 路径；非 wxgf / 解码失败返回 ""。

    - 非 wxgf（普通 JPEG/PNG）直接返回 ""，调用方无需改路径
    - 默认输出 `<src>.decoded.jpg`（**不覆盖源文件**，raw 始终留存）
    - 幂等：目标已存在且非空直接复用
    """
    if not src_path or not os.path.exists(src_path):
        return ""
    dst_path = dst_path or default_dst(src_path)
    if os.path.exists(dst_path) and os.path.getsize(dst_path) > 0:
        return dst_path
    try:
        with open(src_path, "rb") as f:
            data = f.read()
    except OSError:
        log.exception("wxgf 读取失败: %s", src_path)
        return ""
    if not is_wxgf(data):
        return ""
    return decode_wxgf_bytes(data, dst_path, timeout_s=timeout_s)
