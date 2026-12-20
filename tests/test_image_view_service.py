# -*- coding: utf-8 -*-
"""tests/test_image_view_service.py — 按需取原图服务（P0-B 交互层侧）。

覆盖：未接线/屏忙/图号解析（会话内 + 全局唯一 + 歧义）/msg_id 解析/
进会话失败/定位闭包缺失/fetch 异常/成功取路径/解码件优先/img_w·img_h 透传。
"""

import json
import sqlite3

import pytest

from src.interaction.dbchain import view as V

TALKER = "10000000002@chatroom"
SESSION = "示例群H"


def _db(rows):
    """内存 AgentDB：只需 messages 表 + 本次查询用到的列。"""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE messages (id INTEGER PRIMARY KEY, talker TEXT,"
        " seq INTEGER, wx_msg_id INTEGER, msg_svr_id INTEGER, ts INTEGER,"
        " sender_wxid TEXT, sender_group_nick TEXT, sender_nickname TEXT,"
        " sender_remark TEXT, is_mine INTEGER, kind TEXT, text TEXT,"
        " extra_json TEXT, img_idx INTEGER, thumb_path TEXT, full_path TEXT,"
        " fetch_status TEXT)")
    for r in rows:
        conn.execute(
            "INSERT INTO messages (id, talker, seq, wx_msg_id, msg_svr_id, ts,"
            " sender_wxid, sender_group_nick, is_mine, kind, text, extra_json,"
            " img_idx, thumb_path, full_path, fetch_status)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", r)
    conn.commit()
    return conn


def _img_row(row_id=1, talker=TALKER, wx_msg_id=900, img_idx=3,
             extra=None):
    extra = extra or {"thumb_md5": "abcd" * 8, "w": 322, "h": 432}
    md5 = extra.get("thumb_md5", "none")
    return (row_id, talker, row_id, wx_msg_id, 0, 1700000000000,
            "wxid_me", "主人", 0, "image", "", json.dumps(extra), img_idx,
            f"agentdb/thumbs/{talker}/{img_idx}_th_{md5}.jpg",
            "", "thumb_ok")


class _AgentDB:
    def __init__(self, conn):
        self.conn = conn

    def session_name(self, talker):
        return SESSION if talker == TALKER else ""


class _Result:
    def __init__(self, ok=True, path="", decoded_path="", source="tapped",
                 error=""):
        self.ok, self.path = ok, path
        self.decoded_path, self.source, self.error = decoded_path, source, error


class _Fetcher:
    def __init__(self, result=None, boom=False):
        self.calls = []
        self.result = result or _Result(path="workspace/agentdb/full/x.jpg")
        self.boom = boom

    def fetch(self, wx_msg_id, tap_fn=None):
        self.calls.append((wx_msg_id, tap_fn))
        if self.boom:
            raise RuntimeError("adb 掉线")
        if tap_fn is not None:
            tap_fn()
        return self.result


class _Tools:
    def __init__(self, ok=True):
        self.ok = ok
        self.entered = []

    def enter_session(self, name):
        self.entered.append(name)
        return type("R", (), {"success": self.ok, "error": "boom"})()


def _svc(rows=None, **kw):
    conn = _db(rows if rows is not None else [_img_row()])
    fetcher = kw.pop("fetcher", None) or _Fetcher()
    tools = kw.pop("tools", _Tools())
    taps = []

    def tap_provider(target):
        taps.append(target)
        return lambda: True

    svc = V.ImageViewService(
        agentdb=_AgentDB(conn), fetcher=fetcher, tools=tools,
        tap_provider=kw.pop("tap_provider", tap_provider),
        talker_fn=kw.pop("talker_fn",
                         lambda s: TALKER if s == SESSION else ""),
        **kw)
    return svc, fetcher, tools, taps


# ------------------------------------------------------------------ 前置拒绝
def test_not_wired_returns_fixed_text():
    svc = V.ImageViewService(agentdb=_AgentDB(_db([])), fetcher=None)
    assert svc.view({"img_idx": "3"}, SESSION) == V.MSG_NOT_ENABLED


def test_busy_refused_without_touching_device():
    svc, fetcher, tools, _ = _svc(busy_fn=lambda: True)
    assert svc.view({"img_idx": "3"}, SESSION) == V.MSG_BUSY
    assert fetcher.calls == [] and tools.entered == []


def test_missing_key_asks_for_img_idx():
    svc, _, _, _ = _svc()
    assert svc.view({}, SESSION) == V.MSG_NO_KEY


def test_unknown_img_idx():
    svc, _, _, _ = _svc()
    assert svc.view({"img_idx": "99"}, SESSION) == V.MSG_NOT_FOUND


def test_ambiguous_without_session():
    rows = [_img_row(row_id=1, wx_msg_id=1),
            _img_row(row_id=2, talker="999@chatroom", wx_msg_id=2)]
    svc, _, _, _ = _svc(rows=rows, talker_fn=lambda s: "")
    assert svc.view({"img_idx": "3"}, "") == V.MSG_NO_SESSION
    assert svc.view({"img_idx": "3"}, "别的群") == V.MSG_AMBIGUOUS


