# -*- coding: utf-8 -*-
"""policy/rules.py — 回复策略：必回判定、@我判定、防重登记、兜底。"""

import hashlib
import json
import logging
import os
import sys
import tempfile
import re
import unicodedata

log = logging.getLogger("decision.policy")

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))))
# 生产路径（兼容旧引用）。实际取值走 default_store_path()：每次构造登记表
# 都重新读环境变量，测试才能按用例隔离——否则测试直接构造 Proxy（内部默认
# Policy）会把假会话名/假 seq 写进线上 workspace/runtime/replied_mentions.json
# （实测 '示例群J': ['seq:1', ...] 就是测试留下的）。
STORE_PATH = os.path.join(PROJECT_ROOT, "workspace", "runtime",
                          "replied_mentions.json")


def default_store_path() -> str:
    """登记表存储路径：env 覆盖 > 测试期兜底 > 生产路径。

    测试期兜底是**硬保险**：任何用例（含 import 期构造、绕过 conftest
    fixture 的路径）都不许写生产 workspace/runtime/replied_mentions.json。
    2026-09-09 实测有测试在 fixture 之外写进了 '示例群J': ['seq:1', ...]，
    污染线上判重（真实回复被误判为"已回过"）。
    """
    env = os.environ.get("WECHAT_AGENT_REPLIED_STORE")
    if env:
        return env
    if "pytest" in sys.modules:
        return os.path.join(tempfile.gettempdir(),
                            "dsh-pytest-replied_mentions.json")
    return STORE_PATH

AT_ALL = "@所有人"
_MENTION_RE = re.compile(r"@([^\s@，,：:]+)")
FALLBACK_REPLY = "在的，刚看到"


def _norm(s: str) -> str:
    """昵称归一化：NFKC + 去空白 + 小写（容忍 OCR 粘连/截断）。"""
    if not s:
        return ""
    t = unicodedata.normalize("NFKC", str(s))
    return re.sub(r"\s+", "", t).lower()


def _nick_match(a: str, b: str) -> bool:
    """归一化后相等或互为包含（'陈曦你可以调取本机的' 命中 '陈曦'）。"""
    a, b = _norm(a), _norm(b)
    if not a or not b:
        return False
    return a == b or a in b or b in a


class RepliedMentionStore:
    """已回复 @ 登记（workspace/runtime/replied_mentions.json 持久化）。

    key = sha1(归一化 sender|content)；每会话 FIFO 保留最近 max_per_session 个。
    """

    def __init__(self, path=None, max_per_session=1000):
        self._path = path or default_store_path()
        self._max = max_per_session
        self._data = {}
        if os.path.exists(self._path):
            try:
                with open(self._path, encoding="utf-8") as f:
                    self._data = json.load(f)
            except (json.JSONDecodeError, OSError):
                log.warning("replied_mentions.json 损坏，重建空登记")
                self._data = {}

    _SEQ_PREFIX = "seq:"

    @staticmethod
    def _key(sender: str, content: str) -> str:
        raw = f"{_norm(sender)}|{_norm(content)}"
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]

    @classmethod
    def _seq_key(cls, seq) -> str:
        """seq → 存储键（`seq:12345`）。非法/0 → 空串。"""
        try:
            n = int(seq)
        except (TypeError, ValueError):
            return ""
        return f"{cls._SEQ_PREFIX}{n}" if n > 0 else ""

    def is_replied(self, session: str, sender: str, content: str) -> bool:
        return self._key(sender, content) in set(self._data.get(session, []))

    # ---------------------------------------------------------------- seq 口径
    # 2026-09-09：dbchain 下 (sender,content) 哈希不够——同一人在群里说两次
    # 同样的话会互相顶掉，且"模型回了历史窗口里那条 @"这种情况根本没有
    # 记录点（unreplied_mentions 只看本轮新消息）→ 每条新消息都重新回答
    # 同一个 @（实测 #26729 被答 6 次）。seq 是 AgentDB 主键，唯一且稳定。
    def replied_seq_set(self, session: str) -> set:
        """该会话已回复的 seq 集合。"""
        out = set()
        for k in self._data.get(session, []):
            if isinstance(k, str) and k.startswith(self._SEQ_PREFIX):
                try:
                    out.add(int(k[len(self._SEQ_PREFIX):]))
                except ValueError:  # noqa: PERF203 — 脏数据跳过即可
                    continue
        return out

    def is_replied_seq(self, session: str, seq) -> bool:
        k = self._seq_key(seq)
        return bool(k) and k in set(self._data.get(session, []))

    def mark_replied_seq(self, session: str, seq) -> bool:
        """登记"已回复 seq"；重复登记返回 False。"""
        k = self._seq_key(seq)
        if not k:
            return False
        keys = self._data.setdefault(session, [])
        if k in keys:
            return False
        keys.append(k)
        del keys[:-self._max]
        self._save()
        return True

    def mark_replied(self, session: str, sender: str, content: str):
        keys = self._data.setdefault(session, [])
        k = self._key(sender, content)
        if k not in keys:
            keys.append(k)
            del keys[:-self._max]
            self._save()

    def _save(self):
        os.makedirs(os.path.dirname(self._path), exist_ok=True)
        tmp = self._path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._data, f, ensure_ascii=False)
        os.replace(tmp, self._path)


