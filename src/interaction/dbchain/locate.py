# -*- coding: utf-8 -*-
"""locate.py — dbchain P3：引用定位升级（DB 精确解析 → OCR 逐屏弱匹配迭代）。

设计依据：docs/AGENTDB_DESIGN.md 块二流程 B（B1/B2/B3/B4，2026-09-08 用户定）
+ docs/DESIGN_DB_CHAIN.md §6.1。
- B1 目标解析：决策层 <quote match="..."> 的 match_text 来自 DB 原文精确子串，
  因此可以**精确解析**目标消息（msgId / msgSvrId / kind / 发送者 / 时间），
  替代旧链路"OCR 日志猜方向 + 盲滚 4 屏"。
- B2 定位滚动：**OCR 逐屏弱匹配迭代**（不做定量滚动——媒体占比波动让
  每屏条数不可信）。滚一屏 → OCR 一屏 → weak_match 判一屏，最多 10 屏；
  未命中走旧 4 屏盲滚兜底。文本定位不用 CV（OCR 方案更快），
  匹配是弱匹配（OCR 与实际必有偏差，按偏差设计阈值）。
- quote 的 refermsg.svrid 可 99.8% 回 join 同会话原消息（§十四），
  resolve_quote_ref 按 msgSvrId 精确反查。
- 镜像库会被 mirror 服务外部重同步替换（实盘教训：常开连接看不到
  外部改写），所以**每次用都重新取路径、重新开 ro 连接，绝不缓存**。

复用件：
- message_log.normalize()：双侧归一化后包含匹配（OCR 易混字符 fold）
- identity.split_sender()：群消息拆 "wxid:\n正文" 前缀
- normalize.normalize_row()：message 行 → kind/text/extra（含 thumb_md5）

只读铁律：镜像库一律 `mode=ro` 打开；chatlog 连接由调用方注入。
"""
from __future__ import annotations

import difflib
import logging
import math
import os
import re
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Any, Tuple

from .normalize import normalize_row
from .identity import split_sender
from ..ports.android.perception import layout_consts as LC

log = logging.getLogger("interaction.dbchain.locate")

# 与 mirror.py DEFAULT_ACCOUNT_DIR 保持一致（§7.2 配置键 dbchain_account_dir）
DEFAULT_ACCOUNT_DIR = "YOUR_ACCOUNT_MD5_DIR"

# 设备微信数据根目录（三条铁律：只读，root cp 到 /data/local/tmp 再 pull）
DEVICE_ROOT = "/data/data/com.tencent.mm/MicroMsg"

#: 多尺度候选缩放档（相对缩略图尺寸；聊天气泡图 ≥ 缩略图的情形少见，
#: 但 1.25 档保留以容忍 hi-dpi/预览放大）
_IMG_SCALES = (0.5, 0.75, 1.0, 1.25)
#: 相似图歧义阈值（最高分低于此值 → 不点，宁缺毋滥）
IMG_MATCH_THRESHOLD = 0.72
#: 并列歧义 margin（最高分与次高分之差小于此值 → 视为相似图歧义）
IMG_AMBIGUITY_MARGIN = 0.06
#: 色调直方图 L2 预过滤上限（超过即认为色调分布明显不同）
_IMG_HIST_L2_MAX = 0.60
#: 候选数 > 此值才启用硬预过滤（候选少时全量精排更稳，避免误杀）
_IMG_PREFILTER_MIN_CANDS = 3
#: 复合分权重：模板匹配为主，色调直方图为辅（抗夜间/护眼模式偏色）
_IMG_TEMPLATE_WEIGHT = 0.85
_IMG_HIST_WEIGHT = 0.15
#: 屏上候选的最小尺寸（小于此值基本是表情/图标，不是图片气泡）
_IMG_MIN_SIDE = 24

# ====================================================================
# P0-A：图片气泡几何定位常量（内容区背景差分割 + 比例 + 顺序）
# 背景差阈值/闭运算核/最小边长做成模块级常量，便于调参与单测。
# ====================================================================
#: 背景差阈值（absdiff 双向差 > 此值算前景；深/浅色模式均适用）
_SEG_BG_DIFF = 18
#: 闭运算核大小（填气泡内小孔，避免连通域碎裂）
_SEG_CLOSE_KERNEL = 25
#: 连通域最小边长（小于此值基本是头像/图标/表情，不是图片气泡）
_SEG_MIN_SIDE = 80
#: 比例筛选容差 |log(cand.aspect / target_aspect)| <= 此值（0.28 → 0.76–1.32）
ASPECT_TOL = 0.28
#: 比例并列距离：最接近的两个候选比例距离差 < 此值 → 视为并列，模板分裁决
_ASPECT_TIE = 0.02
#: 头像判定：正方形且边长 <= 此值、且贴左/右边缘
_AVATAR_MAX_SIDE = 140
_AVATAR_ASPECT_LO, _AVATAR_ASPECT_HI = 0.9, 1.1
_AVATAR_EDGE_MARGIN = 40          # 头像列贴边缘判定容差（px）
#: 极端比例（超出即非图片气泡，规则④）
_ASPECT_MAX, _ASPECT_MIN = 6.0, 0.15
#: 贴上下边缘判定容差（与 chat_parser 的 partial 约定一致）
_EDGE_MARGIN = 2
#: partial（被屏幕切断）块的最小宽度占比：贴顶/底且块宽 >= 0.85×屏宽才判
#: 被切断的消息（真机切断块是 (0,200,1080,188) 这种满宽形态）；窄块贴顶
#: （如正常消息恰好顶在内容区第一行）不算 partial，避免误杀。
_PARTIAL_MIN_WIDTH_RATIO = 0.85
#: OCR 文字重叠占比阈值（与 OCR 文字行重叠面积 / 块面积 > 此值 → 文字气泡）。
#: 2026-09-09 主 agent 12 张真实截图实测：图片块 0.000–0.085，文字气泡
#: 0.134–0.663，两者之间 0.085/0.134 有清晰空档 → 取 0.11 干净分开
#: （规格书 A.4 的 0.6 会把所有文字气泡都漏进来）。
_OCR_OVERLAP_MAX = 0.11
#: 文字气泡可伪装成图片的最低宽高比：多行长文本实测低至 1.96/2.13。
#: 目标比例 >= 此值时文字气泡形状与横图撞车 → 才启用 OCR 文字**硬过滤**；
#: 目标比例 < 此值（竖版/方形）→ 宽扁文字气泡已被比例筛掉，不硬过滤
#: （硬过滤会误杀"图里本身有大量文字"的图片，如 tong 方形表情包 ovl=0.268），
#: 文字重叠降级为多候选平局裁决；OCR 不可用时该区也保守放弃（宁缺毋滥）。
_TEXT_AMBIGUOUS_MIN = 1.4

#: 内容匹配的最小归一化长度（R4 P1：无下限时短 needle 会命中"包含它的更晚
#: 长消息"，实测 24% 指错消息）
_MIN_MATCH_LEN = 4
#: 归一化后完全相等时的最小长度（短消息如"早上好"仍要能精确命中）
_MIN_EXACT_LEN = 2
#: needle 是气泡文本子串时允许的长度差上限（相对 needle 长度）。
#: R4 P2 实测：needle「两周100h」命中长气泡「群友丁：两周100h」→ 误锚。
_SUBSTR_LEN_SLACK = 0.2
#: 气泡行高阈值系数（R4 P2：用 OCR 项 h 估行高，多行气泡不再被拆碎）
_LINE_H_FACTOR = 1.6


@dataclass
class LocateTarget:
    """DB 精确解析出的引用目标消息。"""
    wx_msg_id: int            # message.msgId（本机序号，会话内定位锚）
    msg_svr_id: int           # message.msgSvrId（服务端 ID，引用回链键）
    kind: str                 # normalize.py 的 kind（text/quote/image/...）
    exact_content: str        # DB 原文（群消息已拆前缀的正文）
    sender_display: str       # identity.display_name 解析的显示名
    create_time: int          # 服务端毫秒
    thumb_md5: str            # image 才有（imgPath 的 th_<md5>）
    msgs_from_bottom: int     # 该 talker 内 msgId 更大的消息条数
    est_screens: float        # msgs_from_bottom / msgs_per_screen
    is_send: int = 0          # 1=自己发的（屏上气泡靠右、且不渲染昵称行）
    is_group: bool = True     # 会话是否群聊。默认 True=保守：短文本要求 sender
                              # 佐证（旧行为）；私聊由 _row_to_target 置 False
    talker: str = ""          # 会话 talker（AgentDB 版填；连发图序号对齐用）
    thumb_path: str = ""      # AgentDB 落盘缩略图（相对 workspace，可空）
    img_idx: int = 0          # AgentDB 图片序号（image 才有；连发图对齐用）
    img_w: int = 0            # 原图宽（DB extra.w；0=未知 → 比例筛选退化）
    img_h: int = 0            # 原图高（DB extra.h；0=未知 → 比例筛选退化）
    seq: int = 0              # AgentDB 会话内序号（锚点滚动用；旧链路 0）
    ref_content: str = ""     # quote 类消息：被引原文（卡片渲染的是它而不是
                              # 新文本，屏幕匹配/搜索跳转都该优先用它）


