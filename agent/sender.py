# -*- coding: utf-8 -*-
"""发送层。三种模式：

  shadow   生成话术但**不发送**，只落审计。审核期只读运行用（V2 的 P1 主模式）
  dry_run  假装发送、只上屏。开发调试用
  live     真的往输入框打字（P2）

关键约束（需求分析 V1 的 M3 风险项）：
发出去必须回读确认。发送按钮点了不代表发出去了（限频、敏感词、掉线都可能静默失败），
所以 send() 的返回值有三种：sent / send_failed / send_unverified。
send_unverified 不重试——重试可能造成重复发言，比没发出去更难看。
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from .config import SendConfig

# 各平台直播间输入框的候选选择器（页面改版时往下补）
# 快手实测（2026-11）：textarea[placeholder="说点什么吧..."]，
# 父级 .comment-input，祖父级 .chat-actions；发送键是 div.submit-button。
SEL_INPUT = {
    "kuaishou": [
        "css:.comment-input textarea",
        "css:textarea[placeholder*='说点什么']",
        "css:textarea",
        "css:[contenteditable='true']",
    ],
    "douyin": [
        "css:.webcast-chatroom___input-container .zone-container",
        "css:div[data-placeholder*='互动']",
        "css:[contenteditable='true']",
        "css:textarea",
        "css:[data-e2e='chat-input']",
    ],
}
SEL_SEND_BTN = {
    "kuaishou": [
        "css:.chat-actions .submit-button",
        "css:.submit-button",
    ],
    "douyin": [
        "css:[class*='webcast-chatroom___send']",
    ],
}
SEL_CHAT_LIST = {
    "kuaishou": "css:.chat-history",
    "douyin": "css:[class*='webcast-chatroom___list']",
}


@dataclass
class SendResult:
    ok: bool
    result: str          # sent / shadowed / send_failed / send_unverified / skipped
    detail: str = ""
    elapsed_ms: int = 0


class ShadowSender:
    """审核期的只读模式：话术照常生成、照常过风控、照常落审计，就是不往页面打字。

    为什么不拿 dry_run 顶：dry_run 的语义是「假装发出去了」，它返回 sent，
    会把 answered 撑起来。审核期要的是诚实——话术质量可以评估，但「发没发出去」
    是事实，不能含糊。所以 shadow 返回 shadowed，看板上「拟应答」有数、「实发」是 0。
    """

    mode = "shadow"

    def send(self, text: str, page=None) -> SendResult:
        return SendResult(False, "shadowed", "shadow 模式：只生成不发送", 0)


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

    def __init__(self, cfg: SendConfig, platform: str = "kuaishou"):
        self.cfg = cfg
        self.platform = platform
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
            time.sleep(0.03)
            # 先清空，避免残留
            try:
                el.clear()
            except Exception:
                pass
            el.input(text)
            time.sleep(0.03)

            # 优先回车：textarea 原生提交路径，比点 div 稳；按键失败再退回点按钮
            used = ""
            try:
                from DrissionPage.common import Keys
                el.input(Keys.ENTER)
                used = "enter"
            except Exception:
                used = ""
            if not used:
                btn = self._find_btn(page)
                if btn is not None:
                    btn.click()
                    used = "click"

            # ---- 回读确认
            seen = self._verify(page, text)
            ms = self._ms(t0)
            if seen:
                return SendResult(True, "sent", f"回读确认成功（{used}）", ms)
            left = self._input_value(page)
            return SendResult(
                False, "send_unverified",
                f"{self.cfg.verify_timeout}s 内未回读到；方式={used}；输入框残留={bool(left)}",
                ms,
            )
        except Exception as e:
            return SendResult(False, "send_failed", f"{type(e).__name__}: {e}", self._ms(t0))

    # ----------------

    def _find_input(self, page):
        if self._sel_input:
            try:
                el = page.ele(self._sel_input, timeout=0.2)
                if el:
                    return el
            except Exception:
                self._sel_input = None
        for sel in SEL_INPUT.get(self.platform, SEL_INPUT["douyin"]):
            try:
                el = page.ele(sel, timeout=0.5)
                if el:
                    self._sel_input = sel
                    return el
            except Exception:
                continue
        return None

    def _find_btn(self, page):
        for sel in SEL_SEND_BTN.get(self.platform, SEL_SEND_BTN["douyin"]):
            try:
                el = page.ele(sel, timeout=0.3)
                if el and el.states.is_enabled:
                    return el
            except Exception:
                continue
        return None

    def _input_value(self, page) -> str:
        """读输入框当前内容，用来判断回车/点击到底有没有提交成功。"""
        try:
            return page.run_js(
                """const el=document.querySelector('.webcast-chatroom___input-container [contenteditable="true"]')
                || document.querySelector('.comment-input textarea')
                || document.querySelector('textarea');
                if(!el) return '';
                return (el.value!==undefined?el.value:el.innerText)||'';"""
            ) or ""
        except Exception:
            return ""

    def _verify(self, page, text: str) -> bool:
        """在弹幕列表里找自己刚发的那句话。

        改用 JS 直读列表，省掉 ele() 查找的固定开销；找到就立刻返回，
        找不到每 100ms 再看一次。原来的实现每次先 sleep 0.5s 再查，
        即使消息已经上屏也要多等半秒。
        """
        deadline = time.time() + self.cfg.verify_timeout
        probe = text.replace(" ", "")[:12]
        js = (
            "const b=document.querySelector('.chat-history')"
            "||document.querySelector('[class*=\"webcast-chatroom___list\"]');"
            "return b?b.innerText:'';"
        )
        while time.time() < deadline:
            try:
                tail = page.run_js(js) or ""
                if probe and probe in tail.replace(" ", ""):
                    return True
            except Exception:
                pass
            if time.time() >= deadline:
                break
            time.sleep(0.1)
        return False

    @staticmethod
    def _ms(t0: float) -> int:
        return int((time.perf_counter() - t0) * 1000)


def make_sender(cfg: SendConfig, platform: str = "kuaishou"):
    if cfg.mode == "live":
        return LiveSender(cfg, platform=platform)
    if cfg.mode == "shadow":
        return ShadowSender()
    return DryRunSender()
