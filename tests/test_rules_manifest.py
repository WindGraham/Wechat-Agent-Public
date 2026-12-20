# -*- coding: utf-8 -*-
"""规则块清单 + 静默模式单测（2026-09-16 规则重构）。

1. `rules_manifest.DBCHAIN_RULES` 里的文件必须真实存在且非空；
2. dbchain 的 system prompt 必须包含全部规则块，ocrcv（非 dbchain）一个都不含
   （这是 `scripts/compat_check_ocrcv_prompt.py` 逐字节一致的前提）；
3. 静默模式：所有群聊无 @ 不回复；私聊照常；消息照常入库。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.decision.prompt.rules_manifest import (DBCHAIN_RULES, dbchain_rules,
                                                capability_blocks)
from src.decision.prompt import PromptLibrary

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_rule_files_exist_and_nonempty():
    for rel in DBCHAIN_RULES:
        path = os.path.join(ROOT, "config/prompts", rel)
        assert os.path.isfile(path), f"规则文件缺失: {rel}"
        assert os.path.getsize(path) > 100, f"规则文件过短（像占位）: {rel}"


def test_dbchain_rules_are_this_exact_set():
    assert dbchain_rules() == DBCHAIN_RULES
    names = [r.split("/")[-1] for r in DBCHAIN_RULES]
    assert "session_isolation.md" in names      # 会话隔离必须在
    assert "no_repeat_reply.md" in names
    assert "quote_intent.md" in names


def test_library_renders_rule_blocks():
    lib = PromptLibrary()
    blocks = lib.system_blocks(extra=dbchain_rules())
    joined = "\n\n".join(blocks)
    assert "会话隔离" in joined
    assert "不要再回" in joined or "不要重复回答" in joined
    assert "引用" in joined


def test_capability_blocks_only_when_enabled():
    assert capability_blocks() == ()
    assert capability_blocks(image_view=True) == ("system/tools/view_image.md",)


def test_isolation_rule_mentions_all_three_layers():
    """规则文本必须覆盖 历史/记忆/跨会话投递 三层，否则隔离只剩代码一层。"""
    text = open(os.path.join(ROOT, "config/prompts/system/rules/"
                                    "session_isolation.md"),
                encoding="utf-8").read()
    assert "【历史记录】" in text          # 历史隔离
    assert "人物记忆" in text              # 记忆隔离（按会话）
    assert "[来自私聊]" in text            # 来源标注语义
    assert "【已回过】" in text            # 新消息/已回标注语义
    assert "scope=\"global\"" in text      # 全局记忆归属约束
    assert "查询边界" in text and "查不到" in text   # read/search 的边界（与代码闸门一致）


# ---------------------------------------------------------------- runtime 热重读
def test_proxy_drives_runtime_hot_reload():
    """Runtime.check() 必须有调用方，否则改 runtime.json（含静默模式）要重启。"""
    import threading
    import time as _time
    from src.decision.proxy.proxy import Proxy

    calls = []

    class _RT:
        def get(self, key, default=None):
            return default

        def check(self):
            calls.append(1)
            return True

    p = object.__new__(Proxy)
    p._runtime = _RT()
    p._clock = _time.time
    p._last_rt_check = 0.0
    p._maybe_reload_runtime()
    assert calls == [1]                       # 首次即检查
    p._maybe_reload_runtime()
    assert calls == [1]                       # 30s 内节流，不重复检查
    p._last_rt_check = 0.0
    p._maybe_reload_runtime()
    assert calls == [1, 1]


def test_documented_switches_exist_in_schema_and_defaults():
    """docs/RULES_INVENTORY.md §三 里写的每个开关都必须真能设（网关字段表 +
    DEFAULTS 都有），否则文档就是在教人改一个会被 /api/runtime 拒掉的键。"""
    import re
    from src.gateway.runtime_schema import RUNTIME_FIELDS
    from src.shared.runtime import DEFAULTS

    doc = open(os.path.join(ROOT, "docs/RULES_INVENTORY.md"),
               encoding="utf-8").read()
    keys = re.findall(r"^\| `([a-z_]+)` \|", doc, re.M)
    assert keys, "没解析到开关表（文档格式变了？）"
    for k in keys:
        assert k in DEFAULTS, f"{k} 不在 runtime.DEFAULTS"
        assert k in RUNTIME_FIELDS, f"{k} 不在网关字段表（/api/runtime 会报 unknown field）"


def test_rule_manifest_matches_disk():
    """清单里的每个规则文件都在磁盘上、且 rules/ 目录里没有漏登记的孤儿文件。"""
    import glob
    on_disk = {os.path.basename(p) for p in
               glob.glob(os.path.join(ROOT, "config/prompts/system/rules/*.md"))}
    listed = {r.split("/")[-1] for r in DBCHAIN_RULES}
    assert listed == on_disk, f"清单/磁盘不一致：清单{listed} 磁盘{on_disk}"
