# -*- coding: utf-8 -*-
"""test_dbchain_w4.py — 图片管线验证器单测（W4，不碰真机/不碰生产库）。

被测对象：scripts/verify_image_pipeline.py（AgentDB 图片管线 7 项验证器）。
全部用合成数据（临时 workspace + 真 AgentDB 造库 + FakeDevice），
验证器自身逻辑正确：能 PASS 该 PASS 的，能 FAIL 该 FAIL 的。

真实生产数据的只读冒烟另有一组（skipif 生产库不存在），只断言与数据
漂移无关的契约（img_idx 唯一、thumb_path 命名规则）。
"""
import json
import os
import random
import shutil
import sys
import tempfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# 验证器在 scripts/ 下（不是包）：用 importlib 按文件加载，
# 不往 sys.path 塞 scripts/（避免污染同仓库其它测试的模块解析）。
import importlib.util  # noqa: E402

_SPEC = importlib.util.spec_from_file_location(
    "verify_image_pipeline", os.path.join(ROOT, "scripts",
                                          "verify_image_pipeline.py"))
vip = importlib.util.module_from_spec(_SPEC)
sys.modules["verify_image_pipeline"] = vip
_SPEC.loader.exec_module(vip)

from src.interaction.dbchain.agentdb import AgentDB  # noqa: E402
from src.interaction.dbchain.normalize import normalize_row  # noqa: E402

TALKER = "100@chatroom"


# ================================================================ 造数工具
def _norm(msg_id, rtype, content, img_path="", talker=TALKER, is_send=0):
    return normalize_row(msg_id, 1000 + msg_id, rtype, is_send,
                         1700000000000 + msg_id, talker, content, img_path)


def _text(msg_id, text="你好", sender="wxid_friend", talker=TALKER):
    content = f"{sender}:\n{text}" if talker.endswith("@chatroom") else text
    return _norm(msg_id, 1, content, "", talker)


def _image(msg_id, thumb="a" * 32, md5="b" * 32, talker=TALKER,
           sender="wxid_friend", wh=()):
    attrs = f' md5="{md5}" aeskey="{"c" * 32}" length="1024"'
    if wh:
        attrs += f' hdwidth="{wh[0]}" hdheight="{wh[1]}"'
    content = (f"{sender}:\n" if talker.endswith("@chatroom") else "") + \
        f"<msg><img{attrs}/></msg>"
    return _norm(msg_id, 3, content, f"THUMBNAIL_DIRPATH://th_{thumb}", talker)


def make_db(tmp_path, images=2, texts=2, talker=TALKER, wh=()):
    """真 AgentDB 造库：返回 db_path。"""
    db_path = str(tmp_path / "agent.db")
    db = AgentDB(db_path)
    rows = []
    mid = 1
    for _ in range(texts):
        rows.append(_text(mid, talker=talker))
        mid += 1
    for k in range(images):
        rows.append(_image(mid, thumb=f"{k + 1:032x}", md5=f"{k + 11:032x}",
                           talker=talker, wh=wh))
        mid += 1
    db.transform_batch(talker, rows)
    return db_path


def set_paths(db_path, img_idx, thumb_path="", full_path="",
              status="thumb_ok", talker=TALKER):
    import sqlite3
    conn = sqlite3.connect(db_path)
    conn.execute(
        "UPDATE messages SET thumb_path=?, full_path=?, fetch_status=?"
        " WHERE talker=? AND img_idx=?", (thumb_path, full_path, status,
                                          talker, img_idx))
    conn.commit()
    conn.close()


def write_jpeg(path, size=(40, 30), color=(200, 10, 10)):
    from PIL import Image
    os.makedirs(os.path.dirname(path), exist_ok=True)
    Image.new("RGB", size, color).save(path, "JPEG")
    return path


def write_bytes(path, data=b"wxgf\x13\x00"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)
    return path


def db_thumb_md5(db_path, img_idx, talker=TALKER):
    """造库里该图行的真实 thumb_md5（文件名必须与它一致）。"""
    import sqlite3
    conn = sqlite3.connect(db_path)
    try:
        r = conn.execute("SELECT extra_json FROM messages WHERE talker=?"
                         " AND img_idx=?", (talker, img_idx)).fetchone()
    finally:
        conn.close()
    return json.loads(r[0])["thumb_md5"]


