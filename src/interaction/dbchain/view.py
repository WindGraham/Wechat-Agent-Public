# -*- coding: utf-8 -*-
"""dbchain/view.py — 按需取原图（模型 view_image → 交互层真实设备动作）。

为什么单独一层：**盲开已被用户否决**（DbChainLoop._open_pending_images 每轮
自动挑图开，一张图要抢手机 10–30s，而 AgentDB 里 63% 的原图长边只有
160–320px，与缩略图无实质增益）。改成**模型主动要**才取：
决策层 `<tool name="view_image" img_idx="N"/>` → ToolExecutor.image_view_fn
→ 本服务 → 进会话 → 点开大图 → 等微信落原图 → 拉回 AgentDB 落盘。

职责边界：
- 只做"把某条图片消息的原图弄到本地"，不做 prompt 组装、不写记忆、不发消息；
- 设备动作**全部复用既有能力**（tools.enter_session /
  bundle_sender.image_tap_fn / ImageFetcher.fetch），本模块不新增 adb 命令；
- 返回值一律是**给模型看的中文短句**：成功给可用路径，失败给可行动原因
  （屏上未定位到 / 进会话失败 / 设备侧还没下载 / 超时 / 屏上正忙）。

线程/互斥：本服务被决策线程调用，而 DbChainLoop 的 poll/harvest 与旅程线程
也会碰设备。注入 busy_fn（通常读 BundleSender 的屏幕互斥位）→ 忙则直接
拒绝并让模型稍后再要，绝不与其它设备动作并发。
"""

import logging
import time

log = logging.getLogger("interaction.dbchain.view")

#: 单次取原图的兜底超时（秒）——fetch 内部已有轮询超时，这里只防死等
VIEW_TIMEOUT_S = 90.0

#: 返回给模型的固定文案（测试按字面断言，改动要同步测试）
MSG_NOT_ENABLED = "取原图能力未启用（交互层未接线 view_image）"
MSG_NO_KEY = "取原图失败：没给图号（请用 图#N 里的 N 作为 img_idx）"
MSG_NOT_FOUND = "取原图失败：数据库里找不到这张图（图号或 msg_id 不对）"
MSG_AMBIGUOUS = "取原图失败：图号在当前会话里有歧义，请改用 msg_id"
MSG_BUSY = "取原图失败：设备正忙（正在发消息/采集），稍后重试"
MSG_NO_SESSION = "取原图失败：没解析出会话（session 缺省时请显式给）"
MSG_NO_TAP = "取原图失败：定位能力未接线"
MSG_ENTER_FAILED = "取原图失败：进会话失败"