class DbLocator:
    """DB 精确解析引用目标 + 定量滚动规划。

    依赖注入（全部只读）：
    - chatlog_conn: chatlog.db 连接（wxid_map / sessions 查 talker ↔ session）
    - identity:     IdentityBook（display_name 解析）
    - mirror_path_provider: callable -> str，返回当前 mirror.db 路径。
      镜像重同步会换文件，所以每次用都重新取，不缓存连接。
    """

    def __init__(self, chatlog_conn, identity,
                 mirror_path_provider: Callable[[], str],
                 msgs_per_screen: int = 7,
                 account_dir: str = DEFAULT_ACCOUNT_DIR):
        self._chatlog = chatlog_conn
        self._identity = identity
        self._mirror_path_provider = mirror_path_provider
        self._msgs_per_screen = max(1, int(msgs_per_screen))
        self._account_dir = account_dir

    # ---------------------------------------------------------------- 镜像连接
    def _open_mirror(self) -> Optional[sqlite3.Connection]:
        """每次新开 ro 连接（不缓存——镜像重同步会整体替换文件）。"""
        path = self._mirror_path_provider()
        if not path:
            return None
        try:
            return sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        except sqlite3.Error as e:
            log.warning("locate: 打开镜像失败 %s: %s", path, e)
            return None

    # ---------------------------------------------------------------- session <-> talker
    def _talker_for_session(self, session_name: str) -> Optional[str]:
        """wxid_map 反查 talker：sessions.name -> session_id -> wxid_map.wxid。"""
        row = self._chatlog.execute(
            "SELECT m.wxid FROM wxid_map m"
            " JOIN sessions s ON s.session_id = m.session_id"
            " WHERE s.name = ? ORDER BY m.updated_ts DESC LIMIT 1",
            (session_name,)).fetchone()
        if row:
            return row[0]
        # 兜底：session 名本身就是 talker（未走 ingest 建映射的边界）
        row = self._chatlog.execute(
            "SELECT wxid FROM wxid_map WHERE wxid = ? LIMIT 1",
            (session_name,)).fetchone()
        return row[0] if row else None

    # ---------------------------------------------------------------- 行 -> LocateTarget
    def _row_to_target(self, conn, talker: str, row) -> Optional[LocateTarget]:
        """message 行 -> LocateTarget（含 msgs_from_bottom 计数 + 显示名）。"""
        (msg_id, msg_svr_id, rtype, is_send, create_time, content,
         img_path) = row
        norm = normalize_row(msg_id, msg_svr_id, rtype, is_send, create_time,
                             talker, content, img_path)
        if norm["kind"] in ("skip",):
            return None
        sender_wxid = norm["sender_wxid"]
        exact = norm["text"] or norm["extra"].get("ref_content", "") or ""
        try:
            sender_display = self._identity.display_name(
                sender_wxid, chatroom=talker)
        except Exception:  # noqa: BLE001 -- identity 故障不应阻断定位
            sender_display = sender_wxid
        n_below = conn.execute(
            "SELECT COUNT(*) FROM message WHERE talker=? AND msgId>?",
            (talker, msg_id)).fetchone()[0]
        target = LocateTarget(
            wx_msg_id=msg_id,
            msg_svr_id=msg_svr_id or 0,
            kind=norm["kind"],
            exact_content=exact,
            sender_display=sender_display,
            create_time=create_time or 0,
            thumb_md5=norm["extra"].get("thumb_md5", ""),
            msgs_from_bottom=n_below,
            est_screens=n_below / self._msgs_per_screen,
            is_send=int(norm["is_send"]),
            is_group=bool(talker and talker.endswith("@chatroom")),
            img_w=int(norm["extra"].get("w") or 0),
            img_h=int(norm["extra"].get("h") or 0),
            ref_content=(norm["extra"].get("ref_content") or "")[:80]
            if norm["kind"] == "quote" else "",
        )
        return target

    @staticmethod
    def _content_matches(norm_text: str, needle: str,
                         min_len: int = _MIN_MATCH_LEN) -> bool:
        """双侧归一化后的内容匹配（R4 P1 修正）。

        规则：
        - 归一化后**完全相等**：len >= _MIN_EXACT_LEN(2) 即命中
          （短消息「早上好」「好的」仍能精确命中）；
        - **包含**匹配（双向）：两侧 norm 长度都必须 >= min_len(4)。
          无下限时短 needle 会命中"包含它的更晚长消息"——R4 实测 24% 指错
          （needle「臣妾和有太阳」命中了引用它的 msgId 77026）。
        """
        from ..msglog.message_log import normalize
        n = normalize(needle)
        c = normalize(norm_text)
        if not n or not c:
            return False
        if n == c:
            return len(n) >= _MIN_EXACT_LEN
        if len(n) < min_len or len(c) < min_len:
            return False
        return n in c or c in n

    def _log_hit(self, conn, talker, row, source: str):
        """命中行 -> LocateTarget + 统一日志（source 标注匹配来源）。"""
        target = self._row_to_target(conn, talker, row)
        if target is not None:
            log.info("locate: 命中 %s msgId=%s kind=%s bottom=%d (%.1f 屏)"
                     " via %s", talker, target.wx_msg_id, target.kind,
                     target.msgs_from_bottom, target.est_screens, source)
        return target

    # ---------------------------------------------------------------- 主入口
    def resolve_target(self, session_name: str,
                       match_text: str) -> Optional[LocateTarget]:
        """按内容指纹在 DB 精确解析引用目标（取该 talker 内最新一条命中）。

        步骤：
        1) wxid_map 查 talker（无 -> None）
        2) 镜像 ro 连接：该 talker 内按 msgId DESC 逐行 normalize，
           群消息先 split_sender 拆前缀再比正文；双侧归一化包含匹配
        3) msgs_from_bottom = count(msgId > target)
        4) sender_display = identity.display_name(sender, chatroom=talker)
        """
        talker = self._talker_for_session(session_name)
        if not talker:
            log.info("locate: session %r 无 wxid_map 映射，放弃 DB 定位",
                     session_name)
            return None
        conn = self._open_mirror()
        if conn is None:
            return None
        try:
            # msgId DESC：从最新往回找，第一条命中即"最新一条命中"
            rows = conn.execute(
                "SELECT msgId, msgSvrId, type, isSend, createTime, content,"
                "       imgPath FROM message WHERE talker=? AND isSend!=2"
                " ORDER BY msgId DESC", (talker,)).fetchall()
            parsed = []
            for row in rows:
                content = row[5] or ""
                _, body = split_sender(content, talker)
                norm = normalize_row(row[0], row[1], row[2], row[3], row[4],
                                     talker, content, row[6])
                parsed.append((row, body, norm))
            # ---- Pass 1：消息**自身内容**优先（与 needle 同源）----
            # R4 P1：旧实现把 ref_content 和正文并列，且扫描按 msgId DESC，
            # 于是"引用过目标消息的那条更晚的消息"必胜（实测 24% 指错）。
            # 这里先只比正文/title；raw XML 正文（quote/app 卡片）不比，
            # 否则会拿 XML 标签内容误命中。
            for row, body, norm in parsed:
                body_ok = body if (body and "<" not in body) else ""
                cands = [norm["text"], body_ok]
                if norm["kind"] == "image":
                    # 图片消息的指纹（缩略图 md5 / 原图 md5）也是合法匹配源：
                    # 决策层可能直接引用图片指纹（旧实现靠 raw XML 包含命中，
                    # 这里显式取 extra 字段，不再拿 XML 文本比）
                    cands += [norm["extra"].get("thumb_md5", ""),
                              norm["extra"].get("md5", "")]
                for c in cands:
                    if c and self._content_matches(c, match_text):
                        return self._log_hit(conn, talker, row, "自身内容")
            # ---- Pass 2：ref_content 兜底（仅在自身内容全未命中时）----
            # 语义：只有"引用了目标原文"的消息可退用（目标本身不在库里的
            # 边界场景）；命中点可能指向引用者而非原消息，故记 warning。
            for row, _body, norm in parsed:
                ref = norm["extra"].get("ref_content", "")
                if ref and self._content_matches(ref, match_text):
                    log.warning(
                        "locate: %s 自身内容未命中 %r，退用引用原文命中"
                        " msgId=%s（可能指向引用者而非原消息）",
                        talker, match_text[:40], row[0])
                    return self._log_hit(conn, talker, row, "引用原文")
            log.info("locate: %s 内无内容命中 %r", talker, match_text[:40])
            return None
        except sqlite3.Error as e:
            log.warning("locate: 镜像查询失败: %s", e)
            return None
        finally:
            conn.close()

    def resolve_quote_ref(self, talker: str,
                          ref_svrid: str) -> Optional[LocateTarget]:
        """引用链反向：按 msgSvrId 精确找原消息（§十四 99.8% 命中）。"""
        if not ref_svrid:
            return None
        conn = self._open_mirror()
        if conn is None:
            return None
        try:
            row = conn.execute(
                "SELECT msgId, msgSvrId, type, isSend, createTime, content,"
                "       imgPath FROM message"
                " WHERE talker=? AND msgSvrId=? LIMIT 1",
                (talker, ref_svrid)).fetchone()
            if row is None:
                log.info("locate: quote ref svrid=%s 在 %s 内未命中",
                         ref_svrid, talker)
                return None
            target = self._row_to_target(conn, talker, row)
            if target is not None:
                log.info("locate: quote ref 命中 %s msgId=%s kind=%s",
                         talker, target.wx_msg_id, target.kind)
            return target
        except sqlite3.Error as e:
            log.warning("locate: quote ref 查询失败: %s", e)
            return None
        finally:
            conn.close()

    # ---------------------------------------------------------------- 缩略图路径
    def thumb_device_path(self, thumb_md5: str) -> str:
        """§12 规则：image2/<md5[0:2]>/<md5[2:4]>/th_<md5> 设备绝对路径。"""
        md5 = (thumb_md5 or "").strip().lower()
        return (f"{DEVICE_ROOT}/{self._account_dir}/image2/"
                f"{md5[0:2]}/{md5[2:4]}/th_{md5}")

    def thumb_local_path(self, thumb_md5: str, workspace: str = "workspace",
                         talker: str = "", img_idx: int = 0) -> tuple:
        """缩略图本地落盘路径（AgentDB 约定，流程 C2 第一步）。

        落盘约定（agentdb.py harvest_thumbs 的产物，AGENTDB_DESIGN §4 附件段）：
            <workspace>/agentdb/thumbs/<talker>/<img_idx>_th_<md5>.jpg
        定位顺序：
        1) talker + img_idx 齐备 → 直接拼确定路径，存在即返回（免扫目录）；
        2) 否则在 thumbs 下按 `*_th_<md5>.jpg` 通配找（talker 给了就限定子目录，
           没给就递归全扫）——文件名里带 img_idx，命中即唯一；
        3) 本地没有 → 回退设备路径（locate.thumb_device_path，§十二规则），
           is_device=True。注意设备侧拉取须遵守三条铁律（root cp → pull），
           本函数只**返回路径**，不碰设备。

        参数:
            thumb_md5: message.imgPath 的 th_<md5> 指纹（大小写不敏感）
            workspace: workspace 根目录（默认 "workspace"，相对 cwd）
            talker:    可选 talker，缩小扫描范围（thumbs/<talker>/）
            img_idx:   可选 AgentDB img_idx，与 talker 一起走确定路径

        返回:
            (path, is_device)：
            - 本地命中 → (本地绝对路径, False)
            - 本地缺失 → (设备路径, True)（md5 为空时设备路径为 ""）
        """
        md5 = (thumb_md5 or "").strip().lower()
        if not md5:
            return ("", True)
        # 1) 确定路径（talker + img_idx 齐备时免扫目录）
        if talker and img_idx:
            p = os.path.join(workspace, "agentdb", "thumbs", talker,
                             f"{int(img_idx)}_th_{md5}.jpg")
            if os.path.isfile(p):
                return (os.path.abspath(p), False)
        # 2) 通配扫描（限定 talker 子目录或全扫）
        thumbs_root = os.path.join(workspace, "agentdb", "thumbs")
        hit = _find_local_thumb(thumbs_root, md5, talker)
        if hit:
            return (hit, False)
        # 3) 回退设备路径（§十二）
        log.info("locate: 缩略图 %s 本地无落盘，回退设备路径", md5[:12])
        return (self.thumb_device_path(md5), True)

    # ---------------------------------------------------------------- 图片气泡定位
    def _resolve_thumb_img(self, target, thumb_img=None, workspace="workspace"):
        """取目标缩略图（BGR ndarray）：
        优先用调用方给的 thumb_img/thumb_path（测试注入），否则按
        thumb_local_path 找 AgentDB 落盘件；落在设备上（is_device=True）时
        本模块**不碰设备** → 返回 None（调用方应先 harvest_thumbs 落盘）。
        """
        if thumb_img is not None:
            return _as_bgr(thumb_img)
        thumb_path = getattr(target, "thumb_path", "") or ""
        if thumb_path:
            for p in (thumb_path, os.path.join(workspace, thumb_path)):
                img = _imread_bgr(p)
                if img is not None:
                    return img
        md5 = (getattr(target, "thumb_md5", "") or "").strip().lower()
        if not md5:
            return None
        # talker/img_idx 齐备时走确定路径（AgentDB 落盘命名，免扫目录）
        local, is_device = self.thumb_local_path(
            md5, workspace=workspace,
            talker=getattr(target, "talker", "") or "",
            img_idx=int(getattr(target, "img_idx", 0) or 0))
        if is_device or not local:
            log.info("locate: 缩略图 %s 仅在设备侧（%s），需先 harvest_thumbs",
                     md5[:12], local or "-")
            return None
        return _imread_bgr(local)

    def _image_candidates(self, screen_img, ocr_items=None, slicer_fn=None):
        """屏上图片候选块：优先 slicer_fn（默认 chat_slicer.slice_chat 包装），
        切段异常时降级 OCR/头像锚点粗略切块（保守兜底）。"""
        if slicer_fn is None:
            slicer_fn = _default_slicer_fn(ocr_items)
        if slicer_fn is not None:
            try:
                sliced = slicer_fn(screen_img)
            except Exception:  # noqa: BLE001 — 切图失败不阻断，降级 OCR 兜底
                log.exception("locate: slicer_fn 异常，降级 OCR 兜底")
            else:
                # slicer 成功返回即**权威**：它说屏上没有图片段就是没有。
                # （若此时退回 OCR 兜底的"整屏一大块"，模板匹配会在整屏里
                #   找到目标图，从而误点——宁可放弃，不可误点。）
                return _thumb_candidates_from_slicer(sliced)
        return _thumb_candidates_from_ocr(ocr_items, screen_img)

    def _align_index(self, target, cands, k):
        """多图同屏序号对齐：k 显式给定优先；否则按 DB 连发图推导。

        DB 里同一 talker 连发的图片（msgId 相邻、间隔很短）在屏上 y 序与
        img_idx 序一致（AGENTDB_DESIGN C2-4）。目标在同批连发图里的序号 =
        该批中 msgId 小于目标的消息条数。无法确定（查库失败/批次只 1 条/
        序号越界）→ None（调用方退化为"取最高分"）。
        """
        if k is not None:
            try:
                k = int(k)
            except (TypeError, ValueError):
                return None
            return k if 0 <= k < len(cands) else None
        md5 = (getattr(target, "thumb_md5", "") or "").strip().lower()
        if not md5:
            return None
        conn = self._open_mirror()
        if conn is None:
            return None
        try:
            row = conn.execute(
                "SELECT talker, createTime FROM message WHERE msgId=? LIMIT 1",
                (target.wx_msg_id,)).fetchone()
            if row is None:
                return None
            talker, ctime = row[0], int(row[1] or 0)
            # 同批连发窗口：目标前后 30s 内、同 talker 的图片消息
            rows = conn.execute(
                "SELECT msgId, type, imgPath FROM message"
                " WHERE talker=? AND isSend!=2 AND createTime BETWEEN ? AND ?"
                " ORDER BY msgId", (talker, ctime - 30000, ctime + 30000))
            idx = 0
            for m_id, rtype, ipath in rows:
                norm = normalize_row(m_id, 0, rtype, 0, 0, talker, "", ipath)
                if norm["kind"] != "image":
                    continue
                if m_id == target.wx_msg_id:
                    return idx if 0 <= idx < len(cands) else None
                idx += 1
        except sqlite3.Error as e:
            log.warning("locate: 连发图序号推导失败: %s", e)
            return None
        finally:
            conn.close()
        return None

    def _match_image_candidates(self, tmpl, cands, screen_img):
        """双段匹配：色调直方图 L2 预过滤 → 多尺度模板匹配精排。

        第 1 段 L2 预过滤**只决定谁值得做昂贵的模板匹配**，不把候选从
        结果集里删掉——候选列表必须与屏上 y 序一一对应（多图同屏按序号
        对齐的基准），删项会让序号错位。被预过滤掉的候选给低分保底
        （不再做模板匹配），于是"明显不同的图"不会抢走最高分，序号也不丢。

        返回 {"by_y": [候选（屏上 y 序）], "ranked": [同项按 score 降序]}。
        每项 {cand, score, tmpl_score, hist_sim, hist_l2, prefiltered}。
        """
        scored = []
        for c in cands:
            x, y, w, h = c["rect"]
            H, W = screen_img.shape[:2]
            x0, y0 = max(0, x), max(0, y)
            x1, y1 = min(W, x + w), min(H, y + h)
            if x1 - x0 < _IMG_MIN_SIDE or y1 - y0 < _IMG_MIN_SIDE:
                continue
            patch = screen_img[y0:y1, x0:x1]
            scored.append({
                "cand": c,
                "hist_l2": _hist_l2(tmpl, patch),
                "hist_sim": _hist_hue_sim(tmpl, patch),
                "_patch": patch,
                "tmpl_score": 0.0,
                "score": 0.0,
                "prefiltered": False,
            })
        if not scored:
            return []
        # ---- 第 1 段：L2 预过滤（候选多时才启用；全被砍时退回全量）
        use_prefilter = len(scored) > _IMG_PREFILTER_MIN_CANDS
        if use_prefilter and not any(s["hist_l2"] <= _IMG_HIST_L2_MAX
                                     for s in scored):
            use_prefilter = False
            log.info("locate: 预过滤后无候选（L2 全超 %.2f），全量精排",
                     _IMG_HIST_L2_MAX)
        # ---- 第 2 段：多尺度模板匹配精排（只对通过预过滤的候选算）
        for s in scored:
            if use_prefilter and s["hist_l2"] > _IMG_HIST_L2_MAX:
                s["prefiltered"] = True
                s["score"] = (_IMG_HIST_WEIGHT * s["hist_sim"]) * 0.25
                continue
            ts = _template_score(tmpl, s["_patch"])
            s["tmpl_score"] = ts
            s["score"] = (_IMG_TEMPLATE_WEIGHT * ts
                          + _IMG_HIST_WEIGHT * s["hist_sim"])
        # by_y: 屏上 y 序（多图同屏序号对齐的基准，**绝不重排**）
        # ranked: 按分数降序（取最高分/判并列歧义用）
        by_y = list(scored)
        ranked = sorted(scored, key=lambda s: -s["score"])
        return {"by_y": by_y, "ranked": ranked}

    @staticmethod
    def _aspect_tol() -> float:
        """比例筛选容差：环境变量 WECHAT_IMG_ASPECT_TOL 可覆盖（默认 0.28）。"""
        raw = os.environ.get("WECHAT_IMG_ASPECT_TOL", "")
        try:
            v = float(raw)
        except (TypeError, ValueError):
            return ASPECT_TOL
        return v if v > 0 else ASPECT_TOL

    def locate_image_bubble(self, target, screen_img, ocr_items=None,
                            slicer_fn=None, k=None,
                            threshold: float = IMG_MATCH_THRESHOLD,
                            margin: float = IMG_AMBIGUITY_MARGIN,
                            thumb_img=None,
                            workspace: str = "workspace"):
        """流程 C2：屏上定位目标图片气泡（几何分割 + 比例 + 顺序）。

        P0-A 关键行为变更（2026-09-09）：
        - 主候选来自 `segment_content_blocks`（内容区背景差分割）而非 slicer
          （图片气泡无文字 → slicer 无 component → 旧实现根本不在候选里）；
        - 旧 slicer/OCR 候选只在分割为空时兜底（返回值带 `fallback=1`）；
        - 比例筛选后**恰好只剩 1 个候选 → 直接采用**（模板分绝不当门槛，
          只作日志/并列 tie-break，因真机实测正确气泡 tmpl 仅 0.397）。

        参数:
            target:     LocateTarget（用 thumb_md5 + img_w/img_h；可选
                       thumb_path 直接指定缩略图）
            screen_img: 屏幕截图（BGR ndarray / PIL.Image / 编码字节）
            ocr_items:  可选 OCR items（用于剔除与文字重叠的块）
            slicer_fn:  可注入切段函数（仅作兜底候选来源）
            k:          多图同屏时目标序号（0-based）；否则按 DB 连发图推导
            threshold:  比例未知退化路径的相似图歧义阈值（默认 0.72）
            margin:     并列歧义容差
            thumb_img:  可选，直接给缩略图（测试注入）
            workspace:  AgentDB workspace 根（缩略图落盘约定）

        返回:
            命中 → {"rect", "score", "method", "index", "tmpl_score",
                    "hist_l2", "aspect", "aspect_target", "candidates",
                    "picked_reason", "fallback"}
            未命中/歧义 → None
        """
        screen_img = _as_bgr(screen_img)
        if screen_img is None or getattr(screen_img, "size", 0) == 0:
            log.info("locate: locate_image_bubble 无有效截图")
            return None
        tmpl = self._resolve_thumb_img(target, thumb_img=thumb_img,
                                       workspace=workspace)
        if tmpl is None or tmpl.size == 0:
            log.info("locate: 目标 msgId=%s 无可用缩略图，无法做图片定位",
                     getattr(target, "wx_msg_id", "?"))
            return None

        aspect_known = (int(getattr(target, "img_w", 0) or 0) > 0
                        and int(getattr(target, "img_h", 0) or 0) > 0)
        target_aspect = (float(target.img_w) / float(target.img_h)
                         if aspect_known else 0.0)

        # ---- 主候选：内容区几何分割；旧 slicer/OCR 候选仅作兜底 ----
        fallback = 0
        cands = pick_media_blocks(segment_content_blocks(screen_img),
                                  ocr_items=ocr_items,
                                  target_aspect=target_aspect)
        if not cands:
            cands = self._image_candidates(screen_img, ocr_items, slicer_fn)
            fallback = 1
        if not cands:
            log.info("locate: 屏上无图片候选块（几何分割/slicer/OCR 均未命中）")
            return None

        if aspect_known:
            tol = self._aspect_tol()
            filtered = [c for c in cands
                        if abs(math.log(max(float(c["aspect"]), 1e-6)
                                        / target_aspect)) <= tol]
            if not filtered:
                log.info("locate: 比例全不匹配 target=%.3f tol=%.3f"
                         " 屏上候选比例=%s，放弃点开",
                         target_aspect, tol,
                         [round(float(c["aspect"]), 3) for c in cands])
                return None
            # 保守降级：OCR 不可用（ocr_items is None，非"跑完无字"）且目标
            # 比例落在文字气泡可伪装区（>= _TEXT_AMBIGUOUS_MIN）→ 比例筛选
            # 单独不够，多行长文本（1.96/2.13）会混进来 → 宁缺毋滥放弃。
            if (ocr_items is None
                    and target_aspect >= _TEXT_AMBIGUOUS_MIN):
                log.info("locate: OCR 不可用且目标比例 %.3f >= %.2f（文字气泡"
                         "可伪装区），比例筛选不足以区分 → 保守放弃（宁缺毋滥）",
                         target_aspect, _TEXT_AMBIGUOUS_MIN)
                return None
            hit = self._pick_by_aspect(filtered, cands, target, target_aspect,
                                       tmpl, screen_img, k, margin, ocr_items)
        else:
            log.info("locate: aspect_unknown=1（img_w/img_h 未知），"
                     "退化为顺序+模板分")
            hit = self._pick_by_template(cands, target, tmpl, screen_img,
                                         k, threshold, margin)
        if hit is None:
            return None
        rect = list(hit["cand"]["rect"])
        log.info("locate: 图片气泡命中 msgId=%s rect=%s score=%.3f"
                 " method=%s aspect=%.3f aspect_target=%.3f candidates=%d"
                 " picked_reason=%s (fallback=%d)",
                 getattr(target, "wx_msg_id", "?"), rect, hit["score"],
                 hit["method"], hit.get("aspect", 0.0),
                 hit.get("aspect_target", 0.0), hit.get("candidates", 0),
                 hit.get("picked_reason", ""), fallback)
        return {
            "rect": rect,
            "score": round(float(hit["score"]), 4),
            "method": hit["method"],
            "index": int(hit.get("index", 0)),
            "tmpl_score": round(float(hit.get("tmpl_score", 0.0)), 4),
            "hist_l2": round(float(hit.get("hist_l2", 0.0)), 4),
            "aspect": round(float(hit.get("aspect", 0.0)), 4),
            "aspect_target": round(float(hit.get("aspect_target", 0.0)), 4),
            "candidates": int(hit.get("candidates", 0)),
            "picked_reason": hit.get("picked_reason", ""),
            "fallback": int(fallback),
        }

    def _pick_by_template(self, cands, target, tmpl, screen_img, k,
                          threshold, margin):
        """比例未知的退化路径：沿用旧模板匹配 + 顺序 + 阈值/并列判定。"""
        m = self._match_image_candidates(tmpl, cands, screen_img)
        by_y, ranked = m["by_y"], m["ranked"]
        if not by_y:
            log.info("locate: 候选块均被尺寸淘汰")
            return None
        idx = self._align_index(target, by_y, k)
        if idx is not None:
            pick = by_y[idx]
            if pick["score"] < threshold:
                log.info("locate: 第 %d 个候选（y=%s）得分 %.3f < 阈值 %.2f，"
                         "放弃点开（相似图歧义）", idx, pick["cand"]["y"],
                         pick["score"], threshold)
                return None
            others = [s["score"] for i, s in enumerate(by_y) if i != idx]
            if others and pick["score"] - max(others) < margin:
                log.info("locate: 第 %d 个候选与其它候选分数并列"
                         "（%.3f vs %.3f），相似图歧义，放弃点开",
                         idx, pick["score"], max(others))
                return None
        else:
            pick = ranked[0]
            if pick["score"] < threshold:
                log.info("locate: 最高分 %.3f < 阈值 %.2f，放弃点开"
                         "（相似图歧义，宁缺毋滥）", pick["score"], threshold)
                return None
            if len(ranked) > 1 and \
                    pick["score"] - ranked[1]["score"] < margin:
                log.info("locate: 最高分并列（%.3f vs %.3f），相似图歧义，"
                         "放弃点开", pick["score"], ranked[1]["score"])
                return None
            idx = by_y.index(pick)
        return {
            "cand": pick["cand"],
            "score": pick["score"],
            "method": "thumb_template_multiscale+hist_l2",
            "index": int(idx),
            "tmpl_score": pick["tmpl_score"],
            "hist_l2": pick["hist_l2"],
            "aspect": float(pick["cand"].get("aspect", 0.0)),
            "aspect_target": 0.0,
            "candidates": len(cands),
            "picked_reason": "顺序+模板分（比例未知）",
        }

    def _pick_by_aspect(self, filtered, cands, target, target_aspect, tmpl,
                        screen_img, k, margin, ocr_items=None):
        """比例已知的选择：唯一候选直取 → 顺序对齐 → 比例最接近 → 并列裁决。

        模板分**绝不当门槛**（真机实测正确气泡 tmpl 仅 0.397）：唯一候选
        直接采用；多个候选时优先比例最接近，比例距离并列（差 < _ASPECT_TIE）
        才裁决；仍并列返回 None（宁缺毋滥）。

        并列裁决：竖版/方形目标（target_aspect < _TEXT_AMBIGUOUS_MIN）优先
        用**文字重叠更低**者（更像图）；宽扁目标文字块已被硬过滤，仍用模板分。
        """
        # 唯一候选 → 直接采用（P0-A 关键行为变更）
        if len(filtered) == 1:
            c = filtered[0]
            return self._aspect_pick(c, cands, target_aspect, tmpl,
                                     screen_img, "唯一比例候选",
                                     cands.index(c))
        # 顺序：k 显式给定 / DB 连发图推导（在比例过滤后的 y 序里取）
        idx = self._align_index(target, filtered, k)
        if idx is not None:
            c = filtered[idx]
            return self._aspect_pick(c, cands, target_aspect, tmpl,
                                     screen_img, "顺序对齐 idx=%d" % idx,
                                     cands.index(c))
        # 比例最接近
        best = min(filtered,
                   key=lambda c: abs(math.log(c["aspect"] / target_aspect)))
        best_d = abs(math.log(best["aspect"] / target_aspect))
        ties = [c for c in filtered
                if abs(abs(math.log(c["aspect"] / target_aspect)) - best_d)
                < _ASPECT_TIE]
        if len(ties) > 1:
            reason = "比例并列→模板分 tie-break"
            # 竖版/方形目标：文字重叠降级为平局裁决（更低 = 更像图）
            if ocr_items is not None and target_aspect < _TEXT_AMBIGUOUS_MIN:
                min_ovl = min(_ocr_overlap_ratio(c["rect"], ocr_items)
                              for c in ties)
                narrowed = [c for c in ties
                            if abs(_ocr_overlap_ratio(c["rect"], ocr_items)
                                   - min_ovl) < 1e-6]
                if len(narrowed) == 1:
                    best = narrowed[0]
                    hit = self._aspect_pick(best, cands, target_aspect, tmpl,
                                            screen_img,
                                            "比例并列→文字重叠 tie-break",
                                            cands.index(best))
                    return hit
                ties = narrowed
                reason = "比例并列→文字重叠+模板分 tie-break"
            scored = []
            for c in ties:
                patch = _patch_of(screen_img, c["rect"])
                ts = _template_score(tmpl, patch) if patch is not None \
                    else 0.0
                scored.append((ts, c))
            scored.sort(key=lambda t: -t[0])
            if len(scored) > 1 and scored[0][0] - scored[1][0] < margin:
                log.info("locate: 比例并列且模板分并列（%.3f vs %.3f），"
                         "放弃点开（宁缺毋滥）", scored[0][0], scored[1][0])
                return None
            best, ts = scored[0][1], scored[0][0]
            hit = self._aspect_pick(best, cands, target_aspect, tmpl,
                                    screen_img, reason, cands.index(best))
            hit["tmpl_score"] = ts
            hit["score"] = float(ts)
            return hit
        return self._aspect_pick(best, cands, target_aspect, tmpl, screen_img,
                                 "比例最接近", cands.index(best))

    @staticmethod
    def _aspect_pick(c, cands, target_aspect, tmpl, screen_img, reason,
                     index):
        """比例已知路径的命中结果构造（模板分只作日志信号）。"""
        patch = _patch_of(screen_img, c["rect"])
        ts = _template_score(tmpl, patch) if patch is not None else 0.0
        hist = _hist_l2(tmpl, patch) if patch is not None else 1.0
        return {
            "cand": c,
            "score": float(ts),
            "method": "geom_aspect_order",
            "index": int(index),
            "tmpl_score": float(ts),
            "hist_l2": float(hist),
            "aspect": float(c["aspect"]),
            "aspect_target": float(target_aspect),
            "candidates": len(cands),
            "picked_reason": reason,
        }

    def make_tap_fn(self, target, tools,
                    slicer_fn=None, k=None,
                    threshold: float = IMG_MATCH_THRESHOLD,
                    workspace: str = "workspace",
                    ocr_items=None):
        """返回可给 ImageFetcher.fetch(tap_fn=...) 的点开函数。

        流程（每次调用都重新截图，绝不缓存坐标——滚动/新消息会改变布局）：
        截图（tools.dev.capture_bytes）→ locate_image_bubble →
        命中 → tools.dev.tap_rect(Rect(rect))（随机落点）→ True
        未命中/无工具 → False（上层据此报"屏上未定位到目标图片"）。

        P0-A（2026-09-09）：生产路径没有 OCR，导致旧 slicer 依赖的 component
        根本不存在（图片气泡无文字）。这里在 `slicer_fn is None` 且
        `ocr_items is None` 时**懒加载跑一次 OCR**，把 ocr_items 和带 OCR 的
        slicer_fn 一起传给 locate_image_bubble（OCR 失败/慢不得抛异常）。
        """
        dev = getattr(tools, "dev", None)

        def tap_fn(wx_msg_id=None):  # noqa: ARG001 — 兼容 fetch(tap_fn(外参))
            if dev is None:
                log.warning("locate: make_tap_fn 无 tools.dev，无法点开")
                return False
            # 进会话后页面可能还在渲染（消息列表/气泡逐步画出），此时截图会让
            # OCR 读不到文字 → 文字气泡混进候选 → 误点。实测 2026-09-09：刚进
            # 示例群J就截图，比例不匹配的宽扁文字气泡被当成目标点开。故未命中时
            # **等一拍再重试一次**（一次定位 ~3s，代价可接受；仍不命中即放弃）。
            hit = None
            for attempt in range(2):
                if attempt:
                    wait = getattr(dev, "wait_random", None)
                    if callable(wait):
                        wait(700, 1200)
                    else:
                        time.sleep(0.9)
                    log.info("locate: 首次未命中，等页面稳定后重试一次")
                try:
                    shot = dev.capture_bytes()
                except Exception:  # noqa: BLE001
                    log.exception("locate: 截图失败，无法定位图片气泡")
                    return False
                local_slicer = slicer_fn
                local_ocr = ocr_items
                if local_slicer is None and local_ocr is None:
                    local_ocr = self._lazy_ocr(shot)
                    if local_ocr:
                        local_slicer = _default_slicer_fn(local_ocr)
                hit = self.locate_image_bubble(
                    target, shot, ocr_items=local_ocr, slicer_fn=local_slicer,
                    k=k, threshold=threshold, workspace=workspace)
                if hit:
                    break
            if not hit:
                return False
            rect = hit["rect"]
            try:
                from ..ports.android.device.random_touch import Rect
                r = Rect(int(rect[0]), int(rect[1]),
                         int(rect[2]), int(rect[3]))
                if hasattr(dev, "tap_rect"):
                    dev.tap_rect(r)
                else:
                    cx, cy = r.center
                    dev.tap(int(cx), int(cy))
            except Exception:  # noqa: BLE001
                log.exception("locate: 点开图片气泡失败 rect=%s", rect)
                return False
            log.info("locate: 已点开图片气泡 msgId=%s rect=%s score=%.3f",
                     getattr(target, "wx_msg_id", "?"), rect, hit["score"])
            # 给调用方（ImageViewService）留"真的点开过"的痕迹：点开后手机停在
            # 图片查看器，必须退回聊天页，否则下一轮采集/截图看到的都是查看器。
            tap_fn.tapped = True
            return True

        tap_fn.tapped = False
        return tap_fn

    @staticmethod
    def _lazy_ocr(screen_img):
        """懒加载跑一次 OCR（生产路径无 OCR 时用）；失败/慢不阻断主流程。

        成功 → 返回 OCR items（可能为空列表 = 跑完无字）；
        失败（无 rapidocr / 超时 / import 失败）→ 返回 **None**，让
        locate_image_bubble 走"OCR 不可用"的保守降级路径（宁缺毋滥）。
        """
        try:
            from ..ports.android.perception.ocr_engine import run_ocr
            return run_ocr(screen_img) or []
        except Exception:  # noqa: BLE001 — OCR 失败不阻断，继续无 OCR 保守路径
            log.info("locate: 懒加载 OCR 失败，继续无 OCR 保守路径", exc_info=True)
            return None

    # ---------------------------------------------------------------- 滚动规划
    def plan_scroll(self, target: LocateTarget) -> tuple:
        """[DEPRECATED] 定量预滚已被 OCR 逐屏弱匹配迭代替代（AGENTDB_DESIGN 块二 B2）。

        保留本方法仅为兼容旧调用方/测试；新流程应使用模块级
        weak_match / sender_match / match_bubbles 做逐屏判定。

        旧语义：进会话停在底部 -> 目标几乎必然在上方。
        msgs_from_bottom <= 5 -> ("current", 0)（当前屏底部区域，直接找）
        否则 -> ("above", ceil(est_screens)+1)，cap 8 屏
        """
        if target.msgs_from_bottom <= 5:
            return ("current", 0)
        screens = int(math.ceil(target.est_screens)) + 1
        return ("above", min(screens, 8))

