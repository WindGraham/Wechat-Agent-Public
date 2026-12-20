# -*- coding: utf-8 -*-
"""test_dbchain_w7.py — R5 审查 normalize/identity 语义缺陷回归（7 项修复）。

每项一个用例，数据取自 R5 实测真库（/tmp/wxmirror_test/mirror.db 逐字）：
  P1 群前缀误拆      msgId=410（isSend=1 表情冒号格式）、14 条置顶提示
  P1 isSend=NULL     10 条 type=10000 语音通话事件（msgId=32103）
  P2 isSend=2 系统   6 条 type=10002 sysmsgtemplate
  P2 表情冒号格式    type=47 自己发 'wxid:ts:flag:md5::0'（15 条）
  P3 raw_type        高位标志位（13,196 行 raw type>65535）
  P3 voice/loc/card  voice_format/aeskey、x/y/scale、username/alias
  P1 quote 扁平化    refermsg.content 去 XML/压空白/截 500 + ref_is_raw

末尾 TestRealMirrorSampling 用真镜像库只读抽样（缺失则 skip），给出修复
前后 split_sender 误拆率 / emoji md5 提取率 / isSend=NULL/2 计数。
"""
import os
import re
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.interaction.dbchain.identity import split_sender, split_sender_ex
from src.interaction.dbchain.normalize import normalize_row
from src.interaction.dbchain.store import _build_content

MIRROR = "/tmp/wxmirror_test/mirror.db"
CHATROOM = "10000000003@chatroom"
EXPECTED_ROWS = 77273          # 抽样时的库行数；变了就只做关系断言

# ---- R5 实测原文（真库逐字） ----
# msgId=410：isSend=1，自己发的表情（冒号格式，无 md5="..."）
CONTENT_410 = ("wxid_selfplaceholder:1785688277285:1:"
               "21c478715ffa7a2295bd94e187404855::0\n")
# 14 条置顶提示之一（msgId=3290/56734/64305 等）
CONTENT_PIN = ('"<_wc_custom_link_ href=\'weixin://contacts/profile/'
               'wxid_friend0005\'>HR示例</_wc_custom_link_>')
# msgId=32103：isSend=NULL 的语音通话系统消息
CONTENT_VOICECALL = "群友A发起了语音通话"
# 6 条 isSend=2 type=10002 sysmsgtemplate 之一
CONTENT_SYSMSG = ('       <sysmsg type="sysmsgtemplate">\n'
                  '         <sysmsgtemplate>\n'
                  '           <content_template type="tmpl_type_profile">'
                  '恭喜你已完成验证</content_template>\n'
                  '         </sysmsgtemplate>\n'
                  '       </sysmsg>')
# 26 条微信号形态前缀之一（rcontact.username 实存，msgId=21205）
CONTENT_ALIAS = "rijiushengqing735452:\n没绷住"

VOICE_XML = ('<msg><voicemsg endflag="1" voiceformat="4" voicelength="15891"'
             ' length="31451" aeskey="07a21e6248812304cf383798c1087de9"'
             ' voiceurl="305f020100044b" /></msg>')
LOCATION_XML = ('<msg><location x="39.990089416503906" y="116.3156509399414"'
                ' scale="15" label="北京市海淀区燕园街道颐和园路5号北京大学"'
                ' poiname="北京大学-东南门" maptype="0" /></msg>')
CARD_XML = ('<msg bigheadimgurl="http://wx.qlogo.cn/x/0"'
            ' username="v3_020b3826fd030100000000004d9a25b8f438b3000000501e"'
            ' nickname="不爱飞的雕" alias="" imagestatus="3" />')


def _norm(msg_id, rtype, is_send, content, talker=CHATROOM, img_path=""):
    return normalize_row(msg_id, 1000 + msg_id, rtype, is_send,
                         1700000000000, talker, content, img_path)


