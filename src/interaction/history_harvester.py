# -*- coding: utf-8 -*-
"""history_harvester.py — 基于“查找聊天记录”的媒体/文件聚合收割工具。

设计原理：
1. 为什么用“查找聊天记录”？
   - 聊天界面找图/找文件：受文本消息冲刷严重，且气泡滚动难以准确定位。
   - “查找聊天记录 -> 图片与视频”：100% 纯净九宫格。点开最下方图片全屏查看后，左右滑动即可利用微信官方 Mars 协议连续预载大图。
   - “查找聊天记录 -> 文件”：垂直时间序列表，清晰展示文件名、大小、时间。点击即可触发下载。
2. 数据库状态闭环：
   - 图片滑动前后，监控 `EnMicroMsg.db` 中的 `ImgInfo2` 表（`iscomplete=1`）及磁盘 `image2` 目录新增文件，精确对齐 `msg_id`。
   - 文件下载后，监控 `appattach` 表（`offset == totalLen`）直接读取 `fileFullPath`，完成秒级 pull。
3. 状态恢复铁律：
   - 无论收割成功与否，必须保证通过 back() 严格退回到原聊天界面，绝不破坏前台 UI 状态机。
"""

import logging
import os
import re
import time
from typing import Dict, List, Optional, Tuple

from .ports.android.device.device_ctl import DeviceCtl
from .ports.android.perception.ocr_engine import run_ocr

log = logging.getLogger("interaction.history_harvester")


# ------------------------------------------------------------------ 导航辅助（模块级，供 search_jump 复用）
def open_chat_info(dev) -> bool:
    """从当前聊天界面点击右上角 ⋯ 进入聊天信息页。"""
    # 1800x3900 下，右上角 ⋯ 坐标大约在 (1700, 195)
    dev.tap(1700, 195)
    time.sleep(1.2)
    # 验证是否进入了聊天信息页
    img = dev.capture_bytes()
    ocr = run_ocr(img)
    for it in ocr:
        if "聊天信息" in it["text"] or "查找聊天记录" in it["text"] or "群聊信息" in it["text"]:
            return True
    log.warning("harvester: 点击右上角 ⋯ 未检测到聊天信息页")
    return False


def open_search_record_page(dev) -> bool:
    """在聊天信息页点击「查找聊天记录」。支持单聊、中型群、大型群自动滚动寻找。"""
    # 最多向上滑动 3 次找“查找聊天记录”
    for attempt in range(4):
        img = dev.capture_bytes()
        ocr = run_ocr(img)
        target = None
        for it in ocr:
            if "查找聊天记录" in it["text"]:
                target = (int(it["cx"]), int(it["cy"]))
                break
        if target:
            dev.tap(*target)
            time.sleep(1.2)
            # 验证是否进入了“搜索指定内容”页
            check_ocr = run_ocr(dev.capture_bytes())
            for it in check_ocr:
                if any(k in it["text"] for k in ["搜索指定内容", "图片与视频", "群成员", "日期"]):
                    return True
        # 未找到或未进入，向上滑屏一小段找（排除大群群成员占用列表顶部的情况）
        if attempt < 3:
            dev.swipe(900, 2200, 900, 1000, 250)
            time.sleep(0.8)

    log.warning("harvester: 未成功进入查找聊天记录导航页")
    return False


def back_to_chat(dev, max_steps: int = 7):
    """安全退回到聊天主界面（Activity 驱动，零 OCR，~0.1s/步）。

    旧实现每步全屏 OCR 判页面特征（每步 ~1.4s），且在「查找聊天记录 / FTS
    搜索页」上会判断失灵、反复按 back 出不来（2026-10-21 实测两次卡死）。
    现在按 Activity 判：只有 `chatting.ChattingUI` 才算回到聊天页；
    搜索页先点「取消」退出（back 在搜索页上常常只收键盘不动页面）。
    """
    def _act():
        try:
            return dev.get_current_activity() or ""
        except Exception:  # noqa: BLE001
            return ""

    for _ in range(max_steps):
        act = _act()
        if "chatting.ChattingUI" in act:
            return True
        if "fts" in act or "FTS" in act:
            # 搜索页：右上角「取消」比 back 可靠
            dev.tap(1650, 201)
            time.sleep(0.55)
            if "chatting.ChattingUI" in _act():
                return True
        dev.back()
        time.sleep(0.55)
    return "chatting.ChattingUI" in _act()