def thumb_rel(talker=TALKER, img_idx=1, md5="1" * 32):
    return f"agentdb/thumbs/{talker}/{img_idx}_th_{md5}.jpg"


def full_rel(talker=TALKER, img_idx=1, md5="1" * 32):
    return f"agentdb/full/{talker}/{img_idx}_{md5}.jpg"


def make_workspace(tmp_path):
    ws = tmp_path / "workspace"
    (ws / "agentdb" / "thumbs").mkdir(parents=True)
    (ws / "agentdb" / "full").mkdir(parents=True)
    return str(ws)


class FakeDevice:
    """只读设备替身：map={md5: {"size":int,"md5":str}}。"""

    def __init__(self, mapping=None, available=True):
        self.map = mapping or {}
        self._available = available

    def available(self):
        return self._available

    def device_thumb_path(self, m):
        return f"/fake/image2/{m[0:2]}/{m[2:4]}/th_{m}"

    def probe(self, md5s):
        return {m: self.map.get(m) for m in md5s}

    def exists_many(self, md5s):
        return {m: (m in self.map) for m in md5s}


@pytest.fixture()
def ws_db(tmp_path):
    """(workspace, db_path, conn)：2 张图各落一张真 JPEG。"""
    ws = make_workspace(tmp_path)
    db_path = make_db(tmp_path, images=2, texts=2)
    for idx in (1, 2):
        md5 = db_thumb_md5(db_path, idx)
        write_jpeg(os.path.join(ws, thumb_rel(md5=md5, img_idx=idx)))
        set_paths(db_path, idx, thumb_path=thumb_rel(md5=md5, img_idx=idx))
    conn = vip.open_db_ro(db_path)
    yield ws, db_path, conn
    conn.close()


# ================================================================ 纯函数
def test_resolve_workspace_path():
    assert vip.resolve_workspace_path("/ws", "agentdb/thumbs/x.jpg") == \
        "/ws/agentdb/thumbs/x.jpg"
    assert vip.resolve_workspace_path("/ws", "/abs/x.jpg") == "/abs/x.jpg"
    assert vip.resolve_workspace_path("/ws", "") is None
    assert vip.resolve_workspace_path("/ws", "   ") is None


def test_cpu_limit_defaults_and_affinity_parse():
    """CPU 纪律：默认 2 线程 + 绑核 0-3（用户 2026-09-09 要求）。"""
    assert vip.CPU_THREADS_DEFAULT == 2
    assert vip.CPU_AFFINITY_DEFAULT == "0-3"
    assert vip._parse_affinity("0-3") == {0, 1, 2, 3}
    assert vip._parse_affinity("0-3,8") == {0, 1, 2, 3, 8}
    with pytest.raises(ValueError):
        vip._parse_affinity("")
    info = vip.apply_cpu_limit(threads=2, pin=False)
    assert info["threads"] == 2
    assert info["env"]["OMP_NUM_THREADS"] == "2"
    assert os.environ["OMP_NUM_THREADS"] == "2"


def test_cpu_limit_pins_to_allowed_cpus():
    """绑核越权/无权时不抛异常（cpuset 受限环境也要能跑）。"""
    info = vip.apply_cpu_limit(threads=2, pin=True)
    assert info["threads"] == 2
    assert info["affinity"] is None or isinstance(info["affinity"], list)
    if info["pinned"]:
        assert set(info["affinity"]) <= set(range(16))


def test_thumb_and_full_name_regex():
    m = vip.THUMB_NAME_RE.match(f"7_th_{'a' * 32}.jpg")
    assert m and m.group(1) == "7" and m.group(2) == "a" * 32
    assert vip.THUMB_NAME_RE.match(f"7_{'a' * 32}.jpg") is None
    assert vip.THUMB_NAME_RE.match("7_th_xyz.jpg") is None
    f = vip.FULL_NAME_RE.match(f"7_{'a' * 32}.jpg")
    assert f and f.group(1) == "7"


