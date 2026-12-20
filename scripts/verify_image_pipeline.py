#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""verify_image_pipeline.py — AgentDB 图片管线真实验证（**只读**，可复跑）。

依据 docs/AGENTDB_DESIGN.md 块一 §2/§4、块二流程 C 与
docs/DESIGN_DB_CHAIN.md §十二，对生产数据做 7 项验证：

  C1 落盘完整性      thumbs/ 文件数 vs thumb_path 非空行数；抽样 50 张 PIL 校验；
                     缺失文件按群/时间统计；全量可解码扫描
  C2 md5↔文件对应    抽 50 个 image 行，用 extra.thumb_md5 反查目录/文件名规则
  C3 设备侧一致性    抽 20 个 thumb_md5 → 设备 image2/<m0>/<m1>/th_<md5> 存在性
                     + 大小 + md5 与本地落盘文件比对（只读 adb）
  C4 img_idx 稳定性  3 个会话断言 img_idx 严格递增/无重复/连续；
                     1 个会话打印 seq→img_idx→[图#N] 与附件行对应关系
  C5 附件可用性      format_attachments 产出的每条路径 os.path.exists + PIL 解码，
                     统计可解码率/平均字节/原图未下载比例
  C6 裁图交叉验证    workspace/crops/示例群H 抽 10 张，用文件名反查 thumb_md5
  C7 图片消息抽样    抽 20 个 image 行打印 kind/extra 关键字段 + w/h 合理性

铁律：生产库/文件只读；不写 workspace/；不做任何真机写操作（adb 只用
test -f / stat / md5sum / find，绝不 cp/pull/rm）。

用法（在项目根目录；CPU 纪律：图片批处理一律 taskset -c 0-3）：
  taskset -c 0-3 .venv/bin/python scripts/verify_image_pipeline.py              # 7 项全跑
  taskset -c 0-3 .venv/bin/python scripts/verify_image_pipeline.py --skip-device
  taskset -c 0-3 .venv/bin/python scripts/verify_image_pipeline.py --json /tmp/imgpipe_verify/report.json
  taskset -c 0-3 .venv/bin/python scripts/verify_image_pipeline.py --seed 42 --sample 100

线程纪律（脚本内自带，不依赖调用方记得加）：
  - OMP/OPENBLAS/MKL/NUMEXPR/VECLIB = 2（import numpy/cv2 前设置）
  - cv2.setNumThreads(2)；PIL 解码本身单线程
  - os.sched_setaffinity 绑核 0-3（可用 --no-pin-cpu 关闭；越权时静默跳过）
  - 外部再套一层 taskset -c 0-3 做双保险

退出码：0=无 FAIL（WARN/SKIP 不影响）；1=存在 FAIL；2=用法/环境错误。
"""

from __future__ import annotations

import argparse
import collections
import hashlib
import json
import os
import random
import re
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass, field

# ---------------------------------------------------------------- CPU 纪律
# 用户要求（2026-09-09）：图片批处理/OCR 一律 taskset -c 0-3 + 限线程。
# BLAS 系环境变量必须在 numpy/cv2 首次 import **之前**设置才生效，
# 所以放在模块最顶部；cv2.setNumThreads 在 _visual_ncc 里再兜一层。
# PIL 解码本身单线程，无全局线程旋钮（只用 Image.MAX_IMAGE_PIXELS 防炸）。
CPU_THREADS_DEFAULT = 2
CPU_AFFINITY_DEFAULT = "0-3"
_BLAS_ENV = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
             "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS")
for _k in _BLAS_ENV:
    os.environ.setdefault(_k, str(CPU_THREADS_DEFAULT))
os.environ.setdefault("WECHAT_AGENT_CV_THREADS", str(CPU_THREADS_DEFAULT))

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DB = os.path.join(PROJECT_ROOT, "workspace", "agentdb", "agent.db")
DEFAULT_WORKSPACE = os.path.join(PROJECT_ROOT, "workspace")
DEFAULT_ADB = os.path.join(PROJECT_ROOT, "tools", "platform-tools", "adb")
DEFAULT_SERIAL = "YOUR_DEVICE_SERIAL"
DEFAULT_ACCT_DIR = "YOUR_ACCOUNT_MD5_DIR"
DEVICE_ROOT = "/data/data/com.tencent.mm/MicroMsg"
DEFAULT_OUT_DIR = "/tmp/imgpipe_verify"

# 落盘命名规则（agentdb.py harvest_thumbs / fetch.py）
THUMB_NAME_RE = re.compile(r"^(\d+)_th_([0-9a-f]{32})\.jpg$")
FULL_NAME_RE = re.compile(r"^(\d+)_([0-9a-f]{32})\.jpg$")
MD5_RE = re.compile(r"^[0-9a-f]{32}$")
# 附件行两种形态都认（prompt_fmt 2026-09-09 起：无路径行不带 "= "）：
#   图#7 = <path> (原图|原图未下载) [宽x高] [发送者 时间]
#   图#3 (缩略图已失效，原图未下载) [宽x高] [发送者 时间]
ATT_LINE_RE = re.compile(
    r"^图#(\d+)(?: = (.*?))? "
    r"\((原图|原图未下载|缩略图已失效，原图未下载)\)"
    r"(?: (\d+x\d+))?(?: (.*))?$")
STATUS_EXPIRED = "缩略图已失效，原图未下载"
TEXT_FIG_RE = re.compile(r"\[图#(\d+)\]")
HEX16_RE = re.compile(r"^[0-9a-f]{16}$")


# ============================================================== 结果容器
@dataclass
class Check:
    key: str
    title: str
    status: str = "PASS"          # PASS / FAIL / WARN / SKIP
    metrics: dict = field(default_factory=dict)
    notes: list = field(default_factory=list)
    defects: list = field(default_factory=list)
    samples: list = field(default_factory=list)

    def fail(self, msg: str) -> None:
        self.status = "FAIL"
        self.defects.append(msg)

    def warn(self, msg: str) -> None:
        if self.status == "PASS":
            self.status = "WARN"
        self.defects.append(msg)

    def note(self, msg: str) -> None:
        self.notes.append(msg)


# ============================================================== 通用工具
def open_db_ro(db_path: str) -> sqlite3.Connection:
    """只读打开 AgentDB（URI mode=ro + query_only 双保险）。"""
    if not os.path.exists(db_path):
        raise FileNotFoundError(f"AgentDB 不存在: {db_path}")
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=1")
    return conn


def call_format_attachments(rows, max_rows: "int | None" = None) -> "tuple[str, bool]":
    """调 format_attachments，兼容新旧签名。

    返回 (附件段文本, 是否支持 max_rows 窗口参数)。
    新签名（2026-09-09 起）必须与 format_history 传同一个 max_rows，
    否则附件段会多出历史里没打印的图。
    """
    from src.interaction.dbchain.prompt_fmt import format_attachments
    if max_rows is None:
        return format_attachments(rows), False
    try:
        return format_attachments(rows, max_rows=max_rows), True
    except TypeError:
        return format_attachments(rows), False


def _parse_affinity(spec: str) -> set:
    """'0-3,8' → {0,1,2,3,8}。"""
    cpus = set()
    for part in str(spec).split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            cpus.update(range(int(a), int(b) + 1))
        else:
            cpus.add(int(part))
    if not cpus:
        raise ValueError(f"空 affinity: {spec!r}")
    return cpus


def apply_cpu_limit(threads: "int | None" = None, pin: bool = True,
                    affinity: str = CPU_AFFINITY_DEFAULT) -> dict:
    """限 BLAS/OpenCV 线程 + 绑核（默认 0-3）。

    优先级：参数 > WECHAT_AGENT_CV_THREADS > CPU_THREADS_DEFAULT(2)。
    复用 src/shared/cpu_limit.apply（单一事实），并额外做 CPU 亲和性绑定；
    affinity 超出允许集合（cpuset）时静默跳过，不影响验证结果。
    """
    n = int(threads or os.environ.get("WECHAT_AGENT_CV_THREADS")
            or CPU_THREADS_DEFAULT)
    info = {"threads": n, "env": {}, "affinity": None, "pinned": False,
            "cv2_threads": None}
    for k in _BLAS_ENV:
        os.environ[k] = str(n)
        info["env"][k] = str(n)
    try:
        sys.path.insert(0, PROJECT_ROOT)
        from src.shared.cpu_limit import apply as _shared_apply
        _shared_apply(n)
    except Exception:  # noqa: BLE001 — 共享模块缺失不阻塞验证
        pass
    cv2_mod = sys.modules.get("cv2")
    if cv2_mod is not None:
        try:
            cv2_mod.setNumThreads(n)
            info["cv2_threads"] = int(cv2_mod.getNumThreads())
        except Exception:  # noqa: BLE001
            pass
    if pin:
        try:
            os.sched_setaffinity(0, _parse_affinity(affinity))
            info["affinity"] = sorted(os.sched_getaffinity(0))
            info["pinned"] = True
        except (AttributeError, OSError, ValueError):
            info["affinity"] = sorted(os.sched_getaffinity(0)) \
                if hasattr(os, "sched_getaffinity") else None
    return info


def db_path_from_conn(conn: sqlite3.Connection) -> str:
    """从连接取库文件路径（PRAGMA database_list）——避免调用方传错库。"""
    try:
        for row in conn.execute("PRAGMA database_list"):
            if row[1] == "main" and row[2]:
                return row[2]
    except sqlite3.Error:
        pass
    return ""


def resolve_workspace_path(workspace: str, rel_or_abs: str) -> "str | None":
    """thumb_path/full_path → 绝对路径。

    DB 里存的是**相对 workspace** 的路径（agentdb/thumbs/...），
    DESIGN §4 附件段写的是 workspace/agentdb/... —— 这里两种都认。
    """
    p = (rel_or_abs or "").strip()
    if not p:
        return None
    if os.path.isabs(p):
        return p
    return os.path.join(workspace, p)


def md5_of_file(path: str) -> str:
    h = hashlib.md5()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def pil_probe(path: str) -> dict:
    """PIL 打开 + 校验：返回 {ok, format, w, h, bytes, error}。"""
    out = {"ok": False, "format": "", "w": 0, "h": 0, "bytes": 0, "error": ""}
    try:
        out["bytes"] = os.path.getsize(path)
    except OSError as e:
        out["error"] = f"stat 失败: {e}"
        return out
    try:
        from PIL import Image
    except ImportError as e:  # pragma: no cover
        out["error"] = f"PIL 不可用: {e}"
        return out
    try:
        with Image.open(path) as im:
            out["format"] = im.format or ""
            out["w"], out["h"] = im.size
            im.verify()
        out["ok"] = bool(out["format"]) and out["w"] > 0 and out["h"] > 0
    except Exception as e:  # noqa: BLE001
        out["error"] = f"{type(e).__name__}: {e}"
    return out


def image_rows(conn: sqlite3.Connection, where: str = "", params: tuple = ()) -> list[dict]:
    """messages 里 kind='image' 的行 → dict（含解析后的 extra）。"""
    sql = ("SELECT id, talker, seq, ts, sender_wxid, sender_group_nick,"
           " sender_nickname, sender_remark, is_mine, kind, text, extra_json,"
           " img_idx, thumb_path, full_path, fetch_status"
           " FROM messages WHERE kind='image'")
    if where:
        sql += f" AND {where}"
    sql += " ORDER BY talker, seq"
    rows = []
    for r in conn.execute(sql, params):
        d = dict(r)
        try:
            d["extra"] = json.loads(d.pop("extra_json") or "{}")
        except json.JSONDecodeError:
            d["extra"] = {}
            d["extra_bad_json"] = True
        rows.append(d)
    return rows


def scan_thumb_files(thumbs_root: str, workspace: str = DEFAULT_WORKSPACE) -> dict:
    """thumbs/ 全量文件 → {相对 workspace 的路径: 绝对路径}。"""
    found = {}
    if not os.path.isdir(thumbs_root):
        return found
    for dirpath, _dirs, files in os.walk(thumbs_root):
        for f in files:
            ap = os.path.join(dirpath, f)
            found[os.path.relpath(ap, workspace)] = ap
    return found


# ============================================================== 设备侧（只读）
class AdbDevice:
    """只读 adb 封装：绝不 cp/pull/rm，只用 test/stat/md5sum。"""

    def __init__(self, adb: str = DEFAULT_ADB, serial: str = DEFAULT_SERIAL,
                 acct_dir: str = DEFAULT_ACCT_DIR, timeout: int = 60):
        self.adb = adb
        self.serial = serial
        self.acct_dir = acct_dir
        self.timeout = timeout

    def available(self) -> bool:
        if not os.path.exists(self.adb):
            return False
        try:
            r = subprocess.run([self.adb, "-s", self.serial, "get-state"],
                               capture_output=True, text=True, timeout=15)
            return r.returncode == 0 and "device" in r.stdout
        except Exception:  # noqa: BLE001
            return False

    def device_thumb_path(self, thumb_md5: str) -> str:
        m = (thumb_md5 or "").strip().lower()
        return (f"{DEVICE_ROOT}/{self.acct_dir}/image2/"
                f"{m[0:2]}/{m[2:4]}/th_{m}")

    def probe(self, md5s: list[str]) -> dict:
        """批量查设备文件：{md5: {"size": int, "md5": str} | None}。只读。"""
        out = {m: None for m in md5s}
        if not md5s:
            return out
        parts = []
        for m in md5s:
            p = self.device_thumb_path(m)
            parts.append(
                f"f='{p}'; if [ -f \"$f\" ]; then echo \"{m} \"$(stat -c %s \"$f\")"
                f" \"$(md5sum \"$f\" | cut -c1-32)\"; else echo \"{m} MISS\"; fi")
        script = "; ".join(parts)
        r = subprocess.run([self.adb, "-s", self.serial, "shell", script],
                           capture_output=True, text=True, timeout=self.timeout)
        for line in r.stdout.splitlines():
            toks = line.split()
            if len(toks) == 3 and toks[1] != "MISS":
                try:
                    out[toks[0]] = {"size": int(toks[1]), "md5": toks[2].lower()}
                except ValueError:
                    out[toks[0]] = None
        return out

    def exists_many(self, md5s: list[str]) -> dict:
        """批量存在性：{md5: bool}。只读。"""
        out = {m: False for m in md5s}
        if not md5s:
            return out
        parts = [f"test -f '{self.device_thumb_path(m)}' && echo Y || echo N"
                 for m in md5s]
        r = subprocess.run([self.adb, "-s", self.serial, "shell", "; ".join(parts)],
                           capture_output=True, text=True, timeout=self.timeout)
        for m, line in zip(md5s, r.stdout.split()):
            out[m] = (line == "Y")
        return out


# ============================================================== C1 落盘完整性
def check_landed_completeness(conn, workspace: str, rng: random.Random,
                              sample: int = 50) -> Check:
    c = Check("C1", "落盘完整性（thumbs 文件 vs DB thumb_path）")
    thumbs_root = os.path.join(workspace, "agentdb", "thumbs")
    disk = scan_thumb_files(thumbs_root, workspace)

    rows = image_rows(conn)
    with_thumb = [r for r in rows if (r["thumb_path"] or "").strip()]
    referenced = {r["thumb_path"]: r for r in with_thumb}

    c.metrics["image_rows"] = len(rows)
    c.metrics["thumb_path_nonempty_rows"] = len(with_thumb)
    c.metrics["disk_thumb_files"] = len(disk)
    c.metrics["count_match"] = (len(with_thumb) == len(disk))

    # 悬挂引用（DB 有路径但磁盘没有）
    dangling = [p for p in referenced if not os.path.exists(
        resolve_workspace_path(workspace, p))]
    c.metrics["dangling_refs"] = len(dangling)
    if dangling:
        c.fail(f"{len(dangling)} 条 thumb_path 指向不存在的文件，例: {dangling[:3]}")

    # 孤儿文件（磁盘有但 DB 没引用）
    orphans = sorted(set(disk) - set(referenced))
    c.metrics["orphan_files"] = len(orphans)
    if orphans:
        c.warn(f"{len(orphans)} 个孤儿缩略图文件（磁盘有、DB 无引用），例: {orphans[:3]}")

    # 抽样 50：PIL 打开 + 格式 + 尺寸
    picked = rng.sample(with_thumb, min(sample, len(with_thumb))) if with_thumb else []
    ok = bad = 0
    for r in picked:
        p = resolve_workspace_path(workspace, r["thumb_path"])
        pr = pil_probe(p)
        rec = {"talker": r["talker"], "img_idx": r["img_idx"],
               "path": r["thumb_path"], "format": pr["format"],
               "size": f"{pr['w']}x{pr['h']}", "bytes": pr["bytes"],
               "ok": pr["ok"], "error": pr["error"]}
        c.samples.append(rec)
        if pr["ok"]:
            ok += 1
        else:
            bad += 1
    c.metrics["sample_n"] = len(picked)
    c.metrics["sample_decodable"] = ok
    c.metrics["sample_undecodable"] = bad
    if bad:
        c.fail(f"抽样 {len(picked)} 张里 {bad} 张 PIL 打不开/格式异常")

    # 全量可解码扫描（2277 张 ≈ 1s，比抽样更硬）
    total = dec = 0
    bad_files = []
    fmts = collections.Counter()
    longest = []
    for rel, ap in disk.items():
        total += 1
        pr = pil_probe(ap)
        if pr["ok"]:
            dec += 1
            fmts[pr["format"]] += 1
            longest.append(max(pr["w"], pr["h"]))
        else:
            bad_files.append({"path": rel, "bytes": pr["bytes"], "error": pr["error"]})
    c.metrics["full_scan_total"] = total
    c.metrics["full_scan_decodable"] = dec
    c.metrics["full_scan_rate"] = round(dec / total, 6) if total else 0.0
    c.metrics["formats"] = dict(fmts)
    if longest:
        longest.sort()
        c.metrics["thumb_longest_side"] = {
            "min": longest[0], "p50": longest[len(longest) // 2],
            "max": longest[-1],
            "lt_100px": sum(1 for x in longest if x < 100),
            "ge_210px": sum(1 for x in longest if x >= 210)}
        c.note("缩略图长边中位数 %dpx、最小 %dpx、最大 %dpx（微信 th_ 上限通常 210px）"
               % (longest[len(longest) // 2], longest[0], longest[-1]))
    if bad_files:
        c.fail(f"全量扫描 {len(bad_files)}/{total} 张缩略图不可解码"
               f"（被 DB 引用为 thumb_ok），例: {bad_files[:3]}")

    # 缺失文件按群/时间统计（源侧被微信清理）
    missing = [r for r in rows if not (r["thumb_path"] or "").strip()]
    by_talker = collections.Counter(r["talker"] for r in missing)
    by_month = collections.Counter(
        time.strftime("%Y-%m", time.localtime((r["ts"] or 0) / 1000))
        if r["ts"] else "unknown" for r in missing)
    ratio = collections.Counter()
    for r in rows:
        ratio[r["talker"]] += 1
    c.metrics["missing_thumb_rows"] = len(missing)
    c.metrics["missing_ratio"] = round(len(missing) / len(rows), 4) if rows else 0.0
    c.metrics["missing_by_talker"] = dict(by_talker.most_common())
    c.metrics["missing_by_month"] = dict(sorted(by_month.items()))
    c.metrics["missing_ratio_by_talker"] = {
        t: round(by_talker.get(t, 0) / n, 4) for t, n in ratio.most_common()}
    if missing:
        c.note(f"{len(missing)} 个 image 行无 thumb_path（源侧缺失）："
               f"按群 {dict(by_talker.most_common(5))}，按月 {dict(sorted(by_month.items()))}")
    return c


# ============================================================== C2 md5↔文件对应
def check_md5_filename_mapping(conn, workspace: str, rng: random.Random,
                               sample: int = 50) -> Check:
    c = Check("C2", "md5↔文件对应（thumb_md5 → 目录/文件名规则）")
    rows = [r for r in image_rows(conn) if (r["thumb_path"] or "").strip()]
    picked = rng.sample(rows, min(sample, len(rows))) if rows else []
    ok = 0
    mismatches = []
    content_md5_equal = 0
    for r in picked:
        tp = r["thumb_path"]
        md5 = (r["extra"].get("thumb_md5") or "").strip().lower()
        parts = tp.split("/")
        m = THUMB_NAME_RE.match(parts[-1]) if parts else None
        rec = {"talker": r["talker"], "img_idx": r["img_idx"], "thumb_md5": md5,
               "thumb_path": tp}
        errs = []
        # 目录规则：agentdb/thumbs/<talker>/<img_idx>_th_<md5>.jpg
        if len(parts) != 4 or parts[0] != "agentdb" or parts[1] != "thumbs":
            errs.append("目录前缀非 agentdb/thumbs/")
        elif parts[2] != r["talker"]:
            errs.append(f"目录 talker={parts[2]} != 行 talker={r['talker']}")
        if not m:
            errs.append("文件名不符合 <img_idx>_th_<md5>.jpg")
        else:
            if int(m.group(1)) != int(r["img_idx"]):
                errs.append(f"文件名 img_idx={m.group(1)} != 行 img_idx={r['img_idx']}")
            if m.group(2) != md5:
                errs.append(f"文件名 md5={m.group(2)} != extra.thumb_md5={md5}")
        ap = resolve_workspace_path(workspace, tp)
        if not os.path.exists(ap):
            errs.append("文件不存在")
        else:
            # 内容 md5 是否等于 thumb_md5（预期：不等，thumb_md5 是微信 key）
            if md5_of_file(ap) == md5:
                content_md5_equal += 1
        rec["ok"] = not errs
        rec["errors"] = errs
        c.samples.append(rec)
        if errs:
            mismatches.append(rec)
        else:
            ok += 1
    c.metrics["sample_n"] = len(picked)
    c.metrics["rule_match"] = ok
    c.metrics["rule_mismatch"] = len(mismatches)
    c.metrics["content_md5_equals_thumb_md5"] = content_md5_equal
    if mismatches:
        c.fail(f"{len(mismatches)}/{len(picked)} 行的路径/文件名与规则不符，"
               f"例: {mismatches[:2]}")
    c.note("文件内容 md5 与 extra.thumb_md5 相等的行数 = "
           f"{content_md5_equal}/{len(picked)}（thumb_md5 是微信缩略图 key，"
           "非内容 hash，不相等是预期行为）")

    # 全量规则校验（不只抽样）
    full_bad = 0
    for r in rows:
        md5 = (r["extra"].get("thumb_md5") or "").strip().lower()
        parts = r["thumb_path"].split("/")
        m = THUMB_NAME_RE.match(parts[-1]) if parts else None
        if (len(parts) != 4 or parts[0] != "agentdb" or parts[1] != "thumbs"
                or parts[2] != r["talker"] or not m
                or int(m.group(1)) != int(r["img_idx"]) or m.group(2) != md5):
            full_bad += 1
    c.metrics["full_rule_violations"] = full_bad
    if full_bad:
        c.fail(f"全量规则校验：{full_bad}/{len(rows)} 条 thumb_path 不合规则")

    # full_path 命名规则（<img_idx>_<thumb_md5>.jpg）
    frows = [r for r in image_rows(conn) if (r["full_path"] or "").strip()]
    fbad = []
    for r in frows:
        parts = r["full_path"].split("/")
        m = FULL_NAME_RE.match(parts[-1]) if parts else None
        md5 = (r["extra"].get("thumb_md5") or "").strip().lower()
        if (len(parts) != 4 or parts[0] != "agentdb" or parts[1] != "full"
                or parts[2] != r["talker"] or not m
                or int(m.group(1)) != int(r["img_idx"]) or m.group(2) != md5):
            fbad.append(r["full_path"])
    c.metrics["full_path_rows"] = len(frows)
    c.metrics["full_path_rule_violations"] = len(fbad)
    if fbad:
        c.fail(f"{len(fbad)} 条 full_path 命名不合规则，例: {fbad[:2]}")
    return c


# ============================================================== C3 设备侧一致性
def check_device_consistency(conn, workspace: str, device, rng: random.Random,
                             sample: int = 20) -> Check:
    c = Check("C3", "设备侧一致性（image2/<m0>/<m1>/th_<md5> 只读比对）")
    rows = [r for r in image_rows(conn) if (r["thumb_path"] or "").strip()]
    picked = rng.sample(rows, min(sample, len(rows))) if rows else []
    md5s = [(r["extra"].get("thumb_md5") or "").strip().lower() for r in picked]

    if device is None or not device.available():
        c.status = "SKIP"
        c.note("设备不可用（adb 缺失或未连接）→ 跳过 C3")
        return c

    probe = device.probe(md5s)
    exist = size_ok = md5_ok = 0
    for r, m in zip(picked, md5s):
        dev = probe.get(m)
        ap = resolve_workspace_path(workspace, r["thumb_path"])
        local_size = os.path.getsize(ap) if os.path.exists(ap) else -1
        local_md5 = md5_of_file(ap) if os.path.exists(ap) else ""
        rec = {"talker": r["talker"], "img_idx": r["img_idx"], "thumb_md5": m,
               "device_path": device.device_thumb_path(m),
               "device_size": (dev or {}).get("size"),
               "local_size": local_size,
               "device_md5": (dev or {}).get("md5", ""),
               "local_md5": local_md5}
        if dev is not None:
            exist += 1
            rec["size_match"] = (dev["size"] == local_size)
            rec["md5_match"] = (dev["md5"] == local_md5)
            size_ok += int(rec["size_match"])
            md5_ok += int(rec["md5_match"])
        c.samples.append(rec)
    c.metrics["sample_n"] = len(picked)
    c.metrics["device_exists"] = exist
    c.metrics["size_match"] = size_ok
    c.metrics["md5_match"] = md5_ok
    if exist != len(picked):
        c.fail(f"设备缺文件：{len(picked) - exist}/{len(picked)} 个 thumb_md5 在设备上找不到")
    if md5_ok != len(picked):
        c.fail(f"设备文件与本地落盘 md5 不一致：{len(picked) - md5_ok}/{len(picked)}")

    # 163 个缺失行的 thumb_md5 在设备上也应缺失（验证"源侧被清理"）
    missing = [r for r in image_rows(conn) if not (r["thumb_path"] or "").strip()]
    mmd5 = [(r["extra"].get("thumb_md5") or "").strip().lower() for r in missing]
    if mmd5:
        ex = device.exists_many(mmd5)
        hit = sum(1 for v in ex.values() if v)
        c.metrics["missing_rows_checked_on_device"] = len(mmd5)
        c.metrics["missing_rows_still_on_device"] = hit
        c.note(f"无 thumb_path 的 {len(mmd5)} 行中，设备侧仍有 {hit} 个 th_ 文件"
               f"（0 = 源侧确实被微信清理，非采集漏拉）")
    return c


# ============================================================== C4 img_idx 稳定性
def check_img_idx_stability(conn, sessions: int = 3) -> Check:
    c = Check("C4", "img_idx 稳定性（会话内严格递增/无重复/连续）")
    rows = image_rows(conn)
    by_talker = collections.defaultdict(list)
    for r in rows:
        by_talker[r["talker"]].append(r)
    # 按图片数取前 N 个会话（确定性）
    top = sorted(by_talker.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:sessions]
    bad = []
    for talker, rs in top:
        idxs = [r["img_idx"] for r in rs]
        rec = {"talker": talker, "n": len(idxs), "first": idxs[0], "last": idxs[-1],
               "dups": [x for x, n in collections.Counter(idxs).items() if n > 1],
               "strictly_increasing": idxs == sorted(idxs),
               "contiguous_1_to_n": idxs == list(range(1, len(idxs) + 1))}
        srow = conn.execute("SELECT img_cursor, msg_cursor FROM sessions WHERE talker=?",
                            (talker,)).fetchone()
        rec["sessions_img_cursor"] = srow["img_cursor"] if srow else None
        rec["cursor_matches_max"] = (srow is not None and srow["img_cursor"] == idxs[-1])
        c.samples.append(rec)
        if rec["dups"] or not rec["strictly_increasing"] or not rec["contiguous_1_to_n"]:
            bad.append(rec)
    c.metrics["sessions_checked"] = len(top)
    c.metrics["sessions_with_issues"] = len(bad)
    if bad:
        c.fail(f"{len(bad)} 个会话 img_idx 异常，例: {bad[:2]}")

    # 全库统计
    all_bad = 0
    for talker, rs in by_talker.items():
        idxs = [r["img_idx"] for r in rs]
        if len(set(idxs)) != len(idxs) or idxs != sorted(idxs):
            all_bad += 1
    c.metrics["all_sessions_with_issues"] = all_bad
    if all_bad:
        c.fail(f"全库 {all_bad} 个会话 img_idx 重复/乱序")
    return c


def check_prompt_correspondence(conn, talker: str, max_rows: int = 50,
                                db_path: "str | None" = None) -> Check:
    """seq→img_idx→[图#N] 与 [附件] 行的一一对应（用真实 prompt_fmt）。

    两个断言：
    A) format_history(max_rows=N) + format_attachments(max_rows=N) 必须严格一一对应
    B) 只传 rows 不传窗口（漏传/旧调用）时，附件段会多出历史窗口外的图 ——
       记录为调用方风险（有窗口参数时不再算 FAIL，但仍要报告数字）
    """
    c = Check("C4b", f"prompt 文本↔附件行对应（{talker}）")
    sys.path.insert(0, PROJECT_ROOT)
    from src.interaction.dbchain.reader import AgentDBReader
    from src.interaction.dbchain.prompt_fmt import format_history

    db_path = db_path or db_path_from_conn(conn)
    reader = AgentDBReader(lambda: db_path)
    name = reader.get_display_name(talker)
    rows = reader.get_context(talker, n=200)
    if not rows:
        c.status = "SKIP"
        c.note("会话无行")
        return c

    hist = format_history(rows, name, talker, max_rows=max_rows)
    att, has_window = call_format_attachments(rows, max_rows)
    att_nowin, _ = call_format_attachments(rows, None)

    def _figs(text):
        return sorted({int(m.group(1)) for m in
                       (ATT_LINE_RE.match(l) for l in text.splitlines()[1:] if l)
                       if m})

    text_figs = sorted({int(x) for x in TEXT_FIG_RE.findall(hist)})
    att_figs = _figs(att)
    nowin_figs = _figs(att_nowin)
    c.metrics["talker"] = talker
    c.metrics["window_rows"] = len(rows)
    c.metrics["text_window"] = max_rows
    c.metrics["attachments_accepts_max_rows"] = has_window
    c.metrics["text_fig_count"] = len(text_figs)
    c.metrics["attachment_count"] = len(att_figs)
    c.metrics["text_figs"] = text_figs
    c.metrics["attachment_figs"] = att_figs
    c.metrics["text_only"] = sorted(set(text_figs) - set(att_figs))
    c.metrics["attachment_only"] = sorted(set(att_figs) - set(text_figs))
    c.metrics["one_to_one"] = (text_figs == att_figs)
    c.metrics["no_window_attachment_only"] = sorted(set(nowin_figs) - set(text_figs))
    if not has_window:
        c.note("format_attachments 不接受 max_rows → 附件段按全量行生成，"
               "与 max_rows 历史窗口必然错位（调用方需自行裁剪 rows）")
    elif c.metrics["no_window_attachment_only"]:
        c.note(f"若调用方漏传 max_rows，附件段会多出 {len(c.metrics['no_window_attachment_only'])} "
               f"条窗口外的图 {c.metrics['no_window_attachment_only'][:10]}"
               f"—— 两段必须传同一个值")

    # seq→img_idx→[图#N] 映射（最后 12 条图片行）
    mapping = []
    for r in rows:
        if r.get("kind") == "image" and r.get("img_idx"):
            mapping.append({"seq": r["seq"], "img_idx": r["img_idx"],
                            "text_ref": f"[图#{r['img_idx']}]",
                            "in_text_window": r["img_idx"] in text_figs,
                            "attachment_line": any(
                                l.startswith(f"图#{r['img_idx']} ")
                                or l.startswith(f"图#{r['img_idx']} = ")
                                for l in att.splitlines())})
    c.metrics["mapping_rows"] = len(mapping)
    c.samples = mapping[-12:]

    if c.metrics["text_only"]:
        c.fail(f"文本里的 [图#N] 没有对应附件行: {c.metrics['text_only']}")
    if c.metrics["attachment_only"]:
        c.fail(f"附件段多出文本窗口外的图: {c.metrics['attachment_only'][:10]}"
               f"（共 {len(c.metrics['attachment_only'])} 条）")
    return c


# ============================================================== C5 附件可用性
def check_attachment_availability(conn, workspace: str, n: int = 200,
                                  max_rows: int = 50,
                                  db_path: "str | None" = None) -> Check:
    """两部分：
    A) prompt 级：每个含图会话走真实 format_attachments（与 format_history 同窗口），
       逐条附件路径 os.path.exists + PIL 解码
    B) 全库级：DB 里**每一条** image 行的附件路径（full_path or thumb_path）
       存在性 + 解码 + 原图/缩略图比例 + 文件 magic
    """
    c = Check("C5", "多模态附件可用性（format_attachments 产出路径）")
    sys.path.insert(0, PROJECT_ROOT)
    from src.interaction.dbchain.reader import AgentDBReader

    db_path = db_path or db_path_from_conn(conn)
    reader = AgentDBReader(lambda: db_path)
    talkers = [r["talker"] for r in conn.execute(
        "SELECT talker, COUNT(*) n FROM messages WHERE kind='image'"
        " GROUP BY talker ORDER BY n DESC")]

    # ---- A) prompt 级（真实 formatter 输出）
    a_total = a_expired = a_full = a_thumb = a_exists = a_decode = 0
    a_bytes = 0
    a_bad = []
    for talker in talkers:
        rows = reader.get_context(talker, n=n)
        att, _ = call_format_attachments(rows, max_rows)
        for line in att.splitlines()[1:]:
            m = ATT_LINE_RE.match(line)
            if not m:
                continue
            a_total += 1
            path = (m.group(2) or "").strip()
            status = m.group(3)
            if status == "原图":
                a_full += 1
            elif status == "原图未下载":
                a_thumb += 1
            if status == STATUS_EXPIRED or not path:
                a_expired += 1
                if len(a_bad) < 8:
                    a_bad.append({"talker": talker, "line": line,
                                  "reason": "无附件路径（缩略图已失效/原图未下载）"})
                continue
            ap = resolve_workspace_path(workspace, path)
            if os.path.exists(ap):
                a_exists += 1
            pr = pil_probe(ap)
            if pr["ok"]:
                a_decode += 1
                a_bytes += pr["bytes"]
            elif len(a_bad) < 8:
                a_bad.append({"talker": talker, "line": line,
                              "reason": pr["error"] or "不可解码", "bytes": pr["bytes"]})
    a_paths = a_total - a_expired
    c.metrics["prompt_sessions"] = len(talkers)
    c.metrics["prompt_attachment_lines"] = a_total
    c.metrics["prompt_expired_lines"] = a_expired
    c.metrics["prompt_status_full"] = a_full
    c.metrics["prompt_status_thumb_only"] = a_thumb
    c.metrics["prompt_exists"] = a_exists
    c.metrics["prompt_decodable"] = a_decode
    c.metrics["prompt_decodable_rate"] = round(a_decode / a_paths, 4) if a_paths else 0.0
    c.metrics["prompt_avg_bytes"] = int(a_bytes / a_decode) if a_decode else 0

    # ---- B) 全库级（每条 image 行都按 format_attachments 的取路径逻辑探一次）
    rows = image_rows(conn)
    b_total = b_expired = b_full = b_thumb = b_exists = b_decode = 0
    b_bytes = 0
    magics = collections.Counter()
    fmts = collections.Counter()
    b_bad = []
    for r in rows:
        full_p = (r["full_path"] or "").strip()
        thumb_p = (r["thumb_path"] or "").strip()
        path = full_p or thumb_p
        status = "原图" if full_p else ("原图未下载" if thumb_p else STATUS_EXPIRED)
        b_total += 1
        if full_p:
            b_full += 1
        else:
            b_thumb += 1
        if not path:
            b_expired += 1
            if len(b_bad) < 10:
                b_bad.append({"talker": r["talker"], "img_idx": r["img_idx"],
                              "line": f"图#{r['img_idx']} ({status})",
                              "reason": "无附件路径（缩略图与原图都缺）"})
            continue
        ap = resolve_workspace_path(workspace, path)
        if os.path.exists(ap):
            b_exists += 1
        try:
            with open(ap, "rb") as fh:
                magic = fh.read(4)
            magics[magic.hex()] += 1
        except OSError:
            magic = b""
        pr = pil_probe(ap)
        if pr["ok"]:
            b_decode += 1
            b_bytes += pr["bytes"]
            fmts[pr["format"]] += 1
        elif len(b_bad) < 10:
            b_bad.append({"talker": r["talker"], "img_idx": r["img_idx"],
                          "path": path, "status": status, "bytes": pr["bytes"],
                          "magic": magic.decode("latin-1"),
                          "reason": pr["error"] or "不可解码"})
    b_paths = b_total - b_expired
    c.metrics["db_image_rows"] = b_total
    c.metrics["db_expired_rows"] = b_expired
    c.metrics["db_full_rows"] = b_full
    c.metrics["db_thumb_only_rows"] = b_thumb - b_expired
    c.metrics["db_path_exists"] = b_exists
    c.metrics["db_decodable"] = b_decode
    c.metrics["db_decodable_rate"] = round(b_decode / b_paths, 4) if b_paths else 0.0
    c.metrics["db_avg_bytes"] = int(b_bytes / b_decode) if b_decode else 0
    c.metrics["db_file_magic_top"] = {k: v for k, v in magics.most_common(4)}
    c.metrics["db_decodable_formats"] = dict(fmts)
    c.samples = b_bad[:10]

    # 原图（full_path）单独统计：格式/可解码
    full_rows = [r for r in rows if (r["full_path"] or "").strip()]
    full_dec = 0
    magic_c = collections.Counter()
    for r in full_rows:
        ap = resolve_workspace_path(workspace, r["full_path"])
        if pil_probe(ap)["ok"]:
            full_dec += 1
        try:
            with open(ap, "rb") as fh:
                mg = fh.read(4)
            magic_c[mg.decode("latin-1", "replace")] += 1
        except OSError:
            pass
    c.metrics["full_rows"] = len(full_rows)
    c.metrics["full_rows_without_thumb"] = sum(
        1 for r in full_rows if not (r["thumb_path"] or "").strip())
    c.metrics["full_decodable"] = full_dec
    c.metrics["full_magic"] = dict(magic_c)
    if full_rows and full_dec < len(full_rows):
        c.fail(f"{len(full_rows) - full_dec}/{len(full_rows)} 条『原图』路径不可解码"
               f"（文件 magic={dict(magic_c)}，非 JPEG/PNG → 视觉模型读不了）")

    if b_expired:
        c.fail(f"{b_expired}/{b_total} 条图片行的附件无路径"
               f"（缩略图与原图都缺，源侧已被微信清理）→ 该图喂不进模型")
    if b_decode != b_paths:
        c.fail(f"有路径的 {b_paths} 条里 {b_paths - b_decode} 条不可解码，"
               f"例: {b_bad[:3]}")
    if a_expired or a_decode != a_paths:
        c.fail(f"prompt 级：{a_total} 条附件行中 {a_expired} 条无路径、"
               f"{a_paths - a_decode} 条不可解码")
    c.note(f"原图未下载比例（无 full_path）= {b_thumb}/{b_total} "
           f"= {round(b_thumb / b_total, 4) if b_total else 0.0}")
    c.note("DB 里 thumb_path/full_path 是相对 workspace 的路径"
           "（agentdb/thumbs/...），DESIGN §4 写的是 workspace/agentdb/...；"
           "喂模型前必须拼 workspace 根或转绝对路径")
    return c


# ============================================================== C6 裁图交叉验证
def check_crop_cross_validation(conn, workspace: str, rng: random.Random,
                                group: str = "示例群H", sample: int = 10) -> Check:
    c = Check("C6", f"真实裁图交叉验证（crops/{group}）")
    crop_dir = os.path.join(workspace, "crops", group)
    if not os.path.isdir(crop_dir):
        c.status = "SKIP"
        c.note(f"目录不存在: {crop_dir}")
        return c
    files = sorted(f for f in os.listdir(crop_dir) if f.lower().endswith(".jpg"))
    picked = rng.sample(files, min(sample, len(files))) if files else []
    c.metrics["crop_files_total"] = len(files)
    c.metrics["sample_n"] = len(picked)

    # 全量命名形态
    stems = [f.rsplit(".", 1)[0] for f in files]
    c.metrics["name_len_dist"] = dict(collections.Counter(len(s) for s in stems))
    c.metrics["name_16hex_ratio"] = round(
        sum(1 for s in stems if HEX16_RE.match(s)) / len(stems), 4) if stems else 0.0

    # 反查 AgentDB：thumb_md5 全匹配 / 16 前缀匹配 / 原图 md5 匹配
    all_rows = image_rows(conn)
    thumb_set = {(r["extra"].get("thumb_md5") or "").lower() for r in all_rows}
    orig_set = {(r["extra"].get("md5") or "").lower() for r in all_rows}
    hit_full = hit_prefix = hit_orig = hit_selfmd5 = 0
    for f in picked:
        stem = f.rsplit(".", 1)[0]
        if stem in thumb_set:
            hit_full += 1
        if any(t.startswith(stem) for t in thumb_set if t):
            hit_prefix += 1
        if stem in orig_set:
            hit_orig += 1
        if md5_of_file(os.path.join(crop_dir, f)).startswith(stem):
            hit_selfmd5 += 1
    c.metrics["sample_thumb_md5_full_match"] = hit_full
    c.metrics["sample_thumb_md5_prefix_match"] = hit_prefix
    c.metrics["sample_orig_md5_match"] = hit_orig
    c.metrics["sample_content_md5_match"] = hit_selfmd5

    # 实际命名规则：sha1("<sender>|<content_type>|normalize(content)[:30]")[:16]
    chatlog = os.path.join(workspace, "chatlogs", "chatlog.db")
    rule_ok = rule_tot = 0
    if os.path.exists(chatlog):
        try:
            sys.path.insert(0, PROJECT_ROOT)
            from src.interaction.msglog.message_log import normalize
            cl = sqlite3.connect(f"file:{chatlog}?mode=ro", uri=True)
            cl.row_factory = sqlite3.Row
            rows = cl.execute(
                "SELECT sender, content_type, content, crop_path FROM messages"
                " WHERE crop_path LIKE ? LIMIT 400",
                (f"crops/{group}/%",)).fetchall()
            for r in rows:
                key = f"{r['sender']}|{r['content_type']}|{normalize(r['content'] or '')[:30]}"
                h = hashlib.sha1(key.encode()).hexdigest()[:16]
                rule_tot += 1
                rule_ok += int(os.path.basename(r["crop_path"]).rsplit(".", 1)[0] == h)
            cl.close()
        except Exception as e:  # noqa: BLE001
            c.note(f"chatlog 命名规则复核失败: {e}")
    c.metrics["chatlog_rows_checked"] = rule_tot
    c.metrics["chatlog_naming_rule_match"] = rule_ok
    c.metrics["chatlog_naming_rule_rate"] = round(rule_ok / rule_tot, 4) if rule_tot else None

    # 桥接：chatlog crop_path → (sender, ts) → AgentDB image 行 → 视觉比对
    bridges = []
    if os.path.exists(chatlog):
        try:
            cl = sqlite3.connect(f"file:{chatlog}?mode=ro", uri=True)
            cl.row_factory = sqlite3.Row
            for f in picked:
                rel = f"crops/{group}/{f}"
                r = cl.execute(
                    "SELECT session_id, sender, content_type, ts_hint FROM messages"
                    " WHERE crop_path=?", (rel,)).fetchone()
                if r is None:
                    bridges.append({"crop": f, "bridge": "chatlog 无该 crop_path 行"})
                    continue
                info = {"crop": f, "chatlog_sender": r["sender"],
                        "chatlog_content_type": r["content_type"],
                        "chatlog_ts_hint": r["ts_hint"]}
                if r["content_type"] != "image" or not r["ts_hint"]:
                    info["bridge"] = ("非图片消息或 ts 缺失 → 无法映射到 AgentDB image 行")
                    bridges.append(info)
                    continue
                ts_ms = r["ts_hint"] * 1000
                cands = [x for x in all_rows
                         if x["talker"] == "10000000001@chatroom"
                         and x["ts"] and abs(x["ts"] - ts_ms) <= 120000]
                info["agentdb_candidates"] = [
                    {"img_idx": x["img_idx"], "ts": x["ts"],
                     "thumb_md5": x["extra"].get("thumb_md5")} for x in cands]
                if len(cands) == 1:
                    info["bridge"] = "唯一命中（sender+±120s）"
                    info["ncc"] = _visual_ncc(
                        os.path.join(crop_dir, f),
                        resolve_workspace_path(workspace, cands[0]["thumb_path"])
                        if cands[0]["thumb_path"] else "")
                elif not cands:
                    info["bridge"] = "时间窗内无 AgentDB image 行"
                else:
                    info["bridge"] = f"多候选({len(cands)}) → 不可靠"
                bridges.append(info)
            cl.close()
        except Exception as e:  # noqa: BLE001
            c.note(f"桥接查询失败: {e}")
    # 额外：把该群**所有** content_type=image 的裁图都做一次桥接（证据链，
    # 不受随机抽样限制）——这类裁图才是"图↔缩略图"可比的样本
    image_evi = []
    if os.path.exists(chatlog):
        try:
            cl = sqlite3.connect(f"file:{chatlog}?mode=ro", uri=True)
            cl.row_factory = sqlite3.Row
            for r in cl.execute(
                    "SELECT sender, ts_hint, crop_path FROM messages"
                    " WHERE crop_path LIKE ? AND content_type='image'"
                    " ORDER BY crop_path LIMIT 8", (f"crops/{group}/%",)):
                f = os.path.basename(r["crop_path"])
                ev = {"crop": f, "sender": r["sender"], "ts_hint": r["ts_hint"]}
                if r["ts_hint"]:
                    ts_ms = r["ts_hint"] * 1000
                    cands = [x for x in all_rows
                             if x["talker"] == "10000000001@chatroom" and x["ts"]
                             and abs(x["ts"] - ts_ms) <= 120000]
                    ev["agentdb_candidates"] = [
                        {"img_idx": x["img_idx"], "ts": x["ts"],
                         "thumb_md5": x["extra"].get("thumb_md5")} for x in cands]
                    if len(cands) == 1:
                        ev["bridge"] = "唯一命中"
                        ev["ncc"] = _visual_ncc(
                            os.path.join(crop_dir, f),
                            resolve_workspace_path(workspace, cands[0]["thumb_path"])
                            if cands[0]["thumb_path"] else "")
                    else:
                        ev["bridge"] = f"候选 {len(cands)} 个"
                else:
                    ev["bridge"] = "ts 缺失"
                image_evi.append(ev)
            cl.close()
        except Exception as e:  # noqa: BLE001
            c.note(f"image 裁图证据链查询失败: {e}")
    c.metrics["image_type_crops_in_group"] = len(image_evi)
    c.metrics["image_type_crops_unique_bridge"] = sum(
        1 for e in image_evi if e.get("bridge") == "唯一命中")
    c.metrics["image_type_crops_ncc"] = [e.get("ncc") for e in image_evi
                                         if e.get("ncc") is not None]

    c.samples = bridges + image_evi
    c.metrics["bridge_attempted"] = len(bridges)
    c.metrics["bridge_unique"] = sum(1 for b in bridges if b.get("bridge") == "唯一命中（sender+±120s）")
    c.metrics["bridge_image_type_crops"] = sum(
        1 for b in bridges if b.get("chatlog_content_type") == "image")

    if hit_full or hit_prefix or hit_orig:
        c.fail("裁图文件名竟然能匹配 thumb_md5（与预期不符，需复核）")
    else:
        c.status = "WARN"
        c.fail(f"文件名反查 {len(picked)}/{len(picked)} 全部对不上 thumb_md5"
               f"（裁图名是 16 位十六进制 = sha1(旧链路 key)[:16]，与微信 md5 无关）")
    c.note("裁图来自旧链路实时采集（realtime_scan.save_crop），是气泡区域截图；"
           "唯一可用桥接是 chatlog.db 的 crop_path → (sender, ts) → AgentDB image 行")
    return c


def _visual_ncc(crop_path: str, thumb_path: str) -> "float | None":
    """裁图（气泡截图）与缩略图的多尺度归一化互相关最大值（0-1）。"""
    try:
        import cv2
        import numpy as np  # noqa: F401 — 仅为确保 cv2 可用
        cv2.setNumThreads(CPU_THREADS_DEFAULT)   # CPU 纪律：模板匹配限 2 线程
    except Exception:  # noqa: BLE001
        return None
    if not crop_path or not thumb_path or not os.path.exists(thumb_path):
        return None
    crop = cv2.imread(crop_path)
    tpl0 = cv2.imread(thumb_path)
    if crop is None or tpl0 is None:
        return None
    best = -1.0
    h = crop.shape[0]
    for frac in (0.25, 0.35, 0.45, 0.55, 0.7, 0.85, 1.0):
        th = max(8, int(h * frac))
        w = int(tpl0.shape[1] * th / tpl0.shape[0])
        if w < 8 or w > crop.shape[1] or th > h:
            continue
        tpl = cv2.resize(tpl0, (w, th))
        res = cv2.matchTemplate(crop, tpl, cv2.TM_CCOEFF_NORMED)
        best = max(best, float(res.max()))
    return round(best, 4) if best >= 0 else None


# ============================================================== C7 图片消息抽样
def check_image_extra(conn, rng: random.Random, sample: int = 20) -> Check:
    c = Check("C7", "图片消息类型抽样（kind/extra 字段 + w/h 合理性）")
    rows = image_rows(conn)
    picked = rng.sample(rows, min(sample, len(rows))) if rows else []
    for r in picked:
        e = r["extra"]
        c.samples.append({
            "talker": r["talker"], "seq": r["seq"], "img_idx": r["img_idx"],
            "kind": r["kind"], "md5": e.get("md5", ""), "aeskey": e.get("aeskey", ""),
            "size": e.get("size", 0), "w": e.get("w", 0), "h": e.get("h", 0),
            "thumb_md5": e.get("thumb_md5", ""), "fetch_status": r["fetch_status"],
            "thumb_path": r["thumb_path"],
        })

    # 全库字段完整性
    keys = collections.Counter()
    md5_bad = aes_bad = thumb_bad = 0
    size_zero = 0
    w_missing = h_missing = ratio_bad = 0
    for r in rows:
        e = r["extra"]
        for k in e:
            keys[k] += 1
        if not MD5_RE.match((e.get("md5") or "").lower()):
            md5_bad += 1
        if not MD5_RE.match((e.get("aeskey") or "").lower()):
            aes_bad += 1
        if not MD5_RE.match((e.get("thumb_md5") or "").lower()):
            thumb_bad += 1
        if int(e.get("size") or 0) <= 0:
            size_zero += 1
        w, h = int(e.get("w") or 0), int(e.get("h") or 0)
        if w <= 0:
            w_missing += 1
        if h <= 0:
            h_missing += 1
        if w > 0 and h > 0:
            ratio = w / h
            if ratio <= 0 or ratio > 20 or ratio < 0.05:
                ratio_bad += 1
    c.metrics["image_rows"] = len(rows)
    c.metrics["extra_key_coverage"] = dict(keys)
    c.metrics["md5_malformed"] = md5_bad
    c.metrics["aeskey_malformed"] = aes_bad
    c.metrics["thumb_md5_malformed"] = thumb_bad
    c.metrics["size_zero_or_negative"] = size_zero
    c.metrics["w_missing_or_zero"] = w_missing
    c.metrics["h_missing_or_zero"] = h_missing
    c.metrics["aspect_ratio_abnormal"] = ratio_bad
    if thumb_bad:
        c.fail(f"{thumb_bad} 行 thumb_md5 格式非法")
    if md5_bad:
        c.warn(f"{md5_bad} 行原图 md5 缺失/非法（流程 C 的完整性校验依赖它）")
    if w_missing or h_missing:
        c.fail(f"w/h 缺失或为 0：w {w_missing}/{len(rows)}、h {h_missing}/{len(rows)}"
               f"（DESIGN §2 承诺 image{{md5,aeskey,w,h,thumb_md5}}，"
               f"附件段 dims 因此恒为空）")
    if ratio_bad:
        c.warn(f"{ratio_bad} 行 w/h 比例异常")
    return c


# ============================================================== 报告输出
def render_table(checks: list[Check]) -> str:
    lines = []
    lines.append("=" * 92)
    lines.append(f"AgentDB 图片管线验证（{time.strftime('%Y-%m-%d %H:%M:%S')}）")
    lines.append("=" * 92)
    lines.append(f"{'项':4s} {'状态':5s} {'验证内容':38s} 关键数字")
    lines.append("-" * 92)
    for c in checks:
        key_num = ", ".join(f"{k}={v}" for k, v in list(c.metrics.items())[:4]
                            if not isinstance(v, (dict, list)))
        lines.append(f"{c.key:4s} {c.status:5s} {c.title[:38]:38s} {key_num}")
    lines.append("-" * 92)
    for c in checks:
        lines.append("")
        lines.append(f"### {c.key} {c.title} → {c.status}")
        for k, v in c.metrics.items():
            lines.append(f"    {k} = {v}")
        for n in c.notes:
            lines.append(f"    · {n}")
        for d in c.defects:
            lines.append(f"    ! {d}")
    lines.append("")
    lines.append("=" * 92)
    lines.append("缺陷汇总（按项）")
    lines.append("=" * 92)
    for c in checks:
        for d in c.defects:
            lines.append(f"[{c.status}] {c.key}: {d}")
    return "\n".join(lines)


def run_all(db: str = DEFAULT_DB, workspace: str = DEFAULT_WORKSPACE,
            adb: str = DEFAULT_ADB, serial: str = DEFAULT_SERIAL,
            acct_dir: str = DEFAULT_ACCT_DIR, seed: int = 20260909,
            sample: int = 50, device_sample: int = 20, crop_sample: int = 10,
            skip_device: bool = False, verbose: bool = False) -> dict:
    rng = random.Random(seed)
    conn = open_db_ro(db)
    device = None if skip_device else AdbDevice(adb, serial, acct_dir)
    checks: list[Check] = []
    try:
        checks.append(check_landed_completeness(conn, workspace, rng, sample))
        checks.append(check_md5_filename_mapping(conn, workspace, rng, sample))
        checks.append(check_device_consistency(conn, workspace, device, rng,
                                               device_sample))
        c4 = check_img_idx_stability(conn, sessions=3)
        checks.append(c4)
        # C4b：挑图片数最多的会话打印 seq→img_idx→[图#N]
        top = conn.execute("SELECT talker FROM messages WHERE kind='image'"
                           " GROUP BY talker ORDER BY COUNT(*) DESC LIMIT 1").fetchone()
        if top:
            checks.append(check_prompt_correspondence(
                conn, top["talker"], max_rows=50, db_path=db))
        checks.append(check_attachment_availability(conn, workspace, db_path=db))
        checks.append(check_crop_cross_validation(conn, workspace, rng,
                                                  sample=crop_sample))
        checks.append(check_image_extra(conn, rng, sample=20))
    finally:
        conn.close()

    all_defects = []
    for c in checks:
        for d in c.defects:
            all_defects.append({"check": c.key, "status": c.status, "defect": d})
    status = "PASS"
    if any(c.status == "FAIL" for c in checks):
        status = "FAIL"
    elif any(c.status == "WARN" for c in checks):
        status = "WARN"
    report = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "db": db, "workspace": workspace, "seed": seed,
        "adb": None if skip_device else adb, "serial": None if skip_device else serial,
        "overall": status,
        "defects": all_defects,
        "checks": [dict(key=c.key, title=c.title, status=c.status,
                        metrics=c.metrics, notes=c.notes, defects=c.defects,
                        samples=c.samples) for c in checks],
    }
    return {"report": report, "checks": checks}


def main(argv: "list[str] | None" = None) -> int:
    ap = argparse.ArgumentParser(description="AgentDB 图片管线真实验证（只读）")
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--workspace", default=DEFAULT_WORKSPACE)
    ap.add_argument("--adb", default=DEFAULT_ADB)
    ap.add_argument("--serial", default=DEFAULT_SERIAL)
    ap.add_argument("--acct-dir", default=DEFAULT_ACCT_DIR)
    ap.add_argument("--seed", type=int, default=20260909)
    ap.add_argument("--sample", type=int, default=50)
    ap.add_argument("--device-sample", type=int, default=20)
    ap.add_argument("--crop-sample", type=int, default=10)
    ap.add_argument("--skip-device", action="store_true")
    ap.add_argument("--json", default=os.path.join(DEFAULT_OUT_DIR, "report.json"))
    ap.add_argument("--threads", type=int, default=None,
                    help="BLAS/OpenCV 线程上限（默认 2，或 WECHAT_AGENT_CV_THREADS）")
    ap.add_argument("--no-pin-cpu", action="store_true",
                    help="不绑核（默认绑到 CPU 0-3）")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)

    cpu = apply_cpu_limit(threads=args.threads, pin=not args.no_pin_cpu)

    # 铁律：不写 workspace
    out_dir = os.path.dirname(os.path.abspath(args.json)) if args.json else DEFAULT_OUT_DIR
    ws_abs = os.path.abspath(args.workspace)
    if out_dir == ws_abs or out_dir.startswith(ws_abs + os.sep):
        print(f"[拒绝] 输出目录落在 workspace 内（只读铁律）: {out_dir}", file=sys.stderr)
        return 2
    os.makedirs(out_dir, exist_ok=True)

    out = run_all(db=args.db, workspace=args.workspace, adb=args.adb,
                  serial=args.serial, acct_dir=args.acct_dir, seed=args.seed,
                  sample=args.sample, device_sample=args.device_sample,
                  crop_sample=args.crop_sample, skip_device=args.skip_device,
                  verbose=args.verbose)
    report, checks = out["report"], out["checks"]
    report["cpu"] = cpu
    print(f"[cpu] threads={cpu['threads']} affinity={cpu['affinity']} "
          f"pinned={cpu['pinned']} cv2_threads={cpu['cv2_threads']}"
          f"（图片批处理：taskset -c 0-3 双保险）")
    print(render_table(checks))
    if args.verbose:
        print()
        print(json.dumps(report, ensure_ascii=False, indent=2)[:20000])
    with open(args.json, "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)
    print()
    print(f"overall = {report['overall']}    报告: {args.json}")
    return 1 if report["overall"] == "FAIL" else 0


if __name__ == "__main__":
    sys.exit(main())
