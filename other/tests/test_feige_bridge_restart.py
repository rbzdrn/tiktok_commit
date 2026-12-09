# -*- coding: utf-8 -*-
"""飞鸽桥重启回归：停服期间 / 启动窗口内到达的买家消息必须回复。

现场表现：每次重启程序后，买家的第一条消息总是不回复。

根因是启动预热的「一刀切」：
  _worker -> _prime_seen(page) 把**当时屏幕上所有买家气泡**无条件标记为已见，
  本意是避免启动时追发历史。但启动窗口实测是 8~264 秒（见 app.log：
  13:47:08 启动账号 -> 13:51:33 预热完成，足足 264 秒），买家在这段时间里
  发的消息已经渲染在聊天区，于是和几天前的历史一起被当成"已回复"吞掉。

正确做法：把上次运行结束时的渲染快照持久化下来，重启后像普通的轮询周期
一样做增量比对 —— 快照里没有的才是新消息，照常回复；只有**从未运行过**
（或状态已过期）时才退回"全部按历史处理"。
"""
import json

import pytest

from Channel.douyin import feige_bridge as fb
from Channel.douyin.feige_bridge import FeigeBridge


def buyer(text):
    return ("buyer", text)


def me(text):
    return ("me", text)


class FakePage:
    """够用的页面桩：会话列表 / 点击会话 / 读聊天区。"""

    def __init__(self, convs, chats):
        self.convs = list(convs)          # [{title, unread, preview}]
        self.chats = dict(chats)          # title -> [(from, text)]
        self.active = convs[0]["title"] if convs else None

    def evaluate(self, script, *args):
        if script is fb.JS_LIST_CONVS:
            return [dict(c) for c in self.convs]
        if script is fb.JS_CLICK_CONV:
            name = args[0]
            if name in self.chats:
                self.active = name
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
    b._prime_settle_seconds = 0.0   # 预热不必真的等渲染稳定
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


def test_message_arriving_while_down_is_replied_after_restart(bridge):
    """重启后：停服期间买家发的那条必须回复，历史不能重发。"""
    conv = "用户5064311041567"
    # 上次运行结束时看到的最后状态
    bridge._seen[conv] = [buyer("你好"), me("亲，您好呀"), buyer("有货吗"), me("有的")]
    bridge._save_state(force=True)

    # 程序停服期间买家又问了句新的；重启后聊天区渲染出「旧历史 + 这条新的」
    restored = FeigeBridge()
    restored.state_path = bridge.state_path
    restored._prime_settle_seconds = 0.0
    page = FakePage(
        [{"title": conv, "unread": 1, "preview": "包邮吗"}],
        {conv: [
            buyer("你好"), me("亲，您好呀"), buyer("有货吗"), me("有的"),
            buyer("包邮吗"),
        ]},
    )

    restored._prime_seen(page)

    assert _contents(_drain(restored)) == ["包邮吗"]


def test_first_run_still_suppresses_history(bridge):
    """从没运行过（无状态文件）时，历史一律不回，避免刷屏。"""
    conv = "用户5064311041567"
    page = FakePage(
        [{"title": conv, "unread": 0, "preview": ""}],
        {conv: [buyer("你好"), me("亲，您好呀"), buyer("有货吗")]},
    )

    bridge._prime_seen(page)

    assert _contents(_drain(bridge)) == []


def test_state_round_trip(bridge):
    """快照写盘再读回，必须完全一致（含顺序与重复文本）。"""
    bridge._seen["买家A"] = [buyer("在吗"), buyer("在吗"), me("在的")]
    bridge._save_state(force=True)

    other = FeigeBridge()
    other.state_path = bridge.state_path
    other._load_state()

    assert other._seen["买家A"] == [buyer("在吗"), buyer("在吗"), me("在的")]


def test_stale_state_falls_back_to_first_run(bridge):
    """状态文件过期（默认超过 24 小时）按首次运行处理，不追发陈旧消息。"""
    conv = "用户5064311041567"
    bridge._seen[conv] = [buyer("几天前的问题")]
    bridge._save_state(force=True)

    # 手工把时间戳改老
    data = json.loads(bridge.state_path.read_text(encoding="utf-8"))
    data["saved_at"] = data["saved_at"] - 25 * 3600
    bridge.state_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    restored = FeigeBridge()
    restored.state_path = bridge.state_path
    restored._prime_settle_seconds = 0.0
    restored._load_state()
    assert restored._seen == {}

    page = FakePage(
        [{"title": conv, "unread": 0, "preview": ""}],
        {conv: [buyer("几天前的问题"), me("几天前的回复")]},
    )
    restored._prime_seen(page)
    assert _contents(_drain(restored)) == []


def test_new_conversation_started_while_down_is_replied(bridge):
    """重启期间买家用新会话发来的消息也要回复（快照里没有这个会话）。"""
    bridge._seen["老买家"] = [buyer("你好"), me("您好")]
    bridge._save_state(force=True)

    restored = FeigeBridge()
    restored.state_path = bridge.state_path
    restored._prime_settle_seconds = 0.0
    page = FakePage(
        [
            {"title": "老买家", "unread": 0, "preview": ""},
            {"title": "新买家", "unread": 1, "preview": "在吗"},
        ],
        {
            "老买家": [buyer("你好"), me("您好")],
            "新买家": [buyer("在吗"), buyer("有货吗")],
        },
    )

    restored._prime_seen(page)

    assert sorted(_contents(_drain(restored))) == ["在吗", "有货吗"]


def test_empty_seen_never_overwrites_good_state(bridge):
    """没预热成功就退出（如未登录）时，不能把有效快照覆盖成空。"""
    bridge._seen["买家A"] = [buyer("你好")]
    bridge._save_state(force=True)

    good = bridge.state_path.read_text(encoding="utf-8")
    assert "买家A" in good

    # 模拟：启动后没进入工作台就退出，_seen 仍是空的
    blank = FeigeBridge()
    blank.state_path = bridge.state_path
    blank._save_state(force=True)

    assert bridge.state_path.read_text(encoding="utf-8") == good


def test_corrupt_state_is_ignored(bridge):
    """状态文件损坏不能让启动失败，退回首次运行。"""
    bridge.state_path.write_text("{not json", encoding="utf-8")
    bridge._load_state()
    assert bridge._seen == {}
    assert bridge._restored_state is False
