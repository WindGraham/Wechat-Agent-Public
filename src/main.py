# -*- coding: utf-8 -*-
"""main.py — 仓库根入口：装配三层并启动交互层主循环。

用法：
    python -m src.main              # 正常启动（设备不可用则进入"等待设备"状态）
    python -m src.main --once       # 只跑一轮主循环（冒烟用）
    python -m src.main --dry-run    # 只装配不启动：打印装配清单后退出（不触设备）

装配顺序（见 docs/WORKSPACE.md / docs/INTERACTION_LAYER.md）：
    1. workspace 目录结构（chatlogs/media/tasks/runtime/locks）
    2. runtime.json 加载（src/shared/runtime.py，mtime 热重读）
    3. 消息日志（msglog，SQLite：workspace/chatlogs/chatlog.db）
    4. 统一时间序队列（interaction/loop/unified_queue.py）
    5. Android 端口（device/action/perception，adb 初始化包 try/except）
    6. 交互层组件：reader / sender / journey / scanner / watcher / loop
    7. 决策层（TODO：proxy/prompt/policy/provider 尚未实现，见下方接线点）

严格约定：本文件只做装配与依赖注入，不含业务逻辑。
"""

import argparse
import logging
import os
import sys
import threading
import time

# CV 线程上限必须在任何 numpy/cv2 import 之前设置（BLAS 环境变量
# 只在 numpy 首次 import 时读取一次）——保持在所有包内 import 之上。
from .shared.cpu_limit import apply as _apply_cpu_limit
_apply_cpu_limit()

from .shared.runtime import RuntimeConfig
from .interaction.msglog import message_log
from .interaction.loop.unified_queue import UnifiedQueue

log = logging.getLogger("main")

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 设备初始化重试间隔（秒）：adb 连不上时入口进入"等待设备"状态而不是崩溃
DEVICE_RETRY_INTERVAL = 10.0


# ------------------------------------------------------------------ workspace
def ensure_workspace(root):
    """按 WORKSPACE.md §二 创建运行时目录结构。返回各目录路径 dict。"""
    dirs = {
        "chatlogs": os.path.join(root, "chatlogs"),
        "media": os.path.join(root, "media"),
        "tasks": os.path.join(root, "tasks"),
        "runtime": os.path.join(root, "runtime"),
        "locks": os.path.join(root, "runtime", "locks"),
    }
    for path in dirs.values():
        os.makedirs(path, exist_ok=True)
    return dirs


# ------------------------------------------------------------------ 设备装配
def init_device_with_retry(retry_interval=DEVICE_RETRY_INTERVAL,
                           max_retries=None):
    """初始化 Android 端口（WeChatTools → DeviceCtl → adb 检查）。

    设备不可用（adb 连不上）时不崩溃：进入"等待设备"状态，周期性重试，
    直到设备上线或用户 Ctrl+C。max_retries 供测试/冒烟限制重试次数。
    """
    # 延迟 import：--dry-run 路径不加载端口模块（避免 jieba/cv2 等重依赖）
    from .interaction.ports.android.action.wechat_tools import WeChatTools

    attempt = 0
    while True:
        attempt += 1
        try:
            tools = WeChatTools()
            log.info("设备就绪（第 %d 次尝试）", attempt)
            return tools
        except Exception as e:
            if max_retries is not None and attempt >= max_retries:
                raise
            log.warning("设备不可用：%s；%.0fs 后重试（等待设备中，Ctrl+C 退出）",
                        e, retry_interval)
            print(f"[main] 等待设备：{e}（{retry_interval:.0f}s 后第 "
                  f"{attempt + 1} 次尝试，Ctrl+C 退出）", flush=True)
            try:
                time.sleep(retry_interval)
            except KeyboardInterrupt:
                print("[main] 等待设备被用户中断", flush=True)
                sys.exit(2)


