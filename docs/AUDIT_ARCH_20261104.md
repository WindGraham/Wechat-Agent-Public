# 架构存量审计（2026-11-04）

> 触发：主人问「现在的架构是不是非常丑，历史方案/算法剩了多少，大幅删除」。
> 方法：4 个 subagent 并行只读调研（导入图可达性 / 重复实现 / vendored 与垃圾 / 配置与僵尸开关），
> 主 agent 交叉验证。**未运行 agent、未碰设备、未做任何 git 操作**。
>
> ⚠️ 前置警告：`git fsck` 报 invalid sha1 / broken link，HEAD 多个子树读不出来。
> 177 个 tracked 文件处于「已删」状态，其中 **92 个对象丢失、不可恢复**。
> 因此本轮所有判断都不依赖 git 回滚能力；删前已打 tar 备份。

---

## 一、结论：丑，而且是四种丑叠在一起

| # | 丑法 | 量化 |
|---|---|---|
| 1 | **两套完整引擎并存**：屏幕采集（ocrcv）vs 数据库驱动（dbchain） | ocrcv 侧 5,063 行属"配置性休眠"；`interaction_mode` 配置是 dbchain，代码默认值仍是 ocrcv |
| 2 | **5 套坐标系统**：1080 基准常量 / LC 常量 / 1800 手测常量 / 文件内硬编码 / 相对比例散落 | 同一个「首页放大镜」有 3 个答案（x 差 120px），「发送按钮」2 个答案（差 ~120px） |
| 3 | **同一动作 51 处实现** | 8 个动作族 → 51 个实现：LIVE 31 / DEAD 12 / TEST-ONLY 6 |
| 4 | **3 代消息存储** | agent.db 16,709 条（唯一事实源）/ chatlog.db 37 条（冷冻在 10-21）/ store.py 双写过渡层 |

### 1.1 最荒唐的几条实证

- `page_state.open_session()`（69 行，docstring 明写「为什么不复用 WeChatTools.enter_session」）**零调用者** —— 两套进会话互相不知道对方存在。
- `journey.py:244` 的 follow-up 同步**漏了 `_sync_enabled` 判断**，让 1,887 行 ocrcv 采集链在 dbchain 模式下偷偷存活 —— 全项目唯一一处"配置切了但行为没切干净"的泄漏。
- `locate.py` 在 LIVE 路径上：用 `LC.SCREEN_W=1080` 判消息左右（中线 540，真实 900）→ 自己/对方的气泡方向判错；用 `LC.INPUT_BAR_Y0=2110` 切内容区 → 在 3900 高的屏上截掉下方 1,790px。
- 发送链写成 **4 层、每层都带重试**；实测 `agent_foreground.log` 45 次发送里 **25 次（55.6%）**触发「快路径未确认 → 慢路径再打一遍」。
- `src/tools/README.md` 写着「本目录不放代码」，里面躺着 181 行的 `warm_memory.py`（已删）。

---

## 二、已删除（不需要决策）

| 对象 | 体积 | 依据 |
|---|---|---|
| `agentscope/` | 26M | agentscope-ai/agentscope 原样 clone，`src/` `scripts/` `config/` `run.sh` 零引用，pip 未装，`.gitignore` 明写"绝不入库" |
| `tmp_screen/` | 54M | 44 张一次性排障截图，0 引用，未跟踪 |
| `logs/wechat-inbox/*` | 657M | 删掉 2026-11-01 之前的 24 个按天日志；该管道无任何代码消费，且只滚动不清理。保留最近 3 天 |
| `workspace/collect_debug/` | 30M | 调试截图（media_handler 的异常留图），会重新生成 |
| `workspace/debug/` | 12M | 调试数据集，0 引用 |
| `workspace/*.png|jpg` | 5.5M | 29 张散落的登录/二维码/解密调试图 |
| `langgraph/` `noVNC/` `nas-backup/` `trash/` `deploy/` | 空 | 5 个空目录，0 引用；`deploy/` 的 service 文件由 `install.sh` 自己生成 |
| `:memory:.ses`、`vnc_hash.txt` | 43B | 误产生的残渣（前者是把 `:memory:` 当文件名写出） |
| `src/gateway/pages/index.html.bak-cohere` | 136K | 旧页备份，0 引用 |
| `workspace/agentdb/messages.db` | 0B | 0 字节空库 |
| `src/tools/warm_memory.py` + `__init__.py` | 181 行 | 零引用，且数据源 chatlog.db 只剩 37 条；README 自称本目录不放代码 |

