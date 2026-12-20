# Proxy Prompt 拼接清单（2026-09-09，按用户定稿）

> 目标：dbchain 模式下 proxy 最终发给 LLM 的 prompt 由下面这些块按序拼成。
> 每块标注：**来源 / 格式 / 现状**。✅=已就绪可直接用，⚠️=需 proxy 侧改造。

## 一、system 层（静态块，`config/prompts/order.txt` 装配）

| # | 块 | 来源 | 现状 |
|---|---|---|---|
| S1 | 人格卡 | `config/personas/<会话>.yaml` → `PersonaRenderer.render(session)`（默认 default.yaml，2,589 字符） | ✅ |
| S2 | 输出协议 | `config/prompts/system/output_protocol.md`（reply/silent/quote/task/tool/image/file/sticker/moments 的 XML 契约） | ✅ 不动 |
| S3 | 工具说明 | `system/tools.md` + `tools/{delegate_task,memory,websearch,emoji,moments}.md` | ✅ 不动 |

## 二、user 层（动态块，按下列顺序拼接）

| # | 块 | 内容与格式 | 来源 | 现状 |
|---|---|---|---|---|
| U1 | 会话信息 | `会话: {显示名}（群聊/私聊） talker={talker} \| 时间: YYYY-MM-DD HH:MM 周X` + `【触发原因】{trigger}` | `sessions.name` / reader | ✅ 建议补 talker 字段 |
| U2 | 本群目标 | 网关按会话配置的 goal | `providers.session_options.goal` | ✅ 不动 |
| U3 | 记忆块（拆三层） | ①**人格/L0**：主人是谁、核心身份（`workspace/memory/global.json`，当前空 ⚠️ 需补）<br>②**群记忆**：按 talker 直取 `sessions/<talker>.json` **全部** facts<br>③**人物记忆**：历史窗口里出现的每个 `sender_wxid` → `users/<wxid>.json`，每人限 N 条（建议 15）<br>④可选：在场人名单（显示名+wxid）<br>**会话隔离（2026-09-09 用户硬要求，`memory_isolation_strict` 默认 True）**：条目按 `source` 判定，只有来源**全部**属于当前会话的才注入——A 会话里知道的信息绝不进 B 会话；私聊来源的人记忆群里一律不注入；`search` 与提取上下文同规则；自动提取不得写 `scope=global`。宽松模式（False）跨会话注入但带 `[来自私聊]`/`[来自其它群]` 标注 | MemoryStore / injector | ✅ |
| U4 | 已知会话名单 | `- {name}（群聊/私聊）`，按最近活跃倒序，限 15 条 | `reader.known_sessions()` | ✅ 契约已对齐旧版 |
| U5 | 历史记录 | 最近 **200** 条，每行：`#{seq} {HH:MM} {显示名} <wxid> : {内容}`<br>内联：`[图#N]` / `[表情#md5:xxxxxx]` / `[链接] {标题} {url}` / `↩回复#{seq} : {正文}`（目标在窗口外时 `    ↪引用「{人}: {原文}」`）/ `系统 : {文本}` / `未知成员 <talker>` | `reader.get_context(talker, n=200)` + `prompt_fmt.format_history_and_attachments(..., max_rows=200)` | ⚠️ 需把 `builder.render_history` 换成 `prompt_fmt` |
| U6 | 新消息 | `m1..mN`（或统一用 `#seq`）— 供输出 `ref=` 引用；建议与 U5 同一编号体系 | `reader.get_new_since` | ✅ 建议统一编号 |
| U7 | 执行中任务 | 台账（防重复委派） | TaskLedger | ✅ 不动 |
| U8 | 工具返回 | 上一轮 tool 反馈 | proxy | ✅ 不动 |
| U9 | 链接内容 | `【链接内容】🔗 {url}\n{正文}`，最多 3 条 × 3000 字；**抓取结果回写 `extra.enrich` 永久缓存**。**链接卡不再点开复制，URL/标题取自 AgentDB `messages.extra_json.url/title`**（2026-09-09 起；旧"点卡→⋯→复制链接→读剪贴板"已废弃） | `media_enrich` + reader.update_content | ⚠️ 缓存回写需接 |
| U10 | 附件段 | `[附件]` + `图#{img_idx} = {相对 workspace 路径} ({原图/原图未下载/缩略图已失效}) {宽x高} {发送者} {HH:MM}` | `prompt_fmt.format_attachments` | ✅ 需与 U5 同 `max_rows` |
| U11 | 多模态附件 | 按 `img_idx` 附图：默认缩略图（明文 JPEG，p50 210px）；高清走"点开取 image2 原图 + `src/shared/wxgf.py` 解码"后换 `full_path`（旧"保存到相册"流 2026-09-09 起废弃），**编号不变** | `AgentDBReader` + `AgentDBImageFetcher` | ⚠️ 附件编号需与 `[图#N]` 统一 |

