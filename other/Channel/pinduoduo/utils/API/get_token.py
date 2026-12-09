from ..base_request import BaseRequest


class GetToken(BaseRequest):
    def __init__(self, shop_id, user_id, channel_name="pinduoduo"):
        super().__init__(shop_id, user_id, channel_name)

    def get_token(self):
        """
        根据提供的店铺名获取对应的token
        Returns:
            str: 成功返回token字符串
            None: 获取失败返回None
        """
        url = "https://mms.pinduoduo.com/chats/getToken"
        payload = {'version': '3'}

        result = self.post(url, data=payload)

        if result:
            # 处理响应
            if 'token' in result:
                return result['token']
            inner = result.get('result')
            if isinstance(inner, dict) and 'token' in inner:
                return inner['token']
            # 业务失败场景：result 为 False/字符串而非 dict，例如店铺未开通聊天
            # （"聊天默认关闭，当您上传的第一个商品成功通过审核之后，聊天将自动开启"）
            reason = result.get('reason') or result.get('error_msg')
            self.logger.error(
                f"账号 {self.account_name} 无法从响应中获取token; "
                f"reason={reason}; response_keys={sorted(result.keys())}"
            )

        return None



