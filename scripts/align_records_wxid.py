#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""align_records_wxid.py — 把"昵称口径"的历史记录对齐到 wxid/talker 口径。

2026-09-09 用户要求：「以前的记录里面可能有一部分用的是昵称，现在统一用
wxid 对齐」。本脚本只做**键对齐**（不改内容语义），三类目标：

  1. workspace/memory/users/<昵称>.json → users/<wxid>.json
     （昵称键合并进 wxid 文件：facts 按 content 去重，aliases 并集）
  2. workspace/runtime/watermarks.json：显示名键 → talker 键
     （决策层 2026-09-09 起用 talker 作水位键）
  3. workspace/runtime/replied_mentions.json：显示名键 → talker 键

默认 `--dry-run`（只打印计划，不写盘）；`--apply` 才真写，且先备份到
`<file>.bak.<ts>`。映射来源：AgentDB `sessions`（name→talker）+
`users`（nickname→wxid）；映射不到的键**原样保留**并列入报告。

用法：
  .venv/bin/python scripts/align_records_wxid.py                # 预演
  .venv/bin/python scripts/align_records_wxid.py --apply        # 执行
  .venv/bin/python scripts/align_records_wxid.py --apply --root .
"""

import argparse
import json
import os
import shutil
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

AGENTDB_REL = os.path.join("workspace", "agentdb", "agent.db")
MEM_USERS_REL = os.path.join("workspace", "memory", "users")
WATERMARKS_REL = os.path.join("workspace", "runtime", "watermarks.json")
REPLIED_REL = os.path.join("workspace", "runtime", "replied_mentions.json")


def _load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")


def _backup(path):
    if not os.path.exists(path):
        return ""
    dst = f"{path}.bak.{int(time.time())}"
    shutil.copy2(path, dst)
    return dst


def _maps(root):
    """→ (name2talker, nick2wxid)（AgentDB 缺失时返回空映射）。"""
    db = os.path.join(root, AGENTDB_REL)
    if not os.path.exists(db):
        print(f"[warn] AgentDB 不存在：{db}")
        return {}, {}
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    n2t, nick2wxid = {}, {}
    try:
        for r in conn.execute("SELECT name, talker FROM sessions"
                              " WHERE name IS NOT NULL AND name != ''"):
            n2t.setdefault(str(r["name"]).strip(), str(r["talker"]).strip())
        for r in conn.execute("SELECT wxid, nickname FROM users"
                              " WHERE nickname IS NOT NULL AND nickname != ''"):
            nick2wxid.setdefault(str(r["nickname"]).strip(),
                                 str(r["wxid"]).strip())
    finally:
        conn.close()
    return n2t, nick2wxid


def migrate_users(root, nick2wxid, apply_):
    """users/<昵称>.json → users/<wxid>.json（合并）。返回 (迁移数, 保留数)。"""
    d = os.path.join(root, MEM_USERS_REL)
    if not os.path.isdir(d):
        return 0, 0
    moved = kept = 0
    for name in sorted(os.listdir(d)):
        if not name.endswith(".json"):
            continue
        key = name[:-5]
        if key.startswith("wxid_") or key.startswith("gh_"):
            continue
        target = nick2wxid.get(key)
        if not target:
            print(f"  [keep] users/{name}（昵称映射不到 wxid，原样保留）")
            kept += 1
            continue
        src = os.path.join(d, name)
        dst = os.path.join(d, f"{target}.json")
        print(f"  [move] users/{name} → users/{target}.json")
        if not apply_:
            moved += 1
            continue
        _backup(src)
        old = _load_json(src) or {}
        new = _load_json(dst) or {}
        facts = []
        seen = set()
        for f in (new.get("facts") or []) + (old.get("facts") or []):
            c = (f.get("content") or "").strip()
            if not c or c in seen:
                continue
            seen.add(c)
            facts.append(f)
        aliases = list(dict.fromkeys(
            list(new.get("aliases") or []) + list(old.get("aliases") or [])
            + [k for k in (old.get("display"), new.get("display")) if k]
            + [key]))
        merged = dict(new)
        merged.update({
            "user": target,
            "display": new.get("display") or old.get("display") or key,
            "aliases": aliases,
            "facts": facts,
            "updated_at": max(float(old.get("updated_at") or 0),
                              float(new.get("updated_at") or 0),
                              time.time()),
            "merged_from": list(dict.fromkeys(
                list(new.get("merged_from") or []) + [key])),
        })
        _save_json(dst, merged)
        os.remove(src)
        moved += 1
    return moved, kept


def migrate_keyed_file(path, n2t, apply_, label):
    """把 JSON 顶层键从显示名换成 talker（映射不到的键保留）。"""
    data = _load_json(path)
    if not isinstance(data, dict) or not data:
        print(f"  [skip] {label}：不存在或为空")
        return 0, 0
    out, moved = {}, 0
    for k, v in data.items():
        t = n2t.get(str(k).strip())
        if t and t != k:
            print(f"  [move] {label} 键 {k!r} → {t!r}")
            out[t] = v
            moved += 1
        else:
            out[k] = v
    if moved and apply_:
        bak = _backup(path)
        _save_json(path, out)
        print(f"  [ok] {label} 已写回（备份 {os.path.basename(bak)}）")
    return moved, len(out) - moved


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=".")
    ap.add_argument("--apply", action="store_true", help="真写盘（默认只预演）")
    args = ap.parse_args()
    root = os.path.abspath(args.root)
    n2t, nick2wxid = _maps(root)
    print(f"[maps] sessions name→talker: {len(n2t)} 条；"
          f"users nickname→wxid: {len(nick2wxid)} 条")
    print(f"[mode] {'APPLY（会写盘，先备份）' if args.apply else 'DRY-RUN（不写盘）'}")
    print("\n== 1. memory/users 昵称键 → wxid ==")
    moved, kept = migrate_users(root, nick2wxid, args.apply)
    print(f"   迁移 {moved} 个，保留 {kept} 个")
    print("\n== 2. watermarks.json 显示名键 → talker ==")
    m2, k2 = migrate_keyed_file(os.path.join(root, WATERMARKS_REL), n2t,
                                args.apply, "watermarks")
    print(f"   迁移 {m2} 个键，保留 {k2} 个")
    print("\n== 3. replied_mentions.json 显示名键 → talker ==")
    m3, k3 = migrate_keyed_file(os.path.join(root, REPLIED_REL), n2t,
                                args.apply, "replied_mentions")
    print(f"   迁移 {m3} 个键，保留 {k3} 个")
    print(f"\n[汇总] users {moved} / watermarks {m2} / replied {m3}"
          f"{'' if args.apply else '（预演，未写盘；加 --apply 执行）'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