## 三、每块的取数接口（现状已就绪）

```python
reader = AgentDBReader(lambda: "workspace/agentdb/agent.db")
rows   = reader.get_context(talker, n=200)          # → AgentMessage（属性+dict 双兼容）
new    = reader.get_new_since(talker, last_seq)
name   = reader.get_display_name(talker)            # sessions.name
pairs  = reader.known_sessions(limit=15)            # [(显示名, is_group)]
hist, att = format_history_and_attachments(rows, name, talker, max_rows=200)
persona = PersonaRenderer().render(name)
```
`AgentMessage` 关键字段：`seq / sender / sender_wxid / is_mine / kind / text / content / extra / img_idx / thumb_path / full_path / mentions / ts_hint`。

## 四、proxy 侧需改造的清单（按优先级）

| # | 改什么 | 位置 | 依据 |
|---|---|---|---|
| P1 | **注入层按 talker/wxid 直取**：群记忆 `sessions/<talker>.json` 全量；人物记忆遍历窗口 `sender_wxid` 取 `users/<wxid>.json`；**解除 `list_scope("all")` 的 500 条上限** | `src/decision/memory/injector.py`、`store.py` | R1：真主人记忆进不了 prompt、7/8 群记忆不可达 |
| P2 | **历史段换 `prompt_fmt.format_history_and_attachments`**（带 `#{seq}`/`<wxid>`/`[图#N]`/`↩回复#`），200 条口径与 reader 统一 | `src/decision/prompt/builder.py:58-74` | R1/R5：生产历史无 wxid 无 seq、3 个"主人"无法区分 |
| P3 | **记忆文件名统一 wxid**：运行期 `MemoryStore.add(scope="user")` 也写 `users/<wxid>.json`（现在按昵称落盘 → 同一人两份记忆） | `src/decision/memory/store.py:79-114` | R1 |
| P4 | **quote 用结构化字段**：`extra.ref_name/ref_content`（已扁平化）而非按 `\n` 切 content | `builder.py:49-56` | R1：27% 引用正文被 XML 吞 |
| P5 | **link 带标题**：统一走 `prompt_fmt.link_content` | `builder.py` / `store._build_content` | R1：2,411 条标题全丢 |
| P6 | **`update_content` 用新签名** `(talker, seq, content)`；富化写 `extra.enrich`，`_format_content` 优先读 | `proxy.py:330` | W6 已实现双签名 |
| P7 | **`mentions` 语义**：只标 @我（reader 已实现），policy 里剩余 3 处 `m.sender/m.content` 改属性访问 | `policy/rules.py:112,121,125,131` | R5 |
| P8 | **多模态词表统一**：`media_enrich.IMAGE_TYPES` 加 `multimedia`（或 store 把 video/file 单独映射） | `media_enrich.py:27`、`store.py:113` | R5：video 永远进不了多模态 |
| P9 | **L0 人格记忆落盘**：`global.json` 现为空；主人核心事实写入并豁免上限 | `workspace/memory/global.json` | R1 |
| P10 | **token 预算裁剪**：历史+memory+链接+附件统一算预算（实测 200 历史+群+人物+人格 ≈ 13.7k token，可设 30k 上限分层降级） | `builder.py` | R1 |
| P11 | **记忆键统一后清理别名兜底**：注入优先 wxid，`resolve_user` 别名只作兜底且冲突时拒绝 | `store.py` | R1 + 已做数据侧治理 |
| P12 | **多模态 provider 切换保留**：窗口有图 → 切 vision 模型；`attach_images` 的编号改用 `img_idx` | `decider.py:249-262`、`media_enrich.py:172` | R1：三套图片编号 |

