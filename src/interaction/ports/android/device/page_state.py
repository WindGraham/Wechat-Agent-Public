# -*- coding: utf-8 -*-
"""page_state.py — 页面态判定与「确保回到微信首页」（100% 基于窗口焦点，零 OCR）。

为什么单独抽出来（2026-10-21 用户点题）：
  旧代码靠截图 + OCR 猜页面（找"聊天信息""发送"等字样），既慢又会误判：
  空输入框时没有"发送"字样 → 明明在聊天页却判成别的页 → 反复 back，
  把已经走对的步骤（点对了、搜到了）又退回去，白耗十几秒。

  微信每个页面都有确定的 Activity 名，窗口焦点里直接可读：
      mCurrentFocus=Window{xx u10 com.tencent.mm/com.tencent.mm.ui.LauncherUI}
  读一次 ~0.08s，判定 100% 确定。用户要求：只认两个锚点——
    **桌面**（不是微信在前台）→ 立刻拉起微信；
    **微信首页**（LauncherUI）→ 只有这里才算"可以开始操作"。

  其余微信内部页面（聊天页、聊天信息、搜索、朋友圈…）统一按 Activity 归类，
  需要回首页时按 back（最多 N 次），实在不行点左下角「微信」Tab 兜底。
"""

import logging
import re
import time

log = logging.getLogger("interaction.page_state")

WECHAT_PKG = "com.tencent.mm"

# ---- 状态枚举（字符串常量，便于日志阅读）------------------------------
DESKTOP = "desktop"          # 桌面/其他 App（含别的用户的微信）
WECHAT_LAUNCHER = "wechat_launcher"  # LauncherUI（首页 or Fragment 聊天页，需消歧）
WECHAT_HOME = "wechat_home"  # 微信首页会话列表（LauncherUI）
WECHAT_CHAT = "wechat_chat"  # 聊天页（ChattingUI）
WECHAT_INNER = "wechat_inner"  # 微信内部其它页面（聊天信息/搜索/朋友圈…）
UNKNOWN = "unknown"          # 读不到焦点（黑屏/锁屏/切换瞬间）

_FOCUS_RE = re.compile(
    r"mCurrentFocus=Window\{[^}]*?\s(u\d+)\s+([\w.]+)/([\w.$]+)\}")
#: ActivityRecord{169385739 u10 com.tencent.mm/.ui.LauncherUI t441}
_RESUMED_RE = re.compile(
    r"(?:topResumedActivity|mResumedActivity)=\w+\{[^}]*?\s(u\d+)\s+"
    r"([\w.]+)/([\w.$]+)")

#: 微信首页左下角「微信」Tab（1800x3900 实测）
TAB_WECHAT_XY = (223, 3769)
#: 拉起微信（分身用户 10）的入口 Activity
LAUNCH_ACT = "com.tencent.mm/.ui.LauncherUI"
#: 首页右上角放大镜（2026-10-21 实测：点它 0.07s 即到 FTSMainUI）
HOME_SEARCH_XY = (1604, 193)
#: 备选点（放大镜右侧的「+」附近；只在前者失效时试，且必须靠 Activity 验证）
HOME_SEARCH_XY_ALT = (1690, 195)
#: 微信各页面的 Activity 片段（Activity 判定是零 OCR、零歧义的强信号）
ACT_FTS_MAIN = "fts.ui.FTSMainUI"           # 搜索入口页（输入框 + 最近在搜）
ACT_FTS_RESULT = "fts.ui.FTSBaseUI"         # 全局搜索结果页（兼容旧版）
ACT_FTS_CONV = "fts.ui.FTSConvMessageUI"    # 单会话的「N 条相关的聊天记录」列表
ACT_CHATTING = "chatting.ChattingUI"        # 聊天页
ACT_CHATROOM_INFO = "ChatroomInfoUI"        # 群聊信息页


def device_state(dev):
    """**廉价版**（只读窗口焦点，~0.1s）：只分得清"桌面 / 微信在前台"。

    返回 DESKTOP / WECHAT_LAUNCHER / WECHAT_CHAT / WECHAT_INNER / UNKNOWN。
    LauncherUI 既可能是首页也可能是 Fragment 聊天页，要继续用
    `window_state(deep=True)` 才分得开，所以这里保持原始分类。
    """
    st, act, user = _raw_state(dev)
    return st, act, user