def _get(m, key, default=None):
    """取值：dict / 对象属性双兼容（dbchain 的 AgentMessage 两者都有）。"""
    if isinstance(m, dict):
        return m.get(key, default)
    return getattr(m, key, default)


class Policy:
    """回复策略判定。owner_nick=主人在群里的昵称（@判定用）。"""

    def __init__(self, owner: str = "", owner_nick: str = "",
                 store: RepliedMentionStore = None):
        self._owner = owner
        self._owner_nick = owner_nick
        self._store = store or RepliedMentionStore()

    # ---------------------------------------------------------------- @判定
    def is_at_me(self, msg) -> bool:
        """CONTRACTS §六：mentions 命中主人昵称 / 内容含 @所有人 /
        内容直含 @主人昵称。msg 为 Message 或 dict。"""
        get = (lambda k, d=None: msg.get(k, d)) if isinstance(msg, dict) \
            else (lambda k, d=None: getattr(msg, k, d))
        content = get("content", "") or ""
        if AT_ALL in content:
            return True
        mentions = get("mentions", None)
        if mentions is None:
            mentions = _MENTION_RE.findall(content) if "@" in content else []
        if any(_nick_match(m, self._owner_nick) for m in mentions):
            return True
        return f"@{self._owner_nick}" in content

    # ---------------------------------------------------------------- 必回
    def must_reply(self, session: str, is_group: bool, new_messages) -> bool:
        """私聊必回；群聊 @我 必回；主人说话必回。"""
        if not is_group:
            return True
        if session == self._owner or any(
                _nick_match(_get(m, "sender", ""), self._owner)
                for m in new_messages):
            return True
        return any(self.is_at_me(m) for m in new_messages)

    def is_replied_msg(self, session: str, msg) -> bool:
        """这条消息是否已经回复过。

        **有 seq（dbchain 行）只认 seq，不回退哈希**：哈希键是
        sha1(发送者|正文)，同一个人把同样的话说两次就会撞键——实测
        2026-09-09 17:49:55 主人发的「@陈曦」（seq 13816）与 17:37:32 那条
        同样的「@陈曦」（seq 13808，已回过）撞键 → 新 @ 被误判"已回过"，
        回复被重复闸门拦掉，主人 @ 了三次一句没回。seq 是 AgentDB 主键，
        唯一且稳定，没有这个歧义。
        """
        seq = _get(msg, "seq", 0) or 0
        if seq:
            return self._store.is_replied_seq(session, seq)
        # 旧链路（无 seq）：只能退回哈希口径
        return self._store.is_replied(session, _get(msg, "sender", ""),
                                      _get(msg, "content", ""))

    def replied_seq_set(self, session: str) -> set:
        return self._store.replied_seq_set(session)

    def unreplied_mentions(self, session: str, new_messages) -> list:
        """新消息里 @我 且尚未回复的条目（逐条必回用）。"""
        out = []
        for m in new_messages:
            if _get(m, "is_mine", False):
                continue
            if not self.is_at_me(m):
                continue
            if self.is_replied_msg(session, m):
                continue
            out.append(m)
        return out

    def mark_replied(self, session: str, msg):
        self._store.mark_replied(session, _get(msg, "sender", ""),
                                 _get(msg, "content", ""))
        seq = _get(msg, "seq", 0) or 0
        if seq:
            self._store.mark_replied_seq(session, seq)

    # ---------------------------------------------------------------- 兜底
    @staticmethod
    def fallback_bundle(session: str) -> str:
        """必回场景模型持续沉默时的兜底回复（XML bundle）。"""
        return (f'<reply session="{session}">'
                f"<text>{FALLBACK_REPLY}</text></reply>")
