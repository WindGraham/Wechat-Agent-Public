# -*- coding: utf-8 -*-
"""decision/memory/store.py — MemoryStore：长期记忆的存取逻辑。

只实现"读写逻辑"，**不创建任何真实 memory 文件**——目录/文件在首次
实际写入时才生成（对齐 media/ 惰性建目录的惯例）。设计见
docs/DESIGN_DECISION_TOOL_ARCHITECTURE.md §三。

目录排布（对齐 media/ 按会话分目录的惯例）：
    workspace/memory/
    ├── global.json            # L0 全局（agent 本体相关；pinned 条目豁免上限）
    ├── users/<wxid>.json      # L1 按用户（P3：注入 id_resolver 后统一用
    │                          #     wxid 作文件名，显示名存 display 字段）
    └── sessions/<talker>.json # L2 按会话（dbchain 用 talker 主键）

条目字段：id / key / content / scope / source / ts / updated_at /
          confidence / ref_msg（见定稿 §四）

并发安全：每文件一个锁 + tmp+replace 原子写（对齐 _save_watermarks）。
"""

import hashlib
import json
import logging
import os
import re
import threading
import time

log = logging.getLogger("decision.memory.store")

# 默认根目录（相对仓库根 workspace/memory）
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))))
DEFAULT_MEMORY_ROOT = os.path.join(PROJECT_ROOT, "workspace", "memory")
DEFAULT_VECTOR_ROOT = os.path.join(DEFAULT_MEMORY_ROOT, "vectors")

# 目录/上限常量（定稿 §七）
GLOBAL_LIMIT = 500          # 全局条目上限
USER_LIMIT = 50             # 每用户条目上限
SESSION_LIMIT = 50          # 每会话条目上限
_SAFE_RE = re.compile(r'[\\/:*?"<>|]')     # 文件名非法字符（对齐 media.sanitize）


def sanitize_name(name: str) -> str:
    """昵称/会话名 → 合法文件名（与 media_archive.sanitize_session 同规则）。"""
    return _SAFE_RE.sub("_", name or "") or "unnamed"