#: 这些窗口"抢焦点"时**不能**当成桌面：输入法、状态栏/通知、权限弹窗。
#: 2026-10-21 实测：输入法起来时 mCurrentFocus 会变成
#: `u10 com.android.adbkeyboard/.AdbKeyboard`，旧代码据此判 DESKTOP → 去拉起
#: 微信 → 拉起又被打断 → 判定"回不到首页"，整轮报废。
_TRANSIENT_PKGS = ("com.android.systemui", "com.android.adbkeyboard",
                   "com.android.inputmethod", "com.android.settings",
                   "com.android.permissioncontroller")


def _raw_state(dev):
    """读 topResumedActivity（优先）→ (state, "pkg/act", user)。"""
    text = ""
    m = None
    for cmd, regex in (
            ("dumpsys activity activities | grep -E "
             "'topResumedActivity|mResumedActivity'", _RESUMED_RE),
            ("dumpsys window | grep mCurrentFocus", _FOCUS_RE)):
        for _attempt in range(2 if regex is _RESUMED_RE else 1):
            try:
                out = dev._shell(cmd)
            except Exception:  # noqa: BLE001
                continue
            text = out.decode(errors="replace") \
                if isinstance(out, bytes) else str(out)
            m = None
            for m in regex.finditer(text):
                pass
            if m is not None:
                break
        if m is not None:
            break
    if m is None:
        return UNKNOWN, "", ""
    user, pkg, act = m.group(1), m.group(2), m.group(3)
    want = f"u{dev.user_id}" if getattr(dev, "user_id", None) else None
    if pkg != WECHAT_PKG or (want and user != want):
        # 输入法/状态栏等瞬时窗口：判"未知"让上层重试，绝不判桌面
        if pkg.startswith(_TRANSIENT_PKGS):
            return UNKNOWN, f"{pkg}/{act}", user
        return DESKTOP, f"{pkg}/{act}", user
    if act.endswith("ui.chatting.ChattingUI"):
        return WECHAT_CHAT, f"{pkg}/{act}", user
    if act.endswith("ui.LauncherUI"):
        return WECHAT_LAUNCHER, f"{pkg}/{act}", user
    return WECHAT_INNER, f"{pkg}/{act}", user


def window_state(dev, deep=True):
    """读窗口焦点 → (state, activity, user)。

    纯 Activity/焦点判定，不发截图、不做 OCR。读不到焦点返回 UNKNOWN。
    """
    st, act, user = _raw_state(dev)
    if not deep or st != WECHAT_LAUNCHER:
        return (WECHAT_HOME if st == WECHAT_LAUNCHER else st), act, user
    # LauncherUI：首页 or Fragment 聊天页？
    # 用**底栏**判别：首页底栏是「微信/通讯录/发现/我」四个 Tab，
    # 聊天页底栏是输入框那一行。只 OCR 底栏窄带（1800x300），~0.2s，
    # 比 detect_page 全屏检测（实测 2.7~3.5s）快一个数量级。
    return (WECHAT_HOME if _is_home_fast(dev) else WECHAT_CHAT), act, user


_HOME_TAB_WORDS = ("通讯录", "发现", "微信", "我")
_CHAT_BAR_WORDS = ("发送", "按住说话", "ADB Keyboard", "发消息")
#: 左上角返回箭头所在小块（x 20~120, y 150~260）。实测「非首页」的
#: 亮像素（灰度>170）约有 190 个，首页恒为 0。
_CHEVRON_BOX = (20, 120, 150, 260)
_CHEVRON_MIN_PX = 60


def _chevron_px(img):
    """左上角返回箭头的亮像素数（1ms，零 OCR）。"""
    try:
        import cv2
        g = cv2.cvtColor(img[_CHEVRON_BOX[2]:_CHEVRON_BOX[3],
                           _CHEVRON_BOX[0]:_CHEVRON_BOX[1]], cv2.COLOR_BGR2GRAY)
        return int((g > 170).sum())
    except Exception:  # noqa: BLE001
        return 0