# ------------------------------------------------------------------ 装配
def assemble(workspace_root, config_path, with_device=True,
             with_decision=True):
    """装配全部组件。with_device=False 时跳过端口/设备（dry-run 用）；
    with_decision=False 时跳过决策层 Proxy（采集模式：只读入库不回话）。

    返回 (components: dict, manifest: list[str])；manifest 为装配清单行。
    """
    manifest = []
    comp = {}

    # 1. workspace 目录结构
    dirs = ensure_workspace(workspace_root)
    comp["workspace"] = dirs
    manifest.append(f"workspace: {workspace_root} "
                    f"({'/'.join(sorted(dirs))} 已就绪)")

    # 2. runtime.json（mtime 热重读 + 默认值兜底）
    runtime = RuntimeConfig(config_path)
    comp["runtime"] = runtime
    manifest.append(f"runtime: {config_path} "
                    f"(paused={runtime.get('paused')}, "
                    f"silent_mode={runtime.get('silent_mode')})")

    # 3. 消息日志（SQLite 主库）
    db_path = os.path.join(dirs["chatlogs"], "chatlog.db")
    conn = message_log.connect(db_path)
    comp["msglog_conn"] = conn
    comp["msglog_path"] = db_path
    manifest.append(f"msglog: {db_path}")

    # 4. 统一时间序队列（快照落盘：workspace/runtime/queue.json，网关只读展示）
    queue = UnifiedQueue(
        max_attempts=runtime.get("action_max_attempts", 2),
        snapshot_path=os.path.join(dirs["runtime"], "queue.json"),
        known_sessions_fn=lambda: [
            r[0] for r in conn.execute("SELECT name FROM sessions")])
    # 重启恢复：超龄行动丢弃（用户政策"只回启动后收到的新消息"，同时避免
    # 重启后重发积压回复——2026-09-09 重复消息事故的一半来源）
    restored = queue.restore(
        max_age_s=float(runtime.get("queue_restore_max_age_s", 1800)))
    if restored:
        manifest.append(f"queue: 从快照恢复 {restored} 个条目")
    comp["queue"] = queue
    manifest.append(f"queue: UnifiedQueue "
                    f"(max_attempts={runtime.get('action_max_attempts', 2)})")

    # 5-6. 端口 + 交互层（依赖设备）
    if with_device:
        tools = init_device_with_retry()
        _assemble_interaction(comp, manifest, tools, dirs, runtime, queue,
                              conn, collect=not with_decision)
    else:
        manifest.append("device: [dry-run 跳过] Android 端口 "
                        "(WeChatTools/DeviceCtl/FrameBus/Reader) 不初始化")
        manifest.append("interaction: [dry-run 跳过] SessionReader/"
                        "BundleSender/JourneyManager/DbChainLoop 不装配")

    # 7. 决策层装配（Proxy：LLM 唯一对话对象，三层唯一交汇点）
    if not with_decision:
        manifest.append("decision: [collect 模式] Proxy 不装配（只采集不回话）")
    elif not with_device or "session_reader" not in comp:
        manifest.append("decision: [dry-run 跳过] Proxy 不装配")
    else:
        try:
            from .decision import create_provider, Proxy
            from .shared.types import ActionResult

            def submit_bundle(session, xml):
                """Proxy 动作出口：XML bundle 投统一时间序队列。
                入队成功即 ActionResult.ok（执行结果由旅程异步完成）。
                黑名单会话（系统/feed）直接拒收且不重试。"""
                entry = queue.push_action(session, xml)
                if entry is None:
                    return ActionResult(
                        ok=False, error="会话被黑名单拦截",
                        retryable=False)
                return ActionResult(ok=True)

            provider = create_provider(
                prefer=runtime.get("decision_provider", "kimi"),
                model=runtime.get("decision_model") or None)
            # token 上下限（网关可热调；0 = 用 provider 默认）
            provider.set_token_limits(
                runtime.get("decision_token_floor", 0),
                runtime.get("decision_token_ceiling", 0))
            # 决策层上下文源：ocrcv 用 chatlog SessionReader（逐字节不变）；
            # dbchain 用 AgentDBReader（契约探测通过才换，见 _select_decision_reader）。
            decision_reader = _select_decision_reader(comp, manifest)
            comp["decision_reader"] = decision_reader
            # 记忆落盘键统一 wxid（P3）：reader 有 resolve_wxid 才注入，
            # ocrcv 的 SessionReader 没有 → None → 记忆文件名维持旧行为。
            id_resolver = _make_memory_id_resolver(decision_reader)
            proxy = Proxy(
                provider=provider,
                reader=decision_reader,
                submit_bundle=submit_bundle,
                runtime=runtime,
                memory_id_resolver=id_resolver,
                image_view_fn=_make_image_view_fn(comp),
                harvest_media_fn=_make_harvest_media_fn(comp),
                system_extra_fn=_make_system_extra_fn(comp),
            )
            # 记忆提取用便宜模型（独立于主决策 provider，后台异步跑不占主模型配额）
            extract_prefer = runtime.get("extract_provider", "deepseek")
            extract_model = runtime.get("extract_model") or None
            try:
                extract_provider = create_provider(
                    prefer=extract_prefer, model=extract_model)
                proxy.set_extract_provider(extract_provider)
                manifest.append(
                    f"decision: 提取 provider={extract_provider.model}")
            except Exception as e:
                log.warning("提取 provider 创建失败，回退到主决策 provider: %s", e)
                manifest.append(
                    f"decision: 提取 provider 不可用，回退主模型")
            proxy_thread = threading.Thread(
                target=proxy.run_forever, daemon=True, name="decision-proxy")
            proxy_thread.start()
            comp["proxy"] = proxy
            comp["proxy_thread"] = proxy_thread
            # 交互层 LogUpdated 上行接到 Proxy
            comp["journey"].set_on_log_updated(proxy.notify_log_updated)
            # dbchain 模式：DbChainLoop 的 LogUpdated 桥接同一回调
            # （ingest.on_log_updated → LogUpdated → proxy.notify_log_updated）
            if hasattr(comp["loop"], "set_on_log_updated"):
                comp["loop"].set_on_log_updated(proxy.notify_log_updated)
            # 启动播种水位：只回启动后收到的新消息（用户 2026-09-09 要求）。
            # 接线点：loop 首轮摄取（不派发）完成后回调 proxy.seed_watermarks。
            if runtime.get("reply_skip_backlog_on_start", False):
                setter = getattr(comp["loop"], "set_on_primed", None)
                if callable(setter):
                    try:
                        setter(proxy.seed_watermarks)
                        manifest.append(
                            "decision: 启动播种水位已接线"
                            "（停机期间积压只入库、不回复）")
                    except Exception as e:  # noqa: BLE001
                        manifest.append(f"decision: [warn] 播种接线失败（{e}）")
                else:
                    manifest.append(
                        "decision: [warn] loop 无 set_on_primed，"
                        "无法跳过历史积压（ocrcv 链路请用 reply_max_age_h 兜底）")
            manifest.append(
                f"decision: Proxy 已接线 (provider={provider.model})")
        except Exception as e:
            log.exception("决策层装配失败")
            manifest.append(f"decision: 装配失败（{type(e).__name__}: {e}）")
    return comp, manifest


def _agentdb_sample_keys(comp, limit=3):
    """契约探测用的抽样会话键（talker + 显示名各一份，覆盖两种 reader 口径）。"""
    agentdb = comp.get("agentdb") or (comp.get("dbchain") or {}).get("agentdb")
    keys = []
    if agentdb is None:
        return keys
    try:
        rows = agentdb.conn.execute(
            "SELECT talker, name FROM sessions"
            " ORDER BY msg_cursor DESC LIMIT ?", (int(limit),)).fetchall()
    except Exception:  # noqa: BLE001 — 探测用样本拿不到不算错
        return keys
    for r in rows:
        try:
            pair = (r["talker"], r["name"])
        except Exception:  # noqa: BLE001
            pair = (r[0], r[1])
        for key in pair:
            if key and key not in keys:
                keys.append(key)
    return keys


def _agentdb_conn(comp):
    """AgentDB 的 sqlite 连接（探测用；拿不到返回 None）。"""
    agentdb = comp.get("agentdb") or (comp.get("dbchain") or {}).get("agentdb")
    return getattr(agentdb, "conn", None)


