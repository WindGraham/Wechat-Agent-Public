#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scripts/verify_view_live.py — 真机验证「按需取原图」全链路（view_image）。

链路：ImageViewService.view(attrs, session) → 进会话 → locate 定位图片气泡 →
点开大图 → 等微信落原图 → root cp/pull → wxgf 解码 → AgentDB 回写 full_path。

**会真的操作手机**（进会话/点开/返回）。跑之前请确认：
  1. 手机亮屏、微信已登录、停在任意页面（脚本自己会进会话）；
  2. 没有 agent/采集进程在同时抢设备；
  3. 目标图片确实在当前会话的**最近一屏**里（脚本不做滚动查找）。

用法：
  # 只看能不能定位（不点开、不下载）
  taskset -c 0-3 .venv/bin/python scripts/verify_view_live.py \
      --session 文件传输助手 --img-idx 1 --dry-run

  # 真取原图
  taskset -c 0-3 .venv/bin/python scripts/verify_view_live.py \
      --session 文件传输助手 --img-idx 1

退出码：0 成功；1 失败（看日志里的放弃原因）。
"""

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

ACCT = os.environ.get("WECHAT_ACCT_DIR", "YOUR_ACCOUNT_MD5_DIR")
ADB = os.environ.get("WECHAT_ADB", "tools/platform-tools/adb")
SERIAL = os.environ.get("WECHAT_SERIAL", "YOUR_DEVICE_SERIAL")
AGENTDB = os.environ.get("WECHAT_AGENTDB", "workspace/agentdb/agent.db")
MEDIA_ROOT = os.environ.get("WECHAT_MEDIA_ROOT", "workspace/media")


class _LocateOnlyFetcher:
    """--dry-run 用：只调 tap_fn（=定位），不点开、不下载。"""

    def __init__(self):
        self.calls = []

    def fetch(self, wx_msg_id, tap_fn=None):
        ok = bool(tap_fn()) if tap_fn else False
        self.calls.append((wx_msg_id, ok))
        return type("R", (), {"ok": ok, "path": "", "decoded_path": "",
                              "source": "dry-run", "error":
                              "" if ok else "屏上未定位到目标图片"})()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--session", default="文件传输助手")
    ap.add_argument("--img-idx", type=int, default=0)
    ap.add_argument("--msg-id", type=int, default=0)
    ap.add_argument("--serial", default=SERIAL)
    ap.add_argument("--dry-run", action="store_true",
                    help="只验证定位（tap_fn），不真的点开/下载")
    args = ap.parse_args()

    import logging
    logging.basicConfig(level=logging.INFO,
                        format="%(levelname)s %(name)s: %(message)s")

    from src.interaction.dbchain.agentdb import AgentDB
    from src.interaction.dbchain.fetch import AgentDBImageFetcher
    from src.interaction.dbchain.locate import AgentDBLocator
    from src.interaction.dbchain.mirror import AdbDevice
    from src.interaction.dbchain.view import ImageViewService
    from src.interaction.ports.android.action.wechat_tools import WeChatTools
    from src.interaction.sender.bundle_sender import BundleSender

    tools = WeChatTools()
    adb = AdbDevice(ADB, args.serial)
    agentdb = AgentDB(AGENTDB)
    locator = AgentDBLocator(agentdb, None)
    bs = BundleSender(None, None, tools)
    bs.set_locator(locator)
    fetcher = (_LocateOnlyFetcher() if args.dry_run else
               AgentDBImageFetcher(adb=adb, acct_dir=ACCT,
                                   mirror_path_provider=lambda: "",
                                   media_root=MEDIA_ROOT, agentdb=agentdb))
    svc = ImageViewService(
        agentdb=agentdb, fetcher=fetcher, tools=tools,
        tap_provider=bs.image_tap_fn,
        talker_fn=getattr(locator, "_talker_for_session", None),
        busy_fn=lambda: bool(getattr(bs, "_mutex", False)))

    attrs = {}
    if args.msg_id:
        attrs["msg_id"] = str(args.msg_id)
    if args.img_idx:
        attrs["img_idx"] = str(args.img_idx)
    t0 = time.time()
    out = svc.view(attrs, args.session)
    print(f"\n[结果] {out}\n[耗时] {time.time() - t0:.1f}s")
    if isinstance(fetcher, _LocateOnlyFetcher):
        print(f"[dry-run] fetch 调用 {fetcher.calls}")
        return 0 if (fetcher.calls and fetcher.calls[-1][1]) else 1
    return 0 if out.startswith("已取到原图") else 1


if __name__ == "__main__":
    sys.exit(main())
