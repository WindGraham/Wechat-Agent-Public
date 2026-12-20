# -*- coding: utf-8 -*-
"""stream_capture.py — 常驻流式抓屏（screenrecord H.264 → ffmpeg → 最新帧）。

为什么有它（2026-10-21 实测）：
  `adb exec-out screencap -p` 单帧要 ~1000ms，拆开看是
      抓 framebuffer raw 279ms + **手机端 PNG 编码 ~700ms** + USB 传输 25ms
  —— 瓶颈是设备端 zlib 压缩，不是传输。换 raw 传输反而更慢（28MB/745ms）。

  设备是 root（Magisk），`screenrecord` 对 shell 免授权，可长跑输出 H.264：
      4 秒静止画面 → 15 帧；单帧解码 ~20ms；1800x3900 全分辨率支持。
  于是把「每帧一次 screencap」换成「常驻流 + 只留最新帧」：
      屏幕静止 → 不产生帧 → 解码器空闲 → CPU≈0
      屏幕变化 → 1~2 个刷新周期内新帧到达（~30ms）
  capture() 直接返回内存里的最新帧，耗时 ~0ms（含拷贝 <10ms）。

实测 OCR 一致性：同一屏 PNG 截图 vs H.264 解帧，各跑一次全屏 OCR，
53 项 vs 51 项，完全一致 42 项，差异来自两次截图相隔数秒（消息数变化、
全角/半角冒号），**有损压缩对识别率无实质影响**。

设计要点：
- 两条子进程：adb(screenrecord) --h264--> ffmpeg --rawvideo(bgr24)--> 本进程
- 独立读线程按 frame_size 精确切帧，写进「最新帧」槽位 + 帧序号
- wait_new=True 时等到帧序号前进（拿到 tap/swipe 之后的真实新画面），
  超时返回现有帧并标记 stale，由调用方决定是否降级
- 任何异常都只标记 dead，绝不让上层崩：DeviceCtl 会回退 screencap
"""

import atexit
import logging
import os
import re
import shutil
import subprocess
import threading
import time

import numpy as np

log = logging.getLogger("interaction.stream_capture")

PROJECT_ROOT = os.path.abspath(os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "..", ".."))
ADB_PATH = os.path.join(PROJECT_ROOT, "tools", "platform-tools", "adb")
SERIAL = os.environ.get("WECHAT_SERIAL", "YOUR_DEVICE_SERIAL")

#: 目标码率。20M 对静态 UI 是无损，但**编码功耗**与设备续航直接相关：
#: 2026-10-21 实测设备全程"充电中 100%"却突然关机（PC USB 0.5A 供不上
#: 屏幕常亮 + 硬件编码），降到 8M 后码率余量仍远超静态 UI 需要。
DEFAULT_BIT_RATE = os.environ.get("WECHAT_STREAM_BITRATE", "8M")
#: 采集尺寸。默认半分辨率（900x1950）：rawvideo 带宽 21MB/帧 → 5.3MB/帧。
#: 全分辨率下页面切换的突发帧会让读线程积压，帧内容滞后 1~10s（实测
#: Activity 已切到聊天信息页、画面还是聊天页，直接毁掉整条定位链路）。
#: 半分辨率 OCR 精度实测等价（PP-OCRv6 对 900x1950 与 1800x3900 同屏
#: 识别项数 52 vs 51），capture() 里再放大回 1800x3900 与全系统坐标对齐。
DEFAULT_SIZE = os.environ.get("WECHAT_STREAM_SIZE", "900x1950")
#: 输出帧率上限（screenrecord 无 fps 参数，用 ffmpeg 抽帧限流）
DEFAULT_FPS = int(os.environ.get("WECHAT_STREAM_FPS", "4"))
#: 等新帧的默认超时（tap 之后画面重绘通常 <100ms，留足余量）
DEFAULT_WAIT_S = 0.35
#: 首帧就绪上限（静止画面下 screenrecord/ffmpeg 攒数据慢，实测可达 15s）
READY_TIMEOUT_S = float(os.environ.get("WECHAT_STREAM_READY_S", "45"))
#: 录屏目录（可选）：设了就把每一帧落成 JPG，用来"回放"操作全过程。
#: 这是我自己复盘用的屏幕录制——和流式抓屏共用同一条 screenrecord，不额外
#: 占用设备编码器；文件名带帧序号 + 墙钟时间，可以和日志逐条对齐。
RECORD_DIR = os.environ.get("WECHAT_RECORD_DIR", "")
#: 录屏帧最大宽度（复盘够看即可，别把磁盘写爆）
RECORD_WIDTH = int(os.environ.get("WECHAT_RECORD_WIDTH", "720"))