def _synthetic_probe_row(reader, schema_conn):
    """无数据也能验证行契约：用 messages 表结构 + reader 自己的行工厂造一行。

    为什么需要：首次启动 / 沙箱装配时 agent.db 还没有任何会话，抽样不到真实
    行；但 dbchain 模式下 chatlog.db 不写，回退 chatlog reader 等于让决策层
    看不见消息。这里按 `PRAGMA table_info(messages)` 建内存表、插一行 NULL，
    把 `sqlite3.Row` 交给 reader 的行工厂（`_row_to_message`）——返回带属性的
    行对象即契约成立，返回 dict 即不成立。拿不到行工厂/表结构 → None（不可
    验证，由 provisional 分支处理）。
    """
    factory = getattr(reader, "_row_to_message", None)
    if not callable(factory) or schema_conn is None:
        return None
    try:
        cols = [r[1] for r in schema_conn.execute(
            "PRAGMA table_info(messages)")]
    except Exception:  # noqa: BLE001 — 表结构读不到就放弃合成
        return None
    if not cols:
        return None
    import sqlite3
    tmp = None
    try:
        tmp = sqlite3.connect(":memory:")
        tmp.row_factory = sqlite3.Row
        ddl = ", ".join(f'"{c}"' for c in cols)
        tmp.execute(f"CREATE TABLE m({ddl})")
        tmp.execute(f"INSERT INTO m({ddl})"
                    f" VALUES({','.join(['NULL'] * len(cols))})")
        row = tmp.execute("SELECT * FROM m").fetchone()
        return factory(row)
    except Exception:  # noqa: BLE001 — 合成失败按"不可验证"处理
        log.debug("合成行契约探测失败", exc_info=True)
        return None
    finally:
        if tmp is not None:
            tmp.close()


def _probe_agentdb_reader(reader, sample_keys=(), schema_conn=None):
    """AgentDBReader 契约探测（W6 交接：防御式接线，不盲接）。

    决策层按**属性访问**消费 reader 行（decider: `m.seq` / `r.sender`），
    且 known_sessions() 必须是 [(name, is_group)]（prompt 的会话名单渲染）。
    W6 把 AgentDBReader 从"返回 dict"改成"返回对象"；契约不满足时**绝不
    盲接**——保持 chatlog SessionReader 并记 manifest 警告。

    行契约验证三级（按可得性）：
    1. 真实抽样行（known_sessions 的名字 + sample_keys 的 talker/显示名）；
    2. 无数据 → 合成行（`_synthetic_probe_row`，用真实表结构 + 行工厂）；
    3. 都拿不到 → `ok=True, reason="provisional…"`：装配期只保证**方法契约**，
       由 `_ContractGuardedReader` 在首行到达后复核（不符自动回退 chatlog）。

    返回 (ok: bool, reason: str)；reason == "ok" 为严格验证通过。
    """
    if reader is None:
        return False, "reader 为 None"
    for attr in ("get_context", "get_new_since", "known_sessions"):
        if not callable(getattr(reader, attr, None)):
            return False, f"缺 {attr}()"
    try:
        known = reader.known_sessions()
    except Exception as e:  # noqa: BLE001
        return False, f"known_sessions() 抛 {type(e).__name__}: {e}"
    if not isinstance(known, list):
        return False, f"known_sessions() 返回 {type(known).__name__}（期望 list）"
    keys = []
    if known:
        if not all(isinstance(x, (tuple, list)) and len(x) == 2
                   for x in known):
            return False, "known_sessions() 未返回 [(name, is_group)]"
        for x in known:
            if x[0] and x[0] not in keys:
                keys.append(x[0])
    for key in sample_keys or ():
        if key and key not in keys:
            keys.append(key)
    # 1) 真实抽样行
    for key in keys[:8]:
        try:
            rows = reader.get_context(key, 1)
        except Exception as e:  # noqa: BLE001
            return False, f"get_context({key!r}) 抛 {type(e).__name__}: {e}"
        if not rows:
            continue
        row = rows[0]
        if isinstance(row, dict):
            return False, "get_context 返回 dict（决策层按属性访问行）"
        if not hasattr(row, "seq"):
            return False, f"get_context 行缺 .seq（{type(row).__name__}）"
        return True, "ok"
    # 2) 无数据 → 合成行
    probe_row = _synthetic_probe_row(reader, schema_conn)
    if probe_row is not None:
        if isinstance(probe_row, dict):
            return False, "行工厂返回 dict（决策层按属性访问行）"
        if not hasattr(probe_row, "seq"):
            return False, f"行工厂返回缺 .seq（{type(probe_row).__name__}）"
        return True, "ok（无数据：合成行验证）"
    # 3) 不可验证：方法契约成立，行契约交给 _ContractGuardedReader 复核
    return True, ("provisional：无样本行且无法合成"
                  "（首行到达后自动复核，不符自动回退 chatlog）")


class _ContractGuardedReader:
    """首行契约守卫：primary 行不是属性对象 → 永久回退 fallback。

    只用于"装配期无法验证行契约"的 provisional 情形（agent.db 为空且 reader
    无行工厂）。第一次真正取行时复核：返回 dict / 缺 .seq → log.error 并永久
    切回 chatlog reader，避免决策层 AttributeError 风暴或静默看不见消息。
    """

    def __init__(self, primary, fallback, label="AgentDBReader"):
        self._primary = primary
        self._fallback = fallback
        self._label = label
        self._active = primary

    @property
    def active(self):
        """当前生效的底层 reader（测试/排障用）。"""
        return self._active

    def _call(self, method, *args):
        """按当前生效 reader 取行；provisional 首行复核不符 → 永久回退后重取。"""
        rows = getattr(self._active, method)(*args)
        if self._active is not self._primary:
            return rows
        for row in rows or ():
            if isinstance(row, dict) or not hasattr(row, "seq"):
                log.error("%s 行契约不符（%s）：永久回退 chatlog reader",
                          self._label, type(row).__name__)
                self._active = self._fallback
                return getattr(self._fallback, method)(*args)
            break
        return rows

    def get_context(self, session, n=200):
        return self._call("get_context", session, n)

    def get_new_since(self, session, last_seq):
        return self._call("get_new_since", session, last_seq)

    def known_sessions(self):
        fn = getattr(self._active, "known_sessions", None)
        if not callable(fn):
            return []
        try:
            return fn()
        except Exception:  # noqa: BLE001 — 名单降级空列表（与 decider 一致）
            log.exception("known_sessions 查询失败（降级空名单）")
            return []

    def __getattr__(self, name):
        # 其余接口（last_is_group/get_display_name/update_content/last_new_count…）
        # 透传给当前生效的 reader
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._active, name)



