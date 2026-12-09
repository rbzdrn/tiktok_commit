"""拼多多商家后台窗口（进程内线程，随自动回复服务启动/停止）。

与抖音飞鸽桥保持一致：由渠道生命周期拉起浏览器，不再使用独立子进程。
这里只负责打开商家后台客服工作台供观察，消息收发仍走 WebSocket。
"""
from __future__ import annotations

import asyncio
import threading

from utils.logger_loguru import get_logger

CHAT_URL = "https://mms.pinduoduo.com/chat-merchant/index.html"


class PddBackendWindow:
    """在独立线程里用 Playwright 打开拼多多后台，stop() 时关闭浏览器窗口。"""

    def __init__(self, account: dict, headless: bool = False) -> None:
        self.account = account
        self.headless = headless
        self.logger = get_logger("PddBackendWindow")
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._thread_main, name="pdd-backend-window", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)

    def _thread_main(self) -> None:
        try:
            asyncio.run(self._run())
        except Exception as e:
            self.logger.warning(f"拼多多后台窗口退出: error_type={type(e).__name__}")

    async def _run(self) -> None:
        from playwright.async_api import async_playwright

        from Channel.pinduoduo.pdd_login import PDDLogin

        shop_id = self.account.get("shop_id")
        user_id = self.account.get("user_id")
        profile_scope = f"pinduoduo:{shop_id}:{user_id}"
        login = PDDLogin(
            name=self.account.get("username") or "",
            password=self.account.get("password") or "",
            profile_scope=profile_scope,
        )

        async with async_playwright() as pw:
            user_data_dir = str(login._profile_dir(profile_scope))
            context = await login._launch_context(pw, user_data_dir, headless=self.headless)
            page = context.pages[0] if context.pages else await context.new_page()
            try:
                await page.goto(CHAT_URL, wait_until="domcontentloaded", timeout=90000)
            except Exception:
                # 登录页或网络慢时保持窗口，由用户手动完成登录
                pass
            self.logger.info(f"拼多多商家后台已打开: {shop_id}-{user_id}")

            try:
                while not self._stop.is_set():
                    if page.is_closed():
                        break
                    await asyncio.sleep(1.0)
            finally:
                try:
                    await context.close()
                except Exception:
                    pass
                self.logger.info(f"拼多多商家后台已关闭: {shop_id}-{user_id}")
