# -*- coding: utf-8 -*-
"""ingest.py — 增量摄取：mirror → normalize → AgentDB → LogUpdated。

主链路（2026-09-09 收口，docs/AGENTDB_DESIGN.md §3/§层职责）：
每轮 poll_once()：
  1. mirror.poll_once() 拿增量 message 行
  2. normalize_row 逐条归一
  3. 过滤：kind==skip 丢弃（isSend=2 发送中瞬态）；
     official/system 会话**照常入库**（全量纳入原则 §1）；是否通知决策层
     由 ignore_official 决定（见下）
  4. 按 talker 分组（保序）
  5. agentdb.incremental_ingest(by_talker)（逐 talker 各自事务）
  6. 每个有新消息的 talker 触发 on_log_updated(session, version, mention_hint)
     - session 传**显示名** `agentdb.session_name(talker)`（sessions.name，
       改名跟随）——R5 端到端审查结论：journey.process_entry →
       Navigator.enter_session / BundleSender._enter_session /
       persona.render / group_config.card_path / MemoryStore 文件名 /
       replied_mentions / TaskLedger 全部按显示名工作，传 talker 会全线落空。
       AgentDB 内部仍以 talker 为主键，二者映射由 sessions.name 维护
       （talker 只进 stats/日志，不改 LogUpdated 字段语义）。
     - version = 该 talker 的 seq 水位（AgentDB sessions.msg_cursor，
       即已入库的最大 seq，与 AgentDBReader.get_new_since 的水位同一基准）
     - mention_hint = 本批**新插入**正文含 @owner_nick

official/system 会话：**永远入库**（AGENTDB_DESIGN §1 全量纳入）；
`ignore_official=True` 时只是**不触发决策**（不发 on_log_updated，
DESIGN_DB_CHAIN §7.2 的 dbchain_ignore_official 语义），数据一条不丢。

过渡期双写：chatlog_conn 非 None 时额外写 chatlog.db（store.insert_normalized
+ increment_sync_version），默认 None = 只写 AgentDB。双写失败只记日志，
不影响 AgentDB（AgentDB 是唯一事实源）。

兼容路径：只传 chatlog_conn（旧 `conn=` 关键字）不传 agentdb 时，退化为
P1 的 chatlog 单写实现（仅为既有单测/回退保留，新装配不再使用）。

设计依据：docs/DESIGN_DB_CHAIN.md §四/§七/§十一/§十三，docs/AGENTDB_DESIGN.md §1/§3。
"""
from __future__ import annotations

import logging

from .normalize import normalize_row, is_official, KIND_SKIP
from . import store

log = logging.getLogger("interaction.dbchain.ingest")