# ====================================================================
# AgentDB 版引用定位（dbchain 主链路；W5 联调：main.py 期望 locate.AgentDBLocator）
#
# 为什么需要它：生产 dbchain 装配不写 chatlog（chatlog_conn=None），而
# DbLocator 依赖 chatlog.wxid_map 反查 talker ⇒ 引用定位永远降级到旧 OCR。
# AgentDBLocator 直接查 AgentDB 的 sessions/messages（唯一事实源）。
#
# 与 DbLocator 的关系：**继承**它（图片气泡定位 locate_image_bubble /
# make_tap_fn / thumb_local_path 全部复用，不重复实现），只替换"目标解析"
# 与"连发图序号对齐"两个数据源相关的方法。
# ====================================================================

#: messages 表解析目标需要的列（sqlite3.Row 只能按下标取已 SELECT 的列）
_ADB_MSG_COLS = (
    "SELECT id, seq, wx_msg_id, msg_svr_id, ts, sender_wxid,"
    " sender_group_nick, sender_nickname, sender_remark, is_mine,"
    " kind, text, extra_json, img_idx, thumb_path, full_path,"
    " fetch_status")


def _json_or_empty(raw) -> dict:
    """extra_json → dict（坏 JSON 当空 dict，不让脏数据打断定位）。"""
    import json as _json
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        v = _json.loads(raw)
        return v if isinstance(v, dict) else {}
    except (ValueError, TypeError):
        return {}


