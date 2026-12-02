# -*- coding: utf-8 -*-
"""主流水线。一条弹幕进来，走完 分类 -> 生成 -> 风控 -> 发送 -> 记账。"""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Callable

from .audit import AuditLog
from .classifier import Classifier, classify_sentiment
from .config import Config
from .generator import Generator
from .metrics import Metrics
from .models import Decision, Intent, Reply
from .risk import RiskEngine
from .sender import make_sender


class AgentCore:
    def __init__(self, cfg: Config, llm=None, sender=None, seed: int | None = None,
                 audit: AuditLog | None = None, max_sends: int = 0):
        self.cfg = cfg
        self.classifier = Classifier(llm=llm,
                                     enable_llm=cfg.llm.enabled and cfg.llm.classify)
        self.generator = Generator(llm=llm, use_llm=cfg.llm.enabled, seed=seed)
        self.risk = RiskEngine(cfg.risk)
        self.sender = sender or make_sender(cfg.send, platform=cfg.platform)
        self.metrics = Metrics()
        self.llm = llm
        self.audit = audit

        self._seq = 0
        self._lock = threading.Lock()
        # 测试用硬上限：达到 max_sends 次「实际尝试发送」后不再碰页面，0 表示不限制。
        # 未回读成功的也算一次——它可能已经发出去了，不能当没发过。
        self.max_sends = int(max_sends or 0)
        self.sent_count = 0
        self.attempt_count = 0
        self._recent_sent: deque = deque(maxlen=50)
        self.page_provider: Callable | None = None   # 由 runner 注入，返回 DrissionPage 的 page
        self.paused = False

    # ---------------------------------------------------------------- 主入口

    def handle_message(self, msg) -> Decision:
        """对外入口。真正干活的是 _process，这里是外面包一层审计落盘。

        为什么要包一层：_process 有 6 个提前 return 的分支，每个都调了
        metrics.add。审计要是也照样在每个分支里手动写一遍，早晚漏一个
        （漏的往往正是「被拦截」这种最需要复盘的分支）。所以统一在出口处
        记一次，只记一次。
        """
        self.metrics.feed_add(msg)
        d = self._process(msg)
        self.metrics.feed_attach(d)
        if self.audit is not None:
            self.audit.write(d)
        return d

    def _process(self, msg) -> Decision:
        """msg: Danmaku（或任何有 nickname/content/kind/epoch_ms/room_id/ts 的对象）。"""
        text = (msg.content or "").strip()
        kind = getattr(msg, "msg_kind", None) or getattr(msg, "kind", "chat")

        # 先让指标层看一眼原始消息（用于「回复后 30 秒内有后续」的判定）
        self.metrics.observe_message(getattr(msg, "nickname", ""), getattr(msg, "epoch_ms", 0))

        with self._lock:
            self._seq += 1
            seq = self._seq

        d = Decision(
            seq=seq,
            ts=getattr(msg, "ts", time.strftime("%H:%M:%S")),
            epoch_ms=getattr(msg, "epoch_ms", int(time.time() * 1000)),
            room_id=str(getattr(msg, "room_id", self.cfg.room_id)),
            nickname=getattr(msg, "nickname", "") or "匿名",
            text=text,
            msg_kind=kind,
            intent=Intent("unknown", 0.0, ""),
            reply=None,
            gate=None,
            sentiment=classify_sentiment(text) if kind == "chat" else "neutral",
        )

        # 自己的发言会经 WS 回流，先排除，否则会自己回自己
        if self._is_self_echo(d.nickname, text):
            d.intent = Intent("unknown", 1.0, "自身发言回流")
            d.send_result = "skipped"
            self.metrics.add(d)
            return d

        # 非聊天消息（进场/点赞/礼物）不进主链路，但进统计
        if kind != "chat":
            d.intent = Intent("social" if kind in ("enter", "like", "gift") else "unknown",
                              1.0, f"非聊天消息（{kind}）")
            d.send_result = "skipped"
            self.metrics.add(d)
            return d

        if self.paused:
            d.intent = Intent("unknown", 0.0, "中控已暂停")
            d.send_result = "skipped"
            self.metrics.add(d)
            return d

        # ---- 1. 分类
        t0 = time.perf_counter()
        intent = self.classifier.classify(text)
        d.lat_classify_ms = int((time.perf_counter() - t0) * 1000)
        d.intent = intent

        # 顺便记录「谁提到了哪个商品」，维护「当前在讲的款」
        try:
            self.generator.note_mention(text)
        except Exception:
            pass

        # 促单信号：上屏提醒主播，同时生成促单话术（是否真发由发送模式决定）
        if intent.label == "order":
            self.metrics.event("warn", "促单节点", f"{d.nickname}: {text}")

        # ---- 1.5 闸 A：意图白名单。先拦再生成，省一次生成，也让看板能说清被谁拦的
        gate_a = self.risk.check_intent(intent)
        if gate_a is not None:
            d.gate = gate_a
            d.send_result = "skipped"
            self.metrics.add(d)
            return d

        # ---- 2. 生成
        t1 = time.perf_counter()
        reply = self.generator.generate(text, intent, d.nickname)
        d.lat_generate_ms = int((time.perf_counter() - t1) * 1000)
        d.reply = reply

        if reply is None or not reply.text:
            d.send_result = "skipped"
            self.metrics.add(d)
            return d

        # ---- 3. 风控（把拟发送文本一起送进去审）
        gate = self.risk.check(text, intent, d.nickname, reply.text)
        d.gate = gate
        if not gate.passed:
            d.send_result = "skipped"
            self.metrics.add(d)
            return d

        final_text = gate.rewritten or reply.text

        # ---- 4. 发送
        if self.max_sends and self.attempt_count >= self.max_sends:
            self.risk.release(d.nickname)
            d.send_result = "skipped"
            self.metrics.event("warn", "已达发送上限",
                               f"max_sends={self.max_sends}，不再发送")
            self.metrics.add(d)
            return d

        page = None
        if self.sender.mode == "live" and self.page_provider:
            try:
                page = self.page_provider()
            except Exception:
                page = None
        t2 = time.perf_counter()
        res = self.sender.send(final_text, page=page)
        d.lat_send_ms = int((time.perf_counter() - t2) * 1000)
        d.sent = res.ok
        d.send_result = res.result

        if res.result != "shadowed":
            self.attempt_count += 1

        if res.ok:
            self.sent_count += 1
            self._recent_sent.append((time.time(), final_text))
            self.risk.commit(d.nickname)
            self.metrics.event("info", "已回复", f"@{d.nickname}：{final_text}")
        elif res.result == "shadowed":
            # shadow：话术合格但没发。令牌还回去，冷却**不还**——审核期就是要
            # 用真实的风控行为来评估，否则跑出来的拟应答率是假的。
            self.risk.release(d.nickname)
            self.metrics.event("info", "拟回复", f"@{d.nickname}：{final_text}")
        else:
            self.risk.release(d.nickname)
            self.metrics.event("alert", "发送失败", f"{res.result}：{res.detail}")

        self.metrics.add(d)
        return d

    # ---------------------------------------------------------------- 控制

    ECHO_WINDOW_SEC = 180.0

    def _is_self_echo(self, nick: str, text: str) -> bool:
        """自己的发言会从 WS 回流：昵称命中，或 3 分钟内发过的原文，都跳过。"""
        me = (self.cfg.self_nickname or "").strip()
        if me and (nick or "").strip() == me:
            return True
        now = time.time()
        while self._recent_sent and now - self._recent_sent[0][0] > self.ECHO_WINDOW_SEC:
            self._recent_sent.popleft()
        return bool(text) and any(s == text for _, s in self._recent_sent)

    def set_paused(self, v: bool) -> None:
        self.paused = bool(v)
        self.metrics.event("warn" if v else "info",
                           "中控已暂停" if v else "中控已恢复")

    def snapshot(self) -> dict:
        return {
            "summary": self.metrics.summary(),
            "summary_5m": self.metrics.summary(window_sec=300),
            "risk": self.risk.snapshot,
            "paused": self.paused,
            "send_mode": self.sender.mode,
            "room_id": self.cfg.room_id,
            "classifier": self.classifier.stats,
            "audit": self.audit.snapshot() if self.audit else {"enabled": False},
        }
