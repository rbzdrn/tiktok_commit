# -*- coding: utf-8 -*-
"""飞鸽桥首次运行的吞消息回归：有未读的会话不能整段当历史。

现场表现（2026-12-02 11:19）：重启后买家发了「你好」，程序毫无反应。
日志只有一行 `预热会话 用户5064311041567: 已标记 3 条历史消息` ——
走的是"首次运行"的保守分支，把聊天区里所有买家气泡一律当历史吞掉，
其中就包括买家刚刚发来、还在等回复的那条。

部署新版后第一次启动必然没有状态文件，所以这条路径必须自己有能力区分
"历史"与"正在等回复"。平台已经给了信号：会话列表的未读角标 / 等待时长。
未读数 > 0 说明买家此刻就在等，此时至少要把最后一条买家消息派发出去。
"""
import pytest

from Channel.douyin import feige_bridge as fb
from Channel.douyin.feige_bridge import FeigeBridge


def buyer(text):
    return ("buyer", text)


def me(text):
    return ("me", text)


class FakePage:
    def __init__(self, convs, chats):
        self.convs = list(convs)
        self.chats = dict(chats)
        self.active = convs[0]["title"] if convs else None

    def evaluate(self, script, *args):
        if script is fb.JS_LIST_CONVS:
            return [dict(c) for c in self.convs]
        if script is fb.JS_CLICK_CONV:
            if args[0] in self.chats:
                self.active = args[0]
                return True
            return False
        if script is fb.JS_READ_CHAT:
            return [{"from": w, "text": t} for w, t in self.chats.get(self.active, [])]
        if script is fb.JS_ACTIVE_TITLE:
            return self.active
        return None


@pytest.fixture()
def bridge(tmp_path):
    b = FeigeBridge()
    b.state_path = tmp_path / "feige_state.json"
    b._prime_settle_seconds = 0.0
    return b


def _drain(b):
    out = []
    while True:
        try:
            out.append(b._event_q.get_nowait())
        except Exception:
            return out


def _contents(events):
    return [e["content"] for e in events]


def test_first_run_replies_to_waiting_conversation(bridge):
    """首次运行：会话有未读（买家在等）时必须回复最后一条，而不是全当历史。"""
    conv = "用户5064311041567"
    page = FakePage(
        [{"title": conv, "unread": 1, "preview": "你好"}],
        {conv: [buyer("去屑效果怎么样"), buyer("去屑洗发水有哪些"), buyer("你好")]},
    )

    bridge._prime_seen(page)

    assert _contents(_drain(bridge)) == ["你好"]


def test_first_run_ignores_conversation_without_unread(bridge):
    """首次运行：没有未读的会话仍然整段当历史，不能把几天的记录全回一遍。"""
    conv = "老买家"
    page = FakePage(
        [{"title": conv, "unread": 0, "preview": ""}],
        {conv: [buyer("几天前的问题"), me("几天前的回复"), buyer("另一个问题")]},
    )

    bridge._prime_seen(page)

    assert _contents(_drain(bridge)) == []


def test_waiting_conversation_only_emits_last_buyer_message(bridge):
    """未读会话只补最后一条，不把同一会话的历史问题一起刷出去。"""
    conv = "用户5064311041567"
    page = FakePage(
        [{"title": conv, "unread": 3, "preview": "包邮吗"}],
        {conv: [
            buyer("问题一"), me("答一"),
            buyer("问题二"), me("答二"),
            buyer("包邮吗"),
        ]},
    )

    bridge._prime_seen(page)

    assert _contents(_drain(bridge)) == ["包邮吗"]


def test_restored_state_still_wins_over_unread(bridge):
    """有快照时仍按增量判断：未读数存在也不能把已回过的消息再发一遍。"""
    conv = "用户5064311041567"
    bridge._seen[conv] = [buyer("你好"), buyer("包邮吗")]
    bridge._save_state(force=True)

    restored = FeigeBridge()
    restored.state_path = bridge.state_path
    restored._prime_settle_seconds = 0.0
    page = FakePage(
        [{"title": conv, "unread": 2, "preview": "包邮吗"}],
        {conv: [buyer("你好"), buyer("包邮吗")]},
    )

    restored._prime_seen(page)

    assert _contents(_drain(restored)) == []
