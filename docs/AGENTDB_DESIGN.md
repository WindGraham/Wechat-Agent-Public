# AgentDB 与新交互链路方案（2026-09-08 v1）

> 前置：EnMicroMsg.db 已解密（密钥/管线/风险分析见 Android-Wechat-DataBase/README_解密记录.md），
> WAL 实时镜像已实盘（1–2s 延迟）。本文定义两块：
> **块一**：清洗后的 agent 专用数据库（AgentDB）格式 + prompt 历史记录样式；
> **块二**：屏幕交互算法（进会话 / 精准引用 / 点大图）。
>
> 已实测确认（2026-09-08 23:11）：**微信消息到达即落库，与是否点开会话、是否停在
> 桌面无关**。证据：最近 24h 有 10 个会话 3,758 条入库，其中 示例群I 1,930 条、
> 示例群J 891 条（agent 白名单期从未进入），公众号潇湘晨报 51 条（从未在屏幕上
> 打开过）。免打扰/折叠群同样收录。撤回消息以 type=10000 系统消息留痕。

## 块一：AgentDB 格式与 prompt 样式

### 1. 定位

不直接读微信库。链路：`mirror.db（微信明文副本）→ ETL 转换算法 → AgentDB`。

**全量纳入原则（2026-09-08 用户定）**：所有群聊、所有会话、所有消息
**全部入库**——含公众号（gh_*）、服务通知、文件传输助手、免打扰/折叠群，
不过滤、不抽样。唯一例外是 isSend=2（发送中瞬态，6 条）。过滤只发生在
**决策触发层**（哪些会话值得回复是策略问题），绝不发生在数据层——
数据层丢了的上下文，决策层永远拿不回来。
AgentDB 是 agent 的唯一事实源：schema 自控、字段冗余到位、图片索引稳定，
prompt 组装零 join 零判断。

### 2. Schema（SQLite，`workspace/agentdb/agent.db`）

