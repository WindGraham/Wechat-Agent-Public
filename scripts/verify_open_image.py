#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""verify_open_image.py — 点开大图离线端到端验证（不接设备、不做任何 adb 操作）。

模拟「点开查看器 → 微信自动下载原图 → dbchain 拉回 → wxgf 解码 → AgentDB 回写」
全链路，用假 adb（pull 把预置 wxgf 容器拷到本地）+ 临时 AgentDB，跑
`AgentDBImageFetcher.fetch(wx_msg_id, tap_fn=...)`，断言：

  1. tap_fn 被调用一次（第一次走 tapped 路径）
  2. 原图（wxgf 容器）落盘且 raw 留存
  3. 解码后 cv2 可读
  4. messages.full_path 指向解码 jpg、fetch_status='full_ok'
  5. extra.raw_full_path 保留原图相对路径
  6. 重复跑幂等：source='local'，不再调 tap_fn，fetch_status 仍 full_ok

用法：
    taskset -c 0-3 .venv/bin/python scripts/verify_open_image.py [--keep]

退出码：0 = 全部断言通过（或 ffmpeg 缺失跳过）；1 = 有断言失败。
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cv2
import numpy as np

from src.interaction.dbchain.agentdb import AgentDB
from src.interaction.dbchain.fetch import AgentDBImageFetcher

ACCT = "YOUR_ACCOUNT_MD5_DIR"
TALKER = "10000000001@chatroom"
THUMB_MD5 = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
WX_MSG_ID = 500
IMG_IDX = 1

# 实测 wxgf 容器头（前 32 字节），与 tests/test_wxgf.py 一致
_WXGF_HEAD = b"wxgf" + bytes.fromhex("130002010b01600000000000000000") + b"\x00" * 12

FAILURES = []


def check(cond, msg):
    if cond:
        print(f"  [OK]   {msg}")
    else:
        print(f"  [FAIL] {msg}")
        FAILURES.append(msg)


def make_wxgf_sample():
    """cv2 造图 → ffmpeg 编裸 HEVC → 前置 32 字节 wxgf 头；不可用返回 None。"""
    from src.shared.wxgf import ffmpeg_available, ffmpeg_bin
    if not ffmpeg_available():
        return None
    png = os.path.join(tempfile.gettempdir(), f"verify_open_{os.getpid()}_t.png")
    hevc = os.path.join(tempfile.gettempdir(), f"verify_open_{os.getpid()}_t.hevc")
    img = np.zeros((48, 64, 3), np.uint8)
    img[:, :] = (30, 120, 200)
    cv2.rectangle(img, (8, 8), (56, 40), (255, 255, 255), -1)
    if not cv2.imwrite(png, img):
        return None
    p = subprocess.run(
        [ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-i", png,
         "-c:v", "libx265", "-x265-params", "log-level=error",
         "-f", "hevc", "-y", hevc], capture_output=True, timeout=60)
    if p.returncode != 0 or not os.path.exists(hevc):
        return None
    with open(hevc, "rb") as f:
        return _WXGF_HEAD + f.read()


