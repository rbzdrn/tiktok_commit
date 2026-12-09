# -*- coding: utf-8 -*-
"""抖音转人工「观察模式」回归：探测客服列表，但绝不改变现有回复行为。

背景：keyword_handler.handle() 的判定是

    if cs_list and isinstance(cs_list, dict):
        if available_cs: <转接>
        else: <回复"抱歉，当前没有其他客服在线，请您稍后再试。">

而抖音的 transfer_to_cs 现在必然失败（转接协议未逆向）。所以一旦
DouyinSender.get_cs_list 返回真实 dict，转人工关键词命中后就会出现
"转接失败"或"错误地告诉买家没有客服在线"，并让 return False 落到 AI。

因此本阶段它必须**恒返回 None**：真实查询只用来打日志。
这些测试守在"能力探测"和"行为变更"之间的边界上。
"""
from unittest import mock

from bridge.context import ChannelType
from bridge.sender import DouyinSender, get_sender


def _fake_send_message(cs_list):
    """构造一个返回指定客服列表的 SendMessage 替身。"""
    api = mock.MagicMock()
    api.getAssignCsList.return_value = cs_list
    return mock.MagicMock(return_value=api)


def test_get_cs_list_always_returns_none_even_with_online_agents():
    """真实查到在线客服时也必须返回 None，否则会触发转接/错误提示。"""
    fake = _fake_send_message({
        "cs_shop_111": {"username": "小美"},
        "cs_shop_222": {"username": "小刚"},
    })
    with mock.patch(
        "Channel.douyin.utils.API.send_message.SendMessage", fake
    ):
        result = DouyinSender().get_cs_list("shop", "user")

    assert result is None


def test_get_cs_list_returns_none_when_api_fails():
    """API 抛异常时同样返回 None，且不能把异常抛给调用方。"""
    fake = mock.MagicMock()
    fake.return_value.getAssignCsList.side_effect = RuntimeError("boom")
    with mock.patch(
        "Channel.douyin.utils.API.send_message.SendMessage", fake
    ):
        result = DouyinSender().get_cs_list("shop", "user")

    assert result is None


def _probe_args(logger):
    """取出 info 调用的实参。loguru 只吃插值后的字符串，没有 %d/%s 位参。"""
    return [call.args for call in logger.info.call_args_list]


def _probe_text(logger):
    """把 info 调用的消息拼成一个字符串，便于断言。"""
    return " | ".join(str(call.args[0]) for call in logger.info.call_args_list)


def test_probe_counts_only_other_agents():
    """探测日志要区分「真实在线客服」与「兜底造出来的自己」。"""
    # 兜底路径：列表里只有一个 cs_shop_user，与 my_cs_uid 相同
    fake = _fake_send_message({"cs_shop_user": {"username": "当前客服"}})
    with mock.patch(
        "Channel.douyin.utils.API.send_message.SendMessage", fake
    ), mock.patch("bridge.sender._logger") as logger:
        DouyinSender().get_cs_list("shop", "user")

    text = _probe_text(logger)
    assert "不含自己）0 个" in text, _probe_args(logger)
    assert "原始条目=1" in text, _probe_args(logger)


def test_probe_reports_other_agents():
    """确实有别的客服在线时，日志要报出数量与名字。"""
    fake = _fake_send_message({
        "cs_shop_user": {"username": "当前客服"},
        "cs_shop_999": {"username": "小美"},
    })
    with mock.patch(
        "Channel.douyin.utils.API.send_message.SendMessage", fake
    ), mock.patch("bridge.sender._logger") as logger:
        DouyinSender().get_cs_list("shop", "user")

    text = _probe_text(logger)
    assert "不含自己）1 个" in text, _probe_args(logger)
    assert "小美" in text, _probe_args(logger)


def test_probe_logs_contain_no_format_placeholders():
    """日志是 loguru，绝不能把 %d/%s 原样打进日志。"""
    fake = _fake_send_message({"cs_shop_user": {"username": "当前客服"}})
    with mock.patch(
        "Channel.douyin.utils.API.send_message.SendMessage", fake
    ), mock.patch("bridge.sender._logger") as logger:
        DouyinSender().get_cs_list("shop", "user")

    text = _probe_text(logger)
    assert "%d" not in text and "%s" not in text, text


def test_registry_still_routes_douyin_to_douyin_sender():
    """注册表不能被这次改动影响。"""
    assert isinstance(get_sender(ChannelType.DOUYIN), DouyinSender)
