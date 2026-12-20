#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""dbchain_smoke.py — dbchain 链路联调冒烟（只读 / 沙箱 / 不动生产）。

设计依据：docs/DESIGN_DB_CHAIN.md §7（并存/装配）、docs/AGENTDB_DESIGN.md（层职责）、
src/main.py 的 dbchain 装配分支、src/interaction/dbchain/{mirror,ingest,chain,reader}.py。

三条自检铁律（违反即 FAIL，tests/test_dbchain_w5.py 覆盖）：
1. 不动生产：绝不启动/重启生产 agent、绝不写 workspace/、绝不改 config/runtime.json。
   所有写入必须落在沙箱根（默认 /tmp/dbchain_smoke，DBCHAIN_SMOKE_ROOT 可覆盖），
   由 assert_sandbox() 强制；runtime 配置只写 /tmp 副本。
2. 真机只读：设备侧只有 mirror 设计内的 root cp 到 /data/local/tmp + adb pull
   （不写微信目录、不 pkill 微信、无屏幕动作）。--once-check 默认 SKIP。
3. W1 接口容错：另一个 agent 正在改 agentdb/ingest/chain/main.py，本脚本全部
   走 getattr / try-import / 签名过滤构造，接口漂移时报出"哪一步缺什么"而不是崩。

模式：
  --mode mirror    真机只读 initial_sync + N 次 poll_once（镜像条数/游标/增量/耗时）
  --mode ingest    镜像 + 沙箱 chatlog 副本跑 DbchainIngest.poll_once（行数/LogUpdated）
  --mode agentdb   镜像 → AgentDB 全量 ETL + reader/prompt 前 30 行
  --mode assembly  临时 runtime.json（dbchain / ocrcv）跑 --dry-run + 真实装配分支对拍
  --mode full      1+2+3 串跑 + 总结表
  --once-check     --once 启动风险静态评估（默认 SKIP，--allow-device 才真跑 --collect）
