# -*- coding: utf-8 -*-
"""test_dbchain_w2.py — 图片气泡定位（缩略图模板匹配）单测，**不碰真机**。

覆盖（AGENTDB_DESIGN 块二流程 C2 + DESIGN_DB_CHAIN §十二/§十五）：
- 合成图 A/B/C（PIL）：A 竖渐变+白方块、B 同款但方块位移+渐变反向、
  C 明显不同（青底黄圆）→ 验证多尺度模板匹配 + 色调直方图 L2 预过滤
- 合成"屏幕"：把 A/B/C 按不同缩放贴进不同 y 位置 → locate_image_bubble
  命中正确位置（rect 与预期 IoU > 0.6）
- 相似图歧义：屏上只有 B、目标是 A → 分数低于阈值 → 返回 None（宁缺毋滥）
- 多图同屏按 y 序对齐：目标序号 k=2 → 取第 3 个候选（即使不是最高分）
- thumb_local_path 路径规则（tmp 造 workspace/agentdb/thumbs/<talker>/…）
- make_tap_fn：fake tools.dev 验证 tap_rect 被调用且落点在 rect 内
- fetch() 集成：tap_fn 返回 False → 明确报"屏上未定位到目标图片"且不进等待
- bundle_sender：set_locator 挂上 make_tap_fn 提供者（不改 quote 流程）

chat_slicer 依赖真实 OCR/设备，故一律注入 slicer_fn 替身（返回合成 messages）。
"""
import os
import sys

import numpy as np
import pytest
from PIL import Image, ImageDraw

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.interaction.dbchain.fetch import ImageFetcher
from src.interaction.dbchain.locate import (
    DbLocator, LocateTarget, IMG_MATCH_THRESHOLD,
)

# ---------------------------------------------------------------- 造图工具
A_MD5 = "aaaa1111222233334444555566667777"
B_MD5 = "bbbb1111222233334444555566667777"
C_MD5 = "cccc1111222233334444555566667777"
TALKER = "10000000001@chatroom"
ACCT = "YOUR_ACCOUNT_MD5_DIR"


def _grad(w, h, c0, c1, vertical=True):
    """双色线性渐变底。"""
    img = Image.new("RGB", (w, h))
    px = img.load()
    n = (h - 1) if vertical else (w - 1)
    for i in range(h):
        for j in range(w):
            t = (i if vertical else j) / max(1, n)
            px[j, i] = tuple(int(c0[k] + (c1[k] - c0[k]) * t) for k in range(3))
    return img


def make_thumb_a(w=200, h=150):
    """A：竖渐变（蓝→红）+ 左上白方块（高对比锚）。"""
    img = _grad(w, h, (30, 30, 200), (220, 40, 40))
    d = ImageDraw.Draw(img)
    d.rectangle([int(w * 0.10), int(h * 0.12),
                 int(w * 0.45), int(h * 0.55)], fill=(255, 255, 255))
    return img


def make_thumb_b(w=200, h=150):
    """B：与 A 同款渐变方向但反向（红→蓝）+ 方块位移到右下（连拍相似图）。"""
    img = _grad(w, h, (220, 40, 40), (30, 30, 200))
    d = ImageDraw.Draw(img)
    d.rectangle([int(w * 0.50), int(h * 0.55),
                 int(w * 0.85), int(h * 0.95)], fill=(255, 255, 255))
    return img


def make_thumb_c(w=200, h=150):
    """C：明显不同（青底黄圆）。"""
    img = _grad(w, h, (40, 180, 180), (0, 90, 90))
    d = ImageDraw.Draw(img)
    d.ellipse([int(w * 0.2), int(h * 0.15),
               int(w * 0.8), int(h * 0.85)], fill=(250, 230, 40))
    return img


def paste_scaled(canvas, img, rect):
    """把 img 缩放贴进 canvas 的 rect=[x,y,w,h]。"""
    canvas.paste(img.resize((rect[2], rect[3]), Image.LANCZOS), (rect[0], rect[1]))


def make_screen(items, size=(1080, 2100)):
    """items: [(img, [x,y,w,h]), ...] → 合成屏幕 BGR ndarray。"""
    canvas = Image.new("RGB", size, (18, 18, 18))
    for img, rect in items:
        paste_scaled(canvas, img, rect)
    return np.asarray(canvas)[:, :, ::-1].copy()


def slicer_for(rects):
    """slicer_fn 替身：把给定 rect 全部标成图片段（chat_slicer 的返回形状）。"""
    def _fn(_screen):
        return {"messages": [
            {"content_type": "image", "bubble_rect": list(r), "y": r[1],
             "side": "other", "avatar": {"x": 40, "y": r[1], "w": 108, "h": 108}}
            for r in rects], "is_group": True, "avatar_count": len(rects)}
    return _fn


def iou(a, b):
    """[x,y,w,h] 两矩形 IoU。"""
    ix0, iy0 = max(a[0], b[0]), max(a[1], b[1])
    ix1 = min(a[0] + a[2], b[0] + b[2])
    iy1 = min(a[1] + a[3], b[1] + b[3])
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    inter = float((ix1 - ix0) * (iy1 - iy0))
    return inter / float(a[2] * a[3] + b[2] * b[3] - inter)


def _save_thumb(root, img, md5=A_MD5, img_idx=7, talker=TALKER):
    """把缩略图按 AgentDB 落盘约定写进 tmp workspace。"""
    d = os.path.join(str(root), "agentdb", "thumbs", talker)
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, f"{img_idx}_th_{md5}.jpg")
    img.save(p)
    return p


def make_target(md5=A_MD5, msg_id=101):
    return LocateTarget(
        wx_msg_id=msg_id, msg_svr_id=9000 + msg_id, kind="image",
        exact_content="", sender_display="主人", create_time=1700000000000,
        thumb_md5=md5, msgs_from_bottom=0, est_screens=0.0)


@pytest.fixture
def locator(tmp_path):
    """无 chatlog/镜像的 DbLocator（本测试只走图片定位，不查库）。"""
    return DbLocator(None, None, lambda: "", account_dir=ACCT)


@pytest.fixture
def thumbs():
    return make_thumb_a(), make_thumb_b(), make_thumb_c()


# ---------------------------------------------------------------- 命中
def test_locate_hits_correct_bubble(locator, thumbs, tmp_path):
    """A/C/B 同屏（不同缩放）→ 目标是 A → rect 命中 A 的位置（IoU>0.6）。"""
    a, c, b = thumbs
    rects = [[150, 200, 300, 225], [150, 800, 240, 180], [150, 1500, 400, 300]]
    screen = make_screen([(a, rects[0]), (c, rects[1]), (b, rects[2])])
    hit = locator.locate_image_bubble(
        make_target(A_MD5), screen, slicer_fn=slicer_for(rects),
        thumb_img=a, workspace=str(tmp_path))
    assert hit is not None, "应在屏上定位到 A"
    assert iou(hit["rect"], rects[0]) > 0.6, f"rect={hit['rect']} IoU 过低"
    assert hit["score"] >= IMG_MATCH_THRESHOLD
    assert hit["method"].startswith("thumb_template")


def test_locate_hits_when_target_not_first(locator, thumbs, tmp_path):
    """目标 A 在屏上排第 2（y 序）→ 仍按最高分命中（无 k 时）。"""
    a, c, b = thumbs
    rects = [[150, 150, 240, 180], [150, 700, 320, 240], [150, 1400, 260, 195]]
    screen = make_screen([(c, rects[0]), (a, rects[1]), (b, rects[2])])
    hit = locator.locate_image_bubble(
        make_target(A_MD5), screen, slicer_fn=slicer_for(rects),
        thumb_img=a, workspace=str(tmp_path))
    assert hit is not None
    assert iou(hit["rect"], rects[1]) > 0.6, f"rect={hit['rect']}"


def test_locate_scaled_1x_bubble(locator, thumbs, tmp_path):
    """气泡图与缩略图同尺寸（scale=1.0 档）→ 仍命中。"""
    a, _, c = thumbs
    rects = [[200, 300, 200, 150], [200, 900, 260, 195]]
    screen = make_screen([(a, rects[0]), (c, rects[1])])
    hit = locator.locate_image_bubble(
        make_target(A_MD5), screen, slicer_fn=slicer_for(rects),
        thumb_img=a, workspace=str(tmp_path))
    assert hit is not None and iou(hit["rect"], rects[0]) > 0.6