def _make_memory_id_resolver(reader):
    """记忆落盘键解析器：显示名 → wxid（P3）。

    reader 提供 `resolve_wxid` 才注入（dbchain 的 AgentDBReader 有，
    ocrcv 的 SessionReader 没有 → 返回 None，记忆文件名维持旧行为）。
    解析失败/撞名时返回空串（store 回退按显示名落盘，绝不硬猜人）。
    """
    fn = getattr(reader, "resolve_wxid", None)
    if not callable(fn):
        return None

    def _resolve(name):
        try:
            return fn(name) or ""
        except Exception:  # noqa: BLE001
            log.exception("resolve_wxid 失败: %r", name)
            return ""

    return _resolve


def _select_decision_reader(comp, manifest):
    """决策层上下文源选择：dbchain → AgentDBReader（探测通过才换）。

    - ocrcv 模式**逐字节等价**：comp 无 "dbchain" 键时直接返回
      comp["session_reader"]，不追加任何 manifest 行——与改造前
      `reader=comp["session_reader"]` 完全一致；
    - dbchain 模式：契约探测（known_sessions + 抽样行 .seq）通过才接
      comp["agentdb_reader"]，否则回退 chatlog SessionReader + manifest 警告；
    - comp["session_reader"] 始终保留（BundleSender/Journey 仍用它）。
    """
    chatlog_reader = comp.get("session_reader")
    if comp.get("dbchain") is None:
        return chatlog_reader
    agentdb_reader = comp.get("agentdb_reader")
    ok, reason = _probe_agentdb_reader(agentdb_reader,
                                       _agentdb_sample_keys(comp),
                                       _agentdb_conn(comp))
    if ok and reason.startswith("ok"):
        label = "契约探测通过" if reason == "ok" else reason
        log.info("决策层 reader 换用 AgentDBReader（dbchain 模式，%s）", label)
        manifest.append("decision: reader=AgentDBReader"
                        f"（dbchain 上下文源，{label}）")
        return agentdb_reader
    if ok:
        # provisional：装配期无法验证行契约（agent.db 为空且无行工厂）——
        # dbchain 模式回退 chatlog reader 等于看不见消息，故按方法契约接线 +
        # 首行守卫复核（不符自动回退）。
        log.warning("AgentDBReader 行契约暂无法验证（%s）：按方法契约接线，"
                    "首行到达后自动复核", reason)
        manifest.append(f"decision: reader=AgentDBReader（dbchain 上下文源，"
                        f"{reason}）")
        return _ContractGuardedReader(agentdb_reader, chatlog_reader)
    log.warning("AgentDBReader 契约探测未通过（%s）：回退 chatlog SessionReader",
                reason)
    manifest.append(f"decision: [warn] AgentDBReader 契约探测未通过"
                    f"（{reason}）→ 回退 chatlog SessionReader")
    return chatlog_reader


