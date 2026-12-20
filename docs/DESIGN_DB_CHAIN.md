# 数据库驱动交互层链路（DB Chain）设计

> 状态：草案 v0（2026-09-08）。本文设计一条**与现有纯 OCR+CV 链路并存**的新链路。
> 旧链路（`src/interaction/` 现有采集/journey/media_pass 全流程）**一行不改、全部保留**，
> 通过配置开关选择链路。
>
> 前置事实（全部已实测，证据见 `/media/data_old/Android-Wechat-DataBase/README_解密记录.md`）：
> - EnMicroMsg.db 已解密：密钥 `YOUR_WECHAT_DB_KEY`，compat=1（SHA1/4000/HMAC-OFF/页1024）；
> - 一键快照管线 `crack.sh` 8 秒可复现；
> - WAL 增量镜像实时监控已实盘验证：检测延迟 1–2 秒，每轮仅传 ~512 KB；
> - 三层姓名解析（群昵称/备注/昵称）+ 群成员 roomdata 解析器已实测；
> - 检测风险：只读拉取在本地可观测范围内微信无法感知（25 通道实证排除）。

## 一、目标与非目标

### 目标
1. **感知以数据库为准**：消息、用户、群、时间线全部来自 EnMicroMsg.db 镜像，
   不再依赖滑动遍历屏幕构建历史记录。
2. **分辨所有用户**：wxid → （群昵称 / 备注 / 昵称 / 微信号）全量对齐，
   含群陌生人（`@stranger`），与现有 roster 体系打通。
3. **屏幕交互降级为"定向动作"**：只在需要时滑动定位——
   a) 找到要**引用**的目标消息并长按引用；
   b) 找到要**下载大图**的图片并点开保存。
4. **图片大图按需获取**：缩略图库里已有（`image2/th_*` 明文 JPEG）；
   清晰原图通过点开→保存→传电脑（复用旧图片保存流）。
5. **其余多媒体只识别不获取**：识别仅用于在屏上定位/点击（如需要）。

### 非目标
- 不回写微信数据库、不注入微信进程、不在微信目录写任何文件（三条铁律）。
- 不替代决策层；新链路对决策层暴露的消息契约保持不变或为其超集。
- 视频/文件/聊天记录卡本体不再获取。

## 二、总体架构

```
┌─ 设备（只读） ─────────────────────────────────────┐
│ /data/data/com.tencent.mm/MicroMsg/<acct>/          │
│   EnMicroMsg.db(+wal)  ←── root cp 到 /data/local/tmp│
└──────────────┬─────────────────────────────────────┘
               │ adb pull（初始: 整库~160MB；稳态: WAL ~512KB/轮）
┌──────────────▼─────────────────────────────────────┐
│ dbchain.mirror    WAL 增量镜像服务（移植 live_watch_v2）│
│   - 逐页 AES-256-CBC 解密（SHA1/4000/页1024）          │
│   - WAL 校验和链验证 + salt 过滤 + 最后提交帧            │
│   - salt 变化（checkpoint）→ 全量重同步                 │
│   产物: workspace/wxdb/mirror.db（明文 SQLite）         │
├──────────────▼─────────────────────────────────────┤
│ dbchain.identity  用户/群解析（移植 parse_names）        │
│   rcontact + chatroom.roomdata → wxid 全量档案          │
├──────────────▼─────────────────────────────────────┤
│ dbchain.ingest    增量摄取 msgId 游标                   │
│   message 表 → 类型归一 → 发送者拆分 → 写入消息存储        │
│   （存储落地策略见 §五，倾向复用 chatlog.db 契约）         │
├──────────────▼─────────────────────────────────────┤
│ 决策层（现有 proxy，不改动输入契约）                       │
├──────────────▼─────────────────────────────────────┤
│ dbchain.locate    定向定位（复用 journey/scroll/OCR）     │
│   输入: 目标消息（内容指纹/发送者/时间）或目标图片 msgId    │
│   动作: 定向滑动 → OCR 对照 DB 内容 → 命中后长按/点开      │
├──────────────▼─────────────────────────────────────┤
│ dbchain.fetch     图片大图获取（复用旧图片保存流）         │
│   点开缩略图 → 查看原图 → 保存 → pull → 关联 msgId       │
└────────────────────────────────────────────────────┘
```

## 三、数据基础（已实测事实）