# ---------------------------------------------------------------- 歧义
def test_similar_image_ambiguity_returns_none(locator, thumbs, tmp_path):
    """屏上只有相似图 B、目标 A → 低于阈值 → None（宁缺毋滥）。"""
    a, b, _ = thumbs
    rects = [[150, 900, 300, 225]]
    screen = make_screen([(b, rects[0])])
    hit = locator.locate_image_bubble(
        make_target(A_MD5), screen, slicer_fn=slicer_for(rects),
        thumb_img=a, workspace=str(tmp_path))
    assert hit is None, f"相似图应放弃点开，却命中 {hit}"
    # 阈值可注入：放宽后应能命中（证明是阈值判定而非彻底匹配不上）
    hit2 = locator.locate_image_bubble(
        make_target(A_MD5), screen, slicer_fn=slicer_for(rects),
        thumb_img=a, threshold=0.2, workspace=str(tmp_path))
    assert hit2 is not None and iou(hit2["rect"], rects[0]) > 0.6


# ---------------------------------------------------------------- 多图对齐
def test_multi_image_y_order_alignment(locator, thumbs, tmp_path):
    """多图同屏按 y 序对齐：目标序号 k=1 → 取第 2 个候选（A 的位置）。"""
    c, a, b = thumbs
    rects = [[150, 200, 300, 225], [150, 800, 300, 225], [150, 1400, 300, 225]]
    screen = make_screen([(c, rects[0]), (a, rects[1]), (b, rects[2])])
    hit = locator.locate_image_bubble(
        make_target(A_MD5), screen, slicer_fn=slicer_for(rects), k=1,
        thumb_img=a, workspace=str(tmp_path))
    assert hit is not None and hit["index"] == 1
    assert iou(hit["rect"], rects[1]) > 0.6, f"rect={hit['rect']} 应取第 2 个"


def test_multi_image_k_out_of_range_falls_back_to_score(locator, thumbs, tmp_path):
    """k 越界 → 退化为取最高分（不报错、不误点）。"""
    c, a, b = thumbs
    rects = [[150, 200, 300, 225], [150, 800, 300, 225]]
    screen = make_screen([(c, rects[0]), (a, rects[1])])
    hit = locator.locate_image_bubble(
        make_target(A_MD5), screen, slicer_fn=slicer_for(rects), k=7,
        thumb_img=a, workspace=str(tmp_path))
    assert hit is not None and iou(hit["rect"], rects[1]) > 0.6


def test_no_candidate_returns_none(locator, thumbs, tmp_path):
    """无候选 → None。P0-A（2026-09-09）语义：主候选来自内容区几何分割，
    slicer 为空不再是"屏上无图"的权威（图片气泡无文字→slicer 无 component，
    正是旧实现的根因）。故这里用**空屏**验证"分割与 slicer 均无候选 → None"。
    """
    a, _, _ = thumbs
    screen = make_screen([])  # 空屏：分割无块、slicer 返回空 → 无候选
    assert locator.locate_image_bubble(
        make_target(A_MD5), screen, slicer_fn=lambda _im: {"messages": []},
        thumb_img=a, workspace=str(tmp_path)) is None


# ---------------------------------------------------------------- thumb_local_path
def test_thumb_local_path_convention(tmp_path):
    loc = DbLocator(None, None, lambda: "", account_dir=ACCT)
    d = tmp_path / "agentdb" / "thumbs" / TALKER
    d.mkdir(parents=True)
    p = d / f"7_th_{A_MD5}.jpg"
    p.write_bytes(b"\xff\xd8\xff\xe0fake")
    path, is_device = loc.thumb_local_path(A_MD5, workspace=str(tmp_path),
                                           talker=TALKER, img_idx=7)
    assert is_device is False and os.path.isfile(path)
    assert os.path.basename(path) == f"7_th_{A_MD5}.jpg"
    # 无 talker/img_idx：通配扫描仍能找到
    path2, is_dev2 = loc.thumb_local_path(A_MD5, workspace=str(tmp_path))
    assert is_dev2 is False and path2 == path
    # 未落盘 → 回退设备路径（§十二规则）
    dev, is_dev3 = loc.thumb_local_path(B_MD5, workspace=str(tmp_path))
    assert is_dev3 is True
    assert dev == (f"/data/data/com.tencent.mm/MicroMsg/{ACCT}/image2/"
                   f"{B_MD5[0:2]}/{B_MD5[2:4]}/th_{B_MD5}")
    # 空 md5 → 空路径 + 设备标记（不抛异常）
    assert loc.thumb_local_path("", workspace=str(tmp_path)) == ("", True)


def test_locate_uses_local_thumb_path(locator, thumbs, tmp_path):
    """不给 thumb_img：按 thumb_local_path 从 AgentDB 落盘件读缩略图。"""
    a, _, c = thumbs
    d = tmp_path / "agentdb" / "thumbs" / TALKER
    d.mkdir(parents=True)
    a.save(d / f"7_th_{A_MD5}.jpg")
    rects = [[150, 200, 300, 225], [150, 900, 260, 195]]
    screen = make_screen([(a, rects[0]), (c, rects[1])])
    hit = locator.locate_image_bubble(
        make_target(A_MD5), screen, slicer_fn=slicer_for(rects),
        workspace=str(tmp_path))
    assert hit is not None and iou(hit["rect"], rects[0]) > 0.6


def test_locate_device_only_thumb_returns_none(locator, thumbs, tmp_path):
    """缩略图仅在设备侧（本地无落盘）→ 不碰设备，返回 None。"""
    a, _, _ = thumbs
    rects = [[150, 200, 300, 225]]
    screen = make_screen([(a, rects[0])])
    assert locator.locate_image_bubble(
        make_target(A_MD5), screen, slicer_fn=slicer_for(rects),
        workspace=str(tmp_path)) is None


# ---------------------------------------------------------------- make_tap_fn
class _FakeDev:
    def __init__(self, screen):
        self.screen = screen
        self.taps = []

    def capture_bytes(self):
        return self.screen

    def tap_rect(self, rect):
        self.taps.append((rect.x, rect.y, rect.w, rect.h))
        return (rect.x + rect.w / 2, rect.y + rect.h / 2)


class _FakeTools:
    def __init__(self, dev):
        self.dev = dev


def test_make_tap_fn_taps_inside_rect(locator, thumbs, tmp_path):
    a, c, _ = thumbs
    _save_thumb(tmp_path, a)
    rects = [[150, 200, 300, 225], [150, 900, 260, 195]]
    screen = make_screen([(a, rects[0]), (c, rects[1])])
    dev = _FakeDev(screen)
    tap_fn = locator.make_tap_fn(make_target(A_MD5), _FakeTools(dev),
                                 slicer_fn=slicer_for(rects),
                                 workspace=str(tmp_path))
    assert tap_fn() is True
    assert len(dev.taps) == 1
    x, y, w, h = dev.taps[0]
    assert iou([x, y, w, h], rects[0]) > 0.6
    cx, cy = x + w / 2, y + h / 2
    assert rects[0][0] <= cx <= rects[0][0] + rects[0][2]
    assert rects[0][1] <= cy <= rects[0][1] + rects[0][3]


def test_make_tap_fn_no_hit_returns_false(locator, thumbs, tmp_path):
    """相似图歧义 → tap_fn 返回 False 且**不点屏**。"""
    a, b, _ = thumbs
    rects = [[150, 900, 300, 225]]
    screen = make_screen([(b, rects[0])])
    dev = _FakeDev(screen)
    tap_fn = locator.make_tap_fn(make_target(A_MD5), _FakeTools(dev),
                                 slicer_fn=slicer_for(rects),
                                 workspace=str(tmp_path))
    assert tap_fn() is False
    assert dev.taps == []


def test_make_tap_fn_no_dev_returns_false(locator, thumbs):
    tap_fn = locator.make_tap_fn(make_target(A_MD5),
                                 _FakeTools(None))
    assert tap_fn() is False


# ---------------------------------------------------------------- fetch 集成
def test_fetch_tap_fn_false_reports_not_located(tmp_path):
    """tap_fn 返回 False → fetch 明确报"屏上未定位到目标图片"且不进等待。"""
    waited = []

    class _Adb:
        def shell(self, cmd):
            return ""

        def pull(self, src, dst):
            return b""

    f = ImageFetcher(_Adb(), ACCT, lambda: "", str(tmp_path))
    f.resolve = lambda mid: {"msg_id": mid, "msg_svr_id": 0, "talker": TALKER,
                             "thumb_md5": A_MD5, "full_md5": "", "aeskey": "",
                             "size": 0, "create_time": 0}
    f.wait_for_download = lambda mid, timeout_s=20: waited.append(mid) or None
    r = f.fetch(101, tap_fn=lambda: False)
    assert not r.ok and "未定位到目标图片" in r.error
    assert waited == [], "tap_fn 未命中不应进入等待下载"
    # tap_fn 返回 True 才进等待
    r2 = f.fetch(101, tap_fn=lambda: True)
    assert waited == [101] and "超时" in r2.error


# ====================================================================
# R4 执行层审查修正（2026-09-09，真实数据 7.7 万条库 + 37 屏真 OCR）
# ====================================================================