def test_attachment_line_regex():
    m = vip.ATT_LINE_RE.match("图#7 = agentdb/thumbs/t/7_th_x.jpg (原图未下载)"
                              " 210x210 主人 <wxid_a> 20:31")
    assert m and m.group(1) == "7" and m.group(3) == "原图未下载"
    assert m.group(4) == "210x210"
    m2 = vip.ATT_LINE_RE.match("图#7 = agentdb/full/t/7_x.jpg (原图) 我 <w> 09:00")
    assert m2 and m2.group(3) == "原图"


# ================================================================ C1
def test_c1_pass_on_consistent_data(ws_db):
    ws, _db, conn = ws_db
    c = vip.check_landed_completeness(conn, ws, random.Random(1), sample=50)
    assert c.status == "PASS", c.defects
    assert c.metrics["thumb_path_nonempty_rows"] == 2
    assert c.metrics["disk_thumb_files"] == 2
    assert c.metrics["count_match"] is True
    assert c.metrics["dangling_refs"] == 0
    assert c.metrics["sample_decodable"] == 2
    assert c.metrics["full_scan_decodable"] == 2
    assert c.metrics["missing_thumb_rows"] == 0


def test_c1_detects_dangling_reference(ws_db):
    ws, db_path, conn = ws_db
    set_paths(db_path, 1, thumb_path=thumb_rel(md5="f" * 32, img_idx=1))
    c = vip.check_landed_completeness(conn, ws, random.Random(1), sample=50)
    assert c.status == "FAIL"
    assert c.metrics["dangling_refs"] == 1
    assert any("不存在的文件" in d for d in c.defects)


def test_c1_detects_orphan_and_zero_byte(ws_db):
    ws, db_path, conn = ws_db
    # 孤儿文件
    write_jpeg(os.path.join(ws, thumb_rel(img_idx=99, md5="9" * 32)))
    # 0 字节缩略图（微信源侧占位文件的落盘形态）
    open(os.path.join(ws, thumb_rel(img_idx=2,
                                    md5=db_thumb_md5(db_path, 2))), "wb").close()
    c = vip.check_landed_completeness(conn, ws, random.Random(1), sample=50)
    assert c.metrics["orphan_files"] == 1
    assert c.metrics["full_scan_total"] == 3
    assert c.metrics["full_scan_decodable"] == 2   # 1 张 0 字节不可解码
    assert c.metrics["sample_undecodable"] == 1    # 抽样命中 → FAIL
    assert c.status == "FAIL"
    assert any("不可解码" in d for d in c.defects)


def test_c1_missing_stats_by_talker_and_month(ws_db):
    ws, db_path, conn = ws_db
    set_paths(db_path, 1, thumb_path="")
    c = vip.check_landed_completeness(conn, ws, random.Random(1), sample=50)
    assert c.metrics["missing_thumb_rows"] == 1
    assert c.metrics["missing_by_talker"] == {TALKER: 1}
    assert list(c.metrics["missing_by_month"]) == ["2023-11"]  # 1700000000s
    assert c.metrics["missing_ratio"] == 0.5


# ================================================================ C2
def test_c2_pass_and_full_path_rule(ws_db):
    ws, db_path, conn = ws_db
    md5 = db_thumb_md5(db_path, 1)
    write_bytes(os.path.join(ws, full_rel(img_idx=1, md5=md5)))
    set_paths(db_path, 1, thumb_path=thumb_rel(img_idx=1, md5=md5),
              full_path=full_rel(img_idx=1, md5=md5), status="full_ok")
    c = vip.check_md5_filename_mapping(conn, ws, random.Random(1), sample=50)
    assert c.status == "PASS", c.defects
    assert c.metrics["rule_match"] == 2
    assert c.metrics["full_rule_violations"] == 0
    assert c.metrics["full_path_rule_violations"] == 0
    # thumb_md5 是微信 key，不是内容 hash
    assert c.metrics["content_md5_equals_thumb_md5"] == 0


def test_c2_detects_md5_mismatch_in_filename(ws_db):
    ws, db_path, conn = ws_db
    # 文件名 md5 与 extra.thumb_md5 不一致
    set_paths(db_path, 1, thumb_path=thumb_rel(img_idx=1, md5="f" * 32))
    c = vip.check_md5_filename_mapping(conn, ws, random.Random(1), sample=50)
    assert c.status == "FAIL"
    assert c.metrics["rule_mismatch"] == 1
    assert c.metrics["full_rule_violations"] == 1