def _assemble_interaction(comp, manifest, tools, dirs, runtime, queue, conn,
                          collect=False):
    """端口就绪后的交互层装配（全部依赖注入，不碰全局状态）。

    collect=True：只读采集模式——不执行/丢弃 action，禁用好友自动通过。"""
    from .interaction.ports.android.action.navigator import Navigator
    from .interaction.ports.android.action.sender import Sender
    from .interaction.ports.android.perception.frame_bus import FrameBus
    from .interaction.ports.android.perception.reader import Reader
    from .interaction.reader.session_reader import SessionReader
    from .interaction.sender.bundle_sender import BundleSender
    from .interaction.loop.journey import JourneyManager

    # 感知引擎只有一种：dbchain（DB 镜像增量）。
    # ocrcv 屏幕采集引擎已于 2026-11-04 整体退役（Scanner / NotifyWatcher /
    # 通知桥 / InteractionLoop / 滚动采集链全删）。interaction_mode 这个开关
    # 不再决定装配什么——它曾造成"配置切了但行为没切干净"的缝隙：dbchain 下
    # 每次旅程仍会滚 30 次屏（journey.py 两处漏了门控，2026-11-04 15:02 实跑）。
    manifest.append(
        "mode: dbchain 单一引擎（interaction_mode=%r 仅作记录，不影响装配）"
        % (runtime.get("interaction_mode"),))

    comp["tools"] = tools
    manifest.append("device: WeChatTools (DeviceCtl/adb 已连通)")

    frame_bus = FrameBus(tools)
    port_reader = Reader(tools, frame_bus, conn=conn)
    navigator = Navigator(tools)
    port_sender = Sender(tools)
    manifest.append("ports: FrameBus / Reader / Navigator / Sender")

    owner_nick = runtime.get("owner_nick", "")
    session_reader = SessionReader(port_reader, conn,
                                   media_dir=dirs["media"],
                                   owner_nick=owner_nick)
    bundle_sender = BundleSender(port_sender, navigator, tools,
                                 session_reader=session_reader)
    comp["session_reader"] = session_reader
    comp["bundle_sender"] = bundle_sender
    manifest.append("interaction: SessionReader / BundleSender")

    # 发现层：ocrcv 的 Scanner / NotifyWatcher / 通知桥已随引擎退役。
    # dbchain 下消息来源是 WxMirror 增量镜像（mirror.db → agent.db），
    # 不扫屏、不读系统通知。
    manifest.append("discovery: WxMirror 增量镜像（屏幕扫描/通知监听已退役）")

    # TODO(decision): LogUpdated 上行通知暂落日志；Proxy 落地后换成
    #   proxy.on_log_updated（决策层唯一上行入口，CONTRACTS.md §一）
    def on_log_updated(updated):
        log.info("LogUpdated: session=%s version=%d mention_hint=%s "
                 "(decision layer not wired)", updated.session,
                 updated.version, updated.mention_hint)

    comp["on_log_updated"] = on_log_updated

    journey = JourneyManager(queue, session_reader, bundle_sender,
                             navigator, on_log_updated=on_log_updated,
                             collect=collect)
    comp["journey"] = journey

    # dbchain 装配（DESIGN_DB_CHAIN.md §7.3 + AGENTDB_DESIGN.md §层职责）：
    # WxMirror + IdentityBook + AgentDB + DbchainIngest + DbChainLoop 取代
    # InteractionLoop；adb 路径/serial 从 device_ctl 模块常量取。
    from .interaction.dbchain.mirror import WxMirror
    from .interaction.dbchain.identity import IdentityBook
    from .interaction.dbchain.agentdb import AgentDB
    from .interaction.dbchain.ingest import DbchainIngest
    from .interaction.dbchain.chain import DbChainLoop
    from .interaction.dbchain.reader import AgentDBReader
    from .interaction.ports.android.device import device_ctl

    workspace_root = os.path.dirname(dirs["chatlogs"])
    wxdb_dir = os.path.join(workspace_root, "wxdb")
    os.makedirs(wxdb_dir, exist_ok=True)
    mirror = WxMirror(
        adb_path=device_ctl.ADB_PATH,
        serial=device_ctl.SERIAL,
        key=runtime.get("dbchain_wx_key", "YOUR_WECHAT_DB_KEY"),
        acct_dir=runtime.get(
            "dbchain_account_dir",
            "YOUR_ACCOUNT_MD5_DIR"),
        work_dir=wxdb_dir,
        user_id=runtime.get("dbchain_user_id", 10),
        poll_interval=tuple(
            runtime.get("dbchain_poll_interval", (1.0, 2.0))),
    )
    identity = IdentityBook()
    # 注意：identity.load(mirror.db) 不在此调用——首次运行镜像尚不存在，
    # 由 DbChainLoop.run() initial_sync 成功后经 ingest.identity 重载，
    # 随即灌入 AgentDB 档案表（chain._reload_identity → sync_identity）。

    # AgentDB：agent 的唯一事实源（workspace/agentdb/agent.db）
    agentdb_dir = os.path.join(workspace_root, "agentdb")
    os.makedirs(agentdb_dir, exist_ok=True)
    agentdb_path = os.path.join(agentdb_dir, "agent.db")
    agentdb = AgentDB(agentdb_path)

    # 摄入器：只写 AgentDB（chatlog_conn=None 默认关闭双写）。
    # ignore_official 重新接线（DESIGN_DB_CHAIN §7.2 + AGENTDB_DESIGN §1）：
    # official/system 会话**照常入库**（数据层全量纳入，一条不丢），
    # 该键只决定是否**触发决策**（不发 LogUpdated → 不回话）。
    ignore_official = bool(runtime.get("dbchain_ignore_official", True))
    ingest = DbchainIngest(
        mirror=mirror, identity=identity, agentdb=agentdb,
        owner_nick=runtime.get("owner_nick", ""),
        on_log_updated=None,
        ignore_official=ignore_official,
    )
    # collect=collect（= main 的 args.collect）：dbchain 下也只采集不回话，
    # 队列里的 action/friend 一律丢弃（R4 P1：旧实现照常真发消息）。
    loop = DbChainLoop(mirror, ingest, queue, journey, tools,
                       collect=collect,
                       config=runtime, agentdb=agentdb)
    comp["loop"] = loop

    # 决策层上下文源：AgentDBReader（接口对齐 SessionReader）。
    # 装配位预留：proxy 侧改用它的切换由决策接线段负责，
    # 本分支只保证实例就绪（comp["agentdb_reader"]）。
    agentdb_reader = AgentDBReader(lambda: agentdb_path)
    comp["agentdb"] = agentdb
    comp["agentdb_reader"] = agentdb_reader
    comp["dbchain"] = {"mirror": mirror, "ingest": ingest,
                       "agentdb": agentdb,
                       "agentdb_reader": agentdb_reader}
    manifest.append(f"agentdb: {agentdb_path} (唯一事实源；只写 AgentDB)")
    # mirror 双水位契约接线自证（W5【C】/W8 新 API）：无 commit_watermark 的
    # 旧版镜像只能 close() 全量 flush（落库失败批次会被当已投递）。
    manifest.append(
        "mirror: 双水位契约已接线（poll 只推内存读游标；ingest 落库后按批 "
        "commit_watermark 精确提交，失败 talker 之前的行照常提交、之后保留"
        "重投；chain 在投递未确认时 close(commit_pending=False)）"
        if callable(getattr(mirror, "commit_watermark", None)) else
        "mirror: [warn] 无 commit_watermark（旧版）→ 无批提交，退化为 "
        "close() 全量 flush（落库失败批次会被当已投递，丢批风险）")
    manifest.append(
        "dbchain: 官方/系统会话全量入库；"
        + ("不触发决策" if ignore_official else "照常触发决策")
        + f"（dbchain_ignore_official={ignore_official}）")
    manifest.append("loop: JourneyManager + DbChainLoop "
                    "(dbchain 感知：WxMirror + AgentDB 增量)")
    # locator/fetcher 接线位（P3/P4 提供 AgentDB 版；不可用只记警告）
    _wire_dbchain_actions(comp, manifest, tools, runtime, dirs,
                          agentdb, identity, conn, bundle_sender)


def _try_import_module(dotted):
    """按包内相对路径 import 模块 → (module, None) / (None, 异常)。"""
    import importlib
    try:
        return importlib.import_module(dotted, __package__ or "src"), None
    except Exception as e:  # noqa: BLE001 — 可选件缺失/半成品不炸装配
        return None, e


def _construct_first(candidates):
    """依次尝试候选构造 (label, factory) → (实例, label, 最后一个异常)。"""
    last_err = None
    for label, factory in candidates:
        try:
            return factory(), label, None
        except Exception as e:  # noqa: BLE001 — 签名不匹配继续试下一个
            last_err = e
    return None, "", last_err


def _err_text(err):
    if err is None:
        return "未知原因"
    return f"{type(err).__name__}: {err}"


def _make_harvest_media_fn(comp):
    """`harvest_media` 工具出口：决策层 → 交互层 HistoryHarvester。"""
    def _fn(attrs, current_session=""):
        dev = comp.get("device")
        if dev is None:
            tools = comp.get("tools")
            dev = getattr(tools, "dev", None)
        if dev is None:
            return "更新多媒体失败：未连接设备"
        from .interaction.history_harvester import make_harvest_media_fn
        # 获取当前运行期配置与账号目录
        account_dir = comp.get("dbchain_account_dir", "YOUR_ACCOUNT_MD5_DIR")
        fn = make_harvest_media_fn(dev=dev, user_id=getattr(dev, "user_id", 10), account_dir=account_dir)
        return fn(attrs or {}, current_session or "")
    return _fn


def _make_image_view_fn(comp):
    """`view_image` 工具出口：决策层 → 交互层 ImageViewService。

    闭包读 `comp["image_view"]`——dbchain 接线发生在 Proxy 构造**之后**，
    所以这里不缓存实例，每次调用现取（未接线时给固定文案，legacy 不变）。
    """
    def _fn(attrs, current_session=""):
        svc = comp.get("image_view")
        if svc is None:
            return "取原图能力未启用（交互层未接线 view_image）"
        try:
            return svc.view(attrs or {}, current_session or "")
        except Exception as e:  # noqa: BLE001 — 工具失败变文案，不炸决策线程
            log.exception("view_image 工具异常 attrs=%s", attrs)
            return f"取原图失败：{type(e).__name__}: {e}"
    return _fn


