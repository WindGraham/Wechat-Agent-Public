#!/usr/bin/env python3
"""微信消息落地接收器。

监听本机 TCP 端口（默认 127.0.0.1:13131），接收从远端微信数据库解码后
经 frp 隧道持续发来的消息，按天追加保存到 logs/wechat-inbox/ 下。

特性：
- 支持多连接并发（每个连接一个线程）
- 按天滚动文件：inbox-YYYYMMDD.log
- 每行一条消息（发送方应发送行分隔的数据）；粘包/拆包按行重组
- 连接建立/断开、异常都记入 inbox-events.log
- 收到 SIGTERM 时优雅退出

用法：
    python3 scripts/wechat_inbox_receiver.py [--host 127.0.0.1] [--port 13131]
"""

from __future__ import annotations

import argparse
import datetime as dt
import signal
import socket
import sys
import threading
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
INBOX_DIR = BASE_DIR / "logs" / "wechat-inbox"
EVENT_LOG = INBOX_DIR / "inbox-events.log"

_write_lock = threading.Lock()
_stop = threading.Event()


def _now() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log_event(msg: str) -> None:
    line = f"[{_now()}] {msg}\n"
    with _write_lock:
        with EVENT_LOG.open("a", encoding="utf-8") as f:
            f.write(line)
    sys.stderr.write(line)
    sys.stderr.flush()


def inbox_file() -> Path:
    return INBOX_DIR / f"inbox-{dt.datetime.now():%Y%m%d}.log"


def append_messages(lines: list[str]) -> None:
    if not lines:
        return
    payload = "".join(line if line.endswith("\n") else line + "\n" for line in lines)
    with _write_lock:
        with inbox_file().open("a", encoding="utf-8", errors="replace") as f:
            f.write(payload)


def handle_conn(conn: socket.socket, peer: str) -> None:
    log_event(f"CONNECT {peer}")
    buf = b""
    try:
        while not _stop.is_set():
            try:
                chunk = conn.recv(65536)
            except socket.timeout:
                continue
            if not chunk:
                break
            buf += chunk
            *ready, buf = buf.split(b"\n")
            if ready:
                lines = [b.decode("utf-8", errors="replace").strip() for b in ready]
                good = [l for l in lines if l]
                append_messages(good)
                log_event(f"RECV {peer} {len(good)} msgs")
    except OSError as exc:
        log_event(f"ERROR {peer} {exc!r}")
    finally:
        if buf.strip():
            tail = buf.decode("utf-8", errors="replace").strip()
            if tail:
                append_messages([tail])
        try:
            conn.close()
        except OSError:
            pass
        log_event(f"CLOSE {peer}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=13131)
    args = ap.parse_args()

    INBOX_DIR.mkdir(parents=True, exist_ok=True)

    def _term(_signum, _frame):
        log_event("SIGTERM received, shutting down")
        _stop.set()

    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGINT, _term)

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((args.host, args.port))
    srv.listen(64)
    srv.settimeout(2.0)
    log_event(f"LISTEN {args.host}:{args.port} inbox_dir={INBOX_DIR}")

    threads: list[threading.Thread] = []
    while not _stop.is_set():
        try:
            conn, addr = srv.accept()
        except socket.timeout:
            continue
        except OSError:
            break
        conn.settimeout(5.0)
        t = threading.Thread(target=handle_conn, args=(conn, f"{addr[0]}:{addr[1]}"), daemon=True)
        t.start()
        threads.append(t)

    srv.close()
    for t in threads:
        t.join(timeout=5)
    log_event("STOPPED")


if __name__ == "__main__":
    main()
