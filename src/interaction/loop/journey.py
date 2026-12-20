# -*- coding: utf-8 -*-
"""journey.py — 旅程管理器：处理一个会话条目的完整流程。

旅程规则（2026-11-04 ocrcv 退役后）：
  进入会话 → 执行全部待办行动 → 执行期间新来的行动一并吸收 → 回首页 → 退出

为什么不再有"同步日志"这一步
------------------------------
旧版旅程是 ocrcv 引擎的一部分：进会话后要滚动屏幕把消息读进来（sync），
读完再执行动作，收尾再读一次，并把 LogUpdated 回传决策层。dbchain 上线后
消息由 `mirror.db → agent.db` 的增量镜像负责（`dbchain/ingest.py` 落库即发
LogUpdated），旅程再做屏幕同步纯属重复劳动：实测进一个 178 人群要滚动采集
数分钟、逐张点开图片，而且与 DbChainLoop 抢同一台设备。

2026-11-04 之前的做法是留一个 `sync_enabled` 开关把它关掉——但 `journey.py`
里有两处漏了这个判断（`:244` 的 follow-up sync、`:264` 的
`_scroll_to_latest_safe`），于是 dbchain 模式下**每次旅程仍然会滚 30 次屏**
（`realtime_scan.scroll_to_latest(n=30)`，每次 swipe + 0.3s）。当天 15:02 的
日志里实跑过。

现在把整条屏幕采集链连同开关一起删掉：不留"配置切了但行为没切干净"的缝。
Action 的执行、吸收、让位、保险丝逻辑保持逐字不变。

好友申请（2026-11-04 退役）
--------------------------
好友自动通过/花名册夜扫那套已删（`action/friend_requests.py` 等）。队列里
万一还有残留的 `friend` 条目，这里**直接丢弃**而不是让它落进正常旅程——
后者会把"新的朋友"当成会话名去 enter_session，直接走错界面。
"""

import logging
import random
import time
from typing import Optional, Callable

from .unified_queue import UnifiedQueue, QueueEntry

log = logging.getLogger("interaction.journey")

ABSORB_FUSE_ROUNDS = 20          # 行动吸收防死循环保险丝（非驻留上限，见模块 docstring）
#: 单次进会话最多连续处理几"组"行动（1 组 = 一个 action 包，不是一句话）。
#: 2026-09-09 用户要求：一个会话最多连续三组，别的会话有行动就先让位——
#: 发送链路提速后（单条 ~5s），不设上限会让 agent 一直停在一个热闹的群里，
#: 其他会话的回复无限期排队。剩余行动留在队列里，下次再进来接着发。
MAX_GROUPS_PER_VISIT = 3