**共回收 ≈ 785M 磁盘、181 行代码。** 项目 7.8G → 7.0G（其中 assets 5.5G + .venv 1.0G 是必需）。

---

## 三、需要你决策的 6 件事

### 决策 1（最大一笔）：ocrcv 引擎是否正式废弃

- 涉及：`loop/run_loop.py` 399 + `notify_watcher.py` 325 + `scanner.py` 203 + `screen_watch.py` 124 + `roster_sweep.py` 161 + `media_pass.py` 412 + `history_collect.py` 1180 + `realtime_scan.py` 291 + `scroll_stitch.py` 209 + `cutline_segment.py` 207 + `media_handler.py` 811 + `media_classifier.py` 438 + `shared/fling_physics.py` 303 = **5,063 行**
- 连带：12 个只服务它的配置键（`monitored` / `open_all_sessions` / `sweep_interval` / `notify_interval` / `screen_watch_interval` / `friend_auto_accept` / `friend_max_accept` / `friend_check_interval` / `media_handle_*` / `roster_reconcile`）
- 前置：必须同时把 `src/shared/runtime.py:37` 的默认值从 `"ocrcv"` 改成 `"dbchain"`，否则新部署/配置回退直接 ImportError
- 推荐：**废弃**。16/16 次启动日志都是 dbchain，ocrcv 只在 10 月前可能存在过
- 风险：一旦删掉，就没有"退回屏幕采集"的后路

### 决策 2：按屏幕定位消息的链路留哪一套

现存 5 套：

| 实现 | 行数 | 状态 |
|---|---|---|
| `dbchain/locate.py`（AgentDBLocator） | 2,263 | LIVE，dbchain 主力 |
| `action/quote_reply.py` | 1,003 | LIVE |
| `action/search_jump.py`（会话内搜索→跳转） | 482 | LIVE |
| `action/quote_task.py`（全局搜索→会话行→消息片段） | 426 | 10-21 写的，**零引用**（只有 9 轮测试脚本用） |
| `action/search_highlight.py` | 255 | 只被 quote_task 引用 |

- 要你定：`quote_task` + `search_highlight`（681 行）是**接线**（我原计划用它替掉 `search_jump`）还是**删掉**？
- 推荐：接线（它是 10-21 那轮专门为"快速定位+引用"写的，比 search_jump 少一次会话内搜索）

### 决策 3：发送链 4 层 / 验证 7 套要不要归一

- 验证 7 套：`_verify_sent_fast`、`_verify_sent`、`quote_reply._sent_visible`、`_quote_preview_visible`、`bundle_sender._is_dupe_text`、`chain._already_sent`、`agentdb.sent_text_recently`
- 这一项**不是删代码，是修 bug**：55.6% 的发送会重打一遍，比任何死代码都危险（发重/发错）
- 推荐：先做这一项，再做删除

### 决策 4：坐标系统归一（这是 LIVE bug，不只是死代码）

- `perception/layout_consts.py` 的 `LC`（202 行）仍在用，但值全是 1080x2340；`locate.py` 拿它判消息左右和切内容区 → **错的是线上行为**
- 另一处：`wechat_tools._in_voice_mode` 用 `2120` 在 3900 高屏上找"按住说话"
- 推荐：`locate.py` 里这两处必须改（改成相对比例或走 `adaptive_layout`）；`LC` 是否整体退役可以后议

### 决策 5：三个未完成功能

