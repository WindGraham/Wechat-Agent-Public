# -*- coding: utf-8 -*-
"""tests/conftest.py — 测试期 CPU 线程上限（2026-09-09 用户要求）。

背景：多个 agent 并发跑全量 pytest 时，OCR/CV 测试不设线程上限会吃满
全部核（实测两个并发 suite 各 300%+，负载 17.6/16 核）。
conftest 在测试模块 import 之前执行，趁 numpy/cv2 尚未 import 把
BLAS 线程数限死：默认 2 核，可用 WECHAT_AGENT_CV_THREADS 覆盖。
"""

import os
import tempfile

# 测试隔离（2026-09-09）：已回复@登记表默认写生产 workspace/runtime/
# replied_mentions.json——测试直接构造 Proxy（内部默认 Policy）时会把自己
# 的假会话名/假 seq 写进去，污染线上判重（实测 '示例群J': ['seq:1', ...] 就是
# 测试留下的，导致 test_cross_session_reply 被自己的残留数据拦掉）。
# 必须在 src.decision.policy.rules 被 import 之前设好。
os.environ.setdefault(
    "WECHAT_AGENT_REPLIED_STORE",
    os.path.join(tempfile.mkdtemp(prefix="dsh-test-replied-"),
                 "replied_mentions.json"))

_LIMIT = os.environ.get("WECHAT_AGENT_CV_THREADS", "2")
for _k in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
           "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS"):
    os.environ.setdefault(_k, _LIMIT)

import pytest


@pytest.fixture(autouse=True)
def _isolate_replied_store(monkeypatch, tmp_path):
    """每个用例一个独立的"已回复@"登记表（绝不碰生产文件）。

    2026-09-09：登记表新增 seq 口径后，测试里反复出现的 seq=1 会跨用例
    互相判重（test_cross_session_reply 被同文件早前用例登记掉 → 回复被
    重复闸门拦掉、退化到兜底回复）。
    """
    monkeypatch.setenv("WECHAT_AGENT_REPLIED_STORE",
                       str(tmp_path / "replied_mentions.json"))
    # 事件流 / 操作流水同样隔离（测试直接构造 Proxy 时默认 journal 会写生产）
    monkeypatch.setenv("WECHAT_AGENT_PROXY_EVENTS",
                       str(tmp_path / "proxy_events.jsonl"))
    monkeypatch.setenv("WECHAT_AGENT_OPS_JOURNAL",
                       str(tmp_path / "interaction_ops.jsonl"))
    yield


try:
    from src.shared.cpu_limit import apply as _apply_cpu_limit
    _apply_cpu_limit(int(_LIMIT))
except Exception:  # 测试环境异常不阻断收集
    pass