def _is_home_fast(dev):
    """判别 LauncherUI 上挂的是「首页」还是「聊天页(Fragment)」。

    判据顺序（从硬到软）：

      1. **左上角返回箭头**（像素判定，~1ms，零 OCR）：微信首页是全 app 唯一
         "没有返回箭头"的主页面。有箭头 → 一定不是首页，直接返回 False。
      2. 无箭头 + 标题栏含「微信」（可能带未读数 微信(175)）→ 首页。
         **用"包含"而不是"前缀"**：OCR 对 `微信(175)` 的括号/字形经常出偏差
         （实测读成 `微信(179`、`儆信(175)`），前缀判定会让首页被判成聊天页
         → back → **直接退到桌面**（这是之前最大的时间黑洞：一次误判要 8s
         重新拉起微信，还会把已经走对的步骤全退掉）。
      3. 无箭头 + 标题栏一个字都读不到 → 首页（深色主题下标题常读不出）。
      4. 兜底看底栏「通讯录/发现/我」出现 2 个以上 → 首页。

    判不出来时返回 False（交给上层重试），**绝不靠 back 去试**。
    """
    try:
        from ..perception.ocr_engine import run_ocr
        img = dev.capture_bytes()
        chev = _chevron_px(img)
        if chev >= _CHEVRON_MIN_PX:
            log.debug("_is_home_fast: 左上角有返回箭头（%d px）→ 非首页", chev)
            return False
        items = run_ocr(img[110:300, 100:1700]) or []
        texts = [_norm(it.get("text") or "") for it in items]
        texts = [t for t in texts if t]
        if any("微信" in t for t in texts):
            return True
        if not texts:
            return True
        bottom = run_ocr(img[3600:3900, 0:1800]) or []
        btxt = " ".join((it.get("text") or "") for it in bottom)
        if sum(1 for w in _HOME_TAB_WORDS if w in btxt) >= 2:
            return True
        log.debug("_is_home_fast: 无箭头、标题非微信（%s）→ 非首页", texts[:3])
        return False
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------- 等待原语
#
# 用户点题（2026-10-21）：「有时候没等到刷新出来，就自己退出或者返回了」。
# 根因是每步之间用固定 sleep 猜时间，猜短了就在旧画面上做下一步动作
# （点错行、误判失败、空 back）。这里全部换成「等到目标出现为止」：
#   * Activity 轮询：一次 dumpsys ~70ms，零 OCR，用于「页面是否切换」
#   * 带区 OCR 轮询：流式抓屏取帧 ~0ms + 窄带 GPU OCR ~60~120ms，
#     用于「结果是否渲染出来」——目标一出现，下一轮就能看到（≈0.2s 内）
# 两者都**不会**在超时后擅自 back，只返回 False 交给上层决定。

def act_name(dev):
    """当前 Activity 全名（如 com.tencent.mm/.plugin.fts.ui.FTSMainUI）。"""
    return _raw_state(dev)[1]


def wait_activity(dev, needle, timeout=3.0, poll=0.04):
    """等 topResumedActivity 命中 needle（子串）。返回耗时秒，超时返回 None。"""
    t0 = time.time()
    while True:
        if needle in _raw_state(dev)[1]:
            return time.time() - t0
        if time.time() - t0 >= timeout:
            return None
        time.sleep(poll)


def band_items(dev, band, ocr_fn=None, fresh=True):
    """取一帧新画面 + 只 OCR 指定带区（band=(x0,x1,y0,y1)）。"""
    return _ocr_band(dev, band, ocr_fn=ocr_fn, fresh=fresh)


def wait_band(dev, band, pred, timeout=3.0, poll=0.05, ocr_fn=None):
    """轮询带区 OCR 直到 pred(items, text) 为真。

    返回 (items, 耗时秒)；超时返回 (None, 耗时秒)。text 是带区归一化拼接文本。
    """
    t0 = time.time()
    while True:
        items = band_items(dev, band, ocr_fn=ocr_fn)
        text = _norm(" ".join((it.get("text") or "") for it in items))
        try:
            hit = pred(items, text)
        except Exception:  # noqa: BLE001
            hit = None
        if hit:
            return items, time.time() - t0
        if time.time() - t0 >= timeout:
            return None, time.time() - t0
        time.sleep(poll)


