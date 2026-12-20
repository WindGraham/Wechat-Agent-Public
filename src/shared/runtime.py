# -*- coding: utf-8 -*-
"""runtime.py — runtime.json 运行时配置加载器（CONTRACTS.md §五）。

- get(key, default)：字段读取，缺字段回退 DEFAULTS，再回退调用方 default
- check()：按 mtime 热重读（mtime 变了就重新加载）， reload 后触发 on_change 回调
- 属性访问（cfg.paused）与 get() 等价
- .config 返回自身（历史兼容）

JSON 解析失败时保留上一份配置（不崩溃、不丢配置）。
"""

import copy
import json
import logging
import os

log = logging.getLogger("shared.runtime")

# CONTRACTS.md §五 字段表的默认值兜底
DEFAULTS = {
    "max_concurrent_decisions": 1,
    "media_convert_concurrency": 2,
    "history_size": 200,
    "paused": False,
    "muted_until": 0.0,
    "owner": "",
    "owner_nick": "",
    "action_max_attempts": 2,
    "task_retention_days": 14,
    "tool_model": "deepseek/deepseek-v4-flash",
    # dbchain 是唯一引擎（2026-11-04 ocrcv 退役）：本键仅作记录
    "interaction_mode": "dbchain",
    "dbchain_wx_key": "YOUR_WECHAT_DB_KEY",
    "dbchain_account_dir": "YOUR_ACCOUNT_MD5_DIR",
    "dbchain_ignore_official": True,
    "dbchain_harvest_interval": 60,
    "dbchain_harvest_limit": 50,
    "dbchain_harvest_thumbs": True,
    "dbchain_harvest_workspace": "",
    # dbchain 按需开图：盲开已否决，改为模型按需 view_image（默认关）
    "dbchain_open_images": False,
    "dbchain_open_image_max": 2,
    "dbchain_open_image_interval_s": 600,
    # 「不 @ 我不回复」会话（显示名或 talker 都认；默认空 = 全部会话照常参与）
    "mention_only_sessions": [],
    # 静默模式（2026-09-16 用户要求）：**所有群聊**一律"无 @ 不回复"，
    # 私聊不受影响；消息照常入库/进历史/进记忆，只是不触发模型。
    # 单会话例外仍由 mention_only_sessions / session_config.json 控制。
    "silent_mode": False,
    # DeepSeek 缓存友好 prompt 布局（2026-09-16，仅 dbchain）：冻结日志 +
    # 时间后置 + 稳定头/日志尾两条 user 消息 + 已回过索引。实测同会话连续
    # 请求命中率 50% → 97~98%。置 False = 回到改造前的单条 user 消息布局。
    "prompt_cache_friendly": True,
    # 历史窗口缓冲（DeepSeek 缓存友好，2026-09-16）：历史窗口起点只在超出
    # N+buffer 时整块前移（而不是每来一条消息就挪一格），让"日志尾"这条 user
    # 消息对同一会话连续若干轮是**纯追加**，从而命中硬盘缓存。0=关闭。
    "history_buffer": 50,
    # 记忆会话隔离（2026-09-09 用户硬要求：A 会话的信息绝不泄漏到 B 会话）
    #   True（默认） = 只注入/只搜得到来源就是本会话的记忆；提取时也只看得到
    #                  本会话的已有记忆（避免跨会话 merge 出泄漏条目）
    #   False        = 宽松：跨会话记忆照注入但带 [来自私聊]/[来自其它群] 标注，
    #                  由 system 的会话隔离规则约束"不主动说"（群里仍不注入
    #                  纯私聊来源的记忆）
    "memory_isolation_strict": True,
    # 启动播种水位：只回启动后收到的新消息（停机积压只入库，默认关=旧行为）
    "reply_skip_backlog_on_start": False,
    # 镜像轮询独立线程（与 journey 解耦；关掉=旧单线程语义）
    "dbchain_poll_thread": True,
    # 定期用设备主库重建镜像的间隔（秒；0=关闭）。兜底校准，不动水位
    "dbchain_mirror_recalibrate_s": 900,
}


class RuntimeConfig:
    """runtime.json 加载器：读取 + mtime 热重读 + 默认值兜底。"""

    def __init__(self, path):
        self._path = os.fspath(path)
        self._mtime = None
        self._values = copy.deepcopy(DEFAULTS)
        self._callbacks = []
        self.reload()

    # ------------------------------------------------------------------ 读取
    def get(self, key, default=None):
        """读字段：文件值 > DEFAULTS > 调用方 default。"""
        return self._values.get(key, default)

    def __getattr__(self, name):
        # 只兜底数据字段（_ 开头走默认属性查找，避免无限递归）
        if name.startswith("_"):
            raise AttributeError(name)
        try:
            return self._values[name]
        except KeyError:
            raise AttributeError(name)

    @property
    def config(self):
        """兼容 scanner 的 runtime.config.xxx 读法。"""
        return self

    def snapshot(self):
        """当前生效配置的拷贝（含默认值兜底后的全集）。"""
        return copy.deepcopy(self._values)

    # ------------------------------------------------------------------ 热重读
    def on_change(self, callback):
        """注册 reload 回调：callback(self)。立即调用一次（对齐初值）。"""
        self._callbacks.append(callback)
        try:
            callback(self)
        except Exception:
            log.exception("runtime on_change callback failed")

    def check(self):
        """mtime 变了就重新加载。返回是否发生了 reload。"""
        try:
            mtime = os.path.getmtime(self._path)
        except OSError:
            return False  # 文件消失：保留当前配置
        if self._mtime is not None and mtime == self._mtime:
            return False
        return self.reload()

    def reload(self):
        """重新加载文件。JSON 解析失败保留旧值。返回是否成功加载。"""
        try:
            mtime = os.path.getmtime(self._path)
            with open(self._path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            log.warning("runtime.json 读取/解析失败，保留当前配置: %s",
                        self._path)
            return False
        if not isinstance(data, dict):
            log.warning("runtime.json 顶层不是对象，保留当前配置")
            return False
        values = copy.deepcopy(DEFAULTS)
        values.update(data)
        self._values = values
        self._mtime = mtime
        log.info("runtime config loaded: %s (%d keys)", self._path, len(data))
        for cb in self._callbacks:
            try:
                cb(self)
            except Exception:
                log.exception("runtime on_change callback failed")
        return True