GROUP = "10000000001@chatroom"
FRIEND = "wxid_friend_r4"
SESSION_GROUP = "R4群"
SESSION_FRIEND = "R4好友"


def _make_chatlog(path, mappings):
    """sessions + wxid_map 最小 schema（mappings: [(wxid, session_name)]）。"""
    import sqlite3
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE sessions (session_id INTEGER PRIMARY KEY,"
                 " name TEXT NOT NULL, is_group INTEGER DEFAULT 0)")
    conn.execute("CREATE TABLE wxid_map (wxid TEXT PRIMARY KEY,"
                 " session_id INTEGER, kind TEXT, names_json TEXT,"
                 " created_ts REAL, updated_ts REAL)")
    for i, (wxid, name) in enumerate(mappings, 1):
        conn.execute("INSERT INTO sessions VALUES (?,?,?)",
                     (i, name, 1 if wxid.endswith("@chatroom") else 0))
        conn.execute("INSERT INTO wxid_map VALUES (?,?,?, '[]', 0, 0)",
                     (wxid, i, "group" if wxid.endswith("@chatroom")
                      else "friend"))
    conn.commit()
    return conn


def _make_identity():
    from src.interaction.dbchain.identity import IdentityBook
    idb = IdentityBook()
    idb._profiles = {"wxid_alice_r4": {"remark": "爱丽丝", "nickname": "Alice",
                                       "alias": "", "type": 4}}
    idb._room_members = {GROUP: {"wxid_alice_r4": "群昵称A"}}
    idb._room_names = {GROUP: "R4群"}
    return idb