# ------------------------------------------------------------------ 成功路径
def test_img_idx_with_session_resolves_and_returns_path():
    svc, fetcher, tools, taps = _svc()
    out = svc.view({"img_idx": "3"}, SESSION)
    assert out.startswith("已取到原图，路径 ")
    assert tools.entered == [SESSION]
    assert [c[0] for c in fetcher.calls] == [900]
    assert taps and taps[0].img_idx == 3 and taps[0].talker == TALKER
    assert taps[0].thumb_md5 == "abcd" * 8


def test_msg_id_path_needs_no_session():
    svc, fetcher, tools, _ = _svc()
    out = svc.view({"msg_id": "900"}, "")
    assert out.startswith("已取到原图，路径 ")
    assert [c[0] for c in fetcher.calls] == [900]


def test_decoded_path_preferred():
    r = _Result(path="raw.jpg", decoded_path="dec.jpg")
    svc, _, _, _ = _svc(fetcher=_Fetcher(result=r))
    assert svc.view({"img_idx": "3"}, SESSION).endswith("dec.jpg")


def test_img_wh_passed_when_supported():
    from src.interaction.dbchain.locate import LocateTarget
    if "img_w" not in getattr(LocateTarget, "__dataclass_fields__", {}):
        pytest.skip("LocateTarget 尚无 img_w（包 A 未落地）")
    svc, _, _, taps = _svc()
    svc.view({"img_idx": "3"}, SESSION)
    assert (taps[0].img_w, taps[0].img_h) == (322, 432)


# ------------------------------------------------------------------ 失败路径
def test_enter_session_failure_reports_session():
    svc, fetcher, _, _ = _svc(tools=_Tools(ok=False))
    out = svc.view({"img_idx": "3"}, SESSION)
    assert out.startswith(V.MSG_ENTER_FAILED) and SESSION in out
    assert fetcher.calls == []


def test_tap_provider_none():
    svc, _, _, _ = _svc(tap_provider=lambda target: None)
    assert svc.view({"img_idx": "3"}, SESSION) == V.MSG_NO_TAP


def test_fetch_exception_becomes_text():
    svc, _, _, _ = _svc(fetcher=_Fetcher(boom=True))
    out = svc.view({"img_idx": "3"}, SESSION)
    assert out.startswith("取原图失败：设备动作异常")


def test_fetch_failure_keeps_reason():
    r = _Result(ok=False, error="屏上未定位到目标图片（tap_fn 未命中）")
    svc, _, _, _ = _svc(fetcher=_Fetcher(result=r))
    assert svc.view({"img_idx": "3"}, SESSION) == \
        "取原图失败：屏上未定位到目标图片（tap_fn 未命中）"


def test_ok_but_empty_path():
    svc, _, _, _ = _svc(fetcher=_Fetcher(result=_Result(path="")))
    assert svc.view({"img_idx": "3"}, SESSION) == \
        "取原图失败：拉回了文件但路径为空"


def test_no_thumb_md5_returns_not_found():
    row = _img_row(extra={"w": 10, "h": 10})
    svc, _, _, _ = _svc(rows=[row])
    assert svc.view({"img_idx": "3"}, SESSION) == V.MSG_NOT_FOUND


def test_seq_key_with_talker():
    """seq（prompt 行首 #seq）也能定位（B 包接手项）。"""
    svc, fetcher, _, taps = _svc()
    out = svc.view({"seq": "1"}, SESSION)     # _img_row 的 seq == row_id == 1
    assert out.startswith("已取到原图，路径 ")
    assert [c[0] for c in fetcher.calls] == [900]


def test_seq_without_talker_falls_back_to_missing_key():
    svc, fetcher, _, _ = _svc(talker_fn=lambda s: "")
    assert svc.view({"seq": "1"}, "") == V.MSG_NO_KEY
    assert fetcher.calls == []


class _TapTools(_Tools):
    """enter_session + dev.back() 记录（验证点开后必须退回聊天页）。"""

    def __init__(self):
        super().__init__()
        self.backs = 0

        class _Dev:
            def __init__(self, outer):
                self._outer = outer

            def back(self):
                self._outer.backs += 1

        self.dev = _Dev(self)


def test_returns_to_chat_when_tapped_but_fetch_failed():
    """点开过但下载超时（source 为空）：也必须退回聊天页，别把手机留在查看器。"""
    tools = _TapTools()

    def tap_provider(target):
        def tap_fn():
            tap_fn.tapped = True      # 模拟 locate.make_tap_fn 的痕迹
            return True
        tap_fn.tapped = False
        return tap_fn

    r = _Result(ok=False, source="", error="等待原图下载超时")
    svc, _, _, _ = _svc(fetcher=_Fetcher(result=r), tools=tools,
                        tap_provider=tap_provider)
    out = svc.view({"img_idx": "3"}, SESSION)
    assert out == "取原图失败：等待原图下载超时"
    assert tools.backs == 1


def test_no_back_when_never_tapped():
    """没点开（未定位到）就不该按 BACK（否则把会话退回首页）。"""
    tools = _TapTools()

    def tap_provider(target):
        def tap_fn():
            return False
        tap_fn.tapped = False
        return tap_fn

    r = _Result(ok=False, source="",
                error="屏上未定位到目标图片（tap_fn 未命中）")
    svc, _, _, _ = _svc(fetcher=_Fetcher(result=r), tools=tools,
                        tap_provider=tap_provider)
    svc.view({"img_idx": "3"}, SESSION)
    assert tools.backs == 0
