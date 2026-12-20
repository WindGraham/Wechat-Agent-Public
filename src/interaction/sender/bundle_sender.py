# -*- coding: utf-8 -*-
"""bundle_sender.py — XML 动作包解释执行器。

输入：决策层的 XML 动作块文本（<reply>/<silent/> 等）
输出：ActionResult

核心规则：
- 逐块扫描提取顶层块；单个坏块（缺闭合标签）只丢自己，不污染后续好块
- 多个 <reply> 块按出现顺序逐个执行（最多 3 个，防刷屏）
- 每个 <reply> 内的多个 <text> = 拆成多条小消息依次发送（条间随机延迟 1~3s）；
  单条 <text> 长文不拆（整条交给端口 sender，其内部分段是另一回事）
- 文本里的 &lt;/&amp; 由 ET 解析时反转义，结果就是最终文本，不做二次反转义
- <quote> + <text>：第一条 <text> 走引用回复流程发出，其余 <text> 照常逐条发
- <image>/<file> 走相册/加号面板流程（action/image_sender.py）
- 执行期间屏幕被占，发现工作顺延（屏幕互斥锁）

与端口 action/sender.py 的分工：
- sender.send(session, text) 是底层拟人发送原语（单条消息的标点分段+随机延迟）
- 本模块只做 XML 解析与多模态动作编排，不自己分段
"""

import html
import inspect
import logging
import os
import random
import re
import time
import xml.etree.ElementTree as ET

#: XML 1.0 不允许的控制字符（LLM 偶尔会把它们带进正文，
#: 报错信息就是 "not well-formed (invalid token)"）
_BAD_XML_CHARS = re.compile(
    "[\x00-\x08\x0b\x0c\x0e-\x1f\u200b\u200e\u200f\ufeff]")


def _strip_bad_xml_chars(s: str) -> str:
    return _BAD_XML_CHARS.sub("", s or "")


def _recover_reply_block(block_xml: str):
    """从"解析不了的 <reply> 块"里救出纯文本，重建一个合法块。

    2026-11-04：多模态模型偶发吐出非法 XML（column 11 等），旧逻辑整条丢弃。
    这里按 `<text>…</text>` 取正文（没有就剥掉所有标签），去掉非法控制字符、
    先 unescape 再统一 escape，最后拼成 `<reply><text>…</text></reply>`。
    取不到正文返回 None（调用方仍报失败）。
    """
    if not (block_xml or "").strip():
        return None
    m = re.search(r"<reply\b[^>]*>(.*)</reply>", block_xml, re.S)
    inner = m.group(1) if m else block_xml
    tm = re.search(r"<text\b[^>]*>(.*?)</text>", inner, re.S)
    raw = tm.group(1) if tm else re.sub(r"<[^>]+>", "", inner)
    raw = _strip_bad_xml_chars(raw).strip()
    if not raw:
        return None
    try:
        raw = html.unescape(raw)
    except Exception:  # noqa: BLE001
        pass
    return "<reply><text>%s</text></reply>" % html.escape(raw)

from ...shared.types import ActionResult
from ..ports.android.device.random_touch import Rect

log = logging.getLogger("interaction.sender")

#: 引用定位优先走「查找聊天记录」搜索跳转（确定性定位，算力更省）。
#: 失败自动退回滚屏链路；置 False 可一键回到旧行为。
SEARCH_LOCATE_FIRST = os.environ.get(
    "WECHAT_SEARCH_LOCATE", "1") != "0"

# ------------------------------------------------------------------ 块提取
# 顶层块开头：<reply ...> / <task ...> / <tool .../> / <silent/> / <moments-post .../>
_BLOCK_START_RE = re.compile(r"<(reply|task|tool|silent|moments-post)(?=[\s>/])")

MAX_REPLY_BLOCKS = 3          # 一包最多执行的 reply 块数（防刷屏）
TEXT_MSG_GAP = (0.3, 0.8)     # 多条 <text> 之间的随机延迟（秒）
# 2026-09-09：默认 1~3s → 0.3~0.8s（用户要求整体缩到几秒）；可用 runtime
# `send_text_gap_s`（[lo, hi]）热调。


def _text_msg_gap():
    """runtime.send_text_gap_s → (lo, hi)；缺失/非法用默认。"""
    try:
        import json
        root = os.path.abspath(__file__)
        for _ in range(4):          # src/interaction/sender/bundle_sender.py
            root = os.path.dirname(root)
        with open(os.path.join(root, "config", "runtime.json"),
                  encoding="utf-8") as f:
            v = json.load(f).get("send_text_gap_s")
        if isinstance(v, (list, tuple)) and len(v) == 2:
            return (float(v[0]), float(v[1]))
    except (OSError, ValueError, TypeError):
        pass
    return TEXT_MSG_GAP
MAX_OCR_ERRORS = 2            # dbchain 迭代中 OCR 连续异常次数上限（R4 P1）


def _extract_blocks(xml_text):
    """逐个提取顶层块，返回 [(tag, block_xml), ...]。

    对每个 '<tag' 开头，在其后找最近的 '</tag>'；若该区间内先出现另一个
    块开头（说明上一个没闭合），只丢弃坏块、从新的块开头继续扫。
    自闭合块（<silent/> 等，'>' 前是 '/'）直接提取。
    """
    blocks = []
    pos = 0
    n = len(xml_text)
    while True:
        m = _BLOCK_START_RE.search(xml_text, pos)
        if not m:
            break
        tag = m.group(1)
        gt = xml_text.find(">", m.end())
        if gt == -1:
            log.warning("丢弃坏块（无 '>'）：%r", xml_text[m.start():m.start() + 60])
            break
        if xml_text[gt - 1] == "/":                       # 自闭合
            blocks.append((tag, xml_text[m.start():gt + 1]))
            pos = gt + 1
            continue
        close = xml_text.find(f"</{tag}>", gt + 1)
        nxt = _BLOCK_START_RE.search(xml_text, gt + 1)
        if close == -1 or (nxt and nxt.start() < close):
            # 坏块：未闭合（被下一个块开头截断，或根本没有闭合标签）——只丢自己
            log.warning("丢弃未闭合的坏块：%r", xml_text[m.start():m.start() + 60])
            if nxt:
                pos = nxt.start()
                continue
            break
        blocks.append((tag, xml_text[m.start():close + len(tag) + 3]))
        pos = close + len(tag) + 3
    return blocks