## 四之二、实施记录（2026-09-09，已落地）

| # | 落地方式 | 回归测试 |
|---|---|---|
| P0 | **新发现并修复**：`AgentDBReader` 只认 talker，而决策层传的是 `LogUpdated.session`=显示名 → `get_context("示例群I")` 返回 0 行（决策层全盲）。现 `get_context/get_new_since/last_is_group/get_display_name/update_content` 全部先 `_resolve_talker`（talker → name → 撞名取最近活跃），并新增 `resolve_talker/resolve_wxid/find_message_seq` | `test_proxy_dbchain_prompt.py::TestReaderKeyResolution` |
| P1 | `MemoryInjector._build_dbchain`：L0 全量 / `sessions/<talker>.json` 全量 / 窗口 `sender_wxid` → `users/<wxid>.json`（每人 ≤15，在场人按最近发言 ≤12 人）/ 在场人名单；`list_scope(limit=0)` 改为不截断 | `TestInjectorDbchain` |
| P2 | `ContextBuilder.render_history/render_new_messages` 检测 dbchain 行（有 `kind/talker/img_idx`）→ `prompt_fmt`；`[@我]` 标记保留；新消息与历史同口径（`m1 叮当 <wxid> : [图#3]`） | `TestBuilderDbchain` |
| P3 | `MemoryStore(id_resolver=...)`：`_user_key` 把显示名解析成 wxid 后落盘，`display` 字段留原名；`MemoryService/ToolExecutor` 注入 reader 的 `resolve_wxid`；提取事件带 `session_key`（talker）+ `user_map`（窗口行 wxid） | `TestStoreKeys` |
| P4/P5 | `_render_content`：有 `extra.ref_*` 用结构化引用，link 有 `text/extra` 走 `link_content`；无 extra 的 legacy 行逐字不变 | `TestBuilderDbchain::test_structured_quote_and_link_legacy_rows` |
| P6 | `Proxy._write_back` 先 `find_message_seq` 拿 `(talker, seq)` 再走新签名，失败回退旧签名 | `TestWriteBackAndPolicy` |
| P7 | `policy/rules.py` 新增 `_get`，`must_reply/unreplied_mentions/mark_replied` 全走它 | `TestWriteBackAndPolicy::test_policy_accepts_dict_rows` |
| P8 | `IMAGE_TYPES` 加 `multimedia`；`_image_abs` 增加 `full_path/thumb_path`（dbchain 相对 workspace 根） | `TestMediaEnrich` |
| P9 | `scripts/seed_global_memory.py`（幂等）→ `global.json` 6 条 pinned 事实（身份/主人/能力/边界）；`store.add(pinned=True)` 豁免淘汰 | `TestStoreKeys::test_pinned_exempt_from_limit` |
| P10 | `ContextBuilder._fit_budget`：已知会话 → 历史（丢最旧，保留 ≥20 行）→ 记忆（丢尾部，保留 ≥8 行）；`decider._token_budget` 缺省 dbchain 30000、ocrcv 0（不裁剪，旧链路不变） | `TestBuilderDbchain::test_token_budget_layered` |
| P11 | `resolve_user`：wxid 优先 → 昵称文件 → 别名反查，**多命中拒绝召回** | `TestStoreKeys::test_alias_conflict_refused` |
| P12 | `collect_media` 返回 `(path, label, img_idx)`；`attach_images` 有 img_idx 用 `【图#N：…】`，否则沿用顺序号 | `TestMediaEnrich` |
| U10 | `decider._llm_loop` 用 `render_attachments(history, max_rows=len(history))`，与历史段同窗口，附在【链接内容】之后 | `TestBuilderDbchain::test_history_and_new_and_attachments` |

实测（生产 agent.db，只读）：8 个会话各 200 条历史 + 三层记忆 + 人格 + 附件段，
token 16.8k–28.7k（最大者触发一次 P10 裁剪，33.4k → 28.7k），无空记忆、无缺 wxid。


## 五、不动的部分

- 输出协议与工具说明（S2/S3）、任务台账（U7）、工具返回（U8）、
  `LogUpdated` 上行契约（session=显示名）、`submit_bundle` 下行 XML 块、
  任务回执 prompt、特殊 prompt、ocrcv 链路全部行为。
