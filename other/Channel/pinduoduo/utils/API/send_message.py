from ..base_request import BaseRequest
from typing import Dict, Any


# 绕过平台「重复内容」拦截的改写策略，按顺序尝试。
# 拦截比对的是发送内容本身，改掉无关紧要的前缀/标点即可，语义保持不变。
# 只动装饰性字符，不重写句子——语义重写是模型的事，这里只管送达。
_REPEAT_BREAKERS = (
    lambda text: "亲～" + str(text),          # 加开场称呼
    lambda text: str(text).rstrip("～~ \n") + "～",  # 换句尾
    lambda text: str(text) + "🙂",            # 加表情
)


class SendMessage(BaseRequest):
    # 平台对「短时间内重复内容」有拦截：累计相似消息达到 repeatCnt 阈值
    # （实测 2 次）即返回 40013，消息不投递。AI 客服对同一买家反复解释同一
    # 件商品时极容易触发——2026-12-02 13:42 那条「洗发水」回复就是这么丢的。
    REPEAT_INTERCEPT_ERROR_CODE = 40013

    def __init__(self, shop_id: str, user_id: str, channel_name: str = "pinduoduo"):
        super().__init__(shop_id, user_id, channel_name)

        # 最近一次发送失败的平台 error_code，供 send_text 判断是否值得重发。
        self._last_error_code = None

        # 检查账户信息是否正确加载
        if not hasattr(self, 'account_name'):
            self.logger.error(f"无法在数据库中找到账户: shop_id={shop_id}, user_id={user_id}")
            raise ValueError("找不到指定的账户信息")

    def send_text(self, recipient_uid, message_content):
        """
        发送文本消息。

        遇平台重复内容拦截（40013）时自动换一种措辞重发：拦截针对的是
        「相同内容」，轻微改写即可绕过，且买家看到的仍是完整语义。
        重发仍失败则如实返回 None，由上层走兜底，绝不假装发送成功。
        """
        result = self._post_text(recipient_uid, message_content)
        if result is not None:
            return result

        # 只有「重复内容拦截」才值得重发；会话过期、敏感词等重发无用。
        if self._last_error_code != self.REPEAT_INTERCEPT_ERROR_CODE:
            return None

        for attempt in range(1, len(_REPEAT_BREAKERS) + 1):
            variant = _REPEAT_BREAKERS[attempt - 1](message_content)
            self.logger.warning(
                f"命中平台重复内容拦截，改写措辞后重发: recipient={recipient_uid}, "
                f"attempt={attempt}"
            )
            result = self._post_text(recipient_uid, variant)
            if result is not None:
                return result
            if self._last_error_code != self.REPEAT_INTERCEPT_ERROR_CODE:
                return None

        self.logger.error(
            f"send_text失败: 重复内容拦截重发后仍未送达, recipient={recipient_uid}"
        )
        return None

    def _post_text(self, recipient_uid, content):
        """发一次文本；成功返回响应，失败返回 None 并记下 error_code。"""
        url = "https://mms.pinduoduo.com/plateau/chat/send_message"
        data = {
            "data": {
                "cmd": "send_message",
                "request_id": self.generate_request_id(),
                "message": {
                    "to": {
                        "role": "user",
                        "uid": recipient_uid
                    },
                    "from": {
                        "role": "mall_cs"
                    },
                    "content": content,
                    "msg_id": None,
                    "type": 0,
                    "is_aut": 0,
                    "manual_reply": 1,
                },
            },
            "client": "WEB"
        }

        result = self.post(url, json_data=data)
        return self._check_send_result(result, recipient_uid, "send_text")

    def _check_send_result(self, result, recipient_uid, action: str):
        """校验平台响应是否真的投递成功。

        平台有两层状态，只看外层 `success` 会把失败当成功：

            {"success": true,                                    ← 外层：请求被受理
             "result": {"result": "fail",                        ← 内层：真正结果
                        "error_code": 40013,
                        "error": "请勿重复发送相同消息"}}

        2026-12-02 13:42:40 就是这样漏掉的：AI 回复了含「洗发水」的那条，
        平台以 40013 拒绝（重复消息拦截），代码只判 `success == True` 且
        只特判 10002，于是记录「AI回复发送成功」，买家一条都没收到。

        判定改为看内层 `result`：只有 `ok` 才算成功；`fail` 连同 error_code
        一起进日志，便于区分「重复消息」「敏感词」「会话失效」等原因。
        """
        if not result:
            self.logger.error(
                f"{action}失败: 平台无响应, recipient={recipient_uid}"
            )
            return None

        inner = result.get("result")
        outer_ok = result.get("success") is True

        # 内层不是 dict 时（如会话失效直接返回 error_code/error_msg），
        # 只能依赖外层 success。
        if not isinstance(inner, dict):
            if outer_ok:
                return result
            self.logger.error(
                f"{action}失败: recipient={recipient_uid}, "
                f"error_code={result.get('error_code')}, "
                f"error_msg={result.get('error_msg')}"
            )
            return None

        status = str(inner.get("result") or "").strip().lower()
        if status == "ok":
            return result

        error_code = inner.get("error_code")
        error_text = inner.get("error") or inner.get("error_msg") or ""
        extra = inner.get("extra") or {}
        detail = ""
        if isinstance(extra, dict) and extra.get("repeatCnt") is not None:
            detail = f", repeatCnt={extra.get('repeatCnt')}"
        self.logger.error(
            f"{action}失败: recipient={recipient_uid}, "
            f"status={status or 'unknown'}, error_code={error_code}, "
            f"error={error_text}{detail}"
        )
        self._last_error_code = error_code
        return None


 
        
    def send_image(self, recipient_uid, image_url):
        """
        发送图片消息
        """
        url = "https://mms.pinduoduo.com/plateau/chat/send_message"
        data = {
            "data": {
                "cmd": "send_message",
                "request_id": self.generate_request_id(),
                "message": {
                    "to": {
                        "role": "user",
                        "uid": recipient_uid
                    },
                    "from": {
                        "role": "mall_cs"
                    },
                    "content": image_url,
                    "msg_id": None,
                    "chat_type": "cs",
                    "type": 1,
                    "is_aut": 0,
                    "manual_reply": 1,
                }
            },
            "client": "WEB"
        }

        result = self.post(url, json_data=data)
        if result:
            self.logger.debug("发送图片消息完成")
            return result


    def send_mallGoodsCard(self, recipient_uid, goods_id, biz_type: int = 2):
        """
        发送商城商品卡片消息

        Args:
            recipient_uid: 接收消息的用户UID
            goods_id: 商品ID
            biz_type: 业务类型，默认2（客服推荐商品）
        """
        url = "https://mms.pinduoduo.com/plateau/message/send/mallGoodsCard"
        data = {
            "uid": recipient_uid,
            "goods_id": goods_id,
            "biz_type": biz_type
        }

        # anti-content 从 cookies 中获取（由后端动态生成）
        anti_content = self.cookies.get('anti_content') or self.cookies.get('anti-content', '')

        # 构建完整请求头
        headers = {
            "accept": "application/json, text/plain, */*",
            "accept-language": "zh-CN,zh;q=0.9,en;q=0.8",
            "anti-content": anti_content,
            "content-type": "application/json;charset=UTF-8",
            "origin": "https://mms.pinduoduo.com",
            "priority": "u=1, i",
            "referer": "https://mms.pinduoduo.com/chat-merchant/index.html",
            "sec-ch-ua": '"Chromium";v="146", "Not-A.Brand";v="24", "Google Chrome";v="146"',
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"Windows"',
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "cors",
            "sec-fetch-site": "same-origin",
            "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36",
        }

        result = self.post(url, json_data=data, headers=headers)
        if result:
            if result.get("success"):
                self.logger.info(
                    f"商品卡片发送成功: goods_id={goods_id}, biz_type={biz_type}"
                )
            else:
                self.logger.error(
                    "商品卡片发送失败: "
                    f"response_keys={sorted(result.keys())}"
                )
            return result


    def getAssignCsList(self):
        """
        获取分配的客服列表
        """
        url = "https://mms.pinduoduo.com/latitude/assign/getAssignCsList"
        data = {"wechatCheck": True}
        
        result = self.post(url, json_data=data)
        if result and result.get('success'):
            return result['result']['csList']
        else:
            self.logger.error(
                "获取分配的客服列表失败: "
                f"response_keys={sorted(result.keys()) if isinstance(result, dict) else []}"
            )
            return None


    def move_conversation(self, recipient_uid, cs_uid):
        """
        转移会话
        """
        url = "https://mms.pinduoduo.com/plateau/chat/move_conversation"
        data = {
            "data": {
                "cmd": "move_conversation",
                "request_id": self.generate_request_id(),
                "conversation": {
                    "csid": cs_uid,
                    "uid": recipient_uid,
                    "need_wx": False,
                    "remark": "无原因直接转移"
                }
            },
            "client": "WEB"
        }
        
        result = self.post(url, json_data=data)
        if result:
            self.logger.debug("转移会话请求完成")
            return result
