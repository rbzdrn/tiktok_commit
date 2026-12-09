# -*- coding: utf-8 -*-
"""飞鸽桥接收去重回归：历史被重新渲染时不得当成新消息再回一遍。

现场表现（2026-12-02 08:50:10）：买家没有发任何新消息，桥在一个轮询周期里
连发 6 条「新买家消息」（hello / 默认发什么快递 / 默认发什么快递？ / hello /
你好 / 有什么洗发水推荐吗），这 6 条全部是此前已经回复过的历史，AI 于是把
6 条已经回过的内容原样再回了一遍。

根因是 _read_and_emit 只做「旧快照末尾 == 新快照开头」的重叠匹配：
飞鸽聊天区是虚拟列表，会话被重新渲染（回到会话、页面重载、历史懒加载补全）
时新快照 = 更早的历史 + 旧快照，旧快照末尾并不出现在新快照开头，重叠为 0，
整段历史就被判成新消息。本测试守这条边界。
"""
import queue

from Channel.douyin.feige_bridge import FeigeBridge, _is_valid_conv_title


def buyer(text):
    return ("buyer", text)


def me(text):
    return ("me", text)


class FakePage:
    """只实现 evaluate(JS_READ_CHAT) 的页面桩。"""

    def __init__(self, snapshot):
        self.snapshot = list(snapshot)

    def evaluate(self, script, *args):
        return [{"from": who, "text": text} for who, text in self.snapshot]


def _bridge():
    """未启动的桥实例：不碰浏览器，只用 _seen / _event_q。"""
    return FeigeBridge()


def _drain(bridge):
    events = []
    while True:
        try:
            events.append(bridge._event_q.get_nowait())
        except queue.Empty:
            return events


def _contents(events):
    return [e["content"] for e in events]


def test_history_reload_does_not_replay_seen_messages():
    """历史整段重新渲染（旧快照末尾不在新快照开头）不得产生事件。"""
    bridge = _bridge()
    bridge._seen["买家A"] = [buyer("hello"), me("您好呀"), buyer("你好"), me("亲，您好")]

    # 页面重新拉了一次消息列表：更早的历史把窗口补全了
    reloaded = [
        buyer("hello"), me("您好呀"),
        buyer("默认发什么快递"), me("中通/圆通"),
        buyer("默认发什么快递？"), me("中通/圆通"),
        buyer("你好"), me("亲，您好"),
    ]
    bridge._read_and_emit(FakePage(reloaded), "买家A")

    assert _contents(_drain(bridge)) == []


def test_appended_message_is_still_emitted():
    """正常追加场景必须照旧产出事件。"""
    bridge = _bridge()
    bridge._seen["买家A"] = [buyer("hello"), me("您好呀")]

    bridge._read_and_emit(
        FakePage([buyer("hello"), me("您好呀"), buyer("包邮吗")]), "买家A"
    )

    assert _contents(_drain(bridge)) == ["包邮吗"]


def test_identical_text_sent_twice_both_emitted():
    """买家连发两条相同文本时不能按「出现次数」吞掉第二条。"""
    bridge = _bridge()
    bridge._seen["买家A"] = [buyer("在吗")]

    bridge._read_and_emit(FakePage([buyer("在吗"), buyer("在吗")]), "买家A")

    assert _contents(_drain(bridge)) == ["在吗"]


def test_reload_without_anchor_does_not_flood_history():
    """锚点消失（整页重载/换会话）时也要避免拿历史刷屏。"""
    bridge = _bridge()
    bridge._seen["买家A"] = [buyer("旧问题"), me("旧回复")]

    # 完全换了一批渲染内容，旧快照一条都对不上
    bridge._read_and_emit(
        FakePage([
            buyer("历史一"), me("历史回复一"),
            buyer("历史二"), me("历史回复二"),
        ]),
        "买家A",
    )

    assert _contents(_drain(bridge)) == []


def test_empty_render_keeps_snapshot_and_emits_nothing():
    """一次读空的渲染不能清掉快照，否则下个周期整段历史会被重发。"""
    bridge = _bridge()
    bridge._seen["买家A"] = [buyer("hello"), me("您好呀")]

    bridge._read_and_emit(FakePage([]), "买家A")
    assert _contents(_drain(bridge)) == []
    assert bridge._seen["买家A"] == [buyer("hello"), me("您好呀")]

    # 聊天区恢复渲染：内容没变，不得产出事件
    bridge._read_and_emit(FakePage([buyer("hello"), me("您好呀")]), "买家A")
    assert _contents(_drain(bridge)) == []


def test_unread_badge_is_not_a_conversation_title():
    """未读角标（title="1"）不能被当成会话名，否则会点错会话并重复回复。"""
    assert _is_valid_conv_title("1") is False
    assert _is_valid_conv_title("2") is False
    assert _is_valid_conv_title("") is False
    assert _is_valid_conv_title("手机号码不能为空") is True
    assert _is_valid_conv_title("用户5064311041567") is True