### 3.1 message 表关键字段
`msgId`(主键，本机序号) / `msgSvrId`(服务端ID) / `type`(低位16位为类型，高位是标志) /
`isSend`(1=我发出) / `createTime`(服务端毫秒，⚠️ 与 msgId 存在 323 处逆序) /
`talker`(会话ID：wxid 或 `<num>@chatroom`) / `content` / `imgPath` / `transContent` /
`lvbuffer` / `msgSeq`。

### 3.2 类型归一（type & 0xFFFF；本库实测分布）
| 类型 | 数量(77k库) | content 格式 | 处置 |
|---|---|---|---|
| 1 文本 | 54,627 | 群聊=`发送者wxid:\n正文`，私聊=正文 | 直接用 |
| 3 图片 | 2,438 | XML：aeskey/CDN id/原图md5/尺寸 | 缩略图 `image2/th_*` 本地已有；原图按需点开 |
| 34 语音 | 47 | XML：时长/aeskey | `voice2/*.amr` 明文 SILK 已有，可离线转 WAV |
| 43 视频 | 51 | 基本为空 | 只识别（定位用）；缩略图 `video/*.jpg` |
| 47 表情 | 5,855 | `md5:...*#*` + `<emoji md5 len>` | 映射现有 emoji_index；855 个明文已解码 |
| 49 appmsg | ~13,300 | 子类型：5=链接(含完整URL/标题/摘要)、6=文件、19=聊天记录、57=引用(含 displayname+content)、436207665=红包 | 链接/引用直接富化；文件/红包只识别 |
| 10000/10002 系统 | ~680 | 系统提示文本 | 可选入库 |

### 3.3 用户解析（identity）
- `rcontact`：username / conRemark(备注) / nickname(昵称) / alias(微信号) / type
  （1=自己, 3=陌生人, 4=好友, 0=公众号, 33=系统）。
- `chatroom.roomdata`（protobuf 自定义解析）：成员条目 `{1:wxid, 2:群昵称, 3:标志, 4:邀请人}`。
- 名字优先级（沿用旧 roster 语义）：**群昵称 > 备注 > 昵称 > 微信号 > wxid**。
- 本机账号：`wxid_selfplaceholder`（陈曦，库主）；`wxid_ownerplaceholder`（主人，
  同一人另一账号，在库中为陌生人身份）——两个 wxid 都要在 identity 里标注"自己人"。
- ⚠️ `chatroom.displayname` 是截断预览，不可用于解析。

### 3.4 已解码媒体资产
图片缩略图 2527 个明文 JPEG（69% 长边 200–400px，可读性取决于文字占比）；
语音 45 个 SILK→WAV；表情明文 93+40；`wxgf` 容器与加密 emoji 未解（不阻塞链路）。

## 四、感知循环（替代全量滑动采集）

```
每 1–2 秒：
  1. pull WAL（双读一致性，防撕裂）→ 校验和链验证 → 应用有效帧到 mirror.db
  2. 增量查询：SELECT ... FROM message WHERE msgId > :cursor ORDER BY msgId
  3. 逐条归一化：
     - 拆分群聊发送者前缀（"wxid:\n"）
     - type&0xFFFF 归一 + appmsg 子类型解析（xml_blocks 可复用）
     - 发送者 wxid → identity 解析出显示名（群上下文用群昵称）
     - 去重键 = (talker, msgSvrId)；本机回环去重用 (talker, msgId)
  4. 写入消息存储 → 触发决策（沿用现有 unified_queue 语义）
```

- **回环去重**：自己发出的消息（isSend=1）也会出现在 DB——与旧链路"自己消息重复
  入库"事故同源，入库时以 msgSvrId 对齐既有记录或标记为己发。
- **时序**：排序键用 msgId（本机到达序），展示时间用 createTime；不混用。
- **checkpoint**：~~WAL salt 变化即全量重同步~~ **【2026-09-09 R2 深审更正】**
  真机实测 WAL reset 约 **61 秒一次**（ckpt/salt1 同步 +1，110 分钟 97 次），
  若按 salt 变化就全量重同步 = 每分钟拉 160MB，与"每轮 512KB"前提严重冲突。
  正确做法：**WAL reset ≠ 数据缺口**——以"上次成功应用的帧数/设备库 change
  counter"判断是否真有缺口，无缺口只做增量；重同步加最小间隔（≥10 分钟）。
  另修 P0：`_pull_full` 必须清理本地残留 `-wal/-shm` 并确认设备 WAL 存在，
  否则过期 WAL 会被应用到新镜像造成永久损坏（R2 已端到端复现）。

## 五、消息存储落地策略（待定，二选一）

