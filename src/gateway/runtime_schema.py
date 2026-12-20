# -*- coding: utf-8 -*-
"""gateway/runtime_schema.py — runtime.json 的单一事实来源。

网关对 config/runtime.json 的字段表、校验、读写过去散在三处
（app.py 的 _RUNTIME_FIELDS、config.py 的 _validate_runtime、
agent.py 的 _read_runtime/_write_runtime/_MODEL_KEYS），字段一旦
新增/改名就会三处漂移（历史教训：open_all_sessions 等字段不在
app.py 白名单里，/api/runtime PUT 会误报 unknown field）。

这里收敛为唯一的一份 schema + 读/写/校验，其它模块只 import。

注意：本文件属 src/gateway，改它会被 hot_reload 的 mtime 检测到，
因此 _reload_modules() 必须显式 reload 本模块（见 hot_reload.py）。
"""

import json
import os

# 字段表：name -> 期望类型（isinstance 校验）。可空字段用 type 元组表达。
RUNTIME_FIELDS = {
    "max_concurrent_decisions": int,
    "media_convert_concurrency": int,
    "history_size": int,
    # 历史窗口锚定缓冲（缓存友好布局用；0=关。见 rules_manifest/缓存布局）
    "history_buffer": int,
    "action_max_attempts": int,
    "task_retention_days": int,
    "paused": bool,
    "muted_until": (int, float),
    "owner": str,
    "owner_nick": str,
    "tool_model": str,
    "task_timeout_s": int,
    "tool_model_mm": str,
    "tool_model_text": str,
    "decision_provider": str,
    "decision_model": str,
    "decision_token_floor": int,
    "decision_token_ceiling": int,
    "extract_provider": str,
    "extract_model": (str, type(None)),
    "special_prompts": dict,
    # prompt 多媒体增强（proxy 内热控）
    "prompt_attach_images": bool,
    "prompt_attach_images_max": int,
    "prompt_crawl_links": bool,
    "link_crawl_per_prompt": int,
    "link_crawl_max_chars": int,
    # 小缩略图提示（P0-B：只有缩略图且长边 <150px 时标注"看不清可调 view_image"）
    "prompt_small_thumb_hint": bool,
    # prompt token 预算（P10：0=不裁剪；缺省 dbchain 用 30000，ocrcv 不裁剪）
    "prompt_token_budget": int,
    # 回复触发的新鲜度窗口（超龄积压消息不触发回复）
    "reply_max_age_h": (int, float),
    # 采集中间文件全量留档（截图/裁切/拼接/单条裁切/manifest）
    "collect_debug_enabled": bool,
    # dbchain（数据库驱动交互层，DESIGN_DB_CHAIN.md §7.2）
    "interaction_mode": str,
    "dbchain_wx_key": str,
    "dbchain_account_dir": str,
    "dbchain_ignore_official": bool,
    # dbchain 缩略图周期补拉（W11 接线，缺省即可跑）
    "dbchain_harvest_interval": int,
    "dbchain_harvest_limit": int,
    "dbchain_harvest_thumbs": bool,
    "dbchain_harvest_workspace": str,
    # dbchain 按需开图：盲开已否决，改为模型按需 view_image（默认 False，
    # 见 shared/runtime.DEFAULTS；仅在被请求路径下由交互层显式点开）
    "dbchain_open_images": bool,
    "dbchain_open_image_max": int,
    "dbchain_open_image_interval_s": int,
    # 「不 @ 我不回复」会话名单（显示名或 talker 都认；2026-09-09 用户要求）
    "mention_only_sessions": list,
    # 静默模式：所有群聊无 @ 不回复（私聊不受影响）
    "silent_mode": bool,
    # 记忆会话隔离：True=只注入来源就是本会话的记忆（默认 False，见 runtime.DEFAULTS）
    "memory_isolation_strict": bool,
    # DeepSeek 缓存友好 prompt 布局（冻结日志/时间后置/双 user 消息）
    "prompt_cache_friendly": bool,
    # 启动时把水位播种到最新：停机期间积压只入库、不回复
    "reply_skip_backlog_on_start": bool,
    # 镜像轮询独立线程（与 journey 解耦）
    "dbchain_poll_thread": bool,
    # 定期用主库重建镜像的间隔（秒；兜底校准）
    "dbchain_mirror_recalibrate_s": int,
}

# [min, max] 数值区间字段（二元数组，元素为数值且非 bool）
RUNTIME_INTERVAL_FIELDS = (
    "dbchain_poll_interval",
)

# 决策模型切换涉及的字段（gateway/api/agent.py 用）
MODEL_FIELDS = (
    "decision_provider",
    "decision_model",
    "decision_token_floor",
    "decision_token_ceiling",
)


def validate_runtime(body: dict):
    """按字段表校验待写入的 runtime 字段子集；返回错误信息或 None。

    与历史行为一致：未知字段、类型不符、区间非二元数值数组都报错。
    """
    for key, value in body.items():
        if key in RUNTIME_INTERVAL_FIELDS:
            if (not isinstance(value, (list, tuple)) or len(value) != 2
                    or not all(isinstance(v, (int, float))
                               and not isinstance(v, bool)
                               for v in value)):
                return f"{key} must be [min, max] numbers"
            continue
        expected = RUNTIME_FIELDS.get(key)
        if expected is None:
            return f"unknown field: {key}"
        if isinstance(value, bool) and expected is not bool:
            return f"{key} must be {expected}"
        if not isinstance(value, expected):
            return f"{key} must be {expected}"
    return None


def read_runtime(root: str) -> dict:
    """读 config/runtime.json；不存在/解析失败返回 {}。"""
    path = os.path.join(root, "config", "runtime.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_runtime(root: str, data: dict):
    """写回 config/runtime.json（创建父目录，UTF-8 缩进 2，末尾换行）。"""
    path = os.path.join(root, "config", "runtime.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