class AgentDBLocator(DbLocator):
    """AgentDB 版引用定位（不依赖 chatlog 双写）。

    构造（与 main.py 的两种探测签名都兼容）：
        AgentDBLocator(agentdb=…, identity=…)
        AgentDBLocator(agentdb, identity)
        AgentDBLocator(agentdb, identity, mirror_path_provider,
                       msgs_per_screen=7, account_dir=DEFAULT_ACCOUNT_DIR)

    - agentdb: `agentdb.AgentDB` 实例（复用其 .conn，同进程 ETL 写入立刻
      可见）或 agentdb 数据库路径字符串（每次查询开 ro 连接）
    - identity: IdentityBook（显示名兜底；正常走行内发送者快照）
    - mirror_path_provider: 仅为兼容签名保留，本类不读镜像

    目标解析语义与 DbLocator 一致（含 R4 P1 修正）：
    1) 内容匹配长度下限（包含匹配双侧 norm ≥4；归一化完全相等 ≥2）；
    2) **自身内容优先**：先比 text（image 另比 thumb_md5/md5），全未命中
       才退用 extra.ref_content（引用链兜底）；
    3) 不覆盖决策层原始 match_text（由 bundle_sender 侧保证）。
    """

    def __init__(self, agentdb, identity, mirror_path_provider=None,
                 msgs_per_screen: int = 7,
                 account_dir: str = DEFAULT_ACCOUNT_DIR):
        super().__init__(None, identity,
                         mirror_path_provider or (lambda: ""),
                         msgs_per_screen=msgs_per_screen,
                         account_dir=account_dir)
        self._agentdb = agentdb
        self._agentdb_path = agentdb if isinstance(agentdb, str) else ""
        self._agentdb_conn = getattr(agentdb, "conn", None)

    # ---------------------------------------------------------------- 只读查询
    def _rows(self, sql: str, params=()) -> list:
        """只读查询 AgentDB：优先复用实例连接，否则按路径开 ro 连接。

        异常一律吞掉返回 []（定位失败不应阻断旧链路，与 DbLocator 同约定）。
        """
        conn = self._agentdb_conn
        close = False
        if conn is None:
            path = self._agentdb_path
            if not path:
                log.warning("locate: AgentDBLocator 无可用连接/路径")
                return []
            try:
                conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
                conn.row_factory = sqlite3.Row
                close = True
            except sqlite3.Error as e:
                log.warning("locate: 打开 AgentDB 失败 %s: %s", path, e)
                return []
        try:
            return conn.execute(sql, params).fetchall()
        except sqlite3.Error as e:
            log.warning("locate: AgentDB 查询失败: %s", e)
            return []
        finally:
            if close:
                conn.close()

    # ---------------------------------------------------------------- 会话 → talker
    def _talker_for_session(self, session_name: str) -> Optional[str]:
        """sessions.name → talker（决策层给的是显示名）。

        同名多会话（两个好友同名/群改名撞名）无法唯一确定 → 取最近活跃
        （msg_cursor 最大）并记 warning；再兜底把入参本身当 talker。
        """
        name = (session_name or "").strip()
        if not name:
            return None
        rows = self._rows(
            "SELECT talker, name, msg_cursor FROM sessions WHERE name=?"
            " ORDER BY msg_cursor DESC", (name,))
        if rows:
            if len(rows) > 1:
                log.warning("locate: 会话名 %r 对应 %d 个 talker，取最近活跃 %s",
                            name, len(rows), rows[0]["talker"])
            return rows[0]["talker"]
        rows = self._rows("SELECT talker FROM sessions WHERE talker=?",
                          (name,))
        return rows[0]["talker"] if rows else None

    def _session_is_group(self, talker: str) -> bool:
        rows = self._rows("SELECT kind FROM sessions WHERE talker=?",
                          (talker,))
        kind = (rows[0]["kind"] or "") if rows else ""
        return kind == "chatroom" or bool(talker
                                          and talker.endswith("@chatroom"))

    # ---------------------------------------------------------------- 行 → LocateTarget
    def _adb_target(self, talker: str, row) -> Optional[LocateTarget]:
        """AgentDB messages 行 → LocateTarget（含 AgentDB 专属字段）。"""
        extra = _json_or_empty(row["extra_json"])
        text = row["text"] or ""
        exact = text or extra.get("ref_content", "") or ""
        wxid = row["sender_wxid"] or ""
        # 发送者显示名：行内快照优先（同名不同 wxid 也不会串）
        display = (row["sender_group_nick"] or row["sender_remark"]
                   or row["sender_nickname"] or wxid)
        if not display and self._identity is not None:
            try:
                display = self._identity.display_name(wxid, chatroom=talker)
            except Exception:  # noqa: BLE001 — identity 故障不阻断定位
                display = wxid
        below = self._rows(
            "SELECT COUNT(*) AS n FROM messages WHERE talker=? AND seq>?",
            (talker, row["seq"]))
        n_below = int(below[0]["n"]) if below else 0
        return LocateTarget(
            wx_msg_id=int(row["wx_msg_id"] or 0),
            msg_svr_id=int(row["msg_svr_id"] or 0),
            kind=row["kind"] or "",
            exact_content=exact,
            sender_display=display,
            create_time=int(row["ts"] or 0),
            thumb_md5=(extra.get("thumb_md5") or "").strip().lower(),
            msgs_from_bottom=n_below,
            est_screens=n_below / self._msgs_per_screen,
            is_send=1 if row["is_mine"] else 0,
            is_group=self._session_is_group(talker),
            talker=talker,
            thumb_path=row["thumb_path"] or "",
            img_idx=int(row["img_idx"] or 0),
            img_w=int(extra.get("w") or 0),
            img_h=int(extra.get("h") or 0),
            seq=int(row["seq"] or 0),
        )

    def _log_adb_hit(self, talker: str, row, source: str):
        target = self._adb_target(talker, row)
        if target is not None:
            log.info("locate: 命中(AgentDB) %s wx_msg_id=%s kind=%s bottom=%d"
                     " (%.1f 屏) via %s", talker, target.wx_msg_id,
                     target.kind, target.msgs_from_bottom,
                     target.est_screens, source)
        return target

    # ---------------------------------------------------------------- 主入口
    def resolve_target(self, session_name: str,
                       match_text: str) -> Optional[LocateTarget]:
        """按内容指纹在 AgentDB 精确解析引用目标（取该 talker 内最新一条）。

        两段扫描（与 DbLocator 同语义，数据源换成 AgentDB messages）：
        Pass 1 自身内容（text / image 指纹）→ Pass 2 extra.ref_content 兜底。
        """
        talker = self._talker_for_session(session_name)
        if not talker:
            log.info("locate: 会话 %r 不在 AgentDB sessions 中，放弃定位",
                     session_name)
            return None
        rows = self._rows(_ADB_MSG_COLS +
                          " FROM messages WHERE talker=?"
                          " ORDER BY seq DESC", (talker,))
        # ---- Pass 1：消息自身内容优先 ----
        for row in rows:
            extra = _json_or_empty(row["extra_json"])
            cands = [row["text"] or ""]
            if (row["kind"] or "") == "image":
                cands += [extra.get("thumb_md5", ""), extra.get("md5", "")]
            if any(c and self._content_matches(c, match_text) for c in cands):
                return self._log_adb_hit(talker, row, "自身内容")
        # ---- Pass 2：ref_content 兜底（目标自身不在库时才走到这里）----
        for row in rows:
            ref = _json_or_empty(row["extra_json"]).get("ref_content", "")
            if ref and self._content_matches(ref, match_text):
                log.warning("locate: %s 自身内容未命中 %r，退用引用原文命中"
                            " wx_msg_id=%s（可能指向引用者而非原消息）",
                            talker, match_text[:40], row["wx_msg_id"])
                return self._log_adb_hit(talker, row, "引用原文")
        log.info("locate: %s 内无内容命中 %r", talker, match_text[:40])
        return None

    def recent_rows(self, session_name: str, limit: int = 200
                    ) -> List[Dict[str, Any]]:
        """该会话最近 limit 条消息 → [{"seq","text","sender","is_mine"}]（seq 升序）。

        供引用定位的"屏上锚点"用：把 OCR 到的气泡锚回 DB，才能按 seq 距离
        算滚动量（anchor_rows / plan_anchor_scroll）。查不到返回 []。
        """
        talker = self._talker_for_session(session_name)
        if not talker:
            return []
        rows = self._rows(
            "SELECT seq, text, sender_wxid, sender_group_nick,"
            " sender_remark, sender_nickname, is_mine FROM messages"
            " WHERE talker=? ORDER BY seq DESC LIMIT ?", (talker, int(limit)))
        out = []
        for r in reversed(rows):           # 恢复 seq 升序
            who = (r["sender_group_nick"] or r["sender_remark"]
                   or r["sender_nickname"] or r["sender_wxid"] or "")
            out.append({"seq": int(r["seq"]), "text": r["text"] or "",
                        "sender": who, "is_mine": int(r["is_mine"] or 0)})
        return out

    def rows_near(self, session_name: str, seq: int, before: int = 300,
                  after: int = 60) -> List[Dict[str, Any]]:
        """目标 seq 附近的 DB 行（锚点池）——比"最近 N 条"更准。

        引用定位是从底部往上找目标：目标可能在几十屏之前，固定取"最近 200
        条"会锚不到正在浏览的那一屏（2026-09-09 实测：09-01 的截图配
        "最近 3000 条"池子一条都锚不上，因为池子只到 09-08）。这里按目标
        seq 前后取窗口，保证滚动路径上的每一屏都有锚点可比。
        """
        talker = self._talker_for_session(session_name)
        if not talker:
            return []
        try:
            lo = int(seq) - int(before)
            hi = int(seq) + int(after)
        except (TypeError, ValueError):
            return []
        rows = self._rows(
            "SELECT seq, text, sender_wxid, sender_group_nick,"
            " sender_remark, sender_nickname, is_mine FROM messages"
            " WHERE talker=? AND seq>=? AND seq<=? ORDER BY seq",
            (talker, max(1, lo), hi))
        out = []
        for r in rows:
            who = (r["sender_group_nick"] or r["sender_remark"]
                   or r["sender_nickname"] or r["sender_wxid"] or "")
            out.append({"seq": int(r["seq"]), "text": r["text"] or "",
                        "sender": who, "is_mine": int(r["is_mine"] or 0)})
        return out

    def resolve_quote_ref(self, talker: str,
                          ref_svrid) -> Optional[LocateTarget]:
        """引用链反向：按 msgSvrId 精确找原消息（§十四 99.8% 命中）。

        talker 既接受 talker 本身，也接受会话显示名（先按 sessions.name 反查）。
        """
        if not ref_svrid:
            return None
        try:
            svrid = int(ref_svrid)
        except (TypeError, ValueError):
            return None
        tk = self._talker_for_session(talker) or talker
        rows = self._rows(_ADB_MSG_COLS +
                          " FROM messages WHERE talker=? AND msg_svr_id=?"
                          " ORDER BY seq LIMIT 1", (tk, svrid))
        if not rows:
            log.info("locate: quote ref svrid=%s 在 %s 内未命中",
                     ref_svrid, tk)
            return None
        return self._log_adb_hit(tk, rows[0], "quote-ref")

    # ---------------------------------------------------------------- 连发图序号对齐
    def _align_index(self, target, cands, k):
        """多图同屏序号对齐（AgentDB 版：用 seq 判"严格连续"的连发图）。

        AgentDB 的 seq 是会话内连续序号，图片消息连续出现即"连发图"；
        目标在同批里的序号 = 它之前**连续**图片消息的条数（seq 严格相邻）。
        无 talker/img_idx 锚（老数据/非图片目标）→ None，调用方退最高分。
        """
        if k is not None:
            try:
                k = int(k)
            except (TypeError, ValueError):
                return None
            return k if 0 <= k < len(cands) else None
        talker = getattr(target, "talker", "") or ""
        if not talker or not int(getattr(target, "img_idx", 0) or 0):
            return None
        rows = self._rows(
            "SELECT seq FROM messages WHERE talker=? AND wx_msg_id=?",
            (talker, int(getattr(target, "wx_msg_id", 0) or 0)))
        if not rows:
            return None
        seq = int(rows[0]["seq"] or 0)
        prev = self._rows(
            "SELECT seq, kind FROM messages WHERE talker=? AND seq<?"
            " ORDER BY seq DESC LIMIT 16", (talker, seq))
        idx = 0
        for r in prev:
            if (r["kind"] or "") == "image":
                idx += 1
            else:
                break        # 中间夹了非图片消息 → 不是同一批连发
        return idx if 0 <= idx < len(cands) else None


