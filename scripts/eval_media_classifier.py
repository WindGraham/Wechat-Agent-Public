# -*- coding: utf-8 -*-
"""eval_media_classifier.py — 多媒体分类器在留档语料上的离线评估。

遍历 chatlog.db 中 crop_path 非空且文件存在的 messages 行：
  - 读图，以 DB content 作 ocr_text 跑 classify_segment；
  - 对 DB 标记为 text 的行额外跑 classify_text_suspect 统计翻牌数。

产出：
  workspace/eval/eval_report.txt   混淆矩阵（严格/宽松）+ 汇总数字
  workspace/eval/disagreements.jsonl  每条宽松口径分歧一行
"""
import json
import os
import sqlite3
import sys
from collections import Counter

import cv2

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.interaction.ports.android.perception.media_classifier import (
    classify_segment, classify_text_suspect)

DB = "workspace/chatlogs/chatlog.db"
OUT_DIR = "workspace/eval"
MEDIA_DB_TYPES = {"image", "sticker", "multimedia"}

# 矩阵列（预测侧）固定顺序
PRED_CLASSES = ["text", "quote", "media", "link", "chat_record", "file",
                "other"]


def map_pred(label, detail):
    """分类器输出 → 矩阵列。"""
    if label == "card":
        sub = (detail or {}).get("sub", "")
        if sub in ("link", "chat_record", "file"):
            return sub
        return "other"
    if label == "media":
        return "media"
    if label == "quote":
        return "quote"
    if label == "text":
        return "text"
    return "other"  # system / unknown / red_packet


def loose_ok(db_type, pred_class):
    if pred_class == db_type:
        return True
    if pred_class == "media" and db_type in MEDIA_DB_TYPES:
        return True
    return False


