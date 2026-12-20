#!/usr/bin/env python3
"""scripts/verify_locate_live.py — 真机验证图片气泡定位（几何 + 顺序）。

离线回归在 tests/test_locate_media_blocks.py；本脚本负责**真机**那一环：
截当前屏 → 用 AgentDB 里的目标图片宽高比定位气泡 → 打印 rect/比例/候选数，
可选 `--tap` 真的点一下、`--save` 落一张标注图人工核对。

用法：
  .venv/bin/python scripts/verify_locate_live.py --session 文件传输助手 --img-idx 1
  .venv/bin/python scripts/verify_locate_live.py --msg-id 123456 --tap --save /tmp/hit.png

注意：设备侧只读（screencap）；`--tap` 会真的点屏幕，请确认手机停在目标会话。
"""

import argparse
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

ADB = os.environ.get("WECHAT_ADB", "tools/platform-tools/adb")
SERIAL = os.environ.get("WECHAT_SERIAL", "YOUR_DEVICE_SERIAL")
AGENTDB = os.environ.get(
    "WECHAT_AGENTDB", "workspace/agentdb/agent.db")


def screencap(serial):
    import numpy as np
    import cv2
    out = subprocess.run([ADB, "-s", serial, "exec-out", "screencap", "-p"],
                         capture_output=True, check=True)
    return cv2.imdecode(np.frombuffer(out.stdout, np.uint8),
                        cv2.IMREAD_COLOR)


def find_row(conn, session="", img_idx=0, msg_id=0):
    conn.row_factory = __import__("sqlite3").Row
    if msg_id:
        return conn.execute(
            "SELECT * FROM messages WHERE wx_msg_id=? AND kind='image'"
            " ORDER BY ts DESC LIMIT 1", (msg_id,)).fetchone()
    talker = ""
    if session:
        r = conn.execute("SELECT talker FROM sessions WHERE name=? LIMIT 1",
                         (session,)).fetchone()
        if r is not None:
            talker = r["talker"]
        else:
            talker = session
    if not img_idx:
        return None
    if talker:
        return conn.execute(
            "SELECT * FROM messages WHERE talker=? AND img_idx=?"
            " AND kind='image' LIMIT 1", (talker, img_idx)).fetchone()
    rows = conn.execute(
        "SELECT * FROM messages WHERE img_idx=? AND kind='image' LIMIT 2",
        (img_idx,)).fetchall()
    return rows[0] if len(rows) == 1 else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--session", default="")
    ap.add_argument("--img-idx", type=int, default=0)
    ap.add_argument("--msg-id", type=int, default=0)
    ap.add_argument("--serial", default=SERIAL)
    ap.add_argument("--agentdb", default=AGENTDB)
    ap.add_argument("--save", default="")
    ap.add_argument("--tap", action="store_true")
    ap.add_argument("--no-ocr", action="store_true",
                    help="跳过 OCR（只测纯几何路径）")
    args = ap.parse_args()

    import logging
    import sqlite3
    import cv2
    logging.basicConfig(level=logging.INFO,
                        format="%(levelname)s %(name)s: %(message)s")

    from src.interaction.dbchain.agentdb import AgentDB
    from src.interaction.dbchain.locate import AgentDBLocator

    conn = sqlite3.connect(args.agentdb)
    row = find_row(conn, args.session, args.img_idx, args.msg_id)
    if row is None:
        print("[FAIL] 找不到目标图片消息（--session/--img-idx 或 --msg-id）")
        return 2
    talker = row["talker"]
    agentdb = AgentDB(args.agentdb)
    locator = AgentDBLocator(agentdb, None)
    target = locator._adb_target(talker, row)
    if target is None:
        print("[FAIL] LocateTarget 构造失败")
        return 2
    print(f"[info] talker={talker} wx_msg_id={target.wx_msg_id} "
          f"img_idx={target.img_idx} thumb_md5={target.thumb_md5[:12]} "
          f"img_w={getattr(target, 'img_w', 0)} "
          f"img_h={getattr(target, 'img_h', 0)}")

    t0 = time.time()
    screen = screencap(args.serial)
    print(f"[info] 截图 {screen.shape} {time.time() - t0:.1f}s")

    ocr_items = None
    if not args.no_ocr:
        try:
            from src.interaction.ports.android.perception.ocr_engine \
                import run_ocr
            ocr_items = run_ocr(screen)
            print(f"[info] OCR {len(ocr_items)} 项")
        except Exception as e:  # noqa: BLE001
            print(f"[warn] OCR 失败，走纯几何路径：{e}")

    hit = locator.locate_image_bubble(target, screen, ocr_items=ocr_items)
    if not hit:
        print("[FAIL] 未命中（宁缺毋滥）——看上面 locate: 日志的放弃原因")
        if args.save:
            cv2.imwrite(args.save, screen)
            print(f"[info] 原图已存 {args.save}")
        return 1
    print(f"[OK] rect={hit['rect']} score={hit.get('score')} "
          f"method={hit.get('method')} aspect={hit.get('aspect')} "
          f"target_aspect={hit.get('aspect_target')} "
          f"candidates={hit.get('candidates')} "
          f"reason={hit.get('picked_reason')}")
    if args.save:
        img = screen.copy()
        x, y, w, h = hit["rect"]
        cv2.rectangle(img, (x, y), (x + w, y + h), (0, 0, 255), 4)
        cv2.imwrite(args.save, img)
        print(f"[info] 标注图已存 {args.save}")
    if args.tap:
        cx, cy = hit["rect"][0] + hit["rect"][2] // 2, \
            hit["rect"][1] + hit["rect"][3] // 2
        subprocess.run([ADB, "-s", args.serial, "shell", "input", "tap",
                        str(cx), str(cy)], check=True)
        print(f"[info] 已点击 ({cx},{cy})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