# ================================================================ P1 群前缀
class TestP1GroupPrefix:
    def test_msgid_410_self_emoji_not_split(self):
        """isSend=1 的表情冒号格式不再被拆成 sender/body。"""
        r = _norm(410, 47, 1, CONTENT_410)
        assert r["sender_wxid"] == ""
        assert r["extra"]["sender_unknown"] is True
        assert r["kind"] == "emoji"
        assert r["text"] == ""

    def test_pinned_tip_not_split(self):
        """14 条置顶提示：正文不被当 sender。"""
        for mid in (3290, 3295, 21269, 56734, 64305):
            r = _norm(mid, 10000, 0, CONTENT_PIN)
            assert r["sender_wxid"] == ""
            assert r["extra"]["sender_unknown"] is True
            assert r["kind"] == "system"
            assert "HR示例" in r["text"]
            assert not r["text"].startswith("weixin")

    def test_alias_form_sender_still_split(self):
        """微信号（alias）形态前缀仍要拆——R5 三种形态会漏掉这 26 条。

        msgId=21205 content 前缀 'rijiushengqing735452' 在 rcontact.username
        中存在（真库校验），放宽为 token 形态后不丢发送者。
        """
        r = _norm(21205, 1, 0, CONTENT_ALIAS)
        assert r["sender_wxid"] == "rijiushengqing735452"
        assert r["text"] == "没绷住"
        assert "sender_unknown" not in r["extra"]

    def test_talker_prefix_is_not_sender(self):
        """sysmsg 的 'xxx@chatroom:\\n' 前缀（138 条）不得当发送者。"""
        r = _norm(3, 570425393, 0,
                  "10000000006@chatroom:\n<sysmsg type=\"sysmsgtemplate\">x</sysmsg>",
                  talker="10000000006@chatroom")
        assert r["sender_wxid"] == ""
        assert r["extra"]["sender_unknown"] is True

    def test_real_prefix_forms_and_backcompat(self):
        """wxid/纯数字/含@ 三种形态照拆；二元组接口向后兼容。"""
        assert split_sender("wxid_friend:\n大家好", "100@chatroom", 0) == \
            ("wxid_friend", "大家好")
        assert split_sender("12345678:\nhi", "100@chatroom", 0) == \
            ("12345678", "hi")
        assert split_sender("wxid_x@openim:\nhi", "100@chatroom", 0) == \
            ("wxid_x@openim", "hi")
        # 二元组接口（locate.py / p0 测试按 2 元组解包）
        assert split_sender("wxid_friend:\n正文", "1@chatroom") == \
            ("wxid_friend", "正文")
        # 私聊不拆
        assert split_sender("直接正文", "wxid_x") == ("wxid_x", "直接正文")


# ================================================================ P1 isSend=NULL
class TestP1IsSendNull:
    def test_null_kept_and_flagged(self):
        """msgId=32103：isSend=NULL 不再被压成 0，kind 判定不受影响。"""
        r = _norm(32103, 10000, None, CONTENT_VOICECALL)
        assert r["kind"] == "system"
        assert r["is_send"] is None
        assert r["extra"]["is_send_unknown"] is True
        assert "发起了语音通话" in r["text"]

    def test_normal_values_unflagged(self):
        r0 = _norm(1, 1, 0, "wxid_friend:\n收到")
        assert r0["is_send"] == 0
        assert "is_send_unknown" not in r0["extra"]
        r1 = _norm(2, 1, 1, "我发的")
        assert r1["is_send"] == 1
        assert "is_send_unknown" not in r1["extra"]


# ================================================================ P2 isSend=2
class TestP2IsSend2System:
    def test_system_not_skipped(self):
        """6 条 type=10002 sysmsgtemplate 不再被 KIND_SKIP 丢弃。"""
        r = _norm(70, 10002, 2, CONTENT_SYSMSG)
        assert r["kind"] == "system"
        assert r["is_send"] == 2
        assert r["extra"]["sending_sys"] is True
        assert "恭喜你已完成验证" in r["text"]

    def test_ordinary_sending_still_skipped(self):
        r = _norm(1, 1, 2, "发送中")
        assert r["kind"] == "skip"
        assert "sending_sys" not in r["extra"]


