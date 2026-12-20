#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""e2e_dbchain_sandbox.py — 沙箱全链路 e2e：mirror → ETL → thumbs → prompt → memory → 增量。

用仓库里留档的**真实图片**（workspace/crops/<群>/*.jpg）与**生产 AgentDB 只读快照**
把 dbchain 新链路从 mirror 一路跑到 prompt，全程只写 /tmp/dbchain_e2e/，
不碰生产库、不写 workspace/、不写 /tmp/wxmirror_test/。

七步（每步打印 PASS/FAIL + 证据，任一 FAIL 非零退出）：
  S0 安全护栏：生产库指纹快照 + 契约检查（只读、禁止写路径、PIL）
  S1 建沙箱镜像：生产 agent.db 只读导出 2 会话各最近 N 条 → 微信 message 表结构
     （msgId/msgSvrId/type/isSend/createTime/talker/content/imgPath）
  S2 ETL：AgentDB 灌沙箱 agent.db + sync_identity → messages/seq/img_idx/ref_msg_id
  S3 缩略图落盘：真实裁图 → 伪设备 image2 → AgentDB.harvest_thumbs（注入 FakeAdb）
  S4 prompt 渲染：AgentDBReader.get_context + prompt_fmt.format_history/attachments
  S5 memory 对齐：历史人物 memory + 群 memory + 人格摘要 → 组装最终 prompt + token 估算
  S6 增量：mirror 追加 5 条（含 1 图/1 引用/1 陌生人）→ 增量 ETL → 幂等重放

用法：
  .venv/bin/python scripts/e2e_dbchain_sandbox.py
  .venv/bin/python scripts/e2e_dbchain_sandbox.py --sandbox /tmp/dbchain_e2e --limit 300
  .venv/bin/python scripts/e2e_dbchain_sandbox.py --keep      # 保留沙箱目录
  taskset -c 0-3 .venv/bin/python scripts/e2e_dbchain_sandbox.py   # CPU 纪律

CPU 纪律（2026-09-09 用户要求）：本脚本无 OCR/CV 批处理，只有少量 PIL JPEG
校验（单线程，~30 张）；启动时仍按仓库约定调 src.shared.cpu_limit.apply(2)
限 BLAS/CV 线程，批量图片/OCR 任务一律用 `taskset -c 0-3` 前缀启动。

测试包装：tests/test_dbchain_w3.py（pytest 直接调本模块的 SandboxE2E）。
全量回归请用：`taskset -c 0-3 .venv/bin/python -m pytest tests/ -q`。

图片 md5 口径：workspace/crops/<群>/*.jpg 的文件名是 16 位 hex（实测 2670 张
全部 16 位、workspace 下 32 位 hex 文件名 0 个），不是微信 32 位 md5。因此
32 位 md5 取生产行 extra_json 的真实微信 md5/thumb_md5，缩略图字节用真实裁图
（PIL 校验，落盘字节与源裁图一致）。
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import time
import traceback
from xml.sax.saxutils import escape, quoteattr

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

# CPU 纪律：在 numpy/cv2/PIL 首次 import 前限死 BLAS/CV 线程（默认 2，可用
# WECHAT_AGENT_CV_THREADS 覆盖）。与 tests/conftest.py、src/main.py 同一套。
try:
    from src.shared.cpu_limit import apply as _apply_cpu_limit  # noqa: E402
    _apply_cpu_limit(int(os.environ.get("WECHAT_AGENT_CV_THREADS", "2")))
except Exception:  # noqa: BLE001 — 环境异常不阻断 e2e
    pass

from src.interaction.dbchain.agentdb import (  # noqa: E402
    AgentDB, DEVICE_STAGING_THUMB)
from src.interaction.dbchain.identity import IdentityBook  # noqa: E402
from src.interaction.dbchain.mirror import WxMirror, SELECT_COLS  # noqa: E402
from src.interaction.dbchain.normalize import normalize_row  # noqa: E402
from src.interaction.dbchain.prompt_fmt import (  # noqa: E402
    format_attachments, format_history, format_sender_label)
from src.interaction.dbchain.reader import AgentDBReader  # noqa: E402

# ---------------------------------------------------------------- 路径常量
PROD_AGENTDB = os.path.join(_ROOT, "workspace", "agentdb", "agent.db")
CROPS_DIR = os.path.join(_ROOT, "workspace", "crops")
MEMORY_DIR = os.path.join(_ROOT, "workspace", "memory")
PERSONA_MD = os.path.join(_ROOT, "config", "prompts", "system", "persona.md")
DEFAULT_SANDBOX = "/tmp/dbchain_e2e"
DEFAULT_LIMIT = 300
TARGET_TALKERS = ("10000000002@chatroom", "wxid_ownerplaceholder")
ACCT_DIR = "sandbox_acct"
HEX32 = re.compile(r"^[0-9a-f]{32}$")
# 沙箱陌生人 wxid：必须符合 identity._looks_like_sender（^wxid_[0-9a-z]+$），
# 否则 split_sender_ex 按"前缀不像 wxid"拒拆，sender 变未知。
GHOST_WXID = "wxid_ghost3e2e"
# 禁止写入前缀（生产资产）：workspace/ 与 /tmp/wxmirror_test/
FORBIDDEN_WRITE_PREFIXES = (
    os.path.join(_ROOT, "workspace") + os.sep,
    "/tmp/wxmirror_test",
)

# kind → 微信 message.type（normalize 的逆映射；高 16 位标志位省略）
KIND_TO_TYPE = {
    "text": 1, "image": 3, "voice": 34, "video": 43, "emoji": 47,
    "location": 48, "voip": 50, "card": 42, "system": 10000,
    "link": 49, "quote": 49, "file": 49, "chathistory": 49,
    "miniprogram": 49, "redpacket": 49, "placeholder": 49, "unknown": 49,
}
APPMSG_SUBTYPE = {
    "link": "5", "quote": "57", "file": "6", "chathistory": "19",
    "miniprogram": "33", "redpacket": "2001", "placeholder": "62",
    "unknown": "9999",
}


# ---------------------------------------------------------------- 安全护栏
def assert_sandbox_path(path: str, sandbox_root: str) -> str:
    """所有写操作必须落在 sandbox_root 内，且不得命中生产资产前缀。"""
    ap = os.path.abspath(path)
    for pref in FORBIDDEN_WRITE_PREFIXES:
        if ap == pref.rstrip(os.sep) or ap.startswith(pref):
            raise RuntimeError(f"拒绝写入生产路径: {ap}")
    root = os.path.abspath(sandbox_root)
    if not (ap == root or ap.startswith(root + os.sep)):
        raise RuntimeError(f"写路径越出沙箱 {root}: {ap}")
    return ap


def prod_ro(path: str) -> sqlite3.Connection:
    """生产库只读连接（mode=ro + query_only）。"""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


class ProdGuard:
    """生产文件指纹快照：跑完 e2e 必须逐字节不变。"""

    def __init__(self, paths):
        self.paths = [p for p in paths if os.path.exists(p)]
        self.before = {p: self._sig(p) for p in self.paths}

    @staticmethod
    def _sig(path):
        st = os.stat(path)
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return (st.st_size, st.st_mtime_ns, h.hexdigest())

    def verify(self):
        """返回 [(path, ok, before, after)]。"""
        out = []
        for p, sig in self.before.items():
            out.append((p, self._sig(p) == sig, sig, self._sig(p)))
        return out


# ---------------------------------------------------------------- 断言收集
class Evidence:
    """一步内的断言收集器：PASS/FAIL + 关键数字证据。"""

    def __init__(self, step):
        self.step = step
        self.lines = []
        self.failures = []

    def check(self, name, ok, detail=""):
        ok = bool(ok)
        mark = "PASS" if ok else "FAIL"
        line = f"    [{mark}] {name}"
        if detail:
            line += f" — {detail}"
        self.lines.append(line)
        if not ok:
            self.failures.append(f"{name} — {detail}")
        return ok

    def eq(self, name, got, exp, detail=""):
        ok = got == exp
        d = f"got={got!r} exp={exp!r}"
        if detail:
            d += f" ({detail})"
        return self.check(name, ok, d)

    def info(self, text):
        self.lines.append(f"    [INFO] {text}")

    @property
    def passed(self):
        return not self.failures


class StepResult:
    def __init__(self, no, name):
        self.no = no
        self.name = name
        self.ev = Evidence(name)
        self.elapsed = 0.0
        self.error = ""

    @property
    def passed(self):
        return not self.error and self.ev.passed

    def dump(self):
        print(f"\n=== S{self.no} {self.name} "
              f"[{'PASS' if self.passed else 'FAIL'}] "
              f"({self.elapsed * 1000:.0f} ms)")
        for ln in self.ev.lines:
            print(ln)
        if self.error:
            print(f"    [FAIL] 异常: {self.error}")


# ---------------------------------------------------------------- 内容重建
def _tag(name, attrs=None, inner=""):
    a = "".join(f" {k}={quoteattr(str(v))}" for k, v in (attrs or {}).items())
    return f"<{name}{a}>{inner}</{name}>"


def _appmsg_inner(kind, text, ex):
    sub = APPMSG_SUBTYPE.get(kind, "9999")
    parts = [f"<title>{escape(text)}</title>", f"<type>{sub}</type>"]
    if kind == "link":
        parts.append(f"<url>{escape(ex.get('url', ''))}</url>")
        parts.append(f"<des>{escape(ex.get('des', ''))}</des>")
        parts.append("<sourcedisplayname>%s</sourcedisplayname>"
                     % escape(ex.get("source", "")))
    elif kind == "quote":
        ref = ("<refermsg>"
               f"<svrid>{escape(str(ex.get('ref_svrid', '')))}</svrid>"
               f"<displayname>{escape(ex.get('ref_name', ''))}</displayname>"
               f"<type>{escape(str(ex.get('ref_type', '1')))}</type>"
               f"<content>{escape(ex.get('ref_content', ''))}</content>"
               "</refermsg>")
        parts.append(ref)
    elif kind == "file":
        parts.append("<appattach><totallen>%s</totallen></appattach>"
                     % escape(str(ex.get("size", "0"))))
    elif kind == "redpacket":
        parts.append("<wcpayinfo></wcpayinfo>")
    return "".join(parts)


def build_mirror_content(row, img_plan):
    """AgentDB 行 → 微信 message.content（含群聊发送者前缀）。

    kind→type 逆映射；text 原样；image 造 <img md5=... length=...
    cdnthumbwidth=.../> XML + imgPath=THUMBNAIL_DIRPATH://th_<thumb_md5>。
    """
    kind = row["kind"]
    text = row["text"] or ""
    ex = json.loads(row["extra_json"] or "{}")
    is_group = row["talker"].endswith("@chatroom")
    is_mine = bool(row["is_mine"])
    sender = row["sender_wxid"] or ""

    if kind == "text":
        body = text
    elif kind == "image":
        p = img_plan[row["wx_msg_id"]]
        attrs = {
            "aeskey": ex.get("aeskey", ""),
            "encryver": "1",
            "cdnthumbaeskey": ex.get("aeskey", ""),
            "cdnthumburl": "",
            "cdnthumblength": p["size"],
            "cdnthumbheight": p["h"],
            "cdnthumbwidth": p["w"],
            "cdnmidheight": p["h"],
            "cdnmidwidth": p["w"],
            "cdnhdheight": p["h"],
            "cdnhdwidth": p["w"],
            "hdheight": p["h"],
            "hdwidth": p["w"],
            "length": p["size"],
            "md5": p["md5"],
        }
        body = _tag("msg", inner=_tag("img", attrs))
    elif kind == "emoji":
        md5 = (ex.get("md5") or "").lower()
        if not HEX32.match(md5):
            md5 = hashlib.md5(
                f"{row['talker']}|{row['wx_msg_id']}".encode()).hexdigest()
        body = _tag("msg", inner=_tag("emoji", {
            "md5": md5, "type": "1", "androidmd5": md5, "cdnurl": ""}))
    elif kind == "voice":
        ms = ex.get("voice_ms") or 1000
        body = _tag("msg", inner=_tag("voicemsg", {
            "voicelength": ms, "length": ms, "bufid": "0",
            "clientmsgid": "0"}))
    elif kind == "video":
        body = _tag("msg", inner=_tag("videomsg", {
            "length": "0", "playlength": "0", "aeskey": ex.get("aeskey", ""),
            "md5": ex.get("md5", "")}))
    elif kind == "location":
        body = ("<msg location x=\"0.0\" y=\"0.0\" scale=\"1\" "
                f"label={quoteattr(text)} poiname=\"\" />")
    elif kind == "voip":
        safe = text.replace("]]>", "] ]>")
        body = (f"<msg><voipmsg><voipcontent><![CDATA[{safe}]]>"
                "</voipcontent></voipmsg></msg>")
    elif kind == "card":
        body = ("<msg username=\"wxid_sandbox_card\" "
                f"nickname={quoteattr(text)} alias=\"\" />")
    elif kind == "system":
        body = text
    elif kind in APPMSG_SUBTYPE:
        body = _tag("msg", inner=_tag(
            "appmsg", inner=_appmsg_inner(kind, text, ex)))
    else:
        body = text

    # 群聊收到消息才带前缀；sender==talker 表示生产旧快照的"无前缀兜底"
    # （system/placeholder），重建时不加前缀（否则 XML 前多一行文本会解析失败）。
    if is_group and not is_mine and sender and sender != row["talker"]:
        return f"{sender}:\n{body}"
    return body


def expected_text_after_normalize(row):
    """重建后再 normalize，正文应当等价的期望值（按 normalize 规则）。"""
    kind = row["kind"]
    text = row["text"] or ""
    if kind in ("text", "quote", "link", "file", "chathistory",
                "miniprogram", "location", "card"):
        return text
    if kind in ("placeholder", "unknown", "voip"):
        return text[:100]
    if kind == "system":
        return re.sub(r"<[^>]+>", "", text)[:200]
    return ""


# ---------------------------------------------------------------- 伪 adb
class FakeAdb:
    """沙箱 adb 替身：设备 image2/<m0>/<m1>/th_<md5> 映射到沙箱文件树。

    只实现 harvest_thumbs 用到的 shell/pull（不触真机、不启进程）。
    """

    def __init__(self, device_root, staging_local):
        self.device_root = device_root
        self.staging_local = staging_local
        os.makedirs(staging_local, exist_ok=True)
        self.shell_calls = []
        self.pull_calls = []
        self.staged = {}

    def _map(self, dev_path):
        if "/image2/" in dev_path:
            return os.path.join(self.device_root, "image2",
                                dev_path.split("/image2/", 1)[1])
        if dev_path.startswith(DEVICE_STAGING_THUMB):
            return os.path.join(self.staging_local, os.path.basename(dev_path))
        return None

    def shell(self, cmd):
        self.shell_calls.append(cmd)
        m_rm = re.search(r"rm -rf (\S+)", cmd)
        if m_rm and m_rm.group(1).startswith(DEVICE_STAGING_THUMB):
            shutil.rmtree(self.staging_local, ignore_errors=True)
            os.makedirs(self.staging_local, exist_ok=True)
            self.staged.clear()
        m = re.search(r"cp -f '([^']+)'", cmd)
        if m:
            src = self._map(m.group(1))
            name = os.path.basename(m.group(1))
            if src and os.path.exists(src):
                dst = os.path.join(self.staging_local, name)
                shutil.copyfile(src, dst)
                self.staged[name] = dst
            else:
                self.staged.pop(name, None)
        return ""

    def pull(self, remote, local):
        self.pull_calls.append((remote, local))
        src = os.path.join(self.staging_local, os.path.basename(remote))
        if os.path.exists(src):
            os.makedirs(os.path.dirname(local), exist_ok=True)
            shutil.copyfile(src, local)

    def stage_image(self, thumb_md5, crop_path):
        """把真实裁图放进伪设备 image2/<m0>/<m1>/th_<md5>。"""
        d = os.path.join(self.device_root, "image2",
                         thumb_md5[:2], thumb_md5[2:4])
        os.makedirs(d, exist_ok=True)
        dst = os.path.join(d, f"th_{thumb_md5}")
        shutil.copyfile(crop_path, dst)
        return dst


# ---------------------------------------------------------------- roomdata
def build_roomdata(entries):
    """构造 roomdata protobuf：entries=[(wxid, 群昵称), ...]。"""
    def _varint(v):
        out = bytearray()
        while True:
            b = v & 0x7F
            v >>= 7
            if v:
                out.append(b | 0x80)
            else:
                out.append(b)
                break
        return bytes(out)

    def _field_bytes(fn, payload):
        return _varint((fn << 3) | 2) + _varint(len(payload)) + payload

    out = b""
    for wxid, nick in entries:
        sub = (_field_bytes(1, wxid.encode())
               + _field_bytes(2, (nick or "").encode()))
        out += _field_bytes(1, sub)
    return bytes(out)


# ---------------------------------------------------------------- 主体
class SandboxE2E:
    """沙箱全链路 e2e 执行器（可被 pytest 直接实例化调用）。"""

    def __init__(self, root=DEFAULT_SANDBOX, limit=DEFAULT_LIMIT, keep=False):
        self.root = os.path.abspath(root)
        self.limit = int(limit)
        self.keep = bool(keep)
        self.ws_root = os.path.join(self.root, "ws")
        self.agentdb_path = os.path.join(self.ws_root, "agentdb", "agent.db")
        self.mirror_path = os.path.join(self.root, "mirror.db")
        self.device_root = os.path.join(self.root, "device")
        self.staging_local = os.path.join(self.root, "device_staging")
        self.steps = []
        self.mirror_rows = {}
        self.prod_rows = {}
        self.img_plan = {}
        self.session_names = {}
        self.identity = None
        self.db = None
        self.reader = None
        self.fake_adb = None
        self.inc_cursors = {}
        self.inc_added = []
        self.final_prompt = ""
        self.prod_guard = None
        self.wxmirror_test_before = None
        self.started_at = time.time()

    # ------------------------------------------------------------ 工具
    def _sbox(self, *parts):
        return assert_sandbox_path(os.path.join(self.root, *parts), self.root)

    def _run_step(self, no, name, fn):
        sr = StepResult(no, name)
        t0 = time.time()
        try:
            fn(sr)
        except Exception:  # noqa: BLE001 — 单步异常 → FAIL 证据
            sr.error = traceback.format_exc(limit=6).strip().replace("\n", " | ")
        sr.elapsed = time.time() - t0
        self.steps.append(sr)
        sr.dump()
        return sr

    def _prepare(self):
        ap = os.path.abspath(self.root)
        if not ap.startswith("/tmp/"):
            raise RuntimeError(f"沙箱根必须在 /tmp 下（实际 {ap}）")
        if ap.rstrip(os.sep) == "/tmp/wxmirror_test" or \
                ap.startswith("/tmp/wxmirror_test/"):
            raise RuntimeError("沙箱根不得是 /tmp/wxmirror_test")
        for pref in FORBIDDEN_WRITE_PREFIXES:
            if ap == pref.rstrip(os.sep) or ap.startswith(pref):
                raise RuntimeError(f"沙箱根命中生产前缀: {ap}")
        if os.path.exists(ap):
            shutil.rmtree(ap)
        os.makedirs(os.path.join(self.ws_root, "agentdb"), exist_ok=True)
        os.makedirs(self.device_root, exist_ok=True)
        os.makedirs(self.staging_local, exist_ok=True)
        self.fake_adb = FakeAdb(self.device_root, self.staging_local)
        self.prod_guard = ProdGuard([PROD_AGENTDB])
        self.wxmirror_test_before = os.path.exists("/tmp/wxmirror_test")

    # ------------------------------------------------------------ S0
    def _step0(self, sr):
        ev = sr.ev
        ev.check("生产 agent.db 存在", os.path.exists(PROD_AGENTDB),
                 PROD_AGENTDB)
        conn = prod_ro(PROD_AGENTDB)
        try:
            counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                      for t in ("users", "chatrooms", "chatroom_members",
                                "sessions", "messages")}
        finally:
            conn.close()
        ev.check("生产库可只读打开", counts["messages"] > 0,
                 f"messages={counts['messages']} sessions={counts['sessions']}")
        ev.info(f"生产库表行数: {counts}")

        expected_cols = ("msgId", "msgSvrId", "type", "isSend", "createTime",
                         "talker", "content", "imgPath")
        ev.eq("mirror.SELECT_COLS 契约（与 normalize_row 入参对齐）",
              tuple(SELECT_COLS), expected_cols)

        crops = glob.glob(os.path.join(CROPS_DIR, "*", "*.jpg"))
        ev.check("真实裁图语料存在", len(crops) > 0,
                 f"{len(crops)} 张 jpg / {len(set(os.path.dirname(c) for c in crops))} 个目录")
        mem_files = glob.glob(os.path.join(MEMORY_DIR, "users", "*.json"))
        ev.check("memory/users 产物存在", len(mem_files) > 0,
                 f"{len(mem_files)} 个 json")
        try:
            import PIL  # noqa: F401
            pil_ok = True
        except Exception as e:  # noqa: BLE001
            pil_ok = False
            ev.info(f"PIL 导入失败: {e}")
        ev.check("PIL 可用（JPEG 校验）", pil_ok)
        ev.check("沙箱根在 /tmp 下且非生产路径",
                 self.root.startswith("/tmp/") and
                 not self.root.startswith(os.path.join(_ROOT, "workspace")))
        ev.info(f"沙箱根: {self.root}（limit={self.limit}）")

        # 真实链路数据质量探针（只读、不判 FAIL，留证用）
        conn = prod_ro(PROD_AGENTDB)
        try:
            n_img = conn.execute(
                "SELECT COUNT(*) FROM messages WHERE kind='image'").fetchone()[0]
            n_wh = conn.execute(
                "SELECT COUNT(*) FROM messages WHERE kind='image'"
                " AND json_extract(extra_json,'$.w') IS NOT NULL").fetchone()[0]
            n_nothumb = conn.execute(
                "SELECT COUNT(*) FROM messages WHERE kind='image'"
                " AND thumb_path=''").fetchone()[0]
        finally:
            conn.close()
        ev.info(f"生产数据质量探针: image={n_img}；extra_json 带 w/h 的 {n_wh}"
                f"（旧 normalize 产物，prompt 附件无尺寸）；"
                f"thumb_path 空的 {n_nothumb}（老图被微信清理）")

    # ------------------------------------------------------------ S1
    def _crop_dir_for(self, session_name):
        cands = [d for d in sorted(glob.glob(os.path.join(CROPS_DIR, "*")))
                 if os.path.isdir(d) and glob.glob(os.path.join(d, "*.jpg"))]
        if not cands:
            raise RuntimeError("workspace/crops 下没有可用 jpg")
        exact = os.path.join(CROPS_DIR, session_name)
        if exact in cands:
            return exact, "session_name 精确命中"
        norm = re.sub(r"[^\w\u4e00-\u9fff]", "", session_name)
        for d in cands:
            if re.sub(r"[^\w\u4e00-\u9fff]", "", os.path.basename(d)) == norm:
                return d, "session_name 归一化命中"
        best = max(cands, key=lambda d: len(glob.glob(os.path.join(d, "*.jpg"))))
        return best, "回退到最大裁图目录"

    @staticmethod
    def _jpeg_size(path):
        from PIL import Image
        with Image.open(path) as im:
            return im.size

    def _build_image_plan(self, talker, rows, session_name):
        imgs = [r for r in rows if r["kind"] == "image"]
        if not imgs:
            return {}, {}
        crop_dir, why = self._crop_dir_for(session_name)
        files = sorted(glob.glob(os.path.join(crop_dir, "*.jpg")))
        plan = {}
        sources = {}
        for i, r in enumerate(imgs):
            ex = json.loads(r["extra_json"] or "{}")
            md5 = (ex.get("md5") or "").lower()
            src = "agentdb.md5"
            if not HEX32.match(md5):
                md5 = (ex.get("thumb_md5") or "").lower()
                src = "agentdb.thumb_md5"
            crop = files[i % len(files)]
            if not HEX32.match(md5):
                with open(crop, "rb") as f:
                    md5 = hashlib.md5(f.read()).hexdigest()
                src = "crop_content_md5"
            tm = (ex.get("thumb_md5") or "").lower()
            if not HEX32.match(tm):
                tm = md5
            w, h = self._jpeg_size(crop)
            plan[r["wx_msg_id"]] = {
                "md5": md5, "thumb_md5": tm, "size": os.path.getsize(crop),
                "w": w, "h": h, "crop": crop,
                "crop_stem": os.path.basename(crop)[:-4],
                "md5_source": src,
            }
            sources[src] = sources.get(src, 0) + 1
        return plan, {"crop_dir": crop_dir, "crop_dir_reason": why,
                      "files": len(files), "md5_sources": sources}

    def _step1(self, sr):
        ev = sr.ev
        prod = prod_ro(PROD_AGENTDB)
        try:
            users = [dict(r) for r in prod.execute("SELECT * FROM users")]
            chatrooms = [dict(r) for r in prod.execute("SELECT * FROM chatrooms")]
            members = [dict(r) for r in prod.execute(
                "SELECT talker, wxid, group_nick FROM chatroom_members")]
            for talker in TARGET_TALKERS:
                srow = prod.execute("SELECT * FROM sessions WHERE talker=?",
                                    (talker,)).fetchone()
                if srow is None:
                    raise RuntimeError(f"生产库缺会话 {talker}")
                self.session_names[talker] = srow["name"]
                rows = [dict(r) for r in prod.execute(
                    "SELECT * FROM messages WHERE talker=? ORDER BY seq DESC"
                    " LIMIT ?", (talker, self.limit))]
                rows.reverse()
                self.prod_rows[talker] = rows
        finally:
            prod.close()

        # ---- 写微信 message 表结构（+ rcontact/chatroom 供 IdentityBook 只读加载）
        assert_sandbox_path(self.mirror_path, self.root)
        conn = sqlite3.connect(self.mirror_path)
        conn.execute(
            "CREATE TABLE message (msgId INTEGER PRIMARY KEY, msgSvrId INTEGER,"
            " type INTEGER, isSend INTEGER, createTime INTEGER, talker TEXT,"
            " content TEXT, imgPath TEXT)")
        conn.execute(
            "CREATE TABLE rcontact (username TEXT PRIMARY KEY, conRemark TEXT,"
            " nickname TEXT, alias TEXT, type INTEGER)")
        conn.execute(
            "CREATE TABLE chatroom (chatroomname TEXT PRIMARY KEY,"
            " roomdata BLOB, displayname TEXT)")
        for u in users:
            conn.execute("INSERT OR REPLACE INTO rcontact VALUES(?,?,?,?,?)",
                         (u["wxid"], u["remark"], u["nickname"], u["alias"],
                          u["utype"]))
        by_room = {}
        for m in members:
            by_room.setdefault(m["talker"], []).append(
                (m["wxid"], m["group_nick"]))
        for c in chatrooms:
            entries = by_room.get(c["talker"], [])
            conn.execute(
                "INSERT OR REPLACE INTO chatroom VALUES(?,?,?)",
                (c["talker"], build_roomdata(entries), ""))

        total = 0
        kind_ok = text_ok = 0
        kind_bad = []
        text_bad = []
        img_audit = []
        prefix_ok = prefix_bad = 0
        quote_ok = 0
        for talker in TARGET_TALKERS:
            rows = self.prod_rows[talker]
            plan, audit = self._build_image_plan(
                talker, rows, self.session_names[talker])
            self.img_plan[talker] = plan
            if audit:
                img_audit.append((talker, audit))
            mirror = []
            for r in rows:
                content = build_mirror_content(r, plan)
                img_path = ""
                if r["kind"] == "image":
                    img_path = ("THUMBNAIL_DIRPATH://th_%s"
                                % plan[r["wx_msg_id"]]["thumb_md5"])
                mirror.append((
                    r["wx_msg_id"], r["msg_svr_id"],
                    KIND_TO_TYPE.get(r["kind"], 49), 1 if r["is_mine"] else 0,
                    r["ts"], talker, content, img_path))
            conn.executemany(
                "INSERT OR REPLACE INTO message VALUES(?,?,?,?,?,?,?,?)",
                mirror)
            total += len(mirror)
            self.mirror_rows[talker] = mirror

            # 重建 → normalize 的往返校验
            for r, m in zip(rows, mirror):
                n = normalize_row(*m)
                if n["kind"] == r["kind"]:
                    kind_ok += 1
                else:
                    kind_bad.append((r["seq"], r["kind"], n["kind"]))
                exp_text = expected_text_after_normalize(r)
                if (n["text"] or "") == exp_text:
                    text_ok += 1
                else:
                    text_bad.append((r["seq"], r["kind"],
                                     exp_text[:40], (n["text"] or "")[:40]))
                if r["kind"] == "quote":
                    ex = json.loads(r["extra_json"] or "{}")
                    if str(n["extra"].get("ref_svrid", "")) == \
                            str(ex.get("ref_svrid", "")):
                        quote_ok += 1
                # 只有真实发送者（sender != talker）才带前缀；sender==talker
                # 是生产旧快照对无前缀行（system/placeholder）的兜底，重建不加
                if r["talker"].endswith("@chatroom") and not r["is_mine"] \
                        and r["sender_wxid"] and \
                        r["sender_wxid"] != r["talker"]:
                    if m[6].startswith(r["sender_wxid"] + ":\n"):
                        prefix_ok += 1
                    else:
                        prefix_bad += 1
        conn.commit()
        # 只读复核：mirror 用 mode=ro 打开
        chk = prod_ro(self.mirror_path)
        try:
            got = chk.execute("SELECT COUNT(*) FROM message").fetchone()[0]
        finally:
            chk.close()
        conn.close()

        ev.eq("mirror 消息总数（2 会话）", got, total)
        for talker in TARGET_TALKERS:
            ev.eq(f"{talker} 行数", len(self.mirror_rows[talker]),
                  len(self.prod_rows[talker]),
                  f"生产 {self.session_names[talker]} 最近 {self.limit} 条")
        ev.check("kind 往返一致（mirror→normalize）",
                 kind_ok == total, f"{kind_ok}/{total} bad={kind_bad[:3]}")
        ev.check("text 往返一致（含群前缀拆分）",
                 text_ok == total, f"{text_ok}/{total} bad={text_bad[:3]}")
        ev.check("群聊收到消息 content 带 '<wxid>:\\n' 前缀",
                 prefix_bad == 0, f"ok={prefix_ok} bad={prefix_bad}")
        ev.eq("quote ref_svrid 保留", quote_ok,
              sum(1 for t in TARGET_TALKERS for r in self.prod_rows[t]
                  if r["kind"] == "quote"))
        # 图片 XML 字段
        bad_img = []
        for talker in TARGET_TALKERS:
            for r in self.prod_rows[talker]:
                if r["kind"] != "image":
                    continue
                m = [x for x in self.mirror_rows[talker]
                     if x[0] == r["wx_msg_id"]][0]
                n = normalize_row(*m)
                ex = n["extra"]
                if not (HEX32.match(ex.get("md5", "")) and
                        HEX32.match(ex.get("thumb_md5", "")) and
                        ex.get("size", 0) > 0 and ex.get("w", 0) > 0 and
                        ex.get("h", 0) > 0):
                    bad_img.append((r["seq"], ex))
        n_img = sum(1 for t in TARGET_TALKERS for r in self.prod_rows[t]
                    if r["kind"] == "image")
        ev.check("image XML 字段（md5/thumb_md5 32hex + length/宽高>0）",
                 not bad_img, f"{n_img} 张图 bad={bad_img[:2]}")
        for talker, audit in img_audit:
            ev.info(f"{talker} 裁图源: {audit['crop_dir']}"
                    f"（{audit['crop_dir_reason']}，{audit['files']} 张）"
                    f" md5 来源={audit['md5_sources']}")
        ev.info("备注：workspace/crops 文件名是 16 位 hex（非 32 位），"
                "故 32 位 md5 取生产行 extra_json 的真实微信 md5；"
                "缩略图字节来自真实裁图（PIL 校验见 S3）")

    # ------------------------------------------------------------ S2
    def _step2(self, sr):
        ev = sr.ev
        self.identity = IdentityBook().load(self.mirror_path)  # mirror 只读加载
        ev.check("IdentityBook.load(mirror.db) 成功",
                 len(self.identity._profiles) > 0 and
                 len(self.identity.all_chatrooms()) > 0,
                 f"profiles={len(self.identity._profiles)}"
                 f" chatrooms={len(self.identity.all_chatrooms())}")
        prod = prod_ro(PROD_AGENTDB)
        try:
            pu = prod.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            pc = prod.execute("SELECT COUNT(*) FROM chatrooms").fetchone()[0]
            pm = prod.execute("SELECT COUNT(*) FROM chatroom_members").fetchone()[0]
        finally:
            prod.close()

        db = AgentDB(self.agentdb_path)
        self.db = db
        st = db.sync_identity(self.identity)
        ev.eq("sync_identity users", st["users"], pu)
        ev.eq("sync_identity chatrooms", st["chatrooms"], pc)
        ev.eq("sync_identity members", st["members"], pm)

        wx = WxMirror(adb_path="", work_dir=self.root, adb=self.fake_adb)
        wx.mirror_path = self.mirror_path       # 复用 mirror 的只读查询通道
        cols = ",".join(SELECT_COLS)
        expect_total = 0
        for talker in TARGET_TALKERS:
            raw = wx._query(
                f"SELECT {cols} FROM message WHERE talker=? ORDER BY msgId",
                (talker,))
            norms = [normalize_row(*r) for r in raw]
            expect_total += len(norms)
            tst = db.transform_batch(talker, norms, identity=self.identity)
            ev.info(f"{talker}: mirror={len(raw)} inserted={tst['inserted']}"
                    f" skipped={tst['skipped']}")

        stats = db.stats()
        ev.eq("messages 总数 = mirror 行数", stats["messages"], expect_total)
        n_priv = sum(1 for t in TARGET_TALKERS if not t.endswith("@chatroom"))
        ev.eq("sessions 行数（chatroom 预建 + 私聊按需建）",
              stats["sessions"], pc + n_priv)

        # seq / img_idx 连续性 + 四元组快照 + ref_msg_id 物化
        # 契约（W9/R3 P1，agentdb._sender_snapshot）：群聊无前缀（is_send=0 且
        # content 不含 '<wxid>:' 前缀）→ sender_wxid=''（不把群 id 当发送者）。
        # 生产库旧快照对这些行写的是 talker，故与生产逐行比对时按新语义折算。
        seq_bad, img_bad, quad_bad = [], [], []
        prefixless = 0
        quote_total = quote_target_in = quote_hit = 0
        for talker in TARGET_TALKERS:
            rows = db.conn.execute(
                "SELECT * FROM messages WHERE talker=? ORDER BY seq",
                (talker,)).fetchall()
            seqs = [r["seq"] for r in rows]
            if seqs != list(range(1, len(rows) + 1)):
                seq_bad.append((talker, seqs[:3], seqs[-3:]))
            idxs = [r["img_idx"] for r in rows if r["img_idx"] > 0]
            if idxs != list(range(1, len(idxs) + 1)):
                img_bad.append((talker, idxs[:3], idxs[-3:]))
            prod_by_id = {r["wx_msg_id"]: r for r in self.prod_rows[talker]}
            for r in rows:
                p = prod_by_id.get(r["wx_msg_id"])
                if p is None:
                    quad_bad.append((talker, r["wx_msg_id"], "not in prod"))
                    continue
                # 新语义折算生产快照：群聊且 prod sender==talker → 期望空发送者
                exp_sender = p["sender_wxid"]
                if talker.endswith("@chatroom") and not p["is_mine"] \
                        and exp_sender == talker:
                    exp_sender = ""
                    prefixless += 1
                exp = (exp_sender,
                       p["sender_group_nick"] if exp_sender else "",
                       p["sender_nickname"] if exp_sender else "",
                       p["sender_remark"] if exp_sender else "",
                       p["is_mine"])
                got = (r["sender_wxid"], r["sender_group_nick"],
                       r["sender_nickname"], r["sender_remark"], r["is_mine"])
                if got != exp:
                    quad_bad.append((talker, r["seq"], exp, got))
                if r["kind"] == "quote":
                    quote_total += 1
                    ex = json.loads(r["extra_json"] or "{}")
                    try:
                        rsv = int(ex.get("ref_svrid") or 0)
                    except (TypeError, ValueError):
                        rsv = 0
                    tgt = db.conn.execute(
                        "SELECT id, wx_msg_id FROM messages WHERE talker=?"
                        " AND msg_svr_id=?", (talker, rsv)).fetchone()
                    if tgt is not None:
                        quote_target_in += 1
                        if ex.get("ref_msg_id") == tgt["id"]:
                            quote_hit += 1
        ev.check("seq 会话内连续 1..N", not seq_bad, f"bad={seq_bad[:2]}")
        ev.check("img_idx 会话内连续 1..M", not img_bad, f"bad={img_bad[:2]}")
        ev.check("发送者四元组快照与生产一致（无前缀群消息按新语义折算为空）",
                 not quad_bad, f"bad={len(quad_bad)} {quad_bad[:2]}")
        ev.info(f"其中群聊无前缀行 {prefixless} 条：生产旧快照 sender=talker，"
                f"新 ETL 按 W9/R3 P1 置空（不把群 id 当发送者）")
        ev.check("ref_msg_id 物化（引用目标在库内时 100%）",
                 quote_target_in > 0 and quote_hit == quote_target_in,
                 f"hit={quote_hit}/{quote_target_in}"
                 f"（全部 quote={quote_total}，"
                 f"整体率={quote_hit / max(1, quote_total):.1%}）")

        # sessions 名/kind 与生产一致
        bad_sess = []
        for talker in TARGET_TALKERS:
            row = db.conn.execute("SELECT kind, name FROM sessions"
                                  " WHERE talker=?", (talker,)).fetchone()
            if row is None or row["name"] != self.session_names[talker] or \
                    row["kind"] != ("chatroom" if talker.endswith("@chatroom")
                                    else "private"):
                bad_sess.append((talker, dict(row) if row else None))
        ev.check("sessions.kind/name 与生产一致", not bad_sess, str(bad_sess))
        ev.info(f"AgentDB 统计: {stats}")

    # ------------------------------------------------------------ S3
    def _step3(self, sr):
        ev = sr.ev
        if self.db is None:
            raise RuntimeError("S2 未完成")
        n_img = 0
        for talker in TARGET_TALKERS:
            for r in self.prod_rows[talker]:
                if r["kind"] != "image":
                    continue
                p = self.img_plan[talker][r["wx_msg_id"]]
                self.fake_adb.stage_image(p["thumb_md5"], p["crop"])
                n_img += 1
        ev.info(f"伪设备 image2 就绪: {n_img} 个 th_<md5>"
                f"（源=真实裁图，设备根={self.device_root}）")

        st = self.db.harvest_thumbs(adb=self.fake_adb, acct_dir=ACCT_DIR,
                                    workspace=self.ws_root)
        ev.eq("harvest_thumbs 落盘数", st["ok"], n_img)
        ev.eq("harvest_thumbs missing", st["missing"], 0)
        ev.eq("harvest_thumbs errors", st["errors"], 0)

        rows = self.db.conn.execute(
            "SELECT * FROM messages WHERE kind='image'"
            " ORDER BY talker, img_idx").fetchall()
        bad = []
        jpeg_ok = 0
        bytes_ok = 0
        from PIL import Image
        for r in rows:
            tp = r["thumb_path"] or ""
            if not tp:
                bad.append((r["talker"], r["img_idx"], "thumb_path 空"))
                continue
            full = os.path.join(self.ws_root, tp)
            if not os.path.exists(full):
                bad.append((r["talker"], r["img_idx"], f"缺文件 {full}"))
                continue
            if os.path.getsize(full) == 0:
                bad.append((r["talker"], r["img_idx"], "0 字节"))
                continue
            try:
                with Image.open(full) as im:
                    im.verify()
                with Image.open(full) as im:
                    if im.format != "JPEG" or im.size[0] <= 0:
                        bad.append((r["talker"], r["img_idx"],
                                    f"format={im.format} size={im.size}"))
                    else:
                        jpeg_ok += 1
            except Exception as e:  # noqa: BLE001
                bad.append((r["talker"], r["img_idx"], f"PIL: {e}"))
                continue
            # 文件名契约 <img_idx>_th_<thumb_md5>.jpg
            ex = json.loads(r["extra_json"] or "{}")
            want = f"{r['img_idx']}_th_{ex.get('thumb_md5', '')}.jpg"
            if os.path.basename(full) != want:
                bad.append((r["talker"], r["img_idx"],
                            f"文件名 {os.path.basename(full)} != {want}"))
            # 字节与源裁图一致（pull 通路无损）
            crop = self.img_plan[r["talker"]][r["wx_msg_id"]]["crop"]
            if hashlib.md5(open(full, "rb").read()).hexdigest() == \
                    hashlib.md5(open(crop, "rb").read()).hexdigest():
                bytes_ok += 1
        ev.check("每个 image 行 thumb_path 存在且为合法 JPEG",
                 not bad and jpeg_ok == len(rows),
                 f"jpeg_ok={jpeg_ok}/{len(rows)} bad={bad[:3]}")
        ev.eq("缩略图字节 == 源真实裁图字节", bytes_ok, len(rows))
        ev.check("fetch_status=thumb_ok 全覆盖",
                 self.db.conn.execute(
                     "SELECT COUNT(*) FROM messages WHERE kind='image'"
                     " AND fetch_status='thumb_ok'").fetchone()[0] == len(rows))
        ev.check("设备路径经 image2/<m0>/<m1>/th_<md5> + 中转 pull",
                 any("/image2/" in c for c in self.fake_adb.shell_calls) and
                 any(DEVICE_STAGING_THUMB in c for c in self.fake_adb.shell_calls)
                 and len(self.fake_adb.pull_calls) == n_img,
                 f"shell={len(self.fake_adb.shell_calls)}"
                 f" pull={len(self.fake_adb.pull_calls)}")
        ev.check("落盘路径全部在沙箱内",
                 all(os.path.abspath(l).startswith(self.ws_root)
                     for _, l in self.fake_adb.pull_calls))

    # ------------------------------------------------------------ S4
    def _step4(self, sr):
        ev = sr.ev
        if self.db is None:
            raise RuntimeError("S2 未完成")
        self.reader = AgentDBReader(lambda: self.agentdb_path)
        ks = self.reader.known_sessions()
        ev.check("known_sessions 契约 [(display_name, is_group)]（对齐旧 SessionReader）",
                 bool(ks) and all(isinstance(x, (tuple, list)) and len(x) == 2
                                  for x in ks), str(ks[:3]) + " ...")
        talkers = (self.reader.known_talkers()
                   if hasattr(self.reader, "known_talkers") else ks)
        ev.check("known_talkers 覆盖两个目标会话",
                 set(TARGET_TALKERS) <= set(talkers),
                 f"{len(talkers)} 个会话")
        self.rendered = {}
        for talker in TARGET_TALKERS:
            rows = self.reader.get_context(talker, self.limit)
            name = self.reader.get_display_name(talker)
            hist = format_history(rows, name, talker, max_rows=self.limit)
            att = format_attachments(rows, max_rows=self.limit)
            self.rendered[talker] = (rows, hist, att)
            is_group = talker.endswith("@chatroom")
            head = hist.splitlines()[0] if hist else ""
            ev.eq(f"[{talker}] 会话头带 talker",
                  head, f"[会话: {name}({'群聊' if is_group else '私聊'}) {talker}]")

            # 有发送者的行必须带 '显示名 <wxid>'；无前缀群消息（W9/R3 P1 置空
            # sender）必须渲染成 '未知成员 <talker> : '（R3 修复后：绝不再是
            # '(陌生人) <>'，群 id 也绝不当人名）。
            bad_lines, unknown_bad, unknown_lines = [], [], 0
            seq_by_sender = {r["seq"]: (r["sender_wxid"] or "") for r in rows}
            for ln in hist.splitlines()[1:]:
                if ln.startswith("    ↪引用"):
                    continue
                # system 行不带发送者标签（跨天行是 MM-DD HH:MM，同日行是 HH:MM）
                if re.match(r"^#\d+ (?:[\d-]+ )?\d\d:\d\d 系统 : ", ln):
                    continue
                m_seq = re.match(r"^(?:\[@我\] )?#(\d+) ", ln)
                if m_seq and not seq_by_sender.get(int(m_seq.group(1))):
                    unknown_lines += 1
                    if not re.search(r"(未知成员 <[^>]+>|系统) : ", ln):
                        unknown_bad.append(ln)
                    continue
                if not re.search(r"<[^>]*> : ", ln):
                    bad_lines.append(ln)
            ev.check(f"[{talker}] 有发送者的行带 '显示名 <wxid>' 标签",
                     not bad_lines, f"bad={bad_lines[:2]}")
            ev.check(f"[{talker}] 无前缀群消息渲染 '未知成员 <talker> : '",
                     not unknown_bad,
                     f"bad={unknown_bad[:2]} / 共 {unknown_lines} 行")

            imgs_text = sorted(int(x) for x in re.findall(r"\[图#(\d+)\]", hist))
            att_idx = sorted(int(x) for x in
                             re.findall(r"^图#(\d+)", att, re.M))
            ev.eq(f"[{talker}] [图#N] 与附件行一一对应", imgs_text, att_idx)

            att_bad = []
            for ln in att.splitlines()[1:]:
                if not re.search(r"\d+x\d+", ln):
                    att_bad.append(("尺寸", ln))
                if not re.search(r"<[^>]*> \d\d:\d\d$", ln):
                    att_bad.append(("发送者/时间", ln))
                m = re.search(r"= (\S+) \(", ln)
                if m and not os.path.exists(os.path.join(self.ws_root, m.group(1))):
                    att_bad.append(("路径不存在", ln))
            ev.check(f"[{talker}] 附件行含尺寸+发送者+时间且路径存在",
                     not att_bad, f"{len(att.splitlines()) - 1} 行"
                     f" bad={att_bad[:2]}")

            quote_rows = [r for r in rows if r["kind"] == "quote"]
            covered = 0
            lines = hist.splitlines()
            for r in quote_rows:
                ex = r.get("extra") or {}
                ref_seq = 0
                ref_id = ex.get("ref_msg_id") or 0
                if ref_id:
                    for rr in rows:
                        if rr.get("id") == ref_id:
                            ref_seq = rr.get("seq", 0)
                            break
                # 行首可能是 "[@我] "（2026-09-09 起 prompt_fmt 保留旧 builder
                # 的 @我 标记），按 #seq 定位而不是行首。
                my_line = [l for l in lines if f"#{r['seq']} " in l]
                if ref_seq and my_line and f"↩回复#{ref_seq}" in my_line[0]:
                    covered += 1
                    continue
                pos = lines.index(my_line[0]) if my_line else -1
                if pos >= 0 and pos + 1 < len(lines) and \
                        lines[pos + 1].startswith("    ↪引用"):
                    covered += 1
            ev.eq(f"[{talker}] quote 行有 '↩回复#N' 或 '↪引用'",
                  covered, len(quote_rows))

            sys_rows = [r for r in rows if r["kind"] == "system"]
            sys_lines = [l for l in lines if " 系统 : " in l]
            ev.eq(f"[{talker}] system 行渲染（#{len(sys_lines)}）",
                  len(sys_lines), len(sys_rows))
            ev.info(f"[{talker}] rows={len(rows)} hist={len(hist)}字符"
                    f" att={len(att.splitlines()) - 1 if att else 0} 行")

        probe = format_sender_label({
            "sender_wxid": GHOST_WXID, "is_mine": False,
            "sender_group_nick": "", "sender_remark": "",
            "sender_nickname": ""})
        ev.eq("陌生人标注（函数级探针；生产窗口无陌生人 → S6 端到端复验）",
              probe, f"{GHOST_WXID}(陌生人) <{GHOST_WXID}>")
        # 边界探针：缩略图被清理（thumb_path/full_path 全空）时的渲染
        gap = format_attachments([{
            "kind": "image", "img_idx": 7, "thumb_path": "", "full_path": "",
            "extra": {}, "sender_wxid": "wxid_x", "is_mine": False,
            "sender_group_nick": "", "sender_remark": "", "sender_nickname": "",
            "ts_hint": 1786000000}])
        ev.check("缩略图失效边界渲染（无空路径占位，标「缩略图已失效」）",
                 "缩略图已失效" in gap and "=  (" not in gap,
                 f"{gap.splitlines()[-1]!r}")

    # ------------------------------------------------------------ S5
    def _step5(self, sr):
        ev = sr.ev
        if not getattr(self, "rendered", None):
            raise RuntimeError("S4 未完成")
        group = "10000000002@chatroom"
        rows, hist, att = self.rendered[group]
        senders = sorted({r["sender_wxid"] for r in rows
                          if r["sender_wxid"] and not r["is_mine"]})
        found, missing, empty = {}, [], []
        for wxid in senders:
            path = os.path.join(MEMORY_DIR, "users", f"{wxid}.json")
            if not os.path.exists(path):
                missing.append(wxid)
                continue
            with open(path, encoding="utf-8") as f:
                doc = json.load(f)
            facts = [x for x in doc.get("facts", [])
                     if (x.get("content") or "").strip()]
            if not facts:
                empty.append(wxid)
                continue
            found[wxid] = {"display": doc.get("display") or wxid,
                           "facts": facts}
        ev.check("历史出现人物能按 sender_wxid 取到 memory",
                 len(found) >= 5,
                 f"{len(found)}/{len(senders)} 人有 memory"
                 f"（缺文件 {len(missing)}，空记忆 {len(empty)}）")
        ev.check("人物 memory 内容非空",
                 bool(found) and all((x.get("content") or "").strip()
                                     for v in found.values()
                                     for x in v["facts"]))
        group_path = os.path.join(MEMORY_DIR, "sessions", f"{group}.json")
        gfacts = []
        if os.path.exists(group_path):
            with open(group_path, encoding="utf-8") as f:
                gfacts = [x for x in json.load(f).get("facts", [])
                          if (x.get("content") or "").strip()]
        ev.check("群 memory（sessions/<talker>.json）非空", len(gfacts) > 0,
                 f"{len(gfacts)} 条")

        # 人格摘要：底座卡 + 会话卡（persona.md 注释说明的合并方式）
        persona_parts = []
        for p in (os.path.join(_ROOT, "config", "personas", "default.yaml"),
                  os.path.join(_ROOT, "config", "personas", "示例群I.yaml")):
            if os.path.exists(p):
                with open(p, encoding="utf-8") as f:
                    txt = f.read()
                txt = re.sub(r"<!--.*?-->", "", txt, flags=re.S)
                persona_parts.append(f"--- {os.path.basename(p)} ---\n"
                                     + txt.strip()[:1200])
        persona_summary = "\n".join(persona_parts)
        ev.check("人格卡可读（底座+会话）", len(persona_parts) >= 1,
                 f"{len(persona_parts)} 份，{len(persona_summary)} 字符")

        parts = ["[系统人格]", persona_summary, "", "[群记忆]"]
        for x in gfacts[:12]:
            parts.append(f"- [{x.get('key', 'general')}] {x['content']}")
        parts.append("")
        parts.append("[人物记忆]")
        for wxid, v in found.items():
            for x in v["facts"][:4]:
                parts.append(f"- {v['display']} <{wxid}>"
                             f" [{x.get('key', 'general')}] {x['content']}")
        parts.append("")
        parts.append(format_history(rows[-200:], self.session_names[group],
                                    group, max_rows=200))
        if att:
            parts.append("")
            parts.append(att)
        self.final_prompt = "\n".join(parts)
        chars = len(self.final_prompt)
        tokens = chars / 1.6
        ev.info(f"组装最终 prompt: {chars} 字符 ≈ {tokens:.0f} token"
                f"（字符数/1.6；历史 {min(200, len(rows))} 条 +"
                f" 群 memory {len(gfacts)} 条 + 人物 memory {len(found)} 人）")
        ev.check("最终 prompt 含会话头",
                 f"[会话: {self.session_names[group]}(群聊) {group}]"
                 in self.final_prompt)
        ev.check("最终 prompt 含历史 [图#N] 与 [附件] 段",
                 "[附件]" in self.final_prompt and "[图#" in self.final_prompt)
        ev.check("最终 prompt 含群 memory 内容",
                 gfacts[0]["content"][:24] in self.final_prompt)
        first_user_fact = next(iter(found.values()))["facts"][0]["content"]
        ev.check("最终 prompt 含人物 memory 内容",
                 first_user_fact[:24] in self.final_prompt)
        ev.check("最终 prompt 含人格摘要", "identity:" in self.final_prompt)
        ev.check("token 估算在合理区间（2k~60k）",
                 2000 < tokens < 60000, f"≈{tokens:.0f} token")

    # ------------------------------------------------------------ S6
    def _step6(self, sr):
        ev = sr.ev
        if self.db is None:
            raise RuntimeError("S2 未完成")
        group, priv = TARGET_TALKERS
        conn = sqlite3.connect(self.mirror_path)
        conn.row_factory = sqlite3.Row
        for t in TARGET_TALKERS:
            self.inc_cursors[t] = conn.execute(
                "SELECT COALESCE(MAX(msgId),0) FROM message WHERE talker=?",
                (t,)).fetchone()[0]
        before_msgs = self.db.stats()["messages"]
        prev_seq = {t: self.db.get_seq_cursor(t) for t in TARGET_TALKERS}
        prev_img = {}
        for t in TARGET_TALKERS:
            prev_img[t] = self.db.conn.execute(
                "SELECT img_cursor FROM sessions WHERE talker=?",
                (t,)).fetchone()["img_cursor"]

        gmax = conn.execute("SELECT MAX(msgId) m, MAX(msgSvrId) s FROM message"
                            " WHERE talker=?", (group,)).fetchone()
        pmax = conn.execute("SELECT MAX(msgId) m, MAX(msgSvrId) s FROM message"
                            " WHERE talker=?", (priv,)).fetchone()
        member = self.db.conn.execute(
            "SELECT wxid FROM chatroom_members WHERE talker=?"
            " AND group_nick!='' ORDER BY wxid LIMIT 1", (group,)).fetchone()
        member = member["wxid"] if member else "wxid_sandbox_member"
        tgt = conn.execute(
            "SELECT msgId, msgSvrId, content FROM message WHERE talker=?"
            " AND type=1 ORDER BY msgId DESC LIMIT 1", (group,)).fetchone()
        tgt_text = (tgt["content"] or "").split(":\n", 1)[-1][:80]
        tgt_svr = tgt["msgSvrId"]

        crop_dir, _why = self._crop_dir_for(self.session_names[group])
        crop = sorted(glob.glob(os.path.join(crop_dir, "*.jpg")))[-1]
        with open(crop, "rb") as f:
            img_md5 = hashlib.md5(f.read()).hexdigest()
        w, h = self._jpeg_size(crop)
        self.fake_adb.stage_image(img_md5, crop)

        now = int(time.time() * 1000)
        # msgId 是**全局主键**（不是按 talker 分段）：必须从整库 MAX 往上取，
        # 否则"私聊 max+1"可能正好撞上已存在的群消息 id。
        # 2026-09-09 实测：真实 AgentDB 漂移后群 max=80461、私聊 max=80257，
        # pid+1=80258 落在群消息区间里 → UNIQUE constraint failed: message.msgId。
        gmax_all = conn.execute(
            "SELECT MAX(msgId) m, MAX(msgSvrId) s FROM message").fetchone()
        gid = int(gmax_all["m"] or 0)
        gsvr = int(gmax_all["s"] or 0)
        pid = gid + 4            # 私聊行排在群 4 条之后（同一全局序列）
        psvr = gsvr + 4
        img_plan = {gid + 2: {"md5": img_md5, "thumb_md5": img_md5,
                              "size": os.path.getsize(crop), "w": w, "h": h,
                              "crop": crop}}
        img_row = {"wx_msg_id": gid + 2, "talker": group,
                   "sender_wxid": member, "is_mine": 0, "kind": "image",
                   "text": "", "extra_json": json.dumps(
                       {"aeskey": "", "md5": img_md5, "thumb_md5": img_md5})}
        q_row = {"wx_msg_id": gid + 3, "talker": group,
                 "sender_wxid": member, "is_mine": 0, "kind": "quote",
                 "text": "沙箱增量引用回复 S6", "extra_json": json.dumps({
                     "ref_svrid": str(tgt_svr), "ref_name": member,
                     "ref_type": "1", "ref_content": tgt_text})}
        new_rows = [
            (gid + 1, gsvr + 1, 1, 0, now, group,
             f"{member}:\n沙箱增量文本 S6", ""),
            (gid + 2, gsvr + 2, 3, 0, now + 1000, group,
             build_mirror_content(img_row, img_plan),
             f"THUMBNAIL_DIRPATH://th_{img_md5}"),
            (gid + 3, gsvr + 3, 49, 0, now + 2000, group,
             build_mirror_content(q_row, {}), ""),
            (gid + 4, gsvr + 4, 1, 0, now + 3000, group,
             f"{GHOST_WXID}:\n陌生人来敲门（沙箱增量）", ""),
            (pid + 1, psvr + 1, 1, 0, now + 4000, priv,
             "沙箱增量私聊 S6", ""),
        ]
        conn.executemany(
            "INSERT INTO message VALUES(?,?,?,?,?,?,?,?)", new_rows)
        conn.commit()
        conn.close()
        self.inc_added = new_rows
        ev.info(f"mirror 追加 {len(new_rows)} 条（群 4 + 私聊 1，含 1 图/1 引用/"
                f"1 陌生人）")

        wx = WxMirror(adb_path="", work_dir=self.root, adb=self.fake_adb)
        wx.mirror_path = self.mirror_path
        cols = ",".join(SELECT_COLS)
        inserted = 0
        for talker in TARGET_TALKERS:
            raw = wx._query(
                f"SELECT {cols} FROM message WHERE talker=? AND msgId>?"
                " ORDER BY msgId", (talker, self.inc_cursors[talker]))
            norms = [normalize_row(*r) for r in raw]
            st = self.db.transform_batch(talker, norms, identity=self.identity)
            inserted += st["inserted"]
            ev.info(f"{talker}: 增量喂入 {len(raw)} 条 inserted={st['inserted']}")
        ev.eq("增量 ETL inserted", inserted, 5)
        ev.eq("messages 总数 +5", self.db.stats()["messages"], before_msgs + 5)

        for talker, n_new in ((group, 4), (priv, 1)):
            seqs = [r["seq"] for r in self.db.conn.execute(
                "SELECT seq FROM messages WHERE talker=? ORDER BY seq",
                (talker,)).fetchall()]
            ev.eq(f"[{talker}] seq 从 {prev_seq[talker]} 继续",
                  seqs[-n_new:],
                  list(range(prev_seq[talker] + 1, prev_seq[talker] + n_new + 1)))
        new_img = self.db.conn.execute(
            "SELECT * FROM messages WHERE talker=? AND kind='image'"
            " ORDER BY img_idx DESC LIMIT 1", (group,)).fetchone()
        ev.eq("增量图片 img_idx 继续", new_img["img_idx"], prev_img[group] + 1)

        # 增量缩略图（只处理新图）
        st = self.db.harvest_thumbs(adb=self.fake_adb, acct_dir=ACCT_DIR,
                                    workspace=self.ws_root)
        ev.check("增量缩略图落盘", st["total"] == 1 and st["ok"] == 1,
                 str(st))
        new_img = self.db.conn.execute(
            "SELECT * FROM messages WHERE talker=? AND kind='image'"
            " ORDER BY img_idx DESC LIMIT 1", (group,)).fetchone()
        tp = os.path.join(self.ws_root, new_img["thumb_path"] or "")
        ok_jpeg = False
        if os.path.exists(tp) and os.path.getsize(tp) > 0:
            from PIL import Image
            try:
                with Image.open(tp) as im:
                    im.verify()
                ok_jpeg = True
            except Exception:  # noqa: BLE001
                ok_jpeg = False
        ev.check("增量图 thumb_path 存在且为合法 JPEG", ok_jpeg, tp)

        # 幂等重放：同一批再喂一次 → inserted=0、seq/img_idx 不动
        replay_ins = 0
        for talker in TARGET_TALKERS:
            raw = wx._query(
                f"SELECT {cols} FROM message WHERE talker=? AND msgId>?"
                " ORDER BY msgId", (talker, self.inc_cursors[talker]))
            st = self.db.transform_batch(
                talker, [normalize_row(*r) for r in raw],
                identity=self.identity)
            replay_ins += st["inserted"]
        ev.eq("重放 inserted=0（幂等）", replay_ins, 0)
        ev.eq("重放后 messages 总数不变",
              self.db.stats()["messages"], before_msgs + 5)
        ev.eq("重放后 seq 水位不变",
              self.db.get_seq_cursor(group), prev_seq[group] + 4)
        ev.eq("重放后 img_idx 水位不变",
              self.db.conn.execute(
                  "SELECT img_cursor FROM sessions WHERE talker=?",
                  (group,)).fetchone()["img_cursor"], prev_img[group] + 1)

        # 端到端复验：陌生人标注 / 新引用物化 / 新图进 prompt
        rows = self.reader.get_context(group, 12)
        hist = format_history(rows, self.session_names[group], group,
                              max_rows=12)
        att = format_attachments(rows, max_rows=12)
        ev.check("增量陌生人端到端标注 (陌生人)",
                 f"{GHOST_WXID}(陌生人) <{GHOST_WXID}>" in hist)
        new_q = self.db.conn.execute(
            "SELECT * FROM messages WHERE talker=? AND kind='quote'"
            " ORDER BY seq DESC LIMIT 1", (group,)).fetchone()
        ex = json.loads(new_q["extra_json"] or "{}")
        ref_row = self.db.conn.execute(
            "SELECT seq FROM messages WHERE id=?",
            (ex.get("ref_msg_id") or 0,)).fetchone()
        want_ref = f"↩回复#{ref_row['seq']}" if ref_row else ""
        ev.check("增量引用 ref_msg_id 物化",
                 bool(ex.get("ref_msg_id")) and bool(want_ref) and
                 want_ref in hist,
                 f"ref_msg_id={ex.get('ref_msg_id')}"
                 f" 期望渲染 {want_ref}")
        ev.check("增量图进入 prompt 附件段",
                 f"[图#{new_img['img_idx']}]" in hist and
                 f"图#{new_img['img_idx']} =" in att)

    # ------------------------------------------------------------ S7
    def _step7(self, sr):
        ev = sr.ev
        for path, ok, before, after in self.prod_guard.verify():
            ev.check(f"生产文件指纹未变: {os.path.basename(path)}", ok,
                     f"sha256={after[2][:12]}…" if ok else
                     f"before={before} after={after}")
        ev.check("/tmp/wxmirror_test 状态未变（未创建/未改动）",
                 os.path.exists("/tmp/wxmirror_test") == self.wxmirror_test_before,
                 f"before={self.wxmirror_test_before}"
                 f" after={os.path.exists('/tmp/wxmirror_test')}")
        leftovers = []
        for dirpath, _dirs, files in os.walk(self.root):
            for fn in files:
                fp = os.path.abspath(os.path.join(dirpath, fn))
                if not fp.startswith(self.root):
                    leftovers.append(fp)
        ev.check("沙箱产物全部在沙箱根内", not leftovers, str(leftovers[:3]))
        ev.info(f"沙箱产物: mirror.db / ws/agentdb/agent.db /"
                f" ws/agentdb/thumbs/<talker>/*.jpg（{self.root}）")

    # ------------------------------------------------------------ 主流程
    def run(self):
        self._prepare()
        self._run_step(0, "安全护栏与契约检查", self._step0)
        if self.steps[-1].passed:
            self._run_step(1, "建沙箱镜像（微信 message 表结构）", self._step1)
            self._run_step(2, "ETL：AgentDB 灌库 + sync_identity", self._step2)
            self._run_step(3, "缩略图落盘（真实裁图 → harvest_thumbs）",
                           self._step3)
            self._run_step(4, "prompt 渲染（reader + prompt_fmt）", self._step4)
            self._run_step(5, "memory 对齐 + 最终 prompt 组装", self._step5)
            self._run_step(6, "增量 ETL + 幂等重放", self._step6)
        else:
            print("\n[ABORT] S0 安全护栏未通过，停止后续步骤")
        self._run_step(7, "总结与安全复核", self._step7)

        passed = all(s.passed for s in self.steps)
        print("\n" + "=" * 78)
        print("沙箱全链路 e2e 总结表")
        print("=" * 78)
        print(f"{'步骤':<44}{'结果':<8}{'耗时(ms)':>12}")
        for s in self.steps:
            label = f"S{s.no} {s.name}"
            print(f"{label[:43]:<44}{'PASS' if s.passed else 'FAIL':<8}"
                  f"{s.elapsed * 1000:>12.0f}")
        print("-" * 78)
        print(f"总耗时 {time.time() - self.started_at:.2f}s"
              f"   沙箱 {self.root}")
        print(f"总体: {'PASS' if passed else 'FAIL'}")
        if not self.keep and passed:
            shutil.rmtree(self.root, ignore_errors=True)
        return {"passed": passed, "steps": self.steps, "root": self.root,
                "final_prompt": self.final_prompt,
                "step_results": {f"S{s.no}": s.passed for s in self.steps}}

    def cleanup(self):
        if self.db is not None:
            try:
                self.db.close()
            except Exception:  # noqa: BLE001
                pass
        if not self.keep:
            shutil.rmtree(self.root, ignore_errors=True)


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="dbchain 沙箱全链路 e2e（mirror → prompt，不碰生产数据）")
    ap.add_argument("--sandbox", default=DEFAULT_SANDBOX,
                    help=f"沙箱根（必须 /tmp 下，默认 {DEFAULT_SANDBOX}）")
    ap.add_argument("--limit", type=int, default=DEFAULT_LIMIT,
                    help="每会话导出最近 N 条（默认 300）")
    ap.add_argument("--keep", action="store_true", help="保留沙箱目录")
    args = ap.parse_args(argv)

    e2e = SandboxE2E(root=args.sandbox, limit=args.limit, keep=args.keep)
    try:
        res = e2e.run()
    finally:
        e2e.cleanup()
    return 0 if res["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