def _make_system_extra_fn(comp):
    """按**运行期能力**给 system prompt 追加块（view_image / 重复回复禁令）。

    为什么不能直接写进 `config/prompts/order.txt`：那是静态装配清单，
    ocrcv 旧链路的 system prompt 会跟着变——`scripts/compat_check_ocrcv_prompt.py`
    的逐字节对拍立刻失败（2026-09-09 实测 11/11 不一致）。改成"交互层真的
    接上了 image_view 才追加"，旧链路 prompt 逐字节不变。
    """
    def _fn():
        # 附加块清单集中在 decision.prompt.rules_manifest（唯一权威来源）：
        #   - 能力块：交互层真的接上了才加；
        #   - dbchain 规则块：会话隔离 / 不许重复回答 / 引用意向，
        #     ocrcv 旧链路不追加 → prompt 逐字节不变。
        from .decision.prompt.rules_manifest import (capability_blocks,
                                                     dbchain_rules)
        blocks = list(capability_blocks(
            image_view=comp.get("image_view") is not None,
            harvest_media=comp.get("device") is not None or comp.get("tools") is not None))
        if comp.get("dbchain"):
            blocks.extend(dbchain_rules())
        return tuple(blocks)
    return _fn


def _wire_dbchain_actions(comp, manifest, tools, runtime, dirs, agentdb,
                          identity, conn, bundle_sender):
    """dbchain 动作接线位：引用定位 locator + 图片 fetcher（尽力接线，不炸）。

    - locator：优先 AgentDB 版（P3 `locate.AgentDBLocator`）；缺失时**仅当
      chatlog 双写开着**才回退旧 `locate.DbLocator`（它读 chatlog.wxid_map）；
    - fetcher：优先 AgentDB 版（P4 `fetch.AgentDBImageFetcher`）；缺失时回退
      `fetch.ImageFetcher`（镜像侧解析 + 设备只读拉取，不回写 AgentDB）；
    - 模块/类/构造签名任一不可用 → 只记 manifest 警告，绝不抛；
    - locator 接上后调 bundle_sender.set_locator(locator)（None = 旧 OCR 逻辑）。
    """
    mirror = comp["dbchain"].get("mirror")
    ingest = comp["dbchain"].get("ingest")
    acct_dir = runtime.get(
        "dbchain_account_dir", "YOUR_ACCOUNT_MD5_DIR")
    mirror_path_provider = lambda: getattr(mirror, "mirror_path", "")

    # ------------------------------------------------ 重复发送守卫（AgentDB 判重）
    # 2026-09-09：重启时 SIGTERM 重排"在途条目"，正文其实已发出 → 重发。
    # 判据 = AgentDB 里 is_mine=1 且正文一致的近期行（发送事实的唯一事实源）。
    try:
        window_s = float(runtime.get("dedup_sent_window_s", 1800))
        talker_fn = getattr(agentdb, "talker_for_name", None)
        sent_fn = getattr(agentdb, "sent_text_recently", None)
        if callable(talker_fn) and callable(sent_fn):
            def _sent_recently(session, text, _tfn=talker_fn, _sfn=sent_fn,
                               _w=window_s):
                talker = _tfn(session) or session
                return _sfn(talker, text, int((time.time() - _w) * 1000))
            bundle_sender.set_sent_guard(_sent_recently, window_s=window_s)
            manifest.append(
                f"dbchain: 重复发送守卫已接线（AgentDB is_mine 正文判重，"
                f"窗口 {int(window_s)}s）")
        else:
            manifest.append("dbchain: [warn] 重复发送守卫未接线"
                            "（agentdb 缺 talker_for_name/sent_text_recently）"
                            "——仅进程内判重")
    except Exception as e:  # noqa: BLE001
        manifest.append(f"dbchain: [warn] 重复发送守卫接线失败（{_err_text(e)}）")

    # ---------------------------------------------------------- 引用定位 locator
    loc_mod, loc_imp_err = _try_import_module(".interaction.dbchain.locate")
    if loc_mod is None:
        manifest.append(f"dbchain: [warn] locator 未接线（{_err_text(loc_imp_err)}）"
                        "——BundleSender 保持旧 OCR 定位")
    else:
        candidates = [
            ("AgentDBLocator(agentdb=…, identity=…)",
             lambda: loc_mod.AgentDBLocator(agentdb=agentdb,
                                            identity=identity)),
            ("AgentDBLocator(agentdb, identity)",
             lambda: loc_mod.AgentDBLocator(agentdb, identity)),
        ]
        if getattr(ingest, "chatlog_conn", None) is not None:
            # 旧 chatlog 版依赖 wxid_map，只有双写开着才有数据
            candidates.append((
                "DbLocator(conn, identity, mirror_path_provider)（旧版）",
                lambda: loc_mod.DbLocator(conn, identity,
                                          mirror_path_provider,
                                          account_dir=acct_dir)))
        locator, loc_label, loc_err = _construct_first(candidates)
        if locator is None:
            manifest.append(f"dbchain: [warn] locator 未接线（{_err_text(loc_err)}）"
                            "——BundleSender 保持旧 OCR 定位")
        else:
            try:
                bundle_sender.set_locator(locator)
                comp["dbchain"]["locator"] = locator
                manifest.append(f"dbchain: locator 已接线（{loc_label}）")
            except Exception as e:  # noqa: BLE001
                manifest.append(f"dbchain: [warn] set_locator 失败"
                                f"（{_err_text(e)}）")

    # ---------------------------------------------------------- 图片 fetcher
    fetch_mod, fetch_imp_err = _try_import_module(".interaction.dbchain.fetch")
    if fetch_mod is None:
        manifest.append(f"dbchain: [warn] fetcher 未接线（{_err_text(fetch_imp_err)}）")
        return
    adb = getattr(mirror, "device", None) or getattr(tools, "dev", None)
    media_root = dirs["media"]
    fetcher, fetch_label, fetch_err = _construct_first([
        ("AgentDBImageFetcher(adb, acct_dir, mirror_path_provider, media_root, agentdb)",
         lambda: fetch_mod.AgentDBImageFetcher(
             adb=adb, acct_dir=acct_dir,
             mirror_path_provider=mirror_path_provider,
             media_root=media_root, agentdb=agentdb)),
        ("AgentDBImageFetcher(adb, acct_dir, mirror_path_provider, media_root, agentdb) 位置参数",
         lambda: fetch_mod.AgentDBImageFetcher(
             adb, acct_dir, mirror_path_provider, media_root, agentdb)),
        ("ImageFetcher(adb, acct_dir, mirror_path_provider, media_root)（镜像版）",
         lambda: fetch_mod.ImageFetcher(
             adb, acct_dir, mirror_path_provider, media_root, None)),
    ])
    if fetcher is None:
        manifest.append(f"dbchain: [warn] fetcher 未接线（{_err_text(fetch_err)}）")
    else:
        comp["dbchain"]["fetcher"] = fetcher
        manifest.append(f"dbchain: fetcher 已接线（{fetch_label}）")
        manifest.append(
            "dbchain: fetcher 策略 = open-only + wxgf 解码（只点开图片等微信"
            "落原图→root cp→pull→md5 校验；wxgf 容器 decode_wxgf_file 解可读"
            "JPEG，raw 留存，失败降级 full_raw_wxgf）")
        # 后置注入 DbChainLoop（A3 的 setter；未落地只记警告，不抛）：
        # loop 拿到 fetcher + bundle_sender.image_tap_fn（locator 挂的 tap 提供者）
        loop = comp.get("loop")
        setter = getattr(loop, "set_image_fetcher", None)
        if callable(setter):
            try:
                setter(fetcher,
                       tap_provider=getattr(bundle_sender, "image_tap_fn",
                                            None))
                manifest.append(
                    "dbchain: 开图已接线（DbChainLoop.set_image_fetcher，"
                    "open-only + wxgf 解码）")
            except Exception as e:  # noqa: BLE001 — 注入失败不影响已落库 fetcher
                manifest.append(f"dbchain: [warn] 开图注入失败（{_err_text(e)}）")
        else:
            manifest.append(
                "dbchain: [warn] 开图未接线（DbChainLoop.set_image_fetcher "
                "未落地，按需开图功能关闭）")

    # ------------------------------------------------- 按需取原图（view_image）
    # 盲开已否决（一张图抢手机 10–30s，且 63% 原图长边 160–320 与缩略图
    # 无实质增益）→ 改为模型主动 <tool name="view_image" img_idx="N"/>，
    # 由 ImageViewService 进会话→点开→等下载→拉回。尽力接线，失败只记警告。
    view_mod, view_imp_err = _try_import_module(".interaction.dbchain.view")
    if view_mod is None:
        manifest.append(f"dbchain: [warn] view_image 未接线"
                        f"（{_err_text(view_imp_err)}）")
    elif fetcher is None:
        manifest.append("dbchain: [warn] view_image 未接线（fetcher 缺失）")
    else:
        try:
            reader = comp.get("decision_reader")
            talker_fn = getattr(reader, "resolve_talker", None)
            busy_fn = None
            if bundle_sender is not None:
                busy_fn = (lambda bs=bundle_sender:
                           bool(getattr(bs, "_mutex", False)))
            comp["image_view"] = view_mod.ImageViewService(
                agentdb=agentdb, fetcher=fetcher, tools=tools,
                tap_provider=getattr(bundle_sender, "image_tap_fn", None),
                talker_fn=talker_fn, busy_fn=busy_fn)
            manifest.append("dbchain: view_image 已接线（按需取原图，"
                            "盲开已关闭）")
        except Exception as e:  # noqa: BLE001 — 接线失败不影响其余链路
            manifest.append(f"dbchain: [warn] view_image 接线失败"
                            f"（{_err_text(e)}）")