class JourneyManager:
    """旅程管理器：编排进入会话到退出的完整流程。

    依赖注入：
    - queue: 统一时间序队列
    - session_reader: 会话读取器（日志定位引用目标用，可为 None）
    - bundle_sender: 动作包发送器（BundleSender）
    - port_navigator: 端口导航器（Navigator）
    - on_log_updated: LogUpdated 回调（dbchain 下由 chain 负责发，保留接口兼容）
    """

    def __init__(self, queue: UnifiedQueue, session_reader,
                 bundle_sender, port_navigator,
                 on_log_updated: Optional[Callable] = None,
                 config=None, collect=False):
        self._queue = queue
        self._reader = session_reader
        self._sender = bundle_sender
        self._nav = port_navigator
        self._on_log_updated = on_log_updated
        self._config = config
        # 采集模式（只读不回话）：动作照常解析但不真正发送（由 queue 层丢弃）
        self._collect = bool(collect)
        # 正在执行的队列条目（其 payload 尚未落地）
        self._current_entry: Optional[QueueEntry] = None

        # 可注入（测试用）
        self._sleep = time.sleep
        self._rand = random.uniform

    # ------------------------------------------------------------------ 公开访问
    def set_on_log_updated(self, cb):
        """LogUpdated 回调热替换（决策层装配时接线用）。"""
        self._on_log_updated = cb

    @property
    def navigator(self):
        """端口导航器。"""
        return self._nav

    @property
    def current_entry(self):
        """payload 尚未落地的在途条目；无则 None。"""
        return self._current_entry

    # ------------------------------------------------------------------ 旅程入口
    def process_entry(self, entry: QueueEntry) -> bool:
        """处理一个队列条目（包装：登记在途条目）。"""
        self._current_entry = entry
        try:
            return self._process_entry(entry)
        finally:
            self._current_entry = None

    def _process_entry(self, entry: QueueEntry) -> bool:
        """处理一个队列条目：进入会话 → 执行行动（含吸收）→ 回首页。

        返回 True 表示有发送动作。
        """
        # 好友申请条目：好友自动通过已退役（2026-11-04），残留条目直接丢弃。
        # 绝不能让它落进下面的正常旅程：`entry.session` 会是"新的朋友"这类
        # 伪会话名，enter_session 之后直接走错界面。
        if entry.kind == "friend":
            log.info("drop friend entry（好友自动通过已退役）sources=%s",
                     sorted(entry.sources))
            return False

        session = entry.session
        log.info("=== journey start: %s (kind=%s mention=%s) ===",
                 session, entry.kind, entry.mention)

        # 1. 进入会话（队列中同会话的通知条目被行动吞并，此处不再处理）
        r = self._nav.enter_session(session)
        if not r.success:
            log.error("[%s] enter_session failed: %s", session, r.error)
            # 进不去先重排（队列硬上限 2×max_attempts 后丢弃，
            # 幻影会话不会无限循环，瞬时失败也有机会）
            self._handle_action_failure(entry, retryable=True)
            return False

        # 好友申请伪装会话（2026-08-09 实测）：新申请在首页以"头像+昵称+打招呼"
        # 出现，红点在昵称条目上；点开后该位置变回"新的朋友"。这类条目进入后
        # 落在新的朋友/验证页，不是聊天会话——不执行任何行动，直接退。
        if self._on_friend_page():
            log.info("[%s] 进入后落在好友申请页，丢弃该条目", session)
            self._safe_back_home(session)
            return False

        sent = False

        # 2. 执行行动（如果有）
        action_failed = False
        groups_done = 0
        max_groups = self._visit_cfg("journey_max_groups_per_visit",
                                     MAX_GROUPS_PER_VISIT)
        try:
            max_groups = max(1, int(max_groups))
        except (TypeError, ValueError):
            max_groups = MAX_GROUPS_PER_VISIT
        if entry.kind == "action" and entry.payload:
            sent = self._execute_actions(session, entry)
            action_failed = not sent
            groups_done += 1

        # 3. Follow-up：处理期间新来的行动一并吸收，但**最多再吸收到本会话
        #    累计 max_groups 组**（2026-09-09 用户要求：连续最多三组，别的
        #    会话有行动就让位）。剩余行动留在队列里，下轮由调度器按公平
        #    规则决定先服务谁。
        #    行动失败已重排队列的，本旅程不再吸收（防止刚重排的失败行动
        #    在同一旅程里被立刻弹出热重试，空转到硬上限被丢弃）。
        for round_i in range(ABSORB_FUSE_ROUNDS):
            if action_failed:
                break
            if groups_done >= max_groups:
                if self._queue.pending_sessions() - {session}:
                    log.info("[%s] 本会话已连续处理 %d 组，其他会话有行动"
                             " → 让位（剩余行动留在队列）",
                             session, groups_done)
                break
            followup = self._queue.pop_session(session)
            if followup is None or followup.kind != "action":
                break
            log.info("[%s] follow-up round %d", session, round_i + 1)
            self._current_entry = followup   # 在途登记：吸收的后续行动
            if followup.payload:
                ok = self._execute_actions(session, followup)
                sent = ok or sent
                groups_done += 1
                if not ok:
                    break
        else:
            # 保险丝熔断：行动未清空，但已连续吸收 ABSORB_FUSE_ROUNDS 轮。
            # 剩余行动仍在队列中，下轮循环继续处理。
            log.warning("[%s] absorb fuse blown (%d rounds), force exit",
                        session, ABSORB_FUSE_ROUNDS)

        # 4. 回首页
        self._safe_back_home(session)

        log.info("=== journey end: %s sent=%s ===", session, sent)
        return sent

    # ------------------------------------------------------------------ 内部
    def _on_friend_page(self) -> bool:
        """当前是否停留在好友申请相关页（新的朋友列表/通过朋友验证）。"""
        try:
            title = self._nav.page_title() or ""
        except Exception:  # noqa: BLE001
            return False
        return "新的朋友" in title or "通过朋友验证" in title

    def _visit_cfg(self, key, default):
        """读本旅程的驻留/公平参数（config 缺失时用默认）。"""
        get = getattr(self._config, "get", None)
        return get(key, default) if get else default

    def _execute_actions(self, session: str, entry: QueueEntry) -> bool:
        """执行会话的全部待办行动。返回是否发送成功。"""
        if not entry.payload:
            return False

        result = self._sender.submit_bundle(session, entry.payload)
        # payload 已落地（成功/已重排/不可重试丢弃）→ 解除在途登记，
        # 此后 SIGTERM 兜底不再重排本条目（避免重启后重复发送）
        if self._current_entry is entry:
            self._current_entry = None
        if result.ok:
            return True

        # 失败处理：以条目为单位重入队（保留重试计数）
        log.warning("[%s] action failed: %s (retryable=%s)",
                    session, result.error, result.retryable)
        if result.retryable:
            self._queue.requeue_entry(entry)
        return False

    def _handle_action_failure(self, entry: QueueEntry,
                               retryable: bool = True):
        """行动执行失败：retryable 才重排；不可重试（如会话不存在）丢弃，
        防止幻影会话名无限排尾循环（实测 JY君C 每分钟刷一次屏）。"""
        if entry.kind == "action" and entry.payload:
            if retryable:
                self._queue.requeue_entry(entry)
            else:
                log.warning("[%s] 行动不可重试，丢弃: %s",
                            entry.session, (entry.payload or "")[:60])

    def _safe_back_home(self, session: str):
        try:
            self._nav.back_to_home()
        except Exception:
            log.exception("[%s] back_to_home failed", session)
