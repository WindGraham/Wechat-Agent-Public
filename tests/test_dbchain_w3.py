# -*- coding: utf-8 -*-
"""test_dbchain_w3.py — 沙箱全链路 e2e 的 pytest 包装（W3）。

跑一遍 scripts/e2e_dbchain_sandbox.py 的 SandboxE2E（沙箱根在 /tmp 下），
把七步断言拆成独立用例，便于定位失败点。生产库只读、不写 workspace/。

运行（CPU 纪律 2026-09-09）：
  只跑本文件：.venv/bin/python -m pytest tests/test_dbchain_w3.py -q
  全量回归：  taskset -c 0-3 .venv/bin/python -m pytest tests/ -q
  （tests/conftest.py 已把测试期 BLAS/CV 线程默认限 2 核）
"""
import importlib.util
import json
import os
import re
import sqlite3
import sys

import pytest

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

_SCRIPT = os.path.join(_PROJECT_ROOT, "scripts", "e2e_dbchain_sandbox.py")
_spec = importlib.util.spec_from_file_location("e2e_dbchain_sandbox", _SCRIPT)
e2e_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(e2e_mod)


@pytest.fixture(scope="module")
def chain(tmp_path_factory):
    """跑一次全链路（模块级复用），返回 (SandboxE2E 实例, run() 结果)。"""
    root = tmp_path_factory.mktemp("dbchain_w3_e2e")
    e2e = e2e_mod.SandboxE2E(root=str(root), limit=300, keep=True)
    result = e2e.run()
    yield e2e, result
    e2e.cleanup()


def _step(chain, no):
    e2e, _ = chain
    steps = {s.no: s for s in e2e.steps}
    assert no in steps, f"S{no} 未执行（S0 可能已中止）"
    sr = steps[no]
    assert sr.passed, (f"S{no} {sr.name} FAIL\n" + "\n".join(sr.ev.lines)
                       + (f"\n异常: {sr.error}" if sr.error else ""))
    return sr


# ------------------------------------------------------------------ 步骤级
@pytest.mark.parametrize("no,name", [
    (0, "安全护栏与契约检查"),
    (1, "建沙箱镜像（微信 message 表结构）"),
    (2, "ETL：AgentDB 灌库 + sync_identity"),
    (3, "缩略图落盘（真实裁图 → harvest_thumbs）"),
    (4, "prompt 渲染（reader + prompt_fmt）"),
    (5, "memory 对齐 + 最终 prompt 组装"),
    (6, "增量 ETL + 幂等重放"),
    (7, "总结与安全复核"),
])
def test_step_passes(chain, no, name):
    sr = _step(chain, no)
    assert sr.name == name


def test_overall_passed(chain):
    _, result = chain
    assert result["passed"] is True
    assert all(result["step_results"].values())


# ------------------------------------------------------------------ S1 镜像
def test_mirror_schema_is_wechat_message_table(chain):
    e2e, _ = chain
    conn = sqlite3.connect(f"file:{e2e.mirror_path}?mode=ro", uri=True)
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(message)")]
        assert cols == ["msgId", "msgSvrId", "type", "isSend", "createTime",
                        "talker", "content", "imgPath"]
        assert conn.execute("SELECT COUNT(*) FROM rcontact").fetchone()[0] > 0
        assert conn.execute("SELECT COUNT(*) FROM chatroom").fetchone()[0] > 0
    finally:
        conn.close()


def test_mirror_two_sessions_and_kind_roundtrip(chain):
    e2e, _ = chain
    assert set(e2e.mirror_rows) == set(e2e_mod.TARGET_TALKERS)
    total = sum(len(v) for v in e2e.mirror_rows.values())
    # S1 的 kind/text 往返断言全 PASS
    lines = "\n".join(_step(chain, 1).ev.lines)
    assert "[PASS] kind 往返一致" in lines
    assert "[PASS] text 往返一致" in lines
    assert f"got={total} exp={total}" in lines


def test_image_xml_and_imgpath(chain):
    e2e, _ = chain
    conn = sqlite3.connect(f"file:{e2e.mirror_path}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT content, imgPath FROM message"
            " WHERE (type&65535)=3").fetchall()
    finally:
        conn.close()
    assert rows, "mirror 里没有图片行"
    for content, img_path in rows:
        assert "<img " in content and "md5=" in content and "length=" in content
        assert img_path.startswith("THUMBNAIL_DIRPATH://th_")
        md5 = img_path.rsplit("th_", 1)[-1]
        assert len(md5) == 32 and all(c in "0123456789abcdef" for c in md5)