def test_c2_detects_img_idx_mismatch_in_filename(ws_db):
    ws, db_path, conn = ws_db
    set_paths(db_path, 1, thumb_path=thumb_rel(
        img_idx=5, md5=db_thumb_md5(db_path, 1)))
    c = vip.check_md5_filename_mapping(conn, ws, random.Random(1), sample=50)
    assert c.status == "FAIL"
    assert any("img_idx" in e for s in c.samples for e in s["errors"])


# ================================================================ C3
def test_c3_skip_without_device(ws_db):
    ws, _db, conn = ws_db
    c = vip.check_device_consistency(conn, ws, None, random.Random(1), sample=20)
    assert c.status == "SKIP"


def test_c3_pass_with_matching_fake_device(ws_db):
    ws, _db, conn = ws_db
    mapping = {}
    for idx in (1, 2):
        md5 = db_thumb_md5(_db, idx)
        p = os.path.join(ws, thumb_rel(md5=md5, img_idx=idx))
        mapping[md5] = {"size": os.path.getsize(p), "md5": vip.md5_of_file(p)}
    c = vip.check_device_consistency(conn, ws, FakeDevice(mapping),
                                     random.Random(1), sample=20)
    assert c.status == "PASS", c.defects
    assert c.metrics["device_exists"] == 2
    assert c.metrics["md5_match"] == 2


def test_c3_fails_on_md5_or_missing(ws_db):
    ws, _db, conn = ws_db
    mapping = {db_thumb_md5(_db, 1): {"size": 123, "md5": "0" * 32}}  # md5 不符
    c = vip.check_device_consistency(conn, ws, FakeDevice(mapping),
                                     random.Random(1), sample=20)
    assert c.status == "FAIL"
    assert c.metrics["device_exists"] == 1
    assert c.metrics["md5_match"] == 0
    assert any("找不到" in d for d in c.defects)


# ================================================================ C4
def test_c4_pass_and_detects_duplicate_img_idx(ws_db):
    ws, db_path, conn = ws_db
    c = vip.check_img_idx_stability(conn, sessions=3)
    assert c.status == "PASS", c.defects
    assert c.metrics["sessions_with_issues"] == 0
    assert c.metrics["all_sessions_with_issues"] == 0

    import sqlite3
    conn2 = sqlite3.connect(db_path)
    conn2.execute("UPDATE messages SET img_idx=1 WHERE talker=? AND img_idx=2",
                  (TALKER,))
    conn2.commit()
    conn2.close()
    conn3 = vip.open_db_ro(db_path)
    c2 = vip.check_img_idx_stability(conn3, sessions=3)
    conn3.close()
    assert c2.status == "FAIL"
    assert c2.metrics["all_sessions_with_issues"] == 1


def test_c4b_paired_window_is_one_to_one(tmp_path):
    """两段传同一个 max_rows → [图#N] 与附件行严格一一对应；
    漏传 max_rows（旧调用）→ 附件段多出窗口外的图（调用方风险，脚本要报数字）。"""
    db_path = make_db(tmp_path, images=0, texts=0)
    db = AgentDB(db_path)
    rows = []
    mid = 1
    # 先一条图（会落在 50 行窗口之外），再 60 条文本，最后一条图
    rows.append(_image(mid)); mid += 1
    for _ in range(60):
        rows.append(_text(mid)); mid += 1
    rows.append(_image(mid, thumb=f"{2:032x}", md5=f"{2:032x}"))
    db.transform_batch(TALKER, rows)
    conn = vip.open_db_ro(db_path)
    try:
        c = vip.check_prompt_correspondence(conn, TALKER, max_rows=50,
                                            db_path=db_path)
    finally:
        conn.close()
    assert c.status == "PASS", c.defects
    assert c.metrics["text_only"] == []
    assert c.metrics["attachment_only"] == []
    assert c.metrics["one_to_one"] is True
    assert c.metrics["text_fig_count"] == 1
    assert c.metrics["attachment_count"] == 1
    if c.metrics["attachments_accepts_max_rows"]:
        # 漏传窗口 → 多出窗口外的图#1
        assert c.metrics["no_window_attachment_only"] == [1]