# ================================================================ P2 表情 md5
class TestP2EmojiColonMd5:
    def test_self_emoji_colon_format(self):
        r = _norm(410, 47, 1, CONTENT_410)
        assert r["extra"]["md5"] == "21c478715ffa7a2295bd94e187404855"

    def test_private_self_emoji_colon_format(self):
        content = ("wxid_selfplaceholder:1785653352144:0:"
                   "8b380ef904da01d22133799537bd2557::0\n")
        r = normalize_row(57, 0, 47, 1, 1700000000000, "wxid_friend",
                          content, "")
        assert r["extra"]["md5"] == "8b380ef904da01d22133799537bd2557"

    def test_md5_attr_path_not_regressed(self):
        r = _norm(8, 47, 0, "wxid_friend:\n"
                  '<msg><emoji md5="AABBCCDDEEFF00112233445566778899"'
                  ' len="5"/></msg>')
        assert r["extra"]["md5"] == "aabbccddeeff00112233445566778899"


# ================================================================ P3 raw_type
class TestP3RawType:
    def test_high_bits_preserved(self):
        """raw type>65535 的高位标志位落 extra.raw_type。"""
        r = _norm(1, 822083585, 0, "wxid_friend:\n正文")   # 0x30FE0001, t=1
        assert r["kind"] == "text"
        assert r["extra"]["raw_type"] == 822083585
        assert r["extra"]["raw_type"] & 0xFFFF == 1

    def test_plain_type_also_recorded(self):
        r = _norm(2, 1, 0, "wxid_friend:\n正文")
        assert r["extra"]["raw_type"] == 1


# ================================================================ P3 浅解析补全
class TestP3ShallowParse:
    def test_voice_attrs(self):
        r = _norm(1, 34, 0, "wxid_friend:\n" + VOICE_XML)
        assert r["extra"]["voice_ms"] == 15891
        assert r["extra"]["voice_format"] == "4"
        assert r["extra"]["aeskey"] == "07a21e6248812304cf383798c1087de9"

    def test_location_attrs(self):
        r = _norm(2, 48, 0, "wxid_friend:\n" + LOCATION_XML)
        assert r["text"] == "北京市海淀区燕园街道颐和园路5号北京大学"
        assert r["extra"]["x"] == pytest.approx(39.990089416503906)
        assert r["extra"]["y"] == pytest.approx(116.3156509399414)
        assert r["extra"]["scale"] == 15

    def test_card_attrs(self):
        r = _norm(3, 42, 0, "wxid_friend:\n" + CARD_XML)
        assert r["text"] == "不爱飞的雕"
        assert r["extra"]["username"].startswith("v3_020b3826")
        assert r["extra"]["alias"] == ""


# ================================================================ P1 quote 扁平化
class TestP1QuoteFlatten:
    def _quote(self, ref_inner):
        esc = (ref_inner.replace("&", "&amp;").replace("<", "&lt;")
               .replace(">", "&gt;").replace('"', "&quot;"))
        return ("<msg><appmsg><type>57</type><title>引用评论</title>"
                "<refermsg><svrid>123</svrid><displayname>主人</displayname>"
                f"<content>{esc}</content><type>49</type></refermsg>"
                "</appmsg></msg>")

    def test_xml_and_newline_ref_flattened(self):
        """ref_content 落库前去 XML/压空白/截 500，extra.ref_is_raw=True。"""
        ref = ('<msg><appmsg appid="" sdkver="0"><title>群聊的聊天记录</title>'
               '<des>主人: 你好\n主人: 再见</des><type>19</type></appmsg></msg>')
        r = _norm(5, 49, 0, "wxid_friend:\n" + self._quote(ref))
        rc = r["extra"]["ref_content"]
        assert r["kind"] == "quote"
        assert r["extra"]["ref_is_raw"] is True
        assert "<" not in rc and ">" not in rc
        assert "\n" not in rc and "\r" not in rc
        assert "群聊的聊天记录" in rc
        assert len(rc) <= 500

    def test_build_content_not_polluted(self):
        """旧契约 content = 'ref_name:ref_content\\n正文'，只能有一个换行。"""
        ref = ('<msg><img aeskey="k" length="1"/></msg>\n第二行')
        r = _norm(6, 49, 0, "wxid_friend:\n" + self._quote(ref))
        content = _build_content("quote", r["text"], r["extra"])
        assert content.count("\n") == 1
        assert "<" not in content
        assert content.startswith("主人:")

    def test_plain_ref_unchanged(self):
        r = _norm(7, 49, 0, "wxid_friend:\n" + self._quote("被引用的消息"))
        assert r["extra"]["ref_content"] == "被引用的消息"
        assert r["extra"]["ref_is_raw"] is False

    def test_long_ref_truncated_after_flatten(self):
        r = _norm(8, 49, 0, "wxid_friend:\n" + self._quote("长" * 600))
        assert len(r["extra"]["ref_content"]) == 500


