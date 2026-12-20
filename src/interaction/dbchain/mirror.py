# -*- coding: utf-8 -*-
"""mirror.py — WAL 增量镜像服务（移植 realtime/live_watch_v2.py，实盘验证）。

原理（全部已实测，证据见 /media/task/wechatdata/Android-Wechat-DataBase/README_解密记录.md）：
- EnMicroMsg.db 逐页 AES-256-CBC 加密：compat=1（SHA1/4000 次 PBKDF2、页 1024 字节、
  HMAC-OFF）。page1 前 16 字节是 salt（明文），每页尾部 16 字节是 IV；
  解密后页尾 16 字节补零（SQLite 页内空闲区，不影响读取）。
- WAL 双读防撕裂：微信持续写 WAL，单次 cp 可能拿到撕裂副本；
  连续两次 size+md5 一致才使用，且之后仍靠 SQLite 累积校验和链兜底。
- 校验和链验证 + salt 过滤 + 只应用到最后一个提交帧：逐帧验证累积校验和，
  链断裂即停；只应用到 last commit frame，避免半个事务。
- **WAL reset ≠ 全量重同步（R2 P1-1）**：微信每次 checkpoint 都重置 WAL
  （真机实测约 61 秒一次）。salt/ckpt 变化只在「检测到缺口」时才重建镜像，
  且重建有最小间隔限流（REBUILD_MIN_INTERVAL_S）；稳态每轮只拉 WAL。
- **pull 失败必须抛（R2 P1-2）**：`AdbDevice.pull` 校验返回码、拉后比对设备
  侧 size；`_pull_wal_stable` 返回 False 时 poll_once 直接报错，绝不静默空转。
- **本地陈旧 WAL 绝不应用（R2 P0）**：`_pull_full` pull 前先删本地 `-wal/-shm`，
  且只在设备侧 `stat` 确认 WAL 存在时才 parse；否则旧 WAL 会被套到新镜像上
  → malformed → 重建又应用同一份旧 WAL（自伤循环）。
- 镜像 quick_check 失败 → 重建；每轮只做廉价校验（page1 头 + 页数），
  quick_check 降频（QUICK_CHECK_INTERVAL_S）。
- 每轮重开 sqlite 连接：镜像文件被外部改写，常开连接因页缓存看不到变化（实盘教训）。
- 游标「投递确认后才提交」（R5 修复）：poll_once 只推内存读取游标，绝不写
  state.json；下游确认投递后调 commit_cursor()/commit_watermark() 才落盘。
  重启时 initial_sync 把读取游标**回退**到持久化水位（而非抬到 max(msgId)），
  未投递区间因此重投——旧实现先落盘后投递，任一步失败即永久丢消息。
  重建镜像只由「镜像损坏/校验失败/缺口」触发，**投递失败绝不重建**。

三条铁律：设备侧命令全部只读（root cp 到 /data/local/tmp 再 pull），
不写微信目录、不以读写模式开源库、不注入微信进程。adb shell 统一 su -c。
"""
import hashlib
import json
import logging
import os
import sqlite3
import struct
import sys
import subprocess
import tempfile
import time

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

log = logging.getLogger("interaction.dbchain.mirror")

# ---------------------------------------------------------------- 默认常量
# 微信数据库密钥占位符（请通过本地配置或环境变量填入你自己的密钥）
DEFAULT_KEY = "YOUR_WECHAT_DB_KEY"
# 本机账号目录（MD5 形式的 MicroMsg 子目录）
DEFAULT_ACCOUNT_DIR = "YOUR_ACCOUNT_MD5_DIR"
# 微信源库在设备上的目录模板（只读！绝不写入）
DEVICE_DB_TEMPLATE = "/data/data/com.tencent.mm/MicroMsg/{acct}/EnMicroMsg.db"
# 设备侧中转目录（root cp 目标，与微信目录无关；实际路径带 pid，见 staging_dir()）
DEVICE_STAGING = "/data/local/tmp/dsh_dbchain"
# 加密格式参数（compat=1: SHA1/4000/页1024/HMAC-OFF）
PAGE_SIZE = 1024
RESERVE = 16
SQLITE_HDR = b"SQLite format 3\x00"
PBKDF2_ITER = 4000
# build_mirror 分块读密文（避免整库读进内存；1–4GB 库会 OOM）
BUILD_CHUNK = 4 * 1024 * 1024
# 镜像重建最小间隔（R2 P1-1：checkpoint 每分钟一次，重建限流 10 分钟）
REBUILD_MIN_INTERVAL_S = 600.0
# 廉价镜像校验（page1 头 + 页数）与 quick_check 降频间隔
#: 拉整库时要求"设备库 stat + WAL salt 前后一致"的重试次数
PULL_STABLE_TRIES = 3
#: `-shm` 页数落后多久才判定"真跟丢"（秒）。实测正常抖动十几秒内自愈，
#: 真正的丢帧是永久落后，故用"持续时间"而不是"轮数"区分。
_SHM_BEHIND_PERSIST_S = 90.0
#: WAL 重置时允许的页数差（超过才判定"重置前漏帧"）。
#: 2026-09-09：0 → 8（轮询抖动）。2026-09-17：8 → 2048。
#: 原因：账号活跃期库持续增长，checkpoint 把增长页并入设备库 → -shm nPage 增大，
#: 而稳态只做 WAL 增量、镜像页数天然落后 → 旧阈值每次 reset 都误判漏帧 →
#: 无限重建循环（实测 10 分钟 5 次全量重建）。增长是"追加式落后"，漏帧是"洞"，
#: 二者在此不可区分；真腐败由 quick_check(10s 周期) 秒级兜底，真漏帧由
#: reconcile(3min 对账) 捞回，持久性落后仍由 _shm_behind(90s) 把关。
_RESET_SHORT_TOLERANCE_PAGES = 2048
#: 落后到这个页数直接判定跟丢（安全阀，正常抖动不会这么大）
_SHM_PAGE_BIG = 2048
QUICK_CHECK_INTERVAL_S = 10.0   # 2026-09-09：300→10（quick_check 实测 0.1s，
                                # 坏了最坏 10s 就发现；之前 5 分钟才查一次）
# 设备 WAL 无变化时跳过 cp+pull（省设备写入/带宽）
WAL_SKIP_UNCHANGED = True

# 增量查询返回的字段（与 ingest 层契约对齐）
SELECT_COLS = ("msgId", "msgSvrId", "type", "isSend", "createTime",
               "talker", "content", "imgPath")


# ---------------------------------------------------------------- 纯函数（可单测）
def _decrypt_page(key, ct, iv):
    d = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    return d.update(ct) + d.finalize()


def derive_key(passphrase, salt):
    """PBKDF2-HMAC-SHA1 x4000，取前 32 字节作 AES-256 密钥（compat=1）。"""
    return hashlib.pbkdf2_hmac("sha1", passphrase.encode(), salt,
                               PBKDF2_ITER, 48)[:32]


def decrypt_page(key, page, pgno):
    """解密一页 1024 字节密文。page1 前 16 字节是明文 salt，需保留并替换文件头。"""
    if pgno == 1:
        return SQLITE_HDR + _decrypt_page(key, page[16:PAGE_SIZE - RESERVE],
                                          page[PAGE_SIZE - RESERVE:PAGE_SIZE]) \
               + b"\x00" * RESERVE
    return _decrypt_page(key, page[:PAGE_SIZE - RESERVE],
                         page[PAGE_SIZE - RESERVE:PAGE_SIZE]) + b"\x00" * RESERVE


