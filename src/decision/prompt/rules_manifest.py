# -*- coding: utf-8 -*-
"""rules_manifest.py — dbchain 规则块的**唯一权威清单**。

为什么要有这个文件：
  规则块（会话隔离 / 不许重复回答 / 引用意向）都放在
  `config/prompts/system/rules/*.md`，但**不能**写进 `config/prompts/order.txt`
  ——那是静态装配清单，写进去 ocrcv 旧链路的 prompt 会跟着变，
  `scripts/compat_check_ocrcv_prompt.py` 的逐字节对拍立刻失败。
  所以它们由 main.py 的 `system_extra_fn` 按"运行期是不是 dbchain"追加，
  清单集中在这里，避免规则散落在多处、加一条忘一处。

加一条规则的步骤：
  1. 写 `config/prompts/system/rules/<name>.md`；
  2. 登记到下面的 `DBCHAIN_RULES`（顺序=拼接顺序，越靠前越显眼）；
  3. 在 `docs/RULES_INVENTORY.md` 补一行：规则 → 文件 → **代码强制点**
     （能硬拦的必须在代码里拦，prompt 只是第二层）。
  4. 跑 `tests/test_rules_manifest.py` + `scripts/compat_check_ocrcv_prompt.py`。
"""

#: dbchain 专属规则块（system/ 前缀是 PromptLibrary 的相对路径约定）
DBCHAIN_RULES = (
    "system/rules/session_isolation.md",   # 会话隔离：历史/记忆/跨会话
    "system/rules/no_repeat_reply.md",     # 不许重复回答（已回登记）
    "system/rules/quote_intent.md",        # 引用意向（默认带引用）
)

#: 能力附加块：交互层真的接上了该能力才追加（不是规则）
CAPABILITY_IMAGE_VIEW = "system/tools/view_image.md"
CAPABILITY_HARVEST_MEDIA = "system/tools/harvest_media.md"


def dbchain_rules() -> tuple:
    """dbchain 规则块路径元组（给 system_extra_fn 用）。"""
    return DBCHAIN_RULES


def capability_blocks(*, image_view: bool = False, harvest_media: bool = False) -> tuple:
    """按运行期能力返回附加块。"""
    blocks = []
    if image_view:
        blocks.append(CAPABILITY_IMAGE_VIEW)
    if harvest_media:
        blocks.append(CAPABILITY_HARVEST_MEDIA)
    return tuple(blocks)