def strict_ok(db_type, pred_class):
    return pred_class == db_type


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    db = sqlite3.connect(DB)
    db.row_factory = sqlite3.Row
    sess_names = dict(db.execute("SELECT session_id, name FROM sessions"))
    rows = db.execute(
        "SELECT id, session_id, content_type, content, crop_path "
        "FROM messages WHERE crop_path IS NOT NULL AND crop_path != ''"
    ).fetchall()

    db_types = sorted({r["content_type"] for r in rows})
    strict_mat = {t: Counter() for t in db_types}
    loose_mat = {t: Counter() for t in db_types}
    type_total = Counter()
    strict_hit = Counter()
    loose_hit = Counter()
    skipped_imread = 0
    pred_label_counter = Counter()
    suspect_flips = []          # DB text 行被 classify_text_suspect 翻成其他
    suspect_total = 0
    disagreements = []

    for i, r in enumerate(rows):
        if i % 200 == 0:
            print(f"[{i}/{len(rows)}]", flush=True)
        path = os.path.join("workspace", r["crop_path"])
        img = cv2.imread(path)
        if img is None:
            skipped_imread += 1
            continue
        db_type = r["content_type"]
        ocr = r["content"] or ""
        label, detail = classify_segment(img, ocr)
        pc = map_pred(label, detail)
        pred_label_counter[label] += 1
        type_total[db_type] += 1
        strict_mat[db_type][pc] += 1
        # 宽松口径：media 列拆成对上/没对上两个视角仍放同一格，
        # 另记 hit
        loose_mat[db_type][pc] += 1
        if strict_ok(db_type, pc):
            strict_hit[db_type] += 1
        ok = loose_ok(db_type, pc)
        if ok:
            loose_hit[db_type] += 1
        else:
            disagreements.append({
                "msg_id": r["id"],
                "session": sess_names.get(r["session_id"], "?"),
                "db_type": db_type,
                "pred_label": label,
                "pred_class": pc,
                "reason": (detail or {}).get("reason", ""),
                "sub": (detail or {}).get("sub", ""),
                "crop_path": r["crop_path"],
                "content": (r["content"] or "")[:80],
            })

        if db_type == "text":
            suspect_total += 1
            slabel, sdetail = classify_text_suspect(img, ocr)
            if slabel != "text":
                suspect_flips.append({
                    "msg_id": r["id"],
                    "session": sess_names.get(r["session_id"], "?"),
                    "flip_to": slabel,
                    "reason": (sdetail or {}).get("reason", ""),
                    "sub": (sdetail or {}).get("sub", ""),
                    "crop_path": r["crop_path"],
                    "content": (r["content"] or "")[:80],
                })

    total = sum(type_total.values())
    strict_total = sum(strict_hit.values())
    loose_total = sum(loose_hit.values())

    # 关键风险指标
    # 1) DB=text 被 classify_segment 翻成非 text（假阳）
    text_flipped = {pc: strict_mat["text"][pc]
                    for pc in PRED_CLASSES if pc != "text" and strict_mat["text"][pc]}
    # 2) DB∈{image,sticker,multimedia} 被判 text（漏检）
    media_missed = {t: strict_mat[t]["text"] for t in MEDIA_DB_TYPES
                    if strict_mat[t]["text"]}
    # 3) unknown / system 率
    n_unknown_system = pred_label_counter.get("unknown", 0) + \
        pred_label_counter.get("system", 0)

    lines = []
    w = lines.append
    w("=" * 70)
    w("media_classifier 留档语料离线评估报告")
    w("=" * 70)
    w(f"DB: {DB}")
    w(f"总样本: {total}（crop_path 非空共 {len(rows)} 行，imread 失败跳过 "
      f"{skipped_imread}）")
    w("")
    w("DB 类型分布: " + ", ".join(f"{t}={type_total[t]}" for t in db_types))
    w("预测 label 分布: " +
      ", ".join(f"{k}={v}" for k, v in pred_label_counter.most_common()))
    w("")
    w(f"严格一致率（预测类==DB 类，media 不算对 image/sticker/multimedia）: "
      f"{strict_total}/{total} = {strict_total / total:.2%}")
    w(f"宽松一致率（media 预测对上 image/sticker/multimedia 任一即算对）: "
      f"{loose_total}/{total} = {loose_total / total:.2%}")
    w("")
    w("分类一致率（宽松口径）:")
    for t in db_types:
        n = type_total[t]
        w(f"  {t:<12} {loose_hit[t]:>5}/{n:<5} = {loose_hit[t] / n:.2%}")
    w("")

    header = "db\\pred".ljust(13) + "".join(p.ljust(13) for p in PRED_CLASSES)
    w("严格混淆矩阵（行=DB 类型，列=预测类）:")
    w(header)
    for t in db_types:
        w(t.ljust(13) + "".join(str(strict_mat[t][p]).ljust(13)
                                for p in PRED_CLASSES))
    w("")
    w("宽松混淆矩阵（口径同上，正确性按宽松规则判定）:")
    w(header)
    for t in db_types:
        w(t.ljust(13) + "".join(str(loose_mat[t][p]).ljust(13)
                                for p in PRED_CLASSES))
    w("")

    w("-" * 70)
    w("关键风险指标")
    w("-" * 70)
    n_tf = sum(text_flipped.values())
    w(f"[假阳·最危险] DB=text 被 classify_segment 翻成非 text: "
      f"{n_tf}/{type_total.get('text', 0)} = "
      f"{n_tf / max(type_total.get('text', 1), 1):.2%}  明细: {text_flipped}")
    n_mm = sum(media_missed.values())
    n_media = sum(type_total[t] for t in MEDIA_DB_TYPES)
    w(f"[漏检·第二危险] DB∈image/sticker/multimedia 被判 text: "
      f"{n_mm}/{n_media} = {n_mm / max(n_media, 1):.2%}  明细: {media_missed}")
    w(f"[unknown/system 率] {n_unknown_system}/{total} = "
      f"{n_unknown_system / total:.2%} "
      f"(unknown={pred_label_counter.get('unknown', 0)}, "
      f"system={pred_label_counter.get('system', 0)})")
    w("")
    w(f"[text 复核 classify_text_suspect] 复核 {suspect_total} 条 DB=text，"
      f"翻成非 text: {len(suspect_flips)} 条 = "
      f"{len(suspect_flips) / max(suspect_total, 1):.2%}")
    flip_by = Counter((f["flip_to"], f["sub"] or "-") for f in suspect_flips)
    for (to, sub), n in flip_by.most_common():
        w(f"    → {to}/{sub}: {n}")
    w("")
    w(f"分歧总数（宽松口径）: {len(disagreements)} → disagreements.jsonl")
    w(f"text_suspect 翻牌明细: {len(suspect_flips)} 条 → suspect_flips.jsonl")

    report = "\n".join(lines) + "\n"
    with open(os.path.join(OUT_DIR, "eval_report.txt"), "w",
              encoding="utf-8") as f:
        f.write(report)
    with open(os.path.join(OUT_DIR, "disagreements.jsonl"), "w",
              encoding="utf-8") as f:
        for d in disagreements:
            f.write(json.dumps(d, ensure_ascii=False) + "\n")
    with open(os.path.join(OUT_DIR, "suspect_flips.jsonl"), "w",
              encoding="utf-8") as f:
        for d in suspect_flips:
            f.write(json.dumps(d, ensure_ascii=False) + "\n")
    print(report)


if __name__ == "__main__":
    main()
