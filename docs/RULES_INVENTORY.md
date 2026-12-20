# 规则清单（唯一权威索引）

本文件回答两个问题：**系统里有哪些规则**、**每条规则靠什么强制**。
原则：**能在代码里硬拦的，绝不只写在 prompt 里**——prompt 只是第二层。

## 一、规则表

| 规则 | prompt 块 | 代码硬强制点 | 回归测试 |
|---|---|---|---|
| **会话隔离**：A 会话知道的信息绝不进 B 会话（历史/人物记忆/私聊不入群/跨会话投递不搬内容） | `system/rules/session_isolation.md` | `MemoryStore.fact_visible()`（唯一判定）；`MemoryInjector._fact_tag()`；`MemoryTool._search` **与 `_read`** 结果过滤；`get_context_for_extraction(strict=)`；**websearch 本地段** `SearchService(visible_fn=)`；**预热/特殊 prompt** 记忆写入 `auto=True`（禁写 global）；**整合**按 source 分组 + 禁 add | `tests/test_memory_isolation.py`、`tests/test_isolation_bypass_audit.py` |
| **不许重复回答** | `system/rules/no_repeat_reply.md` | 已回复登记（seq 键）+ 发送层正文判重（`BundleSender._is_dupe_text` / AgentDB `is_mine` 窗口 1800s）+ `UnifiedQueue` 超龄丢弃 | `tests/test_duplicate_reply_guard.py` |
| **引用意向**（隔几句就带引用） | `system/rules/quote_intent.md` | `decider._inject_quote_for_at()` 三条自动注入路径；引用失败 → 降级普通发送（绝不丢回复） | `tests/test_quote_locate_anchor.py`、`scripts/verify_quote_live.py` |
| **仅@回复 / 静默模式** | 无（纯代码闸门，写进 prompt 反而浪费 token） | `decider.decide_session()`：`silent_mode`（所有群聊）与 `_is_mention_only()`（名单/会话配置）同一个闸门；消息照常入库 | `tests/test_mention_only_and_seed.py` |
| **非真人会话不回复** | 无 | `BLOCKED_SESSIONS`（通知+行动双通道）+ AgentDB `dbchain_ignore_official`（official/system 不入决策） | `tests/test_enter_session_search.py::test_non_human_sessions_blocked` |
| **新消息 / 已回标注** | `system/rules/session_isolation.md` §3 | `ContextBuilder` 冻结日志（表头无条数、行内不补 `[已回]`）+ 尾部 `【已回过】` 索引 | `tests/test_prompt_cache_layout.py` |
| **全局记忆归属**（global 只放"我自己/主人"的通用设定） | `system/rules/session_isolation.md` §4 | `MemoryTool._add(auto=True)` 把自动提取的 `scope=global` 强制降级为 session | `tests/test_memory_isolation.py::test_auto_extraction_cannot_write_global` |

## 二、规则块怎么装配

清单在 **`src/decision/prompt/rules_manifest.py`**（唯一权威来源）：

```python
DBCHAIN_RULES = (
    "system/rules/session_isolation.md",
    "system/rules/no_repeat_reply.md",
    "system/rules/quote_intent.md",
)
```

- 由 `main.py::_make_system_extra_fn()` 在**运行期是 dbchain** 时追加；
- **不许**写进 `config/prompts/order.txt`——那是静态装配清单，写进去 ocrcv 旧链路
  的 prompt 会跟着变，`scripts/compat_check_ocrcv_prompt.py` 的 11 个用例逐字节
  对拍立刻失败。

加一条规则：① 写 `config/prompts/system/rules/<name>.md`；② 登记进
`DBCHAIN_RULES`；③ 在本表补一行（含**代码硬强制点**）；④ 跑
`tests/test_rules_manifest.py` + `scripts/compat_check_ocrcv_prompt.py`。

## 三、开关速查

| 开关（`config/runtime.json`） | 默认 | 作用 |
|---|---|---|
| `silent_mode` | `false` | **静默模式**：所有群聊"无 @ 不回复"（私聊不受影响） |
| `mention_only_sessions` | `[]` | 单会话"无 @ 不回复"名单（显示名或 talker）；也可用 `workspace/runtime/session_config.json` 热改 |
| `memory_isolation_strict` | `true` | 记忆会话隔离：只注入来源就是本会话的条目；`false`=宽松（跨会话注入+来源标注） |
| `prompt_cache_friendly` | `true` | DeepSeek 缓存友好布局（冻结日志/时间后置/双 user 消息）；`false`=回退旧布局 |
| `history_buffer` | `50` | 历史窗口锚定缓冲（`0`=关；配合缓存布局用） |
| `dbchain_ignore_official` | `true` | 官方号/系统会话只入库、不触发决策 |
| `reply_skip_backlog_on_start` | `true` | 启动只回新消息（停机积压只入库） |

## 四、静默模式怎么开

静默模式 = **所有群聊"无 @ 不回复"**（私聊不受影响）。两种开法：

```bash
# ① 改配置文件（agent 运行中也会在 ~30s 内热生效，不需要重启）
#    config/runtime.json:  "silent_mode": true

# ② 走网关 API（同样热生效）
curl -X PUT http://127.0.0.1:13014/api/runtime \
     -H 'Content-Type: application/json' -d '{"silent_mode": true}'
```

关掉就是 `false`。单个会话的例外（某个群即使静默也要回）仍由
`mention_only_sessions` / `workspace/runtime/session_config.json` 控制——
注意两者是**叠加**的：静默模式打开时，所有群聊都按"无 @ 不回"处理，
单个会话的 `mention_only: false` 不能把它从静默里"捞出来"（要单独回某个群，
请关掉静默模式，改用 `mention_only_sessions` 点名）。

日志里怎么确认生效：`[群名] 静默模式（群聊无@不回），本轮无@ → 跳过回复（N 条已入库）`，
也就是消息照常入库/进历史/进记忆，只是不触发模型。
