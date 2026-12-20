# -*- coding: utf-8 -*-
"""wechat_tools.py — 端口工具层：把微信封装成语义化工具（发送/导航/滚动/读屏）。

每个工具 = 动作 + 状态查询，返回 ToolResult（含页面文字描述 + 可用动作）。
仅适配 OnePlus 6T (1080x2340, 深色模式) + 微信 8.0.76。

依赖：..device.device_ctl（DeviceCtl）、..perception.state_builder /
..perception.ocr_engine（V2 感知层）。
硬性约束：截图即读即删（capture_bytes 内存截图 + 内存解析，全程不落盘）。
"""

# 本模块直接连接真实手机：以脚本方式直接运行没有任何安全的自测可做
# （旧自测脚本会真实发消息，已移除）。闸门放在 import 之前——直接运行时
# 包相对 import 必然失败，必须先拦住并给出说明。
if __name__ == "__main__":
    print("wechat_tools.py 不提供自测入口：直接运行会真实操作手机微信，已禁用。"
          "请用离线单测（假 dev）验证逻辑。")
    raise SystemExit(1)

import logging
import os
import random
import time
import threading
from dataclasses import dataclass, field
from typing import List, Optional

from ..device.device_ctl import DeviceCtl, WECHAT_PKG
from ..perception.state_builder import build_state as _v2_build_state
from ..perception.ocr_engine import run_ocr as _v2_run_ocr
from ..device import layout
from ..device.adaptive_layout import detect_input_bar, detect_send_btn, detect_home_search

log = logging.getLogger("wechat_tools")

# ------------------------------------------------------------------ 坐标常量
# 聊天页输入栏/发送按钮坐标全部走 layout.py 两态常量（未聚焦/聚焦），
# 不再保留裸坐标：IME 锁定 ADBKeyBoard 后点击输入框不弹键盘，
# 聚焦后 "ADB Keyboard {ON}" 细条把输入栏顶起 ~115px（layout.py 头部注释）。
# 触屏动作只准 tap_rect/swipe_zone（layout.py 第 8 行约定），裸坐标 tap 视为违规。

MAX_LIST_SCROLLS = 5            # enter_session 列表最多下翻屏数
MAX_BACK_TO_HOME = 5            # enter_session 回首页最多按 BACK 次数
# 2026-09-09 用户实测：从搜索结果进入的会话，BACK 会先回到**搜索结果页**，
# 还要再 BACK 一次才到首页（否则看不到搜索键）——3 次不够，改 5。
CONF_THRESHOLD = 0.5            # OCR 平均置信度低于此值重截图一次

#: 微信搜索页（搜索结果）所在 Activity 标记：页面识别会把搜索结果页误判成
#: 「会话页」（标题正好等于搜的会话名），只靠 page.type+title 会**假成功**
#: （2026-09-09 真机实测：搜索「示例群J」后停在 FTSMainUI，却被判为已进会话，
#: 随后按搜索结果行坐标点击，落到别的条目上）。用 Activity 名兜底判定。
_SEARCH_ACTIVITY_MARK = "plugin.fts"


# ------------------------------------------------------------------ ToolResult
@dataclass
class ToolResult:
    success: bool
    page: str = ""
    title: str = ""
    description: str = ""
    available_actions: List[str] = field(default_factory=list)
    error: Optional[str] = None

    def summary(self):
        head = f"[{'OK' if self.success else 'FAIL'}] {self.page} | {self.title}"
        if self.error:
            head += f" | error={self.error}"
        return head


# 名字匹配逻辑已下沉到 shared/name_match.py（scanner/sender 共用），
# 此处 re-export 保持向后兼容
from .....shared.name_match import (  # noqa: E402,F401
    _norm, _fold, _elide_match, _name_match, _name_match_loose)


# ------------------------------------------------------------------ 主类
def _rt_float(key, default):
    """读 config/runtime.json 的数值旋钮（热读，失败用默认）。

    路径：src/interaction/ports/android/action/wechat_tools.py → 6 层到项目根
    （和 sender.py 同款，别少算一层——少一层会静默读不到、配置永不生效）。
    """
    try:
        import json
        root = os.path.abspath(__file__)
        for _ in range(6):
            root = os.path.dirname(root)
        with open(os.path.join(root, "config", "runtime.json"),
                  encoding="utf-8") as f:
            return float(json.load(f).get(key, default))
    except (OSError, ValueError, TypeError):
        return default


