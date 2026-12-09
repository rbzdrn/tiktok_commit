"""回复发送抽象层。

Message/Agent 层通过本模块获取发送器，避免直接 import 具体渠道（如拼多多），
使处理器链与工具保持渠道无关。新增渠道时实现 ReplySender 并在 _SENDERS 注册。

各发送方法均为同步阻塞调用（HTTP），调用方应在工作线程中执行
（如 asyncio.to_thread）以避免阻塞事件循环。
"""
from __future__ import annotations

from typing import Any, Optional

from bridge.context import ChannelType
from utils.logger_loguru import get_logger

_logger = get_logger()


def _focus_pdd_conversation(recipient_uid, text) -> None:
    """回复发送成功后，让拼多多后台页面切到该买家会话（仅浏览器桥模式生效）。

    界面同步失败不影响发送结果，因此这里吞掉异常只记日志。
    """
    try:
        from Channel.pinduoduo.pdd_bridge import PddBridge

        PddBridge.instance().focus_conversation(str(recipient_uid), str(text or ""))
    except Exception as exc:
        _logger.debug(f"切换拼多多会话失败: error_type={type(exc).__name__}")


class ReplySender:
    """回复发送器抽象基类（传输层）。"""

    def send_text(self, shop_id, user_id, recipient_uid, text: str) -> Any:
        raise NotImplementedError

    def send_image(self, shop_id, user_id, recipient_uid, image_url: str) -> Any:
        raise NotImplementedError

    def send_product_card(self, shop_id, user_id, recipient_uid, goods_id, biz_type: int = 2) -> Any:
        raise NotImplementedError

    def get_cs_list(self, shop_id, user_id) -> Optional[dict]:
        raise NotImplementedError

    def transfer_to_cs(self, shop_id, user_id, recipient_uid, cs_uid) -> Any:
        raise NotImplementedError


class PinduoduoSender(ReplySender):
    """拼多多发送器，封装现有 SendMessage。"""

    def send_text(self, shop_id, user_id, recipient_uid, text):
        from Channel.pinduoduo.utils.API.send_message import SendMessage
        result = SendMessage(str(shop_id), str(user_id)).send_text(recipient_uid, text)
        if result:
            # 方案 B：发送成功后让原生后台页面切到该买家会话，PC 端才能看到这条回复
            _focus_pdd_conversation(recipient_uid, text)
        return result

    def send_image(self, shop_id, user_id, recipient_uid, image_url):
        from Channel.pinduoduo.utils.API.send_message import SendMessage
        return SendMessage(str(shop_id), str(user_id)).send_image(recipient_uid, image_url)

    def send_product_card(self, shop_id, user_id, recipient_uid, goods_id, biz_type=2):
        from Channel.pinduoduo.utils.API.send_message import SendMessage
        return SendMessage(str(shop_id), str(user_id)).send_mallGoodsCard(recipient_uid, goods_id, biz_type)

    def get_cs_list(self, shop_id, user_id):
        from Channel.pinduoduo.utils.API.send_message import SendMessage
        return SendMessage(str(shop_id), str(user_id)).getAssignCsList()

    def transfer_to_cs(self, shop_id, user_id, recipient_uid, cs_uid):
        from Channel.pinduoduo.utils.API.send_message import SendMessage
        return SendMessage(str(shop_id), str(user_id)).move_conversation(recipient_uid, cs_uid)


class DouyinSender(ReplySender):
    """抖音发送器，封装 Channel.douyin 的 SendMessage（Pigeon WS 通道）。"""

    def send_text(self, shop_id, user_id, recipient_uid, text):
        from Channel.douyin.utils.API.send_message import SendMessage
        return SendMessage(str(shop_id), str(user_id)).send_text(recipient_uid, text)

    def send_image(self, shop_id, user_id, recipient_uid, image_url):
        from Channel.douyin.utils.API.send_message import SendMessage
        return SendMessage(str(shop_id), str(user_id)).send_image(recipient_uid, image_url)

    def send_product_card(self, shop_id, user_id, recipient_uid, goods_id, biz_type=2):
        from Channel.douyin.utils.API.send_message import SendMessage
        return SendMessage(str(shop_id), str(user_id))._degraded_not_implemented("send_product_card")

    def get_cs_list(self, shop_id, user_id):
        """抖音在线客服列表：**观察模式，恒返回 None**。

        这里刻意不返回真实列表。keyword_handler.handle() 的判定是

            if cs_list and isinstance(cs_list, dict):
                if available: <转接>
                else: <回复"没有其他客服在线">

        而抖音的 transfer_to_cs 目前必然返回 success=False（转接协议未逆向），
        所以一旦这里返回 dict，转人工关键词命中后会走进"转接失败"或
        "没有客服在线"分支，再把 return False 交给 AI —— 买家平白多挨一句
        错误提示，AI 回复还会被 Keywords 抢答。这不是本次想要的。

        本步骤只做能力探测：真实调用 API 层已实现的 getAssignCsList()，
        把"查到几个、是真实在线列表还是兜底造出来的"打进日志，供判断
        抖音侧转接是否值得继续做。返回 None 保证现有行为一字不变。
        """
        try:
            from Channel.douyin.utils.API.send_message import SendMessage

            api = SendMessage(str(shop_id), str(user_id))
            cs_list = api.getAssignCsList()
            # 兜底路径会用构造入参造一个 cs_{shop}_{user}，它与 my_cs_uid
            # 完全相同，过滤后必然"无可用客服"。不打标记就会被误读成
            # "确实没有客服在线"，从而得出错误结论。
            self_uid = f"cs_{shop_id}_{user_id}"
            others = [uid for uid in (cs_list or {}) if uid != self_uid]
            names = [
                (cs_list or {}).get(uid, {}).get("username") or "?"
                for uid in others
            ]
            # 注意：_logger 是 loguru，只认 {} 风格，不认 %s/%d，
            # 用 % 占位符会把 %d 原样打进日志（等于白打）。
            if others:
                _logger.info(
                    f"【转接探测】抖音在线客服（不含自己）{len(others)} 个: "
                    f"{'、'.join(names)}; shop={shop_id}"
                )
            else:
                _logger.info(
                    f"【转接探测】抖音在线客服（不含自己）0 个; shop={shop_id}, "
                    f"原始条目={len(cs_list or {})}; "
                    f"若原始条目恰好只有自己，说明是兜底构造而非真实在线列表"
                )
        except Exception as exc:
            _logger.warning(
                f"【转接探测】抖音客服列表查询失败: "
                f"error_type={type(exc).__name__}"
            )
        # 观察模式：始终返回 None，绝不改变转人工的现有行为
        return None

    def transfer_to_cs(self, shop_id, user_id, recipient_uid, cs_uid):
        from Channel.douyin.utils.API.send_message import SendMessage
        return SendMessage(str(shop_id), str(user_id)).move_conversation(recipient_uid, cs_uid)


# 渠道 -> 发送器 注册表
_SENDERS = {
    ChannelType.PINDUODUO: PinduoduoSender(),
    ChannelType.DOUYIN: DouyinSender(),
}


def get_sender(channel_type=None) -> Optional[ReplySender]:
    """获取指定渠道的发送器。

    channel_type 为 None 或未注册时，回退到拼多多发送器（历史默认渠道）。
    """
    if channel_type is not None:
        ct = channel_type if isinstance(channel_type, ChannelType) else ChannelType(str(channel_type))
        if ct in _SENDERS:
            return _SENDERS[ct]
    return _SENDERS.get(ChannelType.PINDUODUO)