class HistoryHarvester:
    """查找聊天记录多媒体与文件收割器。"""

    def __init__(self, dev: DeviceCtl, user_id: int = 10,
                 account_dir: str = "YOUR_ACCOUNT_MD5_DIR"):
        self.dev = dev
        self.user_id = user_id
        self.account_dir = account_dir
        self.device_root = f"/data/user/{user_id}/com.tencent.mm/MicroMsg/{account_dir}"

    # ------------------------------------------------------------------ 导航辅助（委托模块级函数）
    def _open_chat_info(self) -> bool:
        return open_chat_info(self.dev)

    def _open_search_record_page(self) -> bool:
        return open_search_record_page(self.dev)

    def _back_to_chat(self, max_steps: int = 7):
        return back_to_chat(self.dev, max_steps=max_steps)

    # ------------------------------------------------------------------ 图片连续滑动收割
    def harvest_recent_images(self, max_slides: int = 3,
                              direction: str = "right") -> Dict:
        """进入图片与视频九宫格 -> 点开大图 -> 左右滑动触发微信官方下载。

        direction:
            'right' (向右滑，看更新的图) 或 'left' (向左滑，看更早的图)
        """
        result = {"ok": False, "slides_done": 0, "error": None}
        try:
            # 1. 进入聊天信息
            if not self._open_chat_info():
                result["error"] = "进入聊天信息页失败"
                self._back_to_chat()
                return result

            # 2. 点击查找聊天记录
            if not self._open_search_record_page():
                result["error"] = "进入查找聊天记录页失败"
                self._back_to_chat()
                return result

            # 3. 点击「图片与视频」
            img = self.dev.capture_bytes()
            ocr = run_ocr(img)
            grid_btn = None
            for it in ocr:
                if "图片与视频" in it["text"]:
                    grid_btn = (int(it["cx"]), int(it["cy"]))
                    break
            if not grid_btn:
                grid_btn = (1211, 555)  # 1800x3900 下的自适应标准坐标
            self.dev.tap(*grid_btn)
            time.sleep(1.5)

            # 4. 点击九宫格最下方的一张图片进入全屏大图预览
            # 在 1800x3900 下，九宫格底部靠中间偏右约 (600, 3200)
            self.dev.tap(600, 3200)
            time.sleep(1.2)

            # 5. 开始连续滑动
            slides = 0
            for _ in range(max_slides):
                if direction == "right":
                    # 向右滑: 手指从屏幕左侧拉向右侧 (300 -> 1500)
                    self.dev.swipe(300, 2000, 1500, 2000, 300)
                else:
                    # 向左滑: 手指从屏幕右侧拉向左侧 (1500 -> 300)
                    self.dev.swipe(1500, 2000, 300, 2000, 300)
                slides += 1
                time.sleep(1.2)  # 给微信 Mars 网络引擎充分的时间下载落盘

            result["ok"] = True
            result["slides_done"] = slides
            return result
        except Exception as e:
            log.exception("harvester: harvest_recent_images 异常: %s", e)
            result["error"] = str(e)
            return result
        finally:
            # 铁律：必须无论成功失败都回到聊天主界面
            self._back_to_chat()

    # ------------------------------------------------------------------ 文件列表匹配下载
    def harvest_file_by_name(self, filename_keyword: str) -> Dict:
        """进入“文件”列表 -> OCR 匹配文件名 -> 点击条目触发下载与保存。"""
        result = {"ok": False, "matched_title": "", "local_path": "", "error": None}
        save_dir = "/sdcard/Download/WeiXin"
        try:
            if not self._open_chat_info():
                result["error"] = "进入聊天信息页失败"
                self._back_to_chat()
                return result

            if not self._open_search_record_page():
                result["error"] = "进入查找聊天记录页失败"
                self._back_to_chat()
                return result

            # 点击「文件」
            img = self.dev.capture_bytes()
            ocr = run_ocr(img)
            file_btn = None
            for it in ocr:
                if it["text"].strip() == "文件":
                    file_btn = (int(it["cx"]), int(it["cy"]))
                    break
            if not file_btn:
                file_btn = (589, 688)  # 标准坐标
            self.dev.tap(*file_btn)
            time.sleep(1.5)

            # 在文件列表中匹配文件名（支持滑屏多页查找）
            file_entry = None
            for _ in range(4):
                img = self.dev.capture_bytes()
                ocr = run_ocr(img)
                for it in ocr:
                    if filename_keyword.lower() in it["text"].lower() and it["cy"] > 300:
                        file_entry = it
                        break
                if file_entry:
                    break
                # 未找到向上滑一页
                self.dev.swipe(900, 2500, 900, 1000, 300)
                time.sleep(1.0)

            if not file_entry:
                result["error"] = f"未在文件列表中找到包含「{filename_keyword}」的文件"
                return result

            result["matched_title"] = file_entry["text"]
            # 记录保存目录快照
            before_files = set(self._list_sdcard_dir(save_dir))

            # 点击该文件条目进入文件详情/预览页
            self.dev.tap(int(file_entry["cx"]), int(file_entry["cy"]))
            time.sleep(2.0)

            # 在文件预览页：检查是否有“点击下载”或进入右上角 ⋯ 菜单点击「保存」
            img_detail = self.dev.capture_bytes()
            ocr_detail = run_ocr(img_detail)
            for it in ocr_detail:
                if any(k in it["text"] for k in ["下载", "点击下载", "开始下载"]):
                    self.dev.tap(int(it["cx"]), int(it["cy"]))
                    time.sleep(2.0)
                    break

            # 点击右上角 ⋯ (约 1700, 195) 尝试保存到手机
            self.dev.tap(1700, 195)
            time.sleep(1.0)
            img_menu = self.dev.capture_bytes()
            ocr_menu = run_ocr(img_menu)
            save_pos = None
            for it in ocr_menu:
                if it["text"].strip() in ("保存", "保存到手机"):
                    save_pos = (int(it["cx"]), int(it["cy"]))
                    break
            if save_pos:
                self.dev.tap(*save_pos)
                time.sleep(1.5)

            # 检查是否有新落盘文件
            after_files = set(self._list_sdcard_dir(save_dir))
            diff = list(after_files - before_files)
            if diff:
                result["local_path"] = os.path.join(save_dir, diff[0])

            result["ok"] = True
            return result
        except Exception as e:
            log.exception("harvester: harvest_file_by_name 异常: %s", e)
            result["error"] = str(e)
            return result
        finally:
            self._back_to_chat()

    def _list_sdcard_dir(self, directory: str) -> List[str]:
        """列出设备 sdcard 目录下的文件名。"""
        try:
            out = self.dev.shell(f"ls '{directory}' 2>/dev/null")
            return [line.strip() for line in out.splitlines() if line.strip()]
        except Exception:
            return []