def _make_mirror8(path, rows):
    """完整 message 表（8 列）：rows=(msgId, msgSvrId, type, isSend,
    createTime, talker, content, imgPath)。"""
    import sqlite3
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE message (msgId INTEGER PRIMARY KEY,"
                 " msgSvrId INTEGER, type INTEGER, isSend INTEGER,"
                 " createTime INTEGER, talker TEXT, content TEXT,"
                 " imgPath TEXT)")
    conn.executemany("INSERT INTO message VALUES (?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    return conn


def _quote_xml(title, ref_content, svrid=998877):
    return ('<msg><appmsg><type>57</type><title>%s</title><refermsg>'
            '<svrid>%s</svrid><displayname>Alice</displayname>'
            '<content>%s</content></refermsg></appmsg></msg>'
            % (title, svrid, ref_content))


@pytest.fixture
def loc_env(tmp_path):
    """resolve_target 用的 env（chatlog + identity + 空镜像路径）。"""
    mirror = str(tmp_path / "mirror_r4.db")
    chatlog = _make_chatlog(str(tmp_path / "chatlog_r4.db"),
                            [(GROUP, SESSION_GROUP), (FRIEND, SESSION_FRIEND)])
    loc = DbLocator(chatlog, _make_identity(), lambda: mirror)
    return {"mirror": mirror, "loc": loc, "chatlog": chatlog}


# ---------------------------------------------------------------- Fix 1 [P1]
def test_resolve_target_prefers_own_content_over_later_quote(loc_env):
    """R4 P1：目标被更晚的 quote 行引用时，必须命中**目标自身**那条。

    实例：needle「臣妾和有太阳」(msgId 77017) 旧实现命中 msgId 77026 的 quote
    行（ref_content 含该文本、且扫描 msgId DESC）→ 引用错消息。
    """
    _make_mirror8(loc_env["mirror"], [
        (100, 9100, 1, 0, 1000, GROUP, "wxid_alice_r4:\n臣妾和有太阳", ""),
        (101, 9101, 49, 0, 2000, GROUP,
         _quote_xml("现在是恒纪元吗", "臣妾和有太阳"), ""),
    ])
    t = loc_env["loc"].resolve_target(SESSION_GROUP, "臣妾和有太阳")
    assert t is not None
    assert t.wx_msg_id == 100, "必须命中目标自身，不能命中引用它的更晚消息"
    assert t.kind == "text"


def test_resolve_target_ref_content_only_as_fallback(loc_env):
    """目标自身不在库、只有引用它的 quote 行时才退用 ref_content。"""
    _make_mirror8(loc_env["mirror"], [
        (101, 9101, 49, 0, 2000, GROUP,
         _quote_xml("回复内容", "被引用的那句话"), ""),
    ])
    t = loc_env["loc"].resolve_target(SESSION_GROUP, "被引用的那句话")
    assert t is not None and t.wx_msg_id == 101 and t.kind == "quote"
    assert t.exact_content == "回复内容"     # 屏上可见正文


def test_resolve_target_short_needle_length_floor(loc_env):
    """R4 P1：短 needle（norm<4）不得靠**包含**命中更晚的长消息。"""
    _make_mirror8(loc_env["mirror"], [
        (2, 9002, 1, 0, 2000, FRIEND, "嗯嗯好的我知道啦", ""),
    ])
    assert loc_env["loc"].resolve_target(SESSION_FRIEND, "嗯嗯") is None
    # 库里有精确相等的那条时命中它（精确相等不受长度下限影响）
    # 注意：locator 的镜像连接是 mode=ro，写入必须另开可写连接
    import sqlite3
    conn = sqlite3.connect(loc_env["mirror"])
    conn.execute("INSERT INTO message VALUES (?,?,?,?,?,?,?,?)",
                 (1, 9001, 1, 0, 1000, FRIEND, "嗯嗯", ""))
    conn.commit(); conn.close()
    t = loc_env["loc"].resolve_target(SESSION_FRIEND, "嗯嗯")
    assert t is not None and t.wx_msg_id == 1


def test_resolve_target_exact_short_equality_still_hits(loc_env):
    """精确相等（归一化后）的短文本仍命中（下限只挡包含匹配）。"""
    _make_mirror8(loc_env["mirror"], [
        (1, 9001, 1, 0, 1000, FRIEND, "早上好", ""),
        (2, 9002, 1, 0, 2000, FRIEND, "别的", ""),
    ])
    t = loc_env["loc"].resolve_target(SESSION_FRIEND, "早上好")
    assert t is not None and t.wx_msg_id == 1


def test_resolve_target_fills_is_send_and_is_group(loc_env):
    """LocateTarget 带上 is_send / is_group（短文本方向兜底依赖它）。"""
    _make_mirror8(loc_env["mirror"], [
        (1, 9001, 1, 0, 1000, GROUP, "wxid_alice_r4:\n群里的长消息内容在这里", ""),
        (2, 9002, 1, 1, 2000, GROUP, "我自己发的长消息内容在这里", ""),
        (3, 9003, 1, 0, 3000, FRIEND, "私聊的长消息内容在这里", ""),
    ])
    t1 = loc_env["loc"].resolve_target(SESSION_GROUP, "群里的长消息内容在这里")
    assert t1 is not None and t1.is_group is True and t1.is_send == 0
    t2 = loc_env["loc"].resolve_target(SESSION_GROUP, "我自己发的长消息内容在这里")
    assert t2 is not None and t2.is_group is True and t2.is_send == 1
    t3 = loc_env["loc"].resolve_target(SESSION_FRIEND, "私聊的长消息内容在这里")
    assert t3 is not None and t3.is_group is False


# ---------------------------------------------------------------- Fix 2 [P2]
class TestSubstrSlack:
    """R4 P2：needle 是更长气泡的子串时（长度差 >20%）不算文本命中。"""

    def test_long_bubble_no_longer_anchors(self):
        from src.interaction.dbchain.locate import weak_match
        # 实测误锚：needle「两周100h」命中长气泡「群友丁：两周100h」
        assert weak_match("群友丁：两周100h", "两周100h") is False
        # 长度接近（差 ≤20%）仍算命中
        assert weak_match("两周100h的记录", "两周100h") is False  # 11 vs 7 = 57%
        assert weak_match("两周100h", "两周100h") is True
        assert weak_match("两周100h啦", "两周100h") is True       # 9 vs 7 = 28%?

    def test_match_bubbles_needs_sender_for_long_sub(self):
        from src.interaction.dbchain.locate import match_bubbles, LocateTarget
        # 目标发送者是「爱丽丝」，气泡里出现的是别人「群友丁」→ 无佐证
        t = LocateTarget(
            wx_msg_id=1, msg_svr_id=1, kind="text",
            exact_content="两周100h", sender_display="爱丽丝",
            create_time=0, thumb_md5="", msgs_from_bottom=0,
            est_screens=0.0, is_send=0, is_group=True)
        items = [{"text": "群友丁：两周100h", "cx": 300, "cy": 400, "h": 45}]
        assert match_bubbles(items, t) is None        # 长度差过大 + 无 sender 佐证
        items2 = [
            {"text": "爱丽丝", "cx": 200, "cy": 360, "h": 45},
            {"text": "两周100h", "cx": 300, "cy": 410, "h": 45},
        ]
        hit = match_bubbles(items2, t)                # 同气泡 sender 佐证 → 命中
        assert hit is not None and "两周100h" in hit["text"]


# ---------------------------------------------------------------- Fix 3 [P2]
class TestSenderGuardDirectionFallback:
    """R4 P2：私聊/自己消息不渲染昵称 → 用气泡左右方向兜底。"""

    def _t(self, content, is_group, is_send, sender="好友"):
        from src.interaction.dbchain.locate import LocateTarget
        return LocateTarget(
            wx_msg_id=1, msg_svr_id=1, kind="text", exact_content=content,
            sender_display=sender, create_time=0, thumb_md5="",
            msgs_from_bottom=0, est_screens=0.0,
            is_send=is_send, is_group=is_group)

    def test_private_chat_short_text_hits_by_direction(self):
        from src.interaction.dbchain.locate import match_bubbles
        items = [{"text": "聊点别的嘛", "cx": 300, "cy": 400, "h": 45}]
        hit = match_bubbles(items, self._t("聊点别的嘛", False, 0))
        assert hit is not None and hit.get("low_confidence") is True
        # 方向不符（气泡在右侧，但是对方消息）→ 不认
        items_r = [{"text": "聊点别的嘛", "cx": 800, "cy": 400, "h": 45}]
        assert match_bubbles(items_r, self._t("聊点别的嘛", False, 0)) is None

    def test_self_message_hits_by_direction(self):
        from src.interaction.dbchain.locate import match_bubbles
        items_r = [{"text": "聊点别的嘛", "cx": 800, "cy": 400, "h": 45}]
        assert match_bubbles(items_r, self._t("聊点别的嘛", True, 1)) is not None
        items_l = [{"text": "聊点别的嘛", "cx": 300, "cy": 400, "h": 45}]
        assert match_bubbles(items_l, self._t("聊点别的嘛", True, 1)) is None

    def test_group_other_still_requires_sender(self):
        """群聊他人消息：无昵称佐证仍跳过（旧行为保留，防误锚）。"""
        from src.interaction.dbchain.locate import match_bubbles
        items = [{"text": "聊点别的嘛", "cx": 300, "cy": 400, "h": 45}]
        assert match_bubbles(items, self._t("聊点别的嘛", True, 0)) is None
        items_ok = [
            {"text": "爱丽丝", "cx": 200, "cy": 360, "h": 45},
            {"text": "聊点别的嘛", "cx": 300, "cy": 410, "h": 45},
        ]
        assert match_bubbles(items_ok, self._t("聊点别的嘛", True, 0,
                                               sender="爱丽丝")) is not None


# ---------------------------------------------------------------- Fix 4 [P2]
class TestClusterLineHeight:
    """R4 P2：行高用 OCR 项 h 估（真 OCR 同线 dy 仅 0.6–1.2px）。"""

    def test_multiline_bubble_not_split_with_h(self):
        from src.interaction.dbchain.locate import _cluster_bubbles
        # 同一视觉行两个 OCR 项（dy=1）+ 下一行（dy=55）：有 h 时不应被拆
        items = [
            {"text": "第一行前半", "cx": 300, "cy": 400, "h": 45},
            {"text": "第一行后半", "cx": 500, "cy": 401, "h": 45},
            {"text": "第二行内容", "cx": 300, "cy": 456, "h": 45},
        ]
        bubbles = _cluster_bubbles(items)
        assert len(bubbles) == 1, "多行气泡被拆碎（R4 实测 37/37 屏）"
        assert "第二行内容" in bubbles[0]["text"]

    def test_separate_messages_still_split_with_h(self):
        from src.interaction.dbchain.locate import _cluster_bubbles
        items = [
            {"text": "第一条消息", "cx": 300, "cy": 400, "h": 45},
            {"text": "第二条消息", "cx": 300, "cy": 700, "h": 45},
        ]
        assert len(_cluster_bubbles(items)) == 2

    def test_legacy_no_h_keeps_old_behavior(self):
        """无 h 字段（样本 .ocr.json / 老替身）保持旧算法，不回归。"""
        from src.interaction.dbchain.locate import _cluster_bubbles
        items = [{"text": "第一行内容", "cx": 300, "cy": 400},
                 {"text": "第二行内容", "cx": 300, "cy": 440}]
        assert len(_cluster_bubbles(items)) == 1     # dy=40 < 50 阈值
        # 旧算法阈值 = min(dys)*1.8（dy=60 → 108），故 60 仍合并；
        # 远距离消息（dy=200 > 120 被过滤 → 回退 55*1.8=99）才拆开
        items2 = [{"text": "第一条消息", "cx": 300, "cy": 400},
                  {"text": "第二条消息", "cx": 300, "cy": 600}]
        assert len(_cluster_bubbles(items2)) == 2


# ---------------------------------------------------------------- Fix 5 [P1] bundle_sender
class _R4Nav:
    class _R:
        success = True
        error = None

    def enter_session(self, s):
        return self._R()


class _R4Sender:
    def send(self, session, text):
        return True


class _R4Dev:
    def __init__(self):
        self.shots = 0

    def capture_bytes(self):
        self.shots += 1
        return b"fake"


class _R4Tools:
    def __init__(self, dev):
        self.dev = dev
        self.scrolls = []

    def scroll_up(self):
        self.scrolls.append("up")

    def scroll_down(self):
        self.scrolls.append("down")


class _R4Locator:
    """按脚本返回 target（None = 未命中）。"""

    def __init__(self, target=None):
        self.target = target
        self.calls = []

    def resolve_target(self, session, match_text):
        self.calls.append((session, match_text))
        return self.target


def _r4_target(exact="这是一条足够长的目标消息内容用于测试", is_group=True,
               is_send=0):
    from src.interaction.dbchain.locate import LocateTarget
    return LocateTarget(
        wx_msg_id=10, msg_svr_id=10, kind="text", exact_content=exact,
        sender_display="爱丽丝", create_time=0, thumb_md5="",
        msgs_from_bottom=30, est_screens=30 / 7,
        is_send=is_send, is_group=is_group)


def _r4_bs(target, monkeypatch, ocr_screens=None, ocr_exc=False,
           quote_result=None, with_rect_support=True):
    """构造 BundleSender + 打桩 quote_reply/_default_ocr，返回 (bs, tools, seen)。"""
    import src.interaction.ports.android.action.quote_reply as qr_mod
    from src.interaction.sender.bundle_sender import BundleSender

    tools = _R4Tools(_R4Dev())
    bs = BundleSender(_R4Sender(), _R4Nav(), tools)
    bs._sleep = lambda _s: None          # 测试不真等
    bs._rand = lambda lo, hi: lo
    bs.set_locator(_R4Locator(target))
    seen = {"matches": [], "rects": [], "ocr_calls": 0}
    screens = list(ocr_screens or [])
    it = iter(screens)

    def fake_ocr(_img):
        seen["ocr_calls"] += 1
        if ocr_exc:
            raise RuntimeError("ocr boom")
        try:
            return next(it)
        except StopIteration:
            return []

    monkeypatch.setattr(qr_mod, "_default_ocr", fake_ocr)

    if with_rect_support:
        def fake_quote_reply(dev, match_text=None, reply_text=None,
                             sleep_fn=None, ocr_fn=None, target_rect=None):
            seen["matches"].append(match_text)
            seen["rects"].append(target_rect)
            return quote_result or {"ok": True, "step": "sent",
                                    "verified": True}
    else:
        def fake_quote_reply(dev, match_text=None, reply_text=None,
                             sleep_fn=None, ocr_fn=None):
            seen["matches"].append(match_text)
            seen["rects"].append(None)
            return quote_result or {"ok": True, "step": "sent",
                                    "verified": True}

    monkeypatch.setattr(qr_mod, "quote_reply", fake_quote_reply)
    return bs, tools, seen


def test_r4_no_match_text_override(monkeypatch):
    """R4 P1：DB 原文**不覆盖**决策层原始 match_text（只记日志）。"""
    target = _r4_target()
    bs, _tools, seen = _r4_bs(
        target, monkeypatch,
        ocr_screens=[[{"text": target.exact_content, "cx": 300, "cy": 400,
                       "h": 45}]])
    r = bs.submit_bundle("s", '<reply><quote match="决策层原文"/>'
                             '<text>回</text></reply>')
    assert r.ok
    assert seen["matches"] == ["决策层原文"], "match_text 被 DB 原文覆盖了"


def test_r4_hit_rect_passed_to_long_press(monkeypatch):
    """R4 P1：迭代命中后把气泡 rect 交给 quote_reply（不再重新找）。"""
    target = _r4_target()
    bs, _tools, seen = _r4_bs(
        target, monkeypatch,
        ocr_screens=[[{"text": target.exact_content, "cx": 300, "cy": 400,
                       "h": 45}]])
    r = bs.submit_bundle("s", '<reply><quote match="目标"/>'
                             '<text>回</text></reply>')
    assert r.ok
    rect = seen["rects"][0]
    assert rect is not None, "命中 rect 未交给长按"
    # 气泡 rect 由 match_bubbles 按 cx/cy 外扩（±30/±20）而来
    assert 270 <= rect.x <= 300 and 380 <= rect.y <= 400
    assert rect.w > 0 and rect.h > 0


def test_r4_old_quote_reply_signature_still_works(monkeypatch):
    """quote_reply 无 target_rect 参数（旧签名/替身）→ 回退文本定位，不抛。"""
    target = _r4_target()
    bs, _tools, seen = _r4_bs(
        target, monkeypatch,
        ocr_screens=[[{"text": target.exact_content, "cx": 300, "cy": 400,
                       "h": 45}]],
        with_rect_support=False)
    r = bs.submit_bundle("s", '<reply><quote match="目标"/>'
                             '<text>回</text></reply>')
    assert r.ok and seen["rects"] == [None]


def test_r4_ocr_consecutive_errors_abort_iteration(monkeypatch):
    """R4 P1：OCR 连续异常 2 次即放弃迭代（不再白滚 10 屏）。"""
    target = _r4_target()
    bs, tools, seen = _r4_bs(target, monkeypatch, ocr_exc=True)
    r = bs.submit_bundle("s", '<reply><quote match="目标"/>'
                             '<text>回</text></reply>')
    assert r.ok
    assert seen["ocr_calls"] == 2, "OCR 异常 2 次后应停止迭代"
    # 迭代 1 屏（首屏异常不滚、第二屏异常即 break）→ 旧兜底最多 4 屏
    assert tools.scrolls.count("up") <= 4
    assert len(seen["matches"]) >= 1


def test_r4_miss_iteration_only_one_extra_screen(monkeypatch):
    """R4 P1：迭代 10 屏未命中 → 旧兜底只补 1 屏（总 11 屏，非 14）。"""
    target = _r4_target(exact="找不到的目标消息内容足够长用于测试")
    screens = [[{"text": f"无关内容{i}足够长", "cx": 300, "cy": 400, "h": 45}]
               for i in range(10)]
    bs, tools, seen = _r4_bs(target, monkeypatch, ocr_screens=screens,
                             quote_result={"ok": False,
                                           "step": "find_target",
                                           "error": "没找到"})
    r = bs.submit_bundle("s", '<reply><quote match="目标"/>'
                             '<text>回</text></reply>')
    assert r.ok
    assert len(tools.scrolls) == 11, f"应为 10+1 屏，实际 {len(tools.scrolls)}"
    assert tools.scrolls[:10] == ["up"] * 10
    assert tools.scrolls[10:] == ["up"] * 1
    assert len(seen["matches"]) == 2      # 首次 + 1 屏兜底


def test_r4_quote_reply_target_rect_skips_find_target(monkeypatch):
    """R4 P1：quote_reply 支持 target_rect 时直接长按该 rect，不重新找目标。"""
    import src.interaction.ports.android.action.quote_reply as qr_mod
    from src.interaction.ports.android.device.random_touch import Rect

    presses = []

    class _Dev:
        def capture_bytes(self):
            return b"fake"

        def long_press_rect(self, rect):
            presses.append(rect)
            return (rect.x + rect.w / 2, rect.y + rect.h / 2)

        def clear_text(self):
            pass

    monkeypatch.setattr(qr_mod, "detect_longpress_menu",
                        lambda _img, _it, **_kw: None)
    parsed = []

    def fake_parse(*_a, **_k):
        parsed.append(1)
        return (None, [], None, None, None)     # 无 elements → find_target 失败

    monkeypatch.setattr(qr_mod, "parse_chat", fake_parse)
    rect = Rect(150, 800, 300, 200)
    r = qr_mod.quote_reply(_Dev(), match_text="目标消息内容", reply_text="回",
                           ocr_fn=lambda _img: [], sleep_fn=lambda _s: None,
                           target_rect=rect)
    assert r["ok"] is False and r["step"] == "detect_menu", r
    assert presses and presses[0] is rect, "未按注入的 rect 长按"
    assert parsed == [], "给了 target_rect 不应再解析屏幕找目标"

    # 不传 target_rect：仍走 find_target（无 elements → find_target 失败）
    r2 = qr_mod.quote_reply(_Dev(), match_text="目标消息内容", reply_text="回",
                            ocr_fn=lambda _img: [], sleep_fn=lambda _s: None)
    assert r2["ok"] is False and r2["step"] == "find_target", r2
    assert len(parsed) == 1


def test_r4_quote_reply_signature_has_target_rect():
    """防回归：quote_reply 必须暴露 target_rect 参数。"""
    import inspect
    import src.interaction.ports.android.action.quote_reply as qr_mod
    assert "target_rect" in inspect.signature(qr_mod.quote_reply).parameters


# ---------------------------------------------------------------- Fix 6 [P2] fetch
class _ScriptAdb:
    """可编程 fake adb：stat_sizes 按调用序返回，ls_out 作为 ls -l 输出。"""

    def __init__(self, stat_sizes=None, ls_out=""):
        self.stat_sizes = list(stat_sizes or [])
        self.ls_out = ls_out
        self.stat_calls = 0

    def shell(self, cmd):
        if cmd.strip().startswith("stat"):
            self.stat_calls += 1
            if self.stat_sizes:
                v = self.stat_sizes.pop(0)
                return f"{v}\n" if v is not None else ""
            return ""
        if "ls -l" in cmd:
            return self.ls_out
        return ""

    def pull(self, src, dst):
        return b""


def _fetch_env(tmp_path, adb, rows=None):
    import sqlite3
    mirror = str(tmp_path / "m.db")
    conn = _make_mirror8(mirror, rows or [
        (101, 9101, 3, 0, 1000, TALKER,
         f'<msg><img md5="{"a" * 32}" aeskey="k" length="100"/></msg>',
         f"THUMBNAIL_DIRPATH://th_{A_MD5}")])
    chatlog = str(tmp_path / "c.db")
    cconn = sqlite3.connect(chatlog)
    cconn.execute("CREATE TABLE dbchain_msgs (wx_msg_id INTEGER PRIMARY KEY,"
                  " fetched INTEGER DEFAULT 0)")
    cconn.execute("INSERT INTO dbchain_msgs (wx_msg_id, fetched) VALUES (101, 0)")
    cconn.commit()
    f = ImageFetcher(adb, ACCT, lambda: mirror, str(tmp_path / "media"),
                     chatlog_conn=cconn, sleep=lambda _s: None)
    return f, conn, cconn


def test_r4_check_local_unstable_file_returns_none(tmp_path):
    """R4 P2：微信正在写同名文件（size 变化）→ check_local 不认。"""
    adb = _ScriptAdb(stat_sizes=[100, 200, 300, 400, 500, 600])
    f, conn, cconn = _fetch_env(tmp_path, adb)
    try:
        assert f.check_local(101) is None
    finally:
        conn.close(); cconn.close()


def test_r4_check_local_stable_file_hits(tmp_path):
    adb = _ScriptAdb(stat_sizes=[4096] * 8)
    f, conn, cconn = _fetch_env(tmp_path, adb)
    try:
        assert f.check_local(101) == f._full_device_path(
            f.resolve(101))
    finally:
        conn.close(); cconn.close()


def test_r4_pull_md5_mismatch_marks_failure_no_fetched(tmp_path):
    """R4 P2：md5 不匹配 → ok=False 且不回写 fetched=1（留重试路径）。"""
    import hashlib
    data = b"\xff\xd8\xff\xe0" + b"z" * 64
    actual = hashlib.md5(data).hexdigest()
    adb = _ScriptAdb(stat_sizes=[len(data)] * 4)
    f, conn, cconn = _fetch_env(tmp_path, adb)
    # pull 落盘：让 fake pull 真正写文件
    def pull(src, dst):
        with open(dst, "wb") as fh:
            fh.write(data)
    adb.pull = pull
    try:
        r = f.pull_full(101, "/dev/whatever.jpg")
        assert r.ok is False
        assert r.md5_verified is False
        assert "md5 不匹配" in r.error
        row = cconn.execute("SELECT fetched FROM dbchain_msgs"
                            " WHERE wx_msg_id=101").fetchone()
        assert row[0] == 0, "md5 不匹配不应回写 fetched=1"
    finally:
        conn.close(); cconn.close()


def test_r4_wait_legacy_name_requires_matching_svrid(tmp_path):
    """R4 P2：老图名 SERVERID:/<svrid> 必须与目标 msgSvrId 一致。"""
    d = (f"/data/data/com.tencent.mm/MicroMsg/{ACCT}/image2/"
         f"{A_MD5[0:2]}/{A_MD5[2:4]}")
    # 目录里只有别的消息的老图 → 不认
    adb = _ScriptAdb(
        ls_out="-rw-rw---- 1 u u 5000 2026-09-01 10:00 SERVERID:12345\n")
    f, conn, cconn = _fetch_env(tmp_path, adb)
    try:
        assert f.wait_for_download(101, timeout_s=0) is None
        # svrid 一致 → 命中（ls -l 目录输出只有文件名）
        adb.ls_out = "-rw-rw---- 1 u u 5000 2026-09-01 10:00 SERVERID:9101\n"
        assert f.wait_for_download(101, timeout_s=1) == f"{d}/SERVERID:9101"
    finally:
        conn.close(); cconn.close()


# ====================================================================
# W5 联调缺口：AgentDBLocator / AgentDBImageFetcher（dbchain 主链路不写 chatlog）
# ====================================================================

def _agentdb(tmp_path, sessions=(), messages=()):
    """造 tmp AgentDB：sessions=(talker, kind, name, msg_cursor, img_cursor)，
    messages=dict(talker,seq,wx_msg_id,msg_svr_id,ts,sender_wxid,group_nick,
    is_mine,kind,text,extra,img_idx,thumb_path,fetch_status)。"""
    import json as _json
    from src.interaction.dbchain.agentdb import AgentDB
    db = AgentDB(str(tmp_path / "agent.db"))
    for tk, kind, name, mcur, icur in sessions:
        db.conn.execute("INSERT INTO sessions(talker,kind,name,msg_cursor,"
                        " img_cursor) VALUES(?,?,?,?,?)",
                        (tk, kind, name, mcur, icur))
    for m in messages:
        db.conn.execute(
            "INSERT INTO messages(talker,seq,wx_msg_id,msg_svr_id,ts,"
            " sender_wxid,sender_group_nick,sender_nickname,sender_remark,"
            " is_mine,kind,text,extra_json,img_idx,thumb_path,full_path,"
            " fetch_status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (m["talker"], m["seq"], m["wx_msg_id"], m.get("msg_svr_id", 0),
             m.get("ts", 1000), m.get("sender_wxid", ""),
             m.get("group_nick", ""), m.get("nickname", ""),
             m.get("remark", ""), m.get("is_mine", 0), m.get("kind", "text"),
             m.get("text", ""), _json.dumps(m.get("extra", {})),
             m.get("img_idx", 0), m.get("thumb_path", ""),
             m.get("full_path", ""), m.get("fetch_status", "")))
    db.conn.commit()
    return db