# ------------------------------------------------------------------ S2 ETL
def test_etl_counts_and_continuity(chain):
    e2e, _ = chain
    stats = e2e.db.stats()
    # 初始 477 条 + S6 增量 5 条
    assert stats["messages"] == (sum(len(v) for v in e2e.mirror_rows.values())
                                 + len(e2e.inc_added))
    for talker in e2e_mod.TARGET_TALKERS:
        seqs = [r["seq"] for r in e2e.db.conn.execute(
            "SELECT seq FROM messages WHERE talker=? ORDER BY seq",
            (talker,)).fetchall()]
        assert seqs == list(range(1, len(seqs) + 1))
        idxs = [r["img_idx"] for r in e2e.db.conn.execute(
            "SELECT img_idx FROM messages WHERE talker=? AND img_idx>0"
            " ORDER BY img_idx", (talker,)).fetchall()]
        assert idxs == list(range(1, len(idxs) + 1))


def test_etl_sender_quadruple_matches_production(chain):
    """新语义（W9/R3 P1）：群聊无前缀消息 sender 置空，其余与生产快照一致。"""
    e2e, _ = chain
    prefixless = 0
    for talker in e2e_mod.TARGET_TALKERS:
        prod = {r["wx_msg_id"]: r for r in e2e.prod_rows[talker]}
        for r in e2e.db.conn.execute(
                "SELECT * FROM messages WHERE talker=?", (talker,)).fetchall():
            p = prod.get(r["wx_msg_id"])
            if p is None:
                continue  # S6 沙箱增量行（不在生产窗口里）
            exp_sender = p["sender_wxid"]
            if talker.endswith("@chatroom") and not p["is_mine"] \
                    and exp_sender == talker:
                exp_sender = ""
                prefixless += 1
            assert (r["sender_wxid"], r["sender_group_nick"],
                    r["sender_nickname"], r["sender_remark"], r["is_mine"]) == \
                   (exp_sender,
                    p["sender_group_nick"] if exp_sender else "",
                    p["sender_nickname"] if exp_sender else "",
                    p["sender_remark"] if exp_sender else "",
                    p["is_mine"])
    # 2026-09-09：生产 AgentDB 已按 W9 语义重建（群内无前缀消息 sender_wxid=''），
    # 旧断言"生产应存在脏行(>0)"随之失效——改为断言两侧都不再有 talker 兜底脏行。
    assert prefixless == 0, (
        "生产库不应再有 sender_wxid==talker 的群内无前缀脏行（W9 重建后语义）")


def test_etl_quote_ref_materialized(chain):
    e2e, _ = chain
    checked = 0
    for talker in e2e_mod.TARGET_TALKERS:
        for r in e2e.db.conn.execute(
                "SELECT * FROM messages WHERE talker=? AND kind='quote'",
                (talker,)).fetchall():
            ex = json.loads(r["extra_json"] or "{}")
            try:
                rsv = int(ex.get("ref_svrid") or 0)
            except (TypeError, ValueError):
                rsv = 0
            tgt = e2e.db.conn.execute(
                "SELECT id FROM messages WHERE talker=? AND msg_svr_id=?",
                (talker, rsv)).fetchone()
            if tgt is not None:
                checked += 1
                assert ex.get("ref_msg_id") == tgt["id"]
    assert checked > 0


# ------------------------------------------------------------------ S3 缩略图
def test_thumbs_are_real_jpeg(chain):
    e2e, _ = chain
    from PIL import Image
    rows = e2e.db.conn.execute(
        "SELECT * FROM messages WHERE kind='image'").fetchall()
    assert rows
    for r in rows:
        assert r["thumb_path"], (r["talker"], r["img_idx"])
        full = os.path.join(e2e.ws_root, r["thumb_path"])
        assert os.path.exists(full) and os.path.getsize(full) > 0
        with Image.open(full) as im:
            im.verify()
        with Image.open(full) as im:
            assert im.format == "JPEG"


