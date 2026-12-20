#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scripts/monitor_health.py — 只读健康巡检（不碰设备、不动 agent）。

每轮采集：网关/agent 进程、AgentDB、镜像、队列、水位、设备在线、日志异常，
写一行 JSON 到 workspace/runtime/health.jsonl，并刷新
workspace/runtime/health_status.txt（人看的单屏摘要）。

用法：
  taskset -c 0-3 nice -n 19 .venv/bin/python scripts/monitor_health.py \
      --interval 60 --window 600
  .venv/bin/python scripts/monitor_health.py --once     # 只跑一轮
  tail -f workspace/runtime/health_status.txt           # 看实时状态

只读约束：只用 curl 查网关、读文件/DB、adb 查状态（devices/dumpsys），
**绝不**发送按键/滑动/重启 agent。
"""

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

AGENT_LOG = os.path.join(ROOT, "logs", "agent.log")
GATEWAY_UNIT = "wechat-agent-gateway"
API = "http://127.0.0.1:13014/api/agent/status"
AGENTDB = os.path.join(ROOT, "workspace", "agentdb", "agent.db")
MIRROR = os.path.join(ROOT, "workspace", "wxdb", "mirror.db")
QUEUE = os.path.join(ROOT, "workspace", "runtime", "queue.json")
WM = os.path.join(ROOT, "workspace", "runtime", "watermarks.json")
OUT_JSONL = os.path.join(ROOT, "workspace", "runtime", "health.jsonl")
OUT_TXT = os.path.join(ROOT, "workspace", "runtime", "health_status.txt")
ADB = os.path.join(ROOT, "tools", "platform-tools", "adb")
SERIAL = os.environ.get("WECHAT_SERIAL", "YOUR_DEVICE_SERIAL")


def _run(cmd, timeout=10):
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout)
        return r.stdout.decode("utf-8", "replace").strip()
    except Exception:  # noqa: BLE001
        return ""


def _api_status():
    out = _run(["curl", "-s", "-m", "5", API])
    try:
        return json.loads(out)
    except Exception:  # noqa: BLE001
        return {}


def _proc_stats(pid):
    try:
        with open(f"/proc/{pid}/stat") as f:
            parts = f.read().split()
        with open(f"/proc/{pid}/statm") as f:
            rss_pages = int(f.read().split()[1])
        return {"cpu_ticks": int(parts[13]) + int(parts[14]),
                "rss_mb": round(rss_pages * 4096 / 1024 / 1024, 1),
                "threads": int(parts[19])}
    except Exception:  # noqa: BLE001
        return {}


def _log_window(window_s):
    """统计 agent.log 最近 window_s 秒内的关键计数。"""
    now = time.time()
    pats = {
        "errors": re.compile(r"\bERROR\b"),
        "malformed": re.compile(r"malformed"),
        "rebuild": re.compile(r"mirror 重建（"),
        "dup_send": re.compile(r"重复发送拦截"),
        "dup_reply": re.compile(r"重复回复拦截"),
        "quote_ok": re.compile(r"quote preview matched"),
        "quote_fail": re.compile(r"quote reply fail"),
        "ingested": re.compile(r"ingest: polled=(\d+) inserted=(\d+)"),
        "sent": re.compile(r"sent segment \d+/\d+"),
        "enter_fail": re.compile(r"enter_session failed"),
    }
    counts = {k: 0 for k in pats}
    inserted = 0
    last_line = ""
    try:
        with open(AGENT_LOG, errors="replace") as f:
            lines = f.readlines()[-4000:]
    except OSError:
        return counts, 0, ""
    for ln in lines:
        m = re.match(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", ln)
        if not m:
            continue
        try:
            ts = time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"))
        except ValueError:
            continue
        if now - ts > window_s:
            continue
        last_line = ln.strip()
        for k, p in pats.items():
            if k == "ingested":
                mm = p.search(ln)
                if mm:
                    inserted += int(mm.group(2))
                continue
            if p.search(ln):
                counts[k] += 1
    return counts, inserted, last_line


def _db_stats(path, table=None, ts_col=None):
    if not os.path.exists(path):
        return {"ok": False, "error": "不存在"}
    out = {"ok": True, "size_mb": round(os.path.getsize(path) / 1048576, 1),
           "mtime": time.strftime("%H:%M:%S",
                                  time.localtime(os.path.getmtime(path)))}
    try:
        c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        if table:
            out["rows"] = c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        if ts_col:
            r = c.execute(f"SELECT MAX({ts_col}) FROM {table}").fetchone()[0]
            if r:
                out["latest_age_s"] = int(time.time() - r / 1000)
                out["latest"] = time.strftime("%H:%M:%S",
                                              time.localtime(r / 1000))
        c.close()
    except Exception as e:  # noqa: BLE001
        out["ok"] = False
        out["error"] = f"{type(e).__name__}: {e}"
    return out


def _mirror_pages():
    try:
        return os.path.getsize(MIRROR) // 1024
    except OSError:
        return 0


def _device():
    out = _run([ADB, "-s", SERIAL, "get-state"], timeout=8)
    focus = _run([ADB, "-s", SERIAL, "shell",
                  "dumpsys window | grep mCurrentFocus"], timeout=8)
    wake = _run([ADB, "-s", SERIAL, "shell",
                 "dumpsys power | grep mWakefulness="], timeout=8)
    return {"state": out or "offline",
            "focus": (focus.split("u0")[-1].strip()[:60] if focus else ""),
            "wake": wake.split("=")[-1].strip() if wake else ""}


def snapshot(window_s):
    st = _api_status()
    agent = st.get("agent") or {}
    pid = agent.get("pid")
    counts, inserted, last_line = _log_window(window_s)
    unit = _run(["systemctl", "--user", "is-active", GATEWAY_UNIT]) or "?"
    snap = {
        "ts": time.time(),
        "time": time.strftime("%F %T"),
        "gateway_unit": unit,
        "agent_state": agent.get("state"),
        "agent_pid": pid,
        "agent_uptime_s": (int(time.time() - agent["started_at"])
                           if agent.get("started_at") else None),
        "agent_proc": _proc_stats(pid) if pid else {},
        "agentdb": _db_stats(AGENTDB, "messages", "ts"),
        "mirror_pages": _mirror_pages(),
        "mirror_mtime": time.strftime(
            "%H:%M:%S", time.localtime(os.path.getmtime(MIRROR)))
        if os.path.exists(MIRROR) else "",
        "queue": (len(json.load(open(QUEUE, encoding="utf-8")))
                  if os.path.exists(QUEUE) else -1),
        "wm_age_s": (int(time.time() - os.path.getmtime(WM))
                     if os.path.exists(WM) else -1),
        "device": _device(),
        "log": counts,
        "inserted": inserted,
        "last_log": last_line[:160],
    }
    return snap


def alerts(snap):
    """返回告警列表（空 = 一切正常）。"""
    out = []
    if snap["gateway_unit"] != "active":
        out.append(f"网关 systemd 单元非 active：{snap['gateway_unit']}")
    if snap["agent_state"] != "running":
        out.append(f"agent 状态={snap['agent_state']}")
    lg = snap["log"]
    if lg.get("malformed"):
        out.append(f"镜像 malformed ×{lg['malformed']}")
    # 重复发送拦截是"守卫在干活"（重启恢复队列时正常出现），只在异常多时告警
    if lg.get("dup_send", 0) > 3:
        out.append(f"重复发送拦截偏多 ×{lg['dup_send']}（可能有重发循环）")
    if lg.get("enter_fail"):
        out.append(f"进会话失败 ×{lg['enter_fail']}")
    if lg.get("quote_fail"):
        out.append(f"引用失败 ×{lg['quote_fail']}")
    fresh = snap["agentdb"].get("latest_age_s")
    if isinstance(fresh, int) and fresh > 600:
        out.append(f"AgentDB 最新消息 {fresh}s 未更新")
    if snap["device"]["state"] != "device":
        out.append(f"设备离线：{snap['device']['state']}")
    if not snap["agentdb"].get("ok"):
        out.append(f"AgentDB 异常：{snap['agentdb'].get('error')}")
    return out


def render(snap, warns):
    lg = snap["log"]
    proc = snap["agent_proc"] or {}
    dev = snap["device"]
    lines = [
        f"[{snap['time']}] 网关={snap['gateway_unit']} "
        f"agent={snap['agent_state']}(pid={snap['agent_pid']}, "
        f"up={snap['agent_uptime_s']}s, cpu={proc.get('cpu_ticks')}t, "
        f"rss={proc.get('rss_mb')}MB, 线程={proc.get('threads')})",
        f"  AgentDB: {snap['agentdb'].get('rows')} 行  "
        f"最新 {snap['agentdb'].get('latest')}"
        f"（{snap['agentdb'].get('latest_age_s')}s 前）"
        f"  镜像 {snap['mirror_pages']} 页（{snap['mirror_mtime']}）",
        f"  近窗: 摄取 {snap['inserted']} 条 | 发送 {lg.get('sent', 0)} | "
        f"引用成功 {lg.get('quote_ok', 0)}/失败 {lg.get('quote_fail', 0)} | "
        f"重建 {lg.get('rebuild', 0)} | malformed {lg.get('malformed', 0)} | "
        f"重复拦截 {lg.get('dup_send', 0)+lg.get('dup_reply', 0)} | "
        f"进会话失败 {lg.get('enter_fail', 0)} | "
        f"ERROR {lg.get('errors', 0)}",
        f"  队列 {snap['queue']} 条 | 水位 {snap['wm_age_s']}s 前 | "
        f"设备 {dev['state']} {dev['wake']} {dev['focus']}",
    ]
    lines.append("  ⚠ " + "；".join(warns) if warns else "  ✅ 无告警")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--interval", type=float, default=60)
    ap.add_argument("--window", type=float, default=600)
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()
    while True:
        try:
            snap = snapshot(args.window)
            warns = alerts(snap)
            snap["alerts"] = warns
            with open(OUT_JSONL, "a", encoding="utf-8") as f:
                f.write(json.dumps(snap, ensure_ascii=False) + "\n")
            with open(OUT_TXT, "w", encoding="utf-8") as f:
                f.write(render(snap, warns) + "\n")
            print(render(snap, warns), flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"[monitor] 采集失败: {type(e).__name__}: {e}", flush=True)
        if args.once:
            return 0
        time.sleep(args.interval)


if __name__ == "__main__":
    sys.exit(main())
