# -*- coding: utf-8 -*-
"""主流水线。一条弹幕进来，走完 分类 -> 生成 -> 风控 -> 发送 -> 记账。"""

from __future__ import annotations

import re
import threading
import time
from collections import deque
from typing import Callable

from .audit import AuditLog
from .classifier import Classifier, classify_sentiment
from .config import Config
from .generator import Generator
from .kb import looks_like_question
from .metrics import Metrics
from .models import Decision, Intent, Reply
from .risk import RiskEngine
from .sender import make_sender

# 纯模型测试模式只挑「像提问」的弹幕，避免把整场闲聊都喂给模型
_QUESTION_RE = re.compile(
    r"[?？]|吗|呢|怎么|为什么|多少|哪|谁|什么|能不能|是不是|有没有|如何|多久|几个|推荐"
)


def _looks_like_question(text: str) -> bool:
    return bool(_QUESTION_RE.search(text or ""))


class AgentCore:
    def __init__(self, cfg: Config, llm=None, sender=None, seed: int | None = None,
                 audit: AuditLog | None = None, max_sends: int = 0):
        self.cfg = cfg
        self.classifier = Classifier(llm=llm,
                                     enable_llm=cfg.llm.enabled and cfg.llm.classify)
        self.generator = Generator(llm=llm, use_llm=cfg.llm.enabled, seed=seed)
        # 商品上下文按房间绑定：非带货直播间关掉商品知识库和带货话术
        self.commerce = cfg.commerce.is_enabled(cfg.room_id)
        self.generator.set_commerce(self.commerce)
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
        # 测试用：允许机器人账号自己的进场/离开也触发欢迎/送别。
        # 正式直播保持 False，避免机器人自己欢迎自己。
        self.allow_self_events = False

        # 进场欢迎限流状态（见 WelcomeConfig）
        self._welcome_last = 0.0
        self._welcome_users: dict[str, float] = {}
        self._welcome_hour_start = time.time()
        self._welcome_hour_count = 0
        # 离开话术单独计数，避免和进场欢迎互相挤占间隔
        self._leave_last = 0.0
        self._leave_users: dict[str, float] = {}
        self._leave_hour_start = time.time()
        self._leave_hour_count = 0

        # 纯模型测试模式：跳过知识库/模板，只对像提问的聊天弹幕调模型
        self.llm_only = False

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
        if self._is_self_echo(d.nickname, text, kind):
            d.intent = Intent("unknown", 1.0, "自身发言回流")
            d.send_result = "skipped"
            self.metrics.add(d)
            return d

        # 纯模型测试模式只处理聊天弹幕，进场/礼物/点赞都不发
        if self.llm_only and kind != "chat":
            d.intent = Intent("unknown", 1.0, f"纯模型测试：只回聊天（{kind}）")
            d.send_result = "skipped"
            self.metrics.add(d)
            return d

        # 进场/离开单独处理：要发欢迎或送别，其余非聊天消息只进统计
        is_enter = kind == "enter"
        is_leave = kind == "leave"
        if kind != "chat" and not (is_enter or is_leave):
            d.intent = Intent("social" if kind in ("like", "gift") else "unknown",
                              1.0, f"非聊天消息（{kind}）")
            d.send_result = "skipped"
            self.metrics.add(d)
            return d

        if self.paused:
            d.intent = Intent("unknown", 0.0, "中控已暂停")
            d.send_result = "skipped"
            self.metrics.add(d)
            return d

        # 纯模型模式：发送上限已到 / 全局间隔未到时不调模型，避免白花调用费
        if self.llm_only:
            if self.max_sends and self.attempt_count >= self.max_sends:
                d.intent = Intent("unknown", 1.0, "已达发送上限")
                d.send_result = "skipped"
                self.metrics.add(d)
                return d
            if not self.risk.global_bucket.ready():
                d.intent = Intent("unknown", 1.0, "发送间隔未到，跳过生成")
                d.send_result = "skipped"
                self.metrics.add(d)
                return d

        # 进场欢迎限流：热门房间一秒能进好几个人，逐个欢迎会刷屏
        if is_enter:
            blocked = self._welcome_gate(d.nickname)
            if blocked:
                d.intent = Intent("social", 1.0, f"进场欢迎限流：{blocked}")
                d.send_result = "skipped"
                self.metrics.add(d)
                return d
        elif is_leave:
            blocked = self._leave_gate(d.nickname)
            if blocked:
                d.intent = Intent("social", 1.0, f"离开话术限流：{blocked}")
                d.send_result = "skipped"
                self.metrics.add(d)
                return d

        # ---- 1. 分类
        t0 = time.perf_counter()
        intent = self.classifier.classify(text)
        d.lat_classify_ms = int((time.perf_counter() - t0) * 1000)
        d.intent = intent
        if is_enter:
            intent = Intent("social", 1.0, "进场欢迎")
            d.intent = intent
        elif is_leave:
            intent = Intent("social", 1.0, "离开话术")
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
        # 纯模型测试模式不看意图白名单：由「像不像提问」和发送上限来挑样本
        if not self.llm_only:
            gate_a = self.risk.check_intent(intent)
            if gate_a is not None:
                d.gate = gate_a
                d.send_result = "skipped"
                self.metrics.add(d)
                return d

        # ---- 2. 生成
        t1 = time.perf_counter()
        if self.llm_only:
            if not _looks_like_question(text):
                d.intent = Intent("unknown", 1.0, "非提问，不参与抽样")
                d.send_result = "skipped"
                self.metrics.add(d)
                return d
            reply = self.generator.generate_model(text, intent, d.nickname)
        elif is_enter:
            reply = self.generator.welcome(d.nickname)
        elif is_leave:
            reply = self.generator.goodbye(d.nickname)
        else:
            reply = self.generator.generate(text, intent, d.nickname)
        d.lat_generate_ms = int((time.perf_counter() - t1) * 1000)
        d.reply = reply

        if reply is None or not reply.text:
            d.send_result = "skipped"
            self.metrics.add(d)
            return d

        # ---- 3. 风控（把拟发送文本一起送进去审）
        gate = self.risk.check(text, intent, d.nickname, reply.text,
                               skip_intent=self.llm_only)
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
        if not res.ok and res.result != "shadowed":
            print(f"[send] 失败：{res.result} | {res.detail}", flush=True)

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

    def _is_self_echo(self, nick: str, text: str, kind: str = "chat") -> bool:
        """自己的发言会回流：刚发过的原文一定跳过。

        同一账号手动发的“提问”允许继续走回复——没有第二个观众号时，
        这是唯一能实测完整链路的办法；自己的回复是陈述句，会先被上面的
        原文匹配拦掉，不会自己回自己。
        """
        if self.allow_self_events and kind in ("enter", "leave"):
            return False
        now = time.time()
        while self._recent_sent and now - self._recent_sent[0][0] > self.ECHO_WINDOW_SEC:
            self._recent_sent.popleft()
        if bool(text) and any(s == text for _, s in self._recent_sent):
            return True
        me = (self.cfg.self_nickname or "").strip()
        if me and (nick or "").strip() == me:
            return not looks_like_question(text)
        return False

    def set_paused(self, v: bool) -> None:
        self.paused = bool(v)
        self.metrics.event("warn" if v else "info",
                           "中控已暂停" if v else "中控已恢复")

    def set_room(self, room_id: str) -> bool:
        """热切换房间后重新判定商品上下文开关。"""
        self.commerce = self.cfg.commerce.is_enabled(room_id)
        self.generator.set_commerce(self.commerce)
        return self.commerce

    def _welcome_gate(self, nickname: str) -> str | None:
        """进场欢迎限流。返回 None 表示放行，否则返回被拦原因。"""
        w = self.cfg.welcome
        if not w.enabled:
            return "已关闭"

        now = time.time()
        if now - self._welcome_hour_start >= 3600:
            self._welcome_hour_start = now
            self._welcome_hour_count = 0

        if w.hourly_max and self._welcome_hour_count >= w.hourly_max:
            return "本小时已达上限"

        nick = (nickname or "").strip()
        last_user = self._welcome_users.get(nick) if nick else None
        if last_user is not None and now - last_user < w.user_cooldown_sec:
            return "同一用户冷却中"

        if now - self._welcome_last < w.min_interval_sec:
            return "全局间隔未到"

        # 放行即占位：即使后面风控拦截，也不让下一个人立刻补上造成刷屏
        self._welcome_last = now
        self._welcome_hour_count += 1
        if nick:
            self._welcome_users[nick] = now
        return None

    def _leave_gate(self, nickname: str) -> str | None:
        """离开话术限流。复用 welcome 的阈值，但计数独立。"""
        w = self.cfg.welcome
        if not w.enabled:
            return "已关闭"

        now = time.time()
        if now - self._leave_hour_start >= 3600:
            self._leave_hour_start = now
            self._leave_hour_count = 0

        if w.hourly_max and self._leave_hour_count >= w.hourly_max:
            return "本小时已达上限"

        nick = (nickname or "").strip()
        last_user = self._leave_users.get(nick) if nick else None
        if last_user is not None and now - last_user < w.user_cooldown_sec:
            return "同一用户冷却中"

        if now - self._leave_last < w.min_interval_sec:
            return "全局间隔未到"

        self._leave_last = now
        self._leave_hour_count += 1
        if nick:
            self._leave_users[nick] = now
        return None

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