```sql
-- 用户档案：四元组全字段，空就是空串（agent 可见"没有"这个事实）
CREATE TABLE users (
  wxid        TEXT PRIMARY KEY,
  nickname    TEXT NOT NULL DEFAULT '',   -- 微信昵称
  remark      TEXT NOT NULL DEFAULT '',   -- 我的备注
  alias       TEXT NOT NULL DEFAULT '',   -- 微信号
  utype       INTEGER NOT NULL DEFAULT -1,-- 1=自己 3=陌生人 4=好友 0=公众号 33=系统
  is_self     INTEGER NOT NULL DEFAULT 0  -- 陈曦/主人双账号=1
);

CREATE TABLE chatrooms (
  talker      TEXT PRIMARY KEY,           -- xxx@chatroom
  name        TEXT NOT NULL DEFAULT ''    -- 当前群名（改名跟随）
);

CREATE TABLE chatroom_members (
  talker      TEXT NOT NULL,
  wxid        TEXT NOT NULL,
  group_nick  TEXT NOT NULL DEFAULT '',   -- 群昵称（空=未设置）
  inviter     TEXT NOT NULL DEFAULT '',   -- 邀请人 wxid
  PRIMARY KEY (talker, wxid)
);

-- 会话表
CREATE TABLE sessions (
  talker      TEXT PRIMARY KEY,           -- wxid 或 xxx@chatroom
  kind        TEXT NOT NULL,              -- chatroom/private/official/system
  name        TEXT NOT NULL,              -- 当前显示名（进会话用它）
  msg_cursor  INTEGER NOT NULL DEFAULT 0, -- 已转换到的最大 wx_msg_id
  img_cursor  INTEGER NOT NULL DEFAULT 0  -- 图片编号水位
);

-- 消息表：行内冗余发送者四元组（prompt 组装零 join）
CREATE TABLE messages (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  talker      TEXT NOT NULL,
  seq         INTEGER NOT NULL,           -- 会话内连续序号（ETL 分配）
  wx_msg_id   INTEGER NOT NULL,           -- 微信 msgId
  msg_svr_id  INTEGER NOT NULL DEFAULT 0,
  ts          INTEGER NOT NULL,           -- createTime ms
  sender_wxid TEXT NOT NULL DEFAULT '',   -- 私聊=talker；群聊=前缀拆出；系统=''
  sender_group_nick TEXT NOT NULL DEFAULT '',  -- 发送时快照（改名不改历史）
  sender_nickname  TEXT NOT NULL DEFAULT '',
  sender_remark    TEXT NOT NULL DEFAULT '',
  is_mine     INTEGER NOT NULL DEFAULT 0,
  kind        TEXT NOT NULL,              -- text/image/emoji/link/quote/voice/video/
                                          -- file/chathistory/redpacket/location/card/
                                          -- miniprogram/voip/system/placeholder
  text        TEXT NOT NULL DEFAULT '',   -- 正文/标题/系统文本
  extra_json  TEXT NOT NULL DEFAULT '{}', -- kind 专属：link{url,des,source}
                                          -- quote{ref_svrid,ref_name,ref_content,ref_msg_id}
                                          -- image{md5,aeskey,w,h,thumb_md5}
                                          -- emoji{md5} file{name,size} ...
  img_idx     INTEGER NOT NULL DEFAULT 0, -- 图片专属：会话内图片序号（0=非图片）
  thumb_path  TEXT NOT NULL DEFAULT '',   -- 缩略图落盘路径（相对 workspace）
  full_path   TEXT NOT NULL DEFAULT '',   -- 原图落盘路径（下载后回写）
  fetch_status TEXT NOT NULL DEFAULT '',  -- ''/thumb_ok/full_ok/thumb_missing/thumb_error
                                          -- /full_raw_wxgf（wxgf 解码失败保留 raw，见流程 C）
                                          -- （单调合并：full_ok 不被 thumb_ok 覆盖；
                                          --   thumb_missing 可由成功升级，W9）
  UNIQUE (talker, wx_msg_id),
  UNIQUE (talker, seq)
);
-- idx_msg_talker_seq 已删除（与 UNIQUE(talker,seq) 自动索引完全重复，W9）
CREATE INDEX idx_msg_thumb_pending ON messages(talker, img_idx)
  WHERE kind='image' AND thumb_path='';
CREATE INDEX idx_msg_svrid ON messages(talker, msg_svr_id);
CREATE INDEX idx_msg_img ON messages(talker, img_idx) WHERE img_idx > 0;
```

关键设计：
- **发送者四元组行内冗余**：`sender_group_nick/sender_nickname/sender_remark`
  是**写入时快照**。改名不改历史行——历史记录保留当时的称呼，prompt 里
  读起来和人记忆一致。当前名查 users/chatroom_members。
- **img_idx 会话内递增**：图片在对话里的稳定索引，prompt 引用与附件映射的锚。
- **quote.ref_msg_id**：ETL 时用 ref_svrid 回查 messages（99.8% 命中），
  把引用链物化成行号——prompt 里可直接写「回复 #123」。

### 3. ETL 转换算法（`src/interaction/dbchain/agentdb.py`）

```
全量（首次/重建）：
  for talker in mirror.message 全部分组:
    resolve session（users/chatrooms 全量已先灌入）
    for row in 该 talker 消息（msgId 升序）:
      n = normalize_row(row)                      # 已交付
      if n.kind == skip: continue
      sender 四元组 ← users + chatroom_members 快照
      kind == image → img_idx = ++sessions.img_cursor;
                      thumb 从设备 image2/<m0>/<m1>/th_<md5> 拉取落盘
                      （root cp → pull，限速并发 2）
      kind == quote → ref_msg_id = 查 messages WHERE msg_svr_id=ref_svrid
      INSERT OR IGNORE（UNIQUE(talker, wx_msg_id) 幂等）
增量（稳态，复用 WAL 镜像游标）：同一转换函数，按 msgId > cursor 喂入。
改名检测：users.nickname/remark、chatrooms.name、members.group_nick
  每次 identity 重载后 diff，变了更新档案表（历史消息行不动）。
撤回：mirror 里 type=10000 且含"撤回" → 标记原消息 extra.withdrawn=1（可选）。
```

