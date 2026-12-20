# -*- coding: utf-8 -*-
"""loop — 运行循环组：统一时间序队列 + 旅程规则。

2026-11-04：ocrcv 屏幕采集引擎整体退役。`run_loop.py`（红点驱动的主循环）、
`screen_watch.py`、`history_collect.py`、`media_pass.py`、`realtime_scan.py`、
`scroll_stitch.py`、`cutline_segment.py`、`roster_sweep.py` 已删除；
主循环由 `dbchain/chain.py::DbChainLoop` 承担（消息来自 WxMirror 增量镜像，
不扫屏、不滚动采集）。

本包现在只剩两块：
- unified_queue：统一时间序队列（通知条目 + 行动条目 + 去重/吞并/@我插队）
- journey：一个条目的完整旅程（进会话 → 执行行动 → 吸收后续 → 回首页）
"""

from .unified_queue import UnifiedQueue, QueueEntry
from .journey import JourneyManager

__all__ = ["UnifiedQueue", "QueueEntry", "JourneyManager"]