def _adb_locator(db, tmp_path):
    from src.interaction.dbchain.locate import AgentDBLocator
    return AgentDBLocator(agentdb=db, identity=_make_identity())


def test_adb_locator_wiring_signatures(tmp_path):
    """main.py 的两种探测签名都能构造（kwargs / 位置参数）。"""
    from src.interaction.dbchain.locate import AgentDBLocator, DbLocator
    db = _agentdb(tmp_path, sessions=[(GROUP, "chatroom", SESSION_GROUP, 0, 0)])
    idb = _make_identity()
    a = AgentDBLocator(agentdb=db, identity=idb)
    b = AgentDBLocator(db, idb)
    assert isinstance(a, DbLocator) and isinstance(b, DbLocator)
    # 图片定位能力继承自 DbLocator（main.py 的 locator 同时供 make_tap_fn 用）
    for name in ("locate_image_bubble", "make_tap_fn", "thumb_local_path",
                 "thumb_device_path", "plan_scroll"):
        assert callable(getattr(a, name))
    # 不读镜像：mirror_path_provider 缺省也不炸
    assert a._open_mirror() is None or True


def test_adb_locator_own_content_beats_later_quote(tmp_path):
    """R4 P1 在 AgentDB 路径同样生效：目标自身优先于引用它的更晚消息。"""
    db = _agentdb(tmp_path,
                  sessions=[(GROUP, "chatroom", SESSION_GROUP, 3, 0)],
                  messages=[
                      {"talker": GROUP, "seq": 1, "wx_msg_id": 100,
                       "sender_wxid": "wxid_alice_r4", "group_nick": "群昵称A",
                       "kind": "text", "text": "臣妾和有太阳"},
                      {"talker": GROUP, "seq": 2, "wx_msg_id": 101,
                       "sender_wxid": "wxid_other", "group_nick": "别人",
                       "kind": "quote", "text": "现在是恒纪元吗",
                       "extra": {"ref_content": "臣妾和有太阳",
                                 "ref_svrid": "9100"}},
                  ])
    loc = _adb_locator(db, tmp_path)
    t = loc.resolve_target(SESSION_GROUP, "臣妾和有太阳")
    assert t is not None and t.wx_msg_id == 100
    assert t.kind == "text" and t.exact_content == "臣妾和有太阳"
    assert t.sender_display == "群昵称A"
    assert t.talker == GROUP and t.is_group is True
    assert t.msgs_from_bottom == 1
    assert t.est_screens == pytest.approx(1 / 7)