# ================================================================ 真库抽样
@pytest.fixture(scope="module")
def mirror_conn():
    if not os.path.exists(MIRROR):
        pytest.skip(f"真镜像库不存在: {MIRROR}")
    c = sqlite3.connect(f"file:{MIRROR}?mode=ro", uri=True)
    yield c
    c.close()


class TestRealMirrorSampling:
    """真镜像库只读抽样：修复前后对比（R5 要求）。

    误拆定义（两套口径都给）：
      A. 形态口径：拆出的 sender 不像 wxid/纯数字/含@（旧实现 40 条；
         修复后 26 条是微信号 alias 形态，经 rcontact 校验全部为真发送者，
         不算误拆）；
      B. 真值口径：拆出的 sender 不在 rcontact.username 里或等于群 id
         （旧实现 14 条，全是置顶提示；修复后 0）。
    """

    @staticmethod
    def _old_split(content, talker):
        """修复前 split_sender 逐字复刻（无条件按首个 ':' 拆）。"""
        if talker and talker.endswith("@chatroom") and content:
            i = content.find(":")
            if 0 < i < 40:
                return content[:i], content[i + 1:].lstrip()
        return talker, content

    @staticmethod
    def _shape_ok(s):
        return bool(re.match(r"^wxid_[0-9a-z]+$", s)
                    or re.match(r"^\d{6,}$", s)
                    or ("@" in s and len(s) < 40))

    def test_sampling_report(self, mirror_conn, capsys):
        users = {r[0] for r in mirror_conn.execute(
            "SELECT username FROM rcontact")}
        rows = list(mirror_conn.execute(
            "SELECT msgId,msgSvrId,type,isSend,createTime,talker,content,"
            "imgPath FROM message"))
        group = [r for r in rows if r[5] and r[5].endswith("@chatroom")]

        old_shape_bad = new_shape_bad = new_shape_real = 0
        old_truth_bad = new_truth_bad = 0
        real_prefix = real_hit = 0
        new_unknown = 0
        for mid, sv, t, iss, ct, tk, content, ip in group:
            os_, _ = self._old_split(content, tk)
            if os_ != tk:
                if not self._shape_ok(os_):
                    old_shape_bad += 1
                if os_ not in users or os_ == tk:
                    old_truth_bad += 1
            ns, _, unk = split_sender_ex(content, tk, iss)
            if ns:
                if not self._shape_ok(ns):
                    new_shape_bad += 1
                    if ns in users:      # 形态口径不认、真值是发送者（alias）
                        new_shape_real += 1
                if ns not in users or ns == tk:
                    new_truth_bad += 1
            if unk:
                new_unknown += 1
            if content:
                i = content.find(":")
                if 0 < i < 40:
                    cand = content[:i]
                    if cand in users and cand != tk and iss != 1:
                        real_prefix += 1
                        if ns:
                            real_hit += 1

        # 修复前：形态口径 40 条误拆，真值口径 14 条（全为置顶提示）
        assert old_shape_bad > 0
        assert old_truth_bad > 0
        # 修复后：真值口径 0 误拆；形态口径剩下的全是 rcontact 里的 alias
        assert new_truth_bad == 0
        assert new_shape_real == new_shape_bad
        # 真前缀（rcontact 校验）召回 100%
        assert real_prefix > 0 and real_hit == real_prefix

        # emoji md5 提取率：修复前（旧拆 + md5="..." 正则）vs 修复后
        md5_attr = re.compile(r'md5="([0-9a-fA-F]{32})"')
        emojis = [r for r in rows if (r[2] or 0) & 0xFFFF == 47]
        pre_ok = post_ok = 0
        for mid, sv, t, iss, ct, tk, content, ip in emojis:
            _, body = self._old_split(content, tk)
            if md5_attr.search(body or ""):
                pre_ok += 1
            if normalize_row(mid, sv, t, iss, ct, tk, content,
                             ip)["extra"].get("md5"):
                post_ok += 1
        assert pre_ok < len(emojis)
        assert post_ok == len(emojis)

        # isSend=NULL / isSend=2 计数与归一行为
        nulls = [r for r in rows if r[3] is None]
        twos = [r for r in rows if r[3] == 2]
        assert nulls and twos
        for r in nulls:
            n = normalize_row(*r)
            assert n["is_send"] is None
            assert n["extra"]["is_send_unknown"] is True
        for r in twos:
            n = normalize_row(*r)
            assert n["kind"] == "system"
            assert n["extra"]["sending_sys"] is True

        # 高位 type
        high = [r for r in rows if r[2] is not None and r[2] > 65535]
        assert high
        for r in high[:500]:
            assert normalize_row(*r)["extra"]["raw_type"] == r[2]

        # quote 扁平化：所有解析出的 ref_content 无换行、无 XML 结构残留
        # （数学/技术正文里合法的 '<'、'>' 比较符不算残留）
        quotes = [r for r in rows if (r[2] or 0) & 0xFFFF == 49
                  and r[6] and "<type>57</type>" in r[6]]
        parsed = raw_marked = 0
        for r in quotes:
            n = normalize_row(*r)
            if n["kind"] != "quote":
                continue
            rc = n["extra"].get("ref_content", "")
            assert "\n" not in rc and "\r" not in rc
            assert not rc.lstrip().startswith("<")
            assert "</" not in rc and "<msg" not in rc and "<appmsg" not in rc
            assert "]]>" not in rc
            parsed += 1
            raw_marked += 1 if n["extra"].get("ref_is_raw") else 0
        assert parsed > 0

        with capsys.disabled():
            print("\n[R5 真库抽样] 行数=%d 群行=%d" % (len(rows), len(group)))
            print("  split_sender 误拆(形态口径): 前=%d 后=%d(均为 alias 真发送者)"
                  % (old_shape_bad, new_shape_bad))
            print("  split_sender 误拆(真值口径): 前=%d 后=%d" %
                  (old_truth_bad, new_truth_bad))
            print("  真前缀召回: %d/%d = %.4f%%" %
                  (real_hit, real_prefix, 100.0 * real_hit / real_prefix))
            print("  sender_unknown(修复后): %d" % new_unknown)
            print("  emoji md5 提取率: 前=%d/%d(%.2f%%) 后=%d/%d(%.2f%%)" %
                  (pre_ok, len(emojis), 100.0 * pre_ok / len(emojis),
                   post_ok, len(emojis), 100.0 * post_ok / len(emojis)))
            print("  isSend=NULL=%d  isSend=2=%d  raw type>65535=%d" %
                  (len(nulls), len(twos), len(high)))
            print("  quote 解析=%d  ref_is_raw=%d" % (parsed, raw_marked))

        if len(rows) == EXPECTED_ROWS:
            assert old_shape_bad == 40
            assert old_truth_bad == 14
            assert new_shape_bad == 26      # 全部为 alias 真发送者
            assert new_unknown == 5484
            assert len(emojis) == 5855 and pre_ok == 5840 and post_ok == 5855
            assert len(nulls) == 10 and len(twos) == 6
            assert len(high) == 13196
            assert len(quotes) == 8942
