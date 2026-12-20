# -*- coding: utf-8 -*-
"""device_ctl.py — Layer 0 设备操控层封装（OnePlus 6T / YOUR_DEVICE_SERIAL 专用）。

所有操作带随机化防风控；所有 adb 调用统一走 _run 封装（debug 日志 + 失败重试 1 次）。

中文输入方案（2026-08-04 v2，IME 已锁定）：
  - 系统默认且唯一启用的 IME = ADBKeyBoard（com.android.adbkeyboard/.AdbIME），
    wetype/LatinIME 已 disable（备份 config/ime_backup.json）。
  - 输入链：点输入栏（无键盘弹出，布局零变化）-> 热身广播 -> jieba 分块广播 ->
    绿色"发送"按钮固定位置。不再需要 ime set 来回切换。
  - 触控随机化走 random_touch.RandomTouch（Rect 区域抽象），tap/swipe 为兼容包装。
"""

import logging
import os
import random
import re
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import time

import jieba
import threading

from .random_touch import Rect, RandomTouch
from .....shared.ops_journal import log_op

PROJECT_ROOT = os.path.abspath(os.path.join(
    os.path.dirname(__file__), "..", "..", "..", "..", ".."))
ADB_PATH = os.path.join(PROJECT_ROOT, "tools", "platform-tools", "adb")
SERIAL = "YOUR_DEVICE_SERIAL"

WECHAT_PKG = "com.tencent.mm"
WECHAT_MAIN_ACTIVITY = "com.tencent.mm/.ui.LauncherUI"

ADBKB_PKG = "com.android.adbkeyboard"
ADBKB_IME = "com.android.adbkeyboard/.AdbIME"
# apk 放项目内（/tmp 会丢）；缺失时从旧位置拷贝兜底，都没有则报错提示
ADBKB_APK = os.path.join(PROJECT_ROOT, "tools", "ADBKeyboard.apk")
ADBKB_APK_LEGACY = "/tmp/ADBKeyboard.apk"
ADBKB_APK_URL = "https://github.com/senzhk/ADBKeyBoard/raw/master/ADBKeyboard.apk"

# 截图落盘目录（capture_bytes 内存截图是主路径；落盘版仅调试用，用完即删）
CAPTURE_TMP_DIR = os.path.join(PROJECT_ROOT, "workspace", "runtime", "tmp")

SCREEN_W, SCREEN_H = 1080, 2340

# ---- 剪贴板读取（Android 15 root，见 tools/clipboard/ClipIO.java）----
# 原理：Android 15 剪贴板读门控 = 读取者必须是「默认 IME」或「聚焦 App」。
# 以 root 跑 app_process → setuid(聚焦 App 的 uid) → IClipboard.getPrimaryClip。
# dex 是预编译产物（无需真机 SDK）；源码/构建见 tools/clipboard/。
CLIP_DEX_SRC = os.path.join(PROJECT_ROOT, "tools", "clipboard", "dex", "clip.dex")
CLIP_DEX_REMOTE = "/data/local/tmp/clip.dex"
CLIP_OUT_REMOTE = "/data/local/tmp/clip_read.txt"

log = logging.getLogger("device_ctl")

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

# ImageReader 快速截图重连冷却（秒）：初始化失败后这段时间内不重复尝试，
# 避免服务真起不来时每帧都白等 40×0.5s 的连接重试。
FAST_CAP_RETRY_INTERVAL = 60.0
# 快速截图总开关：MediaCodec/ffmpeg 链路不稳（超时/解码失败）时置 False，
# 直接走 screencap 兜底，绕过坏掉的 ImageReader。
USE_FAST_CAPTURE = False

# 流式抓屏（2026-10-21 新增）：常驻 screenrecord(H.264) → ffmpeg → 内存最新帧。
# 实测 1000ms/帧 → 1.4ms/帧。WECHAT_STREAM_CAPTURE=0 可一键关掉回退旧链路。
USE_STREAM_CAPTURE = os.environ.get("WECHAT_STREAM_CAPTURE", "1") != "0"
#: 启动失败后的重试冷却（秒）
STREAM_RETRY_INTERVAL = 60.0
#: 动作发生后等新画面的超时（秒）：画面重绘通常 <100ms
STREAM_WAIT_NEW_S = 0.35

#: ADBKeyboard 存活守护（20s 体检，掉了自动重启；WECHAT_ADBKB_GUARD=0 关闭）
USE_ADBKB_GUARD = os.environ.get("WECHAT_ADBKB_GUARD", "1") != "0"


