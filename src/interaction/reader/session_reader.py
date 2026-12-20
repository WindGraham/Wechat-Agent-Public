# -*- coding: utf-8 -*-
"""session_reader.py — 会话读取器（chatlog 口径；dbchain 下为兜底实现）。

对决策层暴露的读取接口：
- get_context(session, n=200) → list[Message]
- get_new_since(session, last_seq) → list[Message]

2026-11-04：屏幕同步（sync_session / 读屏 / 打标 / LogUpdated 回传）已随
ocrcv 引擎整体退役。dbchain 生产用的是 `dbchain/reader.py::AgentDBReader`
（数据源 agent.db，由 mirror 增量喂）；本类保留的是与它同契约的 chatlog
口径兜底（`_select_decision_reader` 探测不到 AgentDB 时用它）。
"""

import logging

from ...shared.types import Message

log = logging.getLogger("interaction.reader")


class SessionReader:
    """会话读取器：封装端口感知 + 消息日志，提供统一读取接口。

    port_reader: 端口感知层的 Reader 实例（如 ports/android/perception/reader.py 的 Reader）
    msglog_conn: 消息日志 SQLite 连接
    media_dir / owner_nick: 保留为构造参数（与 AgentDBReader 同签名）；
        读屏同步退役后本类不再使用它们
    """

    def __init__(self, port_reader, msglog_conn, media_dir: str = "",
                 owner_nick: str = ""):
        self._pr = port_reader          # 端口感知 Reader
        self._conn = msglog_conn        # 消息日志连接
        # media_dir / owner_nick 保留为构造参数（main 装配与 dbchain reader
        # 同签名）；读屏同步退役后本类不再用它们。
        self._media_dir = media_dir or ""
        self._owner_nick = owner_nick or ""

    # ------------------------------------------------------------------ 决策层接口
    def update_content(self, session: str, sender: str, content: str,
                       new_content: str) -> int:
        """消息内容写回（媒体标注等）。返回更新行数（0/1）。"""
        from ..msglog import get_or_create_session, update_content as _upd
        sid = get_or_create_session(self._conn, session, False)
        return _upd(self._conn, sid, sender, content, new_content)

    def last_is_group(self, session: str):
        """该会话最近一次实测的群/私属性；未知返回 None（调用方自行兜底）。"""
        try:
            row = self._conn.execute(
                "SELECT is_group FROM sessions WHERE name=?",
                (session,)).fetchone()
            return bool(row["is_group"]) if row else None
        except Exception:  # noqa: BLE001
            return None

    def known_sessions(self, limit: int = 15) -> list:
        """已知会话名单（决策层 prompt 用）：[(name, is_group)] 按最近活跃排序。

        跨会话投递时 LLM 需要准确会话名（2026-08-10 路由发错群事故：
        主人让"去交流一下群发言"，LLM 不知道确切群名，把话留在了当前群）。
        只列有消息记录的会话并按最近消息排序——OCR 噪声会话
        （结巴名/垃圾尾巴名）消息少且旧，自然沉底出榜。"""
        try:
            rows = self._conn.execute(
                "SELECT s.name, s.is_group, MAX(m.ts_captured) AS last_ts "
                "FROM sessions s "
                "JOIN messages m ON m.session_id = s.session_id "
                "GROUP BY s.session_id "
                "ORDER BY last_ts DESC LIMIT ?", (limit,)).fetchall()
            return [(r["name"], bool(r["is_group"])) for r in rows]
        except Exception:  # noqa: BLE001
            return []

    def get_context(self, session: str, n: int = 200) -> list:
        """按量拉取历史：返回尾部 n 条 Message，seq 升序（最新在尾）。"""
        from ..msglog import (get_or_create_session, get_session_kind,
                              get_context as _get_ctx)
        sid = get_or_create_session(self._conn, session, False)
        is_group = get_session_kind(self._conn, session)
        rows = _get_ctx(self._conn, sid, n=n)
        return [self._row_to_message(session, r, is_group) for r in rows]

    def get_new_since(self, session: str, last_seq: int) -> list:
        """水位差分：返回 seq > last_seq 的新消息，seq 升序。"""
        from ..msglog import (get_or_create_session, get_session_kind,
                              get_new_since as _get_new)
        sid = get_or_create_session(self._conn, session, False)
        is_group = get_session_kind(self._conn, session)
        rows = _get_new(self._conn, sid, last_seq)
        return [self._row_to_message(session, r, is_group) for r in rows]

    @staticmethod
    def _row_to_message(session: str, row: dict, is_group: bool = False) -> Message:
        """数据库行 → Message 契约类型。"""
        return Message(
            session=session,
            is_group=is_group,
            sender=row.get("sender", ""),
            is_mine=bool(row.get("is_mine", False)),
            content=row.get("content", ""),
            content_type=row.get("content_type", "text"),
            mentions=(row.get("mentions") or "").split(",") if row.get("mentions") else [],
            media_path=row.get("media_path") or None,
            ts=row.get("ts_captured", 0.0),
            ts_hint=row.get("ts_hint") or 0.0,
            seq=row.get("seq", 0),
            msg_uid="",
        )
