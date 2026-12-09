# 连接管理模块
import asyncio
import websockets
from websockets import exceptions as ws_exceptions
from typing import Optional, Any
from utils.logger_loguru import get_logger


class ConnectionMixin:
    """连接管理 Mixin"""

    base_url: str = "wss://m-ws.pinduoduo.com/"

    async def _connect_with_retry(self, shop_id: str, user_id: str, username: str, on_success: callable, on_failure: callable):
        """带重连机制的WebSocket连接"""
        logger = get_logger("PDDChannel")
        max_attempts = max(1, int(self.reconnect_config.max_attempts))
        # 连续失败次数；一次会话持续超过 60 秒后归零，避免长期运行把额度耗尽
        attempt = 0

        while True:
            if self._stop_event and self._stop_event.is_set():
                logger.info(f"收到停止信号，取消重连: {shop_id}-{username}")
                self.status_manager.update_status(shop_id, user_id, username, ConnectionState.DISCONNECTED)
                return

            if attempt > 0:
                self.status_manager.update_status(shop_id, user_id, username, ConnectionState.RECONNECTING)
                logger.info(f"尝试重连 ({attempt + 1}/{max_attempts}): {shop_id}-{username}")

            started_at = asyncio.get_running_loop().time()
            error_type = None
            try:
                await self._connect_single_attempt(shop_id, user_id, username, on_success, on_failure)

                # init 在收到停止信号时会正常返回，此时不应重连
                if self._stop_event and self._stop_event.is_set():
                    logger.info(f"连接被停止信号中断: {shop_id}-{username}")
                    return

                # 关键：平台侧 1006/掉线会被 init 内部消化后正常返回，
                # 这里必须按「断线」处理，否则连接断了也永远不会重连。
                logger.warning(f"连接会话已结束，准备重连: {shop_id}-{username}")
                if asyncio.get_running_loop().time() - started_at >= 60:
                    attempt = 0

            except Exception as e:
                error_type = type(e).__name__
                if self._stop_event and self._stop_event.is_set():
                    logger.info(f"连接被停止信号中断: {shop_id}-{username}")
                    self.status_manager.update_status(shop_id, user_id, username, ConnectionState.DISCONNECTED)
                    return
                logger.warning(f"连接异常: {shop_id}-{username}, 错误类型: {error_type}")

            if attempt >= max_attempts - 1:
                self.status_manager.update_status(
                    shop_id, user_id, username, ConnectionState.ERROR, error_type or "ConnectionClosed"
                )
                logger.error(
                    f"连接失败，已达到最大重试次数: {shop_id}-{username}, 错误类型: {error_type or 'ConnectionClosed'}"
                )
                on_failure("连接失败，已达到最大重试次数，请检查网络和账号状态")
                return

            delay = min(
                self.reconnect_config.initial_delay * (self.reconnect_config.backoff_factor ** attempt),
                self.reconnect_config.max_delay
            )
            attempt += 1

            logger.warning(f"连接断开，{delay:.1f}秒后重试: {shop_id}-{username}")

            try:
                for _ in range(int(delay * 10)):
                    if self._stop_event and self._stop_event.is_set():
                        logger.info(f"重连延迟被停止信号中断: {shop_id}-{username}")
                        self.status_manager.update_status(shop_id, user_id, username, ConnectionState.DISCONNECTED)
                        return
                    await asyncio.sleep(0.1)
            except (asyncio.CancelledError, RuntimeError):
                logger.info(f"重连延迟被中断或事件循环关闭: {shop_id}-{username}")
                self.status_manager.update_status(shop_id, user_id, username, ConnectionState.DISCONNECTED)
                return

    async def _connect_single_attempt(self, shop_id: str, user_id: str, username: str, on_success: callable, on_failure: callable):
        """单次WebSocket连接尝试"""
        await self.init(shop_id, user_id, username, on_success, on_failure)

    def _is_ws_closed(self, ws: Any) -> bool:
        """检查WebSocket是否已关闭"""
        try:
            closed = getattr(ws, "closed", None)
            if isinstance(closed, bool):
                return closed
            return False
        except Exception:
            return False

    async def _safe_close_websocket(self, ws: Any):
        """安全关闭WebSocket"""
        try:
            close_fn = getattr(ws, "close", None)
            if close_fn:
                result = close_fn()
                if asyncio.iscoroutine(result):
                    await result
        except Exception as e:
            self.logger.debug(
                f"关闭WebSocket失败: error_type={type(e).__name__}"
            )


# 延迟导入避免循环依赖
from core.connection_status import ConnectionState
__all__ = ['ConnectionMixin']