def test_adb_locator_ref_content_fallback_only(tmp_path):
    """目标自身不在库、只有引用它的 quote 行时才退用 ref_content。"""
    db = _agentdb(tmp_path,
                  sessions=[(GROUP, "chatroom", SESSION_GROUP, 1, 0)],
                  messages=[{"talker": GROUP, "seq": 1, "wx_msg_id": 101,
                             "sender_wxid": "wxid_other", "group_nick": "别人",
                             "kind": "quote", "text": "回复内容",
                             "extra": {"ref_content": "被引用的那句话",
                                       "ref_svrid": "9100"}}])
    t = _adb_locator(db, tmp_path).resolve_target(
        SESSION_GROUP, "被引用的那句话")
    assert t is not None and t.wx_msg_id == 101 and t.kind == "quote"
    assert t.exact_content == "回复内容"


def test_adb_locator_length_floor(tmp_path):
    """长度下限：短 needle 不得靠包含命中更晚的长消息。"""
    db = _agentdb(tmp_path,
                  sessions=[(GROUP, "chatroom", SESSION_GROUP, 1, 0)],
                  messages=[{"talker": GROUP, "seq": 1, "wx_msg_id": 200,
                             "kind": "text", "text": "嗯嗯好的我知道啦"}])
    loc = _adb_locator(db, tmp_path)
    assert loc.resolve_target(SESSION_GROUP, "嗯嗯") is None


def test_adb_locator_resolve_quote_ref(tmp_path):
    """引用回链：msgSvrId 精确命中（talker 或会话名都能传）。"""
    db = _agentdb(tmp_path,
                  sessions=[(GROUP, "chatroom", SESSION_GROUP, 2, 0)],
                  messages=[{"talker": GROUP, "seq": 1, "wx_msg_id": 100,
                             "msg_svr_id": 998877, "kind": "text",
                             "text": "原消息内容"}])
    loc = _adb_locator(db, tmp_path)
    t = loc.resolve_quote_ref(GROUP, "998877")
    assert t is not None and t.wx_msg_id == 100 and t.msg_svr_id == 998877
    t2 = loc.resolve_quote_ref(SESSION_GROUP, 998877)      # 显示名也认
    assert t2 is not None and t2.wx_msg_id == 100
    assert loc.resolve_quote_ref(GROUP, "111111") is None


def test_adb_locator_same_name_different_talker(tmp_path):
    """同名会话（不同 talker/wxid）：取最近活跃并可用 talker 精确回链。"""
    t1, t2 = "wxid_same_1", "wxid_same_2"
    db = _agentdb(tmp_path,
                  sessions=[(t1, "private", "小明", 5, 0),
                            (t2, "private", "小明", 99, 0)],
                  messages=[
                      {"talker": t1, "seq": 1, "wx_msg_id": 1, "kind": "text",
                       "text": "第一个小明的消息内容", "sender_wxid": t1},
                      {"talker": t2, "seq": 1, "wx_msg_id": 2, "kind": "text",
                       "text": "第二个小明的消息内容", "sender_wxid": t2},
                  ])
    loc = _adb_locator(db, tmp_path)
    # 同名 → 取 msg_cursor 最大的 t2
    assert loc._talker_for_session("小明") == t2
    t = loc.resolve_target("小明", "第二个小明的消息内容")
    assert t is not None and t.talker == t2 and t.is_group is False
    # 显式给 talker 不受同名影响
    t1_hit = loc.resolve_target(t1, "第一个小明的消息内容")
    assert t1_hit is not None and t1_hit.talker == t1


