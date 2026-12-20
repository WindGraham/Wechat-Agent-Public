# -*- coding: utf-8 -*-
"""chain.py — dbchain 主事件循环（P2：接入决策层契约，替代 InteractionLoop）。

设计依据：docs/DESIGN_DB_CHAIN.md §7.0/7.3。

与旧链路 InteractionLoop 的关系：
- 替代其「发现」职责：首页 sweep / 红点扫描 / 通知栏桥全部由
  mirror(WAL 增量镜像) + ingest(DB 摄取) 取代，屏幕采集不再发生；
- 复用其「分发」语义：paused / collect / session_allowlist 的处理
  逐条对齐 run_loop.py 的 _wait_and_dispatch / _drain_queue
  （236-314 行，抄语义不抄类）；
- 复用 journey.process_entry(entry) 完整旅程（进入→同步→行动→退出），
  dbchain 模式零改动；
- notify 条目在 dbchain 模式直接丢弃——感知已由 DB 覆盖，
  friend 条目保留走 journey（好友申请处理与感知来源无关）。
  唯一例外：run() 启动时既存的 notify 条目（queue.restore 恢复来源）
  补发一次 LogUpdated，见 _replay_restored_notify。

LogUpdated 桥（不改 ingest.py 的关键手法）：
  构造时给 ingest 传 on_log_updated=lambda s,v,m: self._fire(s,v,m)；
  DbChainLoop 暴露 set_on_log_updated(cb) 存回调，_fire 时构造
  LogUpdated(session=s, version=v, mention_hint=m) 调 cb
  （None 则只记日志）。main.py 决策接线段用 hasattr 探测后接线，
  与 journey.set_on_log_updated 同一回调（proxy.notify_log_updated）。

R4 执行层审查修复（2026-09-09，逐条对应审查编号）：
  1. time.sleep 单参修复——initial_sync 重试（旧 199 行）与主循环
     poll 间隔（旧 241 行）两处都曾 `self._sleep(*2元组)` 必抛
     TypeError，且在 except 内抛出直接崩 run()；
  2. allowlist 比对前 talker ↔ 显示名互翻（白名单配显示名而队列条目
     是 talker 时，action 会永久挂起）；
  3. collect 模式丢弃 action/friend（只采集不回话，与旧链路一致）；
  4. 重同步指数退避 1→2→4→…→60s + 冷却 ≥10min + _resyncing 标志；
  5. 重同步成功后重载 identity（否则名字退化为 talker、四元组快照
     不可回改）；
  6. 重启恢复（queue.restore）的 notify 条目补发一次 LogUpdated，
     否则崩溃窗口内"已入库、未决策"的消息永久丢；
  7. 主循环 sleep 分段（0.25s 粒度检查 _stop），stop() 不再受
     poll_interval 上限拖累；
  8. paused 下 friend 与旧链路一致丢弃（不再挂起）；
  9. harvest_thumbs 低频周期钩子（W1 遗留）。
"""

import json
import logging
import math
import os
import random
import threading
import time

from ...shared.types import LogUpdated

log = logging.getLogger("interaction.dbchain.chain")

# 连续 ingest 失败多少次后触发 mirror.initial_sync() 重同步
RESYNC_AFTER_FAILURES = 3
# initial_sync() 失败重试次数（耗尽抛出让上层/supervisor 感知）
INITIAL_SYNC_RETRIES = 3
INITIAL_SYNC_RETRY_DELAY = (1.0, 2.0)
# 重同步退避/冷却（R4 P1：重同步失败后旧实现每轮立刻再全量拉 166MB）
RESYNC_BACKOFF_BASE = 1.0      # 指数退避起点（秒）
RESYNC_BACKOFF_MAX = 60.0      # 指数退避上限（秒）
RESYNC_COOLDOWN_S = 600.0      # 重同步冷却（≥10 分钟；成败都算）
# stop() 响应粒度：主循环 sleep 分段检查 _stop
STOP_CHECK_GRANULARITY = 0.25
# 缩略图落盘周期钩子（W1 遗留 harvest_thumbs）
HARVEST_INTERVAL_S = 60.0
HARVEST_LIMIT = 50
DEFAULT_ACCOUNT_DIR = "YOUR_ACCOUNT_MD5_DIR"
# 按需开图（AGENTDB_DESIGN.md 流程 C / DESIGN_DB_CHAIN.md 十五-补，2026-09-09）
_DEDUP_WINDOW_S = 900.0
OPEN_IMAGE_MAX = 2                    # 单轮最多开图数（有界）
OPEN_IMAGE_INTERVAL_S = 600           # 同一张图失败后的重试退避（秒）
OPEN_IMAGE_CYCLE_GAP_S = 20           # 两轮开图之间的最小间隔（避免连占手机）


