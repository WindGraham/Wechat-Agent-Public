# -*- coding: utf-8 -*-
"""dbchain — 数据库驱动交互层（感知基础，P0）。

与现有纯 OCR+CV 链路并存的新链路（docs/DESIGN_DB_CHAIN.md）：
以微信 EnMicroMsg.db 的只读镜像为感知来源，替代全量滑动采集。

本包（P0 阶段）只含两块已实盘验证资产的正式移植：
- mirror.py    WAL 增量镜像服务（移植 realtime/live_watch_v2.py，
               实盘 60s 检测 2 条新消息、salt 变化自动重同步）
- identity.py  三层姓名解析（移植 parse_names.py，
               rcontact 备注/昵称/微信号 + chatroom.roomdata 群昵称）

三条铁律（绝不违反）：
1. 绝不写微信目录（设备侧命令全部 root cp 到 /data/local/tmp 再 pull）；
2. 绝不以读写模式打开源库；
3. 绝不注入微信进程。
"""