# ====================================================================
# B2: OCR 逐屏弱匹配迭代（AGENTDB_DESIGN.md 块二流程 B）
#
# 设计要点：
# - 双侧 message_log.normalize()（全角→半角、OCR 易混字符 fold、去空白）
# - 长 needle（norm ≥ 12 字）：difflib ratio ≥ 0.75 或 needle 前半/后半段
#   任一整体包含于 ocr_text → 命中（OCR 折行/截断时半段仍稳）
# - 短 needle（4–11 字）：ratio ≥ 0.85（阈值更严，防"？""好的"误锚）
# - norm < 4 字：不判（太短，调用方必须叠 sender_match）
# - 长 needle（>40 字）：先截前 40 字再按上述判（OCR 折行前部最稳）
# ====================================================================

#: 长 needle 阈值下限（norm 字数）
_LONG_NEEDLE_MIN = 12
#: 长 needle ratio 阈值
_LONG_RATIO = 0.75
#: 短 needle ratio 阈值
_SHORT_RATIO = 0.85
#: 超长 needle 截断长度（OCR 折行前部最稳）
_NEEDLE_CAP = 40
#: sender 匹配 ratio 阈值
_SENDER_RATIO = 0.8


def _norm(text: str) -> str:
    """message_log.normalize 的延迟导入包装（避免模块级循环依赖）。"""
    from ..msglog.message_log import normalize
    return normalize(text or "")


def _halves(needle: str) -> List[str]:
    """needle 对半切，返回 [前半, 后半]（奇数长度前半多一字）。"""
    mid = (len(needle) + 1) // 2
    return [needle[:mid], needle[mid:]]


def _substr_hit(n: str, o: str, slack: float = _SUBSTR_LEN_SLACK) -> bool:
    """n 是 o 的子串，且长度差 <= slack（相对 needle 长度）。

    R4 P2 实测：needle「两周100h」(7 字) 命中长气泡「群友丁：两周100h」
    （归一化后 12 字，长度差 71%）→ match_bubbles 自下而上取第一个命中 →
    错锚到更晚的那条消息。长度差过大时本规则不成立，改由 sender 佐证。
    """
    if not n or not o or n not in o:
        return False
    return (len(o) - len(n)) / float(len(n)) <= slack


def weak_match(ocr_text: str, needle: str) -> bool:
    """OCR 文本与目标文本的弱匹配（B2 核心判定）。

    参数:
        ocr_text: 屏上 OCR 出的文本（气泡拼接后）
        needle:   DB 原文（target.exact_content）

    返回:
        True = 弱匹配命中（OCR 与 needle 大概率是同一条消息）

    规则（AGENTDB_DESIGN 块二 B2 + E1 实测校准）:
        0. needle 整体包含于 ocr_text → True（E1：命中率 50.6%→90.0%）
        1. 双侧 normalize()
        2. norm(needle) < 4 → 不判（太短，调用方必须叠 sender_match）
        3. norm ≥ 12 字：difflib.SequenceMatcher.ratio ≥ 0.75
           或 needle 前半段/后半段（对半切）任一整体包含于 ocr_text → True
        4. 4–11 字：ratio ≥ 0.85
        5. 长 needle（>40 字）：先截前 40 字再按上述判（OCR 折行前部最稳）
    """
    n = _norm(needle)
    o = _norm(ocr_text)
    if not n or not o:
        return False
    if len(n) > _NEEDLE_CAP:
        n = n[:_NEEDLE_CAP]
    if len(n) < 4:
        # 太短不判——调用方必须叠 sender_match 防误锚
        return False
    # E1 离线评估（500 正样本真实裁图 OCR）：加 needle 整体包含规则后
    # 命中率 50.6%→90.0%、误锚率仍 0%。短文误锚由 match_bubbles 的
    # <12 字强制叠 sender_match 守卫兜底。
    if len(n) >= 4 and _substr_hit(n, o):
        # R4 P2：needle 是更长文本的子串时（长度差 >20%）不算命中，
        # 由 match_bubbles 叠 sender 佐证再认（防"更晚的长消息包含短文本"误锚）
        return True
    if len(n) >= _LONG_NEEDLE_MIN:
        # 长文本：ratio 阈值放宽 + 半段包含兜底
        if difflib.SequenceMatcher(None, n, o).ratio() >= _LONG_RATIO:
            return True
        for half in _halves(n):
            if len(half) >= 4 and half in o:
                return True
        return False
    # 短文本：阈值更严
    return difflib.SequenceMatcher(None, n, o).ratio() >= _SHORT_RATIO


def sender_match(ocr_nick: str, sender_display: str) -> bool:
    """屏上 OCR 昵称与 DB 发送者显示名的弱匹配。

    同款弱匹配逻辑（阈值 0.8）；任一方 normalize 后包含另一方也算命中
    （群昵称被截断常见，如"爱丽丝(Alice)" vs "爱丽丝"）。
    """
    ns = _norm(sender_display)
    no = _norm(ocr_nick)
    if not ns or not no:
        return False
    if ns in no or no in ns:
        return True
    return difflib.SequenceMatcher(None, ns, no).ratio() >= _SENDER_RATIO


def _item_cxy(it: Dict[str, Any]) -> tuple:
    """兼容 run_ocr 格式 (cx/cy) 与样本 .ocr.json 格式 (center/bbox)。

    与 quote_reply._item_cxy 同款（不 import 以避免跨层依赖）。
    """
    if "cx" in it and "cy" in it:
        return float(it["cx"]), float(it["cy"])
    if "center" in it:
        c = it["center"]
        return float(c["x"]), float(c["y"])
    b = it.get("bbox") or {}
    return float(b.get("x", 0) + b.get("w", 0) / 2), \
        float(b.get("y", 0) + b.get("h", 0) / 2)