def test_adb_locator_same_nickname_different_wxid(tmp_path):
    """同名不同 wxid：显示名取**行内快照**，不会互相串。"""
    db = _agentdb(tmp_path,
                  sessions=[(GROUP, "chatroom", SESSION_GROUP, 2, 0)],
                  messages=[
                      {"talker": GROUP, "seq": 1, "wx_msg_id": 1,
                       "sender_wxid": "wxid_x", "nickname": "同名",
                       "group_nick": "同名A", "kind": "text",
                       "text": "第一条消息内容在这里"},
                      {"talker": GROUP, "seq": 2, "wx_msg_id": 2,
                       "sender_wxid": "wxid_y", "nickname": "同名",
                       "group_nick": "同名B", "kind": "text",
                       "text": "第二条消息内容在这里"},
                  ])
    loc = _adb_locator(db, tmp_path)
    a = loc.resolve_target(SESSION_GROUP, "第一条消息内容在这里")
    b = loc.resolve_target(SESSION_GROUP, "第二条消息内容在这里")
    assert a.sender_display == "同名A"
    assert b.sender_display == "同名B"


def test_adb_locator_burst_img_idx_alignment(tmp_path):
    """连发图 img_idx：目标在第 2 张 → 自动序号 k=1 → 命中屏上第 2 个候选。"""
    md5s = [A_MD5, B_MD5, C_MD5]
    ws = tmp_path / "workspace"
    msgs = []
    for i, md5 in enumerate(md5s, 1):
        msgs.append({"talker": GROUP, "seq": i, "wx_msg_id": 300 + i,
                     "kind": "image", "img_idx": i,
                     "extra": {"thumb_md5": md5}})
    db = _agentdb(tmp_path, sessions=[(GROUP, "chatroom", SESSION_GROUP, 3, 3)],
                  messages=msgs)
    # 三张缩略图按 AgentDB 命名落盘（走确定路径，无需 thumb_path）
    a, b, c = make_thumb_a(), make_thumb_b(), make_thumb_c()
    _save_thumb(ws, a, md5=A_MD5, img_idx=1, talker=GROUP)
    _save_thumb(ws, b, md5=B_MD5, img_idx=2, talker=GROUP)
    _save_thumb(ws, c, md5=C_MD5, img_idx=3, talker=GROUP)
    loc = _adb_locator(db, tmp_path)
    target = loc.resolve_target(SESSION_GROUP, A_MD5)   # image 指纹命中第 1 张
    assert target is not None and target.img_idx == 1
    # 屏上 y 序 == DB seq 序（A, B, C）——连发图对齐的前提
    rects = [[150, 200, 300, 225], [150, 800, 300, 225],
             [150, 1400, 300, 225]]
    screen = make_screen([(a, rects[0]), (b, rects[1]), (c, rects[2])])
    assert loc._align_index(target, [0, 0, 0], None) == 0   # 连发第 1 张 → k=0
    hit = loc.locate_image_bubble(
        target, screen, slicer_fn=slicer_for(rects), workspace=str(ws))
    assert hit is not None and hit["index"] == 0
    assert iou(hit["rect"], rects[0]) > 0.6
    # 目标是第 2 张（B）→ k=1 → 命中屏上第 2 个候选
    target_b = loc.resolve_target(SESSION_GROUP, B_MD5)
    assert target_b is not None and target_b.img_idx == 2
    assert loc._align_index(target_b, [0, 0, 0], None) == 1
    hit_b = loc.locate_image_bubble(
        target_b, screen, slicer_fn=slicer_for(rects), workspace=str(ws))
    assert hit_b is not None and hit_b["index"] == 1
    assert iou(hit_b["rect"], rects[1]) > 0.6
    # 第 3 张（C）→ k=2 → 命中屏上第 3 个候选
    target_c = loc.resolve_target(SESSION_GROUP, C_MD5)
    assert target_c is not None and target_c.img_idx == 3
    assert loc._align_index(target_c, [0, 0, 0], None) == 2
    hit_c = loc.locate_image_bubble(
        target_c, screen, slicer_fn=slicer_for(rects), workspace=str(ws))
    assert hit_c is not None and hit_c["index"] == 2
    assert iou(hit_c["rect"], rects[2]) > 0.6


# ---------------------------------------------------------------- AgentDBImageFetcher
class _FetchAdb:
    def __init__(self):
        self.files = {}
        self.pulled = []

    def shell(self, cmd):
        if cmd.strip().startswith("stat"):
            import re as _re
            m = _re.search(r"'(.*)'", cmd)
            p = m.group(1) if m else ""
            return f"{len(self.files[p])}\n" if p in self.files else ""
        return ""

    def pull(self, remote, local):
        name = remote.split("/")[-1]
        self.pulled.append(name)
        for p, data in self.files.items():
            if os.path.basename(p) == name:
                with open(local, "wb") as f:
                    f.write(data)
                return


def _adb_fetch_env(tmp_path, md5=A_MD5, full_md5="", kind="image"):
    """造 AgentDB + AgentDBImageFetcher（chatlog_conn=None = dbchain 主链路）。"""
    import hashlib
    from src.interaction.dbchain.fetch import AgentDBImageFetcher
    data = b"\xff\xd8\xff\xe0" + b"z" * 64
    actual = hashlib.md5(data).hexdigest()
    extra = {"thumb_md5": md5, "md5": full_md5 or actual, "aeskey": "k",
             "size": len(data)}
    db = _agentdb(tmp_path,
                  sessions=[(GROUP, "chatroom", SESSION_GROUP, 1, 1)],
                  messages=[{"talker": GROUP, "seq": 1, "wx_msg_id": 500,
                             "msg_svr_id": 9500, "kind": kind, "img_idx": 1,
                             "extra": extra, "thumb_path":
                             f"agentdb/thumbs/{GROUP}/1_th_{md5}.jpg",
                             "fetch_status": "thumb_ok"}])
    adb = _FetchAdb()
    dev_path = (f"/data/data/com.tencent.mm/MicroMsg/{ACCT}/image2/"
                f"{md5[0:2]}/{md5[2:4]}/{md5}.jpg")
    adb.files[dev_path] = data
    f = AgentDBImageFetcher(
        adb=adb, acct_dir=ACCT, mirror_path_provider=lambda: "",
        media_root=str(tmp_path / "workspace" / "media"), agentdb=db)
    return f, db, adb, dev_path, actual, data


def test_adb_image_fetcher_resolve_from_agentdb(tmp_path):
    f, db, _adb, _dev, actual, _data = _adb_fetch_env(tmp_path)
    info = f.resolve(500)
    assert info is not None
    assert info["thumb_md5"] == A_MD5 and info["row_id"] == 1
    assert info["img_idx"] == 1
    assert info["thumb_path"].endswith(f"1_th_{A_MD5}.jpg")
    assert info["full_md5"] == actual


def test_adb_image_fetcher_writeback_full_ok(tmp_path):
    """落盘成功 → messages.full_path（相对 workspace）+ full_ok（单调升级）。"""
    f, db, _adb, dev_path, _actual, _data = _adb_fetch_env(tmp_path)
    r = f.pull_full(500, dev_path)
    assert r.ok and r.md5_verified
    row = db.conn.execute(
        "SELECT full_path, fetch_status FROM messages WHERE wx_msg_id=500"
    ).fetchone()
    assert row["fetch_status"] == "full_ok"
    assert row["full_path"].startswith("agentdb/full/")
    assert row["full_path"].endswith(f"{A_MD5}.jpg")
    # 绝对路径确实存在（相对 workspace 拼得回来）
    assert os.path.isfile(os.path.join(str(tmp_path / "workspace"),
                                       row["full_path"]))
    # 二次拉取不降级（full_ok 保持）
    r2 = f.pull_full(500, dev_path)
    assert r2.ok
    row2 = db.conn.execute(
        "SELECT fetch_status FROM messages WHERE wx_msg_id=500").fetchone()
    assert row2["fetch_status"] == "full_ok"


def test_adb_image_fetcher_md5_mismatch_no_writeback(tmp_path):
    """R4 P2 在 AgentDB 路径同样生效：校验失败不回写 full_path/full_ok。"""
    f, db, _adb, dev_path, _actual, _data = _adb_fetch_env(
        tmp_path, full_md5="0" * 32)
    r = f.pull_full(500, dev_path)
    assert r.ok is False and r.md5_verified is False
    row = db.conn.execute(
        "SELECT full_path, fetch_status FROM messages WHERE wx_msg_id=500"
    ).fetchone()
    assert row["full_path"] == ""
    assert row["fetch_status"] == "thumb_ok"       # 保持原状态，留重试
    assert os.path.exists(os.path.join(r.path, f"1_{A_MD5}.jpg"))  # 文件仍落盘


def test_adb_image_fetcher_positional_signature(tmp_path):
    """main.py 第二候选（位置参数）也能构造。"""
    from src.interaction.dbchain.fetch import AgentDBImageFetcher
    db = _agentdb(tmp_path, sessions=[(GROUP, "chatroom", SESSION_GROUP, 0, 0)])
    f = AgentDBImageFetcher(_FetchAdb(), ACCT, lambda: "",
                            str(tmp_path / "media"), db)
    assert isinstance(f, AgentDBImageFetcher)


