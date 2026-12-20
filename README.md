# WeChat-Agent（陈曦 · 微信人格 Agent）

一个运行在微信桌面/平板生态之上的**人格化 Agent 系统**：以「陈曦」为人格载体，具备屏幕感知、消息定位与引用回复、长短期记忆、规则决策与工具调用能力，并配套一个常驻的 Web 网关控制台。

> ⚠️ **免责声明**：本项目仅用于个人学习、Agent 架构研究与自动化技术探索。使用第三方客户端自动化能力可能违反平台用户协议，存在账号被限制或封禁的风险。请仅在你自己的测试账号与授权环境中使用，遵守当地法律法规与平台规则，勿用于骚扰、 spam 或侵犯他人隐私。

---

## 核心能力

- **双通道消息感知（Interaction Layer）**
  - **DBChain 数据库增量链**：只读解析本地数据库与 WAL 增量帧，秒级同步消息、联系人与群聊元数据，避免高频 UI 轮询。
  - **Android 屏幕 OCR 感知**：基于 RapidOCR 的聊天气泡切分（`chat_slicer`）、昵称/头像双因子匹配、重叠拼接与引用气泡定位（`locate`），支持无数据库权限时的纯视觉交互。
- **人格化决策与记忆（Decision Layer）**
  - **人格卡与 Prompt 组装**：基于 YAML 人格卡（`config/personas/`）与模块化 Prompt（`config/prompts/`），支持群聊热度分级、仅 @ 回复、防重复回复与严格会话隔离。
  - **长短期记忆**：全局/用户/会话三级记忆存储、自动记忆抽取与合并、按身份与别名精确锚定人物。
  - **后台任务与工具调用**：支持联网搜索、图片查看、表情包、朋友圈、委托后台 CLI Agent（如 Kimi Code / OpenCode）执行复杂长任务并回执。
- **常驻 Web 网关（Gateway）**
  - 独立的 Flask 控制平面：网页控制台一键启停 Agent、查看实时日志、热更新人格卡与回复策略、管理记忆与会话配置。
  - 支持 `systemd` 常驻托管（网关重启不中断 Agent 子进程）。

---

## 系统架构

```text
┌─────────────────────────────────────────────────────────────┐
│                    Gateway (Flask, :13014)                  │
│        控制台 / 日志 / 人格卡热更新 / 群聊策略 / 记忆管理      │
└──────────────────────────────┬──────────────────────────────┘
                               │ 进程托管 / 配置下发
┌──────────────────────────────▼──────────────────────────────┐
│                      Decision Layer                          │
│  Policy & Rules ── Prompt Builder ── LLM Provider (缓存友好)  │
│  Memory Store / Extractor ── Tool Executor / Task Proxy      │
└──────────────────────────────┬──────────────────────────────┘
                               │ 标准消息契约 (Contracts)
┌──────────────────────────────▼──────────────────────────────┐
│                     Interaction Layer                        │
│  ┌────────────────────┐      ┌───────────────────────────┐  │
│  │ DBChain (只读镜像)  │      │ Android Port (ADB / OCR)   │  │
│  │ WAL 增量解析 / 游标 │      │ RapidOCR / 气泡切分 / 定位 │  │
│  └────────────────────┘      └───────────────────────────┘  │
│  MsgLog 统一消息日志 ── Sender 引用回复 / 防重发队列          │
└─────────────────────────────────────────────────────────────┘
```

详细设计见 [`docs/`](docs/)：
- [`ARCHITECTURE.md`](docs/ARCHITECTURE.md)：总体架构
- [`DESIGN_DB_CHAIN.md`](docs/DESIGN_DB_CHAIN.md)：数据库增量同步链设计
- [`DESIGN_AVATAR_ANCHORED_PERCEPTION.md`](docs/DESIGN_AVATAR_ANCHORED_PERCEPTION.md)：头像锚定与 OCR 感知
- [`DECISION_LAYER.md`](docs/DECISION_LAYER.md) / [`TOOL_LAYER.md`](docs/TOOL_LAYER.md)：决策与工具体系
- [`GATEWAY.md`](docs/GATEWAY.md)：Web 网关与部署

---

## 目录结构

```text
Wechat-Agent/
├── config/
│   ├── personas/          # 人格卡（default.yaml 为「陈曦」默认人格）
│   ├── prompts/           # 模块化 system / user prompt 模板
│   └── runtime.json       # 运行配置（密钥与账号目录请填入本地值）
├── src/
│   ├── gateway/           # Web 控制平面（Flask）
│   ├── decision/          # 策略、记忆、Prompt、LLM Provider、工具执行
│   ├── interaction/       # DBChain、Android OCR 感知与动作、消息日志、发送器
│   ├── shared/            # 公共契约与工具
│   └── tools/             # 辅助脚本
├── scripts/               # 记忆构建、协议兼容检查、端到端验证脚本
├── tests/                 # 单元测试与集成测试（pytest）
├── run.sh                 # 启动 Web 网关
└── install.sh             # 安装为 systemd 常驻服务
```

---

## 快速开始

### 1. 环境准备

建议使用 Python 3.11+，在项目根目录创建虚拟环境（如磁盘不支持软链接可加 `--copies`）：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install jieba opencv-python numpy requests pyyaml flask rapidocr pytest
```

> 数据库增量链（DBChain）依赖 `adb` 与已 root 的测试设备；纯网关与单元测试无需连接设备。

### 2. 配置

复制并编辑 `config/runtime.json`（或创建本地覆盖配置，**请勿将真实密钥提交到公开仓库**）：

- `dbchain_wx_key`：你的本地数据库密钥（占位符 `YOUR_WECHAT_DB_KEY`）
- `dbchain_account_dir`：账号目录名（占位符 `YOUR_ACCOUNT_MD5_DIR`）
- `decision_provider` / `decision_model`：决策模型配置（API Key 通过环境变量或本地 `.env` 注入，`.env` 已在 `.gitignore` 中忽略）

### 3. 启动网关

```bash
./run.sh          # 前台运行
./run.sh -d       # 后台运行（日志见 logs/gateway.log）
```

浏览器访问 **http://127.0.0.1:13014/**，在「控制台」页启动/停止 Agent，在「人格 / 群聊 / 记忆」页调整配置。

### 4. 运行测试

```bash
PYTHONPATH=src .venv/bin/python -m pytest tests/
```

---

## 隐私与安全说明

- 公开仓库中的密钥、设备序列号、账号目录、wxid 与群 ID **均已替换为占位符或示例值**。
- 运行时产生的截图、裁剪图、聊天记录与数据库镜像默认写入 `workspace/`、`data/`、`logs/`（均已被 `.gitignore` 忽略），不会进入版本库。
- 如果你在二次开发中接入了真实账号，请在分享代码前检查本地配置与日志，避免泄露个人与他人隐私。
