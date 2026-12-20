# -*- coding: utf-8 -*-
"""proxy/media.py — 媒体转换队列：未标注多媒体 → 多模态文字描述。

时限并发（默认 2），转换结果经交互层接口写回消息日志。
某会话决策前，其新消息里的媒体条目必须转换完成（或超时降级）。
"""

import json
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor

log = logging.getLogger("decision.proxy.media")

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))))
WORKSPACE = os.path.join(PROJECT_ROOT, "workspace")
MEDIA_ROOT = os.path.join(WORKSPACE, "media")

MEDIA_TYPES = {"multimedia", "image", "sticker", "voice", "video",
               "unknown_nontext"}
PROMPT = ("详细描述这张微信聊天中的图片或表情内容。如果是表情包，描述画面"
          "和文字；如果是照片，描述场景。\n"
          "硬性要求：只描述看得见的内容，看不清就直说“图片太小/模糊，无法"
          "辨认”；禁止推测、禁止补全、禁止编造数字/人名。先给结论再给细节，"
          "总字数不超过 120 字。")
PER_ITEM_TIMEOUT = 45        # 单条视觉识别超时（秒），超时降级占位符
# 视觉空响应/异常的明确标记：绝不返回空串（空串会被上层当"无内容"静默丢信息）
EMPTY_RESPONSE_MARK = "（图片未能识别：模型无响应）"
FAILURE_MARK = "（图片识别失败：视觉服务异常）"
VISION_RETRY_BACKOFF = 0.5   # 空响应重试退避（秒）
# 标注写回格式：明确告诉 LLM 这是视觉识别结果而非用户原文
ANNOTATED_MARK = "[多媒体消息，以下内容是视觉识别agent的描述]"
_LEGACY_MARK = "内容:"        # 旧格式标记（判定是否已标注时兼容）


def _vision_with_retry(provider, path, prompt):
    """调用 provider.vision_file：空/仅空白退避重试 1 次，仍空返回明确标记。

    失败/异常也返回明确标记，绝不返回空串：空串会被上层当作"无内容"而
    静默丢弃信息。
    """
    try:
        desc = provider.vision_file(path, prompt)
    except Exception:  # noqa: BLE001
        log.exception("vision: 调用异常，返回明确标记: %s", path)
        return FAILURE_MARK
    if (desc or "").strip():
        return desc.strip()

    log.warning("vision: 空响应，重试: %s", path)
    time.sleep(VISION_RETRY_BACKOFF)
    try:
        desc = provider.vision_file(path, prompt)
    except Exception:  # noqa: BLE001
        log.exception("vision: 重试调用异常，返回明确标记: %s", path)
        return FAILURE_MARK
    if (desc or "").strip():
        return desc.strip()

    log.warning("vision: 重试仍空，返回明确标记: %s", path)
    return EMPTY_RESPONSE_MARK


class MediaConverter:
    """provider: 带 vision_file 的 LLM provider；
    writer: 写回回调 fn(session, sender, old_content, new_content)。"""

    def __init__(self, provider, writer, max_workers: int = 2):
        self._provider = provider
        self._writer = writer
        self._pool = ThreadPoolExecutor(max_workers=max_workers,
                                        thread_name_prefix="media")

    def needs_convert(self, msg) -> bool:
        """该消息是否需要媒体转换（未标注的多媒体）。"""
        ctype = getattr(msg, "content_type", "text") or "text"
        if ctype not in MEDIA_TYPES:
            return False
        if not self._image_source(msg):
            return False
        return (ANNOTATED_MARK not in (getattr(msg, "content", "") or "")
                and _LEGACY_MARK not in (getattr(msg, "content", "") or ""))

    @staticmethod
    def _image_source(msg) -> str:
        """图源路径：media_path（段条带归档图，更完整）优先，
        crop_path（气泡级裁图）兜底。返回本地存在的绝对路径，否则 ""。"""
        for p in (getattr(msg, "media_path", None) or "",
                  getattr(msg, "crop_path", None) or ""):
            if not p:
                continue
            if os.path.isabs(p):
                if os.path.exists(p):
                    return p
                continue
            # media_path 相对 workspace/media（归档约定）；
            # crop_path 相对 workspace（crops/<群>/xx.jpg）
            for root in (MEDIA_ROOT, WORKSPACE):
                cand = os.path.join(root, p)
                if os.path.exists(cand):
                    return cand
        return ""

    def convert_all(self, session: str, messages) -> int:
        """并发转换 messages 里所有待标注条目，写回日志并更新内存。
        返回转换成功条数。单条失败/超时 → 保留占位符，不阻塞。"""
        targets = [m for m in messages if self.needs_convert(m)]
        if not targets:
            return 0

        def _one(m):
            try:
                path = self._image_source(m)
                if not path:
                    log.warning("媒体文件不存在，跳过转换: %s/%s",
                                getattr(m, "media_path", ""),
                                getattr(m, "crop_path", ""))
                    return False
                desc = _vision_with_retry(self._provider, path, PROMPT)
                desc = desc.strip()[:300]
                orig = (m.content or "").strip() or "[图片]"
                new_content = f"{orig}{ANNOTATED_MARK}{desc}"
                self._writer(session, m.sender, m.content, new_content)
                m.content = new_content

                # 将多模态识别结果同步更新写回对应 sidecar json 文件
                json_path = os.path.splitext(path)[0] + ".json"
                if os.path.exists(json_path):
                    try:
                        with open(json_path, "r", encoding="utf-8") as jf:
                            sdata = json.load(jf)
                        sdata["vision_description"] = desc
                        with open(json_path, "w", encoding="utf-8") as jf:
                            json.dump(sdata, jf, ensure_ascii=False, indent=2)
                    except Exception:  # noqa: BLE001
                        log.exception("更新媒体 sidecar json 失败: %s", json_path)

                return True
            except Exception:  # noqa: BLE001
                log.exception("媒体转换失败: %s", path)
                return False

        futures = [self._pool.submit(_one, m) for m in targets]
        done = 0
        for f in futures:
            try:
                if f.result(timeout=PER_ITEM_TIMEOUT):
                    done += 1
            except Exception:  # noqa: BLE001
                log.warning("媒体转换超时/异常，降级占位符")
        if done:
            log.info("[%s] 媒体转换完成 %d/%d", session, done, len(targets))
        return done
