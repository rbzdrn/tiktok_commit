# -*- coding: utf-8 -*-
"""发送层。dry_run 只上屏不发送；live 真的往抖音输入框打字。

关键约束（需求分析 V1 的 M3 风险项）：
发出去必须回读确认。抖音的发送按钮点了不代表发出去了（限频、敏感词、掉线都可能静默失败），
所以 send() 的返回值有三种：sent / send_failed / send_unverified。
send_unverified 不重试——重试可能造成重复发言，比没发出去更难看。
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from .config import SendConfig

# 抖音直播间输入框的几个候选选择器（页面改版时往下补）
SEL_INPUT = [
    "css:[contenteditable='true']",
    "css:textarea",
    "css:[class*='webcast-chatroom___input']",
    "css:[data-e2e='chat-input']",
]
SEL_SEND_BTN = [
    "css:[class*='webcast-chatroom___send']",
    "css:button",
]
SEL_CHAT_LIST = "css:[class*='webcast-chatroom___list']"


@dataclass
class SendResult:
    ok: bool
    result: str          # sent / send_failed / send_unverified / skipped
    detail: str = ""
    elapsed_ms: int = 0


class DryRunSender:
    """不上浏览器，只把动作记下来。开发与演示默认走这条。"""

    mode = "dry_run"

    def send(self, text: str, page=None) -> SendResult:
        t0 = time.perf_counter()
        time.sleep(0.02)      # 模拟一点点耗时，让延迟指标不至于全是 0
        ms = int((time.perf_counter() - t0) * 1000)
        return SendResult(True, "sent", "dry_run：仅上屏，未真实发送", ms)


class LiveSender:
    """用监听器同一个页面发送，不另开浏览器。"""

    mode = "live"

    def __init__(self, cfg: SendConfig):
        self.cfg = cfg
        self._sel_input = None
        self._sel_btn = None

    def send(self, text: str, page=None) -> SendResult:
        t0 = time.perf_counter()
        if page is None:
            return SendResult(False, "send_failed", "没有可用的页面对象", 0)

        el = self._find_input(page)
        if el is None:
            return SendResult(False, "send_failed",
                              "找不到弹幕输入框（选择器全未命中）", self._ms(t0))

        try:
            el.click()
            time.sleep(0.1)
            # 先清空，避免残留
            try:
                el.clear()
            except Exception:
                pass
            el.input(text)
            time.sleep(0.15)

            btn = self._find_btn(page)
            if btn is not None:
                btn.click()
            else:
                from DrissionPage.common import Keys
                el.input(Keys.ENTER)

            # ---- 回读确认
            seen = self._verify(page, text)
            ms = self._ms(t0)
            if seen:
                return SendResult(True, "sent", "回读确认成功", ms)
            return SendResult(False, "send_unverified",
                              f"{self.cfg.verify_timeout}s 内未在弹幕区回读到自己的消息", ms)
        except Exception as e:
            return SendResult(False, "send_failed", f"{type(e).__name__}: {e}", self._ms(t0))

    # ----------------

    def _find_input(self, page):
        if self._sel_input:
            try:
                el = page.ele(self._sel_input, timeout=0.5)
                if el:
                    return el
            except Exception:
                self._sel_input = None
        for sel in SEL_INPUT:
            try:
                el = page.ele(sel, timeout=0.5)
                if el:
                    self._sel_input = sel
                    return el
            except Exception:
                continue
        return None

    def _find_btn(self, page):
        for sel in SEL_SEND_BTN:
            try:
                el = page.ele(sel, timeout=0.3)
                if el and el.states.is_enabled:
                    return el
            except Exception:
                continue
        return None

    def _verify(self, page, text: str) -> bool:
        """在弹幕列表里找自己刚发的那句话。"""
        deadline = time.time() + self.cfg.verify_timeout
        probe = text.replace(" ", "")[:12]
        while time.time() < deadline:
            time.sleep(self.cfg.verify_delay / 3)
            try:
                box = page.ele(SEL_CHAT_LIST, timeout=0.3)
                if not box:
                    continue
                tail = box.text or ""
                if probe and probe in tail.replace(" ", ""):
                    return True
            except Exception:
                continue
        return False

    @staticmethod
    def _ms(t0: float) -> int:
        return int((time.perf_counter() - t0) * 1000)


def make_sender(cfg: SendConfig):
    return LiveSender(cfg) if cfg.mode == "live" else DryRunSender()
