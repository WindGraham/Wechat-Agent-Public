# -*- coding: utf-8 -*-
"""test_media_classifier.py — classify_segment 真图回归（workspace/crops 留档）。

2026-08-27 深色链接卡被误判 text（seq65 事故）后新增 embedded_thumb
检测；2026-09-01 全量 crops 回归又修掉 4 个误检（深色木纹照片/
特朗普表情包被当成"卡片缩略图"）。本文件把这些真图固化为回归用例。

图片在 workspace/crops/（gitignore，本地留档），缺失时整套 skip。
"""

import os
import unittest

import cv2

from src.interaction.ports.android.perception.media_classifier import (
    classify_segment)

CROPS = "workspace/crops"

# 真卡片（深色主题链接/视频/音乐卡）→ 必须判 card/embedded_thumb
CARDS = [
    "交流一下_2026秋_/2a7cb09d39933a3a.jpg",   # AI寒武纪公众号卡（事故原图）
    "示例群J/084048e36b84e3de.jpg",             # 财闻公众号卡
    "218/012b01d532ff5687.jpg",                # 哔哩哔哩视频卡
    "示例群I/1352195c921671f2.jpg",           # 哔哩哔哩音乐卡
    "示例群H/2d5ef49c478cbee6.jpg",         # 知乎卡
    "示例群H/4f8a6ebf476690cb.jpg",         # 新智元苹果换帅卡（2026-09-02 漏检）
    "示例群H/9c3e1956151e7837.jpg",         # 无文册睡眠障碍卡（深色缩略图贴脸灰背景）
]

# 曾误检为 embedded_thumb 的非卡片 → 必须不判 card。
# 已知遗留边界：这些深色纹理图（木纹/深色西装）仍会落 text——
# 伪气泡与真短文本气泡无法用纯形状区分，生产侧有 OCR 文本兜底，
# 暂不为此加面积/填充率门槛（真一字气泡也很小，误伤更亏）。
NOT_CARDS = [
    "交流一下_/06b7bd79f655f0ee.jpg",          # 华为水杯照片（深色木纹伪气泡）
    "示例群H/61f3612f9b233f74.jpg",         # 特朗普表情包（动图帧）
    "示例群H/6b91ad967deb9134.jpg",         # 同上
    "示例群H/76ec5774c03406cc.jpg",         # 同上
]


@unittest.skipUnless(os.path.isdir(CROPS), "workspace/crops 留档不存在")
class ClassifySegmentRealCropsTest(unittest.TestCase):
    def _classify(self, rel):
        img = cv2.imread(os.path.join(CROPS, rel))
        if img is None:
            self.skipTest(f"缺图 {rel}")
        return classify_segment(img)

    def test_real_cards_detected(self):
        for rel in CARDS:
            label, detail = self._classify(rel)
            self.assertEqual(label, "card", rel)
            self.assertEqual(detail.get("reason"), "embedded_thumb", rel)

    def test_false_positives_not_cards(self):
        for rel in NOT_CARDS:
            label, detail = self._classify(rel)
            self.assertNotEqual(
                (label, detail.get("reason")), ("card", "embedded_thumb"), rel)

    def test_green_self_bubble_is_text(self):
        """自己绿气泡+右侧头像不得判媒体（2026-09-02 修复后纠正：
        该裁图曾被旧分类器误判 media 入库成 [图片]）。"""
        label, _ = self._classify("示例群H/39d567855fe8655c.jpg")
        self.assertEqual(label, "text")


# P0（2026-09-08）：引用卡与主气泡同色且自身也过文本锚定，旧逻辑
# 「main=面积最大气泡 + 下方需 _is_card」漏检（引用卡比短回复宽，
# 反成 main；窄卡 w<400 不过 _is_card）。现为「锚定文本气泡正下方
# 0~20px 内缘对齐、高≥48 的气泡色组件 = 引用卡」。
QUOTES = [
    ("交流一下_/db8aa9c2f15e2ad0.jpg", "神了\n群友E_：但是太垃圾了就没发"),
    ("交流一下_/9081b0ccb06df29a.jpg", "剑气区别\n如空：这和剑修什么关系"),
    ("示例群J/125aaff82421b24b.jpg", "路由器/热点\nuser_demo5：有什么豪办法吗"),
    ("示例群I/3c51d862aabeaf06.jpg", "这就整个陪了吧\n本群开塞露把你都骂出来：这保险保多"),
    ("示例群I/6d15468287b0b7e4.jpg", "真的车\n群友丁（尼古丁中毒版)：真的车吗"),  # 引用卡面积更大
    ("示例群J/bd43ce24e864eb34.jpg", "就赚钱效益来看\nuser_demo5:"),                      # 窄引用卡 w<400
    ("交流一下_/5c204b6e3e8fd525.jpg", "图穷匕见\n主人："),
    ("218/b4053e5ece255ac9.jpg", "看了半天才认出来主人"),                            # 他人侧引用
    ("示例群H/169f870b429c1c02.jpg", "好嘞，耻辱柱安排上了喵"),                   # 自己绿气泡右侧引用
]

