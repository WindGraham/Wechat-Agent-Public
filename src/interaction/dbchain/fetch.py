# -*- coding: utf-8 -*-
"""fetch.py — dbchain P4：图片原图获取器。

设计依据：docs/DESIGN_DB_CHAIN.md §6.2 / §十二 / §十五（原图落盘规律实测）。
- §十五：点开过的图片以 `<thumb_md5>.jpg` 存于缩略图同目录
  （`image2/<m[0:2]>/<m[2:4]>/`），无需"保存到相册"；另有
  `SE/RV/SERVERID:/<msgSvrId>` 老图命名；带 `⌖` 后缀的是下载中/异常态。
- §十二：缩略图 `message.imgPath` = `THUMBNAIL_DIRPATH://th_<md5>` →
  设备 `image2/<md5[0:2]>/<md5[2:4]>/th_<md5>`（3/3 验证）。
- content XML（type=3）有原图 `md5=` 属性 → 拉到文件后用它校验完整性；
  不匹配仍落盘但 md5_verified=False（微信可能转码）。

三条铁律：设备侧命令全部只读（root cp 到 /data/local/tmp 再 pull），
不写微信目录、不以读写模式开源库、不注入微信进程。

镜像库会被 mirror 服务外部重同步替换，所以 mirror.db 路径每次现取、
每次新开 ro 连接，绝不缓存（与 locate.py 同一约定）。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from typing import Optional

from .normalize import normalize_row

log = logging.getLogger("interaction.dbchain.fetch")

# 与 mirror.py / locate.py 保持一致（§7.2 配置键 dbchain_account_dir）
DEFAULT_ACCOUNT_DIR = "YOUR_ACCOUNT_MD5_DIR"

# 设备微信数据根目录（三条铁律：只读，root cp 到 /data/local/tmp 再 pull）
DEVICE_ROOT = "/data/data/com.tencent.mm/MicroMsg"
# 设备侧中转目录（root cp 目标，与微信目录无关）
DEVICE_STAGING_FETCH = "/data/local/tmp/dsh_dbchain_fetch"

# wait_for_download 轮询参数
_POLL_INTERVAL_S = 0.5        # 轮询间隔
_STABLE_HITS = 2              # 连续两次 stat 大小一致才算稳定（排除 ⌖ 异常态）
# check_local 稳定判定间隔（比下载轮询短：本地命中是常见路径，别拖慢）
_LOCAL_STABLE_INTERVAL_S = 0.2
# 老图命名前缀（§十五：`SE/RV/SERVERID:/<msgSvrId>`，2 张实证）
_LEGACY_NAME_RE = re.compile(r"^(?:SE|RV|SERVERID):.+$")


@dataclass
class FetchResult:
    ok: bool
    path: str = ""           # 落盘目录（media_root/image/<msgId>_<ts>/）
    source: str = ""         # "local"（已存在直接拉）/ "tapped"（点开后等到）/ ""
    error: str = ""
    md5_verified: bool = False
    decoded_path: str = ""   # wxgf 解码后的可读 JPEG；非 wxgf/解码失败 → ""


class ImageFetcher:
    """图片原图获取器（§十五流程定案）。

    依赖注入（设备侧全部只读）：
    - adb:                  mirror.AdbDevice 实例或其 fake（shell/pull）
    - acct_dir:             微信账号目录（MicroMsg 下 MD5 子目录）
    - mirror_path_provider: callable -> str，返回当前 mirror.db 路径
                            （镜像重同步会换文件，每次现取，不缓存连接）
    - media_root:           落盘根目录（workspace/media/）
    - chatlog_conn:         可选 chatlog.db 连接；给了就回写
                            dbchain_msgs.fetched=1
    - sleep:                可注入的 sleep（测试用假时钟）
    """

    def __init__(self, adb, acct_dir: str, mirror_path_provider,
                 media_root: str, chatlog_conn=None, sleep=time.sleep):
        self._adb = adb
        self._acct_dir = acct_dir
        self._mirror_path_provider = mirror_path_provider
        self._media_root = media_root
        self._chatlog = chatlog_conn
        self._sleep = sleep

    # ---------------------------------------------------------------- 镜像连接
    def _open_mirror(self) -> Optional[sqlite3.Connection]:
        """每次新开 ro 连接（不缓存——镜像重同步会整体替换文件）。"""
        path = self._mirror_path_provider()
        if not path:
            return None
        try:
            return sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        except sqlite3.Error as e:
            log.warning("fetch: 打开镜像失败 %s: %s", path, e)
            return None

    # ---------------------------------------------------------------- resolve
    def resolve(self, wx_msg_id: int) -> Optional[dict]:
        """镜像里查该图片消息：talker/thumb_md5/原图 md5/尺寸。

        返回 dict(msg_id, msg_svr_id, talker, thumb_md5, full_md5, aeskey,
                  size, create_time)；非 type=3 或无 imgPath → None。
        """
        conn = self._open_mirror()
        if conn is None:
            return None
        try:
            row = conn.execute(
                "SELECT msgId, msgSvrId, type, isSend, createTime, talker,"
                "       content, imgPath FROM message WHERE msgId=? LIMIT 1",
                (wx_msg_id,)).fetchone()
            if row is None:
                log.info("fetch: msgId=%s 镜像内无此消息", wx_msg_id)
                return None
            norm = normalize_row(row[0], row[1], row[2], row[3], row[4],
                                 row[5], row[6] or "", row[7] or "")
            if norm["kind"] != "image":
                log.info("fetch: msgId=%s kind=%s 非图片，放弃",
                         wx_msg_id, norm["kind"])
                return None
            thumb_md5 = norm["extra"].get("thumb_md5", "")
            if not thumb_md5:
                log.info("fetch: msgId=%s 无 thumb_md5（imgPath=%r），放弃",
                         wx_msg_id, row[7])
                return None
            return {
                "msg_id": norm["msg_id"],
                "msg_svr_id": norm["msg_svr_id"] or 0,
                "talker": norm["talker"],
                "thumb_md5": thumb_md5,
                "full_md5": (norm["extra"].get("md5", "") or "").lower(),
                "aeskey": norm["extra"].get("aeskey", ""),
                "size": norm["extra"].get("size", 0),
                "create_time": norm["create_time"] or 0,
            }
        except sqlite3.Error as e:
            log.warning("fetch: 镜像查询失败: %s", e)
            return None
        finally:
            conn.close()

    # ---------------------------------------------------------------- 设备路径
    def _dev_root(self) -> str:
        """设备微信数据根：多用户设备 /data/data 恒为 user 0——工作资料
        （User 10）的图在 /data/user/10/...（2026-10-20 同 agentdb 修复）。"""
        uid = int(getattr(self._adb, "user_id", 0) or 0)
        return ("/data/data" if uid == 0
                else f"/data/user/{uid}") + "/com.tencent.mm/MicroMsg"

    def _image2_dir(self, thumb_md5: str) -> str:
        """§十二/§十五：确定性目录 image2/<m[0:2]>/<m[2:4]>/。"""
        m = (thumb_md5 or "").strip().lower()
        return (f"{self._dev_root()}/{self._acct_dir}/image2/"
                f"{m[0:2]}/{m[2:4]}")

    def _full_device_path(self, info: dict) -> str:
        """§十五：已下载原图 = 同目录 <thumb_md5>.jpg。"""
        return f"{self._image2_dir(info['thumb_md5'])}/{info['thumb_md5']}.jpg"

    def _stat_size(self, dev_path: str) -> Optional[int]:
        """root stat 设备文件大小；不存在/失败 → None。"""
        out = self._adb.shell(f"stat -c %s '{dev_path}' 2>/dev/null").strip()
        try:
            return int(out.splitlines()[-1])
        except (ValueError, IndexError):
            return None

    # ---------------------------------------------------------------- check_local
    def check_local(self, wx_msg_id: int, stable: bool = True) -> Optional[str]:
        """查设备上原图是否已存在（§十五 step 2：可能早被点开过）。

        命中（stat 存在、>0 字节、且大小稳定）→ 返回设备绝对路径；否则 None。

        R4 P2 竞态修正：只看 stat>0 会在"微信正在写同名文件"时拿到半截
        （pull 下来 md5 必然不匹配，白跑一轮）。复用 _STABLE_HITS：连续两次
        stat 大小一致才认（间隔 _LOCAL_STABLE_INTERVAL_S，比下载轮询短）。
        stable=False 时退回旧的单次判定（仅调试/单测用）。
        """
        info = self.resolve(wx_msg_id)
        if info is None:
            return None
        dev_path = self._full_device_path(info)
        size = self._stat_size(dev_path)
        if size is None or size <= 0:
            log.info("fetch: msgId=%s 设备无原图 %s", wx_msg_id, dev_path)
            return None
        if stable:
            stable_hits = 0
            last = size
            for _ in range(_STABLE_HITS + 2):
                self._sleep(_LOCAL_STABLE_INTERVAL_S)
                cur = self._stat_size(dev_path)
                if cur is not None and cur > 0 and cur == last:
                    stable_hits += 1
                    if stable_hits >= _STABLE_HITS:
                        log.info("fetch: msgId=%s 原图已在设备 %s (%d B)",
                                 wx_msg_id, dev_path, size)
                        return dev_path
                else:
                    stable_hits = 0
                last = cur
            log.info("fetch: msgId=%s 设备文件大小未稳定（可能仍在写入）%s，"
                     "改走点开路径", wx_msg_id, dev_path)
            return None
        log.info("fetch: msgId=%s 原图已在设备 %s (%d B)",
                 wx_msg_id, dev_path, size)
        return dev_path

    # ---------------------------------------------------------------- 落盘目标
    def _full_dest(self, info: dict, dev_path: str) -> tuple:
        """计算原图落盘目标：(raw_local_path, decoded_dst_path)。

        基类：raw = media/image/<msgId>_<ts>/<fname>，decoded = <raw>.decoded.jpg
        （镜像侧 / chatlog 双写路径，与 §十五 一致，raw 留存）。
        AgentDBImageFetcher 覆盖为 agentdb/full/<talker>/<img_idx>_<md5>[_dec].jpg。
        """
        ts = time.strftime("%Y%m%d_%H%M%S")
        out_dir = os.path.join(self._media_root, "image",
                               f"{info['msg_id']}_{ts}")
        os.makedirs(out_dir, exist_ok=True)
        fname = os.path.basename(dev_path)
        # ⌖ 异常态文件名不能当落盘名（§十五）；正常情况 fname == <thumb_md5>.jpg
        if fname.startswith(".") or "⌖" in fname:
            fname = f"{info['thumb_md5']}.jpg"
        raw_path = os.path.join(out_dir, fname)
        return raw_path, raw_path + ".decoded.jpg"

    # ---------------------------------------------------------------- pull_full
    def pull_full(self, wx_msg_id: int, dev_path: str) -> FetchResult:
        """root cp 到中转目录 → pull → md5 校验 → 落盘 + manifest + 回写。

        md5 不匹配：仍然落盘但 md5_verified=False + error 注明
        （微信可能转码，文件仍可用）。
        """
        info = self.resolve(wx_msg_id)
        if info is None:
            return FetchResult(ok=False, error=f"msgId={wx_msg_id} 镜像解析失败")
        # 落盘目标（raw 原文件 + 解码输出）；AgentDB 版覆盖为
        # agentdb/full/<talker>/<img_idx>_<md5>.jpg 与 ..._dec.jpg
        local_path, decoded_dst = self._full_dest(info, dev_path)
        out_dir = os.path.dirname(local_path)
        # 设备中转文件名保持设备侧 basename（⌖ 异常态归一为 thumb_md5.jpg）
        staging_name = os.path.basename(dev_path)
        if staging_name.startswith(".") or "⌖" in staging_name:
            staging_name = f"{info['thumb_md5']}.jpg"

        # 设备侧：root cp 到中转目录（只读源文件），chmod 后 pull。
        # 目录必须 o+x 可穿越：chmod -R 666 会把目录设成无 x，shell 用户
        # stat 即 Permission denied（2026-10-20 实测，同 agentdb 缩略图）。
        st = DEVICE_STAGING_FETCH
        self._adb.shell(f"rm -rf {st}; mkdir -p {st}; "
                        f"cp -f '{dev_path}' {st}/; chmod -R a+rX {st}")
        self._adb.pull(f"{st}/{staging_name}", local_path)
        if not os.path.exists(local_path) or os.path.getsize(local_path) == 0:
            return FetchResult(ok=False, path=out_dir,
                               error=f"pull 失败: {local_path}")
        actual_md5 = hashlib.md5(open(local_path, "rb").read()).hexdigest()
        full_md5 = info["full_md5"]
        md5_verified = bool(full_md5) and actual_md5 == full_md5
        # R4 P2：md5 不匹配 = 大概率拿到半截/转码失败的文件，不能算成功
        # （旧实现 ok=True + fetched=1 → 上层没有重试路径）。文件仍落盘
        # 供排查，但 ok=False 让调用方可以重试。
        ok = not (bool(full_md5) and not md5_verified)
        error = ""
        if full_md5 and not md5_verified:
            error = (f"md5 不匹配: 期望 {full_md5} 实际 {actual_md5}"
                     f"（微信可能转码/文件可能半截，已落盘供排查，"
                     f"标失败以便重试）")
            log.warning("fetch: %s", error)

        # ---------------------------------------------------------------- wxgf 解码
        # 2026-09-09 用户定策：点开后的"原图"是 wxgf 容器（32B 头 + 裸 HEVC），
        # 视觉模型读不了。拉回后若是 wxgf → decode_wxgf_file 解出可读 JPEG
        # （dst_path 由 _full_dest 显式给：AgentDB 版为 ..._dec.jpg，不用默认
        # 的 <raw>.jpg.decoded.jpg 丑路径；不覆盖 raw）。非 wxgf 不改路径。
        # 只在校验通过后解码：半截/转码失败的文件解出来也没意义，且不会回写。
        decoded_path = ""
        is_wxgf = False
        if ok:
            try:
                from src.shared import wxgf
                if wxgf.is_wxgf_file(local_path):
                    is_wxgf = True
                    decoded_path = wxgf.decode_wxgf_file(local_path,
                                                         dst_path=decoded_dst)
                    if decoded_path:
                        log.info("fetch: msgId=%s wxgf 解码成功 %s",
                                 wx_msg_id, decoded_path)
                    else:
                        log.warning("fetch: msgId=%s wxgf 解码失败，"
                                    "保留 raw %s", wx_msg_id, local_path)
            except Exception:  # noqa: BLE001 — 解码器不可用不影响已落盘的 raw
                log.exception("fetch: wxgf 解码异常 msgId=%s", wx_msg_id)

        manifest = {
            "msg_id": str(wx_msg_id),
            "type": "image",
            "talker": info["talker"],
            "thumb_md5": info["thumb_md5"],
            "md5": full_md5,
            "md5_actual": actual_md5,
            "md5_verified": md5_verified,
            "aeskey": info["aeskey"],
            "size": info["size"],
            "device_path": dev_path,
            "fetched_at": time.time(),
            "files": [local_path],
            "result": local_path,
            "success": ok,
            "error": error or None,
            "is_wxgf": is_wxgf,
            "decoded_path": decoded_path or None,
        }
        with open(os.path.join(out_dir, "manifest.json"), "w",
                  encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)

        # chatlog 回写（可选）：dbchain_msgs.fetched=1
        # R4 P2：只有校验通过才回写，否则下一轮还会重试（旧实现把
        # md5 不匹配也标 fetched=1，等于把坏文件当已完成）
        if self._chatlog is not None and ok:
            try:
                self._chatlog.execute(
                    "UPDATE dbchain_msgs SET fetched=1 WHERE wx_msg_id=?",
                    (wx_msg_id,))
                self._chatlog.commit()
            except sqlite3.Error as e:
                log.warning("fetch: 回写 fetched=1 失败: %s", e)

        # 落盘成功钩子（默认空实现；AgentDBImageFetcher 覆盖它回写 AgentDB
        # messages.full_path + fetch_status，wxgf 成功/失败/非 wxgf 三路分流）
        if ok:
            try:
                self._on_pull_ok(wx_msg_id, info, local_path, md5_verified,
                                 decoded_path=decoded_path, is_wxgf=is_wxgf)
            except Exception:  # noqa: BLE001 — 回写失败不影响已落盘的文件
                log.exception("fetch: 落盘后钩子异常 msgId=%s", wx_msg_id)

        log.info("fetch: msgId=%s 落盘 %s md5_verified=%s ok=%s wxgf=%s",
                 wx_msg_id, local_path, md5_verified, ok, is_wxgf)
        return FetchResult(ok=ok, path=out_dir, md5_verified=md5_verified,
                           error=error, decoded_path=decoded_path)

    def _on_pull_ok(self, wx_msg_id: int, info: dict, local_path: str,
                    md5_verified: bool, decoded_path: str = "",
                    is_wxgf: bool = False) -> None:
        """落盘成功钩子（默认空实现）。

        AgentDBImageFetcher 覆盖它把 full_path/fetch_status 回写 AgentDB。
        decoded_path / is_wxgf 供子类做 wxgf 三分支回写（解码成功 /
        解码失败保留 raw / 非 wxgf）。
        """
        return None

    # ---------------------------------------------------------------- wait_for_download
    def wait_for_download(self, wx_msg_id: int,
                          timeout_s: float = 20) -> Optional[str]:
        """点开图片后调用（§十五 step 3）：轮询确定性目录等原图出现。

        等 `<thumb_md5>.jpg` 出现且大小稳定（连续两次 stat 相同，
        排除 ⌖ 后缀下载中/异常态）；命中返回设备路径；超时 None。
        """
        info = self.resolve(wx_msg_id)
        if info is None:
            return None
        want = f"{info['thumb_md5']}.jpg"
        d = self._image2_dir(info["thumb_md5"])
        deadline = time.monotonic() + timeout_s
        stable = 0
        last_size = -1
        while time.monotonic() < deadline:
            out = self._adb.shell(
                f"ls -l '{d}' 2>/dev/null").strip()
            found_path, found_size = None, None
            want_svrid = str(info.get("msg_svr_id") or "")
            for ln in out.splitlines():
                parts = ln.split()
                if len(parts) < 5:
                    continue
                name = parts[-1]
                if "⌖" in name:            # §十五：下载中/异常态，跳过
                    continue
                if name == want:
                    try:
                        found_size = int(parts[4])
                    except ValueError:
                        continue
                    if found_size > 0:
                        found_path = f"{d}/{name}"
                    break
                # 老图命名兜底（§十五：SE/RV/SERVERID:/<msgSvrId>）
                # R4 P2：目录里可能有**别的**老图（其它消息的），必须校验
                # 后缀 svrid 与目标一致，否则会把无关文件当成本消息的原图。
                if _LEGACY_NAME_RE.match(name):
                    tail = name.split(":", 1)[1] if ":" in name else ""
                    if not want_svrid or want_svrid == "0" \
                            or tail != want_svrid:
                        continue
                    try:
                        found_size = int(parts[4])
                    except ValueError:
                        continue
                    if found_size > 0:
                        found_path = f"{d}/{name}"
                    break
            if found_path is not None and found_size == last_size:
                stable += 1
                if stable >= _STABLE_HITS:
                    log.info("fetch: msgId=%s 原图下载完成 %s (%d B)",
                             wx_msg_id, found_path, found_size)
                    return found_path
            else:
                stable = 0
            last_size = found_size if found_path is not None else -1
            self._sleep(_POLL_INTERVAL_S)
        log.info("fetch: msgId=%s 等原图超时 (%.0fs)", wx_msg_id, timeout_s)
        return None

    # ---------------------------------------------------------------- fetch 编排
    def fetch(self, wx_msg_id: int, tap_fn=None) -> FetchResult:
        """主编排（§十五流程定案）：
        1) check_local → 命中直接 pull_full（source="local"）；
        2) 未命中且给了 tap_fn → tap_fn()（外部负责点开图片，locate.make_tap_fn
           提供：截图 → 缩略图模板匹配 → tap_rect）→ wait_for_download
           → pull_full（source="tapped"）；
        3) 未命中且没 tap_fn → FetchResult(ok=False, error=...)；
        4) tap_fn 返回 False/None（=屏上未定位到目标图片）→ 直接失败，
           **不进等待**（点都没点开，等下载纯属浪费超时窗口）；
           tap_fn 返回 True/其它 → 正常进 wait_for_download。
        """
        dev_path = self.check_local(wx_msg_id)
        if dev_path:
            r = self.pull_full(wx_msg_id, dev_path)
            r.source = "local"
            return r
        if tap_fn is None:
            return FetchResult(ok=False,
                               error="原图未下载且无 tap_fn，无法点开")
        tapped = tap_fn()
        if tapped is False or tapped is None:
            # locate.make_tap_fn 未命中：屏上未定位到目标图片（相似图歧义/
            # 目标不在当前屏/无缩略图落盘）——宁缺毋滥，不点也不等下载
            log.warning("fetch: msgId=%s tap_fn 未命中（屏上未定位到目标图片）",
                        wx_msg_id)
            return FetchResult(ok=False,
                               error="屏上未定位到目标图片（tap_fn 未命中）")
        dev_path = self.wait_for_download(wx_msg_id)
        if dev_path is None:
            return FetchResult(ok=False, error="等待原图下载超时")
        r = self.pull_full(wx_msg_id, dev_path)
        r.source = "tapped"
        return r


# ====================================================================
# AgentDB 版图片获取器（W5 联调：dbchain 主链路不写 chatlog ⇒ 回写落空）
#
# 差异有三点：
# 1) resolve() 优先查 AgentDB messages（唯一事实源），查不到才回退镜像；
# 2) 落盘成功后回写 messages.full_path + fetch_status（wxgf 三分支，见下），
#    下一轮 prompt 附件段自动换成原图、img_idx 不变（AGENTDB_DESIGN 流程 C4）；
# 3) 落盘目标覆盖为 agentdb/full/<talker>/<img_idx>_<md5>[_dec].jpg（raw 原样
#    留存；解码输出 _dec.jpg 供 prompt 附件段展示，不用默认的
#    <raw>.jpg.decoded.jpg 丑路径）。
# 设备侧行为（root cp → pull、md5 校验、⌖/老图名判定）完全继承 ImageFetcher。
# 状态机沿用 agentdb 的 FETCH_FULL_OK / FETCH_FULL_RAW_WXGF / _merge_fetch_status。
# ====================================================================

#: AgentDB messages 解析图片消息需要的列
_ADB_IMAGE_COLS = (
    "SELECT id, talker, wx_msg_id, msg_svr_id, ts, kind, text, extra_json,"
    " img_idx, thumb_path, full_path, fetch_status")


class AgentDBImageFetcher(ImageFetcher):
    """AgentDB 版原图获取器（解析 + 回写都走 AgentDB）。

    构造（与 main.py 的两种探测签名都兼容）：
        AgentDBImageFetcher(adb, acct_dir, mirror_path_provider, media_root,
                            agentdb, chatlog_conn=None, sleep=time.sleep)

    - agentdb: AgentDB 实例（复用 .conn）或数据库路径（每次开 ro/写连接）
    - 镜像仍作为解析兜底（agentdb 里没有该 wx_msg_id 时回退基类行为）
    - chatlog_conn 给了照旧回写（chatlog 双写过渡期两库一致）
    """

    def __init__(self, adb, acct_dir: str, mirror_path_provider,
                 media_root: str, agentdb, chatlog_conn=None,
                 sleep=time.sleep):
        super().__init__(adb, acct_dir, mirror_path_provider, media_root,
                         chatlog_conn=chatlog_conn, sleep=sleep)
        self._agentdb = agentdb
        self._agentdb_path = agentdb if isinstance(agentdb, str) else ""
        self._agentdb_conn = getattr(agentdb, "conn", None)
        # AgentDB 的 *_path 都相对 workspace 存（harvest_thumbs 约定），
        # media_root = <workspace>/media → 父目录即 workspace
        self._workspace = os.path.dirname(os.path.abspath(media_root))

    # ---------------------------------------------------------------- 落盘目标
    def _full_dest(self, info: dict, dev_path: str) -> tuple:
        """AgentDB 版落盘目标：agentdb/full/<talker>/<img_idx>_<md5>[.jpg|_dec.jpg]。

        - raw 原文件（wxgf 原样留存）：<img_idx>_<md5>.jpg
        - 解码输出（可读 JPEG，供 prompt 附件段展示）：<img_idx>_<md5>_dec.jpg
        md5 取 thumb_md5（设备侧原图文件名 = <thumb_md5>.jpg，与缩略图同 md5）。
        """
        talker = info.get("talker", "")
        thumb_md5 = (info.get("thumb_md5") or "").strip().lower()
        img_idx = int(info.get("img_idx") or 0)
        out_dir = os.path.join(self._workspace, "agentdb", "full", talker)
        os.makedirs(out_dir, exist_ok=True)
        raw_path = os.path.join(out_dir, f"{img_idx}_{thumb_md5}.jpg")
        decoded_dst = os.path.join(out_dir, f"{img_idx}_{thumb_md5}_dec.jpg")
        return raw_path, decoded_dst

    # ---------------------------------------------------------------- 只读查询
    def _adb_rows(self, sql: str, params=(), write: bool = False) -> list:
        """查询/更新 AgentDB：优先实例连接，否则按路径开连接。

        write=True 时按可写连接打开（路径模式）；异常吞掉返回 []（或 []），
        并记 warning——回写失败不应让已落盘的文件算失败。
        """
        conn = self._agentdb_conn
        close = False
        if conn is None:
            path = self._agentdb_path
            if not path:
                log.warning("fetch: AgentDBImageFetcher 无可用连接/路径")
                return []
            try:
                if write:
                    conn = sqlite3.connect(path, timeout=15)
                else:
                    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
                conn.row_factory = sqlite3.Row
                close = True
            except sqlite3.Error as e:
                log.warning("fetch: 打开 AgentDB 失败 %s: %s", path, e)
                return []
        try:
            cur = conn.execute(sql, params)
            rows = cur.fetchall()
            if write:
                conn.commit()
            return rows
        except sqlite3.Error as e:
            log.warning("fetch: AgentDB 查询/回写失败: %s", e)
            return []
        finally:
            if close:
                conn.close()

    # ---------------------------------------------------------------- resolve
    def resolve(self, wx_msg_id: int) -> Optional[dict]:
        """优先 AgentDB messages（kind='image'），无行时回退镜像解析。

        返回字段与基类一致，另加 row_id / thumb_path / img_idx /
        full_path / fetch_status（回写与连发图对齐用）。
        """
        rows = self._adb_rows(_ADB_IMAGE_COLS +
                              " FROM messages WHERE wx_msg_id=?"
                              " AND kind='image' ORDER BY seq LIMIT 2",
                              (int(wx_msg_id),))
        if rows:
            if len(rows) > 1:
                log.warning("fetch: wx_msg_id=%s 在 AgentDB 命中 %d 行，取 %s",
                            wx_msg_id, len(rows), rows[0]["talker"])
            row = rows[0]
            extra = _extra_dict(row["extra_json"])
            thumb_md5 = (extra.get("thumb_md5") or "").strip().lower()
            if not thumb_md5:
                log.info("fetch: msgId=%s AgentDB 行无 thumb_md5，放弃",
                         wx_msg_id)
                return None
            return {
                "msg_id": int(row["wx_msg_id"] or 0),
                "msg_svr_id": int(row["msg_svr_id"] or 0),
                "talker": row["talker"] or "",
                "thumb_md5": thumb_md5,
                "full_md5": (extra.get("md5", "") or "").lower(),
                "aeskey": extra.get("aeskey", ""),
                "size": extra.get("size", 0),
                "create_time": int(row["ts"] or 0),
                "row_id": int(row["id"]),
                "thumb_path": row["thumb_path"] or "",
                "img_idx": int(row["img_idx"] or 0),
                "full_path": row["full_path"] or "",
                "fetch_status": row["fetch_status"] or "",
            }
        log.info("fetch: msgId=%s AgentDB 无 image 行，回退镜像解析", wx_msg_id)
        return super().resolve(wx_msg_id)

    # ---------------------------------------------------------------- 回写
    def _on_pull_ok(self, wx_msg_id: int, info: dict, local_path: str,
                    md5_verified: bool, decoded_path: str = "",
                    is_wxgf: bool = False) -> None:
        """原图落盘成功 → messages.full_path + fetch_status（wxgf 三分支）。

        - 解码成功：full_path = decoded_path（可读 JPEG），extra.raw_full_path
          = raw 原文件，fetch_status='full_ok'；
        - 解码失败：full_path = raw，extra.wxgf_decode_failed=true +
          raw_full_path，fetch_status='full_raw_wxgf'（可被 full_ok 覆盖、
          不被 thumb_ok 覆盖）；
        - 非 wxgf：与现状一致（full_path=raw，fetch_status='full_ok'）。

        full_path / raw_full_path 都存相对 workspace 的路径（与 thumb_path
        同约定，reader/prompt_fmt 直接拼 workspace 用）；extra_json 读-改-写
        保留原有键（url/title/ref_* 等）。
        """
        # 状态机与 agentdb 保持一致（懒导入，避免模块级耦合/循环依赖）
        try:
            from .agentdb import (FETCH_FULL_OK, FETCH_FULL_RAW_WXGF,
                                  _merge_fetch_status)
        except Exception:       # noqa: BLE001 — agentdb 不可用时退化
            FETCH_FULL_OK = "full_ok"
            FETCH_FULL_RAW_WXGF = "full_raw_wxgf"
            _merge_fetch_status = lambda cur, new: new  # noqa: E731
        row_id = info.get("row_id")
        if not row_id:
            return

        def _rel(path: str) -> str:
            try:
                return os.path.relpath(os.path.abspath(path), self._workspace)
            except ValueError:      # 跨盘（Windows 风格）→ 存绝对路径兜底
                return os.path.abspath(path)

        rel_raw = _rel(local_path)
        if is_wxgf and decoded_path:
            full_rel = _rel(decoded_path)
            new_status = FETCH_FULL_OK
            extra_patch = {"raw_full_path": rel_raw}
        elif is_wxgf:
            full_rel = rel_raw
            new_status = FETCH_FULL_RAW_WXGF
            extra_patch = {"wxgf_decode_failed": True,
                           "raw_full_path": rel_raw}
        else:
            full_rel = rel_raw
            new_status = FETCH_FULL_OK
            extra_patch = {}

        rows = self._adb_rows(
            "SELECT extra_json, fetch_status FROM messages WHERE id=?",
            (row_id,))
        cur = (rows[0]["fetch_status"] or "") if rows else ""
        merged = _merge_fetch_status(cur, new_status)

        extra = _extra_dict(rows[0]["extra_json"]) if rows else {}
        extra.update(extra_patch)

        self._adb_rows(
            "UPDATE messages SET full_path=?, fetch_status=?, extra_json=?"
            " WHERE id=?",
            (full_rel, merged, json.dumps(extra, ensure_ascii=False), row_id),
            write=True)
        log.info("fetch: AgentDB 回写 msgId=%s id=%s full_path=%s status=%s"
                 " wxgf=%s decoded=%s", wx_msg_id, row_id, full_rel, merged,
                 is_wxgf, bool(decoded_path))


def _extra_dict(raw) -> dict:
    """extra_json → dict（坏 JSON 当空 dict）。"""
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        v = json.loads(raw)
        return v if isinstance(v, dict) else {}
    except (ValueError, TypeError):
        return {}