class ImageViewService:
    """按需取原图服务（见模块 docstring）。

    构造依赖（全部注入，便于单测）：
        agentdb:       需要 `.conn`（sqlite3 连接）
        fetcher:       `fetch(wx_msg_id, tap_fn=...) -> FetchResult`
        tools:         需要 `.enter_session(name) -> ToolResult`；可空
        tap_provider:  `callable(target) -> tap_fn|None`
        talker_fn:     `callable(session_display) -> talker`；可空
        busy_fn:       `callable() -> bool`（True=屏幕忙）；可空
        clock:         可注入时钟
    """

    def __init__(self, agentdb, fetcher, tools=None, tap_provider=None,
                 talker_fn=None, busy_fn=None, clock=time.time,
                 timeout_s: float = VIEW_TIMEOUT_S):
        self._agentdb = agentdb
        self._fetcher = fetcher
        self._tools = tools
        self._tap_provider = tap_provider
        self._talker_fn = talker_fn
        self._busy_fn = busy_fn
        self._clock = clock
        self._timeout_s = float(timeout_s)

    # ------------------------------------------------------------------ 入口
    def view(self, attrs, current_session: str = "") -> str:
        """取某张图的原图；返回给模型看的中文短句（永不抛异常）。"""
        try:
            return self._view(attrs or {}, current_session or "")
        except Exception as e:  # noqa: BLE001 — 工具失败必须变成文案，不炸决策
            log.exception("view: 取原图异常 attrs=%s", attrs)
            return f"取原图失败：{type(e).__name__}: {e}"

    def _view(self, attrs, current_session: str) -> str:
        if self._fetcher is None or self._tap_provider is None:
            return MSG_NOT_ENABLED
        if self._busy_fn is not None:
            try:
                if self._busy_fn():
                    return MSG_BUSY
            except Exception:  # noqa: BLE001 — 互斥位读失败不阻断（保守放行）
                log.exception("view: busy_fn 失败，按空闲处理")
        row, talker = self._resolve_row(attrs, current_session)
        if isinstance(row, str):
            return row                       # 解析阶段直接给了失败文案
        target = self._target_of(row, talker)
        if target is None:
            return MSG_NOT_FOUND
        session = self._session_name(talker) or current_session
        if session and not self._enter_session(session):
            return f"{MSG_ENTER_FAILED}（{session}）"
        try:
            tap_fn = self._tap_provider(target)
        except Exception as e:  # noqa: BLE001
            log.exception("view: tap_provider 失败 talker=%s", talker)
            return f"取原图失败：定位闭包构造失败（{type(e).__name__}）"
        if tap_fn is None:
            return MSG_NO_TAP
        t0 = self._clock()
        try:
            result = self._fetcher.fetch(int(target.wx_msg_id), tap_fn=tap_fn)
        except Exception as e:  # noqa: BLE001 — 设备异常不能炸决策线程
            log.exception("view: fetch 异常 msgId=%s", target.wx_msg_id)
            return f"取原图失败：设备动作异常（{type(e).__name__}: {e}）"
        elapsed = self._clock() - t0
        ok = bool(getattr(result, "ok", False))
        src = getattr(result, "source", "")
        log.info("view: msgId=%s talker=%s img_idx=%s ok=%s src=%s %.1fs %s",
                 target.wx_msg_id, talker, getattr(target, "img_idx", 0),
                 ok, src, elapsed, getattr(result, "error", "") or "")
        if src == "tapped" or getattr(tap_fn, "tapped", False):
            # 真的点开过大图：**无论成没成功**都要退回聊天页，否则手机停在
            # 图片查看器上，下一轮采集/截图看到的都是查看器而不是会话
            # （chain._back_to_chat_after_open 同语义）。tap_fn.tapped 是
            # locate.make_tap_fn 在真的点下去后置的痕迹——失败路径里
            # fetch 不会把 source 标成 "tapped"，只看 source 会漏掉。
            self.back_to_chat()
        if not ok:
            err = (getattr(result, "error", "") or "").strip()
            return f"取原图失败：{err or '未知原因'}"
        path = self._usable_path(result)
        if not path:
            return "取原图失败：拉回了文件但路径为空"
        return f"已取到原图，路径 {path}"

    # ------------------------------------------------------------------ 解析
    def _resolve_row(self, attrs, current_session: str):
        """attrs → (row|失败文案, talker)。

        定位键优先级：`msg_id`（全局唯一）→ `seq`（talker 内的行号，
        prompt 行首 `#seq`）→ `img_idx`（= prompt 里的 图#N）。talker 解析
        不出来时按 img_idx 全库查，唯一命中才用（撞号 → 让模型改用
        msg_id，绝不猜）。
        """
        msg_id = _as_int(attrs.get("msg_id"))
        seq = _as_int(attrs.get("seq"))
        img_idx = _as_int(attrs.get("img_idx") or attrs.get("idx")
                          or attrs.get("n"))
        talker = self._talker_of(attrs, current_session)
        conn = getattr(self._agentdb, "conn", None)
        if conn is None:
            return MSG_NOT_FOUND, talker
        if msg_id:
            row = conn.execute(
                "SELECT * FROM messages WHERE wx_msg_id=? AND kind='image'"
                " ORDER BY ts DESC LIMIT 1", (msg_id,)).fetchone()
            if row is None:
                return MSG_NOT_FOUND, talker
            return row, (row["talker"] or talker)
        if seq and talker:
            row = conn.execute(
                "SELECT * FROM messages WHERE talker=? AND seq=?"
                " AND kind='image' LIMIT 1", (talker, seq)).fetchone()
            return (row, talker) if row is not None else (MSG_NOT_FOUND,
                                                          talker)
        if not img_idx:
            return MSG_NO_KEY, talker
        if talker:
            row = conn.execute(
                "SELECT * FROM messages WHERE talker=? AND img_idx=?"
                " AND kind='image' LIMIT 1", (talker, img_idx)).fetchone()
            return (row, talker) if row is not None else (MSG_NOT_FOUND,
                                                          talker)
        if not current_session:
            return MSG_NO_SESSION, talker
        rows = conn.execute(
            "SELECT * FROM messages WHERE img_idx=? AND kind='image'"
            " LIMIT 2", (img_idx,)).fetchall()
        if not rows:
            return MSG_NOT_FOUND, talker
        if len(rows) > 1:
            return MSG_AMBIGUOUS, talker
        return rows[0], (rows[0]["talker"] or talker)

    def _talker_of(self, attrs, current_session: str) -> str:
        """attrs.session / current_session → talker（解析不出来返回 ""）。"""
        cand = (attrs.get("session") or current_session or "").strip()
        if not cand:
            return ""
        # 已经是 talker（群 id / 私聊 wxid）就直接用，否则当显示名去反查
        if "@chatroom" in cand or cand.startswith("wxid_"):
            return cand
        if self._talker_fn is None:
            return ""
        try:
            return (self._talker_fn(cand) or "").strip()
        except Exception:  # noqa: BLE001 — 解析失败退化为按图号全库查
            log.exception("view: talker_fn 失败 session=%s", cand)
            return ""

    def _session_name(self, talker: str) -> str:
        if not talker:
            return ""
        try:
            return self._agentdb.session_name(talker) or talker
        except Exception:  # noqa: BLE001
            return talker

    # ------------------------------------------------------------------ 目标
    def _target_of(self, row, talker: str):
        """messages 行 → LocateTarget（含 img_w/img_h；字段缺失自动跳过）。"""
        from .locate import LocateTarget
        import json as _json
        extra = {}
        raw = row["extra_json"] if "extra_json" in row.keys() else ""
        if isinstance(raw, dict):
            extra = raw
        elif raw:
            try:
                v = _json.loads(raw)
                if isinstance(v, dict):
                    extra = v
            except (ValueError, TypeError):
                extra = {}
        thumb_md5 = (extra.get("thumb_md5") or "").strip().lower()
        if not thumb_md5:
            log.info("view: id=%s 无 thumb_md5，无法定位",
                     row["id"] if "id" in row.keys() else "?")
            return None
        display = ""
        for k in ("sender_group_nick", "sender_remark", "sender_nickname",
                  "sender_wxid"):
            if k in row.keys() and row[k]:
                display = row[k]
                break
        kw = {
            "wx_msg_id": int(row["wx_msg_id"] or 0),
            "msg_svr_id": int(row["msg_svr_id"] or 0)
            if "msg_svr_id" in row.keys() else 0,
            "kind": (row["kind"] if "kind" in row.keys() else "image")
            or "image",
            "exact_content": (row["text"] if "text" in row.keys() else "") or "",
            "sender_display": display,
            "create_time": int(row["ts"] or 0)
            if "ts" in row.keys() else 0,
            "thumb_md5": thumb_md5,
            "msgs_from_bottom": 0,
            "est_screens": 0.0,
            "is_send": 1 if ("is_mine" in row.keys() and row["is_mine"]) else 0,
            "is_group": bool(talker.endswith("@chatroom")),
            "talker": talker,
            "thumb_path": (row["thumb_path"] if "thumb_path" in row.keys()
                           else "") or "",
            "img_idx": int(row["img_idx"] or 0)
            if "img_idx" in row.keys() else 0,
            "img_w": int(extra.get("w") or 0),
            "img_h": int(extra.get("h") or 0),
        }
        fields = getattr(LocateTarget, "__dataclass_fields__", {})
        kw = {k: v for k, v in kw.items() if k in fields}
        return LocateTarget(**kw)

    # ------------------------------------------------------------------ 设备
    def _enter_session(self, session: str) -> bool:
        if self._tools is None or not hasattr(self._tools, "enter_session"):
            return True                      # 无进会话能力：尽力而为，不阻断
        try:
            r = self._tools.enter_session(session)
        except Exception:  # noqa: BLE001
            log.exception("view: enter_session 异常 session=%s", session)
            return False
        return bool(getattr(r, "success", False))

    def back_to_chat(self):
        """点开过查看器后返回聊天页（异常吞掉）。"""
        try:
            dev = getattr(self._tools, "dev", None)
            if dev is not None and hasattr(dev, "back"):
                dev.back()
        except Exception:  # noqa: BLE001
            log.exception("view: 返回聊天页失败")

    # ------------------------------------------------------------------ 结果
    @staticmethod
    def _usable_path(result) -> str:
        """给模型的路径：优先 wxgf 解码件（可读 JPEG），否则 raw 落盘件。"""
        for attr in ("decoded_path", "path"):
            p = (getattr(result, attr, "") or "").strip()
            if p:
                return p
        return ""


def _as_int(v) -> int:
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return 0