# agent 侧 task_done 回调端口（独立网关模式用）：默认 127.0.0.1:13015
TASK_DONE_CALLBACK_PORT = 13015


def _install_sigterm_guard(comp):
    """SIGTERM 优雅退出兜底：在途行动重排回队列 + 快照最终落盘。

    网关 supervisor 的 stop() 先 SIGTERM 给 grace 期再 SIGKILL
    （src/gateway/supervisor.py）。旅程条目 pop 出队后不在快照里，
    进程一死行动就丢（2026-08-10 怨憎会/示例群C行动重启丢失、
    user_demo2 行动重发事故，见 docs/BUGREPORT_TIMING_RACE_20260810.md）。
    """
    import signal

    def _handler(signum, frame):
        try:
            journey = comp.get("journey")
            queue = comp.get("queue")
            entry = getattr(journey, "current_entry", None) if journey else None
            if entry is not None and queue is not None:
                # 重排前先剪掉"其实已经发出去"的正文（2026-09-09 重复消息
                # 事故：在途条目在 SIGTERM 时已发送完成，重启后又发一遍）。
                bs = comp.get("bundle_sender")
                payload = getattr(entry, "payload", "") or ""
                if bs is not None and payload and hasattr(bs, "prune_sent"):
                    try:
                        pruned = bs.prune_sent(entry.session, payload)
                    except Exception:  # noqa: BLE001 — 剪枝失败按原样重排
                        log.exception("SIGTERM: prune_sent 失败，按原样重排")
                        pruned = payload
                    if not pruned.strip():
                        log.info("SIGTERM: 在途条目 %s 正文均已发出，不重排",
                                 entry.session)
                        entry = None
                    else:
                        entry.payload = pruned
                if entry is not None:
                    log.info("SIGTERM: 在途条目重排 %s (kind=%s)",
                             entry.session, entry.kind)
                    queue.reinsert(entry)
            if queue is not None:
                queue.flush()
        except Exception:  # noqa: BLE001
            log.exception("SIGTERM 兜底处理失败")
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _handler)