def open_global_search(dev, timeout=2.5, tries=3):
    """首页 → 右上角放大镜 → 确认到搜索页（Activity 判定，不用固定 sleep）。

    只点**一个**固定坐标（1604,193 = 放大镜，实测 0.07s 进 FTSMainUI），
    点不中就在同一位置重试——绝不去点旁边的「+」：那会弹出"发起群聊/扫一扫"
    菜单，实测会把后续所有判定带偏（2026-10-21 录屏回看到）。
    """
    if not ensure_wechat_home(dev):
        log.warning("open_global_search: 回不到微信首页（当前 %s）", act_name(dev))
        return False
    for i in range(tries):
        try:
            dev.tap(*HOME_SEARCH_XY)
        except Exception:  # noqa: BLE001
            continue
        if wait_activity(dev, ACT_FTS_MAIN, timeout) is not None:
            return True
        log.info("open_global_search: 第 %d 次点 %s 没进搜索页（当前 %s）",
                 i + 1, HOME_SEARCH_XY, act_name(dev))
        if not ensure_wechat_home(dev):
            return False
    return False


# ------------------------------------------------------------------ 拉起 / 回首页
def launch_wechat(dev, timeout=8.0, tries=2):
    """拉起（分身用户）微信并等它到前台（带二次确认）。"""
    user_flag = f"--user {dev.user_id} " if getattr(dev, "user_id", None) else ""
    for attempt in range(tries):
        try:
            dev._shell(f"am start {user_flag}-n {LAUNCH_ACT}")
        except Exception:  # noqa: BLE001
            log.warning("拉起微信失败", exc_info=True)
            return False
        t0 = time.time()
        while time.time() - t0 < timeout:
            if device_state(dev)[0] in (WECHAT_LAUNCHER, WECHAT_CHAT,
                                        WECHAT_INNER):
                # 二次确认：前台状态要稳住（实测偶发一闪回桌面）
                time.sleep(0.3)
                if device_state(dev)[0] in (WECHAT_LAUNCHER, WECHAT_CHAT,
                                            WECHAT_INNER):
                    return True
                break
            time.sleep(0.2)
        log.info("拉起微信未稳定在前台（第 %d 次），重试", attempt + 1)
    return False


def ensure_wechat_home(dev, max_backs=6, allow_launch=True):
    """确保停在**微信首页**（零 OCR 判定，除 LauncherUI 上的首页/聊天页消歧）。

    每一步都打日志（页面态 + 动作），方便事后按录屏逐帧复盘；绝不在超时后
    继续盲 back——把"已经走对的步骤"退回去是之前最大的时间黑洞。
    """
    launch_tried = False
    stuck = 0
    last = None
    t0 = time.time()
    for _ in range(max_backs + 6):
        st, act, _user = window_state(dev)
        if st == WECHAT_HOME:
            log.debug("ensure_home: 已到首页（%.2fs）", time.time() - t0)
            return True
        if st == DESKTOP:
            if not allow_launch or launch_tried:
                log.info("ensure_home: 不在微信前台且不许再拉起 → 放弃（%.2fs）",
                         time.time() - t0)
                return False
            launch_tried = True
            log.info("ensure_home: 桌面态，拉起微信")
            if not launch_wechat(dev):
                return False
            continue
        if st == UNKNOWN:
            time.sleep(0.2)
            continue
        if st == last:
            stuck += 1
        else:
            stuck, last = 0, st
        if stuck >= 2:
            # back 无效（聊天页输入框聚焦时第一次 back 只收键盘）→ 点「微信」Tab
            log.info("ensure_home: %s 连按 back 无效 → 点底部「微信」Tab", st)
            dev.tap(*TAB_WECHAT_XY)
            time.sleep(0.4)
            stuck = 0
            continue
        # back 前二次确认：页面还在切换/动画中时读到的是"过渡帧"，
        # 这时按 back 会把刚回到的首页再退一层（实测直接退到桌面）。
        time.sleep(0.08)
        st2 = window_state(dev)[0]
        if st2 == WECHAT_HOME:
            return True
        if st2 != st:
            log.debug("ensure_home: 状态在 %s→%s 变动，本轮不 back", st, st2)
            continue
        log.debug("ensure_home: %s(%s) → back", st, act.split('/')[-1])
        try:
            dev.back()
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.35)
    st = window_state(dev)[0]
    log.info("ensure_home: 步数用尽，最终 %s", st)
    return st == WECHAT_HOME


