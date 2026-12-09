"""拼多多发送结果判定的回归测试。

2026-12-02 13:42 的故障：AI 回复了含「洗发水」的那条，买家没收到，但日志写
「AI回复发送成功」。根因是平台响应有两层，代码只看外层 `success`：

    {"success": true,                                  # 外层：请求被受理
     "result": {"result": "fail",                       # 内层：真实结果
                "error_code": 40013,
                "error": "请勿重复发送相同消息"}}

旧实现只有 `success == True` + 特判 10002，40013 被静默当成成功。这组测试
锁住三点：失败必须判失败、成功不能误判、命中重复拦截要能改写后送达。
"""

import sys
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _sender():
    """构造一个不连数据库、不建 HTTP 连接的 SendMessage 实例。"""
    from Channel.pinduoduo.utils.API.send_message import SendMessage

    sender = object.__new__(SendMessage)
    sender._last_error_code = None
    sender.logger = mock.MagicMock()
    return sender


# 真机抓到的响应，不要改写字段：这组结构就是判定逻辑要吃的输入。
OK_PAYLOAD = {
    "success": True,
    "result": {
        "response": "send_message",
        "request_id": 1796191206045,
        "result": "ok",
        "msg_id": 1796191205870,
        "pre_msg_id": "1796191205372",
        "ts": 1796191206,
    },
}

REPEAT_PAYLOAD = {
    "success": True,
    "result": {
        "response": "send_message",
        "request_id": 1796191179022,
        "result": "fail",
        "error_code": 40013,
        "error": "请勿重复发送相同消息",
        "failure_msg_id": "1796191178847",
        "extra": {
            "sensitive_words_scene": 8,
            "sensitive_words_sub_scene": 0,
            "repeatInterceptorPopupType": 1,
            "repeatCnt": 2,
        },
    },
}

SESSION_EXPIRED_PAYLOAD = {
    "error_code": 43001,
    "success": False,
    "error_msg": "会话已过期",
}


class CheckSendResultTests(unittest.TestCase):
    """两层状态的判定。"""

    def test_ok_result_is_success(self):
        sender = _sender()
        self.assertIsNotNone(sender._check_send_result(OK_PAYLOAD, "u1", "send_text"))

    def test_inner_fail_is_not_success_even_when_outer_success(self):
        """回归 2026-12-02：外层 success=True 但内层 fail，必须判失败。"""
        sender = _sender()
        self.assertIsNone(
            sender._check_send_result(REPEAT_PAYLOAD, "u1", "send_text")
        )
        self.assertEqual(sender._last_error_code, 40013)

    def test_session_expired_is_failure(self):
        sender = _sender()
        self.assertIsNone(
            sender._check_send_result(SESSION_EXPIRED_PAYLOAD, "u1", "send_text")
        )

    def test_none_response_is_failure(self):
        sender = _sender()
        self.assertIsNone(sender._check_send_result(None, "u1", "send_text"))

    def test_failure_is_logged_with_error_code(self):
        """日志要能区分「重复消息」和「会话失效」，否则排查又得抓包。"""
        sender = _sender()
        sender._check_send_result(REPEAT_PAYLOAD, "u1", "send_text")
        logged = " ".join(str(c) for c in sender.logger.error.call_args_list)
        self.assertIn("40013", logged)
        self.assertIn("请勿重复发送相同消息", logged)


class SendTextRetryTests(unittest.TestCase):
    """命中重复拦截时要改写重发，且不能把失败报成成功。"""

    def test_repeat_intercept_retries_with_reworded_text(self):
        sender = _sender()
        calls = []

        def fake_post(recipient_uid, content):
            calls.append(content)
            # 第一次命中重复拦截，第二次成功
            if len(calls) == 1:
                sender._last_error_code = 40013
                return None
            sender._last_error_code = None
            return OK_PAYLOAD

        sender._post_text = fake_post

        result = sender.send_text("u1", "亲，这款49.90哦～")

        self.assertIsNotNone(result)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], "亲，这款49.90哦～")
        self.assertNotEqual(calls[1], calls[0], "重发内容必须改变，否则仍被拦截")

    def test_non_repeat_failure_does_not_retry(self):
        """会话过期重发无用，不该浪费请求。"""
        sender = _sender()
        calls = []

        def fake_post(recipient_uid, content):
            calls.append(content)
            sender._last_error_code = 43001
            return None

        sender._post_text = fake_post
        self.assertIsNone(sender.send_text("u1", "你好"))
        self.assertEqual(len(calls), 1)

    def test_all_retries_failing_returns_none(self):
        """改写也救不回时，必须如实返回失败，让上层走兜底。"""
        sender = _sender()
        calls = []

        def fake_post(recipient_uid, content):
            calls.append(content)
            sender._last_error_code = 40013
            return None

        sender._post_text = fake_post
        self.assertIsNone(sender.send_text("u1", "你好"))
        self.assertGreater(len(calls), 1)

    def test_empty_retry_text_still_returns_none(self):
        sender = _sender()

        def fake_post(recipient_uid, content):
            sender._last_error_code = 40013
            return None

        sender._post_text = fake_post
        self.assertIsNone(sender.send_text("u1", ""))


if __name__ == "__main__":
    unittest.main()