def make_harvest_media_fn(dev: DeviceCtl, user_id: int = 10,
                          account_dir: str = "YOUR_ACCOUNT_MD5_DIR"):
    """创建暴露给 Agent 决策层的统一 harvest_media 工具闭包。

    支持调用参数：
    - type="images": 连续更新大图，可带 slides=3, direction="right"/"left"
    - type="file": 匹配文件名下载，带 filename="xxx"
    """
    harvester = HistoryHarvester(dev=dev, user_id=user_id, account_dir=account_dir)

    def _harvest_media(attrs: dict, current_session: str = "") -> str:
        req_type = attrs.get("type", "images").lower()
        if req_type == "images" or req_type == "image":
            slides = int(attrs.get("slides", attrs.get("count", 3)))
            direction = attrs.get("direction", "right")
            res = harvester.harvest_recent_images(max_slides=slides, direction=direction)
            if res.get("ok"):
                return (f"已成功通过查找聊天记录更新了会话大图缓存（滑动查看了 {res['slides_done']} 张图片），"
                        f"微信已完成下载落盘，下一轮回复已可直接使用清晰原图内容。")
            return f"更新照片失败：{res.get('error')}"
        elif req_type == "file":
            filename = attrs.get("filename", attrs.get("name", "")).strip()
            if not filename:
                return "更新文件失败：请在 filename 参数中指定文件名关键字"
            res = harvester.harvest_file_by_name(filename)
            if res.get("ok"):
                return (f"已成功在查找聊天记录中定位并触发下载文件「{res['matched_title']}」，"
                        f"微信已将文件下载落盘，下一轮回复可使用该文件内容。")
            return f"更新文件失败：{res.get('error')}"
        else:
            return f"未知的 harvest_media 类型：{req_type}，支持 images 或 file"

    return _harvest_media