# P1（2026-09-08）：居中药丸（撤回/拍一拍/添加到备注）和裁图底部
# 残边不满足对齐/间距/高度条件，不得翻 quote。
QUOTE_FALSE_POSITIVES = [
    ("示例群J/f5ee523ae021a5d3.jpg", "没人骂我吗"),                                    # 撤回药丸
    ("示例群J/f9b00a67a26434ce.jpg", "考勤分上午/下午/全天\n\"user_demo5”撤回了一条消息"),  # 撤回药丸+OCR 护栏
    ("怨憎会_爱别离_要风得风要雨得雨/a204bb0e21dbe2e7.jpg", "all"),                     # 撤回药丸（OCR 未含药丸文字）
    ("示例群H/9899355ebdf78f86.jpg", "修毁了"),                                     # 拍一拍药丸
    ("Deke/81909a444d809ec8.jpg", "我是北大24cs-丁科宇\n将“丁科宇”添加到备注"),          # 添加到备注药丸
    ("Deke/b31c50d456714104.jpg", "我是北大24cs-丁科宇"),                             # 底部残边
    ("示例群J/63343d4778773c56.jpg", "我发现我要做一件不寻常的事需要\n外部动机"),          # 撤回药丸压多行文本
]

# P2（2026-09-08）：「有人@我」深色药丸被裁图右缘截断、与气泡同色
# 粘连且纵向覆盖大半气泡，旧逻辑锚定失败落 nonbg_block 误判 media。
CAPSULE_TEXTS = [
    "示例群J/15c13f046933b6a2.jpg",   # 有人@我 压深色气泡右侧
    "示例群J/c5ffbd649525fb1e.jpg",   # 同上（黑底群背景）
    "示例群J/a0486d22c75c2b12.jpg",   # 同上（2 行顶满宽气泡）
    "示例群J/243dc76509cc10d4.jpg",   # 同上
    "示例群D/d8aa70485407f692.jpg",
    "交流一下_2026秋_/eba45a361e6fac7c.jpg",
]


@unittest.skipUnless(os.path.isdir(CROPS), "workspace/crops 留档不存在")
class QuoteDetectionTest(unittest.TestCase):
    def _classify(self, rel, ocr):
        img = cv2.imread(os.path.join(CROPS, rel))
        if img is None:
            self.skipTest(f"缺图 {rel}")
        return classify_segment(img, ocr)

    def test_quotes_detected(self):
        for rel, ocr in QUOTES:
            label, _ = self._classify(rel, ocr)
            self.assertEqual(label, "quote", rel)

    def test_pills_and_slivers_stay_text(self):
        for rel, ocr in QUOTE_FALSE_POSITIVES:
            label, _ = self._classify(rel, ocr)
            self.assertEqual(label, "text", rel)

    def test_capsule_bubbles_stay_text(self):
        for rel in CAPSULE_TEXTS:
            label, _ = self._classify(rel, "")
            self.assertEqual(label, "text", rel)

    def test_quote_body_chat_record_line_not_card(self):
        """P3：引用正文里整行「[聊天记录]群聊的聊天记录」不是首个 OCR
        行，不得翻 chat_record。"""
        label, detail = self._classify(
            "示例群I/51d08ea0ee6ba2d1.jpg",
            "azh之前凳子坏了\n那我问你：[聊天记录]群聊的聊天记录")
        self.assertEqual(label, "quote")
        self.assertNotEqual(detail.get("sub"), "chat_record")

    def test_real_chat_record_first_line(self):
        """P3 对照：标题是首个 OCR 行的真聊天记录卡仍须判 card。"""
        label, detail = self._classify(
            "示例群J/d9b74620de88c8e9.jpg",
            "群聊的聊天记录\nR.A.B:[图片]\nR.A.B: hyw\n主人:?\n聊天记录")
        self.assertEqual((label, detail.get("sub")), ("card", "chat_record"))


# 文本段「卡片嫌疑复核」：伪装成文本的卡片必须抓出，正常文本必须维持
SUSPECT_CARDS = [
    "示例群H/4f8a6ebf476690cb.jpg",   # 新智元链接卡（两行标题）
    "示例群H/9c3e1956151e7837.jpg",   # 无文册链接卡（深色缩略图贴脸灰背景）
]
SUSPECT_TEXTS = [
    "交流一下_2026秋_/ccef6749bc289bf6.jpg",  # 「26条新消息」胶囊压气泡
    "交流一下_2026秋_/9e5e7fd3b6aa1646.jpg",  # 「有人@我」胶囊
    "示例群J/7319867342613528.jpg",            # 「有人@我」胶囊
    "示例群J/d09a7f712f439fc8.jpg",            # 15 行长文本+胶囊粘连 bg 块
    "示例群H/9d79ca57aa40c8af.jpg",        # 自己绿气泡+右侧头像
    "示例群H/bd585c511f255ece.jpg",        # 同上
]


@unittest.skipUnless(os.path.isdir(CROPS), "workspace/crops 留档不存在")
class ClassifyTextSuspectTest(unittest.TestCase):
    def _suspect(self, rel, ocr=""):
        from src.interaction.ports.android.perception.media_classifier import (
            classify_text_suspect)
        img = cv2.imread(os.path.join(CROPS, rel))
        if img is None:
            self.skipTest(f"缺图 {rel}")
        return classify_text_suspect(img, ocr)

    def test_disguised_cards_caught(self):
        for rel in SUSPECT_CARDS:
            label, _ = self._suspect(rel)
            self.assertEqual(label, "card", rel)

    def test_normal_texts_stay_text(self):
        for rel in SUSPECT_TEXTS:
            label, _ = self._suspect(rel)
            self.assertEqual(label, "text", rel)


if __name__ == "__main__":
    unittest.main()