class WeChatTools:
    def __init__(self):
        self.dev = DeviceCtl()
        # 每个会话见过的消息集合 {(sender, content)}，用于标 "(新)"
        self._seen_msgs = {}
        # 手机操作互斥锁：proxy 线程和交互层线程共用同一台手机，
        # 所有对外操作需持有此锁（防并发抢手机 —— 2026-08-11 朋友圈接线）
        # 使用 RLock：post_text_moments 持锁期间内部也会调 WeChatTools 方法
        self._phone_lock = threading.RLock()
        # 语音态缓存（2026-09-09 提速）：_in_voice_mode 一次 2.1s（截图+条带
        # OCR），每发一条都查纯浪费。TTL 内复用上次结论，发送失败时强制重查。
        self._voice_mode_cache = (0.0, False)
        # 引用预览条残留标记：只有刚失败过引用流程才需要每轮清（省 0.7s/条）
        self._quote_preview_dirty = False
        self._last_activity = ""       # 最近一次非聊天页的 Activity 名（排查用）

    # ---------------------------------------------------------- 截图 + 解析
    def _snap(self, retry_low_conf=True):
        """截图 -> 解析 -> 删除截图。unknown / 低置信度重截一次。返回 state dict。"""
        state = self._snap_once()
        ptype = state.get("page", {}).get("type", "")
        conf = state.get("meta", {}).get("confidence", 0.0)
        if retry_low_conf and (ptype == "wechat_unknown" or conf < CONF_THRESHOLD):
            log.info("low quality parse (type=%s conf=%.3f), recapture", ptype, conf)
            self.dev.wait_random(400, 800)
            state2 = self._snap_once()
            conf2 = state2.get("meta", {}).get("confidence", 0.0)
            # 取更好的那份
            if state2.get("page", {}).get("type") != "wechat_unknown" or conf2 > conf:
                state = state2
        return state

    def _snap_once(self):
        """内存截图 -> V2 感知层解析。全程不落盘，无需清理临时文件。"""
        return _v2_build_state(self.dev.capture_bytes())

    def parse_state(self, img):
        """解析已截好的帧（frame_bus 复用同一帧，避免二次截图）。"""
        return _v2_build_state(img)

    # ---------------------------------------------------------- 描述生成
    def _describe(self, state, mark_new=False):
        """state dict -> (description, available_actions[str])。"""
        page = state.get("page", {})
        ptype = page.get("type", "")
        title = page.get("title", "")
        elements = state.get("elements", [])

        if ptype == "wechat_home":
            lines = ["当前页面：微信首页", "底部导航：微信 | 通讯录 | 发现 | 我", "",
                     "会话列表："]
            for i, e in enumerate(elements, 1):
                if e.get("type") != "session_item":
                    continue
                seg = f"{i}. {e.get('label', '?')}"
                unread = e.get("unread_count", 0)
                if e.get("mention_me"):
                    seg += "[有人@我]"
                if unread > 0:
                    seg += f"（{unread}条未读）"
                elif unread == -1:
                    seg += "（有未读）"
                preview = e.get("last_message", "")
                tm = e.get("last_message_time", "")
                if preview:
                    seg += f"：{preview}"
                if tm:
                    seg += f" {tm}"
                lines.append(seg)
            desc = "\n".join(lines)
        elif ptype == "wechat_chat":
            kind = f"群聊，{page['member_count']}人" if page.get("member_count") else "私聊"
            lines = [f"当前页面：与{title}的聊天", f"聊天对象：{title}（{kind}）", "",
                     "消息列表（从旧到新）："]
            seen = self._seen_msgs.setdefault(title, set())
            first_visit = not seen
            for e in elements:
                if e.get("type") == "time_divider":
                    continue
                if e.get("type") == "message_bubble":
                    sender = "我" if e.get("is_mine") else e.get("sender", "?")
                    content = (e.get("content") or "").replace("\n", " / ")
                    tm = e.get("time_hint") or "--:--"
                    key = (sender, content)
                    new_mark = ""
                    if mark_new and not first_visit and key not in seen:
                        new_mark = "（新）"
                    seen.add(key)
                    lines.append(f"[{tm}] {sender}：{content}{new_mark}")
                elif e.get("type") == "pinned_message":
                    lines.append(f"[置顶] {e.get('content', '')}")
                elif e.get("type") == "system_message":
                    lines.append(f"[系统] {e.get('content', '')}")
            if len(lines) == 4:
                lines.append("（当前屏幕无消息）")
            desc = "\n".join(lines)
        else:
            raw = ""
            for e in elements:
                if e.get("type") == "raw_ocr_text":
                    raw = e.get("content", "")
                    break
            desc = f"当前页面：{title or '未知'}（{ptype}）\n原始OCR文本：\n{raw}"

        actions = []
        for a in state.get("available_actions", []):
            act = a.get("action", "")
            tgt = a.get("target") or a.get("text") or a.get("path")
            actions.append(f'{act}("{tgt}")' if tgt else f"{act}()")
        return desc, actions

    def _result(self, state, success=True, error=None, mark_new=False):
        page = state.get("page", {})
        desc, actions = self._describe(state, mark_new=mark_new)
        return ToolResult(success=success, page=page.get("type", ""),
                          title=page.get("title", ""), description=desc,
                          available_actions=actions, error=error)

    def _fail(self, error, state=None):
        log.warning("tool failed: %s", error)
        if state is None:
            try:
                state = self._snap()
            except Exception:
                state = {"page": {"type": "", "title": ""},
                         "elements": [], "available_actions": []}
        return self._result(state, success=False, error=error)

    # ---------------------------------------------------------- 工具 1
    def open_wechat(self):
        """打开微信（已在前台则直接用），返回当前页面描述。"""
        with self._phone_lock:
            log.info("tool call: open_wechat()")
            try:
                act = self.dev.get_current_activity()
                if not act.startswith(WECHAT_PKG):
                    self.dev.open_wechat()
                    self.dev.wait_random(800, 1500)
                state = self._snap()
            except Exception as e:
                return self._fail(f"打开微信失败: {e}")
            r = self._result(state)
            log.info("open_wechat -> %s", r.summary())
            return r

    # ---------------------------------------------------------- 工具 2
    def enter_session(self, name):
        """进入指定会话：列表当前屏 -> 下翻最多 5 屏 -> 搜索 fallback。"""
        with self._phone_lock:
            log.info("tool call: enter_session(%r)", name)
            try:
                return self._enter_session(name)
            except Exception as e:
                log.exception("enter_session exception")
                return self._fail(f"进入会话异常: {e}")

    def _wechat_in_foreground(self):
        """微信是否在前台：读 dumpsys window 的 mCurrentFocus 判定。
        读不到/解析失败按「不在前台」处理（保守，走 open_wechat 兜底）。"""
        try:
            act = self.dev.get_current_activity()
        except Exception:  # noqa: BLE001
            # 前台判定失败不阻断主流程，按不在前台保守处理
            log.warning("get_current_activity 失败，按不在前台处理")
            return False
        return bool(act) and act.startswith(WECHAT_PKG)

    def _open_wechat_safe(self):
        """dev.open_wechat 包装：吞异常返回 bool，失败不阻断主流程。"""
        try:
            self.dev.open_wechat()
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("open_wechat 失败: %s", e)
            return False

    def _dismiss_blocking_popup(self):
        """前台被弹层挡住时按一次 BACK 收掉（微信自己弹的长按菜单/对话框）。

        2026-09-09 实测：长按菜单 OCR 没认出来 → 菜单留在屏上变 PopupWindow
        → `get_current_activity()` 返回 `PopupWindow:xxx` → `open_wechat()`
        也抢不回前台（它只能把已有 Activity 栈拉到前面）→ 之后所有导航都报
        "微信不在前台"，一直空转。判定依据：焦点是 PopupWindow/Dialog 且
        mFocusedApp 仍是微信 → BACK 收掉。
        """
        try:
            dump = self.dev._shell(
                "dumpsys window | grep -E 'mCurrentFocus|mFocusedApp'"
            ).decode(errors="replace")
        except Exception:  # noqa: BLE001
            return False
        if not any(k in dump for k in ("PopupWindow", "Dialog")):
            return False
        if WECHAT_PKG not in dump:
            return False
        log.info("前台被弹层挡住（PopupWindow/Dialog），按一次 BACK 收掉")
        self.dev.back()
        self.dev.wait_random(300, 600)
        return True

    def _ensure_wechat_foreground(self):
        """确保微信在前台并返回一份新 state；失败返回 None。

        先读 Activity（dumpsys mCurrentFocus）确认前台，不在前台才
        open_wechat（绝不盲按 BACK）；open_wechat 失败重试 1 次。
        被微信自己的弹层挡住时先 BACK 收掉再试（2026-09-09 实测补充）。
        """
        for attempt in range(2):
            if self._wechat_in_foreground():
                return self._snap()
            self._dismiss_blocking_popup()
            if self._wechat_in_foreground():
                return self._snap()
            log.info("微信不在前台，open_wechat 拉起（第 %d 次）", attempt + 1)
            if not self._open_wechat_safe():
                if attempt == 0:
                    self.dev.wait_random(600, 1000)
                    continue
                return None
            self.dev.wait_random(800, 1500)
        return None

    @staticmethod
    def _empty_state():
        """构造空 state（前台判定失败时给 ToolResult 一个可渲染的占位）。"""
        return {"page": {"type": "", "title": ""},
                "elements": [], "available_actions": []}

    #: Activity 名 → 页面类型（导航用轻量判定，替代 11.5s 的 _snap）
    _ACT_MAP = (
        ("ui.chatting.ChattingUI", "wechat_chat"),
        ("ui.LauncherUI", "wechat_home"),
        ("plugin.fts", "wechat_search"),
    )

    def _page_probe(self, with_title=True):
        """轻量页面判定（约 0.4s）：Activity 名 + 标题条裁剪 OCR。

        2026-09-09 导航提速：`enter_session` 原来每一步都调 `_snap()`
        （实测 11.5s：截图 + 全屏 OCR + 状态构建），进一次会话要 40s+。
        这里只取"页面类型 + 标题"这两个导航真正需要的字段：
          - Activity 判定（0.12s）拿类型；
          - 只有聊天页才裁标题条 OCR（0.3s）拿标题。
        返回 (page_type, title)；Activity 读不到返回 ("", "")。
        """
        try:
            act = self.dev.get_current_activity() or ""
        except Exception:  # noqa: BLE001
            return "", ""
        ptype = ""
        title = ""
        for mark, name in self._ACT_MAP:
            if mark in act:
                ptype = name
                break

        # 平板/折叠屏模式：聊天页可能作为 Fragment 运行在 LauncherUI 中
        if ptype == "wechat_home":
            try:
                from ..perception.page_detector import detect_page
                p = detect_page(self.dev.capture_bytes())
                if p.type == "wechat_chat":
                    ptype = "wechat_chat"
                    title = p.title or ""
            except Exception:
                pass

        if not title and with_title and ptype == "wechat_chat":
            try:
                from ..perception import layout_consts as LC
                img = self.dev.capture_bytes()
                crop = img[LC.TITLE_Y0 - 20:LC.TITLE_Y1 + 20, 150:950]
                items = _v2_run_ocr(crop)
                title = "".join((it.get("text") or "").strip()
                                for it in items)
            except Exception:  # noqa: BLE001
                log.debug("_page_probe 标题 OCR 失败（按空标题处理）")
        return ptype, title

    def _enter_session(self, name):
        """进会话（2026-09-09 导航提速版）。

        旧实现每一步都用 `_snap()`（11.5s 全量感知）判定页面，进一次会话
        实测 42.5s。现在改用 `_page_probe()`（Activity + 标题条，约 2s）：
          1) 轻量探测是否已在目标会话；
          2) 回首页只用 Activity 判定，每步 0.12s；
          3) **搜索优先**（确定性高、不依赖列表滚动），列表扫描降为兜底。
        """
        ptype, title = self._page_probe()
        state = None
        if not ptype:
            # Activity 读不到：退回全量前台确认（少见）
            state = self._ensure_wechat_foreground()
            if state is None:
                return self._fail("微信不在前台", self._empty_state())
            ptype, title = state["page"]["type"], state["page"]["title"]

        # 已在目标会话里
        if ptype == "wechat_chat" and _name_match_loose(title, name) \
                and not self._in_search_page():
            return self._result(state or self._empty_state(), mark_new=True)

        # 回到首页：每步只探 Activity（0.12s），不再 _snap
        # 2026-10-20 修复：深返回栈（查找聊天记录跳转后的落地页能有 5+ 层）
        # 每步动画期 dumpsys 会**瞬时返回空 Activity**——旧实现把它当"不在
        # 前台"走 _ensure_wechat_foreground（秒级 _snap），吃掉返回次数，
        # 5 次机会没按够 BACK → 误判"无法回到微信首页"。现在空读只等拍重探
        # （不占次数），连续多次空读才怀疑真掉出微信。
        # 回首页/拉起微信：统一交给 page_state.ensure_wechat_home（Activity 驱动、
        # 桌面自动拉起、内部页面按 back、连续无效点左下角「微信」Tab）。
        # 旧实现自己数 back 次数，会在"Activity 瞬时读空"时盲按把微信按退到桌面
        # （2026-10-21 实测：进 示例群I 失败后 state=desktop）。
        try:
            from ..device.page_state import ensure_wechat_home, WECHAT_HOME
            if not ensure_wechat_home(self.dev):
                return self._fail("无法回到微信首页", self._empty_state())
        except Exception:  # noqa: BLE001 — page_state 异常时退回旧逻辑
            log.warning("ensure_wechat_home 异常，退回旧回首页逻辑", exc_info=True)
            unknown_act = 0
            for _ in range(MAX_BACK_TO_HOME * 2):
                ptype, title = self._page_probe(with_title=False)
                if ptype == "wechat_home":
                    break
                if not ptype:
                    unknown_act += 1
                    self.dev.wait_random(500, 800)
                    if unknown_act >= 3:
                        break
                    continue
                unknown_act = 0
                self.dev.back()
                self.dev.wait_random(400, 800)
            else:
                pass
            if self._page_probe(with_title=False)[0] != "wechat_home":
                return self._fail("无法回到微信首页", self._empty_state())

        # 搜索优先：一次输入 + 一次 OCR 就能命中，不用逐屏扫列表。
        # 需要 dev 能输入文字（离线替身可能没 input_text → 直接走列表路径，
        # 行为与旧版一致）；搜索异常同样退回列表，绝不阻断进会话。
        if callable(getattr(self.dev, "input_text", None)):
            try:
                r = self._search_session(name)
                if r.success:
                    return r
                log.info("搜索未命中 %r，退回列表扫描", name)
            except Exception:  # noqa: BLE001
                log.exception("搜索进会话异常，退回列表扫描")

        # 列表查找兜底（当前屏 + 下翻最多 MAX_LIST_SCROLLS 屏）
        state = self._snap()
        seen_labels = set()
        for scroll_i in range(MAX_LIST_SCROLLS + 1):
            hit = self._find_session_item(state, name)
            if hit:
                pos = hit["position"]
                log.info("found %r in list (scroll %d), tap", name, scroll_i)
                self.dev.tap_rect(layout.Rect(pos["x"], pos["y"],
                                              pos["w"], pos["h"]))
                self.dev.wait_random(500, 900)
                return self._verify_entered(name)
            labels = tuple(e.get("label", "") for e in state.get("elements", [])
                           if e.get("type") == "session_item")
            if scroll_i == MAX_LIST_SCROLLS or labels and labels[-3:] and \
                    set(labels).issubset(seen_labels):
                break
            seen_labels.update(labels)
            self.dev.swipe_zone(layout.HOME_LIST_ZONE, direction="up",
                                length_ratio=(0.55, 0.75))   # 列表下翻
            self.dev.wait_random(400, 800)
            state = self._snap()
        return self._fail(f"找不到会话：{name}（搜索与列表均未命中）", state)

    @staticmethod
    def _find_session_item(state, name):
        best = None
        for e in state.get("elements", []):
            if e.get("type") != "session_item" or e.get("partial"):
                continue            # 残缺条目（屏幕边缘截断）不作进入候选
            if _norm(e.get("label")) == _norm(name):
                return e            # 精确匹配优先
            if best is None and _name_match(e.get("label"), name):
                best = e
        return best

    #: 搜索结果页的分区标题行（OCR 文本）。这些行本身不是会话，且它们下方的
    #: 命中很可能属于"聊天记录"分区——点开会进"聊天记录"搜索页而不是会话。
    _SEARCH_SECTION_LABELS = frozenset({
        "搜索指定内容", "联系人", "群聊", "聊天记录", "公众号", "朋友圈",
        "相关聊天记录", "更多", "搜一搜",
    })

    def _search_session(self, name):
        """搜索进会话（2026-09-09 鲁棒性加固）。

        搜索结果页里含目标名的行有三类：
          1) 会话行：文本 ≈ 会话名（如"示例群C"）；
          2) 聊天记录行：文本是"发送者: 正文"，命中只是正文里出现了目标名；
          3) 分区标题行（"聊天记录"/"联系人"）。
        旧实现按 y 取最靠上的一条：命中 2) 会点进"聊天记录"页（不是会话），
        实测 `enter_session('示例群C')` 因此失败、再回落到 ~70s 的
        列表扫描。现在改为：
          - 候选打分：精确 > 前缀 > 名字带后缀 > 命中在正文里；分区标题剔除；
          - 逐个候选重试（验证没过就回首页重搜试下一个）；
          - 全名搜不到时，用 `_norm` 去掉括号后缀的名字再搜一次（"交流一下"）。
        全部失败时返回最后一次失败结果（由 `_enter_session` 决定是否退列表）。
        """
        queries = [name]
        base = _norm(name)
        if base and base != name:
            queries.append(base)

        last_fail = None
        for q in queries:
            for attempt in range(2):
                hits = self._search_type_and_ocr(q)
                if hits is None:
                    break
                cands = self._rank_search_hits(hits, name)
                if not cands:
                    log.warning("search %r: 无候选行（OCR %d 行）", q, len(hits))
                    self.dev.back()
                    self.dev.wait_random(600, 1000)
                    break
                hit = cands[min(attempt, len(cands) - 1)]
                log.info("search %r hit#%d: %r at (%.0f,%.0f)", q, attempt,
                         hit["text"], hit["cx"], hit["cy"])
                self.dev.tap_rect(layout.Rect(int(hit["cx"]) - 60,
                                              int(hit["cy"]) - 40, 120, 80))
                self.dev.wait_random(600, 1000)
                r = self._verify_entered(name)
                if r.success:
                    return r
                last_fail = r
                log.info("search %r hit#%d 未进会话（%s），回首页重搜试下一个",
                         q, attempt, r.error)
                self._back_to_home_fast()
        # 彻底失败前确保回首页：`_enter_session` 接下来要走列表扫描兜底，
        # 若停在搜索页/聊天记录页，列表扫描必然落空（2026-09-09 审查发现）。
        self._back_to_home_fast()
        return last_fail or self._fail(f"找不到会话：{name}（列表和搜索均无）",
                                       self._empty_state())

    def _search_type_and_ocr(self, query):
        """打开搜索页 → 清空输入框 → 输入关键词 → 全屏 OCR。失败返回 None。"""
        try:
            # 优先自适应定位右上角放大镜搜索按钮，失败则回退常量
            try:
                search_btn_rect = detect_home_search(self.dev.capture_bytes())
                self.dev.tap_rect(search_btn_rect)
            except Exception:
                self.dev.tap_rect(layout.HOME_SEARCH)
            self.dev.wait_random(500, 900)
            self.dev.tap_rect(layout.SEARCH_INPUT)
            self.dev.wait_random(250, 500)
            # 清空历史搜索词：搜索框可能保留上一次 query，直接输入会变成
            # "示例群J示例群C" → 无结果（2026-09-09 实测疑似）。
            try:
                self.dev.clear_text()
                self.dev.wait_random(120, 250)
            except Exception:  # noqa: BLE001 — 替身/设备不支持则忽略
                log.debug("search: clear_text 不可用，跳过")
            self.dev.input_text(query)
            self.dev.wait_random(600, 1000)
            return self._full_ocr()
        except Exception:  # noqa: BLE001
            log.exception("搜索页输入/OCR 失败（query=%r）", query)
            return None

    @staticmethod
    def _plain_text(s):
        """NFKC + 去空白（不做括号截断）：用于分区标题比对。"""
        import unicodedata
        return "".join(unicodedata.normalize("NFKC", s or "").split())

    def _rank_search_hits(self, ocr_items, name):
        """搜索结果行打分排序：会话行优先，聊天记录行/分区标题靠后或剔除。"""
        nn = _fold(_norm(name))
        if not nn:
            return []
        scored = []
        for it in ocr_items:
            raw = (it.get("text") or "").strip()
            t = _fold(_norm(raw))
            if not t or it.get("cy", 0) <= 280 or nn not in t:
                continue
            if self._plain_text(raw) in self._SEARCH_SECTION_LABELS:
                continue
            if t == nn:
                score = 0
            elif t.startswith(nn):
                score = 1
            elif len(t) <= len(nn) + 4:
                score = 2            # 名字带后缀（成员数等）的会话行
            else:
                score = 3            # 命中在正文里：聊天记录行
            scored.append((score, it.get("cy", 0), it))
        scored.sort(key=lambda x: (x[0], x[1]))
        return [it for _s, _y, it in scored]

    def _back_to_home_fast(self, max_back=5):
        """快速回首页（只用 Activity 判定，每步约 0.12s）。

        从搜索结果进入的会话，BACK 先回**搜索结果页**（Activity 仍含 plugin.fts），
        要再 BACK 一次才到首页，所以上限放到 5 次。
        Activity 连续两次读不到时不再盲按——在首页盲按 BACK 会退出微信。
        """
        # 2026-10-21：改用 window_state（窗口焦点，含用户维度），
        # 比 _page_probe 的 Activity 映射更准，也不会把"别的用户的微信"当自己。
        try:
            from ..device.page_state import window_state, WECHAT_HOME, UNKNOWN
        except Exception:  # noqa: BLE001
            window_state = None
        if window_state is not None:
            st, _act, _u = window_state(self.dev)
            if st == WECHAT_HOME:
                return True
            if st == UNKNOWN:            # 切换瞬间读不到，等一下再判
                time.sleep(0.25)
                if window_state(self.dev)[0] == WECHAT_HOME:
                    return True
        unknown = 0
        for _ in range(max_back):
            try:
                ptype, _t = self._page_probe(with_title=False)
            except Exception:  # noqa: BLE001
                ptype = ""
            if ptype == "wechat_home":
                return True
            if not ptype:
                # Activity 读不到（或是不在 _ACT_MAP 的页面）：**不能盲按**——
                # 若其实已在首页，一次 BACK 就会退出微信。连续两次读不到才放弃。
                unknown += 1
                if unknown > 1:
                    log.warning("_back_to_home_fast: Activity 连续读不到，停止盲按")
                    return False
                continue
            unknown = 0
            self.dev.back()
            self.dev.wait_random(400, 800)
        return False

    def _in_search_page(self) -> bool:
        """当前是否停在微信搜索页（Activity 兜底判定，失败按 False）。"""
        try:
            act = self.dev.get_current_activity() or ""
        except Exception:  # noqa: BLE001 — 读不到不阻断主流程
            log.warning("get_current_activity 失败，跳过搜索页判定")
            return False
        return _SEARCH_ACTIVITY_MARK in act

    def _verify_entered(self, name):
        """验证已进入目标聊天页，失败重试 1 次（重新 tap 暂无，重截图即可）。

        2026-09-09 真机事故：搜索「示例群J」后页面停在搜索结果页（FTSMainUI），
        页面识别把它当成了 `wechat_chat` 且标题正好是「示例群J」→ **假成功**。
        故这里额外用 Activity 名排除搜索页；若确实卡在搜索页，退出到首页。
        """
        # 2026-09-09：2 → 4 次。导航提速后每次探测只要 ~2s，但微信从搜索结果
        # 切到会话页有时要 3~4s；2 次会在页面还没切完时判失败（实测
        # "verify entered failed: type=wechat_chat title='文件传输助手'" 却仍判失败）。
        # 2026-10-21 用户点题：页面态 100% 用窗口焦点（Activity）判定。
        # 旧实现每次都要 OCR 标题条做名字匹配，实测标题经常被识别成
        # '立て航不次唱叶' / 'OUCAY' / 'く' 这种垃圾 → 明明已经进了会话却判
        # 失败 → 退回首页重搜，进一次会话要 40s+（实测 41.9s）。
        # 现在：Activity == ChattingUI 即成功；标题 OCR 只作为**日志佐证**，
        # 不再作为准入条件（进错会话由后续定位/发送阶段兜住）。
        try:
            from ..device.page_state import window_state, WECHAT_CHAT
        except Exception:            # noqa: BLE001 — 模块缺失退回旧路径
            window_state, WECHAT_CHAT = None, None
        if window_state is not None:
            # Activity 轮询（0.12s/次）：ChattingUI 即成功。旧实现要 OCR 标题
            # 做名字匹配，标题被读成垃圾时必然判失败（实测进一次会话 40s+）。
            deadline = time.time() + 7.0
            while time.time() < deadline:
                st, _act, _u = window_state(self.dev)
                if st == WECHAT_CHAT and not self._in_search_page():
                    r = self._result(self._empty_state(), mark_new=True)
                    log.info("enter_session(%r) -> %s（Activity 判定 %.1fs）",
                             name, r.summary(), 7.0 - (deadline - time.time()))
                    return r
                time.sleep(0.13)

        for attempt in range(4):
            # 2026-09-09 导航提速：轻量探测（Activity + 标题条，约 2s）替代
            # `_snap()`（11.5s）。判定条件不变：会话页 + 标题匹配 + 不在搜索页。
            ptype, title = self._page_probe()
            if ptype == "wechat_chat" and _name_match_loose(title, name) \
                    and not self._in_search_page():
                r = self._result(self._empty_state(), mark_new=True)
                log.info("enter_session(%r) -> %s", name, r.summary())
                return r
            if ptype == "wechat_chat" and _name_match_loose(title, name):
                log.warning("verify entered: 页面像会话但仍在搜索页"
                            "（Activity 含 %s），判为未进入",
                            _SEARCH_ACTIVITY_MARK)
            log.info("verify entered failed (attempt %d): type=%s title=%r",
                     attempt, ptype, title)
            self.dev.wait_random(500, 900)
        if self._in_search_page():
            # 卡在搜索页：退回首页，别把手机留在搜索结果里（否则后续
            # 所有截图/点击都作用在搜索结果页上）
            log.info("verify entered failed: 退出搜索页回首页")
            self.dev.back()
            self.dev.wait_random(600, 1000)
        return self._fail(f"未能进入会话：{name}（当前页面 {ptype}:{title}）",
                          self._empty_state())

    # ---------------------------------------------------------- 工具 3
    def back(self):
        """返回上一页。输入框聚焦态下第一次 back 只取消聚焦（收起 IME 细条，
        页面不退出，2026-08-04 真机实测），此时页面未变化则补按一次。"""
        with self._phone_lock:
            log.info("tool call: back()")
            try:
                before = self.dev.get_current_activity()
                before_state = self._snap()
                before_page = (before_state["page"].get("type"),
                               before_state["page"].get("title"))
                self.dev.back()
                self.dev.wait_random(800, 1500)
                state = self._snap()
                cur_page = (state["page"].get("type"), state["page"].get("title"))
                if cur_page == before_page and before_page[0] == "wechat_chat":
                    log.info("back only unfocused input bar, press back again")
                    self.dev.back()
                    self.dev.wait_random(800, 1500)
                    state = self._snap()
                elif cur_page[0] != "wechat_home" and self._in_search_page():
                    # 2026-09-09 用户实测：从搜索结果进入的会话，BACK 落到搜索
                    # 结果页（不是首页），还要再按一次才能看到首页的搜索键。
                    log.info("back 落在搜索页，补按一次回首页")
                    self.dev.back()
                    self.dev.wait_random(600, 1000)
                    state = self._snap()
                r = self._result(state)
            except Exception as e:
                return self._fail(f"back 失败: {e}")
            log.info("back -> %s (was %s)", r.summary(), before)
            return r

    # ---------------------------------------------------------- 工具 4/5
    def scroll_up(self):
        """聊天页看更早消息 / 列表看更靠上的条目：手指从上往下滑。"""
        log.info("tool call: scroll_up()")
        try:
            self.dev.swipe_zone(layout.CHAT_SCROLL_ZONE, direction="down",
                                length_ratio=(0.6, 0.8))
            self.dev.wait_random(400, 900)
            state = self._snap()
            r = self._result(state, mark_new=state["page"]["type"] == "wechat_chat")
        except Exception as e:
            return self._fail(f"scroll_up 失败: {e}")
        log.info("scroll_up -> %s", r.summary())
        return r

    def scroll_down(self):
        """聊天页看更新消息 / 列表下翻：手指从下往上滑。"""
        log.info("tool call: scroll_down()")
        try:
            self.dev.swipe_zone(layout.CHAT_SCROLL_ZONE, direction="up",
                                length_ratio=(0.6, 0.8))
            self.dev.wait_random(400, 900)
            state = self._snap()
            r = self._result(state, mark_new=state["page"]["type"] == "wechat_chat")
        except Exception as e:
            return self._fail(f"scroll_down 失败: {e}")
        log.info("scroll_down -> %s", r.summary())
        return r

    # ---------------------------------------------------------- 工具 6
    def send_text(self, text):
        """当前聊天页发送文本。失败重试 1 次，仍失败清理输入框残留。"""
        log.info("tool call: send_text(%r)", text)
        try:
            if not self._in_chat_page():
                return self._fail(
                    f"当前不在聊天页，无法发送（Activity={self._last_activity!r}）",
                    self._empty_state())

            for attempt in range(2):
                r = self._send_once(text)
                if r.success:
                    log.info("send_text -> %s", r.summary())
                    return r
                log.warning("send_text attempt %d failed: %s", attempt, r.error)
                self._in_voice_mode(force=True)     # 失败后重查语音态
                # 强制 IME 活性检查：绑定可能已死（ADBKeyBoard NPE 崩溃），
                # 300s TTL 缓存会掩盖整个过程（2026-10-21 两小时静默黑洞事故）
                try:
                    self.dev._assert_adb_ime(force=True)
                except Exception:  # noqa: BLE001 — 检查失败不覆盖原错误
                    pass
                self.dev.wait_random(300, 600)
            # 清理输入框残留（可能仍处于聚焦态，输入栏在聚焦坐标）
            self.dev.tap_rect(self._input_bar_rect())
            self.dev.wait_random(300, 600)
            self.dev.clear_text()
            self.dev.wait_random(400, 800)
            return self._fail(f"发送失败（重试后仍未发出）：{r.error}")
        except Exception as e:
            log.exception("send_text exception")
            return self._fail(f"发送异常: {e}")

    def _send_once(self, text):
        """发送一段文本（2026-09-09 提速版）。

        旧实现每段要 27s，其中两次 `_snap()` 全量感知就占 23s
        （实测 `_snap()` 11.5s：截图 + 全屏 OCR + 状态构建）。现在：
          快路径 = 固定输入栏坐标点一下 → 广播输入 → 点固定发送键
                   → 裁剪式验证（约 2.5~3s）；
          慢路径 = 验证没过才走动态定位（OCR 找输入框/发送按钮）+ 全量验证。
        语音模式判定带 TTL 缓存；引用预览条只在"刚失败过引用"时清。
        """
        if self._in_voice_mode():
            log.info("输入栏处于语音模式，切回文本模式")
            self.dev.tap_rect(layout.CHAT_VOICE)
            self.dev.wait_random(500, 800)
            self._voice_mode_cache = (time.time(), False)
        # 上轮引用发送失败可能留下引用预览条：盖住输入框固定点按区（点不中
        # 输入框），且不清掉本条普通发送会被当成引用发出（2026-08-08 实测）。
        if self._quote_preview_dirty:
            from .quote_reply import dismiss_quote_preview
            dismiss_quote_preview(self.dev)
            self._quote_preview_dirty = False

        # ---- 快路径 ----
        self.dev.tap_rect(self._input_bar_rect())
        self.dev.wait_random(200, 400)
        self.dev.clear_text()
        self.dev.wait_random(120, 250)
        self.dev.input_text(text)
        self.dev.wait_random(200, 400)
        # 拟人停顿（随机波动：多数 0~0.6s，偶尔 0.6~1.2s）——避免"输入完
        # 立刻点发送"的机械节奏；runtime `send_jitter_max_s` 可调/置 0 关闭。
        pause = self._human_pause()
        if pause > 0:
            time.sleep(pause)
        # 优先自适应寻找绿色发送按钮，失败回退 _find_send_btn_fast / 常量
        try:
            send_btn = detect_send_btn(self.dev.capture_bytes())
            if send_btn:
                self.dev.tap_rect(send_btn)
            else:
                fast_btn = self._find_send_btn_fast()
                if fast_btn:
                    self.dev.tap_rect(layout.Rect(fast_btn[0] - 60, fast_btn[1] - 40, 120, 80))
                else:
                    self.dev.tap_rect(layout.SEND_BTN)
        except Exception:
            fast_btn = self._find_send_btn_fast()
            if fast_btn:
                self.dev.tap_rect(layout.Rect(fast_btn[0] - 60, fast_btn[1] - 40, 120, 80))
            else:
                self.dev.tap_rect(layout.SEND_BTN)
        self.dev.wait_random(300, 600)
        if self._verify_sent_fast(text):
            return self._result(self._empty_state(), mark_new=True)

        # 2026-11-04（主人私信"发重"事故）：快路径"验不到"≠"没发出去"。
        # 实测那条 16.6s 的发送：文本其实已经上屏，验证读到的是发送前的
        # 滞后帧（流式抓屏在刷新瞬间会落后 0.3~2s）→ 慢路径又打了一遍 →
        # 主人收到两条一模一样的「在的在的喵」。发重比发慢严重得多，所以
        # 慢路径之前先等一帧新画面复验（最多 2 次，~0.7s），确认没发出去再重来。
        for _i in range(2):
            try:
                self.dev.fresh_frame(timeout=0.6)
            except Exception:  # noqa: BLE001
                pass
            self.dev.wait_random(200, 400)
            if self._verify_sent_fast(text):
                log.info("send_text: 快路径复验通过（首验读到滞后帧，已避免重发）")
                return self._result(self._empty_state(), mark_new=True)

        # ---- 慢路径：动态定位输入框 + 发送按钮，重来一次 ----
        log.info("send_text: 快路径未确认，走动态定位重试")
        self._voice_mode_cache = (time.time(), 0)   # 强制重查语音态
        if self._in_voice_mode():
            self.dev.tap_rect(layout.CHAT_VOICE)
            self.dev.wait_random(400, 700)
            self._voice_mode_cache = (time.time(), False)
        self.dev.tap_rect(self._input_bar_rect())
        self.dev.wait_random(250, 500)
        self.dev.clear_text()
        self.dev.wait_random(120, 250)
        self.dev.input_text(text)
        self.dev.wait_random(300, 600)
        btn = self._find_send_btn_fast()
        if not btn:
            return self._result(self._snap(), success=False,
                                error="发送按钮未出现（输入未上屏？）")
        self.dev.tap_rect(layout.Rect(btn[0] - 60, btn[1] - 40, 120, 80))
        self.dev.wait_random(300, 600)
        if self._verify_sent_fast(text):
            return self._result(self._empty_state(), mark_new=True)
        self.dev.wait_random(500, 900)
        if self._verify_sent_fast(text):
            return self._result(self._empty_state(), mark_new=True)
        # 兜底：全量感知验证（11.5s，罕见）。找不到**不判失败**——按钮已点下，
        # 判失败会让上层重发造成重复刷屏（2026-08-04 实测）。
        log.info("send_text: 快速验证未确认到气泡，退回全量感知验证")
        state = self._verify_sent(text)
        if state["page"]["type"] != "wechat_chat":
            return self._result(state, success=False, error="发送后页面不在聊天页")
        return self._result(state, mark_new=True)

    def _verify_sent(self, text):
        """点发送后确认自己气泡已上屏：最多 3 次快照（每次间隔 ~1s）。
        返回最后一份 state；找不到也不报失败（假定已发出，防重复发送）。"""
        state = self._snap()
        t = _norm(text)
        for _ in range(3):
            if state["page"]["type"] != "wechat_chat":
                return state
            for e in reversed(state.get("elements", [])):
                if e.get("type") == "message_bubble" and e.get("is_mine"):
                    c = _norm(e.get("content"))
                    if t and (t in c or c in t or (len(t) >= 4 and t[:4] == c[:4])):
                        return state
                    break
            self.dev.wait_random(900, 1400)
            state = self._snap()
        log.warning("send 已点发送但验证未确认到气泡（假定已发出，不重发）")
        return state

    def chat_is_group(self):
        """当前聊天页是否群聊：标题栏原始 OCR 里找 "(人数)" 后缀。
        群聊标题必带、私聊没有；state 里的 page.title 被规整过会丢掉
        人数后缀，所以这里自己裁标题带跑一次 OCR（不过滤字高）。
        返回 True/False；读不到标题文字返回 None（调用方自行兜底）。"""
        import re as _re
        from ..perception import layout_consts as LC
        try:
            img = self.dev.capture_bytes()
            crop = img[LC.TITLE_Y0 - 20:LC.TITLE_Y1 + 20, 150:950]
            items = _v2_run_ocr(crop)
        except Exception:
            log.exception("chat_is_group ocr failed")
            return None
        text = "".join((it.get("text") or "") for it in items)
        if not text.strip():
            return None
        return bool(_re.search(r"[（(]\s*\d+\s*[)）]", text))

    def _input_bar_rect(self):
        """自适应智能定位输入框点按区（跨手机/平板设备自适应）：
        优先自底向上几何探测当前屏幕的真实输入框位置；
        若检测失败则回退 OCR "ADB Keyboard" 细条判定与常量兜底。"""
        try:
            img = self.dev.capture_bytes()
            top_y, input_rect = detect_input_bar(img)
            if input_rect and input_rect.w > 200:
                return input_rect
        except Exception:
            log.debug("adaptive detect_input_bar failed, fallback to OCR check")

        try:
            for it in _v2_run_ocr(self.dev.capture_bytes()):
                if "ADB Keyboard" in (it.get("text") or "") \
                        and it.get("cy", 0) >= 2100:
                    return layout.CHAT_INPUT_BAR_FOCUSED
        except Exception:
            log.exception("input bar locate failed, fallback 未聚焦坐标")
        return layout.CHAT_INPUT_BAR

    VOICE_MODE_TTL_S = 120.0        # 语音态结论缓存时长

    @staticmethod
    def _human_pause(hi=None):
        """拟人停顿：小停顿为主、偶尔来一下大的（避免每次节奏一模一样）。

        hi 默认取 runtime `send_jitter_max_s`（0.0 = 关闭）。返回值单位秒。
        """
        hi = _rt_float("send_jitter_max_s", 1.2) if hi is None else float(hi)
        if hi <= 0:
            return 0.0
        if random.random() < 0.7:
            return random.uniform(0.0, hi * 0.5)
        return random.uniform(hi * 0.5, hi)

    def _in_voice_mode(self, force=False):
        """输入栏是否语音模式：语音态中间显示"按住说话"，无文本输入框，
        ADBKeyBoard 广播无处落。OCR 输入栏条带区域判断。

        带 TTL 缓存（默认 120s）：一次判定 2.1s，每发一条都查纯浪费；
        发送失败时调用方传 force=True 强制重查。
        """
        now = time.time()
        ts, val = self._voice_mode_cache
        if not force and now - ts < self.VOICE_MODE_TTL_S:
            return val
        try:
            img = self.dev.capture_bytes()
            y0 = min(2120, img.shape[0] - 220)
            crop = img[y0:y0 + 160, 80:1000]
            items = _v2_run_ocr(crop)
            val = any("按住说话" in it["text"] for it in items)
        except Exception:
            val = False
        self._voice_mode_cache = (now, val)
        return val

    def _in_chat_page(self):
        """当前是否微信聊天页（Activity 判定，约 0.12s，抖动时再读一次）。

        替代原来 send_text 开头的 `_snap()` 全量感知——后者实测 11.5s
        （截图 + 全屏 OCR + 状态构建），发一条消息前光这一下就占掉三分之一
        时间（2026-09-09 用户要求"缩到几秒"）。

        2026-09-09 事故：同一动作的第二条文本被判"当前不在聊天页"而丢回复
        （第一条刚发成功）。Activity 读取在页面过渡/上层弹窗时会抖动，故这里
        失败时 0.2~0.4s 后再读一次，并把最后一次 Activity 名记下来（`_last_activity`）
        供失败信息与排查使用。
        """
        act = ""
        for attempt in range(2):
            try:
                act = self.dev.get_current_activity() or ""
            except Exception:  # noqa: BLE001 — 判定失败不阻断
                return True
            if "chatting.ChattingUI" in act:
                return True
            # 平板双列/折叠屏模式下，聊天界面可能作为 Fragment 嵌入在 LauncherUI 中
            # 通过检测是否在 LauncherUI 并且当前页面符合 wechat_chat 判定
            if "ui.LauncherUI" in act:
                try:
                    from ..perception.page_detector import detect_page
                    p = detect_page(self.dev.capture_bytes())
                    if p.type == "wechat_chat":
                        return True
                except Exception:
                    pass
            if attempt == 0:
                self.dev.wait_random(200, 400)
        self._last_activity = act
        log.warning("_in_chat_page: 当前 Activity=%r（非 ChattingUI）", act)
        return False

    def _find_send_btn_fast(self):
        """裁剪式找发送按钮（约 0.5s）。找不到再退回全屏 OCR（约 1.7s）。

        不复用 quote_reply._find_send_btn：那版对**全屏坐标**有硬编码
        （OCR 过滤 cx>850/1800<cy<2280、绿掩膜切片 green[1800:2280]），
        喂裁剪图会切出空数组 → OpenCV connectedComponentsWithStats 段错误
        （2026-09-09 实测）。这里自己按裁剪区做，坐标加回偏移。
        """
        try:
            import cv2
            import numpy as np
            from .quote_reply import _item_cxy
            from ..perception import layout_consts as LC
            img = self.dev.capture_bytes()
            h, w = img.shape[:2]
            y0, x0 = int(h * 0.80), int(w * 0.62)
            crop = img[y0:, x0:]
            # 1) OCR 找"发送"（裁剪图内任意位置，右下角区域）
            for it in _v2_run_ocr(crop):
                if "发送" in (it.get("text") or ""):
                    cx, cy = _item_cxy(it)
                    return int(cx) + x0, int(cy) + y0
            # 2) 绿色掩膜兜底（裁剪图内做，坐标加偏移）
            hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
            hh, ss, vv = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
            green = ((hh >= LC.GREEN_H_LO) & (hh <= LC.GREEN_H_HI)
                     & (ss > LC.GREEN_S_MIN)
                     & (vv > LC.GREEN_V_MIN)).astype(np.uint8)
            n, _labels, stats, cents = cv2.connectedComponentsWithStats(green)
            best, best_area = None, 0
            for k in range(1, n):
                area = stats[k, cv2.CC_STAT_AREA]
                if area > best_area:
                    best, best_area = k, area
            if best is not None and best_area > 400:
                cx = int(cents[best][0]) + x0
                cy = int(cents[best][1]) + y0
                log.debug("send btn green mask center: (%d, %d) area=%d",
                          cx, cy, best_area)
                return cx, cy
        except Exception:  # noqa: BLE001
            log.debug("_find_send_btn_fast 裁剪失败，退回全屏")
        return self._find_send_btn()

    def _verify_sent_fast(self, text):
        """裁剪式发送验证（约 0.4s）：底部消息带 OCR 里找到自己的气泡。

        替代 `_verify_sent` 里的 `_snap()`（11.5s）。找不到返回 False，
        调用方再等一拍重试；仍找不到才退回全量 `_snap` 验证（少见）。
        """
        t = _norm(text)
        if not t:
            return True
        try:
            img = self.dev.capture_bytes()
            h = img.shape[0]
            crop = img[int(h * 0.55):int(h * 0.90), :]
            for it in _v2_run_ocr(crop):
                c = _norm(it.get("text") or "")
                if c and (t in c or c in t or (len(t) >= 4 and t[:4] == c[:4])):
                    return True
        except Exception:  # noqa: BLE001
            log.debug("_verify_sent_fast OCR 失败，退回全量验证")
        return False

    def _find_send_btn(self):
        """动态定位绿色发送按钮中心 (cx, cy)；找不到返回 None。
        认颜色/文字不认坐标：引用预览条、聚焦态、面板态都会顶起按钮。"""
        from .quote_reply import _find_send_btn as _find
        from ..perception.ocr_engine import run_ocr
        img = self.dev.capture_bytes()
        return _find(img, run_ocr(img))

    def _send_btn_visible(self):
        """发送按钮存在性（动态定位版，保留旧接口名）。"""
        return self._find_send_btn() is not None

    def _full_ocr(self):
        """内存截图 -> 全图 OCR，返回 ocr_items（不落盘）。"""
        return _v2_run_ocr(self.dev.capture_bytes())