- **方案 A（倾向）**：写入现有 `workspace/chatlogs/chatlog.db`，复用决策层全部
  读取路径与 session 概念。需做 wxid↔session 名映射表与类型码映射。
- **方案 B**：新建 `workspace/wxdb/messages.db`，决策层前加适配器。
  隔离干净，但要改决策层读取。

最终按代码盘点结论拍板（见 §八）。

### 五-补：方案 A 落地细节（chatlog 写规约已核实，message_log.py）

- **直接复用** `normalize()` / `align_key(sender,content)` /
  `_msg_uid(session_id,seq,akey)` 三件套 → dbchain 与 OCR 链路的
  align_key **天然互通**（同 sender+同内容必同键），跨链对拍零成本。
- seq 续 `sessions.latest_seq+1`；`source="dbchain"`（新枚举值，TEXT 列无碍）；
  自发消息 `sender="我"` + `is_mine=1`（沿用 `_entry_sender` 规约）。
- kind → content_type 映射（实测词表 text/time_divider/multimedia/quote/
  image/sticker/link/chat_record）：
  text→text、quote→quote、emoji→sticker、image→image、link→link、
  chathistory→chat_record、system→`system`(新增)、其余多媒体类→multimedia。
- **侧表 `dbchain_msgs`**（不动 messages 表结构）：
  `chatlog_id ↔ wx_msg_id, msg_svr_id, talker, sender_wxid, kind,
  extra(JSON含ref_svrid/thumb_md5/url/md5), fetched(大图已下载标志)`。
  引用定位与大图下载全部以 wx_msg_id 为主键操作。

## 六、定向定位与动作（locate/fetch）

### 6.1 引用定位
输入：目标消息（talker + 内容指纹 + 发送者 + 大致时间）。
1. 用 DB 内容生成**屏幕匹配指纹**（文本前缀/表情包 md5→已知图/图片缩略图模板）。
2. 复用 journey 的滚动原语做**定向翻页**（按目标时间与当前屏位置决定方向），
   每屏 OCR 后与指纹对照（文本模糊匹配 + 分类器类型锚点）。
3. 命中 → 长按气泡 → 点"引用" → 走现有 bundle_sender 发送。
4. 找不到（消息被删/加载不出）→ 降级普通发送（与旧链路一致的兜底）。

### 6.2 图片大图获取（2026-09-09 策略简化）
输入：目标图片 msgId。
1. 定位图片气泡（同 6.1，指纹=缩略图模板匹配——DB 有缩略图本地文件）。
2. **只点开**（tap 打开全屏查看器）→ 等微信把原图下载到设备数据目录
   `image2/<m[0:2]>/<m[2:4]>/<md5>.jpg`；**不再"长按保存→传电脑→删手机源
   文件"**（旧流程 2026-09-09 起废弃）。
3. root pull 回 `workspace/media/image/<msgId>_<ts>/`，manifest 记
   msgId/aeskey/md5；raw 原文件保留。
4. **wxgf 解码**：`src/shared/wxgf.py`（容器 32 字节头 + 裸 HEVC → ffmpeg 解出
   全分辨率 JPEG，实测 1080x2440）；成功写 `full_path`(解码路径) +
   `fetch_status=full_ok`；失败保留 raw → `fetch_status=full_raw_wxgf`
   （详见 AGENTDB_DESIGN.md 流程 C）。

### 6.3 其余多媒体
分类器只做**类型识别与坐标锚定**，供 locate 使用；不触发任何获取流程。

## 七、与旧链路并存

### 7.0 接线点实证（main.py 装配结构）

- 装配入口 `_assemble_interaction()`（main.py:211）全依赖注入：
  FrameBus/Reader/Navigator/Sender → SessionReader/BundleSender →
  Scanner+NotifyWatcher→NotificationQueue→(bridge)→UnifiedQueue →
  JourneyManager → InteractionLoop。
- **决策层上行契约**：`journey.set_on_log_updated(proxy.notify_log_updated)`
  （main.py:202），LogUpdated=(session, version, mention_hint)。
  → **dbchain 只要：ingest 写 chatlog.db（同 schema）+ 触发同一
  LogUpdated 上行，决策层零改动**。
- 下行动作：决策层 action 仍走 UnifiedQueue → JourneyManager 分发 →
  BundleSender 发送；dbchain 的 locate/fetch 作为 JourneyManager
  动作执行器里的新定位器接入（替换/兜底现有 find_target），不动队列协议。

### 7.1 开关