def test_adb_image_fetcher_falls_back_to_mirror(tmp_path):
    """AgentDB 无该 wx_msg_id → 回退镜像解析（双写过渡期兼容）。"""
    import sqlite3
    from src.interaction.dbchain.fetch import AgentDBImageFetcher
    db = _agentdb(tmp_path, sessions=[])
    mirror = str(tmp_path / "mirror.db")
    conn = _make_mirror8(mirror, [
        (777, 9777, 3, 0, 1000, TALKER,
         f'<msg><img md5="{"a" * 32}" aeskey="k" length="100"/></msg>',
         f"THUMBNAIL_DIRPATH://th_{A_MD5}")])
    conn.close()
    f = AgentDBImageFetcher(_FetchAdb(), ACCT, lambda: mirror,
                            str(tmp_path / "media"), db)
    info = f.resolve(777)
    assert info is not None and info["thumb_md5"] == A_MD5
    assert info.get("row_id") is None          # 镜像路径无 AgentDB 行


def test_w5_main_wiring_picks_agentdb_locator_and_fetcher(tmp_path):
    """W5 缺口验收：main._wire_dbchain_actions 能真正接上两个 AgentDB 版件。

    旧状：locate.AgentDBLocator / fetch.AgentDBImageFetcher 不存在 →
    装配清单固定 `[warn] locator 未接线`，BundleSender 回落旧 OCR 定位。
    """
    from src.main import _wire_dbchain_actions
    from src.interaction.dbchain.locate import AgentDBLocator
    from src.interaction.dbchain.fetch import AgentDBImageFetcher
    from src.interaction.sender.bundle_sender import BundleSender

    db = _agentdb(tmp_path, sessions=[(GROUP, "chatroom", SESSION_GROUP, 0, 0)])

    class _Mirror:
        mirror_path = ""

    class _Dev:
        def capture_bytes(self):
            return b""

    tools = _R4Tools(_Dev())
    bs = BundleSender(_R4Sender(), _R4Nav(), tools)
    comp = {"dbchain": {"mirror": _Mirror(), "ingest": None}}
    manifest = []
    _wire_dbchain_actions(comp, manifest, tools, {}, 
                          {"media": str(tmp_path / "media")},
                          db, _make_identity(), None, bs)
    assert isinstance(comp["dbchain"].get("locator"), AgentDBLocator), manifest
    assert isinstance(comp["dbchain"].get("fetcher"), AgentDBImageFetcher), \
        manifest
    assert any("locator 已接线" in m for m in manifest), manifest
    assert any("fetcher 已接线" in m for m in manifest), manifest
    assert not any("locator 未接线" in m for m in manifest), manifest
    assert not any("fetcher 未接线" in m for m in manifest), manifest
    # BundleSender 拿到了 locator（其 image_tap_fn 提供者也随之挂上）
    assert bs._locator is comp["dbchain"]["locator"]
    assert bs._image_tap_provider is not None


# ---------------------------------------------------------------- 默认 slicer / OCR 兜底
def test_default_slicer_degrades_gracefully(locator, thumbs, tmp_path):
    """不给 slicer_fn → 默认 chat_slicer 包装；无 OCR 环境抛异常 → 降级
    OCR 兜底切块（不崩、不误点）。"""
    a, _, _ = thumbs
    screen = make_screen([(a, [150, 200, 300, 225])])
    # 无 OCR items：兜底切块会把无字区当候选，但阈值判定仍不崩
    hit = locator.locate_image_bubble(make_target(A_MD5), screen,
                                      thumb_img=a, workspace=str(tmp_path))
    assert hit is None or hit["rect"][3] > 0     # 只要求不抛异常
    # 注入抛异常的 slicer_fn → 同样走兜底，不向上抛
    def _boom(_im):
        raise RuntimeError("no ocr engine")
    hit2 = locator.locate_image_bubble(
        make_target(A_MD5), screen, slicer_fn=_boom, thumb_img=a,
        workspace=str(tmp_path))
    assert hit2 is None or hit2["rect"][3] > 0


def test_ocr_fallback_chunks_without_slicer(locator, thumbs, tmp_path):
    """slicer 抛异常时按 OCR 行间距粗切块：目标 A 在粗块内可命中。"""
    a, c, _ = thumbs
    # 屏幕：A 在 y=300 区域，下方有 C；OCR 行只在 y=100 与 y=1500
    screen = make_screen([(a, [150, 300, 300, 225]), (c, [150, 900, 260, 195])])
    ocr_items = [{"text": "上一条消息", "cx": 400, "cy": 100, "box": [300, 80, 500, 130]},
                 {"text": "下一条消息", "cx": 400, "cy": 1500, "box": [300, 1480, 500, 1530]}]

    def _boom(_im):
        raise RuntimeError("no ocr engine")
    hit = locator.locate_image_bubble(
        make_target(A_MD5), screen, ocr_items=ocr_items, slicer_fn=_boom,
        thumb_img=a, workspace=str(tmp_path), threshold=0.3)
    assert hit is not None, "OCR 兜底切块应能框住 A"
    # 兜底块是粗块，只要求覆盖 A 的中心
    x, y, w, h = hit["rect"]
    assert x <= 150 + 150 <= x + w and y <= 300 + 112 <= y + h


# ---------------------------------------------------------------- 连发图序号自动推导
def _make_mirror(path, rows):
    """rows: (msgId, type, createTime, talker, imgPath)"""
    import sqlite3
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE message (msgId INTEGER PRIMARY KEY,"
                 " msgSvrId INTEGER, type INTEGER, isSend INTEGER,"
                 " createTime INTEGER, talker TEXT, content TEXT, imgPath TEXT)")
    for m_id, rtype, ct, talker, ipath in rows:
        conn.execute("INSERT INTO message VALUES (?,?,?,?,?,?,?,?)",
                     (m_id, 0, rtype, 0, ct, talker, "", ipath))
    conn.commit()
    conn.close()


def test_align_index_auto_from_db_consecutive_images(tmp_path):
    """连发图序号自动推导：DB 里目标前有 1 张图 → k=1 → 取屏上第 2 个候选。"""
    c, a, b = make_thumb_c(), make_thumb_a(), make_thumb_b()
    mirror = str(tmp_path / "mirror.db")
    ct = 1700000000000
    _make_mirror(mirror, [
        (100, 3, ct, TALKER, f"THUMBNAIL_DIRPATH://th_{C_MD5}"),
        (101, 3, ct + 1000, TALKER, f"THUMBNAIL_DIRPATH://th_{A_MD5}"),
        (102, 3, ct + 2000, TALKER, f"THUMBNAIL_DIRPATH://th_{B_MD5}"),
    ])
    loc = DbLocator(None, None, lambda: mirror, account_dir=ACCT)
    rects = [[150, 200, 300, 225], [150, 800, 300, 225], [150, 1400, 300, 225]]
    screen = make_screen([(c, rects[0]), (a, rects[1]), (b, rects[2])])
    hit = loc.locate_image_bubble(        # 不给 k：按 DB 连发图推导
        make_target(A_MD5, msg_id=101), screen,
        slicer_fn=slicer_for(rects), thumb_img=a, workspace=str(tmp_path))
    assert hit is not None and hit["index"] == 1
    assert iou(hit["rect"], rects[1]) > 0.6


# ---------------------------------------------------------------- bundle_sender 挂载
def test_bundle_sender_attaches_tap_fn_provider(thumbs):
    from src.interaction.sender.bundle_sender import BundleSender

    a, c, _ = thumbs
    rects = [[150, 200, 300, 225], [150, 900, 260, 195]]
    screen = make_screen([(a, rects[0]), (c, rects[1])])
    dev = _FakeDev(screen)
    bs = BundleSender.__new__(BundleSender)       # 不走真端口装配
    bs._locator = None
    bs._image_tap_provider = None
    bs._tools = _FakeTools(dev)
    assert bs.image_tap_fn(make_target(A_MD5)) is None   # 未注入 → None

    loc = DbLocator(None, None, lambda: "", account_dir=ACCT)
    loc.locate_image_bubble = (
        lambda target, shot, **kw: {"rect": rects[0], "score": 0.9,
                                    "method": "stub", "index": 0,
                                    "tmpl_score": 0.9, "hist_l2": 0.1})
    bs.set_locator(loc)
    tap_fn = bs.image_tap_fn(make_target(A_MD5))
    assert callable(tap_fn)
    assert tap_fn() is True and len(dev.taps) == 1
    bs.set_locator(None)
    assert bs.image_tap_fn(make_target(A_MD5)) is None