class DbchainIngest:
    """dbchain 增量摄取器（AgentDB 为唯一事实源）。

    参数：
        mirror:            WxMirror 实例（已 initial_sync）
        identity:          IdentityBook 实例（已 load）
        agentdb:           AgentDB 实例（唯一事实源）
        owner_nick:        库主昵称（@我检测用）
        on_log_updated:    回调 (session, version, mention_hint) -> None；
                           session = **显示名**（AgentDB sessions.name）
        chatlog_conn:      过渡期双写开关：给了才额外写 chatlog.db
                           （默认 None = 只写 AgentDB）
        conn:              兼容别名（等价 chatlog_conn，P1/P2 老调用点用）
        ignore_official:   AgentDB 路径：official/system 会话仍全量入库，但
                           True 时**不触发决策**（不发 on_log_updated），
                           对应 runtime.json 的 dbchain_ignore_official
                           （DESIGN_DB_CHAIN §7.2；AGENTDB_DESIGN §1 全量纳入
                           保证数据一条不丢）。
                           兼容路径（无 agentdb、只写 chatlog）：沿用 P1 老
                           语义 = 直接丢弃公众号/系统号（仅为老测试保留）。
    """

    def __init__(self, mirror, identity, agentdb=None, owner_nick="",
                 on_log_updated=None, chatlog_conn=None, *,
                 conn=None, ignore_official=False):
        self.mirror = mirror
        self.identity = identity
        self.agentdb = agentdb
        if chatlog_conn is None and conn is not None:
            chatlog_conn = conn          # 兼容 P1/P2 的 conn= 调用点
        self.chatlog_conn = chatlog_conn
        self.owner_nick = owner_nick or ""
        self.ignore_official = bool(ignore_official)
        self.on_log_updated = on_log_updated
        # 投递确认归属（W8 双水位契约）：mirror 提供 commit_watermark 时由本层
        # 在落库后精确提交；否则保持旧行为（不提交，由 chain 兜底/close flush）。
        self.commits_watermark = callable(
            getattr(self.mirror, "commit_watermark", None))
        if self.agentdb is None and self.chatlog_conn is None:
            raise ValueError(
                "DbchainIngest 需要 agentdb（AgentDB 实例）；"
                "兼容模式可传 chatlog_conn/conn")
        if self.chatlog_conn is not None:
            # 兼容/双写路径才需要侧表（只写 AgentDB 时不碰 chatlog）
            store.init_dbchain_tables(self.chatlog_conn)

    # ---------------------------------------------------------------- 单轮摄取
    def poll_once(self) -> dict:
        """拉一轮增量 → 写库 → 提交游标 → 触发回调。返回统计 dict。

        AgentDB 路径统计：{"polled", "inserted", "talkers", "sessions",
        "chatlog_inserted"（双写时）, "errors"（仅失败时）}；
        sessions 只含**有新消息**的 talker（幂等重放/无新行不列入、不回调）。

        投递确认（W8 双水位契约）：`mirror.poll_once()` 只推内存读游标，
        落库完成后由本层调 `mirror.commit_watermark(rows, agentdb=…,
        ingest_result=…)` 才写 state.json——它把"逐 talker 异常只记 log"
        折算成安全水位（失败 talker 之前的行照常提交、之后的保留重投；
        一条都没落库则整批不提交）。不接线时 mirror 默认不提交（比旧行为
        安全，但会整批重投）。
        """
        rows = self.mirror.poll_once()
        stats = {"polled": len(rows), "inserted": 0, "talkers": 0,
                 "sessions": []}

        if not rows:
            return stats

        # 归一化 + 过滤（kind==skip 丢弃；official/system 照常入库）
        by_talker = {}
        delivered_rows = []          # 真正交给落库层的行（提交水位只认它们）
        for r in rows:
            msg = normalize_row(
                r.get("msgId"), r.get("msgSvrId"), r.get("type"),
                r.get("isSend"), r.get("createTime"), r.get("talker"),
                r.get("content"), r.get("imgPath"))
            talker = msg.get("talker") or ""
            if not talker:
                log.warning("poll_once: msgId=%s 无 talker，丢弃", r.get("msgId"))
                continue
            # 兼容路径（无 AgentDB）沿用 P1 老语义：ignore_official 直接丢弃。
            # AgentDB 路径不做数据层过滤（全量纳入），只在触发层抑制通知。
            if (self.agentdb is None and self.ignore_official
                    and is_official(talker)):
                continue
            if msg.get("kind") == KIND_SKIP:
                # isSend=2 发送中瞬态：不落库也**不计入提交水位**——提交它会让
                # 该 msgId 的最终版本在重启后不再重投（msgId 单调过滤）。
                continue
            by_talker.setdefault(talker, []).append(msg)
            delivered_rows.append(r)

        if not by_talker:
            return stats

        if self.agentdb is not None:
            result = self._ingest_agentdb(by_talker, stats)
        else:
            result = self._ingest_chatlog(by_talker, stats)   # 兼容路径
        self._commit_watermark(delivered_rows, result)
        return stats

    # ---------------------------------------------------------------- 投递确认
    def _commit_watermark(self, rows, ingest_result):
        """落库后精确提交 mirror 游标（W8 §commit_watermark）。

        传 `delivered_rows`（不含 kind==skip 的瞬态行）：失败 talker 之前/
        之外的行照常提交，失败 talker 及之后的行保留重投，一条都没落库则
        整批不提交（由 commit_watermark 内部判定）。mirror 无此 API（旧版）
        → 什么都不做（保持旧行为，chain 侧有兜底/close 语义）。
        """
        commit = getattr(self.mirror, "commit_watermark", None)
        if not callable(commit) or not rows:
            return None
        try:
            upto = commit(rows, agentdb=self.agentdb,
                          ingest_result=ingest_result)
        except Exception:  # noqa: BLE001 — 提交失败不阻塞摄取（留待重投）
            log.exception("commit_watermark 失败（本批未提交，重启后重投）")
            return None
        if upto:
            log.debug("commit_watermark -> %s", upto)
        return upto

    # ---------------------------------------------------------------- AgentDB 路径
    def _ingest_agentdb(self, by_talker: dict, stats: dict) -> dict:
        """主链路：incremental_ingest 落 AgentDB → 逐 talker 回调。

        返回 **agentdb.incremental_ingest 的结果**（含 AgentDB 侧的 errors），
        供 `_commit_watermark` 判定失败 talker（双写 chatlog 的失败只记在
        stats["errors"]，不影响 AgentDB 事实源 → 不影响提交水位）。
        """
        res = self.agentdb.incremental_ingest(by_talker,
                                              identity=self.identity)
        stats["inserted"] = res.get("inserted", 0)
        stats["talkers"] = res.get("talkers", 0)
        if res.get("errors"):
            stats["errors"] = list(res["errors"])

        for s in res.get("sessions", []):
            talker = s.get("talker", "")
            inserted = s.get("inserted", 0)
            if not inserted:
                # 幂等重放/无新行：不触发决策（水位未变）
                continue
            new_ids = set(s.get("new_msg_ids") or [])
            new_msgs = [m for m in by_talker.get(talker, [])
                        if m.get("msg_id") in new_ids]
            mention_hint = self._has_mention(new_msgs)
            version = s.get("seq") or self.agentdb.get_seq_cursor(talker)
            # session 传显示名（R5：Navigator/人格/群配置/记忆全按显示名工作）；
            # talker 只进 stats 与日志，LogUpdated 字段语义不变。
            session_name = self.agentdb.session_name(talker) or talker
            kind = self.agentdb.session_kind(talker)
            notify = not (self.ignore_official
                          and kind in ("official", "system"))
            stats["sessions"].append({
                "talker": talker,
                "session": session_name,
                "kind": kind,
                "inserted": inserted,
                "version": version,
                "mention_hint": mention_hint,
                "notified": notify,
            })

            # 过渡期双写（默认关闭）：AgentDB 已落库，chatlog 失败只记日志
            if self.chatlog_conn is not None:
                self._dual_write_chatlog(talker, new_msgs, stats)

            if not notify:
                log.debug("dbchain_ignore_official: %s(%s) 入库但不触发决策"
                          "（talker=%s inserted=%d）", session_name, kind,
                          talker, inserted)
                continue

            log.info("LogUpdated: session=%r talker=%s inserted=%d version=%d"
                     " mention=%s", session_name, talker, inserted, version,
                     mention_hint)
            if self.on_log_updated:
                try:
                    # 上行契约：session = 显示名（LogUpdated 字段语义不变）
                    self.on_log_updated(session_name, version, mention_hint)
                except Exception:  # noqa: BLE001 — 回调异常不阻塞摄取
                    log.exception("on_log_updated 失败: session=%s talker=%s",
                                  session_name, talker)
        return res

    # ---------------------------------------------------------------- 双写
    def _dual_write_chatlog(self, talker: str, msgs: list, stats: dict):
        """过渡期双写 chatlog.db（chatlog_conn 给了才走）。失败只记日志。"""
        if not msgs:
            return
        try:
            session_id, _is_new = store.resolve_session(
                self.chatlog_conn, self.identity, talker)
            chatlog_ids = store.insert_normalized(
                self.chatlog_conn, session_id, self.identity, talker, msgs,
                owner_nick=self.owner_nick)
            if chatlog_ids:
                self._increment_version(session_id)
            stats["chatlog_inserted"] = (
                stats.get("chatlog_inserted", 0) + len(chatlog_ids))
        except Exception as e:  # noqa: BLE001 — 双写失败不阻塞 AgentDB
            log.exception("chatlog 双写失败 talker=%s: %s", talker, e)
            stats.setdefault("errors", []).append(
                {"talker": talker, "error": f"chatlog: {e}"})

    # ---------------------------------------------------------------- 兼容路径（P1 chatlog 单写）
    def _ingest_chatlog(self, by_talker: dict, stats: dict) -> dict:
        """兼容路径：只写 chatlog.db（新装配不再使用，保留单测/回退）。"""
        for talker, msgs in by_talker.items():
            try:
                session_id, is_new = store.resolve_session(
                    self.chatlog_conn, self.identity, talker)
                chatlog_ids = store.insert_normalized(
                    self.chatlog_conn, session_id, self.identity, talker, msgs,
                    owner_nick=self.owner_nick)
                stats["inserted"] += len(chatlog_ids)

                # 会话名（回调用）
                srow = self.chatlog_conn.execute(
                    "SELECT name FROM sessions WHERE session_id=?",
                    (session_id,)).fetchone()
                session_name = srow["name"] if srow else talker

                # mention_hint：本批是否有 @我
                mention_hint = any(
                    self._has_mention_chatlog(cid) for cid in chatlog_ids)

                version = 0
                if chatlog_ids:
                    version = self._increment_version(session_id)

                stats["sessions"].append({
                    "talker": talker,
                    "session": session_name,
                    "session_id": session_id,
                    "is_new": is_new,
                    "inserted": len(chatlog_ids),
                    "version": version,
                    "mention_hint": mention_hint,
                })

                if self.on_log_updated and chatlog_ids:
                    self.on_log_updated(session_name, version, mention_hint)

            except Exception as e:  # noqa: BLE001 — 单 talker 失败不阻塞其他
                log.exception("poll_once: talker=%s 写入失败 %s", talker, e)
                stats.setdefault("errors", []).append(
                    {"talker": talker, "error": str(e)})

        return stats

    # ---------------------------------------------------------------- 内部工具
    def _has_mention(self, msgs: list) -> bool:
        """本批（新插入）消息正文是否 @owner_nick。

        匹配语义复用 store._extract_mentions（与旧链路 mentions 列一致：
        只关心"有没有 @我"，不记全部被提及人）；quote 额外看被引用原文
        （ref_content 里 @我 也算——引用卡片在 prompt 里可见）。
        """
        if not self.owner_nick:
            return False
        for m in msgs:
            text = m.get("text") or ""
            if m.get("kind") == "quote":
                text = text + "\n" + ((m.get("extra") or {})
                                      .get("ref_content") or "")
            if text and store._extract_mentions(text, self.owner_nick):
                return True
        return False

    def _has_mention_chatlog(self, chatlog_id: int) -> bool:
        """兼容路径：读 chatlog messages.mentions 列。"""
        row = self.chatlog_conn.execute(
            "SELECT mentions FROM messages WHERE id=?", (chatlog_id,)).fetchone()
        if not row:
            return False
        mentions = (row["mentions"] or "").split(",") if row["mentions"] else []
        if not self.owner_nick:
            return bool(mentions)
        for m in mentions:
            if m and (m == self.owner_nick or m in self.owner_nick
                      or self.owner_nick in m):
                return True
        return False

    def _increment_version(self, session_id: int) -> int:
        """复用 message_log.increment_sync_version（带锁）。"""
        from ..msglog import message_log
        return message_log.increment_sync_version(self.chatlog_conn, session_id)

    # ---------------------------------------------------------------- 历史回填（可选）
    def backfill(self, limit_per_talker=None):
        """首次启用时把镜像库历史灌入（可选开关，默认不跑——先只接增量）。"""
        log.warning("backfill 尚未实现：只接增量，历史回填见 "
                    "scripts/agentdb_full_etl.py（AgentDB 全量 ETL）")
        raise NotImplementedError(
            "backfill 未在本类实现：AgentDB 全量灌入走 "
            "scripts/agentdb_full_etl.py（docs/AGENTDB_DESIGN.md §切换流程）")