def _cluster_bubbles(ocr_items: List[Dict[str, Any]],
                     line_gap_ratio: float = 0.6
                     ) -> List[Dict[str, Any]]:
    """OCR items 按 y 聚类成气泡（相邻行 |dy| < 行高阈值 拼为一个气泡）。

    聚类规则:
        - 按 cy 升序排序后顺序扫描
        - 相邻两项 |dy| < 行高阈值 → 同一气泡
        - 行高阈值 = 该项文本长度估算行高 × line_gap_ratio
          （微信聊天气泡行高约 48–64px，OCR 项高度不直接可用，
           用相邻项间距的中位数估算更稳；简单起见用固定阈值 +
           文本长度比例）
        - 允许 ±1 行粘连：阈值稍宽，折行/多行气泡自然聚合

    返回:
        [{text, cx, cy, x0, y0, x1, y1, items, sender_candidates}]
        按 cy 升序（屏上自上而下）。
    """
    if not ocr_items:
        return []
    # 过滤无文本项
    items = [(it, _item_cxy(it)) for it in ocr_items
             if (it.get("text") or "").strip()]
    if not items:
        return []
    items.sort(key=lambda t: t[1][1])  # 按 cy 升序

    # ---- 行高估计（R4 P2 修正）----
    # 真 OCR 的 items 自带 h（文字行框高，~40-50px）；同一视觉行被切成多个
    # OCR 项时它们的 cy 差只有 0.6–1.2px，旧算法取"相邻 cy 最小差 × 1.8"
    # → 阈值恒等于 50px 下限（实测 37/37 屏），多行气泡被拆碎、±1 邻行会
    # 取到标题栏/时间行。有 h 就用 h 的中位数估行高。
    hs = [float(it["h"]) for it, _ in items
          if isinstance(it.get("h"), (int, float))
          and 8.0 <= float(it["h"]) <= 200.0]
    if len(hs) >= max(1, (len(items) + 1) // 2):
        base_h = sorted(hs)[len(hs) // 2]
        # 阈值 = 行高 × 1.6（容忍 1.5 倍行距的多行气泡，又不会跨气泡粘连）
        line_thresh = max(base_h * _LINE_H_FACTOR, 50.0)
    else:
        # 兼容无 h 的 OCR 源（样本 .ocr.json / 老测试替身）：保持旧算法
        dys = [items[i + 1][1][1] - items[i][1][1]
               for i in range(len(items) - 1)]
        dys = [d for d in dys if 0 < d <= 120]  # 过滤异常大间隔
        base_dy = min(dys) if dys else 55.0
        line_thresh = max(base_dy * 1.8, 50.0)

    bubbles = []
    cur_items = [items[0]]
    cur_y0 = items[0][1][1]
    cur_y1 = items[0][1][1]

    for it, (cx, cy) in items[1:]:
        if cy - cur_y1 <= line_thresh:
            # 同一气泡（相邻行粘连）
            cur_items.append((it, (cx, cy)))
            cur_y1 = cy
        else:
            # 新气泡
            bubbles.append(_make_bubble(cur_items))
            cur_items = [(it, (cx, cy))]
            cur_y1 = cy
    bubbles.append(_make_bubble(cur_items))
    return bubbles


def _make_bubble(item_list: List[tuple]) -> Dict[str, Any]:
    """聚类后的 [(ocr_item, (cx, cy)), ...] → 气泡 dict。"""
    texts = []
    xs = []
    ys = []
    raw_items = []
    for it, (cx, cy) in item_list:
        t = (it.get("text") or "").strip()
        if t:
            texts.append(t)
        xs.append(cx)
        ys.append(cy)
        raw_items.append(it)
    text = " ".join(texts)
    cx = sum(xs) / len(xs) if xs else 0.0
    cy = sum(ys) / len(ys) if ys else 0.0
    # 估算 rect：用 items 的 bbox 或中心点扩展
    x0 = min(xs) - 30 if xs else 0
    y0 = min(ys) - 20 if ys else 0
    x1 = max(xs) + 30 if xs else 0
    y1 = max(ys) + 20 if ys else 0
    return {
        "text": text,
        "cx": cx,
        "cy": cy,
        "x0": x0,
        "y0": y0,
        "x1": x1,
        "y1": y1,
        "items": raw_items,
    }


def _direction_ok(bubble: Dict[str, Any], target: LocateTarget,
                  screen_w: int = 1080) -> bool:
    """私聊/自己消息无昵称行时，用气泡水平位置判方向。

    微信自己发的消息气泡靠右，对方靠左（LC.SCREEN_W=1080 → 中线 540）。
    """
    cx = float(bubble.get("cx") or 0)
    mid = float(screen_w) / 2.0
    if int(getattr(target, "is_send", 0)) == 1:
        return cx >= mid
    return cx < mid


def anchor_rows(ocr_items: List[Dict[str, Any]], rows: List[Dict[str, Any]],
                max_rows: int = 200) -> List[Tuple[int, Dict[str, Any]]]:
    """屏上 OCR 气泡 ↔ DB 行锚定（"这条屏对应的 DB 区间是哪些 seq"）。

    为什么要它（2026-09-09 用户要求）：旧定位是"盲目每轮滚一屏 + OCR 判定"，
    目标在 30 条消息上方时最多白滚 10 屏（每屏一次截图+OCR）。有了锚点就能
    用 DB 的 seq 距离算出"还差几屏"，一次滑到位。

    rows: [{"seq", "text", "sender", ...}]（同一 talker 的近期行，seq 升序）
    ocr_items: quote_reply._default_ocr 的产物（{text,cx,cy,h}）

    返回 [(seq, bubble)]，按屏上 y 升序；同一 DB 行只取最下面那个气泡。
    匹配用 weak_match（与 match_bubbles 同一判定），短文本额外要求发送者
    佐证——否则"好的""在吗"这类会乱锚。
    """
    bubbles = _cluster_bubbles(ocr_items)
    if not bubbles or not rows:
        return []
    pool = []
    for r in rows[-max_rows:] if max_rows else list(rows):
        seq = r.get("seq") if isinstance(r, dict) else None
        text = (r.get("text") if isinstance(r, dict) else "") or ""
        if seq is None or not text.strip():
            continue
        pool.append((int(seq), text, (r.get("sender") or "") if
                     isinstance(r, dict) else ""))
    if not pool:
        return []
    out: List[Tuple[int, Dict[str, Any]]] = []
    used = set()
    for b in bubbles:                      # bubbles 按 cy 升序
        b_text = b.get("text") or ""
        if not b_text.strip():
            continue
        b_norm = _norm(b_text)
        best = None
        for seq, text, sender in pool:
            if seq in used:
                continue
            t_norm = _norm(text)
            # 锚点判定比 match_bubbles 宽松一档：屏上气泡常把昵称行和正文
            # 聚成一个气泡（"主人 把Terraria…"），DB 原文被整体包含且多出的
            # 前缀不长（≤16 字，容一个昵称）即认；短文本仍强制 sender 佐证。
            contain_hit = bool(t_norm) and t_norm in b_norm \
                and (len(b_norm) - len(t_norm)) <= 16
            if not (weak_match(b_text, text) or contain_hit):
                continue
            if _is_quote_bar_text(b_norm, t_norm):
                continue          # 引用条不是消息本体，别拿它当锚点
            if len(t_norm) < _LONG_NEEDLE_MIN:
                # 短文本必须发送者佐证（屏上昵称行同气泡/邻行）
                if not sender:
                    continue
                if not any(sender_match((it.get("text") or "").strip(), sender)
                           for it in b["items"] if (it.get("text") or "").strip()):
                    continue
            # 取"最像"的一条：归一化文本长度差最小
            score = abs(len(t_norm) - len(b_norm))
            if best is None or score < best[0]:
                best = (score, seq, text)
        if best is not None:
            used.add(best[1])
            # 锚点同样收窄：标题栏混入气泡时 y 会整体上移，插值就偏了
            out.append((best[1], _narrow_bubble(b, _norm(best[2]))))
    out.sort(key=lambda t: _item_cxy(t[1])[1])
    return out


def locate_target_rect(target, anchors: List[Tuple[int, Dict[str, Any]]],
                       ocr_items: Optional[List[Dict[str, Any]]] = None,
                       screen_w: int = 1080,
                       max_seq_gap: int = 4) -> Optional[Dict[str, Any]]:
    """用**上下邻居锚点**插值出目标气泡的位置（目标自己 OCR 不出来也能长按）。

    2026-09-09 用户点题："长按的难点是定位到这条消息，引用之后的旧流程很稳"。
    所以这里把"定位"做到不依赖目标自身的 OCR：

      1) anchors = anchor_rows(屏上 OCR, DB 行) → 已知屏上哪些 seq 在哪一行；
      2) 目标 seq 夹在相邻两个锚点之间（且 seq 间隔 <= max_seq_gap）→ 按 seq
         线性插值出 y（消息在屏上基本等距，间隔小才可信）；
      3) 校验：插值 y ±140px 内有 OCR 项弱匹配目标原文 → 直接用那个气泡的
         rect（confidence="text"）；只有发送者昵称对得上 → 用昵称下方
         （confidence="sender"）；都没有 → 用插值位置（confidence="interp"）。
      4) 左右：自己发的靠右、别人的靠左；有同侧邻居就用邻居的 x 区间。

    返回 {"x0","y0","x1","y1","cx","cy","confidence","reason"}；无法插值返回 None
    （调用方按 plan_anchor_scroll 继续滚动）。
    """
    if not anchors or target is None:
        return None
    try:
        t_seq = int(getattr(target, "seq", 0) or 0)
    except (TypeError, ValueError):
        return None
    if t_seq <= 0:
        return None
    below = [(s, b) for s, b in anchors if int(s) < t_seq]
    above = [(s, b) for s, b in anchors if int(s) > t_seq]
    if not below or not above:
        return None
    lo = max(below, key=lambda t: int(t[0]))      # 紧邻的旧消息
    hi = min(above, key=lambda t: int(t[0]))      # 紧邻的新消息
    gap = int(hi[0]) - int(lo[0])
    if gap <= 0 or gap > max_seq_gap:
        return None

    lo_cy = float(lo[1].get("cy") or _item_cxy(lo[1])[1])
    hi_cy = float(hi[1].get("cy") or _item_cxy(hi[1])[1])
    if hi_cy < lo_cy:                              # 异常（锚点 y 与 seq 反序）
        return None
    frac = (t_seq - int(lo[0])) / float(gap)
    cy = lo_cy + frac * (hi_cy - lo_cy)
    h = max(60.0, min(400.0, abs(hi_cy - lo_cy) / max(1, gap)))
    y0, y1 = cy - h / 2.0, cy + h / 2.0

    # 同侧邻居的 x 区间：群聊里别人的气泡靠左、自己的靠右，用气泡中心判侧
    is_send = bool(int(getattr(target, "is_send", 0) or 0))
    same_side = []
    for _s, b in anchors:
        try:
            bcx = float(b.get("cx") or _item_cxy(b)[0])
        except Exception:  # noqa: BLE001
            continue
        if (bcx > screen_w / 2.0) == is_send:
            same_side.append(b)
    if same_side:
        x0 = min(float(b.get("x0") or 0) for b in same_side)
        x1 = max(float(b.get("x1") or 0) for b in same_side)
    elif is_send:
        x0, x1 = screen_w * 0.45, screen_w * 0.95
    else:
        x0, x1 = screen_w * 0.06, screen_w * 0.78
    if x1 - x0 < 120:                              # 邻居 x 区间太窄 → 退回半屏
        x0, x1 = (screen_w * 0.45, screen_w * 0.95) if is_send \
            else (screen_w * 0.06, screen_w * 0.78)

    conf, reason = "interp", f"seq {lo[0]}→{hi[0]} 插值"
    # ---- 校验：插值位置附近有没有目标原文 / 发送者 ----
    needle = getattr(target, "exact_content", "") or ""
    sender = getattr(target, "sender_display", "") or ""
    for it in (ocr_items or []):
        try:
            icx, icy = _item_cxy(it)
        except Exception:  # noqa: BLE001
            continue
        if abs(icy - cy) > 140:
            continue
        txt = (it.get("text") or "").strip()
        if not txt:
            continue
        if needle and weak_match(txt, needle):
            conf = "text"
            reason = f"插值 y={cy:.0f} 处命中原文"
            y0 = min(y0, icy - h / 2.0)
            y1 = max(y1, icy + h / 2.0)
            break
        if sender and sender_match(txt, sender) and icy <= cy:
            conf = "sender"
            reason = f"插值 y={cy:.0f} 处命中发送者 {sender}"
            break
    return {"x0": int(round(x0)), "y0": int(round(y0)),
            "x1": int(round(x1)), "y1": int(round(y1)),
            "cx": int(round((x0 + x1) / 2)), "cy": int(round(cy)),
            "confidence": conf, "reason": reason, "seq": t_seq,
            "seq_gap": gap}


def plan_anchor_scroll(target_seq: int,
                       anchors: List[Tuple[int, Dict[str, Any]]],
                       per_screen_ratio: float = 0.7,
                       stop_short_screens: float = 0.5,
                       min_ratio: float = 0.3,
                       max_ratio: float = 1.8) -> Optional[Tuple[str, float]]:
    """按 DB seq 距离 + 屏上锚点算"还要滑多远"。

    返回 (direction, length_ratio)：direction ∈ {"above","below"}，
    length_ratio 是 swipe_zone 的比例（1.0 ≈ 1.4 屏聊天内容）。
    None = 没有锚点可用（调用方退回盲滚一屏）。

    规则：
      - 目标 seq 落在锚点区间内 → 它**应该**在屏上（匹配失败是 OCR 抖动）
        → 返回 ("below", 0.25) 轻推一下让重排后重新 OCR；
      - 目标比最上面的锚点还旧 → screens = (top_seq - target_seq) / 每屏条数
        （每屏条数用"锚点数量-1"估计），少滑半屏防冲过头；
      - 目标比最下面的锚点还新 → 目标在下方，滑下去（少见：入会话即到底部）。
    """
    if not anchors:
        return None
    seqs = [int(s) for s, _ in anchors]
    top, bottom = min(seqs), max(seqs)
    try:
        target_seq = int(target_seq)
    except (TypeError, ValueError):
        return None
    if top <= target_seq <= bottom:
        return ("below", 0.25)
    if target_seq > bottom:
        gap = target_seq - bottom
        span = max(1, len(seqs) - 1)
        screens = gap / float(span)
        ratio = max(min_ratio, min(max_ratio, screens * per_screen_ratio))
        return ("below", ratio)
    gap = top - target_seq
    span = max(1, len(seqs) - 1)
    screens = gap / float(span)
    ratio = screens * per_screen_ratio - stop_short_screens * per_screen_ratio
    ratio = max(min_ratio, min(max_ratio, ratio))
    return ("above", ratio)


#: 引用气泡里"被引原文"那一行的前缀形如 `陈曦：`（发送者显示名 + 全角冒号）
# 注意：文本进过 normalize（NFKC）——全角"："会被折成半角":"，两种都要认
_QUOTE_BAR_RE = re.compile(r"^[^:：\s]{1,20}[:：]")

def _is_quote_bar_text(b_norm: str, target_norm: str) -> bool:
    """气泡文本是不是"引用气泡里的引用条"（被引原文 + 发送者前缀）。

    2026-09-09 真机实测：同一段文字既在原始消息里、也在"引用了它的那条消息"
    的引用条里（形如 `陈曦：引用测试d=15#427`）。长按引用条弹出的是
    "定位到原文位置"菜单（没有"引用"项）→ 判定失败。这里把这种形态识别出来，
    让调用方优先选真正的原始消息、或在只有引用条时返回 None（继续向上滚找）。
    """
    if not b_norm or not target_norm:
        return False
    if b_norm == target_norm:
        return False                      # 完全相等 = 原始消息本身
    if target_norm not in b_norm:
        return False
    return bool(_QUOTE_BAR_RE.match(b_norm))


def _narrow_bubble(b: Dict[str, Any],
                   needle_norm: str) -> Dict[str, Any]:
    """把命中气泡的 rect 收窄到"真正匹配 needle 的那几行"。

    2026-09-09 真机实测（d=15 失败案例）：目标滚到靠屏顶时，OCR 把标题栏
    "示例群H(9)"和目标正文聚成**同一个气泡**，气泡 rect 覆盖标题栏 →
    长按打在标题上，长按菜单不弹。这里按"哪几行自己就匹配"重算 bbox，
    长按点回到正文行上。
    """
    if not needle_norm:
        return b
    hit_items = []
    for it in b.get("items") or []:
        t = (it.get("text") or "").strip()
        if not t:
            continue
        tn = _norm(t)
        if not tn:
            continue
        if needle_norm in tn or tn in needle_norm or weak_match(t, needle_norm):
            hit_items.append(it)
    if not hit_items or len(hit_items) == len(b.get("items") or []):
        return b
    narrowed = _make_bubble([(it, _item_cxy(it)) for it in hit_items])
    narrowed["narrowed"] = True
    return narrowed


def match_bubbles(ocr_items: List[Dict[str, Any]], target: LocateTarget,
                  screen_w: int = 1080) -> Optional[Dict[str, Any]]:
    """屏内自下而上遍历气泡，weak_match 命中返回气泡代表 rect（供长按）。

    参数:
        ocr_items: [{text, cx, cy, h?, ...}]（quote_reply._item_cxy 同款格式）
        target:    LocateTarget（DB 精确解析出的引用目标）
        screen_w:  屏宽（私聊/自己消息方向兜底用；默认 1080）

    返回:
        命中气泡 dict（含 text/cx/cy/x0/y0/x1/y1），未命中返回 None。

    规则（AGENTDB_DESIGN 块二 B2 + R4 修正）:
        - 按 y 聚类成气泡（行高由 OCR 项 h 估计，允许 ±1 行粘连）
        - 屏内自下而上遍历（同内容连发取最新一条，与 DB 取最新语义一致）
        - weak_match(气泡拼接文本, target.exact_content) 命中 → 候选
        - needle 是气泡文本子串时，**长度差 >20% 不算文本命中**，必须叠
          sender 佐证（R4 P2：防"更晚的长消息包含短文本"误锚）
        - norm(target) < 12 字时必须 sender 佐证；**群聊他人消息**（屏上必
          渲染昵称行）无佐证即跳过；**私聊/自己消息**（不渲染昵称）改用
          气泡左右方向判定（R4 P2：私聊短文本曾整片漏锚）
    """
    bubbles = _cluster_bubbles(ocr_items)
    if not bubbles:
        return None

    target_norm = _norm(target.exact_content)
    need_sender = len(target_norm) < _LONG_NEEDLE_MIN if target_norm else True
    # 群聊他人消息 → 屏上必有昵称行，短文本必须 sender 佐证（保守，旧行为）；
    # 私聊 / 自己消息 → 屏上不渲染昵称，只能靠方向兜底
    sender_context = (bool(getattr(target, "is_group", True))
                      and not int(getattr(target, "is_send", 0)))

    # 自下而上遍历（bubbles 是 cy 升序，倒序即自下而上）。
    # 收集全部候选后按"可信度"取最优：精确相等 > 普通命中 > 引用条命中，
    # 同级取屏上更靠下的那条（最新）。只有引用条命中时返回 None——交给
    # 调用方继续向上滚动找原始消息（2026-09-09 修复"点不了引用"）。
    best = None          # (score, y, bubble)
    for i in range(len(bubbles) - 1, -1, -1):
        b = bubbles[i]
        b_norm = _norm(b["text"])
        text_hit = weak_match(b["text"], target.exact_content)
        sub_hit = bool(target_norm) and bool(b_norm) and target_norm in b_norm
        if not (text_hit or sub_hit):
            continue
        # needle 是更长气泡的子串（长度差 >20%）→ 文本证据弱，必须 sender 佐证
        long_sub = sub_hit and not _substr_hit(target_norm, b_norm)
        # 正文行（收窄后）用于 rect 与方向判定；昵称行仍从**整簇**里找。
        # 2026-09-09 真机 d=15：目标滚到屏顶与标题栏"示例群H(9)"聚成
        # 一簇，簇中心偏左 → 方向判定把"自己的消息"判成别人的 → 永远匹配
        # 不上，空滑 11 屏。收窄后 rect/方向都落在正文行上。
        narrow = _narrow_bubble(b, target_norm)
        if need_sender or long_sub:
            sender_hit = False
            # 同气泡内 items 里找 sender（昵称通常在最上方一行）
            for it in b["items"]:
                t = (it.get("text") or "").strip()
                if t and len(t) <= 20 and sender_match(t, target.sender_display):
                    sender_hit = True
                    break
            # 邻行气泡（±1 行）也允许
            if not sender_hit:
                for j in (i - 1, i + 1):
                    if 0 <= j < len(bubbles):
                        for it in bubbles[j]["items"]:
                            t = (it.get("text") or "").strip()
                            if t and len(t) <= 20 and \
                                    sender_match(t, target.sender_display):
                                sender_hit = True
                                break
                    if sender_hit:
                        break
            if not sender_hit:
                if sender_context:
                    continue      # 群聊他人消息：无昵称佐证，跳过（防误锚）
                if not _direction_ok(narrow, target, screen_w):
                    continue      # 私聊/自己消息：方向不符，跳过
                narrow["low_confidence"] = True   # 方向兜底：标记低置信
        if b_norm == target_norm:
            score = 3
        elif _is_quote_bar_text(b_norm, target_norm):
            score = 0                        # 引用条：能不用就不用
        else:
            score = 1
        cand = (score, float(narrow.get("cy") or 0), narrow)
        if best is None or cand[:2] > best[:2]:
            best = cand
    if best is None or best[0] <= 0:
        if best is not None:
            log.info("match_bubbles: 只命中引用条（%r），判为未命中 → 继续向上找原文",
                     (best[2].get("text") or "")[:30])
        return None
    return best[2]

# ====================================================================
# C2: 图片气泡定位（缩略图模板匹配）—— AGENTDB_DESIGN 块二流程 C
#
# 设计要点（C2 + B4-8）：
# - 指纹来源确定性：DB thumb_md5 → AgentDB 落盘缩略图（thumb_local_path）
#   → 与屏上候选气泡做**多尺度模板匹配**（聊天气泡里的图比 th_ 文件有缩放，
#   实测气泡侧 ≤ 原缩略图，故主尺度在 1.0 以下）。
# - 双段匹配（roster_matcher 同款手法，已久经考验）：
#   第 1 段 色调直方图 L2 距离预过滤（便宜，砍掉明显不同的候选）；
#   第 2 段 灰度归一化模板匹配精排（TM_CCOEFF_NORMED，天然免疫整体亮度偏移）。
# - 相似图歧义（连拍）：最高分 < 阈值 → 返回 None（宁缺毋滥，让上层退回
#   用缩略图，而不是点错图）；分数并列（差值 < margin）同样放弃。
# - 多图同屏：屏上候选按 y 序 = DB 连发图 img_idx 序 → 取第 k 个候选。
# - 只读：本模块不碰设备，截图由调用方注入（make_tap_fn 才走 tools.dev）。
# ====================================================================


def segment_content_blocks(screen_img, y0=None, y1=None,
                           min_side: int = _SEG_MIN_SIDE):
    """内容区背景差分割：返回屏上候选块（图片/文字/文件气泡等），按 y 升序。

    P0-A 新方案的核心分割（2026-09-09）：微信聊天页背景近纯色（深/浅色模式
    均可），消息气泡（含图片）与背景灰度差异明显。用背景中位数做 absdiff
    **双向**差——图片气泡可能比背景更暗（实测 46 vs 背景 91），不能用
    slicer 的"仅亮于背景"判据；闭运算填气泡内小孔，连通域即候选块。

    参数:
        screen_img: 屏幕截图（BGR ndarray / PIL.Image / 编码字节）
        y0/y1:      内容区上下界（默认 LC.CONTENT_Y0 / LC.INPUT_BAR_Y0）
        min_side:   连通域最小边长（默认 _SEG_MIN_SIDE=80）

    返回:
        [{"rect":[x,y,w,h], "y":int, "aspect":float, "area":int,
          "touches_edge":bool}]，按 y 升序（同 y 再按 x）。
    """
    import cv2
    import numpy as np
    img = _as_bgr(screen_img)
    if img is None or getattr(img, "size", 0) == 0:
        return []
    H, W = img.shape[:2]
    y0 = int(y0) if y0 is not None else LC.CONTENT_Y0
    y1 = int(y1) if y1 is not None else min(LC.INPUT_BAR_Y0, H)
    y0 = max(0, min(y0, H))
    y1 = max(y0, min(y1, H))
    if y1 - y0 < min_side:
        return []
    g = cv2.cvtColor(img[y0:y1], cv2.COLOR_BGR2GRAY)
    bg = int(np.median(g))
    m = (cv2.absdiff(g, np.full_like(g, bg)) > _SEG_BG_DIFF).astype(np.uint8)
    m = m * 255
    m = cv2.morphologyEx(
        m, cv2.MORPH_CLOSE,
        np.ones((_SEG_CLOSE_KERNEL, _SEG_CLOSE_KERNEL), np.uint8))
    n, _lab, stats, _ = cv2.connectedComponentsWithStats(m, 8)
    blocks = []
    for i in range(1, n):
        x, y, w, h, area = stats[i]
        if int(w) < min_side or int(h) < min_side:
            continue
        rect = [int(x), int(y0 + y), int(w), int(h)]
        blocks.append({
            "rect": rect,
            "y": int(y0 + y),
            "aspect": round(float(w) / float(h), 4),
            "area": int(area),
            "touches_edge": bool(x <= 0 or y <= 0
                                 or int(x) + int(w) >= W
                                 or int(y) + int(h) >= (y1 - y0)),
        })
    blocks.sort(key=lambda b: (b["y"], b["rect"][0]))
    return blocks


def _ocr_overlap_ratio(rect, ocr_items) -> float:
    """候选块被 OCR 文字行覆盖的最大面积占比（0~1；分母是块面积）。"""
    if not ocr_items:
        return 0.0
    x, y, w, h = (float(v) for v in rect[:4])
    area = w * h
    if area <= 0:
        return 0.0
    best = 0.0
    for it in ocr_items:
        box = it.get("box")
        if box and len(box) >= 4:
            bx0, by0, bx1, by1 = (float(v) for v in box[:4])
            if bx1 < bx0:
                bx0, bx1 = bx1, bx0
            if by1 < by0:
                by0, by1 = by1, by0
        else:
            cx, cy = _item_cxy(it)
            bx0, by0, bx1, by1 = cx - 15.0, cy - 15.0, cx + 15.0, cy + 15.0
        ix0, iy0 = max(x, bx0), max(y, by0)
        ix1, iy1 = min(x + w, bx1), min(y + h, by1)
        if ix1 <= ix0 or iy1 <= iy0:
            continue
        best = max(best, (ix1 - ix0) * (iy1 - iy0) / area)
    return best


def _slicer_text_overlap(rect, sliced) -> float:
    """候选块与 slicer 文字气泡/引用块的最大 IoU（图片段不算）。"""
    if isinstance(sliced, dict):
        msgs = sliced.get("messages") or []
    else:
        msgs = sliced or []
    best = 0.0
    for m in msgs:
        if not isinstance(m, dict):
            continue
        ctype = str(m.get("content_type") or "")
        if ctype in ("image", "multimedia"):
            continue
        brect = m.get("bubble_rect")
        if not brect or len(brect) < 4:
            continue
        best = max(best, _iou(rect, brect))
    return best


def pick_media_blocks(blocks, ocr_items=None, sliced=None,
                      avatar_max: int = _AVATAR_MAX_SIDE,
                      target_aspect: float = 0.0):
    """从分割块里挑出"可能是图片气泡"的块（排除头像/文字/极端比例/partial）。

    排除规则（命中即丢弃，并把 content_type/reason 写进日志）：
    ① 头像：正方形（0.9<=aspect<=1.1）且 w<=avatar_max 且贴左/右边缘；
    ② 与 slicer 文字气泡/引用块 IoU>0.5（有 sliced 时才做）；
    ③ 与 OCR 文字行重叠面积占比 > _OCR_OVERLAP_MAX(0.11)——**仅当**
       target_aspect >= _TEXT_AMBIGUOUS_MIN(1.4) 才硬过滤（宽扁文字气泡与
       横图撞车）；target_aspect < 1.4 不硬过滤（宽扁文字气泡已被比例筛掉，
       硬过滤只会误杀"图里带字"的图片，如 tong 方形表情包 ovl=0.268）；
    ④ aspect>6 或 aspect<0.15 的极端块；
    ⑤ 顶部/底部被切断的 partial 块（贴上下界 且 块宽>=0.85×屏宽，不要当目标）。

    注意：方形图（w==h）**不**一刀切当表情包排除——头像排除只靠
    "正方形 + 尺寸小(<=avatar_max) + 贴边缘"三个几何条件同时成立。

    返回:
        保留的块列表（浅拷贝），每项加 content_type="block" / reason="kept"。
    """
    kept = []
    for b in blocks:
        rect = b["rect"]
        x, y, w, h = (int(v) for v in rect[:4])
        aspect = float(b.get("aspect", (w / h) if h else 0.0))
        reason = None
        # ① 头像（固定列 + 正方形 + 小）
        if (_AVATAR_ASPECT_LO <= aspect <= _AVATAR_ASPECT_HI
                and w <= avatar_max
                and (x <= _AVATAR_EDGE_MARGIN
                     or x + w >= LC.SCREEN_W - _AVATAR_EDGE_MARGIN)):
            reason = "avatar"
        # ⑤ partial（顶部/底部被切断 且 块宽 >= 0.85×屏宽——被切断的消息
        #    常与头像/时间合并成整宽块；窄块贴顶不算 partial，避免误杀）
        elif ((y <= LC.CONTENT_Y0 + _EDGE_MARGIN
               or y + h >= LC.INPUT_BAR_Y0 - _EDGE_MARGIN)
              and w >= int(LC.SCREEN_W * _PARTIAL_MIN_WIDTH_RATIO)):
            reason = "partial"
        # ④ 极端比例
        elif aspect > _ASPECT_MAX or aspect < _ASPECT_MIN:
            reason = "extreme_aspect"
        # ③ OCR 文字行重叠（仅宽扁目标硬过滤；竖版/方形目标不硬过滤）
        elif (target_aspect >= _TEXT_AMBIGUOUS_MIN
              and _ocr_overlap_ratio(rect, ocr_items) > _OCR_OVERLAP_MAX):
            reason = "ocr_text"
        # ② slicer 文字气泡/引用块 IoU
        elif sliced is not None and _slicer_text_overlap(rect, sliced) > 0.5:
            reason = "slicer_text"
        if reason:
            # partial/touches_edge 块少见且对诊断关键 → INFO；其余 → DEBUG
            if reason == "partial":
                log.info("locate: 分割块 %s 排除（partial，touches_edge）", rect)
            else:
                log.debug("locate: 分割块 %s 排除（%s）", rect, reason)
            continue
        item = dict(b)
        item["content_type"] = "block"
        item["reason"] = "kept"
        kept.append(item)
    return kept


def _patch_of(screen_img, rect):
    """rect=[x,y,w,h] → 屏上对应 BGR patch（越界裁剪；无效返回 None）。"""
    H, W = screen_img.shape[:2]
    x, y, w, h = (int(v) for v in rect[:4])
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(W, x + w), min(H, y + h)
    if x1 - x0 < 1 or y1 - y0 < 1:
        return None
    return screen_img[y0:y1, x0:x1]


def _find_local_thumb(thumbs_root: str, md5: str,
                      talker: str = "") -> str:
    """在 thumbs 目录下按 `*_th_<md5>.jpg` 找落盘缩略图（绝对路径 / ""）。"""
    import glob
    if not thumbs_root or not os.path.isdir(thumbs_root):
        return ""
    pat = f"*_th_{md5}.jpg"
    if talker:
        pat = os.path.join(thumbs_root, talker, pat)
        hits = glob.glob(pat)
    else:
        hits = glob.glob(os.path.join(thumbs_root, "*", pat))
        if not hits:
            hits = glob.glob(os.path.join(thumbs_root, "**", pat),
                             recursive=True)
    if not hits:
        return ""
    hits.sort()
    return os.path.abspath(hits[0])


def _as_bgr(img):
    """统一成 BGR ndarray：接受 ndarray / PIL.Image / 编码字节。"""
    import numpy as np
    if img is None:
        return None
    if isinstance(img, np.ndarray):
        return img if img.ndim == 3 else None
    if isinstance(img, (bytes, bytearray)):
        import cv2
        return cv2.imdecode(np.frombuffer(bytes(img), np.uint8),
                            cv2.IMREAD_COLOR)
    try:  # PIL.Image
        return np.asarray(img.convert("RGB"))[:, :, ::-1].copy()
    except Exception:  # noqa: BLE001
        return None


def _imread_bgr(path: str):
    """读图（cv2 在非 ASCII 路径下 imread 可能失败，字节读兜底）。"""
    import cv2
    if not path or not os.path.isfile(path):
        return None
    img = cv2.imread(path)
    if img is not None:
        return img
    try:
        with open(path, "rb") as f:
            return _as_bgr(f.read())
    except OSError:
        return None


def _hist_hue_sim(a, b) -> float:
    """色调直方图相似度（HISTCMP_CORREL，映射到 0~1）。

    与 L2 预过滤同源：相关性越高 ≈ L2 距离越小。返回 0.0 表示不可比。
    """
    import cv2
    import numpy as np
    if a is None or b is None or a.size == 0 or b.size == 0:
        return 0.0
    ha = cv2.calcHist([cv2.cvtColor(a, cv2.COLOR_BGR2HSV)], [0], None,
                      [180], [0, 180])
    hb = cv2.calcHist([cv2.cvtColor(b, cv2.COLOR_BGR2HSV)], [0], None,
                      [180], [0, 180])
    cv2.normalize(ha, ha, 0, 1, cv2.NORM_MINMAX)
    cv2.normalize(hb, hb, 0, 1, cv2.NORM_MINMAX)
    c = float(cv2.compareHist(ha, hb, cv2.HISTCMP_CORREL))
    if not np.isfinite(c):
        return 0.0
    return max(0.0, min(1.0, (c + 1.0) / 2.0))


def _hist_l2(a, b) -> float:
    """色调直方图 L2 距离（0 最好，越大越不同；不可比时返回 1.0）。

    预过滤用：先归一化到单位 L1 再比（消除尺寸/亮度差异）。
    """
    import cv2
    import numpy as np
    if a is None or b is None or a.size == 0 or b.size == 0:
        return 1.0
    ha = cv2.calcHist([cv2.cvtColor(a, cv2.COLOR_BGR2HSV)], [0], None,
                      [180], [0, 180])
    hb = cv2.calcHist([cv2.cvtColor(b, cv2.COLOR_BGR2HSV)], [0], None,
                      [180], [0, 180])
    sa, sb = float(ha.sum()), float(hb.sum())
    if sa <= 0 or sb <= 0:
        return 1.0
    ha, hb = ha / sa, hb / sb
    return float(np.linalg.norm(ha - hb))


def _resize_bgr(img, w: int, h: int):
    """缩放（缩小用 INTER_AREA 抗混叠，放大用 INTER_CUBIC 保边缘）。"""
    import cv2
    interp = cv2.INTER_AREA if (w <= img.shape[1] and h <= img.shape[0]) \
        else cv2.INTER_CUBIC
    return cv2.resize(img, (int(w), int(h)), interpolation=interp)


def _template_score(tmpl, cand) -> float:
    """多尺度模板匹配最高分（TM_CCOEFF_NORMED，返回 0~1）。

    候选按 _IMG_SCALES 缩放后，缩略图模板在其内滑动（模板比候选大时反向
    滑窗：候选在模板里找位置，容忍气泡图被截断）。灰度匹配天然免疫
    整体亮度/偏色偏移（CCOEFF 已去均值）。
    """
    import cv2
    import numpy as np
    th, tw = tmpl.shape[:2]
    ch, cw = cand.shape[:2]
    tg = cv2.cvtColor(tmpl, cv2.COLOR_BGR2GRAY)
    best = 0.0
    for f in _IMG_SCALES:
        nw, nh = max(_IMG_MIN_SIDE, int(round(cw * f))), \
            max(_IMG_MIN_SIDE, int(round(ch * f)))
        try:
            cs = _resize_bgr(cand, nw, nh)
        except Exception:  # noqa: BLE001
            continue
        cg = cv2.cvtColor(cs, cv2.COLOR_BGR2GRAY)
        if nh >= th and nw >= tw:                 # 正向滑窗
            res = cv2.matchTemplate(cg, tg, cv2.TM_CCOEFF_NORMED)
            v = float(res.max())
        elif nw >= 24 and nh >= 24:               # 反向滑窗（候选被截断）
            try:
                res = cv2.matchTemplate(tg, cg, cv2.TM_CCOEFF_NORMED)
                v = float(res.max())
            except cv2.error:
                continue
        else:
            continue
        if np.isfinite(v):
            best = max(best, v)
    return max(0.0, min(1.0, best))


def _default_slicer_fn(ocr_items):
    """默认切段函数：chat_slicer.slice_chat（懒加载，避免模块级重依赖）。

    返回 `f(screen_img) -> slice_chat 结果`；chat_slicer 依赖真实 OCR 引擎，
    在无 OCR 环境（单测）里调用会抛异常 → _image_candidates 捕获后降级到
    OCR 兜底切块。生产调用方通常显式注入带 ocr_items/is_group/title 的
    `lambda im: chat_slicer.slice_chat(im, ocr_items, is_group, title)`。
    """
    def _fn(screen_img):
        from ..ports.android.perception.chat_slicer import slice_chat
        return slice_chat(screen_img, list(ocr_items or []), False, "")
    return _fn


def _thumb_candidates_from_slicer(sliced) -> List[Dict[str, Any]]:
    """slicer 结果 → 图片候选块列表（按 y 升序）。

    接受 chat_slicer.slice_chat 的 {"messages": [...]} 或裸 messages 列表。
    取 content_type 为 image/multimedia（图片气泡；视频气泡同属多媒体，
    一并纳入——点开逻辑相同），排除 text/quote/time_divider/system。
    返回 [{rect:[x,y,w,h], y, side, content_type}]。
    """
    if not isinstance(sliced, dict):
        sliced = {"messages": sliced or []}
    out = []
    for m in sliced.get("messages") or []:
        if not isinstance(m, dict):
            continue
        ctype = str(m.get("content_type") or "")
        if ctype not in ("image", "multimedia"):
            continue
        rect = m.get("bubble_rect")
        if not rect or len(rect) < 4:
            continue
        try:
            x, y, w, h = (int(v) for v in rect[:4])
        except (TypeError, ValueError):
            continue
        if w < _IMG_MIN_SIDE or h < _IMG_MIN_SIDE:
            continue
        out.append({"rect": [x, y, w, h], "y": y,
                    "side": m.get("side"), "content_type": ctype})
    out.sort(key=lambda c: (c["y"], c["rect"][0]))
    return out


def _thumb_candidates_from_ocr(ocr_items, screen_img) -> List[Dict[str, Any]]:
    """兜底候选（slicer 不可用/无命中时）：OCR 行 + 头像锚点粗略切块。

    **保守实现**：没有气泡分类器时无法精确框住图片，这里只按"相邻 OCR 行
    之间的纵向空隙"切出条带（微信图片气泡几乎无文字，会留下整块无字空隙），
    再按头像列（左 x<160 / 右 x>900）判定左右朝向，横向取头像对侧半屏。
    命中率低于 slicer 路径，仅作降级；候选顺序仍按 y 升序（与 DB 序对齐）。
    """
    import numpy as np
    if screen_img is None or getattr(screen_img, "size", 0) == 0:
        return []
    H, W = screen_img.shape[:2]
    ys = []
    for it in (ocr_items or []):
        if not (it.get("text") or "").strip():
            continue
        try:
            _, cy = _item_cxy(it)
        except (TypeError, ValueError, KeyError):
            continue
        if 0 < cy < H:
            ys.append(float(cy))
    ys.sort()
    # 相邻 OCR 行间隔 > 120px 视为一段无字区（图片气泡所在）
    bounds = [0.0] + ys + [float(H)]
    blocks = []
    for y0, y1 in zip(bounds, bounds[1:]):
        if y1 - y0 < 140:
            continue
        # 头像列判定：取该条带左/右 1/8 宽度内的非背景像素占比
        top, bot = int(y0), int(min(y1, H))
        if bot - top < 100:
            continue
        left = screen_img[top:bot, :max(1, W // 8)]
        right = screen_img[top:bot, max(1, W * 7 // 8):]
        side = "other" if float(np.asarray(left).std()) >= \
            float(np.asarray(right).std()) else "self"
        if side == "other":                 # 对方消息：气泡在头像右侧
            x0, x1 = int(W * 0.16), int(W * 0.92)
        else:                               # 自己消息：气泡在头像左侧
            x0, x1 = int(W * 0.08), int(W * 0.84)
        blocks.append({"rect": [x0, top, x1 - x0, bot - top], "y": top,
                       "side": side, "content_type": "guess"})
    return blocks


def _iou(a, b) -> float:
    """两矩形 IoU（[x,y,w,h] 或 (x0,y0,x1,y1) 由调用方保证同格式）。"""
    ax0, ay0, aw, ah = a
    bx0, by0, bw, bh = b
    ix0, iy0 = max(ax0, bx0), max(ay0, by0)
    ix1, iy1 = min(ax0 + aw, bx0 + bw), min(ay0 + ah, by0 + bh)
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    inter = float((ix1 - ix0) * (iy1 - iy0))
    union = float(aw * ah + bw * bh) - inter
    return inter / union if union > 0 else 0.0