# ================================================================ C5
def test_c5_pass_when_all_paths_decodable(ws_db):
    ws, _db, conn = ws_db
    c = vip.check_attachment_availability(conn, ws)
    assert c.status == "PASS", c.defects
    assert c.metrics["db_image_rows"] == 2
    assert c.metrics["db_decodable"] == 2
    assert c.metrics["db_expired_rows"] == 0
    assert c.metrics["db_thumb_only_rows"] == 2
    assert c.metrics["prompt_attachment_lines"] >= 1


def test_c5_detects_empty_path_and_wxgf_full(ws_db):
    ws, db_path, conn = ws_db
    # img#1 双空 → 空路径；img#2 有 full 但是 wxgf（非图片）
    md5_2 = db_thumb_md5(db_path, 2)
    set_paths(db_path, 1, thumb_path="", full_path="")
    write_bytes(os.path.join(ws, full_rel(img_idx=2, md5=md5_2)))
    set_paths(db_path, 2, thumb_path=thumb_rel(img_idx=2, md5=md5_2),
              full_path=full_rel(img_idx=2, md5=md5_2), status="full_ok")
    c = vip.check_attachment_availability(conn, ws)
    assert c.status == "FAIL"
    assert c.metrics["db_expired_rows"] == 1
    assert c.metrics["db_full_rows"] == 1
    assert c.metrics["full_decodable"] == 0
    assert c.metrics["full_magic"] == {"wxgf": 1}
    # 原图优先：img#2 选中 full_path（wxgf）→ 不可解码，尽管缩略图本身是好的
    assert c.metrics["db_decodable"] == 0
    assert vip.pil_probe(os.path.join(
        ws, thumb_rel(img_idx=2, md5=md5_2)))["ok"] is True
    assert any("原图" in d for d in c.defects)
    assert any("无路径" in d for d in c.defects)


def test_c5_relative_path_note(ws_db):
    ws, _db, conn = ws_db
    c = vip.check_attachment_availability(conn, ws)
    assert any("相对 workspace" in n for n in c.notes)
    # 相对路径必须靠 workspace 拼出来才存在
    rel = thumb_rel(img_idx=1, md5=db_thumb_md5(_db, 1))
    assert not os.path.exists(rel)
    assert os.path.exists(os.path.join(ws, rel))


# ================================================================ C6
def test_c6_crop_filename_has_no_md5_relation(tmp_path, ws_db):
    ws, _db, conn = ws_db
    crop_dir = os.path.join(ws, "crops", "示例群H")
    os.makedirs(crop_dir, exist_ok=True)
    names = ["%016x" % i for i in range(1, 13)]
    for n in names:
        write_jpeg(os.path.join(crop_dir, n + ".jpg"))
    c = vip.check_crop_cross_validation(conn, ws, random.Random(7), sample=10)
    assert c.status == "FAIL"            # 如实报告：对不上
    assert c.metrics["sample_n"] == 10
    assert c.metrics["sample_thumb_md5_full_match"] == 0
    assert c.metrics["sample_thumb_md5_prefix_match"] == 0
    assert c.metrics["name_len_dist"] == {16: 12}
    assert c.metrics["name_16hex_ratio"] == 1.0


def test_c6_skip_when_group_dir_missing(ws_db):
    ws, _db, conn = ws_db
    c = vip.check_crop_cross_validation(conn, ws, random.Random(7), sample=10)
    assert c.status == "SKIP"


# ================================================================ C7
def test_c7_detects_missing_wh(ws_db):
    ws, _db, conn = ws_db
    c = vip.check_image_extra(conn, random.Random(3), sample=20)
    assert c.status == "FAIL"
    assert c.metrics["w_missing_or_zero"] == 2
    assert c.metrics["h_missing_or_zero"] == 2
    assert c.metrics["thumb_md5_malformed"] == 0
    assert c.metrics["extra_key_coverage"]["thumb_md5"] == 2