# ------------------------------------------------------------------ S4 prompt
def test_prompt_history_style(chain):
    e2e, _ = chain
    for talker in e2e_mod.TARGET_TALKERS:
        rows, hist, att = e2e.rendered[talker]
        name = e2e.session_names[talker]
        is_group = talker.endswith("@chatroom")
        assert hist.splitlines()[0] == (
            f"[会话: {name}({'群聊' if is_group else '私聊'}) {talker}]")
        # 无前缀群消息 sender 为空（W9/R3 P1）→ 渲染 '未知成员 <talker>'
        # （R3：绝不能回退成 talker 的显示名，群名不是人名）
        seq_sender = {r["seq"]: (r["sender_wxid"] or "") for r in rows}
        for ln in hist.splitlines()[1:]:
            if ln.startswith("    ↪引用"):
                continue
            if " 系统 : " in ln:
                continue
            # 行首可能是 "[@我] "（2026-09-09 起 prompt_fmt 保留 @我 标记）
            m = re.match(r"^(?:\[@我\] )?#(\d+) ", ln)
            if m and not seq_sender.get(int(m.group(1))):
                assert re.search(r"未知成员 <[^>]+> : ", ln), ln
                continue
            assert " <" in ln and "> : " in ln, ln


def test_prompt_images_match_attachments(chain):
    e2e, _ = chain
    import re
    for talker in e2e_mod.TARGET_TALKERS:
        _, hist, att = e2e.rendered[talker]
        imgs = sorted(int(x) for x in re.findall(r"\[图#(\d+)\]", hist))
        # 附件行两种形态：'图#N = path (...)' 与失效图 '图#N (缩略图已失效…)'
        atts = sorted(int(x) for x in re.findall(r"^图#(\d+)", att, re.M))
        assert imgs == atts and imgs, talker


def test_prompt_quote_and_stranger(chain):
    e2e, _ = chain
    # quote：每条 quote 都有 ↩回复#N 或 ↪引用
    for talker in e2e_mod.TARGET_TALKERS:
        rows, hist, _ = e2e.rendered[talker]
        lines = hist.splitlines()
        for r in rows:
            if r["kind"] != "quote":
                continue
            my = [l for l in lines if f"#{r['seq']} " in l]
            assert my, (talker, r["seq"])
            pos = lines.index(my[0])
            has_reply = "↩回复#" in my[0]
            has_ref = pos + 1 < len(lines) and lines[pos + 1].startswith("    ↪引用")
            assert has_reply or has_ref, my[0]
    # 陌生人标注（S6 端到端复验已 PASS）
    assert "[PASS] 增量陌生人端到端标注 (陌生人)" in \
        "\n".join(_step(chain, 6).ev.lines)


# ------------------------------------------------------------------ S5 memory
def test_memory_alignment_and_final_prompt(chain):
    e2e, _ = chain
    assert e2e.final_prompt
    assert "[系统人格]" in e2e.final_prompt
    assert "[群记忆]" in e2e.final_prompt
    assert "[人物记忆]" in e2e.final_prompt
    assert "[附件]" in e2e.final_prompt
    lines = "\n".join(_step(chain, 5).ev.lines)
    assert "历史出现人物能按 sender_wxid 取到 memory" in lines
    assert "最终 prompt" in lines
    tokens = len(e2e.final_prompt) / 1.6
    assert 2000 < tokens < 60000


# ------------------------------------------------------------------ S6 增量
def test_incremental_seq_img_continue_and_replay_idempotent(chain):
    e2e, _ = chain
    lines = "\n".join(_step(chain, 6).ev.lines)
    assert "[PASS] 增量 ETL inserted" in lines
    assert "[PASS] 重放 inserted=0（幂等）" in lines
    assert "[PASS] 增量图片 img_idx 继续" in lines
    # 私聊 seq 也继续
    seqs = [r["seq"] for r in e2e.db.conn.execute(
        "SELECT seq FROM messages WHERE talker=? ORDER BY seq",
        ("wxid_ownerplaceholder",)).fetchall()]
    assert seqs == list(range(1, len(seqs) + 1))


# ------------------------------------------------------------------ S7 安全
def test_no_production_write(chain):
    e2e, _ = chain
    for path, ok, before, after in e2e.prod_guard.verify():
        assert ok, f"生产文件被改动: {path} {before} -> {after}"
    assert os.path.exists("/tmp/wxmirror_test") == e2e.wxmirror_test_before
    assert e2e.root.startswith("/tmp/")