### 4. prompt 历史记录样式

决策层窗口（默认最近 50 条 + 引用展开），纯文本段：

```
[会话: 示例群H(群聊) 10000000001@chatroom]
#121 20:31 主人 <wxid_ownerplaceholder> : 猫猫总结一下那篇文章
#122 20:31 我 <wxid_selfplaceholder> : 概括好啦主人姐姐，这篇是《我的"睡眠障碍"》~
#123 20:33 25ai好友乙 <wxid_friend0001> : [图#7]
#124 20:33 主人 <wxid_ownerplaceholder> : 这猫表情绝了 [表情#md5:aede47]
#125 20:35 我 <wxid_selfplaceholder> : ↩回复#121 : 已总结，要点是……
#126 20:38 系统 : 主人 撤回了一条消息
（实现细节：`↩回复#N` 在正文区，非标签区——W3 沙箱实测样式，下游正则按此对齐）
```

发送者标签规则（agent 一眼可读）：
`显示名 <wxid>`——显示名取首个非空（群昵称>备注>昵称），**wxid 永远显示**
（agent 识别"人"的稳定锚：昵称可改、可撞名，wxid 不会）；
**我**固定标「我」+ wxid；四元组全空的陌生人显示名就是 wxid 并括注
`(陌生人)`——agent 明确知道"此人无资料"。会话头行带 talker。

多模态附件段（含图窗口自动带上）：
```
[附件]
图#7 = workspace/agentdb/thumbs/10000000001/7_th_5b29….jpg (原图未下载)
图#3 = workspace/agentdb/full/10000000001/3_5b29….jpg (原图)
```
- 文本里的 `[图#7]` 与附件一一对应 → 多模态模型可精确说出"图#7 里是……"
- 缩略图不够用时（模型反馈看不清/决策策略判定需要），触发流程 C 点大图，
  下一轮 prompt 该图索引不变、附件路径换成原图（**索引稳定**是核心：
  模型记忆里的"图#7"永远指向同一张图）
- 每个附件带元数据行（尺寸/发送者/时间），索引=img_idx 而非文件名，防错位
- **表情包的视觉化**（后续增强，不阻塞）：incoming type=47 的 md5 对应设备
  `emoji/` 目录文件，855 个中 93 个明文可看（其余 wxgf/高熵未解，
  见媒体解码记录；wxgf 自 2026-09-09 起可用 `src/shared/wxgf.py` 解码，
  此处 93 个的计数未重测）；明文的可按图片同款方式入附件段。注意 assets/emojis/
  的 emoji_index 是"发送用"自有素材库（按 seq/标签检索），与 incoming
  md5 是两套体系，不要混用。

## 块二：屏幕交互算法流程

### 流程 A：找到目标对话并进入（复用，零改造）

- 复用 `Navigator.enter_session(name)`（列表查找+搜索兜底，已久经考验）。
- 名字来自 AgentDB `sessions.name`（改名跟随机制保证是**当前屏上名**）。
- 原逻辑里**游走发现新消息（scanner/红点/通知监听）全部废弃**——
  感知 100% 来自 DB。enter_session 只在有动作要执行时被调用。
- 会话入口漂移处理：搜索兜底已内建；`ensure_home` 复位后重进。

### 流程 B：精准引用（目标解析 → 定量定位 → 屏上确认）

**B1. 目标解析（DB 侧，三种定位键按优先级）**
1. **svrid 回链**（最准）：决策要回复的消息若本身是引用，或 LLM 指的
   是最近某条 → AgentDB 行的 `msg_svr_id` / quote.ref_msg_id 直接给目标行。
2. **内容+发送者+时间窗**：LLM 给的 match 文本在 AgentDB 内
   `normalize` 后包含匹配，限定 talker，取**时间最新**一条；
   多命中时用 sender_wxid + LLM 给的上下文收窄。
3. **img_idx 直查**（图片）：`[图#N]` → `WHERE talker=? AND img_idx=N`。
产出 `Target{wx_msg_id, kind, exact_text, sender, ts, thumb_md5, msgs_from_bottom}`。

**B2. 定位滚动：OCR 逐屏弱匹配迭代（不用 CV，不预设屏数）**

不做"按 DB 距离定量滚 N 屏再找"——媒体占比波动让"每屏条数"不可信，
定量滚动本质是另一种盲滚。改为**滚一屏、OCR 一屏、判一屏**的迭代：

```
进会话（停底部）→ loop:
    img = 截图; items = OCR(img)            # 只 OCR，不跑 CV 分类器，快
    bubbles = 按 y 聚类拼接多行文本           # 轻量聚类，不用 chat_slicer
    for b in bubbles（屏内自下而上）:
        if weak_match(b.text, target.exact_text): → 命中，记录气泡 rect
    命中 → 长按该气泡 → quote_reply 后续步骤
    未命中 → scroll_up 一屏（随机节奏）→ 继续 loop
    滚满 10 屏或到顶 → 降级旧路径
```

**weak_match 是弱匹配**（OCR 与实际必有偏差，按偏差设计）：
1. 双侧 `message_log.normalize()`（全角→半角、OCR 易混字符 fold、去空白）
2. 长文本（norm ≥ 12 字）：`difflib.SequenceMatcher.ratio() ≥ 0.75`
   **或** needle 的任一半段（前/后半）整体包含于 OCR 文本 → 命中
3. 短文本（< 12 字）：ratio ≥ 0.85，且**必须叠加发送者弱匹配**
   （同屏昵称行弱匹配 sender，防"？""好的"这类误锚）
4. OCR 文本与气泡的对应用 y 聚类，允许 ±1 行粘连误差
5. 目标含换行的长文：只取前 40 字做 needle（OCR 折行拼接后前部最稳）

**B3. 非文本目标的屏上确认（这两种保留 CV）**
| kind | 指纹 | 匹配法 |
|---|---|---|
| emoji | md5 → 本地表情包图 | 模板匹配（emoji_index 已有图） |
| image | thumb_md5 → 设备缩略图 | **缩略图模板匹配**（见流程 C） |
| 卡类 | 标题文本 | 同 B2 弱匹配 |

**B4. 注意点（全是实测踩过的坑）**
1. **同内容连发**：归一化相同的多条连发（"？""？"），取最新一条命中——
   elements 按屏内序覆盖取值，与 DB 取最新语义一致。
2. **OCR 错字**：用 DB exact_text 做 needle 反转包含（`needle in ocr` 与
   `ocr in needle` 双向），短文本（<4 字）必须叠加 sender 匹配防误锚。
3. **引用嵌套**：引用卡的 OCR 文本含"被引用原文+回复"两行，匹配时两片段
   任一命中即可，长按点取**卡片整体中心**（quote_reply 已有）。
4. **目标被撤回**：DB 有 10000 撤回痕 → 直接降级普通发送，不盲找。
5. **屏幕未渲染完**：进会话/滚动后等 0.6–1.2s 再 OCR（沿用现节奏），
   首屏 OCR 为空时多等一轮——别急着判 miss。
6. **新消息插队**：迭代滚动天然免疫（每屏都重新 OCR 判定），
   无需距离补偿——这是放弃定量滚动的原因之一。
7. **长文本折行**：气泡 OCR 多行拼接后再 normalize（现有管道已做）。
8. **图片当引用目标**：缩略图模板多尺度（聊天气泡里的图比原 th_ 文件
   有缩放）→ 模板匹配用边缘/色调直方图，不用像素级。
9. **降级链完整**：任何一步失败 → 旧 OCR 路径 → 再失败 → 普通发送
   （"必达"优先于"带引用"，铁律）。
10. **深色模式常量**：所有模板/坐标锚定仍是本机深色模式实测值，
    换设备需重标（旧链同款约束）。

### 流程 C：点开大图（缩略图匹配确认 → 点开 → 等原图落盘 → wxgf 解码 → 回写）

**C1. 触发**：附件段标了"原图未下载"且（模型申请 / 策略判定缩略图不可读）。
**C2. 定位确认是目标图**：
1. DB 取 `thumb_md5` → 设备确定性路径拉取缩略图文件（root cp→pull，10ms 级）。
2. 屏上候选：chat_slicer 切出的 image 段（分类器已能识别图片气泡）。
3. **缩略图模板匹配**：缩略图 vs 每个候选气泡区域（色调直方图 L2 预过滤
   + 模板匹配精排——roster_matcher 的同款双段法，已久经考验）。
4. 多图同屏（连发图）：按 y 序与 DB 序对齐（DB 里连发图的 img_idx 顺序
   与屏上 y 序一致）→ 取第 k 个候选。
5. 相似图歧义（连拍）：匹配分数低于阈值 → 放弃点开（宁缺毋滥，用缩略图），
   或结合上下文本气泡夹逼（目标图上下两条文本消息做锚点）。
**C3. 点开与取图（2026-09-09 用户定策，旧"保存到相册"流已移除）**：
> ⚠️ **关键事实**：image2 里点过原图的 `<thumb_md5>.jpg` **是 wxgf 容器不是 JPEG**
> （16/16 实测，文件头 `77 78 67 66`，熵 7.997，PIL/视觉模型 100% 读不了；
> 媒体解码记录已证否 aeskey×AES 与单字节 XOR）。**2026-09-09 起改由
> `src/shared/wxgf.py` 解码**（容器 = 32 字节头 + 裸 HEVC，ffmpeg 解出全分辨率
> JPEG，实测 1080x2440）。因此：

1. **默认视觉输入用缩略图**（明文 JPEG，p50 长边 210px，可解码率 99.25%），
   零成本、已在本地。
2. **需要高清时只"点开"**（tap 气泡打开全屏查看器）：微信自动把原图下载到
   设备数据目录 `image2/<m[0:2]>/<m[2:4]>/<md5>.jpg`。**不再走"长按 → 保存图片
   到系统相册 → 从相册拉回"**（旧 `media_handler._save_photo_or_video` 相册流
   及其"再次保存"确认框、差集取文件、删手机源文件等步骤 2026-09-09 起废弃）。
3. **等待设备原图**：点开后轮询该确定性目录，等原图文件出现且大小稳定
   （带 `⌖` 后缀为下载中/异常态，跳过）。
4. **拉回**：root cp → pull 到 `workspace/media/image/<msgId>_<ts>/`，
   **raw 原文件保留**（不删设备源文件）。
5. **wxgf 解码**：`src/shared/wxgf.py` 的 `decode_wxgf_file()` 解出可读全分辨率
   JPEG（默认同目录 `<src>.decoded.jpg`，不覆盖源文件；幂等，已存在直接复用）。
6. **回写 AgentDB**：
   - 解码成功 → `full_path` = 解码后的可读路径、`fetch_status=full_ok`、
     `extra.raw_full_path` = wxgf 原文件路径；
   - 解码失败/无 ffmpeg → `fetch_status=full_raw_wxgf`（**保留 raw，不丢数据**），
     `full_path` 仍指向 raw wxgf 路径，prompt 侧继续用缩略图；
   - 下一轮 prompt 附件段按 `full_path` 换高清图，**img_idx 不变**。
7. 退出看图页（back），屏幕归位。

**`fetch_status` 取值（`messages` 表）**：

| 值 | 语义 |
|---|---|
| `full_ok` | 已取回**可读**大图（明文 JPEG，或 wxgf 解码成功后的 JPEG）；`full_path` 可直接喂视觉模型 |
| `full_raw_wxgf` | **解码失败、保留 raw**：已拉回设备原图（wxgf 容器），但 ffmpeg 缺失/解码失败/超时；`full_path` 指向 raw wxgf（**不可读**），raw 路径同时记在 `extra.raw_full_path`；prompt 侧退回缩略图 |

**C4. 开关（runtime 键，2026-09-09 新增）**：`dbchain_open_images`(bool，默认
`True`) 总开关；`dbchain_open_image_max`(int，默认 `2`) 单轮最多开图数；
`dbchain_open_image_interval_s`(int，默认 `600`) 同一张图最小重试间隔（秒）。

### 复用清单（全部原样保留）
- **发送**：文本（Sender 拟人分段）、**表情包**（plus_panel/emoji_index）、
  **图片/文件**（image_sender.send_image/send_file）——动作层零改动。
- **引用回复**：quote_reply 八步流程（长按→菜单→输入→发送）。
- **发朋友圈**：moments_poster（`__moments__` 队列条目链路不动）。
- **进会话/返回/滚动**：Navigator/WeChatTools。
- **感知辅助**（仅定位用）：chat_slicer、media_classifier、roster_matcher、
  ocr_engine、quote_reply 的元素管道。

## 层职责与 Proxy 改造点（2026-09-08 用户定）

### 职责划分
- **交互层（保留整个旧层）**：直接担任**解析微信库 + 写 AgentDB** 的任务
  （mirror/normalize/ETL 都住在 src/interaction/dbchain/，就是交互层的一部分）；
  同时仍是唯一执行器（发送/引用/点图/进会话）。
- **决策层（Proxy）**：不碰微信库、不碰 AgentDB 的写入；只通过接口
  从交互层拿上下文、回动作。

### Proxy 需要改的（5 处）—— 2026-09-09 已全部落地
| # | 现状 | 改为 | 落地 |
|---|---|---|---|
| 1 | 上下文源 `SessionReader.get_context/get_new_since`（读 chatlog.db） | 交互层提供 **AgentDBReader**（同签名适配）：`get_context(talker, n)` / `get_new_since(talker, last_seq)`，数据来自 AgentDB | ✅ + **显示名解析**（见下） |
| 2 | prompt 历史段（OCR 文本行） | 按本文 §块一.4 样式：`显示名 <wxid>` 标签 + `[图#N]` + ↩回复#序号 + 附件段 | ✅ `builder.render_history` → `prompt_fmt`（同窗口附件段） |
| 3 | 会话标识：session 显示名 | **AgentDB 内部主键=talker；对决策层的 session 仍用显示名**（R5 实测：journey/navigator/persona/group_config/memory/replied_mentions 全按显示名工作，传 talker 会让进会话/发送/人格全落空）。交互层负责 talker↔显示名映射（改名跟随），LogUpdated 传显示名。 | ✅ reader 侧 `_resolve_talker`（talker → 显示名 → 撞名取最近活跃）+ `resolve_talker/resolve_wxid`；prompt U1 显示 `talker=` 供模型消歧 |
| 4 | 媒体富化 media_enrich（crop_path 转图） | 按 img_idx 从 AgentDB 取 thumb_path/full_path 附件 | ✅ `_image_abs` 支持 full_path/thumb_path（相对 workspace 根），附图编号统一 img_idx |
| 5 | `update_content` 回写（改 chatlog messages） | 回写 AgentDB `messages.extra_json`（如链接爬取正文、图片描述） | ✅ 双签名 + `find_message_seq` 精确定位后走新签名 |

**显示名 → talker（2026-09-09 P0）**：决策层拿到的 `session` 是 `LogUpdated.session`
= 显示名，而 AgentDB 主键是 talker。改造前 `get_context("示例群I")` 实测返回 **0 行**
（决策层全盲）。现全部读接口先 `_resolve_talker`：精确 talker → 精确 name →
同名多会话时取最近活跃（并记日志）。同名不同 talker 的会话仍会在决策层合并
（`replied_mentions`/水位按显示名），这是既有契约的已知边界。


### Proxy 不动的
- 上行契约 `LogUpdated`（session 仍传**显示名**，语义不变；talker 只作 AgentDB 内部主键）
- 下行 `submit_bundle(session, blocks)` + XML 动作块全套（reply/quote/image/file/sticker/moments）
- 决策循环、policy 规则、工具层（memory/websearch/emoji/moments）、
  task_done/aside 回调、TaskLedger、特殊 prompt

### 启动器规则（main.py 装配，唯一切换点）
- `interaction_mode=dbchain` 时：
  交互层装配 = WxMirror + ETL(AgentDB) + DbChainLoop + AgentDBReader；
  proxy 装配时 `SessionReader` 替换为 AgentDBReader（接口对齐，proxy 内部零改）；
  BundleSender/JourneyManager/moments_poster/image_sender 照常装配复用。
- `ocrcv` 路径逐字节不变。改模式 = 改配置 + 重启 agent。

## 附：实测边角记录

- **老缩略图会被微信清理**：全量 ETL 实测 163 张 8 月老图的 th_ 文件已不在
  设备（9 月后的全在）。这些行 prompt 标「缩略图已失效」；设备在用户
  手动滚到该位置时微信会重新拉取缩略图 → harvest 可懒补（下次 harvest
  周期自然带上），点大图流程不受本地 th_ 缺失影响（屏上微信自己渲染）。
- **全量 ETL 实测性能**：77,267 条消息转换 2.2s；42 会话；
  缩略图落盘 2,277 + 原图登记 16（本地 tar 缓存源）。

## 附：memory 数据治理（2026-09-09 实测）

- **撞名别名只归属 display 同名者**：375 个用户文件里 4 个别名撞名
  （`主人`/`宸`/`26-cs-李沛霖`/`。`）。数据侧归一化——撞名别名只保留在
  `display` 与之同名的那个文件，其余文件的该别名移入 `ambiguous_aliases`
  （保留信息、退出召回）。修前 `MemoryStore.resolve_user("主人")` 会命中
  群友丁（`wxid_friend0004`），修后正确指向真主人
  `wxid_ownerplaceholder`（`群友E` 同理）。
- **决策层最终应改为按 wxid 召回**（历史行已有 `sender_wxid`），别名只作
  兜底；这条属 proxy 改造范围。

## 切换流程（旧库归档）

```
1. 停 agent（网关 stop）
2. 归档：chatlog.db → tar.gz（含 sessions/messages/backfill_runs/frames）
   → nas-backup/chatlog_archive_20260908.tar.gz + SHA256 + 清单
   （后续用其他模型高并发离线标注总结，不动生产）
3. 原位建同名空库：message_log.connect() 自动建同 schema 空库
   → proxy 组 prompt 从零开始，无历史包袱
4. AgentDB 全量 ETL 首跑（77k 消息转换 + 缩略图落盘，一次性 ~10min）
5. interaction_mode=dbchain → 启动 agent → 猫猫群白名单 e2e 验证
   （收消息→决策→回复→引用→点大图）
6. 验证通过后再考虑放开白名单
```

## 风险与边界
- mirror 重同步（checkpoint，约 35s 一次）期间增量延迟瞬升到 ~8s，可接受；
  后续可 C 化逐页解密压到 1–2s。
- AgentDB 与微信库是单向转换（只读微信侧），任何 AgentDB 损坏可全量重建——
  **AgentDB 是可再生产物**，备份优先级低；真正的资产是解密管线与密钥。
- 消息删除（对方撤回后本地长按删除）不同步到 AgentDB——以撤回系统消息为准。