"""
from __future__ import annotations

import argparse
import dataclasses
import hashlib
import inspect
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import traceback

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

REPO_CONFIG = os.path.join(REPO_ROOT, "config", "runtime.json")
REPO_CHATLOG = os.path.join(REPO_ROOT, "workspace", "chatlogs", "chatlog.db")
SANDBOX_ROOT = os.path.abspath(
    os.environ.get("DBCHAIN_SMOKE_ROOT", "/tmp/dbchain_smoke"))

# CPU 纪律（2026-09-09 用户要求）：多 agent 并发时禁止打满 16 核。
# 本脚本自身 sched_setaffinity 自绑 + 所有子进程 taskset 前缀。
DEFAULT_CPU_PIN = os.environ.get("DBCHAIN_SMOKE_CPUS", "0-3")

# 装配清单期望（docs/DESIGN_DB_CHAIN.md §7.3；W1 改文案时只需改这两组常量）
DBCHAIN_MUST_HAVE = ("dbchain", "DbChainLoop")
DBCHAIN_MUST_NOT_HAVE = ("Scanner + NotifyWatcher", "InteractionLoop")
OCRCV_MUST_HAVE = ("Scanner + NotifyWatcher", "InteractionLoop")
OCRCV_MUST_NOT_HAVE = ("dbchain", "DbChainLoop")


# ================================================================ 结果载体
@dataclasses.dataclass
class StepResult:
    name: str
    ok: bool = False
    skipped: bool = False
    elapsed: float = 0.0
    metrics: dict = dataclasses.field(default_factory=dict)
    notes: list = dataclasses.field(default_factory=list)
    error: str = ""

    @property
    def status(self) -> str:
        if self.skipped:
            return "SKIP"
        return "PASS" if self.ok else "FAIL"

    def note(self, msg: str):
        self.notes.append(str(msg))
        return self

    def to_dict(self) -> dict:
        d = dataclasses.asdict(self)
        d["status"] = self.status
        return d


def parse_cpu_list(spec: str) -> set:
    """'0-3,6' → {0,1,2,3,6}；非法/空返回空集。"""
    cpus = set()
    for part in (spec or "").split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            lo, _, hi = part.partition("-")
            try:
                lo_i, hi_i = int(lo), int(hi)
            except ValueError:
                continue
            if 0 <= lo_i <= hi_i:
                cpus.update(range(lo_i, hi_i + 1))
        else:
            try:
                v = int(part)
            except ValueError:
                continue
            if v >= 0:
                cpus.add(v)
    return cpus


def cpu_pin_prefix(spec: str = DEFAULT_CPU_PIN) -> list:
    """子进程 CPU 绑定前缀：['taskset','-c','0-3']（taskset 不可用则空）。"""
    if not spec or not parse_cpu_list(spec):
        return []
    taskset = shutil.which("taskset")
    if not taskset:
        return []
    return [taskset, "-c", spec]


def apply_self_affinity(spec: str = DEFAULT_CPU_PIN) -> str:
    """本进程自绑 CPU（子进程默认继承；失败返回原因，不抛）。"""
    cpus = parse_cpu_list(spec)
    if not cpus:
        return "未指定"
    fn = getattr(os, "sched_setaffinity", None)
    if not callable(fn):
        return "平台不支持 sched_setaffinity"
    try:
        fn(0, cpus)
        return f"ok: {sorted(cpus)}"
    except Exception as e:  # noqa: BLE001
        return f"失败: {type(e).__name__}: {e}"


class SandboxViolation(RuntimeError):
    """写入路径逃出沙箱（铁律 1）。"""


def assert_sandbox(path, sandbox: str = SANDBOX_ROOT) -> str:
    """写入路径必须落在沙箱根内，否则抛 SandboxViolation。返回 realpath。"""
    root = os.path.realpath(os.path.abspath(sandbox))
    p = os.path.realpath(os.path.abspath(path))
    if p != root and not p.startswith(root + os.sep):
        raise SandboxViolation(
            f"拒绝在沙箱外写入：{p}（沙箱根 {root}）；"
            f"铁律：绝不写 workspace/、绝不改 config/runtime.json")
    return p


def sbox_paths(sandbox: str = SANDBOX_ROOT) -> dict:
    """沙箱内全部落点（集中定义，便于测试断言）。"""
    root = os.path.realpath(os.path.abspath(sandbox))
    return {
        "root": root,
        "wxdb": os.path.join(root, "wxdb"),
        "chatlog": os.path.join(root, "chatlog.db"),
        "agentdb": os.path.join(root, "agent.db"),
        "ws": os.path.join(root, "ws"),
        "cfg": os.path.join(root, "config"),
        "logs": os.path.join(root, "logs"),
        "result": os.path.join(root, "last_run.json"),
    }


def ensure_dirs(p: dict, sandbox: str):
    for key in ("wxdb", "ws", "cfg", "logs"):
        assert_sandbox(p[key], sandbox)
        os.makedirs(p[key], exist_ok=True)


# ================================================================ 纯函数（可单测）
def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _refuse_prod_write(path: str):
    """拒绝对仓库目录内任何路径写入（config/workspace 都算生产，铁律 1）。"""
    p = os.path.realpath(os.path.abspath(path))
    root = os.path.realpath(REPO_ROOT)
    if p == root or p.startswith(root + os.sep):
        raise SandboxViolation(
            f"拒绝写入仓库内路径（生产目录）：{p}；临时配置/产物必须落沙箱")


def build_tmp_config(src_path: str, mode: str, out_path: str) -> str:
    """复制 runtime.json 到沙箱并把 interaction_mode 改成 mode。

    - 源文件必须逐字节不变（写完复核 sha256，变了直接抛——铁律 1）
    - 其余键原样保留（值不做任何规整）
    """
    _refuse_prod_write(out_path)
    before = sha256_file(src_path)
    with open(src_path, encoding="utf-8") as f:
        cfg = json.load(f)
    cfg["interaction_mode"] = mode
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    after = sha256_file(src_path)
    if before != after:
        raise SandboxViolation(f"源配置被改动！{src_path} {before} -> {after}")
    with open(out_path, encoding="utf-8") as f:
        check = json.load(f)
    if check.get("interaction_mode") != mode:
        raise RuntimeError(f"临时配置改写失败：{out_path}")
    return out_path


def classify_manifest_lines(dbchain_lines, ocrcv_lines) -> dict:
    """两份装配清单 → 共有行 / 仅 dbchain 行 / 仅 ocrcv 行。"""
    d, o = list(dbchain_lines), list(ocrcv_lines)
    ds, os_ = set(d), set(o)
    return {
        "common": [ln for ln in d if ln in os_],
        "dbchain_only": [ln for ln in d if ln not in os_],
        "ocrcv_only": [ln for ln in o if ln not in ds],
    }


def _has(lines, needle: str) -> bool:
    return any(needle in ln for ln in lines)


def interaction_branch_lines(lines) -> list:
    """清单里「交互层真装配」才有的行（dry-run 的跳过行不算）。"""
    out = []
    for ln in lines:
        if "[dry-run 跳过]" in ln:
            continue
        if ln.startswith(("discovery:", "loop:", "dbchain:", "agentdb:")):
            out.append(ln)
    return out


def assembly_verdict(dbchain_lines, ocrcv_lines) -> tuple:
    """装配分支验收：返回 (ok, reasons[])。"""
    reasons = []
    for needle in DBCHAIN_MUST_HAVE:
        if not _has(dbchain_lines, needle):
            reasons.append(f"dbchain 清单缺 {needle!r}")
    for needle in DBCHAIN_MUST_NOT_HAVE:
        if _has(dbchain_lines, needle):
            reasons.append(f"dbchain 清单不该出现 {needle!r}")
    for needle in OCRCV_MUST_HAVE:
        if not _has(ocrcv_lines, needle):
            reasons.append(f"ocrcv 清单缺 {needle!r}")
    for needle in OCRCV_MUST_NOT_HAVE:
        if _has(ocrcv_lines, needle):
            reasons.append(f"ocrcv 清单不该出现 {needle!r}")
    return (not reasons), reasons


def parse_manifest(stdout: str) -> list:
    """从 `python -m src.main` 输出里抽出「════ 装配清单 ════」段落。"""
    out, inblock = [], False
    for ln in (stdout or "").splitlines():
        stripped = ln.strip()
        if "装配清单" in stripped:
            inblock = True
            continue
        if inblock and stripped and set(stripped) <= {"═", "="}:
            break
        if inblock and stripped:
            out.append(stripped)
    return out


def build_dry_run_cmd(python: str, config_path: str, workspace: str,
                      pin_prefix=None) -> list:
    """--dry-run 命令行：**必须**显式 --workspace 指向沙箱。

    不带 --workspace 会用仓库默认 workspace → message_log.connect 打开生产
    chatlog.db（铁律 1 违规），故此处强校验。
    pin_prefix：CPU 纪律前缀（taskset -c 0-3），默认自动取 cpu_pin_prefix()。
    """
    if pin_prefix is None:
        pin_prefix = cpu_pin_prefix()
    return list(pin_prefix) + [python, "-m", "src.main", "--dry-run",
                               "--config", config_path, "--workspace", workspace]


def assess_once_risk(allow_device: bool = False, gateway_running: bool = False,
                     collect: bool = False) -> dict:
    """--once 启动风险静态评估（读 src/main.py 的 --once 路径得出）。

    main.py:515 with_device = not args.dry_run → --once 必然初始化 WeChatTools
    （真连 adb 设备）；main.py:587 loop.run(once=True) → dbchain 走
    chain.py:120 tools.dev.wake_and_dim() / :136 restore_screen()（真机屏幕动作）；
    main.py:196-206 proxy 线程启动并接线 → ingest 拉到新消息即 LogUpdated →
    决策 → submit_bundle → 真发微信消息。故默认 SKIP。
    """
    if allow_device:
        return {
            "skip": False,
            "collect": True,
            "reasons": ["--allow-device 已显式授权：强制 --collect（不装配 proxy，"
                        "不可能发消息），workspace 指向沙箱，超时强杀"],
        }
    reasons = [
        "main.py:515 `with_device = not args.dry_run` → --once 会初始化 "
        "WeChatTools/DeviceCtl（真连 adb 设备）",
        "chain.py:120/136 DbChainLoop.run(once=True) 调 tools.dev.wake_and_dim() / "
        "restore_screen()（真机屏幕动作，与生产链路争屏幕）",
        "main.py:196-206 proxy 线程装配并接线 LogUpdated → ingest 若拉到新消息会走"
        "决策 → submit_bundle → 真发微信消息",
        "生产网关（python -m src.gateway）正在运行 → 设备/屏幕争夺风险",
    ] if gateway_running else [
        "main.py:515 `with_device = not args.dry_run` → --once 会初始化 "
        "WeChatTools/DeviceCtl（真连 adb 设备）",
        "chain.py:120/136 DbChainLoop.run(once=True) 调 tools.dev.wake_and_dim() / "
        "restore_screen()（真机屏幕动作）",
        "main.py:196-206 proxy 线程装配并接线 LogUpdated → ingest 若拉到新消息会走"
        "决策 → submit_bundle → 真发微信消息",
    ]
    return {"skip": True, "collect": bool(collect), "reasons": reasons}


def wiring_warnings(comp_dbchain, comp_ocrcv=None) -> list:
    """dbchain 装配的「联调告警」：只暴露未接线件，不判 FAIL（W1 半成品容忍）。"""
    warns = []
    comp_dbchain = comp_dbchain or {}
    db = comp_dbchain.get("dbchain") or {}
    # 2026-09-09 W11 接线后：决策层 reader 由 main._select_decision_reader 选出，
    # 结果放在 comp["decision_reader"]（契约探测通过才换，否则回落 session_reader）。
    if "agentdb_reader" in comp_dbchain:
        chosen = comp_dbchain.get("decision_reader")
        if chosen is None:
            # 本脚本只直调 _assemble_interaction（决策接线段在 assemble 里），
            # 所以这里用源码静态兜底：main.py 是否已按 dbchain 选 reader。
            try:
                _main_src = open(os.path.join(
                    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    "src", "main.py"), encoding="utf-8").read()
            except OSError:
                _main_src = ""
            if "_select_decision_reader" not in _main_src or \
                    "reader=decision_reader" not in _main_src:
                warns.append(
                    "决策层 reader 未接线（源码无 _select_decision_reader/"
                    "reader=decision_reader）——proxy 会读到空上下文")
        elif chosen is not comp_dbchain.get("agentdb_reader"):
            warns.append(
                "决策层上下文源不是 AgentDBReader（契约探测未通过或回退）"
                "——dbchain 下 ingest 只写 AgentDB，proxy 会读到空上下文")
    if "agentdb" not in db:
        warns.append("comp['dbchain']['agentdb'] 缺失（唯一事实源没进装配）")
    if "locator" not in db:
        warns.append("引用定位 locator 未接线（locate.AgentDBLocator 缺失）"
                     "——BundleSender 回落旧 OCR 定位")
    if "fetcher" not in db:
        warns.append("图片 fetcher 未接线（大图获取不可用）")
    if "loop" not in comp_dbchain:
        warns.append("DbChainLoop 未装配")
    return warns


def render_summary(results, title: str = "dbchain 冒烟总结") -> str:
    """总结表：每步 PASS/FAIL/SKIP + 耗时 + 关键数字。"""
    lines = [f"════ {title} ════"]
    width = max([len(r.name) for r in results] + [4])
    for r in results:
        metrics = " ".join(f"{k}={v}" for k, v in (r.metrics or {}).items())
        if len(metrics) > 96:
            metrics = metrics[:93] + "..."
        lines.append(f"  [{r.status}] {r.name:<{width}} "
                     f"{r.elapsed:7.2f}s  {metrics}")
    bad = [r.name for r in results if not r.ok and not r.skipped]
    ok_n = sum(1 for r in results if r.ok and not r.skipped)
    skip_n = sum(1 for r in results if r.skipped)
    lines.append(f"  ---- 合计 {len(results)} 步：PASS {ok_n} / "
                 f"FAIL {len(bad)} / SKIP {skip_n}"
                 + (f"（FAIL: {', '.join(bad)}）" if bad else ""))
    lines.append("══════════════════════════")
    return "\n".join(lines)


# ================================================================ 小工具
def _p(msg: str = ""):
    print(msg, flush=True)


def _try_import(module: str, *names):
    """try-import：返回 (mod, {name: obj|None}, err)。容忍 W1 挪文件/改名。"""
    try:
        mod = __import__(module, fromlist=["*"])
    except Exception as e:  # noqa: BLE001
        return None, {n: None for n in names}, f"{type(e).__name__}: {e}"
    return mod, {n: getattr(mod, n, None) for n in names}, ""


def _construct(cls, **kwargs):
    """按 __init__ 签名过滤 kwargs 后构造（W1 增删参数时不崩）。"""
    try:
        params = inspect.signature(cls.__init__).parameters
        if any(p.kind == inspect.Parameter.VAR_KEYWORD
               for p in params.values()):
            return cls(**kwargs)
        kw = {k: v for k, v in kwargs.items() if k in params}
    except (TypeError, ValueError):
        kw = kwargs
    return cls(**kw)


def _call(fn, *args, **kwargs):
    """调用并容忍多余关键字被拒（W1 接口漂移兜底）。"""
    try:
        return fn(*args, **kwargs)
    except TypeError:
        if kwargs:
            return fn(*args)
        raise


def _repo_runtime() -> dict:
    """只读加载仓库 runtime.json（绝不写回）。"""
    try:
        with open(REPO_CONFIG, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {}


def find_adb(explicit: str = "") -> str:
    """定位可用的 adb：显式 > 仓库 tools/platform-tools > PATH > device_ctl。"""
    cands = [explicit] if explicit else []
    cands.append(os.path.join(REPO_ROOT, "tools", "platform-tools", "adb"))
    cands.append(shutil.which("adb") or "")
    try:
        from src.interaction.ports.android.device import device_ctl
        cands.append(getattr(device_ctl, "ADB_PATH", ""))
    except Exception:  # noqa: BLE001
        pass
    for c in cands:
        if not c or not os.path.exists(c):
            continue
        try:
            r = subprocess.run([c, "version"], capture_output=True, timeout=15)
            if r.returncode == 0:
                return c
        except Exception:  # noqa: BLE001
            continue
    raise RuntimeError("未找到可用 adb（试过 --adb / 仓库 tools / PATH / device_ctl）")


def find_serial(explicit: str = "") -> str:
    if explicit:
        return explicit
    try:
        from src.interaction.ports.android.device import device_ctl
        if getattr(device_ctl, "SERIAL", ""):
            return device_ctl.SERIAL
    except Exception:  # noqa: BLE001
        pass
    try:
        adb = find_adb()
        out = subprocess.run([adb, "devices"], capture_output=True,
                             text=True, timeout=15).stdout
        for ln in out.splitlines()[1:]:
            parts = ln.split()
            if len(parts) >= 2 and parts[1] == "device":
                return parts[0]
    except Exception:  # noqa: BLE001
        pass
    return ""


def make_mirror(args, work_dir: str):
    """构造 WxMirror（签名过滤 + 键/账号目录/间隔从 runtime.json 只读取默认）。"""
    assert_sandbox(work_dir, args.sandbox)
    os.makedirs(work_dir, exist_ok=True)
    mod, objs, err = _try_import("src.interaction.dbchain.mirror", "WxMirror")
    if objs.get("WxMirror") is None:
        raise RuntimeError(f"无法导入 WxMirror（W1 接口变化？）：{err}")
    rt = _repo_runtime()
    key = args.wx_key or rt.get("dbchain_wx_key") or \
        getattr(mod, "DEFAULT_KEY", "YOUR_WECHAT_DB_KEY")
    acct = args.acct_dir or rt.get("dbchain_account_dir") or \
        getattr(mod, "DEFAULT_ACCOUNT_DIR", "")
    poll = tuple(rt.get("dbchain_poll_interval") or (1.0, 2.0))
    m = _construct(objs["WxMirror"], adb_path=args.adb or find_adb(),
                   serial=args.serial or find_serial(),
                   key=key, acct_dir=acct, work_dir=work_dir,
                   poll_interval=poll)
    return m, mod


def mirror_sidecar_path(work_dir: str) -> str:
    """冒烟脚本自己的镜像附加信息（WxMirror 只落 lastMsgId，salt/device_db/key
    都在内存里——进程重启后无法续用镜像，见联调问题清单）。"""
    return os.path.join(work_dir, "smoke_attach.json")


def save_mirror_sidecar(m, work_dir: str, sandbox: str = SANDBOX_ROOT):
    """把 device_db + salt 落到沙箱 sidecar（不含密钥，key 由本地密文重推）。"""
    path = mirror_sidecar_path(work_dir)
    assert_sandbox(path, sandbox)
    data = {"device_db": getattr(m, "_device_db", "") or "",
            "salt": list(getattr(m, "_salt", None) or []),
            "saved_ts": time.time()}
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, json.dumps(data).encode("utf-8"))
    finally:
        os.close(fd)
    return path


def attach_mirror(m, work_dir: str, mirror_mod, sandbox: str = SANDBOX_ROOT):
    """复用既有镜像：从本地密文重推 key + sidecar 恢复 device_db/salt。

    返回 (ok, 说明)。ok=False 时调用方应 initial_sync()（真机只读全量拉取）。
    """
    side = mirror_sidecar_path(work_dir)
    if not os.path.exists(side):
        return False, "无 sidecar（首次运行或非本脚本产物）"
    try:
        with open(side, encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:  # noqa: BLE001
        return False, f"sidecar 不可读：{e}"
    enc = os.path.join(work_dir, "EnMicroMsg.db")
    if not os.path.exists(enc):
        return False, "缺 EnMicroMsg.db 密文副本，无法重推 key"
    derive = getattr(mirror_mod, "derive_key", None)
    if not callable(derive):
        return False, "mirror.derive_key 缺失（W1 接口变化）"
    with open(enc, "rb") as f:
        salt16 = f.read(16)
    m._key = derive(getattr(m, "key_passphrase", "") or "", salt16)
    dev = data.get("device_db") or ""
    if not dev:
        try:
            dev = m.device.find_db(getattr(m, "acct_dir", ""))
        except Exception as e:  # noqa: BLE001
            return False, f"device_db 缺失且设备探测失败：{e}"
    m._device_db = dev
    salt = data.get("salt") or []
    m._salt = tuple(salt) if len(salt) == 2 else None
    m._load_state()
    # 新 mirror（2026-09-09 双水位）：_load_state 只填 committed_msg_id，
    # 读取游标 last_msg_id 必须显式对齐——否则 poll_once 从 0 重放全库。
    committed = getattr(m, "committed_msg_id", None)
    if committed is not None:
        m.last_msg_id = int(committed)
    return True, (f"复用镜像：device_db={dev} salt={str(m._salt)[:24]} "
                  f"committed={getattr(m, 'committed_msg_id', '-')} "
                  f"read_cursor={getattr(m, 'last_msg_id', 0)}")


def _ro_query(db_path: str, sql: str, args=()):
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def _count_rows(db_path: str, table: str) -> int:
    try:
        return int(_ro_query(db_path, f"SELECT COUNT(*) FROM {table}")[0][0])
    except Exception:  # noqa: BLE001
        return -1


def quick_check_ok(mirror) -> bool:
    """优先用 mirror 私有方法（W1 可能改名），退回直接 ro 查询。"""
    fn = getattr(mirror, "_quick_check_ok", None) or \
        getattr(mirror, "quick_check_ok", None)
    if callable(fn):
        try:
            return bool(fn())
        except Exception:  # noqa: BLE001
            pass
    try:
        return _ro_query(mirror.mirror_path, "PRAGMA quick_check(1)")[0][0] == "ok"
    except Exception:  # noqa: BLE001
        return False


def _proc_cmdlines() -> list:
    out = []
    try:
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            try:
                with open(f"/proc/{name}/cmdline", "rb") as f:
                    out.append(f.read().decode("utf-8", "replace"))
            except OSError:
                continue
    except OSError:
        pass
    return out


def proc_running(needles) -> list:
    hits = []
    for cmd in _proc_cmdlines():
        if any(n in cmd for n in needles):
            hits.append(cmd.replace("\x00", " ").strip())
    return hits


# ================================================================ 装配期哑端口
class _Any:
    """任意属性/调用都返回自身——装配期只满足构造，绝不触真机。"""

    def __getattr__(self, name):
        return _Any()

    def __call__(self, *a, **k):
        return _Any()


class StubTools:
    """哑 WeChatTools：仅满足 _assemble_interaction 构造期属性访问。"""

    def __getattr__(self, name):
        return _Any()


def _require(cond, msg: str):
    if not cond:
        raise AssertionError(msg)


def _stat_get(stats, *keys, default=0):
    """容忍 W1 改 stats 键名/返回对象。"""
    for k in keys:
        if isinstance(stats, dict) and k in stats:
            return stats[k]
        v = getattr(stats, k, None)
        if v is not None:
            return v
    return default


# ================================================================ 模式 1：mirror
def mode_mirror(args, res: StepResult):
    p = sbox_paths(args.sandbox)
    _p(f"[mirror] 沙箱 {p['root']} | adb {args.adb or '(自动)'} | "
       f"serial {args.serial or '(自动)'}")
    m, _mod = make_mirror(args, p["wxdb"])
    if os.path.exists(os.path.join(p["wxdb"], "mirror.db")):
        _ok, _why = attach_mirror(m, p["wxdb"], _mod, args.sandbox)
        _p(f"[mirror] {_why}")
    t = time.time()
    rebuilt = m.initial_sync()      # 新 mirror 返回 bool；force=False 时只恢复游标
    init_s = time.time() - t
    _p(f"  initial_sync rebuilt={rebuilt} committed="
       f"{getattr(m, 'committed_msg_id', '-')} "
       f"read_cursor={getattr(m, 'last_msg_id', '-')}")
    save_mirror_sidecar(m, p["wxdb"], args.sandbox)
    mirror_path = getattr(m, "mirror_path",
                         os.path.join(p["wxdb"], "mirror.db"))
    _require(os.path.exists(mirror_path), f"镜像未生成：{mirror_path}")
    qc1 = quick_check_ok(m)
    mb = os.path.getsize(mirror_path) / 1048576.0
    rows = _count_rows(mirror_path, "message")
    contacts = _count_rows(mirror_path, "rcontact")
    cursor0 = int(getattr(m, "last_msg_id", 0) or 0)
    _p(f"  initial_sync: {init_s:.1f}s 镜像 {mb:.1f}MB / {rows} 条消息 / "
       f"{contacts} 联系人 / 游标 {cursor0} / quick_check={'ok' if qc1 else 'FAIL'}")

    polls, inc_total, monotonic = [], 0, True
    prev = cursor0
    for i in range(max(1, args.polls)):
        t = time.time()
        msgs = m.poll_once() or []
        dt = time.time() - t
        cur = int(getattr(m, "last_msg_id", 0) or 0)
        if cur < prev:
            monotonic = False
        prev = cur
        inc_total += len(msgs)
        salt = str(getattr(m, "_salt", None) or "")
        polls.append({"round": i + 1, "rows": len(msgs),
                      "elapsed": round(dt, 3), "cursor": cur,
                      "salt": salt[:10]})
        committed = None
        if msgs:
            # 新 mirror 双水位：poll_once 不落盘，投递确认后才 commit
            committed = commit_mirror(m, max(d["msgId"] for d in msgs))
        _p(f"  poll #{i + 1}: 增量 {len(msgs)} 条 / {dt:.2f}s / 游标 {cur}"
           + (f" / salt {salt[:10]}" if salt else "")
           + (f" / commit={committed}" if committed is not None else ""))
        save_mirror_sidecar(m, p["wxdb"], args.sandbox)
        time.sleep(max(0.2, args.poll_gap))

    qc2 = quick_check_ok(m)
    state_path = getattr(m, "state_path", os.path.join(p["wxdb"], "state.json"))
    _require(qc1 and qc2, f"quick_check 失败（init={qc1}, after_polls={qc2}）")
    _require(rows > 0, "镜像 message 表 0 行（拉取/解密异常）")
    _require(monotonic, f"游标回退：{polls}")
    _require(os.path.exists(state_path), f"state.json 未落盘：{state_path}")
    slow = [q for q in polls if q["elapsed"] > args.poll_timeout]
    _require(not slow, f"poll_once 超时（>{args.poll_timeout}s）：{slow}")

    _, cmods, _ = _try_import("src.interaction.dbchain.chain", "DbChainLoop")
    _, imods, _ = _try_import("src.interaction.dbchain.ingest", "DbchainIngest")
    contract_warns = mirror_contract_check(
        m, {"chain.py": cmods.get("DbChainLoop"), "ingest.py": imods.get("DbchainIngest")})

    res.ok = True
    res.metrics = {
        "镜像MB": round(mb, 1), "消息条数": rows, "联系人": contacts,
        "游标": prev, "增量条数": inc_total,
        "committed": getattr(m, "committed_msg_id", "-"),
        "init_s": round(init_s, 1),
        "poll_s": round(sum(q["elapsed"] for q in polls), 2),
        "quick_check": "ok",
    }
    res.note(f"{len(polls)} 次 poll 明细：{polls}")
    if len({q.get("salt") for q in polls}) > 1:
        res.note("观测到 WAL salt 变化（微信 checkpoint）——mirror 走全量重同步分支")
    if inc_total == 0:
        res.note("本轮无新增消息（游标已到 max(msgId)）——WAL 轮询链路本身正常，"
                 "等真机来消息即出增量")
    for w in contract_warns:
        res.note("告警: " + w)
    return res


# ================================================================ 模式 2：ingest
def ensure_chatlog_copy(args, p: dict) -> tuple:
    """沙箱 chatlog 副本：从生产库只读 backup（不改生产库）。"""
    dst = p["chatlog"]
    assert_sandbox(dst, args.sandbox)
    if os.path.exists(dst) and not args.fresh_chatlog:
        return dst, "reuse"
    if os.path.exists(dst):
        os.unlink(dst)
    src = args.chatlog_src or REPO_CHATLOG
    if os.path.exists(src):
        s = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=15)
        d = sqlite3.connect(dst)
        try:
            s.backup(d)
        finally:
            d.close()
            s.close()
        return dst, f"backup<-{src}"
    from src.interaction.msglog import message_log
    message_log.connect(dst).close()
    return dst, "fresh-empty（生产 chatlog 不存在）"


def _chatlog_counts(conn) -> dict:
    out = {}
    for t in ("sessions", "messages", "dbchain_msgs", "wxid_map"):
        try:
            out[t] = int(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])
        except Exception:  # noqa: BLE001
            out[t] = -1
    try:
        out["src_dbchain"] = int(conn.execute(
            "SELECT COUNT(*) FROM messages WHERE source='dbchain'").fetchone()[0])
    except Exception:  # noqa: BLE001
        out["src_dbchain"] = -1
    return out


def _ensure_mirror(args, p: dict):
    """拿到可用镜像：能复用就复用（sidecar 恢复），否则只读全量 initial_sync。"""
    mirror_path = os.path.join(p["wxdb"], "mirror.db")
    m, mod = make_mirror(args, p["wxdb"])
    if os.path.exists(mirror_path):
        ok, why = attach_mirror(m, p["wxdb"], mod, args.sandbox)
        _p(f"[mirror] {why}")
        if ok:
            return m, mirror_path
    _p("[mirror] 无可用镜像 → 跑一次 initial_sync（设备只读）")
    m.initial_sync()
    save_mirror_sidecar(m, p["wxdb"], args.sandbox)
    return m, mirror_path


def commit_mirror(mirror, upto_msg_id):
    """投递确认：mirror 双水位契约要求下游在落库成功后调 commit_cursor()。

    返回 True=本次推进写盘 / False=无需或拒绝 / None=该 mirror 无此接口（旧版）。
    """
    fn = getattr(mirror, "commit_cursor", None)
    if not callable(fn):
        return None
    try:
        return bool(fn(int(upto_msg_id)))
    except Exception:  # noqa: BLE001
        return False


def commit_contract_warnings(mirror_has_commit: bool,
                            callers_mention_commit: bool,
                            caller_names: str = "ingest.py/chain.py") -> list:
    """mirror 双水位契约的接线检查（纯函数，便于单测）。"""
    if mirror_has_commit and not callers_mention_commit:
        return [f"mirror 双水位契约未接线：WxMirror.poll_once 只推内存读取游标、"
                f"不写 state.json，需下游调 commit_cursor()，但 {caller_names} "
                f"都没有调用 → 稳态运行中持久化游标不推进，"
                f"仅 DbChainLoop finally 的 close() 兜底 flush"
                f"（会把失败批次也当已投递）"]
    return []


def module_source_mentions(module, needle: str) -> bool:
    """模块源码里是否出现某标识符（W1 接线检查用）。"""
    path = getattr(module, "__file__", "") or ""
    try:
        with open(path, encoding="utf-8") as f:
            return needle in f.read()
    except OSError:
        return False


def mirror_contract_check(mirror, modules) -> list:
    """运行期契约检查：mirror 有 commit_cursor 但下游没接线 → 告警。"""
    has = callable(getattr(mirror, "commit_cursor", None))
    names = ", ".join(sorted(m for m in modules if m))
    mentioned = any(module_source_mentions(mod, "commit_cursor")
                    for mod in modules.values() if mod is not None)
    return commit_contract_warnings(has, mentioned, names or "下游")


def force_rewind(mirror, rewind: int) -> tuple:
    """回退镜像游标制造确定性增量（只改沙箱 state.json，不触设备）。"""
    cur = int(getattr(mirror, "last_msg_id", 0) or 0)
    target = max(0, cur - max(0, int(rewind)))
    mirror.last_msg_id = target
    if hasattr(mirror, "_save_state"):
        mirror._save_state()
    return cur, target


class _MirrorReplay:
    """离线回放 shim：设备无 WAL 时（按 W8 语义 poll_once 恒返回 []），
    从镜像库直接取最近 N 行喂给 ingest，用于验证摄入路径本身。

    只用于沙箱联调：不触设备、不写微信侧；commit_* 转发给真 mirror。
    """

    def __init__(self, inner, rows):
        self._inner = inner
        self._rows = list(rows)
        self.last_msg_id = max([int(r.get("msgId") or 0) for r in self._rows]
                               or [0])

    def poll_once(self):
        rows, self._rows = self._rows, []
        return rows

    def commit_cursor(self, *a, **k):
        fn = getattr(self._inner, "commit_cursor", None)
        return fn(*a, **k) if callable(fn) else True

    def commit_watermark(self, *a, **k):
        fn = getattr(self._inner, "commit_watermark", None)
        return fn(*a, **k) if callable(fn) else None

    def __getattr__(self, name):
        return getattr(self._inner, name)


def mirror_replay_rows(mirror, limit=20):
    """从镜像库取最近 limit 行（微信 message 表结构）。"""
    import sqlite3 as _sq
    path = getattr(mirror, "mirror_path", "")
    if not path or not os.path.exists(path):
        return []
    try:
        c = _sq.connect(f"file:{path}?mode=ro", uri=True)
        cols = ("msgId", "msgSvrId", "type", "isSend", "createTime",
                "talker", "content", "imgPath")
        rows = c.execute(
            f"SELECT {','.join(cols)} FROM message"
            " ORDER BY msgId DESC LIMIT ?", (int(limit),)).fetchall()
        c.close()
    except Exception:  # noqa: BLE001
        return []
    return [dict(zip(cols, r)) for r in reversed(rows)]


def _build_agentdb_for_ingest(args, p: dict):
    """ingest 模式专属 AgentDB（沙箱内；默认每次重建 → 写入行数可精确断言）。"""
    _, aobjs, aerr = _try_import("src.interaction.dbchain.agentdb", "AgentDB")
    if aobjs.get("AgentDB") is None:
        return None, "", f"AgentDB 不可用：{aerr}"
    path = os.path.join(p["root"], "agent_ingest.db")
    assert_sandbox(path, args.sandbox)
    if os.path.exists(path) and not args.keep_ingest_db:
        os.unlink(path)
    return aobjs["AgentDB"](path), path, ""


def _agent_rows(path: str) -> int:
    if not path or not os.path.exists(path):
        return -1
    return _count_rows(path, "messages")


def mode_ingest(args, res: StepResult):
    p = sbox_paths(args.sandbox)
    m, mirror_path = _ensure_mirror(args, p)
    chatlog, src_note = ensure_chatlog_copy(args, p)
    _p(f"[ingest] 沙箱 chatlog: {chatlog} ({src_note})")

    from src.interaction.msglog import message_log
    conn = message_log.connect(chatlog)

    _, iobjs, ierr = _try_import("src.interaction.dbchain.identity", "IdentityBook")
    _require(iobjs.get("IdentityBook") is not None,
             f"IdentityBook 导入失败（W1 接口变化？）：{ierr}")
    identity = iobjs["IdentityBook"]().load(mirror_path)
    _, gobjs, gerr = _try_import("src.interaction.dbchain.ingest", "DbchainIngest")
    _require(gobjs.get("DbchainIngest") is not None,
             f"DbchainIngest 导入失败（W1 接口变化？）：{gerr}")
    Cls = gobjs["DbchainIngest"]

    agentdb, agent_path, agent_err = _build_agentdb_for_ingest(args, p)
    if agentdb is not None:
        agentdb.sync_identity(identity)
        _p(f"[ingest] 专属 AgentDB: {agent_path}")
    else:
        _p(f"[ingest] AgentDB 不可用（{agent_err}）→ 只测 chatlog 兼容路径")

    events = []

    def _cb(*a, **kw):
        events.append({"args": [str(x) for x in a],
                       "kwargs": {k: str(v) for k, v in kw.items()},
                       "ts": time.time()})

    rt = _repo_runtime()
    owner = args.owner_nick or rt.get("owner_nick", "")

    # 生产形态（main.py:348 agentdb=）优先；P1 老形态（conn=）兜底
    shape, errs = "", []
    try:
        ing = _construct(Cls, mirror=m, identity=identity, agentdb=agentdb,
                         conn=conn, chatlog_conn=conn, owner_nick=owner,
                         ignore_official=False, on_log_updated=_cb)
        shape = ("agentdb+chatlog 双写"
                 if getattr(ing, "chatlog_conn", None) is not None
                 else "agentdb-only（生产形态）")
    except Exception as e:  # noqa: BLE001
        errs.append(f"agentdb 形态: {type(e).__name__}: {e}")
        try:
            ing = _construct(Cls, mirror=m, identity=identity, conn=conn,
                             owner_nick=owner, ignore_official=True,
                             on_log_updated=_cb)
            shape = "P1 chatlog-only 兜底"
        except Exception as e2:  # noqa: BLE001
            errs.append(f"chatlog 形态: {type(e2).__name__}: {e2}")
            raise RuntimeError("DbchainIngest 两种形态都构造失败（W1 接口变化？）："
                               + " | ".join(errs))
    if getattr(ing, "on_log_updated", None) is None and \
            hasattr(ing, "set_on_log_updated"):
        ing.set_on_log_updated(_cb)
    _p(f"[ingest] 摄入器形态: {shape}")

    before_chat = _chatlog_counts(conn)
    before_agent = _agent_rows(agent_path)
    t = time.time()
    stats = ing.poll_once()
    dt = time.time() - t
    polled = int(_stat_get(stats, "polled", "fetched", "rows"))
    inserted = int(_stat_get(stats, "inserted", "written", "rows_written"))

    forced = False
    if inserted == 0 and args.rewind > 0:
        cur, target = force_rewind(m, args.rewind)
        _p(f"[ingest] 本轮无新增（polled={polled}）→ 回退游标 {cur} → {target} "
           f"制造确定性增量（只改沙箱 state.json）")
        events.clear()
        t = time.time()
        stats = ing.poll_once()
        dt = time.time() - t
        polled = int(_stat_get(stats, "polled", "fetched", "rows"))
        inserted = int(_stat_get(stats, "inserted", "written", "rows_written"))
        forced = True

    if polled == 0 and forced:
        # W8 语义：设备无 WAL 时 poll_once 按设计恒返回 []（无新消息）。
        # 用镜像最近 N 行离线回放，验证 ingest → AgentDB 路径本身。
        rows = mirror_replay_rows(m, limit=max(5, int(args.rewind)))
        if rows:
            _p(f"[ingest] 设备无 WAL（按设计无增量）→ 离线回放镜像最近 "
               f"{len(rows)} 行验证摄入路径")
            replay = _MirrorReplay(m, rows)
            ing = _new_ingest(replay) if "_new_ingest" in globals() else ing
            try:
                ing.mirror = replay
            except Exception:  # noqa: BLE001
                pass
            events.clear()
            t = time.time()
            stats = ing.poll_once()
            dt = time.time() - t
            polled = int(_stat_get(stats, "polled", "fetched", "rows"))
            inserted = int(_stat_get(stats, "inserted", "written",
                                     "rows_written"))

    after_chat = _chatlog_counts(conn)
    after_agent = _agent_rows(agent_path)
    chat_delta = (after_chat["dbchain_msgs"] - before_chat["dbchain_msgs"]
                  if before_chat["dbchain_msgs"] >= 0
                  and after_chat["dbchain_msgs"] >= 0 else None)
    agent_delta = (after_agent - before_agent
                   if before_agent >= 0 and after_agent >= 0 else None)
    chatlog_inserted = _stat_get(stats, "chatlog_inserted", default=None)

    _p(f"  poll_once: polled={polled} inserted(AgentDB)={inserted} "
       f"chatlog_inserted={chatlog_inserted} {dt:.2f}s "
       f"callbacks={len(events)} forced_rewind={forced}")
    _p(f"  AgentDB messages 增量={agent_delta}  chatlog.dbchain_msgs 增量={chat_delta}")
    sessions_stat = _stat_get(stats, "sessions", default=[]) or []
    for s in sessions_stat:
        if isinstance(s, dict):
            _p(f"    - talker={s.get('talker')} session={s.get('session')} "
               f"is_new={s.get('is_new')} inserted={s.get('inserted')} "
               f"version={s.get('version')} mention={s.get('mention_hint')}")
        else:
            _p(f"    - {s}")

    # ---- 断言
    _require(inserted > 0 or (agent_delta or 0) > 0 or (chat_delta or 0) > 0,
             f"未写入任何行（polled={polled}, forced={forced}）")
    if agent_delta is not None and agentdb is not None:
        _require(agent_delta == inserted,
                 f"AgentDB messages 增量 {agent_delta} != stats.inserted {inserted}")
    if chat_delta is not None and getattr(ing, "chatlog_conn", None) is not None:
        if chatlog_inserted is not None:
            _require(chat_delta == int(chatlog_inserted),
                     f"chatlog 增量 {chat_delta} != stats.chatlog_inserted "
                     f"{chatlog_inserted}")
    _require(len(events) >= 1, f"LogUpdated 回调未触发（inserted={inserted}）")
    _require(all(e["args"] and e["args"][0] for e in events),
             "LogUpdated 回调首参为空（talker 契约破）")
    if sessions_stat:
        _require(len(events) == len(sessions_stat),
                 f"回调数 {len(events)} != stats.sessions {len(sessions_stat)}")

    # 水位/版本链路：新版 version=AgentDB sessions.msg_cursor，老版=sync_version
    version = 0
    for s in sessions_stat:
        if isinstance(s, dict):
            version = max(version, int(s.get("version") or 0))
    if version <= 0 and agent_path and os.path.exists(agent_path):
        try:
            version = int(_ro_query(agent_path,
                "SELECT COALESCE(MAX(msg_cursor),0) FROM sessions")[0][0])
        except Exception:  # noqa: BLE001
            pass
    if version <= 0:
        try:
            version = int(conn.execute(
                "SELECT COALESCE(MAX(sync_version),0) FROM sessions").fetchone()[0])
        except Exception:  # noqa: BLE001
            version = 0
    _require(version > 0, "水位/版本号未推进（AgentDB msg_cursor 与 "
                          "chatlog sync_version 都为 0）")

    # ---- 投递确认（新 mirror 双水位契约）：落库成功才提交水位
    committed = None
    if polled:
        # poll_once 已把读取游标推到本批最大 msgId（新 mirror 语义），据此提交
        max_id = int(getattr(m, "last_msg_id", 0) or 0)
        committed = commit_mirror(m, max_id) if max_id else None
        _p(f"  投递确认 commit_cursor({max_id}) -> {committed}")
    _, cmods, _ = _try_import("src.interaction.dbchain.chain", "DbChainLoop")
    contract_warns = mirror_contract_check(
        m, {"chain.py": cmods.get("DbChainLoop"), "ingest.py": Cls})
    for w in contract_warns:
        _p("    ! " + w)

    res.ok = True
    res.metrics = {
        "committed": getattr(m, "committed_msg_id", "-"),
        "polled": polled, "AgentDB写入": inserted,
        "chatlog写入": chatlog_inserted if chatlog_inserted is not None else "-",
        "回调数": len(events), "forced": int(forced),
        "水位": version, "耗时s": round(dt, 2),
    }
    res.note(f"摄入器形态：{shape}；chatlog 副本来源：{src_note}")
    for w in contract_warns:
        res.note("告警: " + w)
    return res


# ================================================================ 模式 3：agentdb
def etl_agentdb(db, mirror_path: str, identity, limit_talkers: int = 0,
                progress=None) -> dict:
    """镜像 → AgentDB 全量 ETL（等价 scripts/agentdb_full_etl.py 核心，注入 db）。"""
    from src.interaction.dbchain.normalize import normalize_row
    stats = {"talkers": 0, "inserted": 0, "skipped": 0}
    stats["identity"] = db.sync_identity(identity)
    talkers = [r[0] for r in _ro_query(
        mirror_path, "SELECT talker FROM message GROUP BY talker"
                     " ORDER BY count(*) DESC")]
    if limit_talkers:
        talkers = talkers[:limit_talkers]
    for i, tk in enumerate(talkers):
        rows = [normalize_row(*r) for r in _ro_query(
            mirror_path,
            "SELECT msgId,msgSvrId,type,isSend,createTime,talker,content,imgPath"
            " FROM message WHERE talker=? ORDER BY msgId", (tk,))]
        batch = getattr(db, "transform_batch", None)
        if callable(batch):
            st = _call(batch, tk, rows, identity=identity)
        else:  # W1 可能只留 transform_row
            st = {"inserted": 0, "skipped": 0}
            for n in rows:
                rid = _call(db.transform_row, tk, n, identity=identity)
                if rid is None:
                    st["skipped"] += 1
                else:
                    st["inserted"] += 1
        stats["talkers"] += 1
        stats["inserted"] += int(st.get("inserted", 0) or 0)
        stats["skipped"] += int(st.get("skipped", 0) or 0)
        if progress and ((i + 1) % 10 == 0 or i + 1 == len(talkers)):
            progress(i + 1, len(talkers), tk, st)
    return stats


def mode_agentdb(args, res: StepResult):
    p = sbox_paths(args.sandbox)
    m, mirror_path = _ensure_mirror(args, p)
    _, iobjs, ierr = _try_import("src.interaction.dbchain.identity", "IdentityBook")
    _require(iobjs.get("IdentityBook") is not None,
             f"IdentityBook 导入失败：{ierr}")
    identity = iobjs["IdentityBook"]().load(mirror_path)
    _, aobjs, aerr = _try_import("src.interaction.dbchain.agentdb", "AgentDB")
    _require(aobjs.get("AgentDB") is not None,
             f"AgentDB 导入失败（W1 接口变化？）：{aerr}")
    _, robjs, rerr = _try_import("src.interaction.dbchain.reader", "AgentDBReader")
    _, pobjs, perr = _try_import("src.interaction.dbchain.prompt_fmt",
                                 "format_history", "format_attachments")
    _require(pobjs.get("format_history") is not None,
             f"prompt_fmt.format_history 导入失败（W1 接口变化？）：{perr}")

    agent_path = p["agentdb"]
    assert_sandbox(agent_path, args.sandbox)
    if args.fresh_agentdb and os.path.exists(agent_path):
        os.unlink(agent_path)
    db = aobjs["AgentDB"](agent_path)
    t = time.time()
    stats = etl_agentdb(
        db, mirror_path, identity, limit_talkers=args.limit_talkers,
        progress=lambda i, n, tk, st: _p(f"  [{i}/{n}] {tk}: +{st.get('inserted')}"))
    etl_s = time.time() - t
    counts = db.stats() if hasattr(db, "stats") else {}
    _p(f"  ETL: {etl_s:.1f}s 会话 {stats['talkers']} 写入 {stats['inserted']} "
       f"跳过 {stats['skipped']} | AgentDB {counts}")

    talker = ""
    try:
        talker = _ro_query(agent_path,
                           "SELECT talker FROM messages GROUP BY talker"
                           " ORDER BY count(*) DESC LIMIT 1")[0][0]
    except Exception:  # noqa: BLE001
        pass
    _require(talker, "AgentDB 没有 messages 行，无法取 prompt 片段")

    _require(robjs.get("AgentDBReader") is not None,
             f"AgentDBReader 导入失败（W1 接口变化？）：{rerr}")
    reader = robjs["AgentDBReader"](lambda: agent_path)
    name = ""
    rows = []
    try:
        name = reader.get_display_name(talker)
        rows = reader.get_context(talker, args.prompt_rows)
    except Exception as e:  # noqa: BLE001
        raise AssertionError(f"reader.get_context 失败（W1 接口变化？）：{e}")
    prompt = _call(pobjs["format_history"], rows, name, talker,
                   max_rows=args.prompt_rows) or ""
    att = ""
    if callable(pobjs.get("format_attachments")):
        try:
            att = pobjs["format_attachments"](rows) or ""
        except Exception as e:  # noqa: BLE001
            att = f"[附件渲染失败 {type(e).__name__}: {e}]"
    full = prompt + (("\n" + att) if att else "")
    lines = full.splitlines()
    _p(f"  ---- 真实 prompt 片段（talker={talker} name={name!r} "
       f"rows={len(rows)} 共 {len(lines)} 行，前 {args.prompt_lines} 行）----")
    for ln in lines[:args.prompt_lines]:
        _p("  | " + ln)
    _p("  ---------------------------------------------------------------")

    _require(int(stats["inserted"]) > 0, "ETL 未写入任何消息")
    _require(counts.get("messages", 0) > 0, f"AgentDB messages 为 0：{counts}")
    _require(lines and lines[0].startswith("[会话:"),
             f"prompt 首行不是会话头：{lines[:1]}")
    _require(any(ln.startswith("#") for ln in lines),
             "prompt 无 #seq 消息行")

    res.ok = True
    res.metrics = {
        "ETL写入": stats["inserted"], "会话": stats["talkers"],
        "agent_msgs": counts.get("messages"), "users": counts.get("users"),
        "prompt行": len(lines), "耗时s": round(etl_s, 1),
    }
    return res


# ================================================================ 模式 4：assembly
def inprocess_assembly(config_path: str, ws: str, sandbox: str):
    """进程内调用 src.main._assemble_interaction（真实装配分支），哑设备端口。

    注意：`python -m src.main --dry-run` **不会**走到这个函数（main.py:138
    `if with_device:` 才装配交互层，dry-run 直接跳过）——所以本函数是
    「装配分支」的唯一可离线验证路径。
    """
    assert_sandbox(ws, sandbox)
    os.makedirs(ws, exist_ok=True)
    from src.shared.runtime import RuntimeConfig
    from src.interaction.msglog import message_log
    from src.interaction.loop.unified_queue import UnifiedQueue
    import src.main as M

    fn = getattr(M, "_assemble_interaction", None)
    _require(callable(fn), "main.py 缺少 _assemble_interaction（W1 接口变化）")
    dirs = M.ensure_workspace(ws)
    runtime = RuntimeConfig(config_path)
    conn = message_log.connect(os.path.join(dirs["chatlogs"], "chatlog.db"))
    queue = UnifiedQueue(
        max_attempts=runtime.get("action_max_attempts", 2),
        snapshot_path=os.path.join(dirs["runtime"], "queue.json"))
    comp, manifest = {}, []
    fn(comp, manifest, StubTools(), dirs, runtime, queue, conn, collect=False)
    return manifest, comp


def mode_assembly(args, res: StepResult):
    p = sbox_paths(args.sandbox)
    ensure_dirs(p, args.sandbox)
    cfg_src = args.config_src or REPO_CONFIG
    before_hash = sha256_file(cfg_src)
    cfg_dc = build_tmp_config(cfg_src, "dbchain",
                              os.path.join(p["cfg"], "runtime_dbchain.json"))
    cfg_oc = build_tmp_config(cfg_src, "ocrcv",
                              os.path.join(p["cfg"], "runtime_ocrcv.json"))
    _p(f"[assembly] 临时配置: {cfg_dc} / {cfg_oc}（源 {cfg_src} 只读）")

    # ---- 1) CLI --dry-run（两种配置），全部 --workspace 指向沙箱
    cli = {}
    for label, cfg in (("dbchain", cfg_dc), ("ocrcv", cfg_oc)):
        ws = os.path.join(p["ws"], "dryrun_" + label)
        assert_sandbox(ws, args.sandbox)
        os.makedirs(ws, exist_ok=True)
        cmd = build_dry_run_cmd(sys.executable, cfg, ws)
        r = subprocess.run(cmd, cwd=REPO_ROOT, capture_output=True,
                           text=True, timeout=args.cli_timeout)
        lines = parse_manifest((r.stdout or "") + "\n" + (r.stderr or ""))
        cli[label] = {"rc": r.returncode, "lines": lines, "cmd": cmd}
        _p(f"  CLI --dry-run [{label}] rc={r.returncode} 清单 {len(lines)} 行"
           f" | cmd: {' '.join(cmd)}")
        for ln in lines:
            _p(f"    · {ln}")
        _require(r.returncode == 0,
                 f"CLI --dry-run [{label}] 退出码 {r.returncode}："
                 f"{(r.stderr or '')[-400:]}")

    cli_cls = classify_manifest_lines(cli["dbchain"]["lines"],
                                      cli["ocrcv"]["lines"])
    cli_branch_hit = bool(interaction_branch_lines(cli["dbchain"]["lines"])
                          or interaction_branch_lines(cli["ocrcv"]["lines"]))

    # ---- 2) 进程内真实装配分支（dry-run 触达不到，见文件头注释）
    man_dc, comp_dc = inprocess_assembly(
        cfg_dc, os.path.join(p["ws"], "asm_dbchain"), args.sandbox)
    man_oc, comp_oc = inprocess_assembly(
        cfg_oc, os.path.join(p["ws"], "asm_ocrcv"), args.sandbox)
    cls = classify_manifest_lines(man_dc, man_oc)
    verdict, reasons = assembly_verdict(man_dc, man_oc)

    _p("  ---- 真实装配分支清单 ----")
    for label, lines in (("dbchain", man_dc), ("ocrcv", man_oc)):
        _p(f"  [{label}]")
        for ln in lines:
            _p(f"    · {ln}")
    _p("  ---- 差异 ----")
    _p(f"    共有 {len(cls['common'])} 行：{cls['common']}")
    _p(f"    仅 dbchain {len(cls['dbchain_only'])} 行：{cls['dbchain_only']}")
    _p(f"    仅 ocrcv {len(cls['ocrcv_only'])} 行：{cls['ocrcv_only']}")

    # ---- 3) 断言
    _require(sha256_file(cfg_src) == before_hash,
             f"源配置被改动（铁律 1 违规）：{cfg_src}")
    _require(verdict, "装配分支不符合预期：" + "；".join(reasons))
    _require("dbchain" in comp_dc,
             f"dbchain 装配未产出 comp['dbchain']：{sorted(comp_dc)}")
    _require("loop" in comp_dc and "loop" in comp_oc, "两模式都应有 loop 组件")

    # 装配产物必须落在沙箱内（铁律 1）
    ag = (comp_dc.get("dbchain") or {}).get("agentdb")
    ag_path = getattr(ag, "path", "") if ag is not None else ""
    if ag_path:
        assert_sandbox(ag_path, args.sandbox)
    warns = wiring_warnings(comp_dc, comp_oc)
    _p("  ---- 联调告警（不判 FAIL，供真机 e2e 准备）----")
    for w in warns:
        _p("    ! " + w)
    if not warns:
        _p("    （无）")

    res.ok = True
    res.metrics = {
        "wiring_warns": len(warns),
        "dbchain_only": len(cls["dbchain_only"]),
        "ocrcv_only": len(cls["ocrcv_only"]),
        "共有": len(cls["common"]),
        "CLI清单含分支": int(cli_branch_hit),
    }
    res.note(f"CLI --dry-run 清单（两配置）差异："
             f"common={cli_cls['common']}, "
             f"dbchain_only={cli_cls['dbchain_only']}, "
             f"ocrcv_only={cli_cls['ocrcv_only']}")
    for w in warns:
        res.note("告警: " + w)
    if not cli_branch_hit:
        res.note("联调发现：`--dry-run` 完全不触达 _assemble_interaction"
                 "（main.py:138 with_device=False 跳过），CLI 清单无法验证 dbchain 分支；"
                 "本模式用进程内真实装配补齐")
    return res


# ================================================================ --once-check
def mode_once_check(args, res: StepResult):
    hits = proc_running(["src.gateway", "src.main"])
    risk = assess_once_risk(args.allow_device, bool(hits), collect=True)
    _p(f"[once-check] 生产进程命中 {len(hits)} 个：{[h[:90] for h in hits]}")
    if risk["skip"]:
        _p("[once-check] SKIP —— 按 main.py 的 --once 路径判定会真连设备/可能真发消息：")
        for r in risk["reasons"]:
            _p("   - " + r)
        _p("   （要真跑：先停生产网关，再加 --once-check --allow-device；"
           "届时强制 --collect 且 workspace 指向沙箱）")
        res.skipped = True
        res.ok = True
        res.metrics = {"risk": "skip", "生产进程": len(hits)}
        res.notes = list(risk["reasons"])
        return res

    p = sbox_paths(args.sandbox)
    cfg = build_tmp_config(REPO_CONFIG, "dbchain",
                           os.path.join(p["cfg"], "runtime_once_dbchain.json"))
    ws = os.path.join(p["ws"], "once")
    assert_sandbox(ws, args.sandbox)
    os.makedirs(ws, exist_ok=True)
    cmd = cpu_pin_prefix(getattr(args, "cpu_pin", DEFAULT_CPU_PIN)) + \
        [sys.executable, "-m", "src.main", "--once", "--collect",
         "--config", cfg, "--workspace", ws]
    _p(f"[once-check] 执行（--collect，无 proxy）：{' '.join(cmd)}")
    t = time.time()
    r = subprocess.run(cmd, cwd=REPO_ROOT, capture_output=True, text=True,
                       timeout=args.once_timeout)
    dt = time.time() - t
    manifest = parse_manifest((r.stdout or "") + "\n" + (r.stderr or ""))
    _p(f"  rc={r.returncode} 耗时 {dt:.1f}s 清单 {len(manifest)} 行")
    for ln in manifest:
        _p(f"    · {ln}")
    _require(r.returncode == 0, f"--once 退出码 {r.returncode}：{(r.stderr or '')[-500:]}")
    _require(not any("Traceback" in ln for ln in (r.stderr or "").splitlines()),
             "--once 输出含 Traceback")
    _require(_has(manifest, "dbchain") or _has(manifest, "DbChainLoop"),
             "dbchain 模式清单未见 dbchain 装配行")
    res.ok = True
    res.metrics = {"rc": r.returncode, "耗时s": round(dt, 1),
                   "清单行": len(manifest), "collect": 1}
    return res


# ================================================================ 模式 5：full
def mode_full(args, res: StepResult):
    # 串联跑要可重复：chatlog 副本与 AgentDB 每次重建（否则幂等跳过 → 写入数 0）
    args.fresh_chatlog = True
    args.fresh_agentdb = True
    results = []
    for name, fn in (("mirror", mode_mirror), ("ingest", mode_ingest),
                     ("agentdb", mode_agentdb)):
        _p()
        _p(f"########## full: {name} ##########")
        r = run_step(name, fn, args)
        results.append(r)
        _p(f"########## {name}: {r.status} ({r.elapsed:.1f}s) ##########")
    _p()
    _p(render_summary(results, "full 串联总结"))
    res.ok = all(r.ok or r.skipped for r in results)
    res.metrics = {r.name: r.status for r in results}
    for r in results:
        if r.status == "FAIL":
            res.note(f"{r.name} FAIL: {r.error} {r.notes[-1:]} ")
    return res


# ================================================================ 调度
def run_step(name: str, fn, args) -> StepResult:
    res = StepResult(name)
    t0 = time.time()
    try:
        fn(args, res)
        if not res.ok and not res.skipped:
            res.ok = True          # fn 未显式失败即通过
    except Exception as e:  # noqa: BLE001
        res.ok = False
        res.error = f"{type(e).__name__}: {e}"
        res.note("traceback: " + " | ".join(
            traceback.format_exc().strip().splitlines()[-3:]))
        _p(f"[{name}] FAIL: {res.error}")
    res.elapsed = time.time() - t0
    _p(f"[{name}] {res.status} ({res.elapsed:.1f}s)")
    for n in res.notes:
        _p(f"    note: {n}")
    return res


def parse_args(argv=None):
    ap = argparse.ArgumentParser(
        prog="scripts/dbchain_smoke.py",
        description="dbchain 链路联调冒烟（只读/沙箱/不动生产）")
    ap.add_argument("--mode", choices=("mirror", "ingest", "agentdb",
                                       "assembly", "full"), default="full")
    ap.add_argument("--once-check", action="store_true",
                    help="检查 python -m src.main --once 能否干净启动/退出"
                         "（默认 SKIP 并打印风险理由）")
    ap.add_argument("--allow-device", action="store_true",
                    help="配合 --once-check：显式授权真跑（强制 --collect）")
    ap.add_argument("--sandbox", default=SANDBOX_ROOT,
                    help="沙箱根（默认 /tmp/dbchain_smoke）")
    ap.add_argument("--adb", default="", help="adb 路径（默认自动探测）")
    ap.add_argument("--serial", default="", help="设备序列号（默认自动探测）")
    ap.add_argument("--wx-key", default="", help="SQLCipher 密钥（默认 runtime.json）")
    ap.add_argument("--acct-dir", default="", help="微信账号目录（默认 runtime.json）")
    ap.add_argument("--owner-nick", default="", help="库主昵称（默认 runtime.json）")
    ap.add_argument("--polls", type=int, default=3, help="mirror 模式 poll_once 次数")
    ap.add_argument("--poll-gap", type=float, default=0.6, help="poll 间隔秒")
    ap.add_argument("--poll-timeout", type=float, default=60.0,
                    help="单次 poll_once 上限秒（超时判 FAIL）")
    ap.add_argument("--rewind", type=int, default=8,
                    help="ingest 模式无新增时回退游标条数（0=不回退）")
    ap.add_argument("--fresh-chatlog", action="store_true",
                    help="重新从生产 chatlog 只读备份沙箱副本")
    ap.add_argument("--chatlog-src", default="", help="chatlog 源（默认生产库，只读）")
    ap.add_argument("--fresh-agentdb", action="store_true", help="删除沙箱 agent.db 重跑")
    ap.add_argument("--keep-ingest-db", action="store_true",
                    help="保留 ingest 模式专属 AgentDB（默认每次重建）")
    ap.add_argument("--limit-talkers", type=int, default=0,
                    help="agentdb 模式只 ETL 前 N 个 talker（0=全部）")
    ap.add_argument("--prompt-rows", type=int, default=30, help="reader 取上下文条数")
    ap.add_argument("--prompt-lines", type=int, default=30, help="打印 prompt 前 N 行")
    ap.add_argument("--config-src", default="", help="runtime 源（默认仓库 config，只读）")
    ap.add_argument("--cli-timeout", type=float, default=300.0)
    ap.add_argument("--once-timeout", type=float, default=120.0)
    ap.add_argument("--json-out", default="", help="结果 JSON 落点（默认沙箱内）")
    ap.add_argument("--cpu-pin", default=DEFAULT_CPU_PIN,
                    help="CPU 绑定（taskset -c，默认 0-3；空串=不绑）")
    ap.add_argument("--verbose", action="store_true",
                    help="打开 mirror/ingest 的 INFO 日志（salt 变化/重同步可见）")
    return ap.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    import logging
    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # CPU 纪律：本进程自绑（子进程继承）+ 子进程 taskset 前缀
    _aff = apply_self_affinity(getattr(args, "cpu_pin", DEFAULT_CPU_PIN))
    args.sandbox = os.path.abspath(args.sandbox)
    p = sbox_paths(args.sandbox)
    ensure_dirs(p, args.sandbox)

    _p("════ dbchain_smoke ════")
    _p(f"沙箱根     : {p['root']}")
    _p(f"runtime 源 : {args.config_src or REPO_CONFIG} "
       f"(sha256={sha256_file(args.config_src or REPO_CONFIG)[:12]}… 只读)")
    _p(f"chatlog 源 : {args.chatlog_src or REPO_CHATLOG}（只读备份，不写）")
    hits = proc_running(["src.gateway", "src.main"])
    _p(f"生产进程   : {len(hits)} 个"
       + (f"（{hits[0][:70]}…，本脚本不启动/重启它）" if hits else ""))
    _p("铁律       : 不写 workspace/、不改 config/runtime.json、"
       "真机只读、--once-check 默认 SKIP")
    _p(f"CPU 纪律   : --cpu-pin={args.cpu_pin or '(不绑)'} 自绑 {_aff}；"
       f"子进程前缀 {' '.join(cpu_pin_prefix(args.cpu_pin)) or '(无)'}")
    _p("═══════════════════════")

    results = []
    if args.mode == "mirror":
        results.append(run_step("mirror", mode_mirror, args))
    elif args.mode == "ingest":
        results.append(run_step("ingest", mode_ingest, args))
    elif args.mode == "agentdb":
        results.append(run_step("agentdb", mode_agentdb, args))
    elif args.mode == "assembly":
        results.append(run_step("assembly", mode_assembly, args))
    else:
        results.append(run_step("full", mode_full, args))
    if args.once_check:
        results.append(run_step("once-check", mode_once_check, args))

    _p()
    _p(render_summary(results))
    out = args.json_out or p["result"]
    try:
        assert_sandbox(out, args.sandbox)
        with open(out, "w", encoding="utf-8") as f:
            json.dump({"args": vars(args),
                       "results": [r.to_dict() for r in results]},
                      f, ensure_ascii=False, indent=2)
        _p(f"结果 JSON: {out}")
    except Exception as e:  # noqa: BLE001
        _p(f"结果 JSON 落盘失败（不影响判定）: {e}")
    return 0 if all(r.ok or r.skipped for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