- `config/runtime.json` 增加 `"interaction_mode": "ocrcv" | "dbchain"`（默认 `ocrcv`，
  现状不变）。
- 两条链路共享：reader/sender 原语、分类器、emoji_index、journey 滚动原语、
  ops_journal、网关 supervisor。
- dbchain 模式下停用：history_collect / scroll_stitch 全量采集 / media_pass 兜底
  / roster_sweep（identity 从 DB 全量构建，更准确）。
- 回退：任何 dbchain 组件故障 → supervisor 可切回 ocrcv（配置+重启 agent 即回）。

## 八、实施阶段

| 阶段 | 内容 | 验收 |
|---|---|---|
| P0 | 资产移植：`mirror.py`（live_watch_v2 移植+服务化）、`identity.py`（parse_names 移植）、依赖入 venv（cryptography） | mirror 连续运行 10 min 无撕裂、增量正确；identity 覆盖全部 1526 联系人+10 群 |
| P1 | `ingest.py`：增量摄取+归一化+去重，落地消息存储；wxid↔session 映射 | 猫猫群白名单下 DB 消息与旧链路采集结果对拍一致 |
| P2 | 接入决策层契约 + `interaction_mode` 开关 | dbchain 模式端到端：收消息→决策→回复 |
| P3 | `locate.py` 引用定位（复用 journey） | 引用回复成功率 ≥ 旧链路（现状：4屏降级） |
| P4 | `fetch.py` 图片大图按需下载 | 点开→保存→关联 msgId 真机 e2e |
| P5 | 文档+STATUS 更新；旧链路保留验证 | 双模式可切换，341 单测保持绿 |

## 九、风险与铁律

1. **三条铁律**：绝不写微信目录；绝不以读写模式打开源库；绝不注入微信进程。
2. 密钥与设备绑定，换设备/微信大版本升级需重跑 crack.sh 验证。
3. 镜像服务异常时**不允许**自动写回任何状态到微信；只降级为旧链路。
4. 微信约 35s 一次 checkpoint → 重同步开销要监控；必要时解密改 C。

## 十、实盘验证记录

- 2026-09-08 22:05：live_watch_v2 实盘 60s —— 38 轮，检测到 2 条新消息
  （示例群I 群），salt 变化自动全量重同步 1 次，quick_check ok。
- 同日：crack.sh 重跑 8s 命中密钥，导出明文库 77,242 条消息 / 1,526 联系人 / 10 群，
  群名全部对齐（示例群I / 示例群D / 示例群J / 示例群C/
  示例群H / 示例群B / 示例群G / 示例群F / 218 / 25秋马原8班课程群）。

## 十一、归一化覆盖率实测（P1 原型，77,242 条全量）

原型脚本对全库逐条归一，**97.6% 精确归类**，无真正"未知"：

| kind | 数量 | 说明 |
|---|---|---|
| text | 54,627 | 群聊前缀拆分实测 `wxid:\n正文` |
| quote | 8,936 | refermsg 含 displayname/content/svrid → 引用定位可直接用 svrid 对齐 DB |
| emoji | 5,855 | content 内 `<emoji md5="...">` 可提取，对接 emoji_index |
| image | 2,438 | XML 含原图 md5/aeskey/尺寸 + imgPath 缩略图虚拟路径 |
| link | 2,239 | 含完整 URL/标题/摘要 |
| appmsg_62 / 51 | 1,501 / 77 | 微信自身"当前版本不支持展示"的占位卡 → kind=placeholder |
| system | 683 | 含 sysmsgtemplate（138 条） |
| chathistory / file | 299 / 109 | 只识别不获取 |
| appmsg_4 | 171 | 带 appid 的分享（B站等）→ 按 link 处理 |
| location(t=48) / voip(t=50) / card(t=42) | 13 / ~8 / 6 | 小类，按格式直解 |
| redpacket / miniprogram | 13 / 6 | 只识别 |
| skip_sending(isSend=2) | 6 | 过滤不入库 |

结论：ingest 归一化无技术风险；quote 的 `svrid` 字段让"引用定位"可以先用
DB 精确找到目标消息再决定屏幕动作，比纯 OCR 盲找高一个量级。

## 十二、缩略图设备路径规则（locate/fetch 已验证 3/3）

`message.imgPath` = `THUMBNAIL_DIRPATH://th_<md5>` → 设备文件：

```
/data/data/com.tencent.mm/MicroMsg/<账号目录>/image2/<md5[0:2]>/<md5[2:4]>/th_<md5>
```