def ensure_wechat_chat(dev, session_name="", enter_fn=None):
    """确保停在某个聊天页。"""
    if window_state(dev)[0] == WECHAT_CHAT:
        return True
    if not ensure_wechat_home(dev):
        return False
    if not session_name or enter_fn is None:
        return False
    try:
        r = enter_fn(session_name)
        ok = bool(getattr(r, "success", False))
    except Exception:  # noqa: BLE001
        log.warning("enter_session(%r) 失败", session_name, exc_info=True)
        return False
    return ok and window_state(dev)[0] == WECHAT_CHAT


# ======================================================================
# 会话导航（Activity 验证版）：首页搜索 → 点结果 → 确认进对会话
#
# 为什么不复用 WeChatTools.enter_session：那条老链路每一步都要截图 + OCR 做
# 决策（标题条名字匹配、列表扫描、逐屏找会话），实测进一个会话 15~40s，
# 且标题 OCR 常把「示例群E」读成「立て航不次唱叶」→ 明明进了却判失败
# → 回首页重搜，越弄越慢（2026-10-21 用户点题）。
# 这里只保留两处 OCR（找首页搜索框、在结果列表里挑行），其余全部走
# topResumedActivity 判定，实测 3~5s 且可重试。
# ======================================================================

# 注意：首页搜索图标坐标只有上面 HOME_SEARCH_XY 一处定义（(1604,193)）。
# 曾在这里又写了一份 (900,150) 兜底值，把它覆盖掉，结果每次都在点标题栏
# → 三次重试全失败（2026-10-21 实测日志：第1/2/3次点 (900,150) 没进搜索页）。
#: 搜索结果列表带区
_SEARCH_RESULT_BAND = (0, 1800, 280, 1600)


def _ocr_band(dev, band, ocr_fn=None, fresh=True):
    """截一帧只 OCR 指定带区，返回带全屏坐标的 items。

    fresh=True 时先等一帧新画面再截：动作后立刻截帧常拿到旧画面。
    """
    x0, x1, y0, y1 = band
    if ocr_fn is None:
        from ..perception.ocr_engine import run_ocr as ocr_fn
    if fresh:
        try:
            dev.fresh_frame()
        except Exception:  # noqa: BLE001
            pass
    img = dev.capture_bytes()
    items = ocr_fn(img[y0:y1, x0:x1]) or []
    for it in items:
        it["cx"] = it.get("cx", 0) + x0
        it["cy"] = it.get("cy", 0) + y0
    return items


def _norm(s):
    import unicodedata
    return "".join(unicodedata.normalize("NFKC", s or "").split()).lower()


def open_session(dev, name, ocr_fn=None, timeout=6.0):
    """打开会话（Activity 验证）。返回 True/False。

    流程：确保微信首页 → 点搜索 → 输入会话名 → 结果列表挑行 → 点开
    → 轮询 topResumedActivity 直到 ChattingUI。
    """
    if not name:
        return False
    if not ensure_wechat_home(dev):
        log.warning("open_session(%r): 无法回到微信首页", name)
        return False

    # 1) 首页右上角放大镜 → 等 FTSMainUI（Activity 验证，不再盲 sleep）
    if not open_global_search(dev):
        log.warning("open_session(%r): 打不开搜索页", name)
        return False
    try:                              # 再点一次输入框，确保聚焦（微信搜索页）
        from .. import layout as _L
        dev.tap_rect(_L.SEARCH_INPUT)
        dev.clear_text()
    except Exception:  # noqa: BLE001
        pass

    # 2) 输入会话名 + **回读验证**（广播被吞是常态，不验证就会用旧词去搜）
    if not type_and_verify(dev, name, ocr_fn=ocr_fn,
                           refocus_xy=(900, 195)):
        log.warning("open_session(%r): 输入未落屏，放弃", name)
        return False

    # 3) 结果列表挑行：名字精确/前缀优先
    nn = _norm(name)
    target = None
    for _ in range(8):
        items = _ocr_band(dev, _SEARCH_RESULT_BAND, ocr_fn)
        best = None
        for it in items:
            t = _norm(it.get("text"))
            if not t or nn not in t:
                continue
            score = 0 if t == nn else (1 if t.startswith(nn) else
                                       (2 if len(t) <= len(nn) + 4 else 9))
            if score >= 9:
                continue
            cy = it.get("cy", 0)
            if cy < 300:            # 顶部输入框/分类栏
                continue
            if best is None or score < best[0]:
                best = (score, int(it["cx"]), int(cy))
        if best is not None:
            target = (best[1], best[2])
            break
        time.sleep(0.25)
    if target is None:
        log.warning("open_session(%r): 搜索结果里没有该会话", name)
        return False

    # 4) 点开 → Activity 验证
    dev.tap(*target)
    t0 = time.time()
    while time.time() - t0 < timeout:
        if window_state(dev)[0] == WECHAT_CHAT:
            try:
                dev.wait_stable(quiet_s=0.12, timeout=1.0)
            except Exception:  # noqa: BLE001
                time.sleep(0.15)
            return True
        time.sleep(0.1)
    log.warning("open_session(%r): 点结果后未进入聊天页", name)
    return False