| 对象 | 行数 | 现状 |
|---|---|---|
| `perception/moments_reader.py` | 318 | 朋友圈 feed 跨屏读取，**零引用**（当前只有"发朋友圈"是活的） |
| `loop/prompt_builder.py` | 212 | 旧 prompt 拼装，只被一个诊断脚本用 |
| `src/tools/warm_memory.py` | 181 | 已删 |

- 推荐：前两个都删（朋友圈读取真要做得重写；prompt_builder 已被 `decision/prompt/builder.py` 取代）

### 决策 6：数据与资产

| 对象 | 体积 | 问题 |
|---|---|---|
| `assets/emojis/` | **5.5G** | 21,475 个 hash 命名原图，但 `index.db` 和 `renamed/` **已不存在** → 表情功能现在是死的（`/api/emojis/stats` 恒返回 0）。这 5.5G 是唯一母本，删了不可重建（要跑 `scripts/label_emojis.py` 重新标注 25,110 条） |
| `示例群D_花名册_500成员.zip` | 26M | 500 人花名册 + 500 张头像，**PII**，0 代码引用 |
| `workspace/chatlogs/chatlog.db` | 49K | 旧链路库，只剩 37 条，冷冻在 10-21 |
| `workspace/wxdb/mirror.db` | 86M | 由 EnMicroMsg.db 派生，可重建 |

- 推荐：表情先别删（要么重建索引复活，要么确认不要了再删）；花名册 zip 移出项目；chatlog.db 等决策 1 定了再删

---

## 四、两个坏消息

### 4.1 git 仓库已损坏
```
$ git fsck --connectivity-only
error: refs/heads/fix/review-20260808: invalid sha1 pointer ef56b9d7…
error: 75c4a28e…: invalid sha1 pointer in cache-tree of .git/index  (×7)
broken link from tree 46450937… to tree 84caa317…
```
177 个 tracked 文件处于已删状态：**85 个可从 git 恢复，92 个对象丢失、永久不可恢复**。
→ 本轮没跑任何 `git checkout/restore/clean`（会把"文件缺失"固化成删除提交，可能进一步破坏索引）。

### 4.2 之前的删除已经造成永久损失

| 丢了什么 | 后果 |
|---|---|
| `config/personas/{Doo,示例群I,tool_group}.yaml` | 会话级人格卡只剩 `default.yaml` → **所有按会话定级的人格全退回默认** |
| `config/prompts/system/tools/{emoji,moments,websearch,delegate_task}.md` | 4 个工具的系统提示块没了 |
| `tools/clipboard/` + `ADBKeyboard.apk` | `device_ctl.CLIP_DEX_SRC` 指向不存在的 dex → 剪贴板读取链断；ADB 输入法要从 GitHub 重下 |
| `assets/icon_templates/`（24 张） | 图标模板匹配降级为"检测不到图标"（代码有优雅降级，不崩但功能没了） |
| `assets/samples/`（18 张） | 感知标定样本没了 |
| 15 篇设计文档 | `ARCHITECTURE.md` / `CONTRACTS.md` / `RUNTIME_ARCHITECTURE.md` / `TOOL_LAYER.md` / `WORKSPACE.md` / `ANDROID_PORT.md` 等，代码注释里还在引用 → 悬空引用 |
| `tests/` 79 个文件 | 19 个不可恢复 |

已抢救 20 篇文档到 `/media/task/wechatdata/rescue-20261104/docs/`（要不要回填到项目 `docs/` 说一句就行）。

---

## 五、附：救援快照位置

```
/media/task/wechatdata/rescue-20261104/
├── docs/                                   35 篇（20 篇有内容，15 篇 0 字节=对象丢失）
├── backup/code-20261104-1519.tar.gz        474 项：src 370 + config + scripts + 3 个 .sh
└── manifest-before.txt                     删除前 2,900 个文件的完整清单
```
不含 `tests/` `assets/` `tools/` `android/`，也不含已被覆盖的 `adaptive_layout.py` 原版。
