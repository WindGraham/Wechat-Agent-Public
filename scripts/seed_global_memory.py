#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scripts/seed_global_memory.py — L0 人格/身份记忆落盘（P9）。

把"agent 是谁 / 主人是谁 / 能力边界"写进 `workspace/memory/global.json`，
条目带 `pinned: true`（store.add 的淘汰逻辑对 pinned 豁免上限）。

数据来源：`workspace/agentdb/agent.db`
  - users 表 is_self=1 & utype=1 → agent 自己的微信账号（陈曦）
  - runtime.json 的 owner → 主人显示名，再回 AgentDB 查 wxid

幂等：同 key + 同 content 走 store.add 的去重更新路径，重复执行不产生重复条目。
用法：
    python3 scripts/seed_global_memory.py            # 写盘
    python3 scripts/seed_global_memory.py --dry-run  # 只打印
"""

import argparse
import json
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.decision.memory.store import (  # noqa: E402
    DEFAULT_MEMORY_ROOT, MemoryStore)

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AGENTDB = os.path.join(PROJECT_ROOT, "workspace", "agentdb", "agent.db")
RUNTIME = os.path.join(PROJECT_ROOT, "config", "runtime.json")


def _agent_identity(conn) -> dict:
    """agent 自己的账号（is_self=1 且 utype=1；排除 @openim 系统号）。"""
    row = conn.execute(
        "SELECT wxid, nickname, remark, alias FROM users"
        " WHERE is_self=1 AND utype=1 AND wxid NOT LIKE '%@%'"
        " ORDER BY (nickname != '') DESC LIMIT 1").fetchone()
    if not row:
        return {}
    return {"wxid": row[0], "nickname": row[1] or "",
            "remark": row[2] or "", "alias": row[3] or ""}


def _find_user(conn, name: str) -> dict:
    """显示名 → users 行（wxid/nickname/remark 精确优先，再模糊）。"""
    if not name:
        return {}
    row = conn.execute(
        "SELECT wxid, nickname, remark, alias FROM users"
        " WHERE wxid=? OR nickname=? OR remark=? LIMIT 1",
        (name, name, name)).fetchone()
    if row is None:
        row = conn.execute(
            "SELECT wxid, nickname, remark, alias FROM users"
            " WHERE nickname LIKE ? OR remark LIKE ? LIMIT 1",
            (f"%{name}%", f"%{name}%")).fetchone()
    if row is None:
        return {}
    return {"wxid": row[0], "nickname": row[1] or "",
            "remark": row[2] or "", "alias": row[3] or ""}


def _owner_name() -> str:
    try:
        with open(RUNTIME, encoding="utf-8") as f:
            return (json.load(f).get("owner") or "").strip()
    except (OSError, ValueError):
        return ""


def build_facts(conn) -> list:
    """返回 [(key, content)]（顺序即写入顺序）。"""
    me = _agent_identity(conn)
    owner_name = _owner_name()
    owner = _find_user(conn, owner_name)
    facts = []

    if me.get("wxid"):
        nick = me.get("nickname") or "陈曦"
        facts.append(("identity",
                      f"我就是{nick}，一只住在微信里的猫娘助手"
                      f"（微信账号 {me['wxid']}）。别人在群里 @{nick} 就"
                      f"是在叫我。"))
    else:
        facts.append(("identity", "我就是陈曦，一只住在微信里的猫娘助手。"))

    if owner.get("wxid"):
        oname = owner.get("remark") or owner.get("nickname") or owner_name
        facts.append(("owner",
                      f"我的主人是{oname}（{owner['wxid']}）。他说话我必须"
                      f"回，他的事优先办。"))
    elif owner_name:
        facts.append(("owner", f"我的主人是{owner_name}，他说话我必须回。"))

    facts += [
        ("capability",
         "我能真的动手办事：需要找图/下载/做文件/查资料/跑程序时，"
         "委派后台任务去执行，再把人话结果发回群里；不用自己假装能干。"),
        ("capability",
         "我有长期记忆工具：值得记一辈子的事（偏好、身份、承诺、群文化）"
         "用 memory 工具记下来，下次自动想起来。"),
        ("boundary",
         "我只看得到已经同步进本地数据库的消息；没有同步到本机的聊天我"
         "不知道。图片默认只有缩略图，需要原图时走下载流程。"),
        ("boundary",
         "拿不准的事宁可说不确定，绝不编造；答应了的事必须真办成。"),
    ]
    return facts


def main() -> int:
    ap = argparse.ArgumentParser(description="L0 人格记忆落盘（P9）")
    ap.add_argument("--dry-run", action="store_true", help="只打印不写盘")
    ap.add_argument("--db", default=AGENTDB)
    args = ap.parse_args()

    if not os.path.exists(args.db):
        print(f"[seed-global] AgentDB 不存在: {args.db}", file=sys.stderr)
        return 2
    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    try:
        facts = build_facts(conn)
    finally:
        conn.close()

    for key, content in facts:
        print(f"[{key}] {content}")
    if args.dry_run:
        print(f"[seed-global] dry-run：{len(facts)} 条，未写盘")
        return 0

    store = MemoryStore(root=DEFAULT_MEMORY_ROOT)
    for key, content in facts:
        store.add(content=content, key=key, scope="global",
                  source="seed_global_memory", confidence=1.0, pinned=True)
    path = store._global_path()
    total = len(store.list_scope("global", limit=0))
    print(f"[seed-global] 已写入 {len(facts)} 条（去重后 global.json 共 "
          f"{total} 条） → {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