def _start_task_done_callback(comp):
    """启动极薄的本地 HTTP 回调：网关 /api/task_done 转发到这里，
    注入 proxy.inject_task_done（进程外任务完成回执，2026-08-09 用户要求）。

    独立网关模式：网关进程拿不到本进程的 proxy 对象，故用本地端口桥接。
    失败只记日志，不影响主流程。"""
    proxy = comp.get("proxy")
    if proxy is None:
        return

    from flask import Flask, jsonify, request
    cb_app = Flask("agent-callback")

    @cb_app.route("/task_done", methods=["POST"])
    def _task_done():
        task_id = (request.get_json(silent=True) or {}).get("task_id", "")
        if not task_id:
            return jsonify({"ok": False, "error": "缺 task_id"}), 400
        return jsonify({"ok": bool(proxy.inject_task_done(task_id))})

    @cb_app.route("/aside", methods=["POST"])
    def _aside():
        body = request.get_json(silent=True) or {}
        session = (body.get("session") or "").strip()
        text = (body.get("text") or "").strip()
        if not session or not text:
            return jsonify({"ok": False, "error": "缺 session/text"}), 400
        ok = proxy.inject_aside(
            session, text, sender=body.get("sender") or None)
        return jsonify({"ok": bool(ok)})

    @cb_app.route("/status", methods=["GET"])
    def _status():
        """当前执行条目 + 队列快照（网关实况页"正在执行的时序"用）。

        原子操作联动：前端拿当前条目的 started_ts（queue.json 的 ts），
        按时间窗查 /api/ops 即可——ops 流不含会话上下文，只能按时间关联。
        """
        journey = comp.get("journey")
        queue = comp.get("queue")
        entry = getattr(journey, "current_entry", None) if journey else None
        cur = None
        if entry is not None:
            cur = {
                "session": entry.session,
                "kind": entry.kind,
                "mention": bool(getattr(entry, "mention", False)),
                "ts": getattr(entry, "ts", 0.0),
                "payload": getattr(entry, "payload", "") or "",
                "attempts": int(getattr(entry, "attempts", 0)),
                "sources": sorted(getattr(entry, "sources", set())),
            }
        q = []
        if queue is not None:
            try:
                q = queue.snapshot()
            except Exception:  # noqa: BLE001
                q = []
        return jsonify({"ok": True, "current": cur, "queue": q})

    @cb_app.route("/decision_model", methods=["GET", "POST"])
    def _decision_model():
        """决策模型热切换（2026-08-11 用户要求）：网关 /api/decision_model
        转发到这里。GET 返回实况；POST 重建 provider 并热替换（不重启 agent）。
        token 上下限随 body 一并热调（0 = 保留当前值）。"""
        if request.method == "GET":
            return jsonify({"ok": True, "provider": proxy.provider_info()})
        body = request.get_json(silent=True) or {}
        prefer = (body.get("provider") or "").strip() or "kimi"
        model = (body.get("model") or "").strip() or None
        try:
            from .decision import create_provider
            p = create_provider(prefer=prefer, model=model)
            p.set_token_limits(body.get("token_floor", 0),
                               body.get("token_ceiling", 0))
        except Exception as e:  # noqa: BLE001
            return jsonify({"ok": False,
                            "error": f"provider 创建失败: "
                                     f"{type(e).__name__}: {e}"}), 400
        proxy.set_provider(p)
        return jsonify({"ok": True, "provider": proxy.provider_info()})

    port = int(os.environ.get("WECHAT_AGENT_CALLBACK_PORT",
                              TASK_DONE_CALLBACK_PORT))
    cb = threading.Thread(
        target=lambda: cb_app.run(host="127.0.0.1", port=port,
                                  debug=False, use_reloader=False,
                                  threaded=True),
        daemon=True, name="task-done-callback")
    cb.start()
    comp["task_done_callback"] = cb
    log.info("task_done 回调端口已启动: 127.0.0.1:%d", port)


# ------------------------------------------------------------------ 入口
def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="python -m src.main",
        description="微信自动化 agent 入口：装配三层并启动交互层主循环")
    parser.add_argument("--workspace",
                        default=os.path.join(PROJECT_ROOT, "workspace"),
                        help="运行时工作区根目录（默认 <repo>/workspace）")
    parser.add_argument("--config",
                        default=os.path.join(PROJECT_ROOT, "config",
                                             "runtime.json"),
                        help="runtime.json 路径（默认 <repo>/config/runtime.json）")
    parser.add_argument("--dry-run", action="store_true",
                        help="只装配不启动：打印装配清单后退出（不触设备）")
    parser.add_argument("--once", action="store_true",
                        help="主循环只跑一轮（冒烟用）")
    parser.add_argument("--collect", action="store_true",
                        help="采集模式：不装配决策层 Proxy（只读消息入库，不回复）")
    parser.add_argument("--with-gateway", action="store_true",
                        help="开发模式：本进程内嵌网关线程（生产用独立网关进程，"
                             "见 run.sh / python -m src.gateway）")
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="DEBUG 日志")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    with_device = not args.dry_run
    comp, manifest = assemble(args.workspace, args.config,
                              with_device=with_device,
                              with_decision=not args.collect)

    print("════ 装配清单 ════")
    for line in manifest:
        print(f"  {line}")
    print("═══════════════════", flush=True)

    if args.dry_run:
        print("[main] --dry-run：装配完成，不启动循环", flush=True)
        return 0

    bridge = comp.get("bridge")
    if bridge is not None:
        bridge.start()
    _install_sigterm_guard(comp)

    # agent 侧 task_done 回调端口（独立网关模式：网关 /api/task_done 转发至此）
    _start_task_done_callback(comp)

    # 开发模式内嵌网关（生产用独立网关进程：python -m src.gateway）
    if args.with_gateway:
        try:
            from .gateway import create_app
            gw_host = os.environ.get("WECHAT_AGENT_GATEWAY_HOST", "127.0.0.1")
            gw_port = int(os.environ.get("WECHAT_AGENT_GATEWAY_PORT", "13014"))
            gw_app = create_app(proxy=comp.get("proxy"))
            gw = threading.Thread(
                target=lambda: gw_app.run(host=gw_host, port=gw_port,
                                          debug=False, use_reloader=False,
                                          threaded=True),
                daemon=True, name="gateway")
            gw.start()
            comp["gateway"] = gw
            log.info("gateway (embedded) started on %s:%d", gw_host, gw_port)
        except Exception as e:
            log.warning("内嵌网关启动失败（不影响主流程）: %s", e)
    else:
        log.info("独立网关模式：本进程不内嵌网关，"
                 "管理面请访问 python -m src.gateway（run.sh）")

    # 花名册/好友申请线程已随 ocrcv 引擎退役（2026-11-04）：dbchain 下
    # identity 由 DB 全量构建，不需要屏幕爬取花名册，也没有好友自动通过。
    loop = comp["loop"]

    try:
        loop.run(once=args.once)
    except KeyboardInterrupt:
        log.info("KeyboardInterrupt，停止主循环")
        loop.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