实测三条最近图片消息全部命中（root stat 有大小）。意义：
- **locate** 做图片气泡模板匹配时，可按 msgId→imgPath→设备缩略图**确定性拉取**，
  无需任何搜索；
- **fetch** 点开前的目标确认也用同一指纹；
- 拉取方式：root `cp` 到 `/data/local/tmp` 再 `adb pull`（遵守三条铁律）。

## 十三、wxid→session 映射实测（42 个 talker 全量对拍）

映射原型把 DB 全部 42 个 talker 按解析名对拍 chatlog.db sessions：
**20/42 精确命中**；22 个未命中分四类——

| 类别 | 实例 | ingest 策略 |
|---|---|---|
| 群/好友改名 | 「示例群B」≠ 旧名「…要风得风要雨得雨」；「Deke🐟」≠「Deke」/「Dekes」 | **wxid 映射表存名字历史**，改名时更新别名不新建 session |
| 公众号/系统号 | gh_*×8、a40067909(潇湘晨报 1678 条)、filehelper、notifymessage | 旧链路从未建 session；dbchain 可新建独立分类（is_group=0 + source 标记）或整体忽略（配置） |
| 旧链路从未进过的私聊 | 尘萤/user_demo5/许湘悦 等 | 按需新建 session |
| 正常命中 | 全部 8 个活跃群 + 高频私聊 | 直接用现有 session_id |

结论再次印证：**映射必须 wxid 为主键**（`wxid_map` 表：wxid → session_id + 名字历史
JSON + 类别），名字只做初次解析的辅助键。

## 十四、引用回链实证 + msgSeq 结论

- **quote refermsg.svrid 回 join：2994/3000（99.8%）命中同会话原消息**。
  6 条 miss 为超出本库保留期的旧消息。→ 6.1 的"内容指纹"升级为：
  **svrid 精确解析优先，内容指纹兜底**。
- **msgSeq 不可用**：近期消息全 NULL；有值的也是全局 780M 段大跳号，
  非会话内连续序号。定位不能靠它，仍靠"OCR 锚定任意 1-2 条 →
  用 DB 序算距离"的方案。

### 7.2 配置键方案（runtime_schema.py 单一事实来源，已核实）

新增字段（实施时一并改三处：`gateway/runtime_schema.py` 的 RUNTIME_FIELDS、
`shared/runtime.py` 的 DEFAULTS、`config/runtime.json`）：

| 键 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `interaction_mode` | str | `"ocrcv"` | `ocrcv`(现状) / `dbchain`(新链路) |
| `dbchain_wx_key` | str | `"YOUR_WECHAT_DB_KEY"` | SQLCipher 密钥（换设备需重跑 crack） |
| `dbchain_account_dir` | str | `"YOUR_ACCOUNT_MD5_DIR"` | 微信账号目录（crack.sh 可自动探测） |
| `dbchain_poll_interval` | [min,max] | `[1.0, 2.0]` | WAL 轮询间隔（秒，带抖动） |
| `dbchain_fetch_full_image` | bool | `true` | 图片是否按需点开下载大图 |
| `dbchain_open_images` | bool | `true` | **按需开图总开关**（2026-09-09 新增；false 时整段跳过） |
| `dbchain_open_image_max` | int | `2` | **单轮最多开图数**（有界，2026-09-09 新增） |
| `dbchain_open_image_interval_s` | int | `600` | **同一张图最小重试间隔**（秒，2026-09-09 新增） |
| `dbchain_ignore_official` | bool | `true` | 公众号/系统号**照常全量入库**（数据层不丢），仅不触发 LogUpdated/决策（§1 全量纳入原则） |

注意 runtime_schema.py 属 hot_reload 监控范围，改后网关自动重载
（hot_reload.py 已显式 reload 本模块）。

### 十一-补：生产版 normalize.py 草稿验证（/tmp/dbchain_draft/，P1 直接移植）

- 全量 77,242 条：**unknown 仅 6 条（0.008%）**，为 appmsg 子类型 1/63/25/124
  的稀有新卡片（保留 unknown+sub 记录，便于监控新类型）；
- 关键字段提取率：image.thumb_md5 **100%**、quote.ref_svrid **100%**、
  link.url **100%**、emoji.md5 **99.7%**（15 条无 md5 的emoji）；
- kind 全表 19 类定案：text/quote/emoji/image/link/placeholder/system/
  chathistory/file/video/voice/location/redpacket/card/miniprogram/voip/
  skip/unknown。

### 7.3 P2 装配方案（main.py 全文已读，定案）

