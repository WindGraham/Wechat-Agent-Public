# -*- coding: utf-8 -*-
"""tests/test_gateway_autorestart.py — agent 崩溃自愈（supervisor）。

2026-09-09 用户要求"装一下自愈"。supervisor 的 monitor 线程原本只记录
crashed、不拉起；本文件测新增的自愈边界：

  - rc != 0 → 自动拉起（并继续监视新进程）；
  - rc == 0（正常退出）→ 不拉起；
  - 人工 stop() → 不拉起（否则"我让它停它自己又起来"）；
  - 窗口内超过上限 → 放弃并记崩溃（防"起来就崩"无限刷）。
"""
import os
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.gateway import supervisor as sup


class _FakeProc:
    """poll() 依次返回 codes 里的值，取完一直返回最后一个。"""

    def __init__(self, codes, pid=12345):
        self.pid = pid
        self._codes = list(codes)

    def poll(self):
        if len(self._codes) > 1:
            return self._codes.pop(0)
        return self._codes[0]

    def wait(self, timeout=None):
        return self.poll()


def _mk(tmp_path, monkeypatch, max_restarts=5, backoff=0.01):
    monkeypatch.setattr(sup, "AUTO_RESTART_MAX", max_restarts)
    monkeypatch.setattr(sup, "AUTO_RESTART_BACKOFF_S", backoff)
    monkeypatch.setattr(sup, "MONITOR_POLL_S", 0.01)
    logs = tmp_path / "logs"
    logs.mkdir()
    s = sup.AgentSupervisor(logs_dir=str(logs),
                            pid_file=str(tmp_path / "agent.pid"))
    s._stop_monitor = threading.Event()
    return s


def test_should_restart_budget(tmp_path, monkeypatch):
    s = _mk(tmp_path, monkeypatch, max_restarts=2)
    assert s._should_auto_restart() is True
    s._restart_ts = [s._clock(), s._clock()]
    assert s._should_auto_restart() is False, "达到上限必须放弃"
    # 窗口外的记录被剔除 → 重新允许
    s._restart_ts = [s._clock() - sup.AUTO_RESTART_WINDOW_S - 1]
    assert s._should_auto_restart() is True


def test_should_restart_false_after_manual_stop(tmp_path, monkeypatch):
    s = _mk(tmp_path, monkeypatch)
    s._intentional_stop = True
    assert s._should_auto_restart() is False


def test_monitor_restarts_on_crash(tmp_path, monkeypatch):
    s = _mk(tmp_path, monkeypatch)
    started = []

    def fake_start(*a, **kw):
        started.append(time.time())
        s._proc = _FakeProc([None])      # 新进程"活着"
        return True

    monkeypatch.setattr(s, "start", fake_start)
    s._proc = _FakeProc([1, None])       # 先崩一次，再活着
    t = threading.Thread(target=s._monitor_loop, daemon=True)
    t.start()
    deadline = time.time() + 2.0
    while not started and time.time() < deadline:
        time.sleep(0.02)
    s._stop_monitor.set()
    t.join(timeout=1.0)
    assert started, "崩溃后必须自动拉起"
    assert s._last_exit and s._last_exit["code"] == 1


def test_monitor_does_not_restart_on_clean_exit(tmp_path, monkeypatch):
    s = _mk(tmp_path, monkeypatch)
    started = []
    monkeypatch.setattr(s, "start",
                        lambda *a, **kw: started.append(1) or True)
    s._proc = _FakeProc([0])
    s._monitor_loop()
    assert started == [], "rc=0 不拉起"


def test_monitor_does_not_restart_after_manual_stop(tmp_path, monkeypatch):
    s = _mk(tmp_path, monkeypatch)
    started = []
    monkeypatch.setattr(s, "start",
                        lambda *a, **kw: started.append(1) or True)
    s._intentional_stop = True
    s._proc = _FakeProc([-9])
    s._monitor_loop()
    assert started == [], "人工停止后不得复活"


def test_monitor_gives_up_after_budget(tmp_path, monkeypatch):
    s = _mk(tmp_path, monkeypatch, max_restarts=1)
    started = []

    def fake_start(*a, **kw):
        started.append(1)
        s._proc = _FakeProc([7, None])   # 又崩
        return True

    monkeypatch.setattr(s, "start", fake_start)
    s._proc = _FakeProc([7])
    s._monitor_loop()
    assert len(started) == 1, "上限内只拉起一次"
