# -*- coding: utf-8 -*-
"""test_prompt_journal.py — prompt 事件 user/system 文本提取（E1）。

E1 根因：decider._journal("prompt") 的 user 只收 isinstance(content, str)，
带图时 content 是 OpenAI content 数组（list）→ 被过滤 → user 为空。
修复为 _text_of(content)：str 原样、list 只拼 text 部分、非文本标 [image]，
**只影响日志**，不改变真正发给模型的消息。
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.decision.proxy import decider as decider_mod  # noqa: E402

_text_of = decider_mod._text_of


class TextOfTest(unittest.TestCase):
    """_text_of 纯函数：str / list / 混合 / 空 全覆盖。"""

    def test_str_passthrough(self):
        self.assertEqual(_text_of("你好"), "你好")

    def test_none_is_empty(self):
        self.assertEqual(_text_of(None), "")

    def test_empty_list_is_empty(self):
        self.assertEqual(_text_of([]), "")

    def test_list_of_text_joins(self):
        content = [{"type": "text", "text": "a"},
                   {"type": "text", "text": "b"}]
        self.assertEqual(_text_of(content), "a\nb")

    def test_mixed_list_marks_image(self):
        # 与 attach_images 产出的真实结构一致
        content = [
            {"type": "text", "text": "这是正文"},
            {"type": "text", "text": "【图#1：文件传输助手】"},
            {"type": "image_url",
             "image_url": {"url": "data:image/jpeg;base64,AAAA",
                           "detail": "auto"}},
        ]
        self.assertEqual(_text_of(content),
                         "这是正文\n【图#1：文件传输助手】\n[image]")

    def test_only_image_is_marker(self):
        content = [{"type": "image_url", "image_url": {"url": "x"}}]
        self.assertEqual(_text_of(content), "[image]")

    def test_non_dict_item_is_marker(self):
        self.assertEqual(_text_of(["x", {"type": "text", "text": "y"}]),
                         "[image]\ny")

    def test_other_type_strified(self):
        self.assertEqual(_text_of(42), "42")

    def test_text_none_value_is_empty(self):
        content = [{"type": "text", "text": None},
                   {"type": "text", "text": "ok"}]
        self.assertEqual(_text_of(content), "\nok")


class PromptJournalExtractionTest(unittest.TestCase):
    """E1 复现：content 为 list 时 user 文本不再为空。"""

    def test_user_text_nonempty_for_list_content(self):
        messages = [
            {"role": "system",
             "content": [{"type": "text", "text": "你是微信人格"}]},
            {"role": "user",
             "content": [
                 {"type": "text", "text": "看图"},
                 {"type": "image_url", "image_url": {"url": "data:..."}},
             ]},
        ]
        user = "\n\n".join(_text_of(m.get("content")) for m in messages
                           if m.get("role") == "user")
        system = "\n\n".join(_text_of(m.get("content")) for m in messages
                             if m.get("role") == "system")
        self.assertEqual(user, "看图\n[image]")
        self.assertEqual(system, "你是微信人格")

    def test_old_behavior_would_have_been_empty(self):
        # 对照：旧实现 isinstance 过滤会让 list content 的 user 为空
        messages = [{"role": "user",
                     "content": [{"type": "text", "text": "看图"},
                                 {"type": "image_url",
                                  "image_url": {"url": "data:..."}}]}]
        old = "\n\n".join(m.get("content", "") for m in messages
                          if m.get("role") == "user"
                          and isinstance(m.get("content"), str))
        self.assertEqual(old, "")
        # 新实现非空且不含 base64
        new = "\n\n".join(_text_of(m.get("content")) for m in messages
                          if m.get("role") == "user")
        self.assertNotEqual(new, "")
        self.assertNotIn("data:", new)


if __name__ == "__main__":
    unittest.main()