- **分支点**：`_assemble_interaction()` 尾部按 `runtime.get("interaction_mode")` 分派；
  `ocrcv` 走现状（line 286 原样），`dbchain` 走新装配。
- **dbchain 装配**（新增 `dbchain/chain.py` 的 `DbChainLoop`）：
  - 保留：ports（Reader/Navigator/Sender）、SessionReader、BundleSender、
    JourneyManager（动作执行器：发送/引用）、UnifiedQueue、SIGTERM 兜底、
    task_done 回调、决策层 Proxy 装配（不变）；
  - 新增：WxMirror 线程（`run` 自恢复循环）→ DbchainIngest（poll→入库→
    `increment_sync_version`→`on_log_updated`，即 main.py:202 的同一回调）；
  - 替代：InteractionLoop 的发现职责（首页 sweep/红点/通知桥）由 mirror 轮询取代；
    InteractionLoop 的分发语义（_wait_and_dispatch/_dispatch）在 DbChainLoop
    内复用 JourneyManager 等价实现；
  - 停用：Scanner 首页扫描、NotifyWatcher（DB 1-2s 轮询已覆盖）、
    RosterSweep 线程（identity 从 DB 全量构建，main.py:506-521 在 dbchain
    模式跳过）、media_pass、history_collect/scroll_stitch。
- **热切换不支持**：interaction_mode 改动需重启 agent（网关 restart 即可），
  运行中不热切（装配图差异太大，热切风险不值得）。

## 十五、原图落盘规律（fetch 实测，image2 全量扫 2537 th_ + 233 非 th_）

- **已下载原图就躺在 image2**，无需"保存到相册"：点过原图的图片会以
  `<thumb_md5>.jpg` 存于同目录（16 张实证命中）；另有 `SE/RV/SERVERID:/<msgSvrId>`
  命名（2 张实证命中，8月私聊老图）；带 `⌖` 后缀的疑似下载中/异常态。
- 文件名不是 content XML 的 md5、也不是 md5(svrid)（已暴力证否）。
- **fetch 流程定案**：
  1. 按 msgId → imgPath → thumb_md5 → 确定性目录 `image2/<m[0:2]>/<m[2:4]>/`；
  2. **先查** `<thumb_md5>.jpg` 是否已存在（可能早被点开过）→ 存在直接 root pull；
  3. 不存在 → locate 点开图片 → 轮询该目录新文件（目录确定，监听极小）→
     出现即 pull，并用 content XML 的 `md5=` 属性校验文件完整性；
  4. 落盘 `workspace/media/image/<msgId>_<ts>/` + manifest + dbchain_msgs.fetched=1。
- 这样 fetch 对手机的侵入降到"点一下"，不再需要长按保存/删源文件。

### 十五-补：dbchain 侧"按需开图"（`DbChainLoop._open_pending_images`，2026-09-09）

- **入口**：`DbChainLoop._open_pending_images()` 在 poll 循环里挑待开图片消息
  （`kind='image'`、`thumb_path!=''`、`full_path=''` 且 `fetch_status` 非
  `full_ok`/`full_raw_wxgf`；同一张图距上次尝试需超过间隔）。
- **有界**：单轮最多 `dbchain_open_image_max`（默认 2）张，不无限开图。
- **可关**：`dbchain_open_images=false` 时整段跳过（默认 `true`）。
- **白名单**：`session_allowlist` 非空时只给白名单会话开图（与分发/决策同一
  `_is_allowed` 口径，talker↔显示名互翻）。
- **进会话再点**：`tap_fn`（`locate.make_tap_fn`）只在**当前屏**做缩略图模板
  匹配，故开图前先 `tools.enter_session(显示名)`，开完 `dev.back()` 回聊天页
  （仅 `FetchResult.source == "tapped"` 时返回，`local` 命中不点屏也不返回）。
- **不阻塞 poll**：开图/等原图/拉回/解码都在带超时的执行路径上，WAL 轮询
  （`dbchain_poll_interval` 1–2s）不被拖住；同一张图两次尝试间隔 ≥
  `dbchain_open_image_interval_s`（默认 600s，**逐图退避**），两轮之间另有
  20s 最小间隔（`OPEN_IMAGE_CYCLE_GAP_S`，避免连续切屏占满手机）。
- **取回后**：走 `src/shared/wxgf.py` 解码，回写 `full_path` /
  `fetch_status`（`full_ok` 或 `full_raw_wxgf`）/ `extra.raw_full_path`
  （语义见 AGENTDB_DESIGN.md 流程 C）。