class MemoryStore:
    """长期记忆存取。所有方法线程安全；写入用 tmp+replace 原子替换。"""

    def __init__(self, root: str = DEFAULT_MEMORY_ROOT,
                 clock=time.time, lock_factory=threading.Lock,
                 vector_store=None, id_resolver=None):
        self._root = root
        self._clock = clock
        # 每文件一个锁：不同文件可并发，同文件串行
        self._locks = {}
        self._locks_guard = threading.Lock()
        # 向量存储（可选；未注入则不启用语义检索）
        self._vs = vector_store
        # 显示名 → wxid 解析器（可选；dbchain 模式注入，P3：记忆文件名统一
        # 用 wxid 落盘，同一人的昵称/群昵称/别名不再各写一份文件）
        self._id_resolver = id_resolver
        self._key_cache = {}      # 显示名 → wxid（仅缓存非空结果）

    # ---------------------------------------------------------------- 路径
    def _file_lock(self, path: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(path, threading.Lock())

    def _global_path(self) -> str:
        return os.path.join(self._root, "global.json")

    def _user_key(self, user: str) -> str:
        """用户键：能解析到 wxid 就用 wxid，否则原样（legacy 行为）。

        非空解析结果缓存（显示名 → wxid 基本不变；解析器每次调用都会查库，
        注入层每人一次 × 每轮决策，缓存后开销可忽略）。空结果不缓存：
        users 表可能还没同步完，下次再试。
        """
        name = (user or "").strip()
        if not name or self._id_resolver is None:
            return name
        cached = self._key_cache.get(name)
        if cached:
            return cached
        try:
            wxid = (self._id_resolver(name) or "").strip()
        except Exception:  # noqa: BLE001 — 解析器故障不得影响记忆读写
            log.exception("id_resolver 失败: %r", name)
            return name
        if wxid:
            self._key_cache[name] = wxid
            return wxid
        return name

    def _user_path(self, user: str) -> str:
        return os.path.join(self._root, "users",
                            sanitize_name(self._user_key(user)) + ".json")

    # ---------------------------------------------------------------- 别名
    def resolve_user(self, display_name: str):
        """把"会话里出现的昵称"解析到用户（支持别名）。

        返回 (canonical_name, path) 或 (None, None)：
          0. 已是 wxid（或注入了解析器能解出 wxid）→ 直接 users/<wxid>.json
          1. 主昵称文件（users/<昵称>.json）
          2. 扫描所有用户文件的 aliases 列表；**多个文件同时命中 → 拒绝**
             （P11：同名/别名撞车时宁可不召回，也不要把别人的记忆安到
             这个人头上——2026-09-08 "主人"7 人事故）
        """
        name = (display_name or "").strip()
        if not name:
            return None, None
        # 0. wxid 路径（解析器可用时）
        key = self._user_key(name)
        if key and key != name:
            path = self._user_path(key)
            data = self._read_json(path)
            if data.get("facts") or data.get("aliases") is not None:
                return key, path
        # 1. 主昵称直接命中
        path = self._user_path(name)
        data = self._read_json(path)
        if data.get("facts") or data.get("aliases") is not None:
            return name, path
        # 2. 别名反查（冲突拒绝）
        users_dir = os.path.join(self._root, "users")
        hits = []
        try:
            for fn in sorted(os.listdir(users_dir)):
                if not fn.endswith(".json"):
                    continue
                p = os.path.join(users_dir, fn)
                d = self._read_json(p)
                aliases = d.get("aliases") or []
                if any(self._norm(a) == self._norm(name) for a in aliases):
                    hits.append((d.get("user") or fn[:-5], p))
        except OSError:
            return None, None
        if len(hits) > 1:
            log.warning("别名 %r 命中 %d 个用户文件，冲突拒绝召回: %s",
                        name, len(hits), [h[0] for h in hits])
            return None, None
        return hits[0] if hits else (None, None)

    def add_alias(self, user: str, alias: str) -> bool:
        """给用户加别名（昵称/别称标签）。写入用户文件 aliases 列表。

        文件名按 `_user_key`（有解析器时 = wxid）；原显示名记在 display 字段。
        """
        alias = (alias or "").strip()
        user = (user or "").strip()
        if not alias or not user:
            return False
        key = self._user_key(user)
        path = self._user_path(user)
        with self._file_lock(path):
            data = self._read_json(path)
            data.setdefault("user", key)
            if key != user:
                data.setdefault("display", user)
            aliases = data.setdefault("aliases", [])
            if not any(self._norm(a) == self._norm(alias) for a in aliases):
                aliases.append(alias)
            data["updated_at"] = self._clock()
            self._write_json(path, data)
            return True

    @staticmethod
    def _norm(s: str) -> str:
        """轻量归一化：去空白 + 小写（别名匹配用）。"""
        return re.sub(r"\s+", "", s or "").lower()

    def _session_path(self, session: str) -> str:
        return os.path.join(self._root, "sessions",
                            sanitize_name(session) + ".json")

    # ---------------------------------------------------------------- 读
    def _read_json(self, path: str) -> dict:
        """读 JSON 文件；不存在返回空结构（不创建文件）。"""
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _facts_of(self, path: str) -> list:
        data = self._read_json(path)
        return data.get("facts", [])

    # ---------------------------------------------------------------- 写
    def _write_json(self, path: str, data: dict):
        """原子写：tmp + os.replace（对齐 _save_watermarks）。
        首次写入时才建目录（惰性，不预先创建）。"""
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)

    # ---------------------------------------------------------------- id
    @staticmethod
    def _id_prefix(kind: str, name: str) -> str:
        """id 前缀：g（全局）/ u_<hash>（用户）/ s_<hash>（会话）。
        hash 取昵称/会话名 sha1 前 6 位，防重名且确定性。"""
        if kind == "g":
            return "g"
        h = hashlib.sha1((name or "").encode("utf-8")).hexdigest()[:6]
        return f"{kind}_{h}"

    # ---------------------------------------------------------------- 定位
    def _locate(self, scope: str, user: str, session: str):
        """按 scope 定位文件与 id 前缀。
        scope: "global" | "user" | "session"（agent 传入或由当前上下文推断）。"""
        if scope == "global":
            return self._global_path(), self._id_prefix("g", "")
        if scope == "user":
            return (self._user_path(user),
                    self._id_prefix("u", self._user_key(user)))
        return self._session_path(session), self._id_prefix("s", session)

    # ---------------------------------------------------------------- 操作
    def add(self, content: str, key: str = "", scope: str = "global",
            user: str = "", session: str = "", source: str = "",
            ref_msg: str = "", confidence: float = 0.9,
            pinned: bool = False) -> dict:
        """新增记忆条目。返回新条目 dict；失败抛异常。

        去重：同文件内 key+content 高度相似（normalize 后相等）→ 更新原条目。
        上限：超限淘汰"最旧 + 最低置信"；`pinned=True` 的条目不参与淘汰
        （P9：L0 人格/主人身份记忆豁免上限）。

        user scope 落盘键按 `_user_key`（有解析器时 = wxid），原显示名存
        `display` 字段（P3：同一人不再因为群昵称/备注不同而分裂成两份记忆）。
        """
        content = (content or "").strip()
        if not content:
            raise ValueError("memory add: content 为空")
        path, prefix = self._locate(scope, user, session)
        with self._file_lock(path):
            data = self._read_json(path)
            facts = data.setdefault("facts", [])
            now = self._clock()
            if scope == "user":
                key_name = self._user_key(user)
                data.setdefault("user", key_name)
                if key_name and key_name != (user or "").strip():
                    data.setdefault("display", (user or "").strip())

            # 去重：同 key + 内容相似 → 更新
            norm = self._norm(content)
            # key 归一化：空 key → "general"（与写入逻辑一致）
            cmp_key = key or "general"
            for f in facts:
                if f.get("key") == cmp_key and norm and \
                        self._norm(f.get("content", "")) == norm:
                    f["content"] = content
                    f["updated_at"] = now
                    f["confidence"] = max(f.get("confidence", 0.0),
                                          confidence)
                    if pinned:
                        f["pinned"] = True
                    data["updated_at"] = now
                    self._write_json(path, data)
                    # 同步向量存储（去重更新路径）
                    if self._vs:
                        self._vs.upsert(f["id"], f["content"],
                                        {"scope": f.get("scope", ""),
                                         "key": f.get("key", ""),
                                         "user": user, "session": session})
                    return f

            # 新增（id 取"现有最大序号+1"：删除后序号不回落，
            # 否则新条目会复用已存在条目的 id，update/delete 会误伤
            # ——2026-08-10 审查发现）
            max_seq = 0
            for f in facts:
                fid = str(f.get("id", ""))
                if fid.startswith(prefix + "_"):
                    tail = fid.rsplit("_", 1)[-1]
                    if tail.isdigit():
                        max_seq = max(max_seq, int(tail))
            seq = max_seq + 1
            entry = {
                "id": f"{prefix}_{seq}",
                "key": key or "general",
                "content": content,
                "scope": scope,
                "source": source or (session or user or "unknown"),
                "ts": now,
                "updated_at": now,
                "confidence": float(confidence),
            }
            if ref_msg:
                entry["ref_msg"] = ref_msg
            if pinned:
                entry["pinned"] = True
            facts.append(entry)
            # 上限淘汰（最旧 + 最低置信；pinned 豁免）
            limit = self._limit_for(scope)
            while len(facts) > limit:
                cands = [i for i, f in enumerate(facts) if not f.get("pinned")]
                if not cands:
                    break                      # 全是被豁免的条目，宁可超限
                idx = min(cands,
                          key=lambda i: (facts[i].get("confidence", 0),
                                         facts[i].get("updated_at", 0)))
                facts.pop(idx)
            data["updated_at"] = now
            self._write_json(path, data)
            # 同步向量存储
            if self._vs:
                self._vs.upsert(entry["id"], entry["content"],
                                {"scope": entry["scope"],
                                 "key": entry.get("key", ""),
                                 "user": user, "session": session})
            return entry

    @staticmethod
    def _norm(s: str) -> str:
        """轻量归一化：去空白 + 小写（去重用，够用即可）。"""
        return re.sub(r"\s+", "", s or "").lower()

    @staticmethod
    def _limit_for(scope: str) -> int:
        return {"global": GLOBAL_LIMIT,
                "user": USER_LIMIT,
                "session": SESSION_LIMIT}.get(scope, GLOBAL_LIMIT)

    def read(self, key: str, scope: str = "global", user: str = "",
             session: str = "") -> list:
        """按 key 查询（精确匹配 key）。返回匹配条目列表。"""
        path, _ = self._locate(scope, user, session)
        facts = self._facts_of(path)
        return [f for f in facts if f.get("key") == key]

    def list_scope(self, scope: str = "global", user: str = "",
                   session: str = "", limit: int = 500) -> list:
        """按 scope 全量取条目（注入器用，不按关键词过滤）。
        scope: global / user / session / all。
        limit: >0 截断；**0/负数 = 不截断**（P1：注入层按 talker/wxid 直取
        后必须能拿到全量，旧实现 `hits[:0]` 会返回空列表）。
        返回带 _file 标注的条目列表（按 updated_at 倒序）。"""
        paths = self._paths_for(scope, user, session)
        hits = []
        for path in paths:
            for f in self._facts_of(path):
                f = dict(f)
                # _file = 文件名去 .json（用于区分不同用户/会话）
                d = os.path.dirname(path)
                if d == self._root:
                    f["_file"] = "global"
                else:
                    f["_file"] = os.path.basename(path).rsplit(".json", 1)[0]
                hits.append(f)
        hits.sort(key=lambda f: -f.get("updated_at", 0))
        if limit and limit > 0:
            return hits[:limit]
        return hits

    def search(self, keyword: str, scope: str = "all", user: str = "",
               session: str = "", limit: int = 10) -> list:
        """按关键词模糊检索 content/key。
        scope=all 时跨 global+users+sessions 检索，带来源标注。

        优先走向量语义检索（需注入 vector_store）；回退到子串匹配。
        """
        keyword = (keyword or "").strip()
        if not keyword:
            return []

        # 优先语义检索
        if self._vs:
            scope_filter = None if scope == "all" else scope
            ids = self._vs.search(keyword, n=limit,
                                  scope_filter=scope_filter)
            if ids:
                hits = []
                for fid in ids:
                    for path in self._paths_for(scope, user, session):
                        for f in self._facts_of(path):
                            if f.get("id") == fid:
                                f = dict(f)
                                d = os.path.dirname(path)
                                f["_file"] = "global" if d == self._root \
                                    else os.path.basename(d)
                                hits.append(f)
                                break
                return hits[:limit]

        # 回退子串匹配
        kw = self._norm(keyword)
        hits = []
        paths = self._paths_for(scope, user, session)
        for path in paths:
            for f in self._facts_of(path):
                hay = self._norm(f.get("content", "")) + \
                    self._norm(f.get("key", ""))
                if kw and kw in hay:
                    f = dict(f)
                    d = os.path.dirname(path)
                    f["_file"] = "global" if d == self._root \
                        else os.path.basename(d)
                    hits.append(f)
        hits.sort(key=lambda f: -f.get("updated_at", 0))
        return hits[:limit]

    def _paths_for(self, scope: str, user: str, session: str) -> list:
        """检索范围对应的文件列表（不创建，仅返回存在路径）。"""
        if scope == "global":
            return [self._global_path()]
        if scope == "user":
            return [self._user_path(user)]
        if scope == "session":
            return [self._session_path(session)]
        # all：global + 所有用户文件 + 所有会话文件（遍历目录）
        paths = [self._global_path()]
        for sub in ("users", "sessions"):
            base = os.path.join(self._root, sub)
            try:
                for fn in sorted(os.listdir(base)):
                    if fn.endswith(".json"):
                        paths.append(os.path.join(base, fn))
            except OSError:
                pass
        return paths

    def update(self, fact_id: str, content: str = None,
               confidence: float = None) -> bool:
        """按 id 更新条目（content 或 confidence）。找不到返回 False。"""
        path = self._find_by_id(fact_id)
        if path is None:
            return False
        with self._file_lock(path):
            data = self._read_json(path)
            for f in data.get("facts", []):
                if f.get("id") == fact_id:
                    if content is not None:
                        f["content"] = content.strip()
                    if confidence is not None:
                        f["confidence"] = float(confidence)
                    f["updated_at"] = self._clock()
                    data["updated_at"] = self._clock()
                    self._write_json(path, data)
                    # 同步向量存储
                    if self._vs:
                        self._vs.upsert(fact_id, f.get("content", ""),
                                        {"scope": f.get("scope", ""),
                                         "key": f.get("key", ""),
                                         "user": f.get("source", ""),
                                         "session": f.get("source", "")})
                    return True
        return False

    def delete(self, fact_id: str) -> bool:
        """按 id 删除条目。找不到返回 False。"""
        path = self._find_by_id(fact_id)
        if path is None:
            return False
        with self._file_lock(path):
            data = self._read_json(path)
            facts = data.get("facts", [])
            new = [f for f in facts if f.get("id") != fact_id]
            if len(new) == len(facts):
                return False
            data["facts"] = new
            data["updated_at"] = self._clock()
            self._write_json(path, data)
            # 同步向量存储
            if self._vs:
                self._vs.delete(fact_id)
            return True

    def _find_by_id(self, fact_id: str):
        """按 id 前缀定位文件（g→global, u→users/*, s→sessions/*）。
        遍历对应目录查找（文件量小，够用）。"""
        if fact_id.startswith("g"):
            p = self._global_path()
            return p if os.path.exists(p) else None
        prefix = fact_id.split("_")[0] if "_" in fact_id else ""
        if prefix in ("u", "s"):
            sub = "users" if prefix == "u" else "sessions"
            base = os.path.join(self._root, sub)
            try:
                for name in os.listdir(base):
                    if not name.endswith(".json"):
                        continue
                    p = os.path.join(base, name)
                    for f in self._facts_of(p):
                        if f.get("id") == fact_id:
                            return p
            except OSError:
                return None
        return None

    # ---------------------------------------------------------------- 提取上下文
    # ------------------------------------------------------------ 会话隔离
    @staticmethod
    def source_list(fact: dict) -> list:
        """fact.source → 来源列表（合并条目时来源用逗号拼接）。"""
        return [x.strip() for x in (fact.get("source") or "").split(",") if x.strip()]

    @staticmethod
    def _is_private_source(src: str) -> bool:
        """来源是否"私聊"：字面量 `私聊`、`私聊:<talker>`、或私聊 talker `wxid_*`。"""
        return bool(src) and (src == "私聊" or src.startswith("私聊:")
                              or src.startswith("wxid_"))

    @classmethod
    def fact_visible(cls, fact: dict, session, strict: bool = True,
                     is_private: bool = None) -> bool:
        """这条记忆能不能在 `session` 里被看到（会话隔离的唯一判定）。

        2026-09-09 用户硬要求：**A 会话里知道的信息绝不能出现在 B 会话**。
          - strict=True（默认）：只认来源**全部**属于当前会话的条目；
          - 种子来源（seed_global_memory）视为"关于我自己"的通用条目 → 可见；
          - 私聊会话里，来源是"私聊"类（私聊 / 私聊:<talker> / wxid_*）的条目
            可见——users/<wxid>.json 本身就是那个人的档案，说的是他自己的事；
          - 无来源（历史/系统条目）→ 可见；
          - strict=False（宽松模式）：非本会话来源也放行，由 prompt 规则约束。

        session: 当前会话 talker，或 (talker, 显示名) 这样的可接受键集合。
        is_private: 当前会话是否私聊；None 时按 talker 形态推断。
        """
        # source 缺省的条目落盘时是 "unknown"（store.add 默认值）——那是
        # "没记来源"，不是某个会话，按通用条目处理（有来源的条目才做隔离）
        srcs = [x for x in cls.source_list(fact) if x != "unknown"]
        if not srcs:
            return True
        if isinstance(session, (list, tuple, set, frozenset)):
            allowed = set(session)
        else:
            allowed = {session} if session else set()
        allowed.add("seed_global_memory")
        if all(x in allowed for x in srcs):
            return True
        if is_private is None:
            keys = [k for k in allowed if k and k != "seed_global_memory"]
            is_private = bool(keys) and all(not k.endswith("@chatroom")
                                            for k in keys)
        if is_private and all(cls._is_private_source(x) for x in srcs):
            return True
        return not strict

    def get_context_for_extraction(self, session: str,
                                   user_names: list,
                                   strict: bool = True) -> dict:
        """为后置记忆提取提供「已有记忆上下文」。

        返回 dict:
          - session_memories: 当前会话的已有记忆列表
          - user_memories: {user_name: [fact, ...]} 每个用户的已有记忆
          - global_memories: 全局记忆列表

        提取 LLM 据此判断：merge（update 已有 id）vs. add（新增）。
        """
        def _vis(facts):
            """严格模式：只把来源属于**当前会话**的条目交给提取模型，
            避免它把 A 会话的事与 B 会话的事 merge 成一条（那样来源会合并，
            再注入时就成了跨会话泄漏）。"""
            if not strict:
                return list(facts)
            return [f for f in facts if self.fact_visible(f, session, True)]

        result = {
            "session_memories": _vis(self._facts_of(self._session_path(session))),
            "user_memories": {},
            "global_memories": _vis(self._facts_of(self._global_path())),
        }
        for name in (user_names or []):
            canonical, path = self.resolve_user(name)
            if path:
                result["user_memories"][canonical or name] = _vis(
                    self._facts_of(path))
            else:
                # 未解析到已有用户：查 users/ 目录下是否有该名称的文件
                upath = self._user_path(name)
                facts = _vis(self._facts_of(upath))
                if facts:
                    result["user_memories"][name] = facts
        return result
