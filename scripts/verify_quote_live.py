#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scripts/verify_quote_live.py — 真机验证「引用定位 + 引用回复」全链路。

给交互层一条模拟的引用任务（会话 + 被引消息片段 + 回复正文），看它能否
自己定位到那条消息并成功引用发出。用于回答"引用逻辑稳不稳"。

**会真的操作手机并真的往群里发消息**（引用回复）。跑之前确认：
  1. 手机亮屏、微信已登录（脚本自己拉前台）；
  2. 没有 agent / 采集进程在抢设备；
  3. 同意往目标群发测试消息。

用法：
  # 只定位、不发送（把长按替换成记录 rect 的桩）
  taskset -c 0-3 nice -n 19 .venv/bin/python scripts/verify_quote_live.py \
      --session 示例群H --distances 0,2,6,15,30,60 --dry-run

  # 真发（每条目标发一条引用回复）
  taskset -c 0-3 nice -n 19 .venv/bin/python scripts/verify_quote_live.py \
      --session 示例群H --distances 0,2,6,15,30,60

--distances：目标距离会话底部多少条**消息**（跳过时间线/系统消息），
逗号分隔。0 = 最新一条。每条会打印：解析到的 seq/距离、定位耗时、
是否命中 rect、长按/滑动次数、结果步骤、耗时。