#: 微信搜索页输入框那一行（文字基线 cy≈221，高 ~50px）。带区越窄 OCR 越快。
SEARCH_BOX_BAND = (185, 275, 0, 1500)
#: 微信搜索框右侧的"清除"按钮（1800x3900 实测）
SEARCH_CLEAR_XY = (1703, 219)


def _clean_alnum(s):
    """只留字母/数字/汉字（吃掉 OCR 带进来的图标符号、全角标点）。"""
    return "".join(ch for ch in (s or "") if ch.isalnum())


def type_and_verify(dev, text, ocr_fn=None, band=SEARCH_BOX_BAND,
                    tries=2, settle=0.0, refocus_xy=None, appear_timeout=2.5,
                    clear_xy=SEARCH_CLEAR_XY):
    """输入文本并**确认真的进了输入框**（回读验证，失败自动重试）。

    为什么必须验证：ADBKeyBoard 的广播会被吞，也会**延迟 1~2s** 才生效
    （2026-10-21 实测：广播返回后立刻截帧还是占位符，1s 后同一帧已有全文）。
    固定 sleep 猜不准；只读一次也会把"还没到"误判成"没到"，于是清空重打，
    搜索框里最后要么是空的、要么是重复文字（用户点题的"输入的文字是错的"）。

    做法就是最笨但最准的那一种：**广播 → 轮询回读，直到出现为止**。
    带区窄（y185~275）时单次 GPU OCR ~0.25s，也就是 4Hz 的确认频率，
    文字落屏后 ~0.3s 内必然看到；期间不做任何清空/重打，避免自伤。

    band 传参约定 **(y0, y1, x0, x1)**，内部转成 _ocr_band 要的 (x0,x1,y0,y1)。
    """
    need = _norm(text)
    if not need:
        return True
    by0, by1, bx0, bx1 = band
    band_ocr = (bx0, bx1, by0, by1)
    n = _clean_alnum(need)
    if not n:
        return False
    head = n[:max(2, min(len(n), 4))]

    def _ok(items):
        for it in items:
            t = _clean_alnum(_norm(it.get("text") or ""))
            if not t or len(t) > len(n) + 4:
                continue
            if t == n or n in t:
                return True
            if len(head) >= 2 and head in t:
                return True
        return False

    def _clear():
        if clear_xy:
            try:
                dev.tap(*clear_xy)      # 「清除 X」：一次点击 ~50ms
                return
            except Exception:  # noqa: BLE001
                pass
        try:
            dev.clear_text()            # 兜底：广播 + 多次 DEL（慢但通用）
        except Exception:  # noqa: BLE001
            pass

    if refocus_xy:                       # 先点一下输入框，建立输入连接
        try:
            dev.tap(*refocus_xy)
        except Exception:  # noqa: BLE001
            pass
    _clear()                             # 先清空：只留这次输入，判定才干净
    for i in range(tries):
        try:
            dev.input_text_fast(text, settle=settle, warmup=False)
        except AttributeError:
            dev.input_text(text)
        except Exception:  # noqa: BLE001
            log.warning("type_and_verify: 输入抛异常", exc_info=True)
        t0 = time.time()
        while True:
            items = _ocr_band(dev, band_ocr, ocr_fn)
            if _ok(items):
                log.debug("type_and_verify: 第 %d 次输入落屏（%.2fs）",
                          i + 1, time.time() - t0)
                return True
            if time.time() - t0 >= appear_timeout:
                log.info("type_and_verify: 第 %d 次 %.1fs 内未落屏（读到 %s）",
                         i + 1, appear_timeout,
                         [it.get("text") for it in items][:2])
                break
        if i < tries - 1:
            _clear()
    return False
