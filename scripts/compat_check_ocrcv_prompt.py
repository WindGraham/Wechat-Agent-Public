#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scripts/compat_check_ocrcv_prompt.py — ocrcv（legacy）prompt 逐字节兼容自证。

做法：从 git HEAD 取出**改造前**的 `src/decision/prompt/` 包与
`config/prompts/` 模板，装进临时目录当成独立包导入；再用同一批 legacy
输入（shared.types.Message）分别喂给旧 ContextBuilder 与新 ContextBuilder，
逐字节比较 system + user prompt。

为什么必须这样证：ocrcv 链路是生产在跑的链路，本轮 P1–P12 改造只允许在
"行对象带 kind/talker/img_idx（dbchain 行）"或"显式传 talker"时改变行为。

用法：
    python3 scripts/compat_check_ocrcv_prompt.py           # 自证并打印结果
    python3 scripts/compat_check_ocrcv_prompt.py -v        # 打印差异上下文
退出码 0 = 逐字节一致。
"""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from src.shared.types import Message  # noqa: E402

_FIXED_TS = time.mktime(time.strptime("2026-09-09 12:00", "%Y-%m-%d %H:%M"))


def _git_show(rel: str) -> str:
    out = subprocess.run(["git", "show", f"HEAD:{rel}"], cwd=PROJECT_ROOT,
                         capture_output=True)
    if out.returncode != 0:
        raise SystemExit(f"git show 失败: {rel}\n{out.stderr.decode()}")
    return out.stdout.decode("utf-8")


def _materialize_old(tmp: str):
    """把 HEAD 版 prompt 包 + prompts/personas 模板落到 tmp，返回可导入模块。"""
    # 装成独立包 oldpkg.decision.prompt（相对 import 需要父包；不能与真实
    # src 包同名，否则 sys.modules 撞车）
    pkg_root = os.path.join(tmp, "oldpkg")
    files = ["src/decision/prompt/builder.py",
             "src/decision/prompt/library.py",
             "src/decision/prompt/persona.py"]
    for rel in files:
        dst = os.path.join(pkg_root, rel.replace("src/", "", 1))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(dst, "w", encoding="utf-8") as f:
            f.write(_git_show(rel))
    for rel in ("__init__.py", "decision/__init__.py",
                "decision/prompt/__init__.py"):
        dst = os.path.join(pkg_root, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(dst, "w", encoding="utf-8") as f:
            f.write("")
    # 模板与人设卡（也取 HEAD 版，排除本轮模板改动的影响）
    for rel in ("config/prompts", "config/personas"):
        listing = subprocess.run(
            ["git", "ls-tree", "-r", "-z", "--name-only", f"HEAD:{rel}"],
            cwd=PROJECT_ROOT, capture_output=True)
        for sub in listing.stdout.decode().split("\0"):
            if not sub:
                continue
            path = f"{rel}/{sub}"          # ls-tree 输出相对该目录
            dst = os.path.join(tmp, path)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with open(dst, "w", encoding="utf-8") as f:
                f.write(_git_show(path))
    sys.path.insert(0, tmp)
    import oldpkg.decision.prompt.builder as mod  # noqa: PLC0415
    return mod


def _msg(**kw) -> Message:
    base = dict(session="示例群J", is_group=True, sender="user_demo5",
                is_mine=False, content="", content_type="text", seq=0)
    base.update(kw)
    return Message(**base)


def _cases():
    """覆盖 legacy 渲染的所有分支。"""
    yield ("空历史+新消息", dict(history=[], new_messages=[
        _msg(content="新消息", seq=1)]))
    yield ("纯文本+哈哈清洗", dict(
        history=[_msg(content="旧消息", seq=1),
                 _msg(content="哈哈好的", is_mine=True, sender="我", seq=2)],
        new_messages=[_msg(content="哈哈在吗", seq=3)]))
    yield ("引用（legacy 换行切分）", dict(
        history=[_msg(content="user_demo5：被引用的旧消息\n这是新回复",
                      content_type="quote", seq=4)],
        new_messages=[_msg(content="A：引用内容\n正文", content_type="quote",
                           seq=5)]))
    yield ("引用只有被引段", dict(
        history=[_msg(content="只有引用", content_type="quote", seq=6)],
        new_messages=[]))
    yield ("链接（content 已含 url）", dict(
        history=[_msg(content="[链接] https://x.com/a", content_type="link",
                      seq=7)],
        new_messages=[]))
    yield ("表情/图片/多媒体占位", dict(
        history=[_msg(content="[表情包]", content_type="sticker", seq=8),
                 _msg(content="[图片]", content_type="image", seq=9),
                 _msg(content="[视频]", content_type="multimedia", seq=10)],
        new_messages=[]))
    yield ("时间分割线", dict(
        history=[_msg(content="09-09 10:00", content_type="time_divider",
                      seq=11)],
        new_messages=[]))
    yield ("@我 标记", dict(
        history=[_msg(content="@陈曦 在吗", mentions=["陈曦"], seq=12)],
        new_messages=[_msg(content="@陈曦 快看", mentions=["陈曦"], seq=13)]))
    yield ("记忆块+目标+已知会话+台账+工具返回", dict(
        history=[_msg(content="旧", seq=14)], new_messages=[_msg(content="新",
                                                                seq=15)],
        memory_block="【你是谁】\n- 我是陈曦", goal="本群目标是陪聊",
        known_sessions=[("示例群J", True), ("主人", False)],
        running_tasks=[{"task_id": "t1", "desc": "找图", "started_at": 0}],
        tool_feedback="websearch 结果: xxx"))
    yield ("超长正文截断（300 字符）", dict(
        history=[_msg(content="很长" * 400, seq=16)], new_messages=[]))
    yield ("任务回执", dict(receipt=True,
                          history=[_msg(content="旧", seq=17)]))


def _build_old(mod, case, kwargs):
    b = mod.ContextBuilder(clock=lambda: _FIXED_TS)
    if kwargs.get("receipt"):
        return b.build_task_receipt(
            "示例群J", True, {"task_id": "t1", "ref": "m1", "ref_brief": "整理",
                             "desc": "d", "result": "成功"}, kwargs["history"])
    return b.build("示例群J", kwargs.get("is_group", True),
                   kwargs.get("trigger", "新消息"),
                   kwargs.get("history", []), kwargs.get("new_messages", []),
                   tool_feedback=kwargs.get("tool_feedback", ""),
                   running_tasks=kwargs.get("running_tasks"),
                   memory_block=kwargs.get("memory_block", ""),
                   known_sessions=kwargs.get("known_sessions"),
                   goal=kwargs.get("goal", ""))


def _build_new(new_cls, case, kwargs):
    b = new_cls(clock=lambda: _FIXED_TS)
    if kwargs.get("receipt"):
        return b.build_task_receipt(
            "示例群J", True, {"task_id": "t1", "ref": "m1", "ref_brief": "整理",
                             "desc": "d", "result": "成功"}, kwargs["history"])
    return b.build("示例群J", kwargs.get("is_group", True),
                   kwargs.get("trigger", "新消息"),
                   kwargs.get("history", []), kwargs.get("new_messages", []),
                   tool_feedback=kwargs.get("tool_feedback", ""),
                   running_tasks=kwargs.get("running_tasks"),
                   memory_block=kwargs.get("memory_block", ""),
                   known_sessions=kwargs.get("known_sessions"),
                   goal=kwargs.get("goal", ""))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    from src.decision.prompt.builder import ContextBuilder as NewBuilder

    tmp = tempfile.mkdtemp(prefix="ocrcv_compat_")
    try:
        old_mod = _materialize_old(tmp)
        bad = 0
        for name, kwargs in _cases():
            # 每个 case 用全新的 Message 实例（避免共享对象被改动）
            kwargs = {k: v for k, v in kwargs.items()}
            old = _build_old(old_mod, name, kwargs)
            new = _build_new(NewBuilder, name, kwargs)
            same = old == new
            print(f"[{'PASS' if same else 'FAIL'}] {name}")
            if not same:
                bad += 1
                for i, (a, b) in enumerate(zip(old, new)):
                    if a != b:
                        print(f"  role={a.get('role')} 不一致")
                        if args.verbose:
                            print(f"  --- old ---\n{a['content'][:800]}")
                            print(f"  --- new ---\n{b['content'][:800]}")
        print(f"\nocrcv prompt 兼容自证：{'全部逐字节一致' if not bad else f'{bad} 个用例不一致'}"
              f"（{len(list(_cases()))} 用例）")
        bad += _check_injector(tmp)
        return 1 if bad else 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _check_injector(tmp: str) -> int:
    """MemoryInjector 的 legacy 路径逐字节自证（talker="" 时行为不变）。"""
    import importlib.util as _ilu
    from src.decision.memory.store import MemoryStore

    src = _git_show("src/decision/memory/injector.py")
    path = os.path.join(tmp, "_old_injector.py")
    with open(path, "w", encoding="utf-8") as f:
        f.write(src)
    spec = _ilu.spec_from_file_location("_compat_old_injector", path)
    old_mod = _ilu.module_from_spec(spec)
    spec.loader.exec_module(old_mod)

    root = os.path.join(tmp, "memory")
    store = MemoryStore(root=root)
    store.add("我是陈曦", scope="global")
    store.add("示例群J的事", scope="session", session="示例群J")
    store.add("user_demo5 喜欢猫", scope="user", user="user_demo5")

    rows = [_msg(content="hi", seq=1), _msg(content="@我", mentions=["陈曦"],
                                            seq=2)]
    old_block = old_mod.MemoryInjector(store).build_memory_block(
        "示例群J", True, rows, [])
    from src.decision.memory.injector import MemoryInjector as NewInjector
    new_block = NewInjector(store).build_memory_block("示例群J", True, rows, [])
    same = old_block == new_block
    print(f"[{'PASS' if same else 'FAIL'}] MemoryInjector legacy 记忆块"
          f"（{len(old_block)} 字符）")
    if not same:
        print(f"  --- old ---\n{old_block[:500]}\n  --- new ---\n{new_block[:500]}")
    return 0 if same else 1


if __name__ == "__main__":
    raise SystemExit(main())