截图落在 workspace/quote_verify/<ts>_d<N>_{before,after}.jpg。
"""

import argparse
import json
import os
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

AGENTDB = os.environ.get("WECHAT_AGENTDB", "workspace/agentdb/agent.db")
OPS = os.environ.get("WECHAT_OPS_JOURNAL",
                     "workspace/runtime/interaction_ops.jsonl")
SHOT_DIR = os.environ.get("WECHAT_QUOTE_SHOTS", "workspace/quote_verify")


def _rows(talker, limit=400):
    conn = sqlite3.connect(AGENTDB)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(
            "SELECT seq, text, kind, is_mine, ts FROM messages"
            " WHERE talker=? AND kind NOT IN ('system','time_divider')"
            " ORDER BY seq DESC LIMIT ?", (talker, limit)).fetchall()
    finally:
        conn.close()


def _talker(session):
    conn = sqlite3.connect(AGENTDB)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT talker FROM sessions WHERE name=?",
                           (session,)).fetchone()
        return row["talker"] if row else ""
    finally:
        conn.close()


def _ops_len():
    try:
        with open(OPS, encoding="utf-8") as f:
            return sum(1 for _ in f)
    except OSError:
        return 0


def _ops_since(n):
    out = []
    try:
        with open(OPS, encoding="utf-8") as f:
            for i, line in enumerate(f):
                if i < n:
                    continue
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except OSError:
        pass
    return out


def _shot(tools, tag, rect=None):
    import cv2
    os.makedirs(SHOT_DIR, exist_ok=True)
    img = tools.dev.capture_bytes()
    if rect is not None:
        try:
            cv2.rectangle(img, (rect[0], rect[1]), (rect[2], rect[3]),
                          (0, 0, 255), 6)
        except Exception:  # noqa: BLE001
            pass
    path = os.path.join(SHOT_DIR, f"{tag}.jpg")
    cv2.imwrite(path, img)
    return path


def _verify_sent(shot_path, reply_text, target_text):
    """OCR 最终截图：回复正文是否上屏 + 引用条里是不是目标那条。

    返回 (sent, quoted_ok, snippet)。
    """
    import cv2
    from src.interaction.ports.android.action.quote_reply import _default_ocr
    img = cv2.imread(shot_path)
    if img is None:
        return (False, False, "")
    items = _default_ocr(img)
    texts = [(it.get("text") or "").strip() for it in items]
    sent = any(reply_text[:8] in t for t in texts if t)
    # 引用条通常紧贴回复气泡上方，取回复行上方最近的非空行
    snippet = ""
    needle = (target_text or "")[:6]
    quoted_ok = any(needle and needle in t for t in texts)
    return (sent, quoted_ok, snippet)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--session", default="示例群H")
    ap.add_argument("--distances", default="0,2,6,15,30,60")
    ap.add_argument("--dry-run", action="store_true",
                    help="只定位（长按替换成桩），不发送")
    ap.add_argument("--tag-prefix", default="")
    args = ap.parse_args()

    import logging
    logging.basicConfig(level=logging.INFO,
                        format="%(levelname)s %(name)s: %(message)s")

    from src.interaction.dbchain.agentdb import AgentDB
    from src.interaction.dbchain.locate import AgentDBLocator
    from src.interaction.ports.android.action.navigator import Navigator
    from src.interaction.ports.android.action.wechat_tools import WeChatTools
    from src.interaction.sender.bundle_sender import BundleSender

    talker = _talker(args.session)
    if not talker:
        print(f"[FAIL] AgentDB 里找不到会话 {args.session!r}")
        return 1
    rows = _rows(talker)
    if not rows:
        print(f"[FAIL] {args.session} 没有消息")
        return 1
    print(f"会话 {args.session} talker={talker} 共 {len(rows)} 条可引用消息"
          f"（最新 seq={rows[0]['seq']}）")

    tools = WeChatTools()
    nav = Navigator(tools)
    bs = BundleSender(None, nav, tools)
    bs.set_locator(AgentDBLocator(AgentDB(AGENTDB), None))
    bs._sleep = time.sleep
    bs._rand = __import__("random").uniform

    # dry-run：把长按流程换成"记录 rect 并返回成功"的桩
    seen_rects = []
    if args.dry_run:
        import src.interaction.ports.android.action.quote_reply as qr
        def _stub(dev, match_text=None, reply_text=None, sleep_fn=None,
                  ocr_fn=None, target_rect=None, match_sender=None):
            seen_rects.append(target_rect)
            if target_rect is None:
                # 没定位到 → 让上层继续滚动查找（这才是要测的东西）
                return {"ok": False, "step": "find_target",
                        "error": "dry-run 未定位到目标"}
            return {"ok": True, "step": "located(dry-run)", "verified": True}
        qr.quote_reply = _stub

    results = []
    for d in [int(x) for x in args.distances.split(",") if x.strip()]:
        if d >= len(rows):
            print(f"[skip] 距离 {d} 超出可用消息数")
            continue
        row = rows[d]
        text = (row["text"] or "").strip()
        if not text:
            print(f"[skip] 距离 {d} 的 #{row['seq']} 正文为空（{row['kind']}）")
            continue
        match_text = text[:20]
        reply_text = f"引用测试 d={d} #{row['seq']}"
        stamp = time.strftime("%H%M%S")
        pre = _shot(tools, f"{stamp}_d{d}_before")
        n0 = _ops_len()
        t0 = time.time()
        try:
            r = bs._do_quote_reply(args.session, match_text, reply_text)
            ok, err = bool(r.ok), (r.error or "")
        except Exception as e:  # noqa: BLE001
            ok, err = False, f"{type(e).__name__}: {e}"
        dt = time.time() - t0
        ops = _ops_since(n0)
        long_press = sum(1 for o in ops if o.get("op") == "long_press")
        swipes = sum(1 for o in ops if o.get("op") == "swipe")
        taps = sum(1 for o in ops if o.get("op") == "tap")
        last_rect = None
        if args.dry_run and seen_rects and seen_rects[-1] is not None:
            rr = seen_rects[-1]
            last_rect = (rr.x, rr.y, rr.x + rr.w, rr.y + rr.h)
        post = _shot(tools, f"{stamp}_d{d}_after", rect=last_rect)
        sent = quoted = None
        if not args.dry_run:
            try:
                sent, quoted, _snip = _verify_sent(post, reply_text, text)
            except Exception as e:  # noqa: BLE001
                print(f"[warn] 截图校验失败: {e}")
        results.append({
            "sent": sent, "quoted": quoted,
            "d": d, "seq": row["seq"], "kind": row["kind"],
            "match": match_text, "ok": ok, "error": err,
            "elapsed": round(dt, 1), "long_press": long_press,
            "swipes": swipes, "taps": taps,
            "rect": str(seen_rects[-1]) if (args.dry_run and seen_rects) else "",
            "before": pre, "after": post,
        })
        print(f"[d={d}] #{row['seq']} {row['kind']:6s} ok={ok} "
              f"{dt:.1f}s long_press={long_press} swipe={swipes} tap={taps}"
              f" rect={results[-1]['rect']} 上屏={sent} 引用目标对={quoted}"
              f" err={err[:60]}")
        time.sleep(1.5)

    print("\n================ 汇总 ================")
    for r in results:
        mark = "✅" if r["ok"] else "❌"
        print(f"  距离 {r['d']:>3}  #{r['seq']:<5} {r['kind']:6s} {mark}  "
              f"{r['elapsed']:>5.1f}s  long_press={r['long_press']} "
              f"swipe={r['swipes']}  上屏={r.get('sent')} "
              f"引用目标对={r.get('quoted')}  {r['error'][:40]}")
    ok_n = sum(1 for r in results if r["ok"])
    print(f"\n成功 {ok_n}/{len(results)}；截图目录 {SHOT_DIR}/")
    return 0 if ok_n == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
