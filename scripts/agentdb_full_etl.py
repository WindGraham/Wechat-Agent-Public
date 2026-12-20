#!/usr/bin/env python3
"""agentdb_full_etl.py — AgentDB 全量首跑（AGENTDB_DESIGN.md 块一 §3）。

mirror.db → AgentDB：identity 灌入 + 77k 消息转换 + 缩略图/已有原图落盘。
缩略图源默认用本地缓存（tar 预拉的 image2），没有缓存时退化 adb 逐文件。

用法：
  .venv/bin/python scripts/agentdb_full_etl.py \
      --mirror /tmp/wxmirror_test/mirror.db \
      --out workspace/agentdb/agent.db \
      --thumb-cache /tmp/wxthumbs/image2 \
      --workspace workspace
"""
import argparse, json, logging, os, shutil, sqlite3, sys, time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.interaction.dbchain.identity import IdentityBook
from src.interaction.dbchain.normalize import normalize_row
from src.interaction.dbchain.agentdb import AgentDB

log = logging.getLogger("agentdb_etl")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mirror", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--thumb-cache", default="")
    ap.add_argument("--workspace", default="workspace")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    t0 = time.time()

    identity = IdentityBook().load(args.mirror)
    db = AgentDB(args.out)
    st = db.sync_identity(identity)
    log.info("identity 灌入: %s", st)

    wx = sqlite3.connect(f"file:{args.mirror}?mode=ro", uri=True)
    talkers = [r[0] for r in wx.execute(
        "SELECT talker FROM message GROUP BY talker ORDER BY count(*) DESC")]
    log.info("会话数: %d", len(talkers))

    tot = {"inserted": 0, "skipped": 0}
    for i, talker in enumerate(talkers):
        rows = [normalize_row(*r) for r in wx.execute(
            "SELECT msgId,msgSvrId,type,isSend,createTime,talker,content,imgPath"
            " FROM message WHERE talker=? ORDER BY msgId", (talker,))]
        st = db.transform_batch(talker, rows, identity=identity)
        tot["inserted"] += st["inserted"]; tot["skipped"] += st["skipped"]
        if (i + 1) % 10 == 0 or i + 1 == len(talkers):
            log.info("  [%d/%d] %s: +%d", i + 1, len(talkers), talker, st["inserted"])
    log.info("消息转换完成: %s (%.1fs)", tot, time.time() - t0)

    # ---- 缩略图/原图从本地缓存落盘 ----
    if args.thumb_cache:
        ws = os.path.abspath(args.workspace)
        th_root = os.path.join(ws, "agentdb", "thumbs")
        fu_root = os.path.join(ws, "agentdb", "full")
        conn = sqlite3.connect(args.out)
        conn.row_factory = sqlite3.Row
        q = conn.execute(
            "SELECT id, talker, img_idx, extra_json FROM messages"
            " WHERE kind='image' AND thumb_path=''")
        n_th = n_fu = n_miss = 0
        for r in q.fetchall():
            ex = json.loads(r["extra_json"] or "{}")
            md5 = ex.get("thumb_md5", "")
            if not md5:
                n_miss += 1; continue
            sub = os.path.join(md5[:2], md5[2:4])
            src_th = os.path.join(args.thumb_cache, sub, f"th_{md5}")
            dst_dir = os.path.join(th_root, r["talker"])
            os.makedirs(dst_dir, exist_ok=True)
            if os.path.exists(src_th):
                dst = os.path.join(dst_dir, f"{r['img_idx']}_th_{md5}.jpg")
                if not os.path.exists(dst):
                    shutil.copyfile(src_th, dst)
                rel = os.path.relpath(dst, ws)
                conn.execute(
                    "UPDATE messages SET thumb_path=?,"
                    " fetch_status='thumb_ok' WHERE id=?", (rel, r["id"]))
                n_th += 1
            else:
                n_miss += 1
            # 已下载原图（<thumb_md5>.jpg）登记 full_path
            # 2026-09-09 新策略：设备侧原图是 wxgf 容器（32B 头 + 裸 HEVC），
            # 视觉模型读不了 → 落盘后解码成可读 JPEG，full_path 指向解码件，
            # raw 原样留存（<img_idx>_<md5>.jpg），解码失败则退回 raw +
            # fetch_status='full_raw_wxgf'（与 fetch.py 同一状态机语义）。
            src_fu = os.path.join(args.thumb_cache, sub, f"{md5}.jpg")
            if os.path.exists(src_fu):
                fd = os.path.join(fu_root, r["talker"])
                os.makedirs(fd, exist_ok=True)
                dstf = os.path.join(fd, f"{r['img_idx']}_{md5}.jpg")
                if not os.path.exists(dstf):
                    shutil.copyfile(src_fu, dstf)
                status, store_path = "full_ok", dstf
                try:
                    from src.shared import wxgf as _wxgf
                    if _wxgf.is_wxgf_file(dstf):
                        dec = _wxgf.decode_wxgf_file(
                            dstf, dst_path=os.path.join(
                                fd, f"{r['img_idx']}_{md5}_dec.jpg"))
                        if dec:
                            store_path = dec
                        else:
                            status = "full_raw_wxgf"
                            log.warning("  wxgf 解码失败，保留 raw: %s", dstf)
                except Exception as e:  # noqa: BLE001 — 解码不可用不阻塞 ETL
                    status = "full_raw_wxgf"
                    log.warning("  wxgf 解码异常（保留 raw）: %s", e)
                conn.execute(
                    "UPDATE messages SET full_path=?, fetch_status=? WHERE id=?",
                    (os.path.relpath(store_path, ws), status, r["id"]))
                n_fu += 1
        conn.commit()
        log.info("缩略图落盘 %d，原图登记 %d，缺文件 %d", n_th, n_fu, n_miss)

    log.info("统计: %s", db.stats())
    log.info("总耗时 %.1fs", time.time() - t0)


if __name__ == "__main__":
    main()
