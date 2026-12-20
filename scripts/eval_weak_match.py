#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""eval_weak_match.py — OCR 弱匹配离线评估（真实图片 + 真实 OCR）。

目的：校准 locate.py 的 weak_match/sender_match/match_bubbles 阈值。

语料：
- 正样本：workspace/crops/<群>/*.jpg（chatlog.messages.crop_path 引用），
  同行 content 即 ground truth。OCR 裁图 -> 拼接文本 -> weak_match 应 True。
- 负样本：同一批 OCR 文本，对随机其他消息 content 跑 weak_match，应 False。
- 全屏场景：collect_debug 截图跑 match_bubbles，验证气泡聚类 + 弱匹配找回。
- 阈值扫描：长文 [0.65..0.85] × 短文 [0.80..0.95]，输出命中率/误锚率表。

沙箱：中间产物只写 /tmp/weakmatch_eval/；chatlog.db 用 mode=ro 打开。
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import random
import sqlite3
import sys
import time
from collections import defaultdict
from pathlib import Path

# 仓库根 = 脚本上两级
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

# 在导入 locate 前把阈值改成可注入（locate 模块级常量，运行期直接改）
from interaction.dbchain import locate  # noqa: E402
from interaction.msglog.message_log import normalize  # noqa: E402

WORKSPACE = ROOT / "workspace"
CHATLOG_DB = WORKSPACE / "chatlogs" / "chatlog.db"
CROPS_DIR = WORKSPACE / "crops"
COLLECT_DEBUG = WORKSPACE / "collect_debug"
OUT_DIR = Path("/tmp/weakmatch_eval")

# 长度分桶（按 normalize 后字数）
def bucket(n: int) -> str:
    if n < 12:
        return "4-11"
    if n <= 40:
        return "12-40"
    return ">40"


def set_thresholds(long_ratio: float, short_ratio: float,
                   sender_ratio: float = 0.80) -> None:
    """运行期改 locate 模块阈值（不修改源文件）。"""
    locate._LONG_RATIO = long_ratio
    locate._SHORT_RATIO = short_ratio
    locate._SENDER_RATIO = sender_ratio


def get_thresholds() -> tuple:
    return (locate._LONG_RATIO, locate._SHORT_RATIO, locate._SENDER_RATIO)


# ---------------------------------------------------------------- 语料加载
def load_positive_samples(per_group_cap: int, total_cap: int,
                          min_len: int = 4, seed: int = 42):
    """从 chatlog 取正样本：有 crop_path、content_type='text'、normalize 后 ≥ min_len。"""
    rng = random.Random(seed)
    conn = sqlite3.connect(f"file:{CHATLOG_DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT m.crop_path, m.content, m.sender, s.name AS session_name,"
        "       m.content_norm, m.id"
        " FROM messages m JOIN sessions s ON s.session_id=m.session_id"
        " WHERE m.crop_path != '' AND m.content_type='text'"
        " ORDER BY m.id"
    ).fetchall()
    conn.close()

    # 按群分组
    by_group = defaultdict(list)
    for r in rows:
        content = r["content"] or ""
        n = normalize(content)
        if len(n) < min_len:
            continue
        crop_rel = r["crop_path"]
        # crop_path 形如 "crops/<群>/<file>.jpg"
        abs_path = WORKSPACE / crop_rel
        if not abs_path.exists():
            continue
        by_group[r["session_name"]].append({
            "id": r["id"],
            "group": r["session_name"],
            "crop_path": str(abs_path),
            "content": content,
            "sender": r["sender"] or "",
            "norm_len": len(n),
        })

    # 每群采样
    samples = []
    for g, items in by_group.items():
        rng.shuffle(items)
        samples.extend(items[:per_group_cap])
    rng.shuffle(samples)
    samples = samples[:total_cap]
    return samples, by_group


def load_all_text_messages(min_len: int = 4):
    """所有 text 消息（用于负样本抽样池）。"""
    conn = sqlite3.connect(f"file:{CHATLOG_DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT m.content, s.name AS session_name, m.id"
        " FROM messages m JOIN sessions s ON s.session_id=m.session_id"
        " WHERE m.content_type='text'"
    ).fetchall()
    conn.close()
    pool = []
    for r in rows:
        n = normalize(r["content"] or "")
        if len(n) >= min_len:
            pool.append({
                "id": r["id"],
                "group": r["session_name"],
                "content": r["content"],
                "norm_len": len(n),
            })
    return pool


# ---------------------------------------------------------------- OCR 缓存
_ocr_cache_dir = OUT_DIR / "ocr_cache"
_ocr_cache_dir.mkdir(parents=True, exist_ok=True)


def ocr_with_cache(img_path: str, runner):
    """对图片跑 OCR，结果缓存到 /tmp/weakmatch_eval/ocr_cache/<md5>.json。"""
    import hashlib
    h = hashlib.md5(img_path.encode()).hexdigest()
    cache_file = _ocr_cache_dir / f"{h}.json"
    if cache_file.exists():
        with open(cache_file, "r", encoding="utf-8") as f:
            return json.load(f)
    items = runner(img_path)
    with open(cache_file, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False)
    return items


def default_ocr_runner(img_path: str):
    """默认 OCR：run_ocr（接受路径）。"""
    from interaction.ports.android.perception.ocr_engine import run_ocr
    return run_ocr(img_path)


def join_ocr_text(items) -> str:
    """OCR items -> 拼接文本（按 y 再按 x 排序，空格连接）。"""
    if not items:
        return ""
    def key(it):
        if "cy" in it and "cx" in it:
            return (it["cy"], it["cx"])
        b = it.get("box") or (0, 0, 0, 0)
        return (b[1], b[0])
    sorted_items = sorted(items, key=key)
    return " ".join((it.get("text") or "").strip() for it in sorted_items
                    if (it.get("text") or "").strip())


# ---------------------------------------------------------------- 评估逻辑
def eval_positive(samples, ocr_runner, long_ratio, short_ratio,
                  verbose=False):
    """正样本：weak_match(ocr_text, content) 应 True。返回分桶命中率。"""
    set_thresholds(long_ratio, short_ratio)
    buckets = defaultdict(lambda: {"hit": 0, "miss": 0, "samples": []})
    t0 = time.time()
    for idx, s in enumerate(samples):
        items = ocr_with_cache(s["crop_path"], ocr_runner)
        ocr_text = join_ocr_text(items)
        # 注意：weak_match(ocr_text, needle)，needle 是 DB 原文 content
        hit = locate.weak_match(ocr_text, s["content"])
        b = bucket(s["norm_len"])
        if hit:
            buckets[b]["hit"] += 1
        else:
            buckets[b]["miss"] += 1
            if len(buckets[b]["samples"]) < 5:
                buckets[b]["samples"].append({
                    "id": s["id"], "group": s["group"],
                    "content": s["content"][:80],
                    "ocr_text": ocr_text[:120],
                    "norm_len": s["norm_len"],
                })
        if verbose and (idx + 1) % 50 == 0:
            print(f"  [pos] {idx+1}/{len(samples)} "
                  f"({time.time()-t0:.1f}s)", flush=True)
    return buckets


def eval_negative(pos_samples, neg_pool, ocr_texts, long_ratio, short_ratio,
                  n_neg_per_sample: int = 1, seed: int = 42,
                  verbose=False):
    """负样本：正样本的 OCR 文本 vs 随机其他消息 content，应 False。"""
    set_thresholds(long_ratio, short_ratio)
    rng = random.Random(seed)
    # 按 (group, norm_len) 建索引，方便抽"长度相近但不同群"的负样本
    pool_by_bucket = defaultdict(list)
    for p in neg_pool:
        pool_by_bucket[bucket(p["norm_len"])].append(p)

    buckets = defaultdict(lambda: {"fp": 0, "tn": 0, "samples": []})
    total = 0
    for idx, (s, ocr_text) in enumerate(zip(pos_samples, ocr_texts)):
        b = bucket(s["norm_len"])
        candidates = pool_by_bucket.get(b, [])
        # 过滤同群 + 同 id
        cands = [c for c in candidates
                 if c["group"] != s["group"] and c["id"] != s["id"]]
        if not cands:
            continue
        negs = rng.sample(cands, min(n_neg_per_sample, len(cands)))
        for neg in negs:
            # weak_match(ocr_text, neg_content) 应为 False
            hit = locate.weak_match(ocr_text, neg["content"])
            if hit:
                buckets[b]["fp"] += 1
                if len(buckets[b]["samples"]) < 5:
                    buckets[b]["samples"].append({
                        "pos_id": s["id"], "group": s["group"],
                        "pos_content": s["content"][:60],
                        "neg_content": neg["content"][:60],
                        "ocr_text": ocr_text[:120],
                    })
            else:
                buckets[b]["tn"] += 1
            total += 1
        if verbose and (idx + 1) % 50 == 0:
            print(f"  [neg] {idx+1}/{len(pos_samples)}", flush=True)
    return buckets, total


# ---------------------------------------------------------------- 阈值扫描
def threshold_sweep(pos_samples, ocr_texts, neg_pool,
                    long_grid, short_grid):
    """扫描阈值组合，返回 {(L,S): {"pos_hit":..,"pos_total":..,
                                     "neg_fp":..,"neg_total":..}}"""
    results = {}
    for L in long_grid:
        for S in short_grid:
            set_thresholds(L, S)
            pos_hit = 0
            pos_total_by_bucket = defaultdict(lambda: [0, 0])
            for s, ocr_text in zip(pos_samples, ocr_texts):
                hit = locate.weak_match(ocr_text, s["content"])
                b = bucket(s["norm_len"])
                pos_total_by_bucket[b][1] += 1
                if hit:
                    pos_hit += 1
                    pos_total_by_bucket[b][0] += 1
            # 负样本
            rng = random.Random(42)
            neg_fp = 0
            neg_total = 0
            pool_by_bucket = defaultdict(list)
            for p in neg_pool:
                pool_by_bucket[bucket(p["norm_len"])].append(p)
            for s, ocr_text in zip(pos_samples, ocr_texts):
                b = bucket(s["norm_len"])
                cands = [c for c in pool_by_bucket.get(b, [])
                         if c["group"] != s["group"] and c["id"] != s["id"]]
                if not cands:
                    continue
                neg = rng.choice(cands)
                if locate.weak_match(ocr_text, neg["content"]):
                    neg_fp += 1
                neg_total += 1
            results[(L, S)] = {
                "pos_hit": pos_hit, "pos_total": len(pos_samples),
                "pos_by_bucket": {k: tuple(v) for k, v in
                                  pos_total_by_bucket.items()},
                "neg_fp": neg_fp, "neg_total": neg_total,
            }
            print(f"  sweep L={L:.2f} S={S:.2f}: "
                  f"pos={pos_hit}/{len(pos_samples)} "
                  f"neg_fp={neg_fp}/{neg_total}", flush=True)
    return results


# ---------------------------------------------------------------- 全屏场景
def eval_fullscreen_match_bubbles(screenshot_dir, n_samples=15, seed=42,
                                  verbose=False):
    """对 collect_debug 截图跑 match_bubbles。

    流程：
    1) OCR 全屏 -> items
    2) 用 _cluster_bubbles 聚类
    3) 从气泡里挑一个"较长文本"（≥8 字）作为 target.exact_content 的"真实值"
    4) 构造 LocateTarget（最少字段）调 match_bubbles，看能否找回该气泡
    5) 同时测：把 target 换成随机其他气泡文本（负样本），应返回 None 或不同气泡
    """
    from interaction.dbchain.locate import (LocateTarget, match_bubbles,
                                            _cluster_bubbles)
    pngs = sorted(Path(screenshot_dir).rglob("*.png"))
    rng = random.Random(seed)
    rng.shuffle(pngs)
    pngs = pngs[:n_samples]

    results = []
    for p in pngs:
        items = ocr_with_cache(str(p), default_ocr_runner)
        if not items:
            results.append({"file": str(p), "skip": "no_ocr_items"})
            continue
        bubbles = _cluster_bubbles(items)
        # 挑一个较长气泡作为 target
        long_bubbles = [b for b in bubbles
                        if len(normalize(b["text"])) >= 8]
        if not long_bubbles:
            results.append({"file": str(p), "skip": "no_long_bubble",
                            "n_bubbles": len(bubbles)})
            continue
        # 取中间一个（避免首尾被状态栏/输入栏污染）
        tgt_bubble = long_bubbles[len(long_bubbles) // 2]
        target = LocateTarget(
            wx_msg_id=0, msg_svr_id=0, kind="text",
            exact_content=tgt_bubble["text"],
            sender_display="", create_time=0, thumb_md5="",
            msgs_from_bottom=0, est_screens=0.0,
        )
        found = match_bubbles(items, target)
        # 命中 = 找回的 bubble 与目标 bubble 中心距 < 50px
        hit = False
        if found is not None:
            dx = found["cx"] - tgt_bubble["cx"]
            dy = found["cy"] - tgt_bubble["cy"]
            hit = (dx * dx + dy * dy) ** 0.5 < 50.0
        # 负样本：随机挑一个不同气泡的文本作为 target
        other_bubbles = [b for b in long_bubbles
                         if abs(b["cy"] - tgt_bubble["cy"]) > 100]
        neg_hit = None
        if other_bubbles:
            neg_bubble = rng.choice(other_bubbles)
            neg_target = LocateTarget(
                wx_msg_id=0, msg_svr_id=0, kind="text",
                exact_content=neg_bubble["text"],
                sender_display="", create_time=0, thumb_md5="",
                msgs_from_bottom=0, est_screens=0.0,
            )
            neg_found = match_bubbles(items, neg_target)
            # 负样本应命中 neg_bubble 自身（同屏有该气泡），
            # 但若命中 tgt_bubble 则是误锚
            neg_hit = neg_found is not None
        results.append({
            "file": str(p),
            "n_items": len(items),
            "n_bubbles": len(bubbles),
            "tgt_text": tgt_bubble["text"][:60],
            "tgt_cy": round(tgt_bubble["cy"], 1),
            "found": found is not None,
            "hit": hit,
            "found_cy": round(found["cy"], 1) if found else None,
            "neg_hit": neg_hit,
        })
        if verbose:
            print(f"  [full] {p.name}: bubbles={len(bubbles)} "
                  f"hit={hit} neg_hit={neg_hit}", flush=True)
    return results


# ---------------------------------------------------------------- 主流程
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-group", type=int, default=120)
    ap.add_argument("--total", type=int, default=500)
    ap.add_argument("--neg-per-sample", type=int, default=1)
    ap.add_argument("--fullscreen-samples", type=int, default=15)
    ap.add_argument("--smoke", action="store_true",
                    help="小规模冒烟（每群 5 条）")
    ap.add_argument("--skip-fullscreen", action="store_true")
    ap.add_argument("--skip-sweep", action="store_true")
    ap.add_argument("--long-grid", default="0.65,0.70,0.75,0.80,0.85")
    ap.add_argument("--short-grid", default="0.80,0.85,0.90,0.95")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    if args.smoke:
        args.per_group = 5
        args.total = 50
        args.fullscreen_samples = 3

    OUT_DIR.mkdir(parents=True, exist_ok=True)

    print("=" * 60)
    print("[1/5] 加载语料")
    pos_samples, by_group = load_positive_samples(
        args.per_group, args.total, seed=args.seed)
    print(f"  正样本: {len(pos_samples)} 条")
    for g, items in by_group.items():
        n_in = sum(1 for s in pos_samples if s["group"] == g)
        print(f"    {g}: 池 {len(items)}，采样 {n_in}")

    neg_pool = load_all_text_messages()
    print(f"  负样本池: {len(neg_pool)} 条 text 消息")

    print("=" * 60)
    print("[2/5] 跑 OCR（缓存到 /tmp/weakmatch_eval/ocr_cache/）")
    t0 = time.time()
    ocr_texts = []
    for idx, s in enumerate(pos_samples):
        items = ocr_with_cache(s["crop_path"], default_ocr_runner)
        ocr_texts.append(join_ocr_text(items))
        if args.verbose and (idx + 1) % 50 == 0:
            print(f"  OCR {idx+1}/{len(pos_samples)} "
                  f"({time.time()-t0:.1f}s)", flush=True)
    print(f"  OCR 完成，耗时 {time.time()-t0:.1f}s")

    # 保存 OCR 文本样本（供后续分析）
    with open(OUT_DIR / "ocr_texts.json", "w", encoding="utf-8") as f:
        json.dump([{"id": s["id"], "group": s["group"],
                    "content": s["content"],
                    "ocr_text": ocr_texts[i],
                    "norm_len": s["norm_len"]}
                   for i, s in enumerate(pos_samples)],
                  f, ensure_ascii=False, indent=2)

    print("=" * 60)
    print("[3/5] 现阈值评估（长 0.75 / 短 0.85 / sender 0.80）")
    set_thresholds(0.75, 0.85, 0.80)
    pos_buckets = eval_positive(pos_samples, default_ocr_runner,
                                0.75, 0.85, verbose=args.verbose)
    print("  正样本命中率（按长度桶）:")
    total_hit, total_n = 0, 0
    for b in ("4-11", "12-40", ">40"):
        d = pos_buckets.get(b, {"hit": 0, "miss": 0})
        n = d["hit"] + d["miss"]
        total_hit += d["hit"]; total_n += n
        if n:
            print(f"    {b}: {d['hit']}/{n} = {d['hit']/n*100:.1f}%")
    if total_n:
        print(f"    总计: {total_hit}/{total_n} = {total_hit/total_n*100:.1f}%")

    neg_buckets, neg_total = eval_negative(
        pos_samples, neg_pool, ocr_texts, 0.75, 0.85,
        n_neg_per_sample=args.neg_per_sample, seed=args.seed,
        verbose=args.verbose)
    print("  负样本误锚率（按长度桶）:")
    total_fp, total_neg = 0, 0
    for b in ("4-11", "12-40", ">40"):
        d = neg_buckets.get(b, {"fp": 0, "tn": 0})
        n = d["fp"] + d["tn"]
        total_fp += d["fp"]; total_neg += n
        if n:
            print(f"    {b}: FP {d['fp']}/{n} = {d['fp']/n*100:.1f}%")
    if total_neg:
        print(f"    总计: FP {total_fp}/{total_neg} = "
              f"{total_fp/total_neg*100:.1f}%")

    # 保存 miss/fp 样本
    with open(OUT_DIR / "current_threshold_misses.json", "w",
              encoding="utf-8") as f:
        json.dump({"pos_miss": {k: v["samples"]
                                for k, v in pos_buckets.items()},
                   "neg_fp": {k: v["samples"]
                              for k, v in neg_buckets.items()}},
                  f, ensure_ascii=False, indent=2)

    if not args.skip_sweep:
        print("=" * 60)
        print("[4/5] 阈值扫描")
        long_grid = [float(x) for x in args.long_grid.split(",")]
        short_grid = [float(x) for x in args.short_grid.split(",")]
        sweep = threshold_sweep(pos_samples, ocr_texts, neg_pool,
                                long_grid, short_grid)
        # 打印表格
        print("\n  阈值扫描表（命中率 / 误锚率）:")
        header = "  L\\S  |" + "".join(f"  S={s:.2f}      " for s in short_grid)
        print(header)
        print("  " + "-" * (len(header) - 2))
        for L in long_grid:
            row = f"  {L:.2f} |"
            for S in short_grid:
                r = sweep[(L, S)]
                ph = r["pos_hit"] / max(1, r["pos_total"]) * 100
                nf = r["neg_fp"] / max(1, r["neg_total"]) * 100
                row += f" {ph:5.1f}% / {nf:4.1f}% "
            print(row)
        # 保存详细
        with open(OUT_DIR / "threshold_sweep.json", "w", encoding="utf-8") as f:
            json.dump({f"L={L},S={S}": v for (L, S), v in sweep.items()},
                      f, ensure_ascii=False, indent=2)

    if not args.skip_fullscreen:
        print("=" * 60)
        print("[5/5] 全屏 match_bubbles 场景")
        fs_results = eval_fullscreen_match_bubbles(
            COLLECT_DEBUG, n_samples=args.fullscreen_samples,
            seed=args.seed, verbose=True)
        n_hit = sum(1 for r in fs_results if r.get("hit"))
        n_valid = sum(1 for r in fs_results if "hit" in r)
        n_neg_hit = sum(1 for r in fs_results if r.get("neg_hit"))
        n_neg_valid = sum(1 for r in fs_results if r.get("neg_hit") is not None)
        print(f"  全屏找回率: {n_hit}/{n_valid}")
        if n_neg_valid:
            print(f"  全屏负样本命中（应命中同屏其他气泡）: "
                  f"{n_neg_hit}/{n_neg_valid}")
        with open(OUT_DIR / "fullscreen_results.json", "w",
                  encoding="utf-8") as f:
            json.dump(fs_results, f, ensure_ascii=False, indent=2)

    print("=" * 60)
    print(f"完成。中间产物在 {OUT_DIR}/")


if __name__ == "__main__":
    main()