class BundleSender:
    """XML 动作包解释执行器。

    依赖注入：
    - port_sender: 端口发送器（ports/android/action/sender.py 的 Sender）
    - port_navigator: 端口导航器（ports/android/action/navigator.py 的 Navigator）
    - port_tools: 端口工具（WeChatTools，quote/image/file 流程取其 dev）
    """

    # 重复发送守卫（2026-09-09 事故：重启时 SIGTERM 把"在途条目"重排回队列，
    # 那条正文其实已经发出去了 → 重启后同一条正文又发一遍，群里出现重复消息；
    # 实测 '撤退保平安哈哈' / '这门课是真的硬…' / '嘿嘿，lsf这名儿我可记牢啦'
    # 三条各重发一次）。守卫按**单条正文**判定，不是按整包 payload。
    DUP_WINDOW_S = 1800.0      # 判重窗口（秒）；runtime 可覆盖
    DUP_MIN_LEN = 2            # 太短的正文（"嗯"/"好"）不判重，避免误伤

    def __init__(self, port_sender, port_navigator, port_tools,
                 session_reader=None, emoji_index=None):
        self._sender = port_sender         # 底层拟人发送器
        self._nav = port_navigator         # 导航器
        self._tools = port_tools           # WeChatTools（quote/image/file 用其 dev）
        self._session_reader = session_reader  # 日志定位引用目标方向（可选）
        self._emoji_index_inst = emoji_index   # 表情检索（可选，None 时懒加载默认）
        self._locator = None                   # dbchain DbLocator（可选，None=旧逻辑）
        self._image_tap_provider = None        # dbchain 点大图 tap_fn 提供者（可选）
        self._mutex = False                # 屏幕互斥锁（发送中=True）
        self._rand = random.uniform
        self._clock = time.time
        self._sleep = time.sleep
        self._sent_cache = {}              # (session, text) -> ts（进程内，重启即失效）
        self._sent_guard_fn = None         # 注入的持久化判重（AgentDB is_mine 查询）

    def set_locator(self, locator):
        """注入 dbchain DbLocator（P3 引用定位升级）。

        None（默认）时 _do_quote_reply 行为与旧链路逐字节一致；
        非 None 时先按 DB 精确解析目标并定量预滚，再走现有流程。

        另：若该 locator 提供 `make_tap_fn`（dbchain 图片定位，流程 C2），
        一并挂上"点大图"提供者——供 ImageFetcher.fetch(tap_fn=...) 使用。
        **不改变** quote 流程与 ocrcv 行为：本方法只存引用，不触发任何
        截图/OCR/点击；真正点开只在上层显式取用 tap_fn 时发生。
        """
        self._locator = locator
        self._image_tap_provider = (getattr(locator, "make_tap_fn", None)
                                    if locator is not None else None)
        if self._image_tap_provider is not None:
            log.info("bundle_sender: 已挂载 dbchain 点大图 tap_fn 提供者")

    def set_sent_guard(self, fn, window_s=None):
        """注入"这条正文最近已由我发出过"的判定：fn(session, text) -> bool。

        由装配层（main._wire_dbchain_actions）接 AgentDB 查询；None = 只用
        进程内缓存（同进程内的重复仍然拦得住，跨重启拦不住）。
        window_s 传了则覆盖 DUP_WINDOW_S。
        """
        self._sent_guard_fn = fn
        if window_s is not None:
            try:
                self.DUP_WINDOW_S = float(window_s)
            except (TypeError, ValueError):
                pass

    def _is_dupe_text(self, session: str, text: str) -> bool:
        """这条正文是否最近已经发过（进程内缓存优先，再问持久层）。"""
        t = (text or "").strip()
        if len(t) < self.DUP_MIN_LEN:
            return False
        now = self._clock()
        ts = self._sent_cache.get((session, t))
        if ts is not None and now - ts <= self.DUP_WINDOW_S:
            return True
        fn = self._sent_guard_fn
        if fn is None:
            return False
        try:
            hit = bool(fn(session, t))
        except Exception:  # noqa: BLE001 — 判定失败按"没发过"处理（宁多发不丢）
            log.exception("[%s] 重复发送判定失败", session)
            return False
        if hit:
            self._sent_cache[(session, t)] = now
        return hit

    def _remember_sent(self, session: str, text: str):
        """登记一条已发出的正文（限长，防长跑内存膨胀）。"""
        t = (text or "").strip()
        if not t:
            return
        self._sent_cache[(session, t)] = self._clock()
        if len(self._sent_cache) > 512:
            for k, _ in sorted(self._sent_cache.items(),
                               key=lambda kv: kv[1])[:128]:
                self._sent_cache.pop(k, None)

    def prune_sent(self, session: str, blocks_xml: str) -> str:
        """剔除"最近已发过"的 <reply> 块，返回剩余 payload（可能为空串）。

        用途：SIGTERM 把在途条目重排回队列**之前**先剪一遍——那条正文
        往往已经发出去了（2026-09-09 事故：重启后 '撤退保平安哈哈' 等三条
        各重发一次）。非 reply 块（silent 等）原样保留。
        """
        if not blocks_xml or not blocks_xml.strip():
            return ""
        keep = []
        for tag, block in _extract_blocks(blocks_xml):
            if tag != "reply":
                keep.append(block)
                continue
            try:
                root = ET.fromstring(block)
            except ET.ParseError:
                keep.append(block)      # 解析不了就保留（发送层还会再判一次）
                continue
            texts = [(e.text or "").strip() for e in root.findall("text")]
            texts = [t for t in texts if t]
            if texts and all(self._is_dupe_text(session, t) for t in texts):
                log.warning("[%s] 重排前剔除已发过的 reply 块：%r",
                            session, texts[0][:40])
                continue
            keep.append(block)
        return "".join(keep)

    def image_tap_fn(self, target, k=None, threshold=None,
                     workspace: str = "workspace"):
        """取"点大图"tap_fn（流程 C2/C3）：可直接喂 ImageFetcher.fetch。

        - 未注入带 make_tap_fn 的 locator（旧链路 / 未装配 dbchain）→ None，
          调用方照旧报"无 tap_fn"；
        - 有则返回 `locator.make_tap_fn(target, self._tools, ...)`，
          语义：截图 → 缩略图模板匹配 → 命中即 tap_rect → True/False。

        惰性构造：本方法本身不截图、不点击，只把闭包交出去。
        """
        if self._image_tap_provider is None:
            return None
        kwargs = {"workspace": workspace}
        if k is not None:
            kwargs["k"] = k
        if threshold is not None:
            kwargs["threshold"] = threshold
        return self._image_tap_provider(target, self._tools, **kwargs)

    # ------------------------------------------------------------------ 主入口
    def submit_bundle(self, session: str, blocks_xml: str) -> ActionResult:
        """决策层 → 交互层：投递一包 XML 动作块。

        只执行 <reply> 和 <silent/>。<task>/<tool> 块由 Proxy 分流，
        出现在这里只记日志跳过（提取逻辑同样对它们做坏块隔离）。
        """
        if not blocks_xml or not blocks_xml.strip():
            return ActionResult(ok=True)

        # 屏幕互斥：获取发送锁
        if self._mutex:
            return ActionResult(ok=False, error="屏幕正忙（发现工作中），请稍后重试",
                                retryable=True,
                                escalation_hint="发送队列阻塞")
        self._mutex = True
        try:
            return self._execute_bundle(session, blocks_xml)
        finally:
            self._mutex = False

    def _execute_bundle(self, session: str, blocks_xml: str) -> ActionResult:
        """执行一包动作块（<reply>/<silent/>/<moments-post>）。"""
        blocks = _extract_blocks(blocks_xml)
        replies = [b for tag, b in blocks if tag == "reply"]
        moments = [b for tag, b in blocks if tag == "moments-post"]
        has_silent = any(tag == "silent" for tag, _ in blocks)
        for tag, _ in blocks:
            if tag in ("task", "tool"):
                log.warning("<%s> 块不应到达交互层（Proxy 分流），跳过", tag)

        # 朋友圈发布：独立动作，与 reply 正交（决策层经 submit_bundle 投递）
        for block in moments:
            result = self._execute_moments(block)
            if not result.ok:
                return result

        if not replies and has_silent and not moments:
            return ActionResult(ok=True)  # 沉默，无动作

        if not replies and not moments:
            return ActionResult(ok=False,
                                error="XML 包中无可执行的 <reply> 块",
                                retryable=False)

        # 逐块执行（最多 MAX_REPLY_BLOCKS 个 reply 块，防刷屏）
        for block in replies[:MAX_REPLY_BLOCKS]:
            result = self._execute_reply(session, block)
            if not result.ok:
                return result

        return ActionResult(ok=True)

    def _execute_moments(self, block_xml: str) -> ActionResult:
        """执行 <moments-post text="..."/>：发一条纯文字朋友圈。

        交互层内部动作：submit_bundle 已持屏幕互斥锁，这里直接调
        action/moments_poster.py 的真机发布流程（决策层不碰设备）。
        """
        try:
            root = ET.fromstring(block_xml)
        except ET.ParseError:
            cleaned = re.sub(r'&(?!lt;|amp;|gt;|quot;)', '&amp;', block_xml)
            try:
                root = ET.fromstring(cleaned)
            except ET.ParseError as e:
                log.warning("moments-post XML parse error: %s", e)
                return ActionResult(ok=False, error=f"XML 解析失败: {e}",
                                    retryable=False)
        text = (root.get("text") or root.text or "").strip()
        if not text:
            return ActionResult(ok=False, error="<moments-post> 缺 text 属性",
                                retryable=False)
        from ..ports.android.action.moments_poster import post_text_moments
        log.info("发布朋友圈: %r", text[:40])
        try:
            r = post_text_moments(self._tools, text)
        except Exception as e:
            log.exception("发布朋友圈异常")
            return ActionResult(ok=False, error=f"发布朋友圈异常: {e}",
                                retryable=True)
        if r.get("ok") and r.get("posted"):
            return ActionResult(ok=True)
        return ActionResult(ok=False,
                            error=f"发布朋友圈失败: {r.get('error')}",
                            retryable=True,
                            escalation_hint="朋友圈发布失败")

    def _execute_reply(self, session: str, block_xml: str) -> ActionResult:
        """执行单个 <reply> 块。"""
        try:
            root = ET.fromstring(block_xml)
        except ET.ParseError:
            # 放宽解析：裸 & 转义后再试（契约要求 LLM 转义，这里只是兜底）
            try:
                cleaned = re.sub(r'&(?!lt;|amp;|gt;|quot;|#)', '&amp;',
                                 _strip_bad_xml_chars(block_xml))
                root = ET.fromstring(cleaned)
            except ET.ParseError as e:
                # 2026-11-04 实测：多模态模型（vision-exp）偶发吐出非法 XML
                # （"not well-formed (invalid token)"），旧逻辑直接丢整条回复
                # → 陈曦一句话都发不出去。这里先把出事的那块原文打出来便于定位，
                # 再从坏块里**救出纯文本**重建一个合法块：降级为纯文字回复，
                # 总比彻底不回要好（媒体/引用属性会丢，属可接受的降级）。
                log.warning("XML parse error: %s | block=%r", e,
                            (block_xml or "")[:240])
                recovered = _recover_reply_block(block_xml)
                if recovered is None:
                    return ActionResult(ok=False, error=f"XML 解析失败: {e}",
                                        retryable=False)
                log.warning("XML 解析失败 → 降级为纯文本回复（%d 字）",
                            len(recovered))
                root = ET.fromstring(recovered)

        # <image>/<file>/<sticker> 三种媒体绝不可混用（契约）。
        # 每种媒体都可与 <text> 同块：先发文字、再发媒体（两条消息）。
        image_elem = root.find("image")
        file_elem = root.find("file")
        sticker_elem = root.find("sticker")
        media_n = sum(e is not None for e in (image_elem, file_elem, sticker_elem))
        if media_n > 1:
            return ActionResult(ok=False,
                                error="<image>/<file>/<sticker> 不可在同一 <reply> 混用",
                                retryable=False)

        # 先校验媒体参数（提前报错，避免发了文字才发现媒体参数非法）
        media_kind = media_path = None
        if image_elem is not None:
            img_path = (image_elem.get("path") or "").strip()
            if not img_path:
                return ActionResult(ok=False, error="<image> 缺 path 属性",
                                    retryable=False)
            media_kind, media_path = "image", img_path
        if file_elem is not None:
            file_path = (file_elem.get("path") or "").strip()
            if not file_path:
                return ActionResult(ok=False, error="<file> 缺 path 属性",
                                    retryable=False)
            media_kind, media_path = "file", file_path
        sticker_seq = None
        if sticker_elem is not None:
            query = (sticker_elem.get("query") or "").strip()
            seq = (sticker_elem.get("seq") or "").strip()
            if query:
                return ActionResult(ok=False,
                                    error="<sticker> 不允许 query 盲发："
                                          "请先 <tool name=\"emoji\" query=\"...\"/> "
                                          "搜索拿到 seq 再精确发送",
                                    retryable=False)
            if not seq:
                return ActionResult(ok=False, error="<sticker> 缺 seq 属性",
                                    retryable=False)
            sticker_seq = seq

        # <text> 列表：ET 解析已反转义，e.text 即最终文本
        texts = [(e.text or "") for e in root.findall("text")]
        texts = [t for t in texts if t.strip()]
        raw_texts = list(texts)

        # 重复发送守卫：最近已发过的正文直接剔除（重启在途重排/模型重复
        # 输出都会走到这里）。全被剔除且无媒体 → 视为"无需动作"，返回 ok。
        if texts:
            kept = []
            for t in texts:
                if self._is_dupe_text(session, t):
                    log.warning("[%s] 重复发送拦截：正文最近已发出过，跳过 %r",
                                session, t[:40])
                else:
                    kept.append(t)
            texts = kept

        # <quote>：引用回复——第一条 <text> 走引用流程发出；
        # 引用失败（目标找不到/流程中断）降级为普通发送，不丢消息
        # （"每条 @ 必回"优先于"必须带引用"，2026-08-09 JY君 实测）
        quote_elem = root.find("quote")
        if quote_elem is not None:
            quote_match = (quote_elem.get("match") or
                           (quote_elem.text or "")).strip()
            if not quote_match:
                return ActionResult(ok=False, error="<quote> 缺 match 属性",
                                    retryable=False)
            if not texts:
                if raw_texts:
                    log.info("[%s] 引用回复正文全是重复内容，整块跳过", session)
                    return ActionResult(ok=True)
                return ActionResult(ok=False,
                                    error="<quote> 需要至少一个 <text> 作为回复内容",
                                    retryable=False)
            r = self._do_quote_reply(session, quote_match, texts[0])
            if r.ok:
                texts = texts[1:]  # 第一条已带引用发出，其余照常逐条发
            else:
                log.warning("[%s] 引用失败（%s），降级普通发送", session, r.error)

        # 先发文字，再发媒体（image/file/sticker 都与 text 共存，先文后图）
        if texts:
            r = self._do_send_texts(session, texts)
            if not r.ok:
                return r

        if sticker_seq is not None:
            return self._do_send_sticker(session, sticker_seq)
        if media_kind is not None:
            return self._do_send_media(session, media_kind, media_path)

        # 没有 <text>/媒体：裸文本兜底（健壮性，契约外输入）
        if root.text and root.text.strip():
            if self._is_dupe_text(session, root.text):
                log.warning("[%s] 重复发送拦截：裸正文最近已发出过，跳过", session)
                return ActionResult(ok=True)
            return self._do_send_texts(session, [root.text])
        if raw_texts and not texts:
            # 正文全被重复守卫剔除：不是失败，别让上层重排队列再发一遍
            return ActionResult(ok=True)
        return ActionResult(ok=True)

    # ------------------------------------------------------------------ 动作实现
    def _enter_session(self, session: str):
        """进入会话；失败返回 ActionResult，成功返回 None。"""
        r = self._nav.enter_session(session)
        if not r.success:
            return ActionResult(ok=False,
                                error=f"进入会话失败: {r.error}",
                                retryable=True,
                                escalation_hint=f"无法进入会话 {session}")
        return None

    def _locate_direction(self, session: str, match_text: str):
        """用消息日志判断引用目标在屏幕的哪个方向。

        返回 "above"（向上翻找）/ None（应在当前屏底部区域）。
        入会话后停在底部，目标不在当前屏时几乎必然在上方；
        日志里找不到目标时也按 above 处理（先向上翻找）。"""
        if not self._session_reader:
            return "above"
        from ..msglog.message_log import normalize
        try:
            rows = self._session_reader.get_context(session, n=300)
        except Exception:  # noqa: BLE001
            return "above"
        needle = normalize(match_text)
        if not needle:
            return "above"
        target_idx = None
        for i, m in enumerate(rows):            # 取最后一次出现（最新）
            c = normalize(getattr(m, "content", ""))
            if c and (needle in c or c in needle):
                target_idx = i
        if target_idx is None:
            return "above"
        # 底部 6 条以内 = 应在当前屏（OCR 抖动可能没找到，值得重试）
        if target_idx >= len(rows) - 6:
            return None
        return "above"

    def _scroll_search(self, direction: str):
        """按方向滚一屏（随机化，走端口工具）。"""
        if direction == "above":
            self._tools.scroll_up()              # 看更早
        else:
            self._tools.scroll_down()            # 看更新

    def _swipe_by_ratio(self, direction: str, ratio: float):
        """按比例滑动聊天区（ratio=1.0 约 1.4 屏内容）。

        比"盲滚一屏"更精确：引用定位时由 anchor_rows/plan_anchor_scroll 用
        DB seq 距离算出来，一次滑到位，省掉最多 10 轮截图+OCR。
        设备/测试替身不支持 swipe_zone 时退回 scroll_up/scroll_down。
        """
        ratio = max(0.05, min(0.98, float(ratio)))
        dev = getattr(self._tools, "dev", None)
        swipe_zone = getattr(dev, "swipe_zone", None)
        if swipe_zone is None:
            self._scroll_search(direction)
            return
        try:
            from ..ports.android.device import layout as _layout
            zone = _layout.CHAT_SCROLL_ZONE
        except Exception:  # noqa: BLE001
            self._scroll_search(direction)
            return
        # 手指方向与"看更早/更新"相反：above（看更早）= 手指向下滑
        finger = "down" if direction == "above" else "up"
        try:
            swipe_zone(zone, direction=finger,
                       length_ratio=(ratio, ratio))
        except Exception:  # noqa: BLE001 — 比例滑失败退回盲滚
            log.exception("比例滑动失败，退回盲滚一屏")
            self._scroll_search(direction)

    def _do_send_texts(self, session: str, texts) -> ActionResult:
        """逐条发送文本：多个 <text> = 多条小消息依次发，条间随机延迟 1~3s。
        单条长文不拆——整条交给端口 sender（其内部标点分段是拟人节奏，不是拆句）。

        2026-09-09：单条失败先重进会话再补发一次。实测事故：同一动作的第二条
        文本因"当前不在聊天页"（页面过渡/弹窗导致 Activity 抖动）整条丢掉，
        而动作被退回队列后又因"无新消息"被跳过 → 回复永久丢失。
        """
        err = self._enter_session(session)
        if err is not None:
            return err
        try:
            for i, text in enumerate(texts):
                if i > 0:
                    self._sleep(self._rand(*_text_msg_gap()))
                try:
                    self._sender.send(session, text)
                except Exception as e:  # noqa: BLE001 — 单条失败不拖垮整包
                    log.warning("[%s] 第 %d 条发送失败（%s），重新进会话后补发一次",
                                session, i + 1, e)
                    err = self._enter_session(session)
                    if err is not None:
                        return err
                    self._sender.send(session, text)
                self._remember_sent(session, text)   # 逐条登记，失败不登记
            return ActionResult(ok=True)
        except Exception as e:
            log.exception("[%s] send_text failed", session)
            return ActionResult(ok=False, error=str(e), retryable=True,
                                escalation_hint=f"发送文本到 {session} 失败")

    def _do_quote_reply(self, session: str, match_text: str,
                        reply_text: str) -> ActionResult:
        """引用回复：进会话 → 长按目标气泡 → 菜单找"引用" → 输入 → 发送。
        底层八步流程在 ports/android/action/quote_reply.py，逐步验证不盲点。"""
        from ..ports.android.action.quote_reply import quote_reply
        log.info("[%s] quote reply: match=%r", session, match_text[:40])
        err = self._enter_session(session)
        if err is not None:
            return err

        # ---- dbchain P3 增强（仅注入 locator 时；未命中完全走旧逻辑）----
        # B2 迭代弱匹配定位（AGENTDB_DESIGN 块二流程 B，2026-09-08 用户定）：
        # 不做定量滚动（媒体占比波动让每屏条数不可信），改为
        # 滚一屏 → OCR 一屏 → weak_match 判一屏 的迭代，最多 10 屏；
        # 未命中由下方旧逻辑**只补 1 屏**（R4 P1 修正：旧实现 for-else 把
        # pre_scrolled 重置 0 → 迭代 10 屏 + 兜底 4 屏 = 14 屏，与注释不符）。
        # OCR 只用于"目标是否已进屏"判定，不做 CV。
        pre_scrolled = 0
        hit_rect = None                 # 迭代命中的气泡 rect（直接长按用）
        t = None                        # DB 解析出的目标（无 locator/未命中时 None）
        if self._locator is not None:
            try:
                t = self._locator.resolve_target(session, match_text)
            except Exception:  # noqa: BLE001 — DB 定位失败不阻断旧链路
                log.exception("[%s] dbchain locate 异常，走旧逻辑", session)
                t = None
            if t is not None:
                from ..msglog.message_log import normalize as _norm
                if _norm(t.exact_content) != _norm(match_text):
                    # R4 P1：**不**用 DB 原文覆盖决策层原始 match_text
                    # （DB 定位一旦指错消息，覆盖会把错误放大成"引用错人"）。
                    # 只记录替换意图，供排查对齐率。
                    log.info("[%s] quote match 与 DB 原文不同（不替换）:"
                             " match=%r db=%r", session, match_text[:40],
                             t.exact_content[:40])
                # --- 搜索跳转优先（2026-10-21 用户定：不走滚屏）---
                # 「查找聊天记录」跳转是确定性定位：聊天页 → ⋯ → 查找聊天记录
                # → 搜关键词 → 微信自己把目标滚进视口。确定性远高于滚屏，
                # 且算力更省（3 次窄带 OCR，无逐屏扫描）。失败则原样退回
                # 下面的滚屏逻辑，行为与旧版一致。
                if hit_rect is None and SEARCH_LOCATE_FIRST:
                    try:
                        from ..ports.android.action.search_jump import (
                            fast_search_jump)
                        kw_src = (t.ref_content if getattr(t, "kind", "")
                                  == "quote" and t.ref_content
                                  else t.exact_content) or match_text
                        expect = (t.ref_content or t.exact_content) \
                            if getattr(t, "kind", "") == "quote" \
                            else t.exact_content
                        from ..ports.android.action.search_jump import (
                            pick_search_keyword)
                        kw = pick_search_keyword(kw_src) or kw_src[:10]
                        log.info("[%s] 搜索跳转定位（关键词 %r）",
                                 session, kw[:20])
                        hit_rect = fast_search_jump(
                            self._tools.dev, kw,
                            expect_text=expect or kw_src,
                            sender_hint=getattr(t, "sender_display", "") or "",
                            session_key=session)
                        if hit_rect is not None:
                            log.info("[%s] 搜索跳转命中 rect=%s",
                                     session, hit_rect)
                    except Exception:  # noqa: BLE001 — 兜底绝不阻断引用
                        log.exception("[%s] 搜索跳转异常，退回滚屏", session)
                        hit_rect = None

                # --- B2: OCR 逐屏弱匹配迭代 ---
                from ..dbchain.locate import (
                    anchor_rows, locate_target_rect, match_bubbles,
                    plan_anchor_scroll)
                from ..ports.android.action.quote_reply import _default_ocr
                dev = self._tools.dev
                max_screens = 10
                ocr_errors = 0
                nudge_n = 0
                below_n = 0
                # 屏上锚点：DB 近期行（seq 距离算滚动量用），每轮复用不重查
                anchor_pool = []
                # 优先取"目标 seq 附近"的窗口（滚动路径上每屏都能锚到），
                # 没有 rows_near 就退回"最近 N 条"。
                near_fn = getattr(self._locator, "rows_near", None)
                recent_fn = getattr(self._locator, "recent_rows", None)
                try:
                    if callable(near_fn):
                        anchor_pool = near_fn(session, t.seq, 300, 60) or []
                    if not anchor_pool and callable(recent_fn):
                        anchor_pool = recent_fn(session, 200) or []
                except Exception:  # noqa: BLE001 — 锚点失败退回盲滚
                    log.exception("[%s] 锚点池查询失败，定位退回盲滚", session)
                    anchor_pool = []
                for screen_i in range(0 if hit_rect is not None else max_screens):
                    try:
                        img = dev.capture_bytes()
                        ocr_items = _default_ocr(img)
                        ocr_errors = 0
                    except Exception:  # noqa: BLE001 — OCR 失败不阻断
                        log.exception("[%s] dbchain 迭代 OCR 异常", session)
                        ocr_items = []
                        ocr_errors += 1
                        if ocr_errors >= MAX_OCR_ERRORS:
                            # R4 P1：OCR 连续异常时白滚 10 屏毫无意义，放弃迭代
                            log.warning("[%s] dbchain 迭代 OCR 连续 %d 次异常，"
                                        "放弃迭代定位", session, ocr_errors)
                            break
                    anchors = []
                    if ocr_items and anchor_pool:
                        try:
                            anchors = anchor_rows(ocr_items, anchor_pool)
                        except Exception:  # noqa: BLE001
                            log.exception("[%s] 锚点匹配异常", session)
                            anchors = []
                    if ocr_items:
                        hit = match_bubbles(ocr_items, t)
                        # quote 类：气泡渲染主体是引用卡片，被引原文才是
                        # 屏上醒目标签——用 ref_content 再匹配一次
                        # （2026-10-20 示例群J"总结此文章"案例：卡片占屏，
                        # 小尾巴文字 OCR 不到，滚 10 屏漏锚）
                        if hit is None and getattr(t, "kind", "") == "quote" \
                                and getattr(t, "ref_content", ""):
                            import dataclasses
                            t_ref = dataclasses.replace(
                                t, exact_content=t.ref_content)
                            hit = match_bubbles(ocr_items, t_ref)
                            if hit is not None:
                                log.info("[%s] quote 目标靠 ref_content 命中",
                                         session)
                        if hit is not None:
                            # R4 P1：命中即把 rect 交给长按，不再让
                            # quote_reply 的 _find_target 重新找（找不到会
                            # 朝反方向滚走）
                            try:
                                hit_rect = Rect(int(hit["x0"]),
                                                int(hit["y0"]),
                                                max(1, int(hit["x1"]
                                                           - hit["x0"])),
                                                max(1, int(hit["y1"]
                                                           - hit["y0"])))
                            except (KeyError, TypeError, ValueError):
                                hit_rect = None
                            # 引用气泡：上半是引用条（长按弹别的菜单），
                            # 长按点下移到正文区（2026-09-09 实测失败案例）
                            if (hit_rect is not None
                                    and getattr(t, "kind", "") == "quote"
                                    and hit_rect.h > 90):
                                hit_rect = Rect(
                                    hit_rect.x,
                                    hit_rect.y + int(hit_rect.h * 0.45),
                                    hit_rect.w,
                                    max(60, int(hit_rect.h * 0.55)))
                                log.info("[%s] 目标是引用气泡，长按点下移 %r",
                                         session, hit_rect)
                            log.info(
                                "[%s] dbchain 迭代命中（第 %d 屏）: %r rect=%s",
                                session, screen_i + 1,
                                hit["text"][:40], hit_rect)
                            break
                        # 目标自己 OCR 不出来 → 用上下邻居锚点插值它的位置
                        # （2026-09-09 用户点题：难点就是定位到这条消息）
                        guess = locate_target_rect(t, anchors, ocr_items)
                        # 只信"有原文/发送者佐证"，或"目标正好夹在两个紧邻
                        # 锚点中间"（seq_gap<=2，插值几乎不会错）。宁可不引用
                        # （降级普通发送），也不能长按错气泡引错人。
                        ok_guess = guess is not None and (
                            guess["confidence"] in ("text", "sender")
                            or (guess["confidence"] == "interp"
                                and int(guess.get("seq_gap") or 99) <= 2))
                        if ok_guess:
                            hit_rect = Rect(guess["x0"], guess["y0"],
                                            max(1, guess["x1"] - guess["x0"]),
                                            max(1, guess["y1"] - guess["y0"]))
                            log.info(
                                "[%s] 邻居锚点插值命中（第 %d 屏，%s）: %s",
                                session, screen_i + 1, guess["reason"],
                                hit_rect)
                            break
                    # 未命中 → 用 DB 锚点算"还差多远"（2026-09-09）：
                    # 屏上 OCR 气泡锚回 DB 行 → 目标 seq 与可见区间的距离
                    # → 按比例滑一次；锚不到就退回盲滚一屏。
                    plan = None
                    if anchors:
                        try:
                            plan = plan_anchor_scroll(t.seq, anchors)
                        except Exception:  # noqa: BLE001
                            log.exception("[%s] 锚点滚动规划失败，退回盲滚",
                                          session)
                            plan = None
                    # 目标"在可见区间内却匹配不上"时，nudge 只试 2 次
                    # （轻推重排），再失败就当作不在屏、向上滚一屏——
                    # 否则 0.25 屏的轻推会空转 10 轮（2026-09-09 真机 d=15）
                    # 连续判定"目标在下方"却没有任何进展 → 已经在底部了
                    # （DB 里最新的 seq 比屏上实际最新消息旧时会发生，实测
                    # 空滑 10 屏、白耗 60s）→ 直接放弃迭代，交给旧兜底。
                    if plan is not None and plan[0] == "below":
                        below_n += 1
                        if below_n >= 3:
                            log.info("[%s] 连续 %d 次判定目标在下方且无进展，"
                                     "停止迭代（疑似已在会话底部）",
                                     session, below_n)
                            break
                    if plan is not None and plan[0] == "below" \
                            and plan[1] <= 0.3:
                        nudge_n += 1
                        if nudge_n > 2:
                            log.info("[%s] 轻推 %d 次仍未命中，改向上滚一屏",
                                     session, nudge_n)
                            plan = None
                    if plan is not None:
                        direction, ratio = plan
                        log.info("[%s] 锚点定位：目标 #%s 不在屏，向%s滑"
                                 " %.2f 屏（锚点 %d 条）", session, t.seq,
                                 "上" if direction == "above" else "下",
                                 ratio, len(anchor_pool))
                        self._swipe_by_ratio(direction, ratio)
                        pre_scrolled += max(1, int(round(ratio / 0.7)))
                    else:
                        self._scroll_search("above")
                        pre_scrolled += 1
                    self._sleep(self._rand(0.6, 1.2))
                else:
                    # 10 屏未命中：保持 pre_scrolled=10，下方旧逻辑只补 1 屏
                    log.info("[%s] dbchain 迭代 %d 屏未命中，旧逻辑补 1 屏兜底",
                             session, max_screens)

        # ---- 查找聊天记录搜索跳转兜底（2026-10-20 用户点题）----
        # 滚屏 OCR 是"碰运气"，搜索跳转是确定性定位：⋯ → 查找聊天记录 →
        # 输入关键词 → 点结果 → 微信自动跳到那条消息 → 单屏 OCR 取 rect。
        # 深埋历史/引用卡片渲染的目标，走这条路远优于继续盲滚。
        if hit_rect is None and t is not None:
            from ..ports.android.action.search_jump import (
                pick_search_keyword, search_jump_to_rect)
            # 关键词用操作者新文本（微信搜索一定索引它）；quote 类落地验证
            # 用被引原文（气泡上醒目的是引用卡片标题）。
            kw_base = t.exact_content or getattr(t, "ref_content", "")
            expect = ((t.ref_content or t.exact_content)
                      if (getattr(t, "kind", "") == "quote")
                      else t.exact_content) or kw_base
            kw = pick_search_keyword(kw_base)
            if kw:
                log.info("[%s] 滚屏未命中，尝试查找聊天记录跳转（关键词 %r）",
                         session, kw[:24])
                try:
                    rect = search_jump_to_rect(
                        self._tools.dev, kw,
                        sender_hint=getattr(t, "sender_display", ""),
                        expect_text=expect[:60],
                        press_text=t.exact_content[:40])
                except Exception:  # noqa: BLE001 — 兜底绝不阻断发送
                    log.exception("[%s] 搜索跳转异常", session)
                    rect = None
                if rect is not None:
                    hit_rect = rect
                    log.info("[%s] 搜索跳转定位成功 rect=%s", session,
                             hit_rect)

        # quote_reply 的参数表只探测一次：旧签名/测试替身可能没有新参数
        try:
            _params = inspect.signature(quote_reply).parameters
        except (TypeError, ValueError):
            _params = {}

        def _try():
            kw = dict(match_text=match_text, reply_text=reply_text,
                      sleep_fn=self._sleep)
            # 发送者一起传：文本兜底路径（quote_reply._find_target）能靠
            # "谁发的"排除同文异人/更晚的同文消息（旧签名不传）
            sender_hint = (getattr(t, "sender_display", "")
                           if t is not None else "")
            if sender_hint and "match_sender" in _params:
                kw["match_sender"] = sender_hint
            if hit_rect is not None:
                # 仅当 quote_reply 支持 target_rect 才传（旧签名/测试替身
                # 无此参数 → 回退文本定位，行为与旧版一致）
                params = _params
                if "target_rect" in params:
                    kw["target_rect"] = hit_rect
                else:
                    log.info("[%s] quote_reply 无 target_rect 参数，回退文本定位",
                             session)
            return quote_reply(self._tools.dev, **kw)

        def _pack(r):
            if r.get("ok"):
                if not r.get("verified"):
                    log.warning("[%s] quote reply 发出但轻验证未确认（假定已发出）",
                                session)
                return ActionResult(ok=True)
            retryable = r.get("step") not in ("args", "find_target")
            return ActionResult(
                ok=False,
                error=f"引用回复失败@{r.get('step')}: {r.get('error')}",
                retryable=retryable,
                escalation_hint=f"引用回复 {session} 失败: {r.get('error')}")

        try:
            r = _try()
        except Exception as e:
            log.exception("[%s] quote reply exception", session)
            return ActionResult(ok=False, error=f"引用回复异常: {e}",
                                retryable=True,
                                escalation_hint=f"引用回复 {session} 异常")
        if r.get("ok") or r.get("step") != "find_target":
            return _pack(r)

        # 目标不在当前屏：按消息日志判方向，滚动查找（最多 4 屏）
        direction = self._locate_direction(session, match_text)
        if direction is None:
            # 应在当前屏（底部区域）：OCR 抖动兜底重试一次，
            # 再向下滚一屏（处理期间可能有新消息到底部）
            log.info("[%s] quote target 应在当前屏，重试+向下补查", session)
            r = _try()
            if r.get("ok") or r.get("step") != "find_target":
                return _pack(r)
            self._scroll_search("below")
            self._sleep(self._rand(0.6, 1.2))
            r = _try()
            if r.get("ok") or r.get("step") != "find_target":
                return _pack(r)
            # 日志与屏幕错位（如有媒体消息没同步进日志）时"应在当前屏"
            # 会误判，继续向上翻找（2026-08-09 JY君 实测）
            log.info("[%s] 当前屏判定可能错位，改为向上翻找", session)
            direction = "above"

        log.info("[%s] quote target 在屏幕%s侧，滚动查找", session,
                 "上" if direction == "above" else "下")
        # dbchain 迭代已滚过 pre_scrolled 屏：旧兜底相应扣减，至少补 1 屏
        # （R4 P1：迭代 10 屏未命中时只补 1 屏，总动作量 11 屏而非 14 屏）
        for i in range(max(1, 4 - pre_scrolled)):
            self._scroll_search(direction)
            self._sleep(self._rand(0.6, 1.2))
            try:
                r = _try()
            except Exception as e:
                log.exception("[%s] quote reply exception", session)
                return ActionResult(ok=False, error=f"引用回复异常: {e}",
                                    retryable=True)
            if r.get("ok") or r.get("step") != "find_target":
                return _pack(r)
        return _pack(r)

    def _do_send_media(self, session: str, kind: str, path: str) -> ActionResult:
        """发图片/文件：进会话 → action/image_sender.py 的相册/加号面板流程。"""
        from ..ports.android.action import image_sender
        log.info("[%s] send %s: %s", session, kind, path)
        err = self._enter_session(session)
        if err is not None:
            return err
        fn = image_sender.send_image if kind == "image" else image_sender.send_file
        try:
            r = fn(self._tools.dev, path)
        except Exception as e:
            log.exception("[%s] send %s exception", session, kind)
            return ActionResult(ok=False, error=f"发{kind}异常: {e}",
                                retryable=True)
        if not r.get("ok"):
            retryable = r.get("step") not in ("args",)
            return ActionResult(
                ok=False,
                error=f"发{kind}失败@{r.get('step')}: {r.get('error')}",
                retryable=retryable,
                escalation_hint=f"发{kind}到 {session} 失败: {r.get('error')}")
        return ActionResult(ok=True)

    def _emoji_index(self):
        """懒加载表情检索器（测试可注入自定义实例）。"""
        if self._emoji_index_inst is None:
            from ...shared.emoji_index import EmojiIndex
            self._emoji_index_inst = EmojiIndex()
        return self._emoji_index_inst

    def _do_send_sticker(self, session: str, seq: str) -> ActionResult:
        """发表情包：按 seq 精确取图 → 复用相册流程发送（gif 自动成动图表情）。

        只接受 seq（精确发送）；query 盲发已在 _execute_reply 里禁止。
        """
        from ..ports.android.action import image_sender
        index = self._emoji_index()
        try:
            picked = index.get(int(seq))
        except (TypeError, ValueError):
            return ActionResult(ok=False,
                                error=f"<sticker> seq 必须是数字: {seq!r}",
                                retryable=False)
        if not picked:
            return ActionResult(ok=False,
                                error=f"表情库中找不到 seq={seq} 的表情",
                                retryable=False)
        log.info("[%s] send sticker seq=%s (%s): %s", session,
                 picked["seq"],
                 picked.get("text_content") or picked.get("mood"),
                 picked["path"])
        err = self._enter_session(session)
        if err is not None:
            return err
        try:
            r = image_sender.send_image(self._tools.dev, picked["path"])
        except Exception as e:
            log.exception("[%s] send sticker exception", session)
            return ActionResult(ok=False, error=f"发表情异常: {e}",
                                retryable=True)
        if not r.get("ok"):
            retryable = r.get("step") not in ("args",)
            return ActionResult(
                ok=False,
                error=f"发表情失败@{r.get('step')}: {r.get('error')}",
                retryable=retryable,
                escalation_hint=f"发表情到 {session} 失败: {r.get('error')}")
        return ActionResult(ok=True)
