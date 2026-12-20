# -*- coding: utf-8 -*-
"""local_ids.py — 本机微信账号标识的本地取值入口（真实值不进 git）。

真实 wxid 不写进仓库，放在 `workspace/runtime/identity.json`
（`.gitignore` 已覆盖 `workspace/`）。仓库里只保留占位符：

    PLACEHOLDER_OWNER = "wxid_ownerplaceholder"   # 主人
    PLACEHOLDER_SELF  = "wxid_selfplaceholder"    # 库主（本机账号）

优先级：环境变量 > identity.json > 占位符。

    WECHAT_OWNER_WXID   主人 wxid
    WECHAT_SELF_WXIDS   逗号分隔的"自己人" wxid 列表

identity.json 结构：

    {"owner_wxid": "wxid_xxxx", "self_wxids": ["wxid_yyyy", "wxid_zzzz"]}

缺失时只记一条 warning，不抛异常 —— 拿不到真实值会退化成占位符，
调用方（identity.py / agentdb.py）仍能工作，但self/他人判定会不准，
所以启动日志里必须看见这条 warning。
"""

import json
import logging
import os

log = logging.getLogger("shared.local_ids")

#: 仓库内占位符（真实值在本地配置里）
PLACEHOLDER_OWNER = "wxid_ownerplaceholder"
PLACEHOLDER_SELF = "wxid_selfplaceholder"

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
IDENTITY_PATH = os.path.join(PROJECT_ROOT, "workspace", "runtime",
                             "identity.json")

_cache = None
_warned = False


def _load():
    """读一次并缓存。失败返回占位符，同时打 warning（只打一次）。"""
    global _cache, _warned
    if _cache is not None:
        return _cache

    data = {}
    try:
        with open(IDENTITY_PATH, encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            data = loaded
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as e:
        log.warning("identity.json 读取失败 %s: %s", IDENTITY_PATH, e)

    env_owner = (os.environ.get("WECHAT_OWNER_WXID") or "").strip()
    env_self = (os.environ.get("WECHAT_SELF_WXIDS") or "").strip()

    if env_self:
        self_ids = [p.strip() for p in env_self.split(",") if p.strip()]
    else:
        raw = data.get("self_wxids") or []
        if isinstance(raw, str):
            raw = [p.strip() for p in raw.split(",") if p.strip()]
        self_ids = [str(p).strip() for p in raw if str(p).strip()]

    owner = env_owner or str(data.get("owner_wxid") or "").strip()

    if not owner and not self_ids and not _warned:
        _warned = True
        log.warning(
            "未找到本地账号标识（%s 不存在或无内容），已退化为占位符 %s —— "
            "self/他人判定会不准，请补 workspace/runtime/identity.json",
            IDENTITY_PATH, PLACEHOLDER_SELF)

    _cache = {"owner_wxid": owner, "self_wxids": self_ids}
    return _cache


def owner_wxid() -> str:
    """主人 wxid；未配置时返回占位符。"""
    return _load()["owner_wxid"] or PLACEHOLDER_OWNER


def self_wxids() -> set:
    """「自己人」wxid 集合（库主 + 同一自然人的其它账号）；未配置时返回占位符。"""
    return set(_load()["self_wxids"]) or {PLACEHOLDER_SELF}


def invalidate():
    """丢弃缓存（测试/热更新用）。"""
    global _cache
    _cache = None