class DeviceCtl:
    def __init__(self, user_id=None):
        if user_id is None:
            user_id = int(os.environ.get("WECHAT_USER_ID", "10"))
        self.user_id = user_id
        self.touch = RandomTouch(self._shell)
        self._cap_lock = threading.Lock()  # 截图串行锁：防止推流线程与 agent 抢 adb
        self._fast_cap = None  # ImageReader 快速截图客户端（懒加载）
        self._fast_cap_failed_ts = 0.0  # 上次初始化失败时间戳（重连冷却用）
        self._stream = None            # 流式抓屏客户端（懒加载；False=已废弃）
        self._stream_failed_ts = 0.0   # 流式抓屏启动失败时间戳（重连冷却用）
        self._last_action_ts = 0.0     # 最近一次 UI 动作（tap/swipe/输入）
        self._last_capture_ts = 0.0    # 最近一次成功取帧
        self.ensure_device()
        if USE_STREAM_CAPTURE:
            threading.Thread(target=self._warm_stream, name="stream-warm",
                             daemon=True).start()
        if USE_ADBKB_GUARD:
            threading.Thread(target=self._adkb_guard_loop, name="adkb-guard",
                             daemon=True).start()

    # ------------------------------------------------------------------ adb
    def _run(self, args, timeout=20, retries=1):
        """统一 adb 调用：失败重试 retries 次，返回 stdout(bytes)。"""
        cmd = [ADB_PATH, "-s", SERIAL] + [str(a) for a in args]
        last_err = ""
        for attempt in range(retries + 1):
            log.debug("adb run (attempt %d): %s", attempt, " ".join(cmd))
            try:
                r = subprocess.run(cmd, capture_output=True, timeout=timeout)
            except subprocess.TimeoutExpired:
                last_err = "timeout"
                log.debug("adb timeout: %s", " ".join(cmd))
                continue
            if r.returncode == 0:
                return r.stdout
            last_err = r.stderr.decode(errors="replace").strip()
            log.debug("adb failed rc=%d err=%s", r.returncode, last_err)
            time.sleep(0.3)
        raise RuntimeError(f"adb command failed: {' '.join(cmd)}\n{last_err}")

    def _shell(self, cmd_str, timeout=20):
        return self._run(["shell", cmd_str], timeout=timeout)

    # ------------------------------------------------------------- 设备状态
    def ensure_device(self):
        """检查设备在线，断线则 reconnect + wait-for-device，仍失败抛异常。"""
        try:
            out = subprocess.run([ADB_PATH, "devices"], capture_output=True,
                                 timeout=10).stdout.decode(errors="replace")
        except subprocess.TimeoutExpired:
            out = ""
        for line in out.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 2 and parts[0] == SERIAL and parts[1] == "device":
                log.debug("device %s online", SERIAL)
                return
        log.warning("device %s not online, reconnecting...", SERIAL)
        subprocess.run([ADB_PATH, "reconnect"], capture_output=True, timeout=15)
        subprocess.run([ADB_PATH, "-s", SERIAL, "wait-for-device"],
                       capture_output=True, timeout=30)
        out = subprocess.run([ADB_PATH, "devices"], capture_output=True,
                             timeout=10).stdout.decode(errors="replace")
        for line in out.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 2 and parts[0] == SERIAL and parts[1] == "device":
                return
        raise RuntimeError(f"device {SERIAL} offline after reconnect")

    def get_current_activity(self):
        """解析 dumpsys window 的 mCurrentFocus，返回如 com.tencent.mm/.ui.LauncherUI。
        若指定了 user_id（如 10 分身），必须当前聚焦窗口确实属于该用户才算，否则返回空串促发拉起。"""
        out = self._shell("dumpsys window | grep mCurrentFocus").decode(errors="replace")
        # 匹配如: mCurrentFocus=Window{2b4bc5f u10 com.tencent.mm/com.tencent.mm.ui.LauncherUI}
        m = re.search(r"mCurrentFocus=Window\{[^}]*\s+(u\d+)\s+(\S+)\}", out)
        if m:
            win_user, act = m.group(1), m.group(2)
            if self.user_id is not None and win_user != f"u{self.user_id}":
                log.debug("current focus is for %s, but we need u%s", win_user, self.user_id)
                return ""
            return act.rstrip("}")

        m = re.search(r"mCurrentFocus=\S*\s*(\S+/\S+)\}?", out)
        activity = m.group(1).rstrip("}") if m else ""
        log.debug("current activity: %s", activity)
        return activity

    # ----------------------------------------------------------------- 截图
    def capture(self):
        """落盘版截图（仅供调试；主路径是 capture_bytes 内存截图）。
        落 workspace/runtime/tmp/wx_cap_<timestamp>.png，调用方用完必须自行删除。"""
        os.makedirs(CAPTURE_TMP_DIR, exist_ok=True)
        # 流式抓屏可用时直接落盘（~毫秒级，取代 1s 的 screencap -p）
        sc = self._get_stream_capture()
        if sc is not None:
            try:
                import cv2
                img = sc.capture()
                path = os.path.join(
                    CAPTURE_TMP_DIR, f"wx_cap_{int(time.time() * 1000)}.png")
                cv2.imwrite(path, img)
                self._last_capture_ts = time.time()
                log.debug("captured(from stream) %s", path)
                return path
            except Exception as e:  # noqa: BLE001
                log.warning("流式落盘截图失败，回退 screencap: %s", e)
                self._drop_stream_capture()
        for attempt in range(2):
            with self._cap_lock:
                data = self._run(["exec-out", "screencap", "-p"], timeout=30, retries=0)
            if data.startswith(PNG_MAGIC) and len(data) > 1024:
                path = os.path.join(
                    CAPTURE_TMP_DIR, f"wx_cap_{int(time.time() * 1000)}.png")
                with open(path, "wb") as f:
                    f.write(data)
                log.debug("captured %s (%d bytes)", path, len(data))
                return path
            log.warning("bad screenshot (attempt %d), %d bytes", attempt, len(data))
            time.sleep(0.5)
        raise RuntimeError("screencap returned invalid PNG twice")

    def capture_bytes(self):
        """内存版截图，返回 BGR ndarray。

        三级链路，按实测延迟从快到慢：
        1. **流式抓屏**（stream_capture，~1.4ms）：常驻 screenrecord+ffmpeg，
           内存里永远有最新帧。2026-10-21 实测中位 1.4ms / P95 4.4ms。
        2. ImageReader 快速截图（历史遗留；Android 15 上不可用）
        3. screencap 子进程（~1000ms：抓帧 279ms + 设备端 PNG 编码 ~700ms）

        刚做过动作（tap/swipe/输入）时用 wait_new 等一帧新画面，避免读到
        动作前的旧帧——这是流式抓屏唯一的行为陷阱。
        """
        # 1) 流式抓屏
        sc = self._get_stream_capture()
        if sc is not None:
            try:
                wait_new = self._last_action_ts > self._last_capture_ts
                img = sc.capture(wait_new=wait_new,
                                 timeout=STREAM_WAIT_NEW_S)
                self._last_capture_ts = time.time()
                return img
            except Exception as e:  # noqa: BLE001
                log.warning("流式抓屏失败，回退 screencap: %s", e)
                self._drop_stream_capture()
        # 2) ImageReader 快速截图
        cap = self._get_fast_capture()
        if cap is not None:
            try:
                img = cap.capture()
                self._last_capture_ts = time.time()
                return img
            except Exception as e:
                log.warning("ImageReader 截图失败，回退 screencap: %s", e)
                # 服务中途死掉：置回 None 触发下次重连（而非永久持有死连接）
                self._fast_cap = None
                try:
                    cap.close()
                except Exception:
                    pass
        # 3) 回退 screencap
        import cv2
        import numpy as np
        for attempt in range(2):
            with self._cap_lock:
                data = self._run(["exec-out", "screencap", "-p"], timeout=30, retries=0)
            if data.startswith(PNG_MAGIC) and len(data) > 1024:
                img = cv2.imdecode(np.frombuffer(data, dtype=np.uint8),
                                   cv2.IMREAD_COLOR)
                if img is not None:
                    self._last_capture_ts = time.time()
                    log.debug("captured in-memory frame (%d bytes)", len(data))
                    return img
            log.warning("bad screenshot bytes (attempt %d), %d bytes",
                        attempt, len(data))
            time.sleep(0.5)
        raise RuntimeError("screencap returned invalid PNG twice")

    # ------------------------------------------------------------ 流式抓屏
    def _get_stream_capture(self):
        """懒启动常驻流式抓屏；未就绪/已死返回 None（调用方回退 screencap）。"""
        if not USE_STREAM_CAPTURE:
            return None
        if self._stream is False:
            # 之前启动失败：按冷却期重试，避免每帧都白试
            if time.time() - self._stream_failed_ts < STREAM_RETRY_INTERVAL:
                return None
            self._stream = None
        if self._stream is None:
            try:
                from .stream_capture import get_shared_stream
                sc = get_shared_stream()
            except Exception as e:  # noqa: BLE001
                log.warning("流式抓屏不可用，回退 screencap: %s", e)
                sc = None
            if sc is None:
                self._stream = False
                self._stream_failed_ts = time.time()
                return None
            self._stream = sc
        sc = self._stream
        if not sc.ready():
            if sc.dead:
                self._drop_stream_capture()
            return None
        return sc

    def stream_seq(self):
        """当前流式抓屏的帧序号（无流返回 None）。"""
        sc = self._stream
        if sc in (None, False):
            return None
        try:
            return sc.last_seq
        except Exception:  # noqa: BLE001
            return None

    def fresh_frame(self, prev_seq=None, timeout=0.8):
        """等到**一帧新的**画面（帧序号前进）再返回，防读到动作前的旧帧。

        流式抓屏下这是"读回验证"能否可信的关键：输入/点击后立刻截帧，
        很可能拿到的还是操作前的画面，于是把"已经落屏"误判成"没落屏"
        → 反复重打 → 输入框里出现重复/错乱文字（2026-10-21 用户实测反馈）。
        """
        sc = self._stream
        if sc in (None, False):
            time.sleep(0.12)
            return
        try:
            base = sc.last_seq if prev_seq is None else prev_seq
            t0 = time.time()
            while time.time() - t0 < timeout:
                if sc.last_seq != base:
                    break
                time.sleep(0.02)
        except Exception:  # noqa: BLE001
            pass

    def capture_screencap(self):
        """**强制走 screencap** 的截图（~0.7~1.0s），拿"绝对当下"的画面。

        流式抓屏在页面切换瞬间会滞后（实测动画中途的帧比真实画面落后
        0.3~2s，帧到达时间却是"新"的，没法靠时间戳识别）。凡是"要照着坐标
        去点"的关键时刻（长按引用），都用这个拿地面真值，其余轮询仍用流。
        """
        import cv2
        import numpy as np
        for attempt in range(2):
            with self._cap_lock:
                data = self._run(["exec-out", "screencap", "-p"], timeout=30,
                                 retries=0)
            if data.startswith(PNG_MAGIC) and len(data) > 1024:
                img = cv2.imdecode(np.frombuffer(data, dtype=np.uint8),
                                   cv2.IMREAD_COLOR)
                if img is not None:
                    self._last_capture_ts = time.time()
                    return img
            log.warning("screencap(ground truth) 无效，第 %d 次", attempt + 1)
            time.sleep(0.3)
        raise RuntimeError("screencap 连续两次无效")

    def wait_fresh(self, max_age=0.25, timeout=2.0, tick=0.02):
        """等**手上的帧足够新**（帧到达时间距今 < max_age）。

        为什么需要：流式抓屏在页面切换的动画期会积压几帧（每帧 raw 5.3MB），
        动画一结束，队列里的帧还在陆续到达，于是"最新帧"其实是 0.3~0.8s 前
        动画中途的画面——照它的坐标去点，必然点空（用户反馈的"点快了就点错"
        有一半是这种滞后帧造成的）。这里主动把这些积压帧放掉再取帧。
        """
        sc = self._stream
        if sc in (None, False):
            return True
        t0 = time.time()
        while time.time() - t0 < timeout:
            try:
                if sc.last_ts and time.time() - sc.last_ts <= max_age:
                    return True
            except Exception:  # noqa: BLE001
                return True
            time.sleep(tick)
        return False

    def wait_stable(self, quiet_s=0.15, timeout=2.0):
        """等画面静止（无流式抓屏时退化为固定 sleep）。"""
        sc = self._get_stream_capture()
        if sc is not None:
            try:
                return sc.wait_stable(quiet_s=quiet_s, timeout=timeout)
            except Exception:  # noqa: BLE001
                pass
        time.sleep(quiet_s)
        return True

    def _warm_stream(self):
        """后台预热流式抓屏（失败不抛：上层继续走 screencap）。"""
        try:
            self._get_stream_capture()
        except Exception:  # noqa: BLE001
            log.debug("流式抓屏预热失败", exc_info=True)

    def _drop_stream_capture(self):
        sc = self._stream
        self._stream = False
        self._stream_failed_ts = time.time()
        if sc:
            try:
                sc.close()
            except Exception:  # noqa: BLE001
                pass

    def stream_stats(self):
        """诊断用：当前流式抓屏状态。"""
        sc = self._stream
        if not sc:
            return {"enabled": USE_STREAM_CAPTURE, "state": "off/failed"}
        return sc.stats()

    def _get_fast_capture(self):
        """懒加载 ImageReader 快速截图客户端（首次启动服务约 2~3 秒）。

        成功返回 ScreenCapture；失败返回 False 并缓存，冷却期内不重试。
        服务中途死掉时 capture_bytes 会把 _fast_cap 置回 None 触发重连
        （不再永久持有死连接，每帧空等超时）。
        """
        if not USE_FAST_CAPTURE:
            return None
        if self._fast_cap is None:
            self._try_fast_capture()
        elif self._fast_cap is False:
            if time.time() - self._fast_cap_failed_ts >= FAST_CAP_RETRY_INTERVAL:
                self._try_fast_capture()
        return self._fast_cap if self._fast_cap is not False else None

    def _try_fast_capture(self):
        """尝试初始化 ImageReader 客户端；失败降级为 False 并记录时间戳。"""
        try:
            from .screen_capture import ScreenCapture
            self._fast_cap = ScreenCapture()
            log.info("ImageReader 快速截图已就绪（~50ms/帧）")
        except Exception as e:
            log.warning("ImageReader 快速截图不可用，回退 screencap: %s", e)
            self._fast_cap = False
            self._fast_cap_failed_ts = time.time()

    # ----------------------------------------------------------------- 触控
    def tap_rect(self, rect, sigma_ratio=0.25):
        """Rect 区域内高斯偏中心随机点按（随机化框架 v2 主 API）。"""
        pt = self.touch.tap_rect(rect, sigma_ratio=sigma_ratio)
        log_op("tap", x=int(pt[0]), y=int(pt[1]), rect=str(rect))
        self._last_action_ts = time.time()
        self.wait_random(80, 200)
        return pt

    def double_tap_rect(self, rect, interval_ms=(100, 220), sigma_ratio=0.25):
        """Rect 区域内双击（两次独立随机落点 + 随机间隔），如首页"微信"Tab。"""
        pts = self.touch.double_tap_rect(rect, interval_ms=interval_ms,
                                         sigma_ratio=sigma_ratio)
        log_op("double_tap", rect=str(rect))
        self.wait_random(80, 200)
        return pts

    def long_press_rect(self, rect, sigma_ratio=0.25):
        """Rect 区域内长按（随机落点 + 500~800ms 按压，触发系统长按菜单）。"""
        pt = self.touch.long_press_rect(rect, sigma_ratio=sigma_ratio)
        log_op("long_press", rect=str(rect))
        self._last_action_ts = time.time()
        self.wait_random(80, 200)
        return pt

    def tap(self, x, y):
        """旧签名兼容包装：以 (x,y) 为中心的小区域 tap_rect。"""
        return self.tap_rect(Rect(int(x) - 20, int(y) - 20, 40, 40))

    def swipe_zone(self, zone, direction="up", length_ratio=(0.35, 0.65),
                   diag_ratio=0.30, duration_ms=(250, 550)):
        """区域内随机化滑动（贝塞尔轨迹、支持斜滑，随机化框架 v2 主 API）。"""
        pts = self.touch.swipe_zone(zone, direction=direction,
                                    length_ratio=length_ratio,
                                    diag_ratio=diag_ratio,
                                    duration_ms=duration_ms)
        log_op("swipe", direction=direction)
        self._last_action_ts = time.time()
        self.wait_random(100, 250)
        return pts

    def swipe(self, x1, y1, x2, y2, duration_ms=None):
        """旧签名兼容包装：由起终点推出 zone + direction + 长度，走 swipe_zone。"""
        dx, dy = x2 - x1, y2 - y1
        if abs(dy) >= abs(dx):
            direction = "up" if dy < 0 else "down"
        else:
            direction = "left" if dx < 0 else "right"
        zone = Rect.from_xyxy(max(0, min(x1, x2) - 40), max(0, min(y1, y2) - 40),
                              min(SCREEN_W, max(x1, x2) + 40),
                              min(SCREEN_H, max(y1, y2) + 40))
        inner = zone.inset(0.08)
        extent = inner.h if direction in ("up", "down") else inner.w
        ratio = max(0.05, min(0.98, (abs(dy) if direction in ("up", "down")
                                     else abs(dx)) / max(1, extent)))
        dur = (duration_ms, duration_ms) if duration_ms else (250, 550)
        return self.swipe_zone(zone, direction=direction,
                               length_ratio=(ratio, ratio), diag_ratio=0.0,
                               duration_ms=dur)

    def key_event(self, code):
        self._shell(f"input keyevent {code}")
        self._last_action_ts = time.time()
        self.wait_random(60, 150)

    def back(self):
        log_op("back")
        self.key_event("KEYCODE_BACK")

    def home_key(self):
        self.key_event("KEYCODE_HOME")

    def wait_random(self, min_ms, max_ms):
        t = random.randint(int(min_ms), int(max_ms)) / 1000.0
        time.sleep(t)

    # ----------------------------------------------------------------- 输入
    def input_text(self, text):
        """输入文本（中英文统一走 ADBKeyBoard 广播方案，IME 已锁定无需切换）。"""
        log_op("input_text", text=text)
        self._input_text_unicode(text)
        self._last_action_ts = time.time()
        self.wait_random(150, 350)

    def input_text_fast(self, text, settle=0.30, warmup=True):
        """快速输入（搜索框等非对话场景：不做分块与风控停顿）。

        对话发送走 input_text()（分块 + 块间停顿，风控教训勿动）；搜索关键词
        这类一次性输入每多睡 0.5s 毫无收益。

        warmup=False 时砍掉两次空广播（约省 0.6~0.9s / 3 次 adb 往返）：
        调用方若自己**轮询回读**（type_and_verify 已改成轮询），热身广播就
        是多余的——广播被吞时轮询会超时并重新广播，比盲猜更可靠。
        """
        u_flag = f"--user {self.user_id} " if self.user_id else ""
        if not self.adbkb_alive():
            self.restart_adbkb(reason="input_text_fast 前体检失败")
        self._assert_adb_ime()
        if warmup:
            # 两次空广播 + 加长间隔：输入连接刚建立时首个广播极易被吞
            # （2026-10-21 实测：第一次输入丢失，1.5s 后才出现上次的内容）。
            self._shell(f"am broadcast {u_flag}-a ADB_INPUT_TEXT --es msg ''")
            time.sleep(0.12)
            self._shell(f"am broadcast {u_flag}-a ADB_INPUT_TEXT --es msg ''")
            time.sleep(0.22)
        self._shell(
            f"am broadcast {u_flag}-a ADB_INPUT_TEXT --es msg {shlex.quote(text)}")
        self._last_action_ts = time.time()
        if settle:
            time.sleep(settle)

    def _ensure_clip_dex(self):
        """把剪贴板读取器 dex 推到设备（与本地大小一致则跳过）。"""
        if not os.path.exists(CLIP_DEX_SRC):
            raise RuntimeError(f"剪贴板 dex 缺失：{CLIP_DEX_SRC}。"
                               f"请运行 tools/clipboard/build.sh")
        local_size = os.path.getsize(CLIP_DEX_SRC)
        try:
            remote_size = int(self._shell(
                f"wc -c < {CLIP_DEX_REMOTE} 2>/dev/null").decode(errors="replace").strip() or 0)
        except ValueError:
            remote_size = -1
        if remote_size != local_size:
            self._run(["push", CLIP_DEX_SRC, CLIP_DEX_REMOTE], timeout=30)

    # ---- 剪贴板常驻服务（daemon，读 ~0ms）----
    CLIP_PORT = 7001

    @staticmethod
    def _recv_exact(sock, n):
        buf = b""
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                break
            buf += chunk
        return buf

    def _clip_ping(self, timeout=0.6):
        """常驻服务是否真的健在（发 'P' 心跳做完整往返，避免 adb forward 的假连接）。"""
        try:
            with socket.create_connection(("127.0.0.1", self.CLIP_PORT), timeout=timeout) as s:
                s.sendall(b"P")
                hdr = self._recv_exact(s, 4)
                if len(hdr) == 4 and struct.unpack(">I", hdr)[0] == 0:
                    return True
        except OSError:
            return False
        return False

    def _clip_daemon(self):
        """确保常驻服务已起并已 forward；成功返回 True。"""
        if self._clip_ping():
            return True
        self._ensure_clip_dex()
        try:
            self._run(["forward", f"tcp:{self.CLIP_PORT}", f"tcp:{self.CLIP_PORT}"])
            # su 用双引号、sh -c 用单引号 —— 这样 setsid & 不会让 adb shell 阻塞
            self._shell(f'su -c "setsid sh -c \'CLASSPATH={CLIP_DEX_REMOTE} '
                        f'app_process / ClipIOServer >/dev/null 2>&1 &\'"')
        except Exception as e:  # noqa: BLE001
            log.warning("clipsrv start failed: %s", e)
        for _ in range(25):          # 最多等 ~5s
            if self._clip_ping():
                return True
            time.sleep(0.2)
        return self._clip_ping()

    def _clip_request(self, cmd_byte):
        """向常驻服务发单个命令并读回复；失败抛异常。"""
        with socket.create_connection(("127.0.0.1", self.CLIP_PORT), timeout=5) as s:
            s.sendall(cmd_byte.encode())
            hdr = self._recv_exact(s, 4)
            if len(hdr) < 4:
                raise RuntimeError("clipsrv 无响应")
            n = struct.unpack(">I", hdr)[0]
            data = self._recv_exact(s, n)
        return data.decode("utf-8", errors="replace").strip()

    def read_clipboard(self) -> str:
        """读取剪贴板文本（Android 15 root：常驻服务 setuid 到聚焦 App 后读）。

        return：剪贴板文本；空串 = 无文本/无法读取。优先走常驻服务（~0ms），
        服务不可用时回退一次性 app_process（以聚焦 App 身份 getPrimaryClip，
        ClipData 里所有 item 的 text 拼接）。
        """
        try:
            if self._clip_daemon():
                return self._clip_request("R")
        except Exception as e:  # noqa: BLE001
            log.warning("read_clipboard daemon 失败，回退 one-shot: %s", e)
        # fallback：一次性 app_process
        self._ensure_clip_dex()
        self._shell(f"su -c 'touch {CLIP_OUT_REMOTE} && chmod 666 {CLIP_OUT_REMOTE}'")
        self._shell(f"su -c 'CLASSPATH={CLIP_DEX_REMOTE} app_process / ClipIO read'")
        out = self._shell(f"cat {CLIP_OUT_REMOTE}").decode(errors="replace").strip()
        if out.startswith("ERR["):
            log.warning("read_clipboard one-shot: %s", out)
            return ""
        return out

    def set_clipboard(self, text: str) -> None:
        """写剪贴板（root，测试/预置用）。优先常驻服务，回退一次性。"""
        try:
            if self._clip_daemon():
                b = text.encode("utf-8")
                with socket.create_connection(("127.0.0.1", self.CLIP_PORT), timeout=5) as s:
                    s.sendall(b"S" + struct.pack(">I", len(b)) + b)
                    self._recv_exact(s, 4)
                return
        except Exception as e:  # noqa: BLE001
            log.warning("set_clipboard daemon 失败，回退 one-shot: %s", e)
        self._ensure_clip_dex()
        self._shell(f"su -c 'CLASSPATH={CLIP_DEX_REMOTE} "
                    f"app_process / ClipIO set {shlex.quote(text)}'")

    _ADBKB_CHECK_TTL_S = 300.0      # 包/IME 自检缓存（2026-09-09 提速）

    # ------------------------------------------------- ADBKeyboard 存活守护
    _ADBKB_ALIVE_TTL_S = 2.0        # 活性检查缓存
    _ADBKB_RESTART_COOLDOWN = 15.0  # 重启冷却，防抖

    def _adkb_pid(self) -> int:
        """ADBKeyboard 进程 pid；没在跑返回 0。"""
        try:
            out = self._shell(f"pidof {ADBKB_PKG} || true")
            txt = out.decode(errors="replace") if isinstance(out, bytes) else str(out)
            return int((txt.strip().split() or ["0"])[0] or 0)
        except Exception:  # noqa: BLE001
            return 0

    def _adkb_bound(self) -> bool:
        """IME 是否真的绑定到输入法服务（mCurMethod 非 null）。"""
        try:
            out = self._shell("dumpsys input_method | grep -m1 mCurMethod=")
            txt = out.decode(errors="replace") if isinstance(out, bytes) else str(out)
            if not txt.strip():
                return True          # 读不到不当作死亡（保守）
            return "mCurMethod=null" not in txt
        except Exception:  # noqa: BLE001
            return True

    def adbkb_alive(self, force=False) -> bool:
        """ADBKeyboard 是否活着：进程在 + 绑定未丢（2s 缓存）。"""
        now = time.time()
        if not force and now - getattr(self, "_adkb_alive_ts", 0.0) \
                < self._ADBKB_ALIVE_TTL_S:
            return getattr(self, "_adkb_alive_ok", True)
        # **只认进程存活**。mCurMethod=null 在没有输入框聚焦时是正常现象
        # （键盘不绑定），拿它当"死亡"会导致无限误重启——2026-10-21 实测：
        # 误重启反而把绑定打断，输入全丢，open_session 全部失败。
        # 绑定状态放到 _assert_adb_ime 里，且只做轻量 ime set，不重启进程。
        pid = self._adkb_pid()
        ok = pid > 0
        self._adkb_alive_ts = now
        self._adkb_alive_ok = ok
        if not ok:
            log.warning("ADBKeyBoard 进程不存在（pid=0）")
        return ok

    def restart_adbkb(self, reason="", reinstall_after=2) -> bool:
        """彻底重启 ADBKeyboard 并等它回来。返回是否恢复。

        手段（按强度递增）：force-stop → ime disable/enable → ime set →
        连续失败 N 次后重装 APK。带冷却，避免输入失败时反复重启刷屏。
        """
        now = time.time()
        if now - getattr(self, "_adkb_restart_ts", 0.0) \
                < self._ADBKB_RESTART_COOLDOWN:
            log.debug("restart_adbkb 冷却中，跳过（%s）", reason)
            return self.adbkb_alive(force=True)
        self._adkb_restart_ts = now
        self._adkb_restart_n = getattr(self, "_adkb_restart_n", 0) + 1
        u_arg = f"--user {self.user_id}" if self.user_id else ""
        log.warning("重启 ADBKeyBoard（第 %d 次，原因：%s）",
                    self._adkb_restart_n, reason or "未知")

        steps = [
            (f"am force-stop {u_arg} {ADBKB_PKG}".strip(), "force-stop"),
            (f"ime disable {u_arg} {ADBKB_IME}".strip(), "ime disable"),
            (f"ime enable {u_arg} {ADBKB_IME}".strip(), "ime enable"),
            (f"ime set {u_arg} {ADBKB_IME}".strip(), "ime set"),
        ]
        for cmd, label in steps:
            try:
                self._shell(cmd)
            except Exception:  # noqa: BLE001
                log.debug("重启步骤失败: %s", label, exc_info=True)
            time.sleep(0.25)

        # 等进程重新起来（最多 4s）
        deadline = time.time() + 4.0
        while time.time() < deadline:
            if self._adkb_pid() > 0:
                break
            time.sleep(0.25)

        # 连续失败到阈值 → 重装 APK
        if not self._adkb_pid() and self._adkb_restart_n >= reinstall_after:
            log.error("ADBKeyBoard 多次重启无效，重装 APK")
            self._adkb_restart_n = 0
            try:
                self._ensure_adb_keyboard(force=True)
                self._run(["install", "-r", ADBKB_APK], timeout=120)
                self._shell(f"ime enable {u_arg} {ADBKB_IME}".strip())
                self._shell(f"ime set {u_arg} {ADBKB_IME}".strip())
            except Exception:  # noqa: BLE001
                log.exception("重装 ADBKeyBoard 失败")

        self._adkb_alive_ts = 0.0     # 让下次检查强制重算
        ok = self.adbkb_alive(force=True)
        if ok:
            log.info("ADBKeyBoard 已恢复")
        else:
            log.error("ADBKeyBoard 仍不健康（pid=%s）", self._adkb_pid())
        return ok

    def _adkb_guard_loop(self, interval=20.0):
        """后台守护：定期体检，掉了就自动重启。"""
        # 启动时先静一下，别和 agent 冷启动抢 adb
        time.sleep(8.0)
        while not getattr(self, "_adkb_guard_stop", False):
            try:
                if not self.adbkb_alive(force=True):
                    self.restart_adbkb(reason="守护线程体检")
            except Exception:  # noqa: BLE001
                log.debug("ADBKeyBoard 守护检查异常", exc_info=True)
            time.sleep(interval)

    def _ensure_adb_keyboard(self, force=False):
        """确认 ADBKeyboard 已装。2026-09-09：`pm list packages` 每次发送都查
        一次（~0.3s），改为 300s 缓存；force 可强制重查。"""
        now = time.time()
        if not force and now - getattr(self, "_adkb_ok_ts", 0.0) < \
                self._ADBKB_CHECK_TTL_S:
            return
        out = self._shell(f"pm list packages {ADBKB_PKG}").decode(errors="replace")
        if ADBKB_PKG in out:
            self._adkb_ok_ts = now
            return
        log.info("ADBKeyBoard not installed, installing...")
        if not os.path.exists(ADBKB_APK):
            # 项目内 apk 缺失：从旧位置（/tmp）拷贝兜底
            if os.path.exists(ADBKB_APK_LEGACY):
                os.makedirs(os.path.dirname(ADBKB_APK), exist_ok=True)
                shutil.copy(ADBKB_APK_LEGACY, ADBKB_APK)
                log.info("ADBKeyboard.apk copied from %s", ADBKB_APK_LEGACY)
            else:
                raise RuntimeError(
                    f"ADBKeyboard.apk 缺失：{ADBKB_APK} 不存在，"
                    f"旧位置 {ADBKB_APK_LEGACY} 也没有。"
                    f"请手动下载放到项目内：{ADBKB_APK_URL}")
        self._run(["install", "-r", ADBKB_APK], timeout=120)

    def _split_chunks(self, text):
        """jieba 分词后随机聚合成 1~3 词的词块，模拟真人打字的输入节奏。

        保留空格与标点符号，防止空格被丢弃。"""
        # 保留所有切词片段（包含空格与特殊字符）
        words = list(jieba.cut(text))
        if not words:
            return [text]
        chunks = []
        i = 0
        while i < len(words):
            n = random.randint(1, 3)
            chunks.append("".join(words[i:i + n]))
            i += n
        return chunks

    def _input_text_unicode(self, text):
        """ADBKeyBoard 广播输入（IME 已锁定为 ADBKeyBoard，无需 ime set 切换）。

        保留：安装兜底 + 默认 IME 断言式自检、热身广播（输入连接建立仍有竞态，
        实测首块可能被吞）、jieba 分块 + 块间 0.3~0.8s 随机停顿（风控教训，勿动）。"""
        self._ensure_adb_keyboard()
        if not self.adbkb_alive():
            self.restart_adbkb(reason="input_text 前体检失败")
        self._assert_adb_ime()
        chunks = self._split_chunks(text)
        # 热身广播：输入连接建立延迟会吞第一条广播，先发一条空广播兜底
        # （2026-08-03 实测：先发空广播可 100% 保住后续首块）
        u_flag = f"--user {self.user_id} " if self.user_id else ""
        self._shell(f"am broadcast {u_flag}-a ADB_INPUT_TEXT --es msg ''")
        time.sleep(random.uniform(0.15, 0.30))
        for i, chunk in enumerate(chunks):
            self._shell(
                f"am broadcast {u_flag}-a ADB_INPUT_TEXT --es msg {shlex.quote(chunk)}")
            if i < len(chunks) - 1:
                # 词块间隔保留（风控教训，勿动）；只把上界从 0.8 收到 0.6
                time.sleep(random.uniform(0.3, 0.6))
        log.debug("input_text chunked: %d chunks, %d chars", len(chunks), len(text))
        # 等最后一块上屏（2026-09-09：0.5+len*0.08 上限 2.0s → 0.25+len*0.05
        # 上限 0.8s；后续 _find_send_btn/验证还有等待，这里不必多睡）
        time.sleep(min(0.8, 0.25 + len(chunks[-1]) * 0.05))

    def _assert_adb_ime(self, force=False):
        """断言式自检：默认 IME 必须是 ADBKeyBoard（IME 锁定方案 §2.2）。
        被系统更新/误操作改掉时自动重设并告警。

        2026-09-09 提速：每次发送查一次（~0.2s），改为 300s 缓存。
        """
        now = time.time()
        if not force and now - getattr(self, "_ime_ok_ts", 0.0) < \
                self._ADBKB_CHECK_TTL_S:
            return
        u_arg = f"--user {self.user_id}" if self.user_id else ""
        cur = self._shell(
            f"settings get --user {self.user_id or 0} secure default_input_method").decode(errors="replace").strip()
        if cur != ADBKB_IME:
            log.warning("default IME is %r, expected %r, re-setting for user %s", cur, ADBKB_IME, self.user_id)
            self._shell(f"ime enable {u_arg} {ADBKB_IME}")
            self._shell(f"ime set {u_arg} {ADBKB_IME}")
        # 绑定活性检查（2026-10-21 事故防线）：ADBKeyBoard 会因 NPE 整体崩溃
        # （ADB_CLEAR_TEXT 在无聚焦输入框时触发，AdbIME.java:157），死后
        # default_input_method 设置不变、上面的检查永远通过，但所有输入
        # 广播丢进黑洞（mCurMethod=null）。这里查真实绑定，死了就尝试救活。
        try:
            bind = self._shell(
                "dumpsys input_method | grep -m1 'mCurMethod='").decode(errors="replace")
        except Exception:  # noqa: BLE001 — 检查失败不阻断输入
            bind = ""
        if bind and "mCurMethod=null" in bind:
            # 只在「有聚焦输入框」时才认为绑定异常；无输入框时 mCurMethod
            # 为 null 是正常的（别乱重启，重启反而打断输入）。
            if self._editor_focused():
                # 有输入框却没绑定 = **真僵尸**（进程活着但输入连接空），
                # 实测 ime set 救不回来，只有 force-stop + ime disable/enable
                # 重建输入法服务才恢复（2026-10-21 反复验证）。
                log.warning("ADBKeyBoard 有输入框却未绑定（僵尸态）→ 重启")
                self.restart_adbkb(reason="有输入框但未绑定")
        self._ime_ok_ts = now

        # 进程级体检：pidof 查不到 = 真的死了（唯一可靠信号）
        if not self.adbkb_alive(force=True):
            self.restart_adbkb(reason="进程不存在")
            self._shell(f"ime set {u_arg} {ADBKB_IME}")

    def clear_text(self, times=40):
        log_op("clear_text")
        # NPE 防线（2026-10-21）：无聚焦输入框时 ADB_CLEAR_TEXT 广播会让
        # AdbIME 整体崩溃（getExtractedText 空指针，进程死亡后所有输入
        # 静默失效一个多小时才定位）。无聚焦就跳过，这条广播本来就无意义。
        if not self._editor_focused():
            log.debug("clear_text: 无聚焦输入框，跳过广播（防 AdbIME NPE 崩溃）")
            return
        if not self.adbkb_alive():
            self.restart_adbkb(reason="clear_text 前体检失败")
        u_flag = f"--user {self.user_id} " if self.user_id else ""
        self._shell(f"am broadcast {u_flag}-a ADB_CLEAR_TEXT")
        self.wait_random(150, 300)
        # 广播偶发不生效（2026-10-21 实测：搜索框残留上次关键词 → 搜出来
        # 全是旧结果 → "无候选行"）。补一刀 IME 无关的硬删除：
        # MOVE_END + times 个 DEL，一次 shell 调用搞定（~0.2s）。
        if times and times > 0:
            keys = " ".join(["123"] + ["67"] * int(min(times, 60)))
            try:
                self._shell(f"input keyevent {keys}")
            except Exception:  # noqa: BLE001
                log.debug("clear_text DEL 兜底失败", exc_info=True)

    def _editor_focused(self) -> bool:
        """当前是否有聚焦的输入框（dumpsys input_method mServedView）。

        查询失败按"已聚焦"处理（保持旧行为，仅多一次崩溃风险），
        由 _assert_adb_ime 的绑定检查兜底发现进程死亡。"""
        try:
            out = self._shell(
                "dumpsys input_method | grep -E '^[[:space:]]*mServedView='").decode(errors="replace")
            return "mServedView=null" not in out and bool(out.strip())
        except Exception:  # noqa: BLE001
            return True

    # ----------------------------------------------------------------- 应用
    def open_wechat(self, timeout_s=10):
        """拉起微信并等待 activity 验证（支持多用户/分身）。"""
        log_op("open_wechat")
        if self.user_id:
            self._shell(f"am start --user {self.user_id} -a android.intent.action.MAIN -c android.intent.category.LAUNCHER -f 0x10200000 {WECHAT_PKG}/.ui.LauncherUI")
        else:
            self._shell(f"monkey -p {WECHAT_PKG} -c android.intent.category.LAUNCHER 1")
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            act = self.get_current_activity()
            if act.startswith(WECHAT_PKG):
                log.debug("wechat foreground: %s", act)
                return act
            time.sleep(0.5)
        raise RuntimeError(f"wechat not in foreground after {timeout_s}s, "
                           f"current={self.get_current_activity()}")

    # ----------------------------------------------------------------- 屏幕
    def wake_and_dim(self):
        """唤醒 + 解 keyguard + 保持常亮 + 最低亮度 + 锁定竖屏（工作态）。"""
        self._shell("input keyevent KEYCODE_WAKEUP")
        self._shell("wm dismiss-keyguard")
        self._shell("svc power stayon true")
        self._shell("settings put system screen_brightness 10")
        # 自动旋转会被传感器/系统改回，横屏会让全部坐标标定失效，每次工作前强制竖屏
        self._shell("settings put system accelerometer_rotation 0")
        self._shell("settings put system user_rotation 0")

    def restore_screen(self):
        """恢复：取消常亮 + 亮度 46（原值）。"""
        self._shell("svc power stayon false")
        self._shell("settings put system screen_brightness 46")


# --------------------------------------------------------------------- 自测
if __name__ == "__main__":
    print("device_ctl.py 不提供自测入口：直接运行会真实操作手机，已禁用。"
              "请用离线单测（假对象）。")
    raise SystemExit(1)