def test_c7_pass_with_hd_dims(tmp_path):
    db_path = make_db(tmp_path, images=2, texts=0, wh=(800, 600))
    conn = vip.open_db_ro(db_path)
    try:
        c = vip.check_image_extra(conn, random.Random(3), sample=20)
    finally:
        conn.close()
    assert c.metrics["w_missing_or_zero"] == 0
    assert c.metrics["h_missing_or_zero"] == 0
    assert c.metrics["aspect_ratio_abnormal"] == 0
    assert c.samples[0]["w"] == 800 and c.samples[0]["h"] == 600


def test_c7_detects_malformed_thumb_md5(tmp_path):
    db_path = make_db(tmp_path, images=1, texts=0)
    import sqlite3
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE messages SET extra_json=? WHERE kind='image'",
                 (json.dumps({"md5": "b" * 32, "aeskey": "c" * 32, "size": 1,
                              "thumb_md5": "not-a-md5"}),))
    conn.commit()
    conn.close()
    conn = vip.open_db_ro(db_path)
    try:
        c = vip.check_image_extra(conn, random.Random(3), sample=20)
    finally:
        conn.close()
    assert c.status == "FAIL"
    assert c.metrics["thumb_md5_malformed"] == 1


# ================================================================ 报告 / 只读铁律
def test_run_all_report_json_serializable(tmp_path):
    ws = make_workspace(tmp_path)
    db_path = make_db(tmp_path, images=1, texts=1)
    md5 = db_thumb_md5(db_path, 1)
    write_jpeg(os.path.join(ws, thumb_rel(img_idx=1, md5=md5)))
    set_paths(db_path, 1, thumb_path=thumb_rel(img_idx=1, md5=md5))
    out = vip.run_all(db=db_path, workspace=ws, skip_device=True,
                      seed=42, sample=10)
    report = out["report"]
    assert report["overall"] in ("PASS", "WARN", "FAIL")
    assert [c["key"] for c in report["checks"]][:3] == ["C1", "C2", "C3"]
    assert isinstance(report["defects"], list)
    json.dumps(report)          # 必须可序列化
    table = vip.render_table(out["checks"])
    assert "缺陷汇总" in table and "C1" in table


def test_main_refuses_writing_inside_workspace(tmp_path):
    ws = make_workspace(tmp_path)
    rc = vip.main(["--workspace", ws, "--json", os.path.join(ws, "report.json"),
                   "--skip-device"])
    assert rc == 2
    assert not os.path.exists(os.path.join(ws, "report.json"))


def test_render_table_marks_status(ws_db):
    ws, _db, conn = ws_db
    c = vip.check_landed_completeness(conn, ws, random.Random(1), sample=10)
    table = vip.render_table([c])
    assert "C1" in table and c.status in table


# ================================================================ 生产数据冒烟
PROD_DB = os.path.join(ROOT, "workspace", "agentdb", "agent.db")
PROD_WS = os.path.join(ROOT, "workspace")
skip_no_prod = pytest.mark.skipif(
    not os.path.exists(PROD_DB), reason="生产 AgentDB 不存在，跳过只读冒烟")


@skip_no_prod
def test_prod_img_idx_unique_per_talker():
    conn = vip.open_db_ro(PROD_DB)
    try:
        rows = vip.image_rows(conn)
    finally:
        conn.close()
    seen = {}
    for r in rows:
        key = (r["talker"], r["img_idx"])
        assert key not in seen, f"img_idx 重复: {key}"
        seen[key] = True


@skip_no_prod
def test_prod_thumb_path_follows_naming_rule():
    conn = vip.open_db_ro(PROD_DB)
    try:
        rows = [r for r in vip.image_rows(conn) if (r["thumb_path"] or "").strip()]
    finally:
        conn.close()
    for r in rows:
        parts = r["thumb_path"].split("/")
        m = vip.THUMB_NAME_RE.match(parts[-1])
        assert m, r["thumb_path"]
        assert parts[0] == "agentdb" and parts[1] == "thumbs"
        assert parts[2] == r["talker"]
        assert int(m.group(1)) == int(r["img_idx"])
        assert m.group(2) == (r["extra"].get("thumb_md5") or "").lower()


@skip_no_prod
def test_prod_readonly_connection_rejects_write():
    import sqlite3
    conn = vip.open_db_ro(PROD_DB)
    try:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("UPDATE messages SET text=text WHERE id=-1")
    finally:
        conn.close()