def _probe_screen_size():
    """读当前逻辑分辨率（wm size 的 Override size 优先）。失败返回 None。"""
    try:
        out = subprocess.run(
            [ADB_PATH, "-s", SERIAL, "shell", "wm", "size"],
            capture_output=True, timeout=10).stdout.decode(errors="replace")
    except Exception:  # noqa: BLE001
        return None
    m = re.search(r"Override size:\s*(\d+)x(\d+)", out) \
        or re.search(r"Physical size:\s*(\d+)x(\d+)", out)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


class StreamCapture:
    """常驻抓屏：capture() 返回内存中最新的 BGR 帧。"""

    def __init__(self, adb=None, serial=None, bit_rate=DEFAULT_BIT_RATE,
                 size=None, ffmpeg=None):
        self.adb = adb or ADB_PATH
        self.serial = serial or SERIAL
        self.bit_rate = bit_rate
        self.ffmpeg = ffmpeg or shutil.which("ffmpeg") or "/usr/bin/ffmpeg"
        screen = _probe_screen_size()
        if not screen:
            raise RuntimeError("无法探测屏幕分辨率（wm size 读不到）")
        self.screen_w, self.screen_h = int(screen[0]), int(screen[1])
        size = size or DEFAULT_SIZE
        if isinstance(size, str):
            try:
                size = tuple(int(v) for v in size.lower().split("x"))
            except ValueError:
                size = (self.screen_w // 2, self.screen_h // 2)
        if not os.path.exists(self.ffmpeg):
            raise RuntimeError(f"ffmpeg 不存在: {self.ffmpeg}")
        self.W, self.H = int(size[0]), int(size[1])
        self.frame_size = self.W * self.H * 3

        self._frame = None          # 最新帧（ndarray HxWx3 bgr）
        self._seq = 0               # 帧序号（单调递增）
        self._ts = 0.0              # 最新帧到达时间
        self._cv = threading.Condition()
        self._stop = threading.Event()
        self._dead_reason = ""
        self._cap_proc = None
        self._dec_proc = None
        self._reader = None
        self._stderr_tail = []
        self._rec_q = None
        self._start_recorder()
        self._start()
        # 首帧要 ~2.5s（ffmpeg 探测窗口 + 编码器首个 IDR）。构造期**不阻塞**
        # 上层：没帧就先让 DeviceCtl 走 screencap，帧到了自动接管。
        self._ready = threading.Event()
        threading.Thread(target=self._mark_ready, name="stream-capture-ready",
                         daemon=True).start()

    def _mark_ready(self):
        if self._frame is not None:
            self._ready.set()
            return
        # 首帧耗时**不是**常数：静止画面下 screenrecord 每秒只吐 20~30KB，
        # ffmpeg 攒够 probe 数据才出第一帧，实测 2.5s ~ 15s 都有。以前用
        # 12s 看门狗 + 超时就重开，把"马上就绪"的流反复掐死（重开又从头攒
        # 数据，永远到不了 12s），全链路只能退回 1s/帧的 screencap。
        # 现在只等不掐：上限 45s，超时直接判死，由上层决定是否再起一条。
        deadline = time.time() + READY_TIMEOUT_S
        with self._cv:
            while self._frame is None and not self._stop.is_set():
                left = deadline - time.time()
                if left <= 0:
                    break
                self._cv.wait(min(left, 0.2))
        if self._frame is not None:
            self._ready.set()
            log.info("流式抓屏首帧就绪（%dx%d，%.1fs）", self.W, self.H,
                     READY_TIMEOUT_S - max(0.0, deadline - time.time()))
            return
        if not self._stop.is_set():
            self._die("首帧超时（%.0fs）" % READY_TIMEOUT_S)

    def wait_ready(self, timeout=None):
        """阻塞等首帧就绪（预热用）。返回 True/False。"""
        if self._ready.is_set():
            return True
        return self._ready.wait(
            READY_TIMEOUT_S + 1 if timeout is None else timeout)

    def ready(self):
        """首帧是否已到位（未就绪时上层应继续用 screencap）。"""
        return self._ready.is_set() and self.alive()

    # ------------------------------------------------------------ 生命周期
    def _start(self):
        cap_cmd = [
            self.adb, "-s", self.serial, "exec-out",
            f"screenrecord --output-format=h264 --bit-rate {self.bit_rate}"
            f" --size {self.W}x{self.H} --time-limit 0 -",
        ]
        # 关键调参（实测 5.14s → 2.58s 出首帧）：ffmpeg 的 h264 裸流解复用器
        # 默认 analyzeduration=5s 才开始出帧；限死探测窗口能省掉大部分等待。
        # probesize 不能太小（32 字节时ffmpeg 认不出流参数，永远不出帧）。
        dec_cmd = [
            self.ffmpeg, "-loglevel", "error",
            "-probesize", "500000", "-analyzeduration", "0",
            "-f", "h264", "-i", "pipe:0",
            "-vf", f"fps={DEFAULT_FPS}",
            "-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1",
        ]
        self._cap_proc = subprocess.Popen(
            cap_cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            self._dec_proc = subprocess.Popen(
                dec_cmd, stdin=self._cap_proc.stdout,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        finally:
            # 交给 ffmpeg 持有，父进程关掉自己那份，避免 ffmpeg 退出后
            # screenrecord 阻塞在写端
            try:
                self._cap_proc.stdout.close()
            except Exception:  # noqa: BLE001
                pass
        self._reader = threading.Thread(
            target=self._read_loop, name="stream-capture-reader", daemon=True)
        self._reader.start()
        log.info("流式抓屏启动: %dx%d bitrate=%s", self.W, self.H, self.bit_rate)

    def _read_loop(self):
        buf = bytearray()
        # 用 os.read 拿裸 fd：pipe 上 read(n) 会阻塞到凑满 n 字节，
        # 小 chunk 立即返回才能让帧尽快成形（21MB/帧，缓冲语义差别很大）
        fd = self._dec_proc.stdout.fileno()
        while not self._stop.is_set():
            try:
                chunk = os.read(fd, 1 << 20)
            except Exception as e:  # noqa: BLE001
                self._die(f"读管道异常: {e}")
                return
            if not chunk:
                self._die("ffmpeg 输出结束（流中断）")
                return
            buf.extend(chunk)
            # 一次可能收到多帧：切出所有完整帧，只保留最后一帧
            while len(buf) >= self.frame_size:
                raw = bytes(buf[:self.frame_size])
                del buf[:self.frame_size]
                try:
                    frame = np.frombuffer(raw, np.uint8).reshape(
                        self.H, self.W, 3)
                except Exception as e:  # noqa: BLE001
                    self._die(f"帧尺寸不匹配: {e}")
                    return
                with self._cv:
                    self._frame = frame
                    self._seq += 1
                    self._ts = time.time()
                    seq, ts = self._seq, self._ts
                    self._cv.notify_all()
                # 复盘录屏：只看不写会很慢，所以丢帧不阻塞读线程
                if self._rec_q is not None:
                    try:
                        self._rec_q.put_nowait((seq, ts, frame.copy()))
                    except Exception:  # noqa: BLE001
                        pass

    # ------------------------------------------------------------ 复盘录屏
    def _start_recorder(self):
        """把每一帧落成 JPG，供事后逐步回放（可选，WECHAT_RECORD_DIR）。"""
        if not RECORD_DIR:
            self._rec_q = None
            return
        import queue
        try:
            os.makedirs(RECORD_DIR, exist_ok=True)
        except Exception:  # noqa: BLE001
            log.warning("录屏目录创建失败: %s", RECORD_DIR)
            self._rec_q = None
            return
        self._rec_q = queue.Queue(maxsize=6)

        def _run():
            import cv2
            n = 0
            while not self._stop.is_set() or not self._rec_q.empty():
                try:
                    seq, ts, frame = self._rec_q.get(timeout=0.5)
                except Exception:  # noqa: BLE001
                    continue
                try:
                    h, w = frame.shape[:2]
                    if w > RECORD_WIDTH:
                        nh = int(h * RECORD_WIDTH / w)
                        frame = cv2.resize(frame, (RECORD_WIDTH, nh),
                                           interpolation=cv2.INTER_AREA)
                    name = "f%07d_%.2f.jpg" % (seq, ts)
                    cv2.imwrite(os.path.join(RECORD_DIR, name), frame,
                                [cv2.IMWRITE_JPEG_QUALITY, 70])
                    n += 1
                except Exception:  # noqa: BLE001
                    pass
            log.info("录屏线程结束，共 %d 帧 → %s", n, RECORD_DIR)

        threading.Thread(target=_run, name="stream-record", daemon=True).start()
        log.info("复盘录屏开启: %s（源 %dx%d → 宽 %d）", RECORD_DIR, self.W, self.H,
                 RECORD_WIDTH)

    def _die(self, reason: str):
        if not self._dead_reason:
            self._dead_reason = reason
            log.warning("流式抓屏已停止: %s", reason)
        self._stop.set()
        with self._cv:
            self._cv.notify_all()

    def _wait_first_frame(self, timeout=6.0):
        deadline = time.time() + timeout
        with self._cv:
            while self._frame is None and not self._stop.is_set():
                left = deadline - time.time()
                if left <= 0:
                    break
                self._cv.wait(min(left, 0.2))
        if self._frame is None:
            self.close()
            raise RuntimeError(self._dead_reason or "流式抓屏首帧超时")

    def close(self):
        self._stop.set()
        for proc in (self._dec_proc, self._cap_proc):
            if proc is None:
                continue
            try:
                proc.terminate()
            except Exception:  # noqa: BLE001
                pass
        # 给 adb 侧一点时间收尾，设备端 screenrecord 靠管道 EOF 自退
        for proc in (self._dec_proc, self._cap_proc):
            if proc is None:
                continue
            try:
                proc.wait(timeout=2)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
        self._dec_proc = self._cap_proc = None

    # ------------------------------------------------------------ 对外接口
    def alive(self):
        if self._stop.is_set() or self._frame is None:
            return False
        for proc in (self._cap_proc, self._dec_proc):
            if proc is None or proc.poll() is not None:
                return False
        return True

    @property
    def dead(self):
        """是否已终止（进程退出/流中断/首帧超时）。"""
        return self._stop.is_set()

    @property
    def last_seq(self):
        with self._cv:
            return self._seq

    @property
    def last_ts(self):
        with self._cv:
            return self._ts

    def capture(self, wait_new=False, timeout=DEFAULT_WAIT_S, copy=True):
        """返回最新 BGR 帧。

        wait_new=True：等到**帧序号前进**（即当前画面确实刷新过）再返回，
        用于 tap/swipe 之后拿新画面；超时返回现有帧（调用方可用 age 判断）。
        copy=True：返回副本，防止调用方在帧上画图污染缓冲。
        """
        target = None
        if wait_new:
            with self._cv:
                target = self._seq
        with self._cv:
            if wait_new and self._seq <= target:
                self._cv.wait_for(lambda: self._seq > target, timeout)
            frame = self._frame
        if frame is None:
            raise RuntimeError(self._dead_reason or "尚未收到任何帧")
        out = frame
        if (self.W, self.H) != (self.screen_w, self.screen_h):
            import cv2
            out = cv2.resize(frame, (self.screen_w, self.screen_h),
                             interpolation=cv2.INTER_LINEAR)
        return out.copy() if copy else out

    def wait_stable(self, quiet_s=0.15, timeout=2.0, tick=0.04):
        """等画面静止：帧序号连续 quiet_s 不前进即认为动画结束。

        比固定 sleep 可靠得多——Activity 先切换、视图动画后到位，固定
        0.35s 经常读到"旧页面还在"的帧（2026-10-21 实测：Activity 已是
        ChatroomInfoUI，画面还是聊天页）。零 OCR 成本。
        """
        t0 = time.time()
        last = self.last_seq
        idle_since = time.time()
        while time.time() - t0 < timeout:
            time.sleep(tick)
            cur = self.last_seq
            if cur != last:
                last = cur
                idle_since = time.time()
            elif time.time() - idle_since >= quiet_s:
                return True
        return False

    def stats(self):
        with self._cv:
            age = time.time() - self._ts if self._ts else None
            return {"width": self.W, "height": self.H, "seq": self._seq,
                    "frame_age_s": round(age, 3) if age is not None else None,
                    "alive": self.alive()}


# ------------------------------------------------------------ 进程级单例
_SHARED = None
_SHARED_LOCK = threading.Lock()


def get_shared_stream(factory=None):
    """进程内共享的 StreamCapture（多个 DeviceCtl 实例共用一条流）。

    每个 DeviceCtl 各起一条 screenrecord 会白烧设备编码器，故收敛成单例。
    首次失败返回 None，60s 内不重试（由调用方回退 screencap）。
    """
    global _SHARED
    with _SHARED_LOCK:
        if _SHARED is not None:
            if _SHARED is False:
                return None
            if _SHARED.dead:
                try:
                    _SHARED.close()
                except Exception:  # noqa: BLE001
                    pass
                _SHARED = None
            else:
                return _SHARED
        try:
            _SHARED = (factory or StreamCapture)()
        except Exception as e:  # noqa: BLE001
            log.warning("共享流式抓屏启动失败: %s", e)
            _SHARED = False
            return None
        return _SHARED


def reset_shared_stream():
    """丢弃单例（测试/故障恢复用）。"""
    global _SHARED
    with _SHARED_LOCK:
        if _SHARED not in (None, False):
            try:
                _SHARED.close()
            except Exception:  # noqa: BLE001
                pass
        _SHARED = None


# 进程正常退出时收掉流，避免设备端 screenrecord 变孤儿（白烧 CPU）
atexit.register(lambda: reset_shared_stream())
