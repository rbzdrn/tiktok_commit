# -*- coding: utf-8 -*-
"""风控四闸。顺序固定，不可调换：A 意图 -> B 频率 -> C 词表 -> D 冷却。"""

from __future__ import annotations

import time
from collections import defaultdict, deque

from .config import RiskConfig
from .kb import scan_sensitive, sanitize, has_competitor
from .models import GateResult, Intent


class TokenBucket:
    def __init__(self, capacity: float, refill_sec: float):
        self.capacity = float(capacity)
        self.refill_sec = float(refill_sec)   # 补一个令牌要多少秒
        self.tokens = float(capacity)
        self.last = time.monotonic()

    def _refill(self) -> None:
        now = time.monotonic()
        if self.refill_sec > 0:
            self.tokens = min(self.capacity, self.tokens + (now - self.last) / self.refill_sec)
        self.last = now

    def take(self, n: float = 1.0) -> bool:
        self._refill()
        if self.tokens >= n:
            self.tokens -= n
            return True
        return False

    def ready(self, n: float = 1.0) -> bool:
        """只读判断当前有没有令牌；会先补算，避免外部读到过期值。"""
        self._refill()
        return self.tokens >= n

    def wait_time(self, n: float = 1.0) -> float:
        """还差多少秒才能取到 n 个令牌（给看板显示用）。"""
        self._refill()
        if self.tokens >= n:
            return 0.0
        return (n - self.tokens) * self.refill_sec

    @property
    def snapshot(self) -> dict:
        self._refill()
        return {"tokens": round(self.tokens, 2), "capacity": self.capacity}


class RiskEngine:
    def __init__(self, cfg: RiskConfig):
        self.cfg = cfg
        self.global_bucket = TokenBucket(cfg.global_capacity, cfg.global_refill_sec)
        self.user_buckets: dict[str, TokenBucket] = {}
        self.last_reply_at: dict[str, float] = {}
        self.hourly: deque[float] = deque()          # 发出时间去重，算小时上限
        self.block_counts = defaultdict(int)

    # ---------------- 主入口

    def check_intent(self, intent: Intent) -> GateResult | None:
        """闸 A 单独抽出来，因为要在「生成话术之前」就过一遍。

        顺序很重要：拦掉的意图不该浪费一次生成，更重要的是——
        看板上每条没回的弹幕都必须说得出被哪一闸拦的。
        """
        if intent.label not in self.cfg.auto_allowed:
            return self._block("A", f"意图「{intent.label_cn}」不在自动回复白名单")
        return None

    def check(self, text: str, intent: Intent, nickname: str,
              reply_text: str | None = None, skip_intent: bool = False) -> GateResult:
        """reply_text 也给进来，因为闸 C 要同时审「用户说的话」和「我们要发的话」。

        skip_intent=True 只给纯模型测试模式用：那里由「像不像提问」抽样，
        不再按意图白名单拦。
        """

        # ---- 闸 A：意图白名单
        if not skip_intent and intent.label not in self.cfg.auto_allowed:
            return self._block("A", f"意图 {intent.label_cn} 不在自动回复白名单")

        # ---- 闸 C 前半：用户原话是否含违规/导流/攻击
        action, cat, word = scan_sensitive(text)
        if action == "block":
            return self._block("C", f"用户消息含{cat}：{word}")

        # ---- 闸 B：频率
        now = time.monotonic()
        while self.hourly and now - self.hourly[0] > 3600:
            self.hourly.popleft()
        if len(self.hourly) >= self.cfg.hourly_max:
            return self._block("B", f"已达每小时硬上限 {self.cfg.hourly_max} 条")

        if not self.global_bucket.take():
            return self._block(
                "B", f"全局频率闸（容量 {self.cfg.global_capacity}，"
                     f"{self.cfg.global_refill_sec}s/条）")
        ub = self.user_buckets.get(nickname)
        if ub is None:
            ub = TokenBucket(self.cfg.user_capacity, self.cfg.user_refill_sec)
            self.user_buckets[nickname] = ub
        if not ub.take():
            return self._block(
                "B", f"单用户频率闸（{self.cfg.user_capacity} 条 / "
                     f"{self.cfg.user_refill_sec:.0f}s）")

        # ---- 闸 D：冷却期
        last = self.last_reply_at.get(nickname)
        if last is not None and now - last < self.cfg.cooldown_sec:
            return self._block("D", f"该用户 {self.cfg.cooldown_sec:.0f}s 内已回过")

        # ---- 闸 C 后半：审我们自己要发的话
        rewritten = None
        if reply_text:
            act2, cat2, w2 = scan_sensitive(reply_text)
            if act2 == "block":
                return self._block("C", f"拟发送话术含{cat2}：{w2}")
            if has_competitor(reply_text):
                return self._block("C", f"拟发送话术提及竞品：{has_competitor(reply_text)}")
            if act2 == "rewrite":
                fixed, _ = sanitize(reply_text)
                if fixed != reply_text:
                    rewritten = fixed

        return GateResult(True, None, "通过", rewritten)

    def commit(self, nickname: str) -> None:
        """真的发出去了才提交——否则令牌被白白消耗，会把正常用户饿死。"""
        self.last_reply_at[nickname] = time.monotonic()
        self.hourly.append(time.monotonic())

    def release(self, nickname: str) -> None:
        """发送失败时把令牌还回去一点（不还冷却期，防止失败重试打爆）。"""
        self.global_bucket.tokens = min(self.global_bucket.capacity,
                                        self.global_bucket.tokens + 1)
        ub = self.user_buckets.get(nickname)
        if ub:
            ub.tokens = min(ub.capacity, ub.tokens + 1)

    def _block(self, gate: str, reason: str) -> GateResult:
        self.block_counts[gate] += 1
        return GateResult(False, gate, reason)

    @property
    def snapshot(self) -> dict:
        return {
            "global_bucket": self.global_bucket.snapshot,
            "users_tracked": len(self.user_buckets),
            "hourly_used": len(self.hourly),
            "hourly_max": self.cfg.hourly_max,
            "blocks": dict(self.block_counts),
        }
