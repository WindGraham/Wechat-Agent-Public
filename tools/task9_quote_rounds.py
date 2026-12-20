"""9 轮任务测试 v3：到指定群 → 找到指定（第 N 条）消息 → 引用回复。

与 v2 的区别：
  * 定位链换成 quote_task.locate_and_quote（全局搜索 → 点消息片段 →
    单会话命中列表 → 按 昵称+时间标签+序号 选条 → 绿气泡 → 引用）
  * 全程开复盘录屏（流式抓屏的每一帧落 JPG，可逐帧回看）
  * 每一步打印耗时，失败打印原因与候选列表
"""
import os
import sys

sys.path.insert(0, '.')
# 复盘录屏：每帧落 JPG（和流式抓屏共用同一条 screenrecord）
REC = os.environ.get("REC_DIR", "/tmp/rec")
os.environ["WECHAT_RECORD_DIR"] = REC
os.environ.setdefault("WECHAT_STREAM_CAPTURE", "1")

import logging
import sqlite3
import time

logging.basicConfig(level=logging.WARNING)
for n in ("interaction.wechat_tools", "interaction.dbchain",
          "interaction.history_harvester", "interaction.stream_capture",
          "interaction.page_state", "interaction.quote_task",
          "interaction.search_highlight", "interaction.device_ctl"):
    logging.getLogger(n).setLevel(logging.INFO)

from src.interaction.ports.android.device.device_ctl import DeviceCtl
from src.interaction.ports.android.device.page_state import (
    ensure_wechat_home, window_state, device_state)
from src.interaction.ports.android.perception.ocr_engine import run_ocr
from src.interaction.ports.android.action.quote_task import (
    locate_and_quote, row_time_label)

GROUPS = {"示例群E": "10000000005@chatroom",
          "示例群I": "10000000002@chatroom",
          "示例群J": "10000000003@chatroom",
          "示例群H": "10000000001@chatroom"}
DB = 'workspace/agentdb/agent.db'


def sender_names(row):
    """WeChat 在搜索结果里可能显示的发送者名（昵称/群昵称/备注都算）。"""
    out = []
    for k in ("sender_group_nick", "sender_nickname", "sender_remark"):
        v = (row[k] or "").strip() if k in row.keys() else ""
        if v and v not in out:
            out.append(v)
    return out


def build_cases(n=9):
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    cases = []
    for gname, talker in GROUPS.items():
        rows = con.execute(
            "SELECT seq,ts,text,sender_group_nick,sender_nickname,sender_remark"
            " FROM messages WHERE talker=? AND kind='text' AND is_mine=0"
            " AND length(text) BETWEEN 6 AND 20 ORDER BY seq DESC LIMIT 40",
            (talker,)).fetchall()
        for r in rows:
            txt = r["text"]
            if any(txt == c["text"] and c["group"] == gname for c in cases):
                continue
            # 同文出现次数：>1 的正好用来验"同群多条"的选条能力
            same = con.execute(
                "SELECT seq,ts,sender_group_nick,sender_nickname,sender_remark"
                " FROM messages WHERE talker=? AND text=? AND is_mine=0"
                " ORDER BY seq DESC", (talker, txt)).fetchall()
            names = sender_names(r)
            # 序号 = 同文、同发送者、同时间标签里比它新的条数
            label = row_time_label(r["ts"])
            nth = 0
            for s in same:
                if s["seq"] == r["seq"]:
                    continue
                if s["ts"] > r["ts"] and row_time_label(s["ts"]) == label \
                        and set(sender_names(s)) & set(names):
                    nth += 1
            cases.append({"group": gname, "talker": talker, "text": txt,
                          "sender": names[0] if names else "",
                          "senders": names, "label": label, "ts": r["ts"],
                          "nth": nth, "same_count": len(same)})
            break
    # 补足轮数：换成"同文多条"的样本（更难的用例）
    while len(cases) < n:
        got = False
        for gname, talker in GROUPS.items():
            rows = con.execute(
                "SELECT seq,ts,text,sender_group_nick,sender_nickname,sender_remark"
                " FROM messages WHERE talker=? AND kind='text' AND is_mine=0"
                " AND length(text) BETWEEN 6 AND 20 ORDER BY seq DESC LIMIT 200",
                (talker,)).fetchall()
            cnt = {}
            for r in rows:
                cnt[r["text"]] = cnt.get(r["text"], 0) + 1
            for r in rows:
                if cnt[r["text"]] < 2:
                    continue
                if any(c["text"] == r["text"] and c["group"] == gname
                       and c["ts"] == r["ts"] for c in cases):
                    continue
                names = sender_names(r)
                label = row_time_label(r["ts"])
                same = con.execute(
                    "SELECT seq,ts,sender_group_nick,sender_nickname,sender_remark"
                    " FROM messages WHERE talker=? AND text=? AND is_mine=0",
                    (talker, r["text"])).fetchall()
                nth = sum(1 for s in same
                          if s["ts"] > r["ts"]
                          and row_time_label(s["ts"]) == label
                          and set(sender_names(s)) & set(names))
                cases.append({"group": gname, "talker": talker,
                              "text": r["text"],
                              "sender": names[0] if names else "",
                              "senders": names, "label": label, "ts": r["ts"],
                              "nth": nth, "same_count": len(same)})
                got = True
                break
            if got:
                break
        if not got:
            break
    return cases[:n]