def build_mirror(enc_path, out_path, passphrase, chunk=BUILD_CHUNK):
    """整库逐页解密建明文镜像。返回 (key, 页数)。

    R2 P2：分块读密文（默认 4MB）——旧实现 `open(enc_path).read()` 把整库读进
    内存（实测 160MB 库 +170MB RSS，1–4GB 库直接 OOM）。chunk 向下取整到页大小。
    """
    key = None
    n = 0
    step = max(PAGE_SIZE, (chunk // PAGE_SIZE) * PAGE_SIZE)
    with open(enc_path, "rb") as fin, open(out_path, "wb") as fout:
        # salt = 密文 page1 前 16 字节（明文）
        head = fin.read(16)
        if len(head) < 16:
            raise RuntimeError(f"密文库过短（{enc_path}）")
        key = derive_key(passphrase, head)
        fin.seek(0)
        while True:
            buf = fin.read(step)
            if not buf:
                break
            if len(buf) % PAGE_SIZE:
                # 尾部不足一页：按页丢弃（真实库不会出现，防脏读）
                buf = buf[:len(buf) - len(buf) % PAGE_SIZE]
                if not buf:
                    break
            out = []
            for i in range(len(buf) // PAGE_SIZE):
                out.append(decrypt_page(key, buf[i * PAGE_SIZE:(i + 1) * PAGE_SIZE],
                                        n + i + 1))
            fout.write(b"".join(out))
            n += len(buf) // PAGE_SIZE
    return key, n


def wal_checksum(data, s1, s2, little_endian):
    """SQLite WAL 累积校验和（与 sqlite3.c walChecksumBytes 一致）。"""
    fmt = "<" if little_endian else ">"
    for i in range(len(data) // 8):
        x0, x1 = struct.unpack_from(fmt + "II", data, i * 8)
        s1 = (s1 + x0 + s2) & 0xFFFFFFFF
        s2 = (s2 + x1 + s1) & 0xFFFFFFFF
    return s1, s2


def parse_wal(wal_path):
    """解析 WAL：头校验 + 逐帧累积校验和链验证 + salt 过滤。

    返回 (frames, last_commit, salt_pair, stats)：
    - frames: [(pgno, dbsize, 密文页), ...] 仅含校验链上的有效帧
    - last_commit: 最后一个提交帧（dbsize!=0）在 frames 中的下标，-1 表示无
    - salt_pair: (s1h, s2h) WAL 头盐；头撕裂时为 None
    - stats: (文件总帧数, 有效帧数)
    链断裂即停——断裂后的帧一律不用（防半个事务）。

    2026-10-20：帧头合法性校验（pgno==0 或提交帧 dbsize<pgno → 判链断裂，
    典型来源是 cp 抓到跨世代撕裂中间态）。只多两次整数比较，无额外 I/O。
    """
    wal = open(wal_path, "rb").read()
    if len(wal) < 32:
        return [], -1, None, (0, 0)
    magic, ver, psz, ckpt, s1h, s2h, c1h, c2h = struct.unpack(">IIIIIIII", wal[:32])
    if magic not in (0x377F0682, 0x377F0683) or psz != PAGE_SIZE:
        return [], -1, None, (0, 0)
    le = not (magic & 1)                      # magic 偶数=小端校验和
    hs1, hs2 = wal_checksum(wal[:24], 0, 0, le)
    if (hs1, hs2) != (c1h, c2h):
        return [], -1, (s1h, s2h), (0, 0)     # WAL 头本身撕裂
    frame_size = 24 + PAGE_SIZE
    n_frames = (len(wal) - 32) // frame_size
    s1, s2 = c1h, c2h
    frames, last = [], -1
    for i in range(n_frames):
        off = 32 + i * frame_size
        pgno, dbsize, fs1, fs2, fc1, fc2 = struct.unpack(">IIIIII", wal[off:off + 24])
        if pgno == 0 or (dbsize != 0 and dbsize < pgno):
            break              # 帧头不合法（撕裂/垃圾）→ 按链断裂处理
        ns1, ns2 = wal_checksum(wal[off:off + 8], s1, s2, le)
        ns1, ns2 = wal_checksum(wal[off + 24:off + 24 + PAGE_SIZE], ns1, ns2, le)
        if not (ns1 == fc1 and ns2 == fc2 and fs1 == s1h and fs2 == s2h):
            break                             # 校验链断裂/salt 不符
        s1, s2 = ns1, ns2
        frames.append((pgno, dbsize, wal[off + 24:off + 24 + PAGE_SIZE]))
        if dbsize != 0:
            last = len(frames) - 1
    return frames, last, (s1h, s2h), (n_frames, len(frames))


def parse_wal_salvage(wal_path, want_salt, min_index=0):
    """抢救**上一世代**的残留帧（checkpoint 重置后仍物理留在 WAL 环里）。

    背景：SQLite 的 checkpoint 重置只重写 WAL 的前 32 字节头（换 salt、ckpt+1），
    旧世代的帧数据不会被清零，只是被后续新帧按环形覆盖。于是重置后：
      - 新头 + 已写入的新世代帧 + 更早世代的残留帧（salt 与两者都不同）
    我们真正需要的是「上一次成功拉取之后、到重置之前」提交的那几帧——它们
    用的是**上一世代 salt**，正好可以用 salt 字段把它们从残留里挑出来。

    与 parse_wal 的区别：**不校验头部校验和链**（头部已被重写，链必然断），
    改为逐帧独立判断：salt 字段 == want_salt、pgno 合理、末帧 dbsize 合理。
    代价是无法检测帧内容损坏——由调用方用 quick_check 兜底。

    `min_index`：只要**槽位下标 >= min_index** 的帧。因为 WAL 是环形、槽位与
    世代内帧下标一一对应，传入「已应用到的帧下标 + 1」就能只补没应用过的部分，
    避免把旧帧重写一遍造成页面回退（实测这会直接把镜像写成 malformed）。

    返回 [(pgno, dbsize, 密文页), ...]，按文件顺序（= 提交顺序）。
    """
    try:
        with open(wal_path, "rb") as f:
            wal = f.read()
    except OSError:
        return []
    if len(wal) < 32 or want_salt is None:
        return []
    magic, ver, psz = struct.unpack(">III", wal[:12])
    if magic not in (0x377F0682, 0x377F0683) or psz != PAGE_SIZE:
        return []
    frame_size = 24 + PAGE_SIZE
    n_frames = (len(wal) - 32) // frame_size
    ws1, ws2 = int(want_salt[0]) & 0xFFFFFFFF, int(want_salt[1]) & 0xFFFFFFFF
    out = []
    _start = max(0, int(min_index))
    for i in range(_start, n_frames):
        off = 32 + i * frame_size
        if off + 24 + PAGE_SIZE > len(wal):
            break
        pgno, dbsize, fs1, fs2, _fc1, _fc2 = struct.unpack(
            ">IIIIII", wal[off:off + 24])
        if fs1 != ws1 or fs2 != ws2:
            continue                      # 不是上一世代的帧（新世代或更早残留）
        if pgno == 0 or pgno > 1 << 24:
            continue                      # 垃圾
        if dbsize != 0 and dbsize < pgno:
            continue
        out.append((pgno, dbsize, wal[off + 24:off + 24 + PAGE_SIZE]))
    return out


def parse_shm(shm_path):
    """读 SQLite wal-index 头（`-shm` 前 48 字节，**本机字节序**）。

    `-shm` 是 SQLite 自己维护的 WAL 索引，**明文**（不含数据页），里面是
    权威数字：`mxFrame`=WAL 当前有效帧数、`nPage`=库页数、salt、checkpoint
    计数。我们用它交叉校验"有没有跟丢"，比按文件大小猜帧数可靠得多。

    返回 dict 或 None（文件缺失/未初始化/页大小不符 → 调用方回退旧逻辑）。
    """
    try:
        with open(shm_path, "rb") as f:
            b = f.read(48)
    except OSError:
        return None
    if len(b) < 48 or b[12] != 1:          # isInit
        return None
    end = "<" if sys.byteorder == "little" else ">"
    try:
        sz_page, mx_frame, n_page, n_ckpt = struct.unpack(end + "HIII",
                                                          b[14:28])
        salt = struct.unpack(end + "II", b[32:40])   # 32起才是aSalt, 28是帧校验和
    except struct.error:
        return None
    if sz_page != PAGE_SIZE:               # 1 == 64K；微信是 1024
        return None
    return {"mxFrame": int(mx_frame), "nPage": int(n_page),
            "nCkpt": int(n_ckpt), "salt": (int(salt[0]), int(salt[1])),
            "szPage": int(sz_page)}


def apply_frames(mirror_path, frames, last_commit, key):
    """把有效帧解密后写入镜像（只写到最后提交帧）。返回写入页数。

    2026-09-09 决策：**不做 dbsize 截断**。虽然 WAL 语义上提交帧的 dbsize
    是提交后页数，但我们的 base 可能比 WAL 更新（设备在我们拉库与拉 WAL
    之间做了 checkpoint）——此时按旧 WAL 的 dbsize 截断会**丢掉已提交的
    数据页**。尾部多出来的空闲页只会让 quick_check 报「never used」，
    由 `_mirror_health` 当作非致命告警处理（见下），不重建。
    """
    n = 0
    with open(mirror_path, "r+b") as f:
        for i in range(last_commit + 1):
            pgno, dbsize, page = frames[i]
            f.seek((pgno - 1) * PAGE_SIZE)
            f.write(decrypt_page(key, page, pgno))
            n += 1
    return n


def patch_page1_layout(page):
    """page1 布局修补：解密后的 page1 用明文文件头替换前 16 字节 salt 区。

    独立成函数以便单测直接验证"前 16 字节 = SQLite 文件头"。
    （镜像由 decrypt_page 直接写入，此函数供测试/工具做显式布局断言。）
    """
    return SQLITE_HDR + page[16:]


def read_change_counter(path):
    """读镜像 page1 的 SQLite 文件变更计数器（header 偏移 24，大端 u32）。

    每写一次事务 SQLite 就 +1。用于判断「设备库/镜像 base 是否真的变了」，
    是 R2 P1-1「WAL reset 与缺口解耦」的判据之一。
    读不到返回 None（文件缺失/过短）。
    """
    try:
        with open(path, "rb") as f:
            head = f.read(28)
    except OSError:
        return None
    if len(head) < 28 or not head.startswith(SQLITE_HDR):
        return None
    return struct.unpack(">I", head[24:28])[0]


def mirror_sanity(path):
    """廉价镜像校验（不 O(N)）：文件头 + 页数 + page_size。返回 (ok, detail)。"""
    try:
        size = os.path.getsize(path)
    except OSError as e:
        return False, f"stat 失败 {e}"
    if size < PAGE_SIZE * 2 or size % PAGE_SIZE:
        return False, f"文件大小异常 {size}"
    try:
        with open(path, "rb") as f:
            head = f.read(100)
    except OSError as e:
        return False, f"读头失败 {e}"
    if not head.startswith(SQLITE_HDR):
        return False, "文件头不是 SQLite format 3"
    psize = struct.unpack(">H", head[16:18])[0]
    if psize != PAGE_SIZE:
        return False, f"page_size={psize} != {PAGE_SIZE}"
    return True, f"ok pages={size // PAGE_SIZE}"


def wal_header_info(wal_path):
    """读 WAL 头：返回 {"salt","ckpt","frames","n_frames","magic_ok"} 或 None。

    salt=(s1,s2) 用于识别 checkpoint 重置；ckpt 是 WAL 头里的 checkpoint
    序号（每次 checkpoint 重置 WAL 时递增）；n_frames 是文件里可见帧数。
    头不可读/撕裂返回 None（调用方据此区分「不可读」与「salt 变」）。
    """
    try:
        with open(wal_path, "rb") as f:
            hdr = f.read(32)
            size = os.fstat(f.fileno()).st_size
    except OSError:
        return None
    if len(hdr) < 32:
        return None
    magic, ver, psz, ckpt, s1h, s2h, c1h, c2h = struct.unpack(">IIIIIIII", hdr)
    if magic not in (0x377F0682, 0x377F0683) or psz != PAGE_SIZE:
        return None
    le = not (magic & 1)
    hs1, hs2 = wal_checksum(hdr[:24], 0, 0, le)
    return {"salt": (s1h, s2h), "ckpt": ckpt,
            "frames": size // (24 + PAGE_SIZE), "n_frames": size // (24 + PAGE_SIZE),
            "magic_ok": (hs1, hs2) == (c1h, c2h)}


# ---------------------------------------------------------------- 设备侧 adb 封装
class AdbDevice:
    """adb 只读交互。所有 shell 命令经 su -c 执行，只读源库。"""

    # 设备不可用/命令被拒时 adb 的特征 stderr（shell 返回码不可靠，看 stderr）
    _FATAL_MARKS = ("device not found", "no devices/emulators found",
                    "device offline", "unauthorized", "error: closed",
                    "more than one device")

    def __init__(self, adb_path, serial=None, timeout=60, user_id=0):
        self.adb_path = adb_path
        self.serial = serial
        self.timeout = timeout
        self.user_id = int(user_id)
        # 多用户设备（工作资料 User 10 等）：微信数据树在 /data/user/<uid>/，
        # /data/data 永远解析到 user 0，会静默读到别的账号的同名 acct 库。
        self.data_root = ("/data/data" if self.user_id == 0
                          else f"/data/user/{self.user_id}")

    def _base(self):
        cmd = [self.adb_path]
        if self.serial:
            cmd += ["-s", self.serial]
        return cmd

    def shell(self, cmd):
        """su -c 执行设备侧命令，返回 stdout。命令必须只读。

        R2 P2：设备掉线/未授权时 adb 仍可能 rc=0 且 stdout 为空，旧实现会把
        它当成「未找到 DB」。现在识别 stderr 特征并抛 RuntimeError。
        """
        try:
            r = subprocess.run(self._base() + ["shell", f"su -c '{cmd}'"],
                               capture_output=True, text=True,
                               timeout=self.timeout)
        except subprocess.TimeoutExpired as e:
            raise RuntimeError(f"adb shell 超时（{self.timeout}s）: {cmd}") from e
        err = (r.stderr or "").strip()
        low = err.lower()
        if any(m in low for m in self._FATAL_MARKS):
            raise RuntimeError(f"adb 设备不可用: {err or 'unknown'}（cmd={cmd}）")
        return r.stdout.replace("\r", "")

    def stat_size(self, path):
        """设备侧文件字节数；不存在返回 None。R2 P1-2：pull 后校验用。"""
        out = self.shell(f"stat -c %s \"{path}\" 2>/dev/null").strip()
        try:
            return int(out.splitlines()[0])
        except (ValueError, IndexError):
            return None

    def pull(self, remote, local):
        """adb pull。R2 P1-2：校验返回码 + 拉后校验文件大小(防止活文件被并发写产生的
        静默撕裂)。失败抛 RuntimeError。"""
        try:
            r = subprocess.run(self._base() + ["pull", remote, local],
                               capture_output=True, text=True,
                               timeout=self.timeout)
        except subprocess.TimeoutExpired as e:
            raise RuntimeError(f"adb pull 超时（{self.timeout}s）: {remote}") from e
        if r.returncode != 0:
            raise RuntimeError(
                f"adb pull 失败 rc={r.returncode}: {remote} -> {local}: "
                f"{(r.stderr or r.stdout or '').strip()[:200]}")
        # 拉后大小校验: 只对单文件 (local 不是目录) 生效。目录 pull (如 staging/. -> work_dir)
        # 走 adb pull 自带逻辑,不校验(校验会逐文件太大开销, 且 work_dir 已通过 quick_check 兜底)。
        if os.path.isdir(local):
            return True
        try:
            stat_out = subprocess.run(self._base() + ["shell", "su", "-c",
                f"stat -c %s {remote}"], capture_output=True, text=True, timeout=30)
            remote_size = int(stat_out.stdout.strip().split()[0])
            local_size = os.path.getsize(local)
            if abs(remote_size - local_size) > 4096:
                os.remove(local)
                raise RuntimeError(
                    f"adb pull 大小撕裂: 设备 {remote_size} 本地 {local_size}, 已删除")
        except Exception as e:
            raise RuntimeError(f"adb pull 后校验失败: {e}") from e
        return True

    def pull_ranged(self, remote, local, ranges):
        """多路并行区间流式拉取(exec-out dd), 把 4.4GB 拉取窗口从 ~4min 压到 ~90s,
        在活跃期拿到"无 checkpoint"快照的关键(单流 17MB/s × 4-6 路 ≈ 60-90MB/s)。
        ranges: [(offset, length), ...] 覆盖全文件。"""
        import concurrent.futures
        parts = []
        def _one(idx_off_len):
            idx, off, ln = idx_off_len
            r = subprocess.run(self._base() + ["exec-out", "su", "-mm", "-c",
                               f"dd if={remote} bs=1M skip={off} count={ln} 2>/dev/null"],
                               capture_output=True, timeout=self.timeout)
            if r.returncode != 0:
                raise RuntimeError(
                    f"range pull 失败 off={off}: rc={r.returncode}")
            expected = ln * 1048576
            if len(r.stdout) < expected - 4096:   # 文件末块不足, 容忍 4KB 边界
                raise RuntimeError(
                    f"range pull 长度异常 off={off}: got={len(r.stdout)} expected={expected}")
            return idx, r.stdout
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(ranges)) as ex:
            for idx, data in sorted(ex.map(_one, [(i, o, l) for i, (o, l) in enumerate(ranges)])):
                parts.append(data)
        with open(local, "wb") as f:
            for d in parts:
                f.write(d)
        return True

    def find_db(self, acct_dir):
        """按 acct_dir 精确定位 EnMicroMsg.db（R2 P2：不再取「最大的库」）。

        多账号设备上取最大库会静默换源；现在只认指定账号目录，找不到即抛。
        acct_dir 为空时退化为「唯一候选」语义（有且仅有一个库才返回）。
        """
        out = self.shell(
            f"for d in {self.data_root}/com.tencent.mm/MicroMsg/*/; do "
            "[ -f \"$d/EnMicroMsg.db\" ] && stat -c \"%s %n\" \"$d/EnMicroMsg.db\"; done")
        rows = [ln.split(None, 1) for ln in out.strip().splitlines() if ln.strip()]
        cands = [(int(sz), p) for sz, p in rows if p.endswith("EnMicroMsg.db")]
        if not cands:
            raise RuntimeError("设备上未找到 EnMicroMsg.db")
        if acct_dir:
            # 设备侧 glob 会带出 `.../<acct>//EnMicroMsg.db`（目录尾部斜杠），
            # 所以按「规范化后的路径段」匹配，而不是裸 endswith。
            want = f"/MicroMsg/{acct_dir}/EnMicroMsg.db"
            norm = [p.replace("//", "/") for _, p in cands]
            hit = [p for p in norm if p.endswith(want)]
            if not hit:
                raise RuntimeError(
                    f"设备上未找到账号 {acct_dir} 的 EnMicroMsg.db"
                    f"（候选 {[p for _, p in cands]}）")
            return hit[0]
        if len(cands) > 1:
            raise RuntimeError(
                f"设备上有 {len(cands)} 个账号库，未指定 acct_dir 拒绝猜："
                f"{[p for _, p in cands]}")
        return cands[0][1]


# ---------------------------------------------------------------- 镜像服务
class WxMirror:
    """微信数据库 WAL 增量镜像服务。

    游标语义（R5 修复：投递确认后才提交，绝不用重同步掩盖丢消息）：

    - **读取游标** `last_msg_id`（内存）：poll_once 每返回一批就推进到该批
      max(msgId)，保证同一批不会在一次运行内重复返回。
    - **持久化游标** `committed_msg_id`（state.json: last_msgId）：只有下游
      确认投递（ingest 落库 + 回调）之后，由 commit_cursor() 才写盘。
    - 两者分离 ⇒ 读了一批但没投递成功时，重启后 last_msg_id 从
      committed_msg_id 起步，未投递区间**重投**（幂等重放只保证不重复，
      本机制才保证不丢）。

    用法：
        m = WxMirror(adb_path=..., key=..., work_dir=...)
        m.initial_sync()
        msgs = m.poll_once()          # -> [ {msgId, msgSvrId, ...}, ... ]
        m.commit_cursor(max_id_delivered)   # 投递确认后才提交（必需！）
        m.run(callback, stop_event)   # 服务循环：callback 返回后自动 commit
        m.close()                     # 默认 flush 未提交区间（见 close 文档）

    调用方**必须**在投递成功后调 commit_cursor()；只有 run(callback, ...)
    会在 callback 正常返回后自动 commit（异常返回则不 commit）。
    """

    def __init__(self, adb_path, work_dir, key=DEFAULT_KEY,
                 acct_dir=DEFAULT_ACCOUNT_DIR, serial=None,
                 poll_interval=1.5, adb=None, lock=True, user_id=0):
        self.key_passphrase = key
        self.acct_dir = acct_dir
        self.work_dir = work_dir
        self.poll_interval = poll_interval
        self.device = adb or AdbDevice(adb_path, serial, user_id=user_id)
        # 启动时清理上次崩溃留下的设备 staging 残留(防止 4GB×N 累积撑爆 /data)
        try:
            self.device.shell("rm -rf /data/local/tmp/dsh_dbchain.* 2>/dev/null")
        except Exception as e:
            log.warning("启动清理 staging 残留失败: %s", e)
        self.mirror_path = os.path.join(work_dir, "mirror.db")
        self.state_path = os.path.join(work_dir, "state.json")
        self._key = None
        self._salt = None
        self._device_db = None
        self.last_msg_id = 0          # 读取游标（内存）
        self.committed_msg_id = 0     # 持久化游标（投递确认水位）
        self.meta = {}                # 持久化元数据（见 _load_state 文档）
        self._last_wal_applied = None  # 已应用过的设备 WAL 指纹 (size, mtime)
        self._last_rebuild_ts = None
        self._last_quick_check_ts = None
        self._log_ts = {}
        self._lock_fd = None
        os.makedirs(work_dir, exist_ok=True)
        if lock:
            self._lock_work_dir()
        # 启动即读盘：poll_once 在没有 initial_sync 的路径上也不会从 0 重放
        self._load_state()

    # ---------------------------------------------------------- 通用小工具
    def _log_throttled(self, key, level, msg, *args, interval=300.0):
        """同一 key 的日志每 interval 秒最多一条（R2 P2：掉线时 5.7 万条/天）。"""
        now = time.time()
        if now - self._log_ts.get(key, 0.0) < interval:
            return
        self._log_ts[key] = now
        log.log(level, msg, *args)

    def staging_dir(self):
        """设备侧中转目录（带 pid，R2 P2：多实例并发不互踩）。"""
        return f"{DEVICE_STAGING}.{os.getpid()}"

    def _lock_work_dir(self):
        """work_dir 独占锁（flock，R2 P2：防两个进程共写 mirror.db/state.json）。"""
        path = os.path.join(self.work_dir, ".lock")
        fd = open(path, "w")
        try:
            import fcntl
            fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as e:
            fd.close()
            raise RuntimeError(
                f"work_dir 已被其他进程占用（{path}）；"
                "同机多实例请用不同 work_dir") from e
        except (ImportError, OSError):
            # 无 fcntl（非 POSIX）或文件系统不支持：退化为不锁，不阻塞
            log.warning("work_dir 加锁不可用，跳过（%s）", path)
        self._lock_fd = fd

    def _release_lock(self):
        fd = getattr(self, "_lock_fd", None)
        if fd is not None:
            try:
                fd.close()
            except OSError:
                pass
            self._lock_fd = None

    # ---------------------------------------------------------- 状态持久化
    def _load_state(self):
        """读 state.json：持久化游标 + 元数据。

        - 文件不存在 → 首次运行（游标 0，由 initial_sync 初始化到镜像 max）。
        - 文件损坏 → **保守沿用镜像 max 作为水位**（R2 P2）：绝不静默归零再抬到
          设备 max，否则停机期间的消息会被整段跳过。镜像不存在时退化为 0。
        - 恢复项（W5 要求：重启必须续跑，不得全量重建）：
          `lastMsgId`（已投递水位）、`read_msg_id`（内存读游标）、`salt`
          （WAL 盐）、`meta` 里的设备库/WAL 指纹、WAL 头 ckpt 快照、
          镜像 base 校验、上次成功应用的帧数。
        """
        if not os.path.exists(self.state_path):
            return
        try:
            with open(self.state_path, encoding="utf-8") as f:
                st = json.load(f)
            self.committed_msg_id = int(st.get("lastMsgId", 0))
            if st.get("read_msg_id") is not None:
                self.last_msg_id = int(st["read_msg_id"])
            else:
                self.last_msg_id = self.committed_msg_id
            meta = st.get("meta")
            self.meta = dict(meta) if isinstance(meta, dict) else {}
            # 2026-10-20：self._salt 的权威来源是 meta.wal_progress.salt（=
            # 镜像实际应用到的世代基线）。旧版 _accept_wal_reset/0帧投毒路径
            # 曾只抬 self._salt 不动 wal_progress，重启后两者分叉：poll 用
            # self._salt 守门、缺口判据用 wal_progress.salt，同世代会被误判
            # 「盐值变化」而永久跳过摄取（10-20 16:36 实测卡死 5 分钟）。
            # 以 wal_progress 为准；缺失时才回退旧顶层 salt 字段。
            _prog0 = self.meta.get("wal_progress") or {}
            _psalt = _prog0.get("salt")
            if isinstance(_psalt, (list, tuple)) and len(_psalt) == 2:
                self._salt = tuple(int(x) for x in _psalt)
            else:
                salt = st.get("salt")
                if isinstance(salt, (list, tuple)) and len(salt) == 2:
                    self._salt = tuple(int(x) for x in salt)
            if self.meta.get("wal_stat"):
                self._last_wal_applied = tuple(self.meta["wal_stat"])
        except Exception:
            cur = 0
            if os.path.exists(self.mirror_path):
                try:
                    cur = self._mirror_max_msg_id()
                except Exception:  # noqa: BLE001 — 镜像也不可读时退化为 0
                    cur = 0
            self.committed_msg_id = cur
            self.last_msg_id = cur
            self._salt = None
            self.meta = {}
            self._last_wal_applied = None
            log.warning("state.json 损坏，保守沿用镜像 max msgId=%d 作为水位"
                        "（不归零重放、也不跳过停机期消息）", cur)

    def _save_state(self):
        """原子写 state.json（tmp + os.replace；exFAT 上 rename 可用，硬链接不行）。

        写入：`lastMsgId`（已投递水位）、`read_msg_id`（内存读游标快照）、
        `salt`（WAL 盐）、`meta`（设备库/WAL 指纹、WAL 头 ckpt、镜像 base
        校验、上次应用帧数）——重启后据此续跑，不重建镜像。
        """
        payload = {"lastMsgId": int(self.committed_msg_id),
                   "read_msg_id": int(self.last_msg_id),
                   "salt": list(self._salt) if self._salt else None,
                   "meta": dict(self.meta or {})}
        fd, tmp = tempfile.mkstemp(dir=self.work_dir, prefix=".state_", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f)
            os.replace(tmp, self.state_path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    # ---------------------------------------------------------- 元数据（meta）
    def _stat_fields(self, path):
        """设备侧 stat：返回 (size, mtime_sec, mtime_nsec) 或 None。

        注意引号陷阱：`AdbDevice.shell` 把命令包进 `su -c '...'`，命令里的单引号
        会被外层 shell 吃掉，`stat -c '%s %Y'` 实际变成 `stat -c %s %Y`
        （`%Y` 被当文件名，输出只剩 size）。所以格式串用 `\\ ` 转义空格、不加引号：
        `stat -c %s\\ %Y\\ %y` —— 真机实测可用（含纳秒）。
        """
        out = self.device.shell(
            f'stat -c %s\\ %Y\\ %y "{path}" 2>/dev/null').strip()
        if not out:
            return None
        parts = out.split()
        if len(parts) < 2:
            return None
        nsec = 0
        # `%y` = "YYYY-MM-DD HH:MM:SS.<nsec> <tz>"；nsec 可能独立成段
        frac = ""
        for tok in parts[2:]:
            if "." in tok:
                frac = tok.split(".")[1]
                break
            if tok.isdigit() and len(tok) >= 6:
                frac = tok
                break
        if frac:
            nsec = int((frac + "000000000")[:9])
        try:
            return (int(parts[0]), int(parts[1]), nsec)
        except ValueError:
            return None

    def _device_db_stat(self, db_path):
        """设备侧源库指纹 (size, mtime_sec, mtime_nsec)；不可读返回 None。

        W5 要求：重启后续跑而不是全量重建——只有「设备库 stat 变了 且 WAL 有
        缺口」才重建；stat 没变就是同一份库，镜像 base 依然有效。
        """
        return self._stat_fields(db_path)

    def _snapshot_safe(self, db_path):
        """冻结后判定「主库 + WAL + shm 三件套」能否安全重建出干净镜像。

        返回 (safe: bool, detail: str, mx_frame: int)。

        判据（以设备 -shm 的权威字段为准，全部读设备侧原始字节，不解密）：
          a) shm.mxFrame == 0 → checkpoint 已完成、主库自包含（WAL 空）→ 最安全，
             重建时只需解密主库、零 WAL 重放；
          b) shm.salt == WAL 头 salt 且 WAL 头校验通过 → 理论可完整重放，
             但实测仍可能踩到「头已写、帧未落」的窗口，只作次优；
          c) 其它（盐值不一致 / 头撕裂 / 不可读）→ checkpoint 中间态，禁止使用。
        """
        try:
            shm_hex = self.device.shell(
                f"dd if={db_path}-shm bs=1 count=48 2>/dev/null | od -An -tx1")
            wal_hex = self.device.shell(
                f"dd if={db_path}-wal bs=1 count=32 2>/dev/null | od -An -tx1")
        except Exception as e:  # noqa: BLE001
            return False, f"读取失败: {e}", -1
        try:
            shm = bytes.fromhex("".join(shm_hex.split())[:96])
            wal = bytes.fromhex("".join(wal_hex.split())[:64])
        except ValueError as e:
            return False, f"hex 解析失败: {e}", -1
        if len(shm) < 48:
            return False, "shm 不可读（未初始化？）", -1
        if shm[12] != 1:
            return False, "shm isInit=0", -1
        end = "<" if sys.byteorder == "little" else ">"
        try:
            _sz_page, mx_frame, n_page, _n_ckpt = struct.unpack(end + "HIII", shm[14:28])
        except struct.error as e:
            return False, f"shm 解析失败: {e}", -1
        shm_salt_raw = shm[32:40]
        if mx_frame == 0:
            return True, f"checkpoint 已完成（mxFrame=0, nPage={n_page}）", 0
        if len(wal) < 32:
            return False, "WAL 头不可读", mx_frame
        magic, _ver, psz, ckpt, s1h, s2h, c1h, c2h = struct.unpack(">IIIIIIII", wal[:32])
        if magic not in (0x377F0682, 0x377F0683) or psz != PAGE_SIZE:
            return False, "WAL 头魔数/页大小异常", mx_frame
        le = not (magic & 1)
        hs1, hs2 = wal_checksum(wal[:24], 0, 0, le)
        if (hs1, hs2) != (c1h, c2h):
            return False, "WAL 头校验失败（撕裂中间态）", mx_frame
        # 注意：WAL 头 salt 是大端序，shm 的 aSalt 是本机小端序，
        # 比较**原始字节**才正确（按整数比较会永远"不一致"）。
        if wal[16:24] != shm_salt_raw:
            return False, (f"盐值不一致 wal={wal[16:24].hex()} "
                           f"shm={shm_salt_raw.hex()}"), mx_frame
        return True, f"WAL 可重放（mxFrame={mx_frame}, ckpt={ckpt}）", mx_frame

    def _device_shm_salt(self):
        """设备 -shm 当前世代 salt(偏移28的8字节hex)。跨世代拷贝防护用。"""
        if not self._device_db:
            return None
        try:
            out = self.device.shell(
                f"dd if={self._device_db}-shm bs=1 skip=32 count=8 2>/dev/null "
                f"| od -An -tx1")
        except Exception:
            return None
        hx = "".join(str(out).split())
        return hx if len(hx) >= 16 else None

    def _device_wal_stat(self, wal_path):
        """设备侧 WAL 指纹 (size, mtime_sec, mtime_nsec)；不可读返回 None。

        纳秒级 mtime 很关键：微信可能在同一秒内追加/重写 WAL，秒级 mtime
        不足以判「没变」，会漏掉真实更新（跳过优化必须无漏判）。
        """
        return self._stat_fields(wal_path)


    # ---------------------------------------------------------- 设备拉取
    def _pull_full(self, db_path):
        """root cp 整库+wal+shm 到中转目录再 pull（只读源库）。

        返回 {"wal": bool, "wal_stat": (size,mtime)|None}：**只有设备侧 stat
        确认 WAL 真的存在**才返回 wal=True（R2 P0：否则本地残留的旧 WAL 会被
        套到新镜像上 → malformed → 重建又应用同一份旧 WAL 的自伤循环）。

        R2 P1-2：pull 失败由 AdbDevice.pull 抛错；拉后比对设备侧 size。
        R2 P2：中转目录带 pid；pull 前后都清本地 `-wal/-shm`。
        """
        st = self.staging_dir()
        # 设备侧先把 WAL 指纹取好（pull 之后再 stat 可能已被 checkpoint 改写）
        dev_wal = f"{db_path}-wal"
        # 2026-09-09 根因修复：**拉取期间设备库/WAL 不得变动**。
        # 微信每 15–30s checkpoint 一次（把 WAL 帧搬进主库 + 换 salt），而拉
        # 160MB 要 ~4.7s——落在这个窗口里的概率不低。一旦发生，我们拿到的
        # "旧主库 + 新 WAL"不是同一代，套用后镜像自相矛盾（真机实测反复
        # malformed）。故：拉前/拉后各取一次 库 stat + WAL 头 salt，变了就重拉。
        stable = False
        # 2026-11-04 修复：冻结必须覆盖 user0 微信的**全部**进程（main/:push/:tools/
        # :appbrand 等，它们都可能持有 db 并触发 checkpoint），且必须自证生效。
        #
        # 三重历史教训：
        # 1) `pkill -u 10195` 在 toybox 上匹配不到 Android uid（静默无效）；
        # 2) `pidof com.tencent.mm com.tencent.mm:push` 只覆盖两个进程名，
        #    主号起了 :tools/:appbrand 子进程时冻结形同虚设；
        # 3) 在 `su -c '...'` 里写 `awk '{print $1}'` 会被外层单引号截断，
        #    PID 列表变成空串 → kill 收到空参数 → 冻结从来没真正生效过
        #    （实测 142s 的 4.8GB dd 窗口里 mtime+salt 双双变化，于是每天
        #    226 次重建全是撕裂快照，约 1TB/天 USB 传输）。
        # 现在：PC 侧解析 `ps -A -o PID,USER` 拿到 PID，再下一条无引号命令冻结，
        # 并回读 STAT 校验 T 状态。
        def _u0_pids():
            out = self.device.shell("ps -A -o PID,USER") or ""
            pids = []
            for ln in out.splitlines():
                parts = ln.split()
                if len(parts) >= 2 and parts[1] == "u0_a195":
                    pids.append(parts[0])
            return pids

        def _freeze(sig):
            """sig: -STOP / -CONT。返回成功下发的 PID 数。"""
            pids = _u0_pids()
            if not pids:
                return 0
            self.device.shell("kill " + sig + " " + " ".join(pids))
            return len(pids)

        try:
            n = _freeze("-STOP")
            time.sleep(0.6)
            n2 = _freeze("-STOP")          # 补冻期间新 fork 的子进程
            frozen = 0
            for ln in (self.device.shell("ps -A -o PID,USER,STAT") or "").splitlines():
                parts = ln.split()
                if len(parts) >= 3 and parts[1] == "u0_a195" and parts[2].startswith("T"):
                    frozen += 1
            log.info("_pull_full: 冻结 user0 微信（%d+%d 个 PID，T 状态 %d 个）",
                     n, n2, frozen)
            # 2026-11-04：冻结必须覆盖**全部** u0 进程，否则拷贝窗口内微信仍可能
            # checkpoint（实测 db mtime/salt 在窗口内变化 → 撕裂快照 → malformed）。
            # 这里是廉价校验（只读 ps），不通过就解冻重来，别浪费 45s 的 4.5GB dd。
            _expect = len(_u0_pids())
            _tries = 0
            while frozen < _expect and _tries < 5:
                _tries += 1
                _freeze("-CONT")
                time.sleep(0.8)
                _freeze("-STOP")
                time.sleep(0.5)
                _freeze("-STOP")
                frozen = 0
                for ln in (self.device.shell("ps -A -o PID,USER,STAT") or "").splitlines():
                    _p = ln.split()
                    if len(_p) >= 3 and _p[1] == "u0_a195" and _p[2].startswith("T"):
                        frozen += 1
                _expect = max(_expect, len(_u0_pids()))
                log.info("_pull_full: 补冻重试 %d/5（T=%d/%d）", _tries, frozen, _expect)
            if frozen < _expect:
                log.warning("_pull_full: 冻结覆盖不足（T=%d/%d），仍按现状拷贝"
                            "（quick_check 兜底）", frozen, _expect)
            # 2026-11-04 第二层修复：**冻结 ≠ 一致**。
            # SIGSTOP 会把微信停在任意指令上——若恰好停在 checkpoint 的
            # 「已合并部分页、WAL 头还没重写」中间态，主库既不自洽、WAL 又因
            # 盐值撕裂而 replay 0 帧，重建出来的镜像必然 malformed（实测：
            # 树页 btreeInitPage 报错 + 尾部大量 never used）。
            # 唯一无歧义的时机是 checkpoint 刚完成、shm.mxFrame==0 时：
            # 主库自包含、WAL 里没有待重放帧，解密主库即可得到完整一致镜像。
            # 因此：循环「冻结→判定→不满足就解冻等 2.5s」，最多等 ~25s。
            safe, why, mx = self._snapshot_safe(db_path)
            for _try in range(10):
                if safe and mx == 0:
                    break
                log.info("_pull_full: 等待 checkpoint 完成（%s，第 %d 次）", why, _try + 1)
                _freeze("-CONT")
                time.sleep(2.5)
                _freeze("-STOP")
                time.sleep(0.5)
                _freeze("-STOP")
                safe, why, mx = self._snapshot_safe(db_path)
            if not (safe and mx == 0):
                log.warning("_pull_full: 等不到 mxFrame=0 的干净窗口（%s），"
                            "按当前快照拷贝（quick_check 兜底）", why)
            else:
                log.info("_pull_full: 干净窗口就绪（%s）", why)
            before_db = self._device_db_stat(db_path)
            before_salt = self._device_wal_salt(dev_wal)
            wal_stat = self._device_wal_stat(dev_wal)
            cmd = (
                "rm -rf " + st + " 2>/dev/null; "
                "mkdir -p " + st + "; "
                "chmod 755 " + st + "; "
                "for f in " + db_path + " " + dev_wal + " " + db_path + "-shm; do "
                'dd if="$f" of="' + st + '/$(basename $f)" 2>/dev/null; '
                "done; "
                "chmod -R a+rX " + st
            )
            self.device.shell(cmd)
            after_db = self._device_db_stat(db_path)
            after_salt = self._device_wal_salt(dev_wal)
            if (before_db == after_db and before_salt == after_salt
                    and before_salt is not None):
                stable = True
        finally:
            _freeze("-CONT")
            _freeze("-CONT")               # 兜底：防止补冻期新进程残留 STOP
        if not stable:
            # 2026-11-04：以前这里"按最后一次使用"——把撕裂快照解密成镜像，
            # 结果 malformed → 再重建 → 再撕裂，一天 226 次。现在直接放弃本轮，
            # 现有健康镜像继续服务，下一轮再试（配合残留帧抢救，重建本就该罕见）。
            log.warning("_pull_full: 快照窗口内设备库/WAL 有变化"
                        "（db %s->%s salt %s->%s），按现状使用（quick_check 兜底）",
                        before_db, after_db, before_salt, after_salt)
        # 清本地陈旧副本：设备 checkpoint 后已无 -wal 时，旧 WAL 必须消失
        for suffix in ("-wal", "-shm"):
            local = os.path.join(self.work_dir, f"EnMicroMsg.db{suffix}")
            if os.path.exists(local):
                try:
                    os.remove(local)
                except OSError:
                    log.warning("_pull_full: 清理陈旧 %s 失败", local)
        # 保守回滚到 staging + adb pull 并行 dd 会卡死 adb 通道 + 末尾块对齐边界不可靠;
        # 接受 3-5 分钟快照窗口(活跃期会反复重拉, 世代守卫 + quick_check 兜底)
        #
        # 2026-11-04：设备 WAL 可能在冻结窗口内被 checkpoint 删除（RESTART
        # checkpoint 会 unlink -wal）。此时 `adb pull {st}/.` 会因为无法复制
        # EnMicroMsg.db-wal 整体 rc=1 失败——但主库此刻恰恰是自包含的，
        # 属于最理想的重建时机。故先探测 staging 里是否有 wal，没有就只拉主库。
        st_wal_size = self.device.stat_size(f"{st}/EnMicroMsg.db-wal")
        if st_wal_size is None:
            log.info("_pull_full: staging 无 WAL（checkpoint 已删除）→ 只拉主库")
            self.device.pull(f"{st}/EnMicroMsg.db",
                             os.path.join(self.work_dir, "EnMicroMsg.db"))
            try:
                self.device.pull(f"{st}/EnMicroMsg.db-shm",
                                 os.path.join(self.work_dir, "EnMicroMsg.db-shm"))
            except Exception:  # noqa: BLE001 — shm 可选
                pass
            wal_stat = None
        else:
            self.device.pull(f"{st}/.", self.work_dir)
        # 拉完立刻释放设备 staging (4GB 残留会撑爆 /data); 即使 pull 抛错,
        # 上一行的 adb pull 已抛 RuntimeError, 不会到这一行; 但 try/except 兜底
        # 确保设备侧不被遗留. 必须用 su -c 因 staging dir 由 root 创建.
        try:
            self.device.shell(f"su -c 'rm -rf {st}'")
        except Exception:  # noqa: BLE001
            log.warning("_pull_full: 清理设备 staging %s 失败", st)
        # 拉后核对：设备侧有 WAL 就必须在本地看到同样大小
        local_wal = os.path.join(self.work_dir, "EnMicroMsg.db-wal")
        have_wal = False
        if wal_stat is not None:
            if not os.path.exists(local_wal):
                raise RuntimeError(
                    f"设备侧存在 WAL 但 pull 后本地缺失（{local_wal}）")
            got = os.path.getsize(local_wal)
            if got != wal_stat[0]:
                raise RuntimeError(
                    f"WAL pull 不完整：设备 {wal_stat[0]} 字节 / 本地 {got} 字节")
            have_wal = True
        elif os.path.exists(local_wal):
            # 设备侧已无 WAL，但本地仍有（pull 不删多余文件）→ 立刻清掉，
            # 绝不让它进入 parse/apply
            log.warning("_pull_full: 设备无 WAL 但本地存在，清理 %s", local_wal)
            try:
                os.remove(local_wal)
            except OSError:
                pass
        return {"wal": have_wal, "wal_stat": wal_stat}

    def _device_wal_salt(self, wal_path):
        """设备侧 WAL 头 salt（偏移 16 起的 8 字节，十六进制串）；不可读 None。

        用于判断"拉整库期间有没有发生 checkpoint"（checkpoint 必换 salt）。
        """
        try:
            out = self.device.shell(
                f"dd if={wal_path} bs=1 skip=16 count=8 2>/dev/null "
                f"| od -An -tx1")
        except Exception:  # noqa: BLE001 — 取不到就当"未知"，不阻断
            return None
        hexs = "".join(str(out).split())
        return hexs if len(hexs) >= 16 else None

    def _pull_wal_stable(self, wal_path, tries=4):
        """拉 WAL（双读 size+md5 一致防撕裂）。

        返回 (status, reason, dev_stat)：
        - ("ok", "", (size,mtime))           本地 WAL 已就绪
        - ("unchanged", "", dev_stat)        设备 WAL 指纹未变（R2 P2：跳过 cp+pull）
        - ("no_wal", "", None)               设备侧没有 WAL（本地副本已清）
        - ("failed", 原因, dev_stat)         拉取失败/撕裂（R2 P1-2：调用方须报错）
        """
        local = os.path.join(self.work_dir, "EnMicroMsg.db-wal")
        dev_stat = self._device_wal_stat(wal_path)
        if dev_stat is None:
            # 设备侧无 WAL：清掉本地副本，返回 no_wal（旧实现此处会静默用旧副本）
            if os.path.exists(local):
                try:
                    os.remove(local)
                except OSError:
                    pass
            self._last_wal_applied = None
            return "no_wal", "", None
        if (WAL_SKIP_UNCHANGED and self._last_wal_applied == dev_stat
                and os.path.exists(local)
                and os.path.getsize(local) == dev_stat[0]):
            return "unchanged", "", dev_stat

        # 2026-09-09 修复（重建风暴）：shm 必须在**拷贝 WAL 之前**拉。
        # 旧顺序 WAL 先、shm 后，shm.nPage 会把"WAL 快照之后新写入的页"也算
        # 进来，于是每轮重置都判"漏帧"→ 每 9~25s 重建一次（实测 8 分钟 10 次、
        # 每次拉 160MB）。先拉 shm 后，nPage 是"这份 WAL 之前"的下界，正常
        # 情况恒有 镜像页数 >= nPage；WAL 未变时仍直接返回（不额外拉取）。
        self._pull_shm_best_effort(wal_path)

        st = self.staging_dir()
        prev = None
        last_reason = "未知"
        for _ in range(max(1, tries)):
            try:
                self.device.shell(f"cp -f {wal_path} {st}.wal; chmod 666 {st}.wal")
                self.device.pull(f"{st}.wal", local)
            except Exception as e:  # noqa: BLE001 — 统一转成 failed 状态
                last_reason = f"pull 失败: {e}"
                log.warning("_pull_wal_stable: %s", last_reason)
                time.sleep(0.15)
                continue
            if not os.path.exists(local):
                last_reason = "pull 后本地文件缺失"
                continue
            size = os.path.getsize(local)
            if size != dev_stat[0]:
                last_reason = f"大小不符 设备 {dev_stat[0]} / 本地 {size}"
                time.sleep(0.15)
                continue
            with open(local, "rb") as f:
                d = f.read()
            sig = (len(d), hashlib.md5(d).hexdigest())
            if sig == prev:
                return "ok", "", dev_stat
            prev = sig
            time.sleep(0.15)
        return "failed", last_reason, dev_stat

    def _pull_shm_best_effort(self, wal_path):
        """顺带拉 `-shm`（32KB 明文 wal-index）；失败只降级、绝不影响主流程。

        用途：`parse_shm` 拿权威 mxFrame/nPage 做丢帧交叉校验。同一条 shell
        命令里 cp，只多一次 pull（~100ms），失败就当没有。
        """
        shm_dev = f"{wal_path[:-4]}-shm"
        shm_local = os.path.join(self.work_dir, "EnMicroMsg.db-shm")
        st = self.staging_dir()
        try:
            self.device.shell(f"cp -f {shm_dev} {st}.shm 2>/dev/null; "
                              f"chmod 666 {st}.shm 2>/dev/null")
            self.device.pull(f"{st}.shm", shm_local)
        except Exception:  # noqa: BLE001 — 没有 shm 也能跑（回退旧判据）
            log.debug("_pull_shm_best_effort: shm 不可用（降级）")

    # ---------------------------------------------------------- 镜像查询
    def _query(self, sql, args=()):
        """每轮重开只读连接：镜像被外部改写，常开连接看不到变化。"""
        c = sqlite3.connect(f"file:{self.mirror_path}?mode=ro", uri=True)
        try:
            return c.execute(sql, args).fetchall()
        finally:
            c.close()

    def _mirror_health(self, force=False):
        """镜像健康检查，返回 (ok, detail)。

        每轮廉价校验（page1 头+页数），`PRAGMA quick_check(1)` 降频：
        R2 P2 —— quick_check 是 O(库大小)（实测 0.137s/次），轮询里每轮跑
        纯浪费；改为每次 `mirror_sanity` + 每 QUICK_CHECK_INTERVAL_S 一次
        quick_check（force=True 时强制跑）。
        """
        ok, detail = mirror_sanity(self.mirror_path)
        if not ok:
            return False, detail
        now = time.time()
        if (not force and self._last_quick_check_ts is not None
                and now - self._last_quick_check_ts < QUICK_CHECK_INTERVAL_S):
            return True, "sanity ok（quick_check 未到期）"
        self._last_quick_check_ts = now
        try:
            res = self._query("PRAGMA quick_check")
        except Exception as e:  # noqa: BLE001
            return False, f"quick_check 异常: {e}"
        if res and res[0][0] == "ok":
            return True, "quick_check ok"
        # 2026-09-09：quick_check(1) 只看第一条信息，可能只是良性的
        # 「never used」（WAL 写入留下的空闲页）→ 旧实现据此反复触发重建。
        # 现在区分致命/非致命：只有页级损坏才算坏；索引条目数不符只告警
        # （本链路只按 msgId 主键读 message，不碰那些二级索引）。
        text = "\n".join(str(r[0]) for r in res)
        fatal = [ln for ln in text.splitlines()
                 if "error code" in ln or "malformed" in ln.lower()]
        if fatal:
            return False, f"quick_check 致命损坏: {fatal[:1]}"
        soft = [ln for ln in text.splitlines() if ln.strip()]
        if soft:
            self._log_throttled(
                "qc_soft", logging.WARNING,
                "镜像 quick_check 非致命告警（%d 条，如 never used / 索引条目"
                "数不符）：%s", len(soft), soft[:2])
        return True, "quick_check ok（含 %d 条非致命告警）" % len(soft)

    def _quick_check_ok(self, force=False):
        """兼容旧签名：返回 bool（`scripts/dbchain_smoke.py` 用 bool() 包过）。"""
        return self._mirror_health(force=force)[0]

    # ---------------------------------------------------------- 公共 API
    def _rebuild_mirror(self, reason="", persist=True):
        """重建镜像本体（拉整库+WAL → 解密 → 应用有效帧）。

        **不动游标**：游标只由 initial_sync/_load_state/commit_cursor 管。
        只有「镜像本身损坏/校验失败/检出缺口/设备库被换」才该走这里；
        投递失败禁止调用（否则等于用重同步掩盖丢消息）。

        R2 P0：**只在设备侧确认有 WAL 时**才 parse/apply（`_pull_full` 返回的
        `wal` 为真），且 pull 前已清本地旧副本 → 旧 WAL 永远不会被套到新镜像。
        R2 P1-1：记录重建时间用于限流，并落盘 base 校验/帧数供缺口判据。
        """
        db_path = self.device.find_db(self.acct_dir)
        log.info("mirror 重建（%s）: 设备库 %s", reason or "unspecified", db_path)
        db_stat = self._device_db_stat(db_path)       # 重建前取指纹（pull 后可能变）
        try:
            info = self._pull_full(db_path)
        except Exception as e:  # noqa: BLE001 — 拿不到一致快照：放弃本轮，保留现役镜像
            log.warning("mirror 重建放弃：%s", e)
            self._last_rebuild_ts = time.time()       # 计入限流，避免紧循环重试
            return False
        self._device_db = db_path
        enc = os.path.join(self.work_dir, "EnMicroMsg.db")
        self._key, pages = build_mirror(enc, self.mirror_path, self.key_passphrase)
        wal = os.path.join(self.work_dir, "EnMicroMsg.db-wal")
        self.meta["rebuild_ts"] = time.time()
        self.meta["pages"] = pages
        self.meta["base_cc"] = read_change_counter(self.mirror_path)
        self.meta["device_db"] = db_path
        self.meta["device_db_stat"] = list(db_stat) if db_stat else None
        if info.get("wal"):
            frames, last, self._salt, stat = parse_wal(wal)
            apply_frames(self.mirror_path, frames, last, self._key)
            whdr = wal_header_info(wal) or {}
            self.meta["wal_ckpt"] = whdr.get("ckpt")
            # seen/applied 同口径（都用「有效帧数」）：设备 WAL 会被预分配
            # （实测 512KB=500 帧、有效仅 96 帧），用文件大小推出的帧数与
            # 有效帧数比较会永远判"没跟平"→ 每 10 分钟重建镜像、期间不摄取
            # 消息（2026-09-09 上线实测）。
            self.meta["seen_frames"] = stat[1]
            self.meta["applied_frames"] = stat[1]
            self.meta["applied_commit"] = last
            self._record_wal_progress(self._salt, whdr, stat, last)
            self.meta["wal_stat"] = list(info.get("wal_stat") or [])
            self._last_wal_applied = tuple(info.get("wal_stat") or []) or None
            log.info("mirror 重建: %d 页镜像 + %d WAL 帧(有效 %d, 提交至 %d) ckpt=%s",
                     pages, stat[0], stat[1], last, whdr.get("ckpt"))
        else:
            self._salt = None
            self.meta["wal_ckpt"] = None
            self.meta["applied_frames"] = 0
            self.meta["wal_stat"] = []
            self._last_wal_applied = None
            log.info("mirror 重建: %d 页镜像（设备侧无 WAL）", pages)
        self._last_rebuild_ts = time.time()
        if persist:
            try:
                # 只有「首次运行」（还没有 state.json）才允许把水位初始化到
                # 镜像 max；否则**绝不**抬水位——那会丢掉未投递区间（R5 红线）。
                if not os.path.exists(self.state_path):
                    cur = self._mirror_max_msg_id()
                    if self.committed_msg_id < cur:
                        self.committed_msg_id = cur
                self._save_state()
            except Exception:  # noqa: BLE001 — 元数据落盘失败不影响镜像可用
                log.exception("_rebuild_mirror: meta 落盘失败")
        return True

    #: 这些原因属于"镜像已经不可用"，必须**绕过限流**立刻重建
    _URGENT_REASONS = ("quick_check", "校验失败", "malformed", "损坏")
    #: WAL 世代缺口重建的独立限流：世代重置在活跃期可能数十秒一次，沿用
    #: 600s 会把消息延迟最多 10 分钟。重建 ≈ 90s，90s 间隔是正确性必需的
    #: （世代重置后唯一安全的续跑方式是重建），仅持续活跃期达到该占空比；
    #: 空闲期无世代重置，零影响。
    _REBUILD_GAP_MIN_INTERVAL_S = 90.0
    #: 2026-11-04：残留帧抢救（salvage）实现已完成并在真机触发成功（82/106/21 帧），
    #: 但应用后仍会出现 malformed —— 环形槽位与世代内帧下标的对应关系在多次重置
    #: 后不成立，导致旧帧覆盖新页。**默认关闭**，待用「逐页对账」验证后再启用。
    _SALVAGE_ENABLED = False

    def _rebuild_throttled(self, reason, persist=True, min_interval=None):
        """限流重建（R2 P1-1）：REBUILD_MIN_INTERVAL_S 内不重复拉整库。

        2026-10-20：`min_interval` 允许调用方用更短的独立间隔（WAL 世代缺口
        重建是正确性必需、频率可能高于通用阈值）；None 用默认
        REBUILD_MIN_INTERVAL_S。

        返回 True 表示本轮真的重建了；False 表示被限流跳过（调用方按
        「本轮无增量」处理，下一轮/冷却到期后会再尝试）。

        2026-09-09 例外：`reason` 命中 `_URGENT_REASONS`（quick_check 致命
        损坏 / malformed）→ 立刻重建，不受限流。真机实测过"镜像已 malformed
        但被限流挡住数分钟、期间 ingest 全失败"的窗口。
        """
        now = time.time()
        urgent = any(k in (reason or "") for k in self._URGENT_REASONS)
        if urgent:
            log.warning("镜像重建：完整性故障（%s）→ 绕过限流立即重建", reason)
        interval = REBUILD_MIN_INTERVAL_S if min_interval is None else min_interval
        if self._last_rebuild_ts is not None and not urgent:
            wait = interval - (now - self._last_rebuild_ts)
            if wait > 0:
                self._log_throttled(
                    "rebuild_throttled", logging.WARNING,
                    "镜像重建被限流（%s）：距上次 %.0fs < %.0fs，跳过本轮（稳态"
                    " checkpoint 每分钟一次，不再每分钟拉整库）",
                    reason, now - self._last_rebuild_ts, interval)
                return False
        return self._rebuild_mirror(reason=reason, persist=persist) is not False

    def _wal_gap_detected(self, whdr, stat):
        """判断设备 WAL 是否发生世代切换（盐值变化）→ 是否必须重建。

        2026-10-20 根因修复（废弃「干净重置」判定）：

        WAL 盐值只有在 SQLite checkpoint 把 WAL 帧并入主库、重置 WAL 时才
        会变化。因此「重置前我们已跟平（applied==valid-1）」**不可判定**：
        `valid/applied` 只描述我们**最后一次拉到的那份 WAL 快照**——两次轮询
        之间提交、随后被 checkpoint 吞掉的帧（2026-10-20 15:07 登录同步爆发
        时几乎每个世代都发生）在我们的记录里完全不可见。把新世代 WAL 套用
        到缺了这些提交的镜像上，得到的就是页级自相矛盾的 b-tree（实测
        quick_check 报 btreeInitPage error 11 / overflow list 长度不符，
        每次树号页号都不同）；而强杀微信后的全量重建之所以干净，正是因为
        重建拉的是「主库（含 checkpoint 合并结果）+ 同世代 WAL」，基线天然
        一致。结论：盐值变化 ⇒ 唯一安全动作是重建。

        返回 (gap, detail)：
        - 无 WAL 头信息（短/空/撕裂）→ (False, 不可判定)——调用方禁止套用、
          禁止改基线，下轮重试；
        - 盐值与基线不同（或无基线）→ (True, 世代重置) → 重建；
        - 盐值相同 → (False, 同世代续写，可安全增量应用)。
        注：设备 WAL 可能被预分配（文件大小远大于有效帧数），故**不能**用
        文件大小推帧数去比有效帧数——那会永久误判缺口（2026-09-09 修复）。
        """
        if not whdr or not whdr.get("magic_ok"):
            return False, "WAL 头不可读（不可判定，禁止套用/改基线）"
        prev_ckpt = self.meta.get("wal_ckpt")
        ckpt = whdr.get("ckpt")
        prog = self.meta.get("wal_progress") or {}
        prev_salt = tuple(prog.get("salt") or ()) or None
        cur_salt = tuple(whdr.get("salt") or ()) or None
        if cur_salt is None:
            return False, "无盐信息（不可判定）"
        if prev_salt is None:
            return True, f"无盐基线（首次跟踪世代 {cur_salt}）→ 重建建立基线"
        if prev_salt is not None and cur_salt is not None \
                and prev_salt != cur_salt:
            # 2026-11-04（集成评审要求）：彻底删除「干净重置」快路径。
            # 理由：applied/valid 只描述我们**最后一次拉到的那份 WAL 快照**，
            # 两次轮询之间提交、随后被 checkpoint 合并进主库的帧我们永远看不到。
            # 因此「重置前已跟平」在原理上不可判定，据此走增量应用会**静默丢帧**，
            # 几分钟后镜像必然 malformed（实测：干净重建后 4 分钟内必坏）。
            # 盐值变化一律视为需要补齐（抢救路径 / 重建）。
            return True, (f"WAL 世代重置 {prev_salt} -> {cur_salt}"
                          f"（applied={prog.get('applied')} valid={prog.get('valid')}）")
        return False, f"同盐续写（ckpt {prev_ckpt}->{ckpt}）"

    def _accept_wal_reset(self, salt, whdr):
        """接受一次「无缺口」的 WAL 重置：更新 salt/ckpt 基线，不拉整库。"""
        old = self._salt
        self._salt = salt
        self.meta["wal_ckpt"] = (whdr or {}).get("ckpt")
        self.meta["wal_resets"] = int(self.meta.get("wal_resets") or 0) + 1
        try:
            self._save_state()
        except Exception:  # noqa: BLE001
            log.exception("_accept_wal_reset: meta 落盘失败")
        log.info("poll_once: WAL 重置（salt %s -> %s, ckpt=%s）→ 只更新基线，"
                 "不重建镜像", old, salt, (whdr or {}).get("ckpt"))

    def _apply_salvage_frames(self, frames):
        """把抢救出来的上一世代帧解密并写入镜像（按文件顺序）。返回写入页数。"""
        if self._key is None:
            raise RuntimeError("_key 未初始化，无法解密抢救帧")
        key = self._key
        n = 0
        with open(self.mirror_path, "r+b") as f:
            for pgno, _dbsize, page in frames:
                if pgno < 1:
                    continue
                f.seek((pgno - 1) * PAGE_SIZE)
                f.write(decrypt_page(key, page, pgno))
                n += 1
        return n

    def _record_wal_progress(self, salt, whdr, stat, last_commit):
        """**原子**记录"我们应用到哪了"（单次 dict 赋值，避免半写状态）。

        2026-09-09 事故根因：旧实现把 seen_frames / applied_frames 分两处
        写，重启+checkpoint 交错时会持久化出 (seen=54, applied=82) 这种自相
        矛盾的组合，导致缺口判据既误报又漏报。现在只认这一条记录：
        `applied` = 我们应用到的帧下标，`valid` = 当时 WAL 的有效帧数。
        下次发现 salt 变了（WAL 被 checkpoint 重置）时，只要
        `applied == valid - 1` 就说明重置前我们已跟平（干净重置，不重建）；
        否则重置把这些帧搬进了设备主库、我们没拿到 → 必须重建。
        """
        self.meta["wal_progress"] = {
            "salt": list(salt) if salt else None,
            "valid": int(stat[1] or 0),
            "applied": int(last_commit),
            "ckpt": (whdr or {}).get("ckpt"),
        }

    def _apply_wal_file(self, wal, dev_stat=None):
        """解析本地 WAL → 应用有效帧 → 廉价校验。返回有效帧数。

        校验失败（镜像被写坏）→ 限流重建并返回 0。
        """
        whdr = wal_header_info(wal) or {}
        # 跨世代拷贝防护：活 WAL 的 cp 可能跨越 checkpoint 重置，
        # 副本以"旧世代头部+旧世代帧"开头——salt 过滤救不了(旧帧是真实旧数据),
        # 把它重放进镜像 = 用旧状态覆盖新状态 → B-tree 结构损坏。
        # 判据: 副本头 salt 必须等于设备 -shm 的当前世代 salt, 否则整份副本
        # 是旧世代快照, 本轮跳过重放(下一轮拉到同世代副本再应用)。
        copy_salt = (whdr.get("salt") or [None])[0] if whdr.get("salt") else None
        if copy_salt is not None:
            dev_shm_salt = self._device_shm_salt()
            if dev_shm_salt:
                copy_hex = "".join("%08x" % x for x in whdr["salt"])
                if copy_hex != dev_shm_salt:
                    self._log_throttled(
                        "stale_wal_copy", logging.WARNING,
                        "_apply_wal_file: WAL 副本属旧世代(头salt=%s != 设备shm=%s)"
                        "→ 跳过本轮重放", copy_hex, dev_shm_salt)
                    return 0
        frames, last, salt, stat = parse_wal(wal)
        if stat[1] == 0:
            # 2026-10-20 基线投毒修复：0 有效帧的副本绝不能更新 salt/ckpt/
            # wal_progress。典型来源：cp 抓到「新世代头 + 旧世代帧」的撕裂
            # 中间态——头 salt == 设备 shm 当前世代，上面的跨世代守卫挡不住，
            # md5 双读一致只因两次 cp 落在同一瞬态窗口（WAL 预分配 512KB，
            # 内容短暂不变）。旧实现把它记录成 salt=新盐 + valid=0，之后
            # valid>0 的缺口判据被永久绕过 → 脏世代重置被认证为「干净」。
            if salt is not None and salt == self._salt and dev_stat is not None:
                # 同世代的空 WAL（世代刚重置、帧未写入）：只前进指纹，
                # WAL_SKIP_UNCHANGED 稳态跳过优化不受影响。
                self.meta["wal_stat"] = list(dev_stat)
                self._last_wal_applied = tuple(dev_stat)
                return 0
            self._log_throttled(
                "wal_torn_empty", logging.WARNING,
                "_apply_wal_file: WAL 副本 0 有效帧（撕裂中间态？salt=%s "
                "baseline=%s）→ 不应用、不更新任何基线，下轮重拉", salt, self._salt)
            return 0
        # 同口径：seen=有效帧数（stat[1]），与 applied 一致；见重建分支注释。
        self.meta["seen_frames"] = stat[1]
        if salt is not None:
            self._salt = salt
        self.meta["wal_ckpt"] = whdr.get("ckpt")
        applied = apply_frames(self.mirror_path, frames, last, self._key)
        self.meta["applied_frames"] = stat[1]
        self.meta["applied_commit"] = last
        self._record_wal_progress(salt, whdr, stat, last)
        self.meta["base_cc"] = read_change_counter(self.mirror_path)
        if dev_stat is not None:
            self.meta["wal_stat"] = list(dev_stat)
            self._last_wal_applied = tuple(dev_stat)
        ok, detail = self._mirror_health()
        if not ok:
            self._log_throttled("mirror_bad", logging.ERROR,
                                "poll_once: 镜像校验失败（%s），触发重建", detail)
            self._rebuild_throttled(f"镜像校验失败: {detail}")
            return 0
        return applied

    def _shm_crosscheck(self, shm):
        """用 `-shm` 的权威数字交叉校验镜像是否跟丢；判定跟丢则重建。

        返回 True 表示已触发重建（调用方应立即 return []）。

        判据（页数）：`-shm.nPage` 是"应用完 WAL 后数据库应有的页数"。我们
        从不截断镜像，所以正常情况下 `镜像页数 >= nPage`；一旦
        `镜像页数 < nPage`，说明有页我们根本没拿到（checkpoint 把帧搬进主库
        而我们没吃到）→ 必须重建。这比等 quick_check 报 malformed 早得多。
        """
        try:
            mirror_pages = os.path.getsize(self.mirror_path) // PAGE_SIZE
        except OSError:
            return False
        n_page = int(shm.get("nPage") or 0)
        deficit = (n_page - mirror_pages) if n_page else 0
        if deficit <= 0:
            self._shm_behind_since = None
            return False
        now = time.time()
        # 实测（16:08–16:09 采样）：deficit 44 → 21 → 0，十几秒内自己追平——
        # 那只是"我们这一轮还没拉到/还没套完"，**不是丢数据**。真正的丢帧
        # （checkpoint 把帧搬进主库而我们没吃到）是**永久**落后。
        # 故判据 = 落后**持续**超过 _SHM_BEHIND_PERSIST_S，或差距巨大。
        if deficit >= _SHM_PAGE_BIG:
            # 2026-09-17: 页数差无法区分"增长式落后"(正常, 稳态不做全量拉取,
            # 设备 checkpoint 合并的增长页镜像天然没有)与"真丢帧"(页数差根本
            # 看不见——丢的页 ≤ 镜像页数)。重建只会把正常增长误判成故障。
            # 降级为观察日志; 真腐败由 quick_check(10s) 兜底, 真漏消息由
            # reconcile(3min 对账) 捞回。
            self._log_throttled(
                "shm_behind_big", logging.WARNING,
                "镜像落后设备库 %d 页（增长态正常，仅观察不重建）", deficit)
            return False
        if getattr(self, "_shm_behind_since", None) is None:
            self._shm_behind_since = now
            return False
        if now - self._shm_behind_since < _SHM_BEHIND_PERSIST_S:
            return False
        # 2026-09-17: 同 _shm_crosscheck 大缺口分支——持续落后在增长态是
        # 必然现象(见该处注释), 不能据此重建。降级观察。
        self._log_throttled(
            "shm_behind_persist", logging.WARNING,
            "镜像持续 %.0fs 落后设备库 %d 页（增长态正常，仅观察不重建）",
            now - self._shm_behind_since, deficit)
        return False

    def _reset_short_of(self, shm):
        """WAL 重置时复核：镜像页数是否落后设备库（= 重置前我们漏了帧）。

        返回 True 表示判定跟丢并已触发重建。
        """
        try:
            mirror_pages = os.path.getsize(self.mirror_path) // PAGE_SIZE
        except OSError:
            return False
        n_page = int(shm.get("nPage") or 0)
        if not n_page or mirror_pages + _RESET_SHORT_TOLERANCE_PAGES >= n_page:
            return False
        self._log_throttled(
            "reset_short", logging.ERROR,
            "WAL 重置时镜像页数 %d 落后设备库 %d 超过 %d 页（-shm nPage）"
            "→ 重置前漏帧，重建",
            mirror_pages, n_page, _RESET_SHORT_TOLERANCE_PAGES)
        self._rebuild_throttled("镜像校验失败: 重置前漏帧（-shm nPage）")
        return True

    def _maybe_recalibrate(self):
        """定期主库校准（兜底）：到点就用设备主库重建一次镜像。

        间隔由 `recalibrate_interval_s` 控（chain 从 runtime
        `dbchain_mirror_recalibrate_s` 注入，默认 900s；<=0 关闭）。
        重建**不动读取水位**，期间到达的消息下一轮照常差分返回，零丢失。
        返回 True 表示本轮已重建（调用方应 return []）。
        """
        iv = float(getattr(self, "recalibrate_interval_s", 0) or 0)
        if iv <= 0 or not self._last_rebuild_ts:
            return False
        if time.time() - self._last_rebuild_ts < iv:
            return False
        log.info("定期主库校准：距上次重建 %.0fs ≥ %.0fs → 用主库重建镜像",
                 time.time() - self._last_rebuild_ts, iv)
        self._rebuild_mirror(reason="定期主库校准")
        return True

    def _mirror_max_msg_id(self):
        return self._query("SELECT COALESCE(max(msgId),0) FROM message")[0][0]

    def _restore_key_from_local_enc(self):
        """不重建镜像的分支：从本地密文库 page1 前 16 字节 salt 重派密钥。

        （`_key` 是内存态，重启后必须恢复，否则 apply_frames 无法解密 WAL 帧。
        与 build_mirror 同一算法：salt = 密文文件前 16 字节。）
        """
        enc = os.path.join(self.work_dir, "EnMicroMsg.db")
        try:
            with open(enc, "rb") as f:
                salt = f.read(16)
            if len(salt) == 16:
                self._key = derive_key(self.key_passphrase, salt)
        except OSError:
            log.exception("_restore_key_from_local_enc: 读取 %s 失败", enc)

    def initial_sync(self, force=False):
        """（可选重建镜像）→ 恢复全部持久化状态 → 读取游标回退到已投递水位。

        返回 True 表示本次重建了镜像本体，False 表示**续跑**（不重建）。

        W5 要求：**进程重启必须续跑，不得触发全量重建**。
        重建只在以下情况发生：
        - `force=True`（人工/上层显式要求）；
        - 镜像缺失或廉价校验失败（文件头/页数/quick_check）；
        - 设备库 stat 变化 **且** poll_once 检出 WAL 缺口（`_wal_gap_detected`）。
        仅仅「重启」或「WAL 被 checkpoint 重置」都**不**重建。

        恢复项（state.json）：`lastMsgId`（已投递水位）、`read_msg_id`（读游标）、
        `salt`、设备库/WAL 指纹、WAL 头 ckpt、上次应用帧数。

        游标语义（R5）：
        - 读取游标回退到持久化水位（绝不抬到 max(msgId)），未投递区间重投；
        - 首次运行（state.json 不存在）才把水位初始化到 max(msgId)；
        - 镜像比水位还旧（设备库被换/回退）→ 水位下调到镜像 max。
        """
        rebuilt = False
        # 「状态丢失」等价于「不知道镜像对应哪个设备时点」：W5 要求此时重建
        # （重建后首次运行初始化水位到镜像 max，既不重放全历史也不丢新消息）。
        state_missing = not os.path.exists(self.state_path)
        # 2026-09-09：**本进程首次** initial_sync 强制 quick_check。
        # 事故复盘：重启时廉价 sanity（页头+页数）能过，quick_check 因
        # "未到期"被跳过 → 带着一张已经 malformed 的镜像开跑，之后十几分钟
        # 摄取全失败。启动是唯一值得多花 0.1s 的时刻。
        first_health = getattr(self, "_health_forced_once", False) is False
        self._health_forced_once = True
        ok, detail = (False, "镜像不存在") if not os.path.exists(self.mirror_path) \
            else self._mirror_health(force=(force or first_health))
        if force or not ok or state_missing:
            if force or state_missing:
                # 不落盘：首次运行时 state.json 的存在性还是「首次运行」判据
                self._rebuild_mirror(
                    reason="initial_sync(force)" if force else "state.json 缺失",
                    persist=False)
                rebuilt = True
            else:
                # 限流跳过时 rebuilt=False：仍要恢复 key/salt，且下面绝不能
                # 因为「读不到的镜像」把水位钳到 0。
                rebuilt = self._rebuild_throttled(
                    f"initial_sync 校验失败: {detail}", persist=False)
        else:
            # 镜像可用 → 只定位设备库并比对指纹（续跑，不拉整库）
            self._device_db = self.device.find_db(self.acct_dir)

        first_run = not os.path.exists(self.state_path)
        self._load_state()
        if self._device_db:
            dev_stat = self._device_db_stat(self._device_db)
            prev_stat = self.meta.get("device_db_stat")
            if prev_stat and dev_stat and tuple(prev_stat) == tuple(dev_stat):
                self.meta["device_db_changed"] = False
            elif prev_stat is None and dev_stat is not None and not first_run:
                # 老版本 state 没有指纹：保守视为「未知」，交给缺口检测
                self.meta["device_db_changed"] = None
            else:
                self.meta["device_db_changed"] = (dev_stat != tuple(prev_stat)
                                                  if prev_stat else None)
            self.meta["device_db"] = self._device_db
            if self.meta.get("device_db_changed") is True:
                log.warning("initial_sync: 设备库指纹变化 %s -> %s", prev_stat,
                            dev_stat)
                # 2026-09-09 事故根因修复：**启动时设备库指纹变了就重建**。
                # 停机期间微信做过 checkpoint，会把 WAL 里的帧搬进主库并重置
                # WAL——这些帧我们永远拿不到，之后照旧套用新 WAL 就会得到
                # 自相矛盾的镜像（真机实测 "database disk image is malformed"，
                # 一坏就是十几分钟）。我们无法证明"搬走的帧我们都应用过"，
                # 所以最安全的做法就是重建（一次 adb 拉库+解密 ≈ 6s）。
                if not rebuilt and not first_run and prev_stat and dev_stat \
                        and tuple(prev_stat) != tuple(dev_stat):
                    # 2026-11-04：镜像刚验过是健康的，指纹变化不等于「必须重建」——
                    # 重启期间被 checkpoint 合并的帧可以由 poll_once 的
                    # 「残留帧抢救」补齐。盲目重建反而会拿撕裂快照把好镜像换坏
                    # （实测：重启后 1 次重建 → malformed → 再重建的死循环）。
                    log.info("initial_sync: 设备库指纹变化但镜像健康，"
                             "交由 poll 增量/抢救处理，不重建")
                    self.meta["device_db_stat"] = list(dev_stat)
        try:
            cur = self._mirror_max_msg_id()
        except Exception:  # noqa: BLE001 — 镜像不可读时不要动水位
            log.exception("initial_sync: 镜像不可读，保留持久化水位 %d",
                          self.committed_msg_id)
            cur = self.committed_msg_id
        if first_run:
            self.committed_msg_id = cur
            self.last_msg_id = cur
            self._save_state()
            log.info("initial_sync: 首次运行，水位初始化到镜像 max msgId=%d", cur)
        if cur > 0 and self.committed_msg_id > cur:
            log.warning("initial_sync: 持久化水位 %d > 镜像 max %d（镜像回退），"
                        "水位下调到镜像 max", self.committed_msg_id, cur)
            self.committed_msg_id = cur
            self._save_state()
        # R5：读取游标回退到已投递水位（未提交区间重投）
        self.last_msg_id = self.committed_msg_id
        if not rebuilt:
            # 续跑分支：恢复内存态 `_key`/`_salt`，否则重启后首轮 poll 要么
            # 解不开 WAL 帧（key=None），要么把同一份设备 WAL 误判为 salt 变化。
            self._restore_key_from_local_enc()
            if self._device_db:
                status, why, dev_stat = self._pull_wal_stable(
                    f"{self._device_db}-wal")
                if status == "failed":
                    self._log_throttled(
                        "init_wal_fail", logging.WARNING,
                        "initial_sync: 拉 WAL 失败（%s），salt 基线用本地副本", why)
                elif status == "ok" and dev_stat is not None:
                    self.meta["wal_stat"] = list(dev_stat)
            wal = os.path.join(self.work_dir, "EnMicroMsg.db-wal")
            if os.path.exists(wal):
                whdr = wal_header_info(wal) or {}
                local_salt = whdr.get("salt")
                if self._salt is None and local_salt is not None:
                    self._salt = local_salt          # state 里没存盐时兜底
                _frames, _last, _salt, _stat = parse_wal(wal)
                self.meta["seen_frames"] = _stat[1]
                self.meta["applied_frames"] = _stat[1]
                self._record_wal_progress(_salt, whdr, _stat, _last)
                if self.meta.get("wal_ckpt") is None:
                    self.meta["wal_ckpt"] = whdr.get("ckpt")
            else:
                self._salt = None
                self.meta["seen_frames"] = 0
            try:
                self._save_state()                    # 指纹/盐基线落盘供下次续跑
            except Exception:  # noqa: BLE001
                log.exception("initial_sync: meta 落盘失败")
        pending = cur - self.committed_msg_id
        ok, detail = self._mirror_health()
        log.info("initial_sync: rebuilt=%s 读取游标=%d 持久化游标=%d "
                 "待投递积压=%d salt=%s dev_db_changed=%s mirror=%s",
                 rebuilt, self.last_msg_id, self.committed_msg_id, pending,
                 self._salt, self.meta.get("device_db_changed"), detail)
        return rebuilt


    def poll_once(self):
        """拉 WAL → 验证 → 应用 → 返回增量消息行 dict 列表。

        **只推进内存读取游标，绝不写 state.json**：本批消息在调用方确认
        投递成功后必须调 commit_cursor(max(msgId)) 才落盘。未提交即崩溃/
        重启 ⇒ 这批消息会被重新返回（重投，不丢）。

        R2 P1-1：设备 WAL 指纹未变 → 直接返回 []（不 cp/pull）。
        2026-10-20：salt 变化 = WAL 世代被 checkpoint 重置，「干净重置」在
        原理上不可判定（见 _wal_gap_detected）→ 一律重建（独立短限流）；
        限流期内不动基线、不套用新 WAL，下轮重试（消息零丢失、仅延迟）。
        R2 P1-2：拉 WAL 失败直接抛 RuntimeError（绝不静默空转）。
        R2 P0：本地无 WAL 或设备无 WAL 时不 parse 任何陈旧副本。
        """
        if not getattr(self, "_device_db", None):
            raise RuntimeError("poll_once 前需先 initial_sync()")
        if self._maybe_recalibrate():
            return []              # 本轮已用主库重建（水位不动，消息不丢）
        wal = os.path.join(self.work_dir, "EnMicroMsg.db-wal")
        status, why, dev_stat = self._pull_wal_stable(f"{self._device_db}-wal")
        if status == "failed":
            raise RuntimeError(f"拉取设备 WAL 失败: {why}")
        if status == "no_wal":
            # 设备 WAL 已被 checkpoint 进主库并删除：必须比对主库指纹，
            # 变了就触发重建。否则设备继续写库时镜像永远停在旧基线上空转。
            if self._device_db:
                now_stat = self._device_db_stat(self._device_db)
                prev_stat = self.meta.get("device_db_stat")
                if (now_stat and prev_stat
                        and now_stat != tuple(prev_stat)):
                    log.info("poll_once: 设备主库指纹变化且无 WAL "
                             "%s -> %s → 重建", prev_stat, now_stat)
                    self._rebuild_throttled("设备主库指纹变化且无 WAL")
            return []
        if status == "unchanged" and not os.path.exists(wal):
            return []
        if not os.path.exists(wal):
            # 设备侧无 WAL（checkpoint 后已删）→ 本轮无增量
            return []
        whdr = wal_header_info(wal) or {}
        salt = whdr.get("salt")
        if salt is None:
            # 短/空/撕裂 WAL：不当作 salt 变化，也不应用（下轮再试）
            self._log_throttled("wal_unreadable", logging.WARNING,
                                "poll_once: WAL 头不可读（size=%s），本轮跳过",
                                os.path.getsize(wal))
            return []
        if salt != self._salt:
            # 2026-11-04：盐值变化 = WAL 世代被 checkpoint 重置。
            # 重置只重写前 32 字节头，**上一世代的帧仍残留在 WAL 环里**，
            # 按 salt 字段就能把它们捞出来，直接补齐「盲窗」丢失的页，
            # 完全不需要重拉 4.5GB（实测单轮 0.6s 级 vs 重建 255s）。
            # 抢救失败（残留被新世代覆盖过多 / 头不可读）才回退到重建。
            _salv = []
            if self._SALVAGE_ENABLED and self._salt is not None:
                _prog = self.meta.get("wal_progress") or {}
                _applied = int(_prog.get("applied", -1))
                _salv = parse_wal_salvage(wal, self._salt,
                                          min_index=_applied + 1)
            if _salv:
                try:
                    _n = self._apply_salvage_frames(_salv)
                    log.warning("poll_once: WAL 世代重置 → 抢救上一世代 %d 帧"
                                "（%d 页）成功，继续增量，不重建", len(_salv), _n)
                    self._salt = salt
                    if whdr.get("ckpt") is not None:
                        self.meta["wal_ckpt"] = whdr.get("ckpt")
                    gap, detail = False, f"残留帧抢救成功（{len(_salv)} 帧）"
                except Exception as _e:  # noqa: BLE001
                    log.exception("poll_once: 抢救帧写入失败（%s），回退重建", _e)
                    _salv = []
                    gap, detail = True, f"抢救失败: {_e}"
            if not _salv:
                gap, detail = self._wal_gap_detected(whdr, dev_stat)
            if not gap:
                if not whdr.get("magic_ok"):
                    # WAL 头撕裂等「不可判定」情形：不应用、不改基线，下轮重试。
                    self._log_throttled("wal_reset_unclear", logging.WARNING,
                                        "poll_once: 盐值变化但 WAL 头不可读（%s），"
                                        "本轮跳过", detail)
                    return []
                # 「同盐续写」或「干净重置（重置前已跟平）」：
                # 与镜像基线连贯，增量应用安全。对齐 self._salt 并推进 wal_ckpt，
                # 落下去走 _apply_wal_file。
                self._log_throttled("wal_same_gen", logging.INFO,
                                    "poll_once: WAL 世代连贯（%s）→ 对齐基线，"
                                    "走增量应用", detail)
                self._salt = salt
                if whdr.get("ckpt") is not None:
                    self.meta["wal_ckpt"] = whdr.get("ckpt")
            else:
                self._log_throttled("wal_gap", logging.ERROR,
                                    "poll_once: 检出 WAL 世代重置/缺口（%s）"
                                    "→ 重建镜像（游标不动）", detail)
                self._rebuild_throttled(f"WAL 缺口: {detail}",
                                        min_interval=self._REBUILD_GAP_MIN_INTERVAL_S)
                return []                 # 重建已应用当前 WAL；被限流则下轮再试
        try:
            applied = self._apply_wal_file(wal, dev_stat=dev_stat)
            shm = parse_shm(os.path.join(self.work_dir, "EnMicroMsg.db-shm"))
            if shm and self._shm_crosscheck(shm):
                return []          # 交叉校验判定跟丢 → 已触发重建
            cols = ",".join(SELECT_COLS)
            # R2 P2：msgId 可能被 SQLite 复用（删最大行后新消息拿到同一
            # rowid），用 > 让下游幂等去重，避免漏消息。
            # 2026-09-22：从 >= 改为 >。>= 会重复返回 last_msg_id 本身，
            # 导致 pipe 每秒重写同一条消息（cursor 卡住不前进）。
            rows = self._query(
                f"SELECT {cols} FROM message WHERE msgId > ? ORDER BY msgId",
                (self.last_msg_id,))
        except sqlite3.DatabaseError as e:
            # 2026-09-09 事故：镜像已 malformed 时，错误从**查询路径**抛出，
            # 而旧实现只有 `_mirror_health` 失败才会重建 → 一直报
            # "ingest.poll_once 失败（连续 N 次）"，重建又被 600s 冷却挡住，
            # 结果镜像坏了十几分钟没人修。这里直接按完整性故障**紧急重建**。
            self._log_throttled("malformed", logging.ERROR,
                                "poll_once: 镜像查询失败（%s）→ 紧急重建", e)
            self._rebuild_throttled(f"镜像校验失败: malformed（{e}）")
            return []
        out = []
        for r in rows:
            d = dict(zip(SELECT_COLS, r))
            if d["msgId"] < self.last_msg_id:
                continue    # 防御：> 查询理论不会出现
            self.last_msg_id = max(self.last_msg_id, d["msgId"])
            out.append(d)
        if out:
            log.debug("poll_once: 返回 %d 行（读取游标=%d，持久化游标=%d 未提交=%d）",
                      len(out), self.last_msg_id, self.committed_msg_id,
                      self.last_msg_id - self.committed_msg_id)
        return out


    def commit_cursor(self, upto_msg_id, force=False):
        """投递确认：把持久化游标提交到 upto_msg_id 并写盘（幂等）。

        - 只在**下游确认投递成功**后调用（ingest 落库 + 回调返回）。
        - 只允许前进：`upto_msg_id <= committed_msg_id` 视为重复提交，
          直接返回 False（不写盘）；回退必须显式 `force=True`。
        - `upto_msg_id > last_msg_id`（超过已返回的行）直接拒绝并返回 False，
          不写盘：防调用方提交没投递过的水位——这正是丢消息的老病根。
        - 返回 True 表示本次真的写盘推进了。
        """
        upto = int(upto_msg_id)
        if upto > self.last_msg_id:
            log.error("commit_cursor(%d) 超过已返回读取游标 %d：拒绝提交"
                      "（不能提交未投递过的水位）", upto, self.last_msg_id)
            return False
        if upto < self.committed_msg_id and not force:
            log.warning("commit_cursor(%d) < 持久化游标 %d：忽略回退（需 force=True）",
                        upto, self.committed_msg_id)
            return False
        if upto == self.committed_msg_id:
            return False                     # 幂等：无变化不写盘
        prev = self.committed_msg_id
        self.committed_msg_id = upto
        try:
            self._save_state()
        except Exception:
            self.committed_msg_id = prev     # 写盘失败：内存也别前进
            raise
        log.debug("commit_cursor: %d -> %d", prev, upto)
        return True

    @property
    def pending_msg_id_range(self):
        """未提交（已返回但未确认投递）区间，返回 (from_exclusive, upto) 或 None。"""
        if self.last_msg_id > self.committed_msg_id:
            return (self.committed_msg_id, self.last_msg_id)
        return None

    def commit_watermark(self, rows, agentdb=None, ingest_result=None,
                         force=False):
        """按**投递成功范围**算出可提交水位并提交（ingest 层应调这个）。

        背景：`agentdb.incremental_ingest` 逐 talker 捕获异常只记 log（单个
        talker 失败不阻塞其他），所以「poll 到了」≠「投递成功」。本方法把
        「哪些行确实落库了」折算成一个安全水位：

        - 成功 talker 的行 → 计入可提交范围；
        - 失败 talker（ingest_result["errors"] 里的 talker）→ 用 agentdb 查
          这批行里**已落库**的最大 wx_msg_id；查不到（全失败）→ 本批不提交；
        - 水位 = min(所有 talker 的可提交上限)，且**不超过**已返回的读取游标；
        - 最终提交水位 = min(该水位, 成功 talker 的最大 msgId)。

        因此：失败 talker 之前那些「小 msgId」的行仍会被提交（不会无限重投），
        失败 talker 及其之后的行保留待重投。未注入 agentdb 或 ingest 无 errors
        时退化为「整批投递成功」。

        :param rows: 本批 poll_once() 返回的行
        :param agentdb: AgentDB 实例（可选，用于查已落库 wx_msg_id）
        :param ingest_result: incremental_ingest() 的返回 dict（可选）
        :param force: 透传给 commit_cursor（允许回退）
        :returns: 实际提交到的 msgId；未提交返回 None
        """
        if not rows:
            return None
        max_read = max(int(r.get("msgId") or 0) for r in rows)
        upto = max_read
        failed = {e.get("talker") for e in (ingest_result or {}).get("errors") or []}
        if failed and agentdb is not None:
            conn = getattr(agentdb, "conn", None)
            for talker in failed:
                ids = [int(r.get("msgId") or 0) for r in rows
                       if r.get("talker") == talker]
                if not ids:
                    continue
                stored = 0
                if conn is not None:
                    try:
                        row = conn.execute(
                            "SELECT COALESCE(max(wx_msg_id),0) FROM messages "
                            "WHERE talker=?", (talker,)).fetchone()
                        stored = int((row or (0,))[0] or 0)
                    except Exception:  # noqa: BLE001 — 查不到按全失败处理
                        log.exception("commit_watermark: 查 %s 已落库水位失败",
                                      talker)
                        stored = 0
                if stored < min(ids):
                    # 该 talker 这批一条都没落库：本批整体不可提交（全部重投）
                    log.warning("commit_watermark: talker=%s 本批投递失败"
                                "（%d 行），本批不提交游标", talker, len(ids))
                    return None
                upto = min(upto, stored)
        upto = min(upto, max_read, self.last_msg_id)
        if upto <= self.committed_msg_id and not force:
            return None
        if not self.commit_cursor(upto, force=force):
            return None
        return upto

    def run(self, callback, stop_event):
        """服务循环：1–2s 间隔轮询，异常自恢复（镜像损坏/校验失败→重建）。

        callback(list[dict]) 收到每轮增量消息；返回 False 可中止循环。

        **自动 commit 语义**：callback 正常返回后（未抛异常）自动
        `commit_cursor(max(msgId))` —— 即「callback 返回即视为投递确认」。
        因此 callback 必须保证「返回 = 已持久化」，否则请改用 poll_once() +
        自行 commit_cursor()，或让 callback 在投递失败时抛异常（此时不提交，
        该批消息留待重投）。callback 返回 False 表示请求停止：先提交再停。

        任何异常只记日志并触发镜像重建，绝不向外抛、绝不写回设备。
        """
        self.initial_sync()
        while not stop_event.is_set():
            try:
                msgs = self.poll_once()
                if msgs:
                    ret = callback(msgs)
                    # callback 正常返回 = 投递确认 → 提交本批水位
                    self.commit_cursor(max(d["msgId"] for d in msgs))
                    if ret is False:
                        break
            except Exception as e:  # noqa: BLE001 — 服务循环，异常自恢复
                log.exception("run: 轮询异常 %s，重建镜像（游标不推进）", e)
                try:
                    # 只重建镜像本体：绝不因为投递失败而抬高游标
                    self._rebuild_throttled(f"run 轮询异常: {e}")
                except Exception as e2:  # noqa: BLE001
                    log.exception("run: 镜像重建也失败 %s，下轮再试", e2)
            stop_event.wait(self.poll_interval)

    def close(self, commit_pending=True):
        """落盘持久化游标（幂等）。

        `commit_pending=True`（默认）：把未提交区间 flush 到读取游标——
        调用方用它表示「本次会话返回过的行都已投递成功」（run() 每轮已提交，
        这里只是兜底）。若调用方不能保证投递成功，请显式传
        `commit_pending=False`，让未提交区间保留到下次启动重投。
        """
        try:
            if commit_pending and self.last_msg_id > self.committed_msg_id:
                self.commit_cursor(self.last_msg_id)
            elif not commit_pending:
                log.info("close: 保留未提交区间 %s 待重启重投",
                         self.pending_msg_id_range)
            else:
                self._save_state()
        except Exception:  # noqa: BLE001
            log.exception("close: 状态落盘失败")
        finally:
            self._release_lock()