class FakeAdb:
    """假 adb：设备文件用 dict 模拟；shell 支持 stat / ls -l；pull 拷贝文件。"""

    def __init__(self):
        self.files = {}
        self.pull_calls = []
        self.shell_calls = []

    def shell(self, cmd):
        self.shell_calls.append(cmd)
        if cmd.strip().startswith("stat"):
            m = re.search(r"'([^']*)'", cmd)
            path = m.group(1) if m else ""
            data = self.files.get(path)
            return f"{len(data)}\n" if data is not None else ""
        if "ls -l" in cmd:
            m = re.search(r"'([^']*)'", cmd)
            d = m.group(1) if m else ""
            out = []
            for p, data in self.files.items():
                if os.path.dirname(p) == d:
                    out.append(f"-rw------- 1 root root {len(data):>8} "
                               f"Jan  1 00:00 {os.path.basename(p)}")
            return "\n".join(out) + ("\n" if out else "")
        return ""

    def pull(self, remote, local):
        self.pull_calls.append((remote, local))
        name = remote.split("/")[-1]
        for p, data in self.files.items():
            if os.path.basename(p) == name:
                with open(local, "wb") as f:
                    f.write(data)
                return


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true", help="保留临时目录")
    args = ap.parse_args()

    sample = make_wxgf_sample()
    if sample is None:
        print("SKIP: ffmpeg/libx265 不可用，无法合成可解码的 wxgf 样本")
        return 0

    tmp = tempfile.mkdtemp(prefix="verify_open_image_")
    try:
        workspace = os.path.join(tmp, "workspace")
        media_root = os.path.join(workspace, "media")
        os.makedirs(media_root)

        # 临时 AgentDB + 图片行（thumb_ok，等待开原图）
        db = AgentDB(os.path.join(workspace, "agentdb", "agent.db"))
        extra = {"thumb_md5": THUMB_MD5, "md5": hashlib.md5(sample).hexdigest(),
                 "aeskey": "k", "size": len(sample)}
        db.conn.execute(
            "INSERT INTO sessions(talker,kind,name,msg_cursor,img_cursor)"
            " VALUES(?,?,?,?,?)", (TALKER, "chatroom", "测试群", 1, 1))
        db.conn.execute(
            "INSERT INTO messages(talker,seq,wx_msg_id,msg_svr_id,ts,sender_wxid,"
            " sender_group_nick,sender_nickname,sender_remark,is_mine,kind,text,"
            " extra_json,img_idx,thumb_path,full_path,fetch_status)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (TALKER, 1, WX_MSG_ID, 9500, 1000, "", "", "", "", 0, "image", "",
             json.dumps(extra), IMG_IDX,
             f"agentdb/thumbs/{TALKER}/1_th_{THUMB_MD5}.jpg", "", "thumb_ok"))
        db.conn.commit()

        dev_path = (f"/data/data/com.tencent.mm/MicroMsg/{ACCT}/image2/"
                    f"{THUMB_MD5[0:2]}/{THUMB_MD5[2:4]}/{THUMB_MD5}.jpg")

        adb = FakeAdb()
        taps = []

        def tap_fn():
            taps.append(1)
            # 点开后微信把原图下载到设备确定性目录
            adb.files[dev_path] = sample
            return True

        fetcher = AgentDBImageFetcher(
            adb=adb, acct_dir=ACCT, mirror_path_provider=lambda: "",
            media_root=media_root, agentdb=db, sleep=lambda _s: None)

        print(f"临时目录: {tmp}")

        # ---------- 第一次：tapped 路径（点开 → 等下载 → 拉回 → 解码 → 回写）----------
        r = fetcher.fetch(WX_MSG_ID, tap_fn=tap_fn)
        check(len(taps) == 1, "tap_fn 被调用一次")
        check(r.ok, "第一次 fetch 成功")
        check(r.source == "tapped", f"source=tapped（实际 {r.source!r}）")

        decoded = getattr(r, "decoded_path", "")
        check(bool(decoded), "FetchResult.decoded_path 有值")
        raw = os.path.join(os.path.dirname(decoded), f"{IMG_IDX}_{THUMB_MD5}.jpg")
        check(os.path.isfile(raw), f"raw 原文件落盘 {raw}")
        check(open(raw, "rb").read(4) == b"wxgf", "raw 原文件 magic=wxgf（未被覆盖）")
        check(bool(decoded) and cv2.imread(decoded) is not None,
              "解码后 cv2 可读（可喂视觉模型）")

        row = db.conn.execute(
            "SELECT full_path, fetch_status, extra_json FROM messages"
            " WHERE wx_msg_id=?", (WX_MSG_ID,)).fetchone()
        check(row["fetch_status"] == "full_ok",
              f"messages.fetch_status=full_ok（实际 {row['fetch_status']!r}）")
        check(row["full_path"].endswith("_dec.jpg"),
              f"messages.full_path 指向解码 jpg（实际 {row['full_path']!r}）")
        ex = json.loads(row["extra_json"])
        raw_rel = ex.get("raw_full_path", "")
        check(bool(raw_rel), "extra.raw_full_path 保留原图路径")
        check(bool(raw_rel) and os.path.isfile(os.path.join(workspace, raw_rel)),
              "extra.raw_full_path 指向存在的文件")

        # ---------- 第二次：幂等（设备已有原图 → local 短路，不再 tap）----------
        before_taps = len(taps)
        r2 = fetcher.fetch(WX_MSG_ID, tap_fn=tap_fn)
        check(r2.ok and r2.source == "local",
              f"第二次 source=local（实际 {r2.source!r}）")
        check(len(taps) == before_taps, "重复跑不再调用 tap_fn（幂等）")
        row2 = db.conn.execute(
            "SELECT fetch_status FROM messages WHERE wx_msg_id=?",
            (WX_MSG_ID,)).fetchone()
        check(row2["fetch_status"] == "full_ok", "重复跑后 fetch_status 保持 full_ok")

    except Exception as e:  # noqa: BLE001 — 任何异常都计入失败并退出 1
        import traceback
        traceback.print_exc()
        print(f"[FAIL] 异常: {e}")
        FAILURES.append(f"异常: {e}")
    finally:
        if not args.keep:
            shutil.rmtree(tmp, ignore_errors=True)
        else:
            print(f"（--keep）临时目录保留: {tmp}")

    if FAILURES:
        print(f"\n结果: FAIL（{len(FAILURES)} 项失败）")
        for f in FAILURES:
            print(f"  - {f}")
        return 1
    print("\n结果: PASS（全部断言通过）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