class DbChainLoop:
    """dbchain 主事件循环（接口对齐 InteractionLoop：run(once=False)/stop()）。

    依赖注入（全部在 main.py _assemble_interaction 处连接）：
    - mirror: WxMirror 实例（WAL 增量镜像服务）
    - ingest: DbchainIngest 实例（AgentDB 摄取，内部走 mirror.poll_once）
    - queue:  统一时间序队列（UnifiedQueue）
    - journey: JourneyManager（process_entry 完整旅程）
    - tools:  WeChatTools（wake_and_dim 等；dev 属性为 DeviceCtl）
    - config: RuntimeConfig（paused / session_allowlist /
              dbchain_poll_interval / dbchain_harvest_* 热读取）
    - agentdb: AgentDB 实例（可选；缺省从 ingest.agentdb 取）。identity
              重载后由本循环灌入档案表（users/chatrooms/members + 预建
              sessions），否则四元组快照与 session 名无档可查。
              另用于 allowlist 的 talker ↔ 显示名互翻（R4 P0）。
    - collect: 只读采集模式（main.py 传 args.collect）：action/friend
              一律丢弃，不触设备改状态。
    - image_fetcher: 图片原图获取器（fetch.AgentDBImageFetcher；可选）。
                     缺省 None → 按需开图功能自动关闭（向后兼容）。
    - image_tap_provider: callable(target) -> tap_fn|None（可选）。main.py
              传 bundle_sender.image_tap_fn；tap_fn 喂
              image_fetcher.fetch(tap_fn=...)。缺省 None 同样关闭开图。
    """

    def __init__(self, mirror, ingest, queue, journey, tools, config=None,
                 agentdb=None, collect=False, image_fetcher=None,
                 image_tap_provider=None):
        self._mirror = mirror
        self._ingest = ingest
        self._queue = queue
        self._journey = journey
        self._tools = tools
        self._config = config
        self._collect = bool(collect)
        # AgentDB：显式参数优先，其次 ingest 持有的实例（旧装配无此参数）
        self._agentdb = agentdb if agentdb is not None else getattr(
            ingest, "agentdb", None)

        self._stop = False
        self._sleep = time.sleep
        self._rand = random.uniform
        self._clock = time.time
        # allowlist 挂起日志节流（session → 上次打印时刻）
        self._hold_log_ts = {}
        self._last_served = ""      # 公平调度：最近服务过的会话
        self._poll_failures = 0      # ingest.poll_once 连续失败计数

        # 重同步状态（R4 P1）：冷却时间戳 + 指数退避 + 重入/在途标志
        self._last_resync_ts = None  # 上次重同步尝试时刻（None = 从未）
        self._resync_backoff = RESYNC_BACKOFF_BASE
        self._resyncing = False      # 重同步在途（locate/fetch 可查）

        # 启动时既存的队列条目（queue.restore 恢复来源），drain 时补发
        # 一次 LogUpdated（R4 P2 数据丢失修复）
        self._restore_origin = set()

        # mirror 双水位契约（W5【C】 / W8 新 API）：批提交状态
        self._commit_blocked = False        # 有落库失败批次 → 冻结提交
        self._commit_unsupported_logged = False
        # 投递确认归属：ingest 接了 commit_watermark（W8 精确部分提交）时由
        # ingest 提交，chain **绝不**再整体 commit_cursor（否则会把 ingest
        # 刻意保留的重投区间顺带 ack 掉）。
        self._ingest_commits = bool(
            getattr(self._ingest, "commits_watermark", False))

        # 缩略图周期钩子（W1 遗留）
        self._last_harvest_ts = 0.0

        # 按需开图（AGENTDB_DESIGN 流程 C）：fetcher/tap_provider 构造注入，
        # 缺省 None → 功能自动关闭（向后兼容）。main.py 传
        # AgentDBImageFetcher + bundle_sender.image_tap_fn。
        self._image_fetcher = image_fetcher
        self._image_tap_provider = image_tap_provider
        self._last_open_images_ts = 0.0
        self._open_image_last = {}   # wx_msg_id → 上次尝试时刻（逐图退避）

        # 定期主库校准间隔（秒；0=关闭）。mirror.poll_once 到点用主库重建，
        # 兜住任何"悄悄跟丢"的坏法（重建不动读取水位，零丢消息）。
        try:
            if mirror is not None and config is not None:
                mirror.recalibrate_interval_s = float(
                    config.get("dbchain_mirror_recalibrate_s", 900) or 0)
        except Exception:  # noqa: BLE001 — 注入失败不影响主流程
            log.exception("注入 mirror.recalibrate_interval_s 失败")

        # LogUpdated 桥：ingest 回调 → LogUpdated → 决策层 cb
        self._on_log_updated = None
        self._on_primed = None          # 启动预热回调（首轮摄取后播种水位）
        self._suppress_fire = False     # 预热批次不派发 LogUpdated
        self._ingest_thread = None      # 镜像轮询线程（与 journey 解耦）
        self._ingest_stop = threading.Event()
        # 重启恢复的 action 指纹（防"在途重排 → 重启后又发一遍"，见
        # _already_sent）
        self._restored_actions = set()
        # 构造时把桥接回调注入 ingest（ingest.on_log_updated 是可赋值属性）
        if hasattr(self._ingest, "on_log_updated"):
            self._ingest.on_log_updated = (
                lambda s, v, m: self._fire(s, v, m))

    # ------------------------------------------------------------------ 配置热读
    @property
    def poll_thread_enabled(self):
        """镜像轮询是否独立线程（runtime dbchain_poll_thread，默认 True）。

        关掉 → 回到"poll 与 journey 同线程"的旧语义（发消息期间不摄取）。
        """
        if self._config:
            return bool(self._config.get("dbchain_poll_thread", True))
        return True

    @property
    def poll_interval(self):
        """WAL 轮询间隔（秒，(min,max) 抖动区间；标量配置归一为 (v,v)）。"""
        iv = self._config.get("dbchain_poll_interval", (1.0, 2.0)) \
            if self._config else (1.0, 2.0)
        if isinstance(iv, (tuple, list)):
            iv = tuple(iv)
            if len(iv) >= 2:
                return iv
            if iv:
                try:
                    return (float(iv[0]), float(iv[0]))
                except (TypeError, ValueError):
                    return (1.0, 2.0)
            return (1.0, 2.0)
        try:
            v = float(iv)
        except (TypeError, ValueError):
            return (1.0, 2.0)
        return (v, v)

    @property
    def is_paused(self):
        if self._config:
            return bool(self._config.get("paused", False))
        return False

    @property
    def session_allowlist(self):
        """测试模式会话白名单（runtime.json session_allowlist，默认 []=不限）。"""
        if self._config:
            return self._config.get("session_allowlist", []) or []
        return []

    @property
    def collect(self):
        """只读采集模式（装配期固化，运行期不可热改）。"""
        return self._collect

    @property
    def is_resyncing(self):
        """mirror.initial_sync() 在途标志（R4 P1）。

        build_mirror 会原地 truncate mirror.db，期间 locate/fetch 的 ro
        连接会读到半截库；二者可查本属性决定降级/等待（接线由 W2 负责）。
        """
        return self._resyncing

    @property
    def resync_backoff(self):
        """当前重同步退避秒数（1→2→4→…→RESYNC_BACKOFF_MAX）。"""
        return self._resync_backoff

    @property
    def commit_blocked(self):
        """投递确认是否被冻结（W5【C】：有落库失败批次未提交）。

        True 时 mirror 持久化游标停止推进，未提交区间保留到重启/重同步后
        重投（下游 UNIQUE(talker,wx_msg_id) 幂等吸收）。
        """
        return self._commit_blocked

    @property
    def harvest_interval(self):
        """缩略图落盘周期（秒）；<=0 表示每轮都跑（测试/调试用）。"""
        if self._config:
            try:
                return float(self._config.get(
                    "dbchain_harvest_interval", HARVEST_INTERVAL_S))
            except (TypeError, ValueError):
                return HARVEST_INTERVAL_S
        return HARVEST_INTERVAL_S

    @property
    def harvest_limit(self):
        """每轮最多落盘多少张缩略图（默认 50，增量限速）。"""
        if self._config:
            try:
                return int(self._config.get("dbchain_harvest_limit",
                                            HARVEST_LIMIT))
            except (TypeError, ValueError):
                return HARVEST_LIMIT
        return HARVEST_LIMIT

    @property
    def harvest_enabled(self):
        """harvest 钩子开关（runtime.json dbchain_harvest_thumbs，默认 True）。"""
        if self._config:
            return bool(self._config.get("dbchain_harvest_thumbs", True))
        return True

    @property
    def harvest_workspace(self):
        """落盘根目录：config dbchain_harvest_workspace 优先，
        否则由 agentdb.path（workspace/agentdb/agent.db）反推 workspace。"""
        if self._config:
            ws = self._config.get("dbchain_harvest_workspace", "") or ""
            if ws:
                return ws
        agentdb = self._agentdb
        path = getattr(agentdb, "path", "") if agentdb is not None else ""
        if path:
            return os.path.dirname(os.path.dirname(os.path.abspath(path)))
        return ""

    @property
    def account_dir(self):
        """微信账号目录（dbchain_account_dir；镜像实例次之）。"""
        if self._config:
            acct = self._config.get("dbchain_account_dir", "") or ""
            if acct:
                return acct
        return getattr(self._mirror, "acct_dir", "") or ""

    @property
    def open_images_enabled(self):
        """盲开总开关（runtime dbchain_open_images，默认 **False**）。

        2026-09-09 用户定稿：**盲开已否决**——一张图要抢手机 10–30s，且
        AgentDB 里 63% 的原图长边只有 160–320px（与缩略图无实质增益）。
        改为模型按需 `<tool name="view_image" img_idx="N"/>`
        （见 interaction/dbchain/view.py::ImageViewService）。
        字面默认值同步改成 False：给 chain 传裸 dict 且缺键时也不再盲开。
        """
        if self._config:
            return bool(self._config.get("dbchain_open_images", False))
        return False

    @property
    def open_image_max(self):
        """单轮最多开图数（runtime dbchain_open_image_max，默认 2）。"""
        if self._config:
            try:
                return int(self._config.get("dbchain_open_image_max",
                                            OPEN_IMAGE_MAX))
            except (TypeError, ValueError):
                return OPEN_IMAGE_MAX
        return OPEN_IMAGE_MAX

    @property
    def open_image_interval(self):
        """两次开图的最小间隔（秒，runtime dbchain_open_image_interval_s，
        默认 600）；<=0 每轮都跑（测试/调试用）。"""
        if self._config:
            try:
                return float(self._config.get(
                    "dbchain_open_image_interval_s", OPEN_IMAGE_INTERVAL_S))
            except (TypeError, ValueError):
                return OPEN_IMAGE_INTERVAL_S
        return OPEN_IMAGE_INTERVAL_S

    def set_image_fetcher(self, fetcher, tap_provider=None):
        """后置注入开图组件（main.py 在 DbChainLoop 构造后才装配 fetcher）。

        fetcher: fetch.AgentDBImageFetcher（.fetch(wx_msg_id, tap_fn=...)）；
        tap_provider: callable(target) -> tap_fn|None
                      （main.py 传 bundle_sender.image_tap_fn）。
        任一为 None → 按需开图自动关闭（向后兼容）。
        """
        self._image_fetcher = fetcher
        self._image_tap_provider = tap_provider
        log.info("dbchain: set_image_fetcher fetcher=%s tap_provider=%s（按需开图%s）",
                 type(fetcher).__name__ if fetcher is not None else None,
                 "set" if tap_provider is not None else None,
                 "开启" if (fetcher is not None and tap_provider is not None)
                 else "关闭")

    # ------------------------------------------------------------------ LogUpdated 桥
    def set_on_log_updated(self, cb):
        """LogUpdated 回调热替换（决策层装配时接线用，对齐 journey 同名方法）。"""
        self._on_log_updated = cb

    def set_on_primed(self, cb):
        """启动预热回调：**首轮摄取完成、主循环派发之前**调用一次。

        用途（2026-09-09 用户要求"只回启动后收到的新消息"）：先让镜像里
        停机期间积压的消息全部入库（此时 `_suppress_fire=True` 不派发），
        再让决策层把水位线钉到最新——之后只有真正新到的消息才触发决策。
        不接这个回调时行为与改造前逐字节一致。
        """
        self._on_primed = cb

    def _fire(self, session, version, mention_hint):
        """ingest.on_log_updated 桥接点：构造 LogUpdated 调决策层回调。"""
        if self._suppress_fire:
            log.info("LogUpdated: session=%s version=%d mention_hint=%s"
                     "（启动预热批次，不派发）", session, version,
                     bool(mention_hint))
            return
        updated = LogUpdated(session=session, version=version,
                             mention_hint=bool(mention_hint))
        if self._on_log_updated is not None:
            try:
                self._on_log_updated(updated)
            except Exception:  # noqa: BLE001 — 回调异常不阻塞摄取循环
                log.exception("on_log_updated 回调失败: session=%s", session)
        else:
            log.info("LogUpdated: session=%s version=%d mention_hint=%s "
                     "(decision layer not wired)", updated.session,
                     updated.version, updated.mention_hint)

    def _prime_before_dispatch(self):
        """首轮摄取（不派发）→ 回调播种水位。异常一律吞掉不阻断启动。"""
        self._suppress_fire = True
        try:
            self._poll_ingest()
        except Exception:  # noqa: BLE001 — 预热失败退化为"按老逻辑跑"
            log.exception("启动预热摄取失败（继续按原逻辑运行）")
        finally:
            self._suppress_fire = False
        try:
            self._on_primed()
        except Exception:  # noqa: BLE001 — 播种失败不阻断启动
            log.exception("on_primed 回调失败（水位未播种）")

    # ------------------------------------------------------------------ 主循环
    def run(self, once: bool = False):
        """启动主循环。once=True 时 initial_sync + 一轮 poll + drain 队列后返回。"""
        log.info("dbchain loop start: once=%s collect=%s", once, self._collect)
        try:
            self._tools.dev.wake_and_dim()
        except Exception:
            log.exception("wake_and_dim failed")

        self._initial_sync_with_retry()
        # 镜像就绪后（重）载 identity：首次运行 mirror.db 此前不存在，
        # 装配期无法加载；重同步后也需要刷新联系人/群档案。
        self._reload_identity()
        # 记录启动时既存的队列条目（queue.restore 恢复来源）：
        # 这些 notify 条目承载"崩溃窗口内已入库、未决策"的消息，
        # drain 时补发一次 LogUpdated（R4 P2）。
        self._capture_restore_origin()
        # 启动预热：先把停机期间积压的消息摄进 AgentDB（不派发），再让决策层
        # 播种水位——只回启动后新到的消息（用户 2026-09-09 要求）。
        # 未接线 on_primed 时整段跳过，行为与改造前一致。
        if self._on_primed is not None and not once:
            self._prime_before_dispatch()

        try:
            if once:
                self._run_once()
            else:
                self._main_loop()
        finally:
            try:
                self._tools.dev.restore_screen()
            except Exception:
                log.exception("restore_screen failed")
            try:
                self._close_mirror()
            except Exception:
                log.exception("mirror close failed")

    def stop(self):
        self._stop = True
        self._ingest_stop.set()

    def _pending_range(self):
        """mirror 的未提交区间（property 或方法两种形态都兼容；拿不到 → None）。"""
        pending = getattr(self._mirror, "pending_msg_id_range", None)
        try:
            return pending() if callable(pending) else pending
        except Exception:  # noqa: BLE001
            return None

    def _close_mirror(self):
        """关闭镜像；投递未确认时显式 `commit_pending=False`（W8 close 语义）。

        `mirror.close()` 默认 `commit_pending=True` 会把**内存读取游标**直接
        flush 成"已投递"——落库失败的批次、以及 commit_watermark 刻意保留的
        重投区间都会被 ack（正是"用重同步掩盖丢消息"）。故只在下列条件**全部**
        成立时才允许 flush：
        - `_poll_failures == 0`：本次会话没有 poll 异常（W8 建议的绑定）；
        - `not _commit_blocked`：chain 兜底提交路径没有冻结中的失败批；
        - `pending_msg_id_range is None`：mirror 自己也没有未提交区间
          （ingest 的 commit_watermark 部分提交会刻意留下这种区间）。
        旧版 mirror（close 不收参数）→ 退化原样调用并警告。
        """
        close = getattr(self._mirror, "close", None)
        if not callable(close):
            return
        pending = self._pending_range()
        allow_flush = (self._poll_failures == 0
                       and not self._commit_blocked
                       and pending is None)
        if allow_flush:
            close()
            return
        try:
            close(commit_pending=False)
        except TypeError:
            log.warning("mirror.close 不接受 commit_pending（旧版）：未提交区间"
                        "可能被 flush 成已投递（丢批风险）")
            close()
        else:
            log.warning("close: 保留未提交区间 %s 待重启重投"
                        "（poll_failures=%d blocked=%s）",
                        pending, self._poll_failures, self._commit_blocked)

    # ------------------------------------------------------------------ identity
    def _reload_identity(self):
        """从镜像库（重）载 IdentityBook（经 ingest 引用，装配期可能未加载）。

        重载时机：initial_sync 成功之后、首轮 poll 之前；**运行期重同步成功后
        同样调用**（R4 P2：否则名字退化为 talker、四元组快照不可回改）。
        重载成功后把档案灌入 AgentDB（users/chatrooms/chatroom_members +
        预建 sessions）——顺序必须是「先档案后消息」：transform 的发送者
        四元组快照与 session 名都要查档案表，先灌档案才不会把群昵称/备注
        丢成空串。灌档失败只记日志（沿用空/上次档案，不阻塞消息摄取）。
        """
        identity = getattr(self._ingest, "identity", None)
        mirror_path = getattr(self._mirror, "mirror_path", None)
        if identity is None or not mirror_path:
            return
        try:
            identity.load(mirror_path)
        except Exception:  # noqa: BLE001 — identity 缺失不阻塞消息摄取
            log.exception("identity 加载失败（继续用空档案）: %s", mirror_path)
            return
        agentdb = self._agentdb
        if agentdb is None:
            return
        try:
            stats = agentdb.sync_identity(identity)
            log.info("AgentDB 档案灌入: %d users / %d chatrooms / %d members"
                     " / %d sessions 预建", stats.get("users", 0),
                     stats.get("chatrooms", 0), stats.get("members", 0),
                     stats.get("sessions", 0))
        except Exception:  # noqa: BLE001 — 灌档失败不阻塞消息摄取
            log.exception("AgentDB 档案灌入失败（继续用上次档案）")

    # ------------------------------------------------------------------ 同步
    def _initial_sync_with_retry(self):
        """initial_sync 失败重试 INITIAL_SYNC_RETRIES 次后抛。

        R4 P1 硬伤修复：旧实现 `self._sleep(*INITIAL_SYNC_RETRY_DELAY)` 把
        2 元组展开成两个位置参数，time.sleep 只收 1 参 → TypeError，且该
        异常在 except 内抛出不被捕获 → run() 直接崩。现在先取抖动值再单参
        传入（`_sleep(self._rand(*delay))`）。
        """
        last_err = None
        for attempt in range(1, INITIAL_SYNC_RETRIES + 1):
            try:
                self._mirror.initial_sync()
                self._poll_failures = 0
                self._resync_backoff = RESYNC_BACKOFF_BASE
                return
            except Exception as e:  # noqa: BLE001
                last_err = e
                log.exception("initial_sync 失败（第 %d/%d 次）: %s",
                              attempt, INITIAL_SYNC_RETRIES, e)
                if attempt < INITIAL_SYNC_RETRIES:
                    delay = self._rand(*INITIAL_SYNC_RETRY_DELAY)
                    log.info("initial_sync 重试等待 %.1fs", delay)
                    self._sleep(delay)      # 单参！time.sleep(delay)
        raise RuntimeError(
            f"dbchain initial_sync 连续 {INITIAL_SYNC_RETRIES} 次失败") \
            from last_err

    def _poll_ingest(self):
        """一轮摄取：ingest.poll_once()（内部走 mirror.poll_once）。

        异常捕获记日志继续；连续 RESYNC_AFTER_FAILURES 次失败
        经 _maybe_resync() 尝试 mirror.initial_sync() 重同步（带冷却/退避）。
        """
        try:
            stats = self._ingest.poll_once()
            self._poll_failures = 0
            # 投递确认：ingest 已接 commit_watermark（W8 精确部分提交）时由它
            # 提交，chain 不再整体推进游标；旧版 ingest（无此接线）才走兜底。
            if not self._ingest_commits:
                self._commit_batch(stats)
            if stats.get("inserted"):
                log.info("ingest: polled=%d inserted=%d sessions=%d",
                         stats.get("polled", 0), stats.get("inserted", 0),
                         len(stats.get("sessions", [])))
        except Exception as e:  # noqa: BLE001 — 循环容错，不向外抛
            self._poll_failures += 1
            log.exception("ingest.poll_once 失败（连续 %d 次）: %s",
                          self._poll_failures, e)
            if self._poll_failures >= RESYNC_AFTER_FAILURES:
                log.warning("连续 %d 次摄取失败，尝试 mirror 全量重同步",
                            self._poll_failures)
                self._maybe_resync(f"连续 {self._poll_failures} 次摄取失败")

    def _commit_batch(self, stats):
        """投递确认：把 mirror 持久化游标推进到本批最大 msgId（W5【C】）。

        mirror 的双水位契约（mirror.py §379-452 / §875-897）：`poll_once` 只
        推进**内存**读取游标 `last_msg_id`，持久化游标 `committed_msg_id`
        必须由下游在确认落库后调 `commit_cursor(upto)` 才写盘。不接线有两个
        后果：① 稳态运行持久化游标永不推进；② `mirror.close()` 默认
        `commit_pending=True` 会把读取游标直接 flush 成"已投递"——某批 talker
        落库失败时这批就被当成投递成功（用重同步掩盖丢消息）。

        语义：
        - 仅当本批**无 errors** 才提交，水位 = `mirror.last_msg_id`（= 本批
          含此前已返回批次的最大 msgId；commit_cursor 自身会拒绝超过读取
          游标的提交）；
        - 本批有 errors → 不提交，并置 `_commit_blocked`：**此后也不再提交**。
          因为任何更大的水位都会把失败批次一并 ack（commit_cursor 只能整体
          前进），失败区间保留到重启 / 重同步后重投，下游
          UNIQUE(talker,wx_msg_id) 幂等吸收；
        - 若 ingest 统计里带上了本批原始行（`stats["rows"]`，未来可选）且
          mirror 提供 `commit_watermark`，则改走精确部分提交（W8 的
          commit_watermark 会把失败 talker 的已落库水位算进来），此时无需
          冻结；
        - mirror 无 `commit_cursor`（老版本）→ 退化为旧行为（只警告一次）。
        返回是否真的推进了持久化游标。
        """
        mirror = self._mirror
        commit = getattr(mirror, "commit_cursor", None)
        if not callable(commit):
            if not self._commit_unsupported_logged:
                self._commit_unsupported_logged = True
                log.warning("mirror 无 commit_cursor（旧版）：无法批提交，退化为"
                            "close() 全量 flush 语义（落库失败的批次会被当已投递）")
            return False
        if not isinstance(stats, dict) or not stats.get("polled"):
            return False

        # 可选精确路径：ingest 带上了本批行 + mirror 提供 commit_watermark
        rows = stats.get("rows")
        commit_wm = getattr(mirror, "commit_watermark", None)
        if rows and callable(commit_wm):
            try:
                upto = commit_wm(list(rows), agentdb=self._agentdb,
                                 ingest_result=stats)
            except Exception:  # noqa: BLE001 — 提交失败不阻塞主循环
                log.exception("commit_watermark 失败（下批再试）")
                return False
            if upto:
                log.debug("mirror commit_watermark -> %s", upto)
            return bool(upto)

        errors = stats.get("errors") or []
        if errors:
            if not self._commit_blocked:
                log.error("本批 %d 个 talker 落库失败：冻结 mirror 游标提交"
                          "（持久化水位停在 %s，未提交区间 %s 重启/重同步后重投）",
                          len(errors),
                          getattr(mirror, "committed_msg_id", "?"),
                          getattr(mirror, "last_msg_id", "?"))
            self._commit_blocked = True
            return False
        if self._commit_blocked:
            log.warning("存在未提交的失败批次：跳过提交（upto=%s）",
                        getattr(mirror, "last_msg_id", "?"))
            return False
        upto = int(getattr(mirror, "last_msg_id", 0) or 0)
        if upto <= 0:
            return False
        try:
            ok = commit(upto)
        except Exception:  # noqa: BLE001 — 提交失败不阻塞主循环
            log.exception("commit_cursor(%s) 失败（下批再试）", upto)
            return False
        if ok:
            log.debug("mirror commit_cursor -> %s", upto)
        return bool(ok)

    def _maybe_resync(self, reason: str = "") -> bool:
        """触发一次 mirror 全量重同步（冷却 + 指数退避 + 重入保护）。

        R4 P1 修复要点：
        - **冷却**：任何一次尝试之后 RESYNC_COOLDOWN_S（默认 600s）内不再
          重同步（成败都算）——旧实现只在成功时清零 _poll_failures，
          失败后计数保持 ≥3，下一轮立刻再全量拉 166MB；
        - **指数退避**：失败时退避 1→2→4→…→RESYNC_BACKOFF_MAX，下一次
          允许时刻取 max(冷却, 退避)；
        - **计数重置**：无论成败都清零 _poll_failures 并重新累计；
        - **在途标志**：重同步期间 _resyncing=True（暴露为 is_resyncing，
          供 locate/fetch 判断是否读到半截 mirror.db）；
        - **成功后重载 identity**（R4 P2）；
        - **绝不 force 重建**（W8 语义收紧）：`initial_sync()` 默认只在镜像
          缺失/损坏（quick_check、parse_wal 异常）时重建，其余情况只回退
          读取游标到持久化水位。纯投递失败（poll 异常）走这里只会"回退游标
          + 重投"，不会拉 166MB 全量；镜像损坏由 mirror 内部自己重建。
        返回是否重同步成功。
        """
        if self._resyncing:
            log.info("重同步在途，跳过本次触发（%s）", reason)
            return False
        now = self._clock()
        if self._last_resync_ts is not None:
            wait = max(RESYNC_COOLDOWN_S, self._resync_backoff)
            elapsed = now - self._last_resync_ts
            if elapsed < wait:
                log.warning("重同步冷却中（%s）：距上次 %.0fs < %.0fs，本轮跳过",
                            reason, elapsed, wait)
                self._poll_failures = 0     # 冷却期内不再每轮重拉
                return False
        self._resyncing = True
        ok = False
        try:
            # 不传 force：投递失败只需回退游标重投，绝不整库重建（W8）
            self._mirror.initial_sync()
            ok = True
        except Exception as e:  # noqa: BLE001 — 重同步失败只记日志
            log.exception("重同步失败 %s（退避至 %.0fs 后再试）", e,
                          min(self._resync_backoff * 2, RESYNC_BACKOFF_MAX))
        finally:
            self._resyncing = False
            self._last_resync_ts = self._clock()
            # 成败都重置：失败进入冷却/退避，不再每轮全量（R4 P1）
            self._poll_failures = 0
        if ok:
            self._resync_backoff = RESYNC_BACKOFF_BASE
            log.warning("mirror 全量重同步完成（%s）", reason)
            # W5【C】：重同步会把读取游标回退到持久化水位（mirror.initial_sync），
            # 失败区间因此被重投 → 解除提交冻结，重新按批提交。
            if self._commit_blocked:
                log.warning("重同步完成：解除游标提交冻结，失败区间将重新投递")
                self._commit_blocked = False
            # R4 P2：重同步后必须重载 identity（名字/四元组快照跟随）
            self._reload_identity()
        else:
            self._resync_backoff = min(self._resync_backoff * 2,
                                       RESYNC_BACKOFF_MAX)
        return ok

    # ------------------------------------------------------------------ 重启恢复
    def _capture_restore_origin(self):
        """记录启动时队列里既存的会话（= queue.restore 恢复来源）。

        ingest 只在**新插入**时发 LogUpdated：崩溃窗口内"已入库、未决策"
        的 notify 条目重启后若照常丢弃，这条消息就永久丢。故启动时既存的
        条目在 drain 时补发一次 LogUpdated（幂等：决策层按水位差分补齐）。
        """
        try:
            snap = self._queue.snapshot() if self._queue is not None else []
            self._restore_origin = {e.session for e in snap}
            # action 指纹：重启后若发现"同样的正文最近已经由我发出"，就不再发
            self._restored_actions = {
                (e.session, (getattr(e, "payload", "") or "").strip())
                for e in snap if getattr(e, "kind", "") == "action"}
        except Exception:  # noqa: BLE001 — 快照失败退化为旧语义（丢弃）
            log.exception("restore-origin 快照失败（恢复条目按普通 notify 丢弃）")
            self._restore_origin = set()
        if self._restore_origin:
            log.info("queue restore-origin 条目 %d 个：drain 时补发 LogUpdated",
                     len(self._restore_origin))

    def _replay_restored_notify(self, entry):
        """重启恢复的 notify 条目：补发一次 LogUpdated 后照常丢弃。

        语义：dbchain 下普通 notify 一律丢弃（感知由 DB 覆盖），**唯一例外**
        是 run() 启动时既存的条目——它是"崩溃窗口内已入库、未决策"消息的
        唯一凭证。补发只是把决策层叫醒（LogUpdated 不含正文），决策层用
        get_new_since(session, 自己的水位) 差分，重复补发也不会重复回话。
        条目去向不变：仍然丢弃，不进 journey、不触设备。
        """
        session = entry.session
        if session not in self._restore_origin:
            log.debug("dbchain: drop notify %s (DB 感知已覆盖)", session)
            return
        self._restore_origin.discard(session)   # 每个会话只补发一次
        # LogUpdated.session 契约 = 显示名（与 ingest._ingest_agentdb 一致）：
        # 恢复条目若是 talker，用 agentdb.session_name 翻成当前显示名再上报。
        display = session
        if self._agentdb is not None:
            try:
                display = self._agentdb.session_name(session) or session
            except Exception:  # noqa: BLE001 — 翻译失败就用原值
                log.exception("session_name 查询失败: %s", session)
        version = self._session_version(session)
        log.info("dbchain: restore-origin notify %s 补发 LogUpdated"
                 "（session=%s version=%s mention=%s）", session, display,
                 version, entry.mention)
        self._fire(display, version, entry.mention)

    # ------------------------------------------------------------------ 单轮
    def _run_once(self):
        """单轮执行：poll + drain 队列 + 按需开图 + 低频 harvest。"""
        self._poll_ingest()
        self._drain_queue()
        self._open_pending_images()
        self._maybe_harvest()

    def _main_loop(self):
        """主循环：poll ingest → drain queue → harvest → 分段 sleep 随机化间隔。

        R4 P1 硬伤修复：旧实现 `self._sleep(*self.poll_interval)` 同 initial_sync
        重试一样把 2 元组展开成两个位置参数 → time.sleep 必抛 TypeError；
        且旧实现一次性睡满 poll_interval，stop() 响应延迟被 poll_interval 封顶
        （R4 P3）。现在取抖动值后分段睡（每 0.25s 检查 _stop）。

        **2026-09-09 上线实测**：`_drain_queue` 里的 journey 发一条消息要
        20–50s（拟人输入），期间同线程的 `_poll_ingest` 完全停摆 → 会话多时
        摄取成批滞后（实测 6 分钟零摄取）。故把镜像轮询拆到独立线程
        （`dbchain_poll_thread`，默认开；关掉即回到旧单线程语义）。
        AgentDB 连接是 `check_same_thread=False` + `_DB_LOCK`，跨线程安全。
        """
        if self.poll_thread_enabled:
            self._start_ingest_thread()
        while not self._stop:
            if not self.poll_thread_enabled:
                self._poll_ingest()
            self._drain_queue()
            self._open_pending_images()
            self._maybe_harvest()
            self._sleep_interruptible(self._rand(*self.poll_interval))

    def _start_ingest_thread(self):
        """启动镜像轮询线程（幂等；异常只记日志，绝不影响主循环）。"""
        if self._ingest_thread is not None and self._ingest_thread.is_alive():
            return
        self._ingest_stop.clear()

        def _run():
            log.info("dbchain: 镜像轮询线程启动（与 journey 解耦）")
            while not self._stop and not self._ingest_stop.is_set():
                try:
                    self._poll_ingest()
                except Exception:  # noqa: BLE001 — 轮询线程绝不因异常退出
                    log.exception("镜像轮询线程异常（继续）")
                self._sleep_interruptible(self._rand(*self.poll_interval))
            log.info("dbchain: 镜像轮询线程退出")

        t = threading.Thread(target=_run, daemon=True,
                             name="dbchain-ingest")
        self._ingest_thread = t
        t.start()

    def _sleep_interruptible(self, duration):
        """分段 sleep（STOP_CHECK_GRANULARITY 粒度检查 _stop）。

        按段数（而非墙钟）切分：测试注入 no-op `_sleep` 时不会空转。
        """
        try:
            total = max(0.0, float(duration))
        except (TypeError, ValueError):
            total = 0.0
        if total <= 0:
            return
        n = max(1, int(math.ceil(total / STOP_CHECK_GRANULARITY)))
        chunk = total / n
        for _ in range(n):
            if self._stop:
                return
            self._sleep(chunk)

    # ------------------------------------------------------------------ 缩略图落盘
    def _maybe_harvest(self):
        """低频调 agentdb.harvest_thumbs（W1 遗留钩子）。

        - 周期由 dbchain_harvest_interval 控（默认 60s；<=0 每轮都跑）；
        - limit=dbchain_harvest_limit（默认 50，增量限速）；
        - acct_dir 取 dbchain_account_dir（config 优先，镜像实例次之）；
        - 任何异常只记日志，绝不影响主循环（缩略图是锦上添花，不是链路必需）。
        """
        if not self.harvest_enabled:
            return
        agentdb = self._agentdb
        if agentdb is None or not hasattr(agentdb, "harvest_thumbs"):
            return
        now = self._clock()
        interval = self.harvest_interval
        if interval > 0 and self._last_harvest_ts and \
                now - self._last_harvest_ts < interval:
            return
        self._last_harvest_ts = now
        adb = getattr(self._mirror, "device", None)
        if adb is None:
            log.debug("harvest: mirror.device 缺失，跳过缩略图落盘")
            return
        acct_dir = self.account_dir
        if not acct_dir:
            log.debug("harvest: dbchain_account_dir 未配置，跳过缩略图落盘")
            return
        try:
            stats = agentdb.harvest_thumbs(
                adb, acct_dir, limit=self.harvest_limit,
                workspace=self.harvest_workspace)
        except TypeError:
            # 旧签名（无 limit/workspace 关键字）兜底
            try:
                stats = agentdb.harvest_thumbs(adb, acct_dir)
            except Exception:  # noqa: BLE001
                log.exception("harvest_thumbs 失败（不影响主循环）")
                return
        except Exception:  # noqa: BLE001 — 缩略图失败绝不拖垮主循环
            log.exception("harvest_thumbs 失败（不影响主循环）")
            return
        if isinstance(stats, dict) and stats.get("total"):
            log.info("harvest_thumbs: 扫 %s 落盘 %s 缺 %s 错 %s",
                     stats.get("total"), stats.get("ok"),
                     stats.get("missing"), stats.get("errors"))

    # ------------------------------------------------------------------ 按需开图
    # AGENTDB_DESIGN.md 流程 C / DESIGN_DB_CHAIN.md 十五-补（2026-09-09）：
    #   挑 kind='image' 且缩略图已落盘、原图未取回的消息，点开查看器让微信
    #   自动下载原图，再经 fetcher 拉回解码回写 AgentDB。有界（单轮最多 N
    #   张）、可关（dbchain_open_images=false）、绝不阻塞 poll（异常全吞）。
    def _query_pending_images(self, limit):
        """AgentDB 里待开原图的图片消息（最近 N 行，ts 降序）。异常吞掉。"""
        agentdb = self._agentdb
        if agentdb is None:
            return []
        conn = getattr(agentdb, "conn", None)
        if conn is None:
            return []
        return conn.execute(
            "SELECT id, talker, seq, wx_msg_id, msg_svr_id, ts, kind, text,"
            " extra_json, img_idx, thumb_path, is_mine, sender_wxid,"
            " sender_group_nick, sender_nickname, sender_remark"
            " FROM messages"
            " WHERE kind='image' AND thumb_path!='' AND full_path=''"
            " AND fetch_status NOT IN ('full_ok','full_raw_wxgf')"
            " ORDER BY ts DESC LIMIT ?", (int(limit),)).fetchall()

    def _open_image_target(self, row):
        """AgentDB 行 → locate.LocateTarget（开图定位锚）；无 thumb_md5 返回 None。

        msgs_from_bottom/est_screens 固定 0/0.0（开图只做屏上缩略图匹配，
        不做滚动规划）。无 thumb_md5 的行直接跳过（标 thumb_missing 由
        harvest 负责，本处不写 DB）。
        """
        from .locate import LocateTarget
        talker = row["talker"] or ""
        extra = {}
        raw = row["extra_json"] or ""
        if isinstance(raw, dict):
            extra = raw
        elif raw:
            try:
                v = json.loads(raw)
                if isinstance(v, dict):
                    extra = v
            except (ValueError, TypeError):
                extra = {}
        thumb_md5 = (extra.get("thumb_md5") or "").strip().lower()
        if not thumb_md5:
            log.info("open_images: id=%s msgId=%s 无 thumb_md5，跳过",
                     row["id"], row["wx_msg_id"])
            return None
        display = (row["sender_group_nick"] or row["sender_remark"]
                   or row["sender_nickname"] or row["sender_wxid"] or "")
        # img_w/img_h：定位层的"几何 + 顺序"判据要用**原图**宽高比
        # （2026-09-09 P0-A）。LocateTarget 字段按存在性过滤——老版本
        # 没这两个字段时自动跳过，行为退回模板匹配。
        kw = dict(
            wx_msg_id=int(row["wx_msg_id"] or 0),
            msg_svr_id=int(row["msg_svr_id"] or 0),
            kind=row["kind"] or "image",
            exact_content=row["text"] or "",
            sender_display=display,
            create_time=int(row["ts"] or 0),
            thumb_md5=thumb_md5,
            msgs_from_bottom=0,
            est_screens=0.0,
            is_send=1 if row["is_mine"] else 0,
            is_group=bool(talker.endswith("@chatroom")),
            talker=talker,
            thumb_path=row["thumb_path"] or "",
            img_idx=int(row["img_idx"] or 0),
            img_w=int(extra.get("w") or 0),
            img_h=int(extra.get("h") or 0),
        )
        fields = getattr(LocateTarget, "__dataclass_fields__", {})
        return LocateTarget(**{k: v for k, v in kw.items() if k in fields})

    def _open_one_image(self, fetcher, provider, talker, row):
        """开一张图：进会话 → LocateTarget → tap_fn → fetcher.fetch → 返回。

        无 thumb_md5（target=None）直接跳过；tap_provider(target) 只传一个
        位置参数（bundle_sender.image_tap_fn 其余参数有默认值）。
        """
        wx_msg_id = int(row["wx_msg_id"] or 0)
        try:
            target = self._open_image_target(row)
            if target is None:
                return
        except Exception:  # noqa: BLE001
            log.exception("open_images: msgId=%s session=%s 构造目标失败",
                          wx_msg_id, talker)
            return
        # 进会话：tap_fn 只在**当前屏**做缩略图匹配，不进会话等于永远定位不到
        if not self._enter_session_for_open(talker):
            return
        try:
            tap_fn = provider(target)
        except Exception:  # noqa: BLE001
            log.exception("open_images: msgId=%s session=%s 取 tap_fn 失败",
                          wx_msg_id, talker)
            return
        if tap_fn is None:
            log.info("open_images: msgId=%s session=%s ok=%s error=%s",
                     wx_msg_id, talker, False, "image_tap_provider 返回 None")
            return
        try:
            result = fetcher.fetch(wx_msg_id, tap_fn=tap_fn)
            ok = bool(getattr(result, "ok", False))
            error = getattr(result, "error", "") or ""
            # 只有真的点开过查看器才需要返回（source='local' = 设备已有，直接拉回）
            if getattr(result, "source", "") == "tapped":
                self._back_to_chat_after_open()
        except Exception:  # noqa: BLE001
            log.exception("open_images: msgId=%s session=%s fetch 异常",
                          wx_msg_id, talker)
            return
        log.info("open_images: msgId=%s session=%s ok=%s error=%s",
                 wx_msg_id, talker, ok, error)

    def _enter_session_for_open(self, talker):
        """开图前进入目标会话；成功返回会话显示名，失败返回 ""。

        2026-09-09：`locate.make_tap_fn` 只在**当前屏**做缩略图模板匹配，
        不进会话就永远"屏上未定位到目标图片"（功能等于关闭）。
        异常一律吞掉（开图是尽力而为，不能影响 poll）。
        """
        try:
            name = self._agentdb.session_name(talker) or talker
        except Exception:  # noqa: BLE001
            name = talker
        tools = getattr(self, "_tools", None)
        if tools is None or not hasattr(tools, "enter_session"):
            log.info("open_images: 无 enter_session 能力，跳过 %s", name)
            return ""
        try:
            r = tools.enter_session(name)
        except Exception:  # noqa: BLE001
            log.exception("open_images: 进会话异常 session=%s", name)
            return ""
        if not bool(getattr(r, "success", False)):
            log.info("open_images: 进会话失败 session=%s err=%s", name,
                     getattr(r, "error", ""))
            return ""
        return name

    def _back_to_chat_after_open(self):
        """开图后返回聊天页（只在真的点开过查看器时调用）。"""
        try:
            dev = getattr(getattr(self, "_tools", None), "dev", None)
            if dev is None:
                return
            dev.back()
            wait = getattr(dev, "wait_random", None)
            if callable(wait):
                wait(400, 800)
            else:
                self._sleep(0.5)
        except Exception:  # noqa: BLE001
            log.exception("open_images: 返回聊天页失败")

    def _open_pending_images(self):
        """按需开图入口：挑待开图消息 → 点开 → 等原图 → 拉回。

        - 总开关 dbchain_open_images（默认 True）；collect 模式跳过；
        - 构造未注入 image_fetcher/image_tap_provider → 自动关闭（向后兼容）；
        - 单轮最多 dbchain_open_image_max（默认 2）张；两次之间至少
          dbchain_open_image_interval_s（默认 600）秒；
        - 开图会切屏（进会话→点开→返回），故串行于 _run_once/_main_loop，
          不与 _drain_queue 并发；整段 try/except，异常绝不逃逸影响 poll。
        """
        if self._collect or not self.open_images_enabled:
            return
        fetcher = self._image_fetcher
        provider = self._image_tap_provider
        if fetcher is None or provider is None:
            return
        limit = self.open_image_max
        if limit <= 0:
            return
        now = self._clock()
        # 轮间最小间隔：避免连续切屏把手机占满（每张开图 ≈ 进会话+点开+
        # 等下载+返回，10~30s）。注意这不是"每张图的退避"——逐图退避见
        # _open_image_last（同一张失败后 interval 秒内不再重试）。
        if self._last_open_images_ts and \
                now - self._last_open_images_ts < OPEN_IMAGE_CYCLE_GAP_S:
            return
        self._last_open_images_ts = now

        agentdb = self._agentdb
        if agentdb is None or not hasattr(agentdb, "conn"):
            return
        try:
            rows = self._query_pending_images(limit)
            if not rows:
                return

            # 白名单过滤（与分发/决策同一口径）：只给"会参与决策"的会话开图，
            # 不给公众号/黑名单/未授权会话白烧设备时间。allow 为空 = 不限。
            allow = self.session_allowlist
            if allow:
                rows = [r for r in rows
                        if self._is_allowed(r["talker"] or "", allow)]
                if not rows:
                    return

            # 逐图退避：同一张图失败后 interval 秒内不再重试
            interval = self.open_image_interval
            fresh = []
            for row in rows:
                wid = int(row["wx_msg_id"] or 0)
                last = self._open_image_last.get(wid, 0.0)
                if interval > 0 and last and now - last < interval:
                    continue
                fresh.append(row)
            if not fresh:
                return
            # 清理过期条目，防字典无限增长
            if len(self._open_image_last) > 512:
                self._open_image_last = {
                    k: v for k, v in self._open_image_last.items()
                    if now - v < max(interval, OPEN_IMAGE_INTERVAL_S)}

            # 按会话分组：同会话的图尽量一批处理（少切屏）
            by_session = {}
            for row in fresh:
                by_session.setdefault(row["talker"] or "", []).append(row)
            for talker, group in by_session.items():
                for row in group:
                    self._open_image_last[int(row["wx_msg_id"] or 0)] = now
                    self._open_one_image(fetcher, provider, talker, row)
        except Exception:  # noqa: BLE001 — 开图绝不逃逸影响 poll
            log.exception("open_images: 开图流程异常（不影响主循环）")

    # ------------------------------------------------------------------ 分发
    # 语义逐条对齐 run_loop.py _wait_and_dispatch/_drain_queue（236-314 行）：
    #   collect → action/friend 丢弃（只采集不回话）；
    #   paused → action 原样 reinsert 不丢 / notify、friend 丢弃；
    #   allowlist 非白名单 → action hold+reinsert+节流日志 / 其余丢弃；
    #   其余 → journey.process_entry(entry)。
    # dbchain 特有：notify 条目一律丢弃（感知已由 DB 覆盖，无需进会话同步），
    # 唯一例外是重启恢复来源的 notify（补发一次 LogUpdated）。
    def _drain_queue(self):
        """清空队列（once 模式与非 once 模式共用；暂停时行动条目保留）。

        held：本轮已挂起的 session 集合，pop_next(exclude=held) 跳过，
        防挂起的 priority action 反复堵队首饿死其他条目
        （语义对齐 run_loop.py _wait_and_dispatch 243-244 行）。
        """
        held = set()
        while not self._stop:
            # 公平调度（2026-09-09 用户要求）：一个会话连续处理最多 N 组后
            # 让位。journey 内部已经限制了单次驻留的组数；这里再兜一层——
            # 出队时若还有其他会话待办，就把"刚服务过的会话"排除一轮，
            # 避免同一会话的剩余行动因 ts 更早而立刻又被选中。
            exclude = set(held)
            last = getattr(self, "_last_served", "")
            pending_fn = getattr(self._queue, "pending_sessions", None)
            if last and callable(pending_fn) and (pending_fn() - {last}):
                exclude.add(last)
            entry = self._queue.pop_next(exclude=exclude)
            if entry is None:
                return
            if self._collect and entry.kind in ("action", "friend"):
                # 只读采集模式：不执行动作、不通过好友（与 run_loop 一致）
                log.info("collect mode: drop %s %s (只采集不回话)",
                         entry.kind, entry.session)
                continue
            if entry.kind == "notify":
                self._replay_restored_notify(entry)
                continue
            if self.is_paused:
                if entry.kind == "action":
                    # 行动承载着对用户的承诺：暂停时原样放回队列
                    log.info("paused: requeue action %s (keep position)",
                             entry.session)
                    self._queue.reinsert(entry)
                    return
                # 其余（friend 等）：暂停时丢弃——对齐旧链路 run_loop 语义
                # （R4 P3：旧实现把 friend 也挂起，与旧链路不一致）
                log.info("paused: drop %s %s", entry.kind, entry.session)
                continue
            if entry.kind == "action" and self._already_sent(entry):
                log.info("重复发送拦截：%s 的这条 action 最近已发出过，丢弃"
                         "（重启在途重排导致）", entry.session)
                continue
            allow = self.session_allowlist
            if allow and not self._is_allowed(entry.session, allow):
                # 测试模式（白名单）：action 挂起不丢（承载对用户的
                # 承诺），其余丢弃；挂起日志节流（同一会话 60s 只打一条）
                now = self._clock()
                last = self._hold_log_ts.get(entry.session, 0.0)
                if now - last >= 60:
                    log.info("allowlist: hold %s %s（只跑 %s）",
                             entry.kind, entry.session, allow)
                    self._hold_log_ts[entry.session] = now
                if entry.kind == "action":
                    held.add(entry.session)   # 本轮不再弹出（防堵队首）
                    self._queue.reinsert(entry)
                else:
                    log.debug("allowlist: drop %s %s", entry.kind,
                              entry.session)
                continue
            self._last_served = entry.session
            self._dispatch(entry)

    # ------------------------------------------------------------------ allowlist
    def _is_allowed(self, session, allow) -> bool:
        """白名单命中判定：talker / 显示名任一命中即放行（R4 P0）。

        白名单配的是显示名（如 "示例群H"），而队列条目可能来自 talker
        （决策层显式 session 属性、旧快照、旅程 requeue）——直接字符串比对
        会让 action 永久挂起。这里先做双向翻译再比对。
        """
        try:
            return bool(self._session_aliases(session) & set(allow))
        except Exception:  # noqa: BLE001 — 翻译失败退化为原样比对
            log.exception("allowlist 别名解析失败: %s", session)
            return session in allow

    def _session_aliases(self, session) -> set:
        """一个会话的等价标签集合：{原值, 显示名, talker}。"""
        names = {session}
        if not session:
            return names
        agentdb = self._agentdb
        if agentdb is None:
            return names
        try:
            name = agentdb.session_name(session)   # talker → 显示名
            if name:
                names.add(name)
        except Exception:  # noqa: BLE001
            log.exception("session_name 查询失败: %s", session)
        talker = self._talker_for_session(session)
        if talker:
            names.add(talker)
        return names

    def _talker_for_session(self, session):
        """显示名 → talker（sessions 表）。找不到 / 不可用 → None。

        优先用 agentdb 的显式解析方法（若 W9 后续提供），否则只读 SELECT。
        直接读 agentdb.conn 的说明：_drain_queue 跑在主线程，与 ingest 的
        写入同线程（AgentDB 单连接非跨线程共享），故不额外取 agentdb 的
        _DB_LOCK；W9 若提供 talker_for_name() 会自动走上面那条分支。
        """
        agentdb = self._agentdb
        if agentdb is None or not session:
            return None
        try:
            if agentdb.session_kind(session):
                return session        # 本身即 talker（sessions.talker 命中）
        except Exception:  # noqa: BLE001
            log.exception("session_kind 查询失败: %s", session)
        for attr in ("talker_for_session", "talker_for_name", "resolve_talker"):
            fn = getattr(agentdb, attr, None)
            if callable(fn):
                try:
                    talker = fn(session)
                except Exception:  # noqa: BLE001
                    log.exception("%s(%s) 失败", attr, session)
                    continue
                if talker:
                    return talker
        try:
            row = agentdb.conn.execute(
                "SELECT talker FROM sessions WHERE name=?"
                " ORDER BY talker LIMIT 1", (session,)).fetchone()
        except Exception:  # noqa: BLE001
            return None
        if row is None:
            return None
        try:
            return row["talker"]
        except Exception:  # noqa: BLE001
            return row[0]

    def _session_version(self, session) -> int:
        """会话当前 seq 水位（LogUpdated.version；拿不到 → 0）。"""
        agentdb = self._agentdb
        if agentdb is None:
            return 0
        talker = self._talker_for_session(session)
        if not talker:
            return 0
        try:
            return int(agentdb.get_seq_cursor(talker) or 0)
        except Exception:  # noqa: BLE001
            log.exception("get_seq_cursor 失败: %s", talker)
            return 0

    @staticmethod
    def _action_texts(payload) -> list:
        """action payload 里的 <text> 正文（去空白）。"""
        import re as _re
        return [t.strip() for t in
                _re.findall(r"<text[^>]*>(.*?)</text>", payload or "",
                            _re.S) if t.strip()]

    def _already_sent(self, entry) -> bool:
        """重启恢复的 action 是否**其实已经发过了**（防重复发）。

        2026-09-09 事故复盘：SIGTERM 会把"在途条目"重排回队列（行动不许丢，
        见 main._install_sigterm_guard），但那一刻发送往往已经完成——重启后
        照发就会在群里出现同一条消息两遍（实测 5 条重复，全部发生在重启窗口：
        如 `可及靶……这个黑话新得我都没听过喵` 15:05:19 与 15:09:34 各一次）。

        判据：仅对**启动快照里既存**的 action 生效（避免误伤"真的想重复说同一
        句话"的新行动），且正文必须**全部**在最近 `_DEDUP_WINDOW_S` 内由我
        （is_mine=1）发过。
        """
        key = (entry.session, (getattr(entry, "payload", "") or "").strip())
        if key not in self._restored_actions:
            return False
        texts = self._action_texts(getattr(entry, "payload", ""))
        if not texts:
            self._restored_actions.discard(key)
            return False
        agentdb = self._agentdb
        conn = getattr(agentdb, "conn", None) if agentdb is not None else None
        if conn is None:
            return False
        talker = self._talker_for_session(entry.session) or entry.session
        since_ms = int((self._clock() - _DEDUP_WINDOW_S) * 1000)
        try:
            rows = conn.execute(
                "SELECT text FROM messages WHERE talker=? AND is_mine=1"
                " AND ts>=? ORDER BY seq DESC LIMIT 40",
                (talker, since_ms)).fetchall()
        except Exception:  # noqa: BLE001 — 查库失败就按"没发过"处理（宁多发不丢）
            log.exception("重复发送判据查询失败: %s", entry.session)
            return False
        sent = {(r[0] or "").strip() for r in rows}
        if texts and all(t in sent for t in texts):
            self._restored_actions.discard(key)
            return True
        return False

    def _dispatch(self, entry):
        """分发一个队列条目到旅程管理器。"""
        try:
            self._journey.process_entry(entry)
        except Exception:
            log.exception("[%s] journey failed", entry.session)