dev = DeviceCtl(user_id=10)
# 预热：先让流式抓屏出首帧（静止画面下要 3~15s），之后每次取帧 ~0ms
print("[预热] 启动流式抓屏 + GPU OCR ...", flush=True)
t0 = time.time()
from src.interaction.ports.android.device.stream_capture import get_shared_stream
sc = get_shared_stream()
if sc is not None:
    dev._stream = sc
    print("[预热] 首帧就绪=%s %.1fs" % (sc.wait_ready(50), time.time() - t0),
          flush=True)
else:
    print("[预热] 流不可用，退回 screencap", flush=True)
t0 = time.time()
run_ocr(dev.capture_bytes())
print("[预热] GPU OCR 首帧 %.0fms" % ((time.time() - t0) * 1000), flush=True)
t0 = time.time()
print("[预热] 回首页=%s %.1fs" % (ensure_wechat_home(dev), time.time() - t0),
      flush=True)

NROUND = int(sys.argv[1]) if len(sys.argv) > 1 else 9
cases = build_cases(NROUND)
os.makedirs(REC, exist_ok=True)
print("[录屏] %s" % REC, flush=True)
print("=" * 100, flush=True)

def battery_state():
    """读电量/供电状态。返回 (level, powered, status)。"""
    try:
        out = dev._shell("dumpsys battery").decode(errors="replace")
    except Exception:  # noqa: BLE001
        return None, None, ""
    lvl = pw = None
    st = ""
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("level:"):
            lvl = int(line.split(":")[1])
        elif line.startswith("status:"):
            st = line.split(":")[1].strip()
        elif "powered: true" in line:
            pw = True
        elif "powered: false" in line:
            pw = pw or False
    return lvl, bool(pw), st


okn = 0
results = []
for i, c in enumerate(cases, 1):
    # 电量护栏：设备靠 PC USB 供电时，"充电中 100%"是假的——屏幕常亮 +
    # 硬件编码的实际功耗大于 0.5A，会边充边掉，然后在负载下电压塌陷直接
    # 关机（2026-10-21 事故：全程显示 100%，23:44 突然断电掉线）。
    lvl, pw, st = battery_state()
    if lvl is not None and lvl < 25:
        print("[电量] level=%s powered=%s status=%s → 低于 25%%，停止测试"
              "（请换 5V/2A 以上的充电器）" % (lvl, pw, st), flush=True)
        break
    if i % 3 == 1:
        print("[电量] level=%s powered=%s status=%s" % (lvl, pw, st), flush=True)
    ensure_wechat_home(dev)
    tag = "%s %r (sender=%r label=%r nth=%d same=%d)" % (
        c["group"], c["text"], c["sender"], c["label"], c["nth"],
        c["same_count"])
    print("[%d/9] 开始 %s" % (i, tag), flush=True)
    t0 = time.time()
    r = locate_and_quote(dev, c["group"], c["text"], "引用测试%d" % i,
                         sender=c["sender"], label=c["label"],
                         nth=c["nth"], ts_ms=c["ts"])
    dt = time.time() - t0
    ok = bool(r.get("ok"))
    okn += ok
    tm = r.get("timings") or {}
    tms = " ".join("%s=%.2f" % (k, v) for k, v in tm.items())
    print("[%d/9] %s %.1fs %s" % (i, "OK  " if ok else "FAIL", dt,
                                  "" if ok else (str(r.get("step")) + ": "
                                                 + str(r.get("why"))[:80])),
          flush=True)
    print("        %s" % tms, flush=True)
    if r.get("rows"):
        print("        rows=%s" % (r["rows"][:6],), flush=True)
    if r.get("highlight"):
        print("        highlight=%s bbox=%s sender_ok=%s"
              % (r["highlight"], r.get("bbox"), r.get("sender_ok")), flush=True)
    results.append((ok, r))
    time.sleep(0.4)

print("=" * 100, flush=True)
print("成功 %d/%d" % (okn, len(cases)), flush=True)
for i, (ok, r) in enumerate(results, 1):
    if not ok:
        print("  失败 %d: step=%s why=%s" % (i, r.get("step"), r.get("why")),
              flush=True)
