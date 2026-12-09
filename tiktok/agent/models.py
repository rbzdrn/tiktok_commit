# -*- coding: utf-8 -*-
"""核心数据结构。所有层之间只传这些对象，不传裸 dict。"""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any

# ---------------------------------------------------------------- 意图标签

INTENT_LABELS = {
    "product_qa": "商品咨询",
    "social": "互动话术",
    "order": "下单驱动",
    "chitchat": "闲聊玩梗",
    "hostile": "恶意攻击",
    "unknown": "无法判定",
}

# 默认允许自动回复的意图（闸 A 的默认值，可在 config.yaml 覆盖）
DEFAULT_AUTO_ALLOWED = {"product_qa", "social"}


@dataclass
class Intent:
    """分类结果。evidence 是硬要求——没有它，看板上没法解释这条为什么被跳过。"""
    label: str
    confidence: float
    evidence: str = ""
    slots: dict[str, Any] = field(default_factory=dict)

    @property
    def label_cn(self) -> str:
        return INTENT_LABELS.get(self.label, self.label)

    def to_dict(self) -> dict:
        return {
            "label": self.label,
            "label_cn": self.label_cn,
            "confidence": round(self.confidence, 3),
            "evidence": self.evidence,
            "slots": self.slots,
        }


@dataclass
class Reply:
    """话术生成结果。"""
    text: str
    source: str                 # template / model / fallback / none
    kb_hit: str | None = None   # 命中的知识库条目 id，如 "P001:price"
    confidence: float = 1.0

    def to_dict(self) -> dict:
        return {
            "text": self.text,
            "source": self.source,
            "kb_hit": self.kb_hit,
            "confidence": round(self.confidence, 3),
        }


@dataclass
class GateResult:
    """风控结果。blocked_by 取值 A/B/C/D/hourly。"""
    passed: bool
    blocked_by: str | None = None
    reason: str = ""
    # 闸 C 的改写结果：原话 -> 改后
    rewritten: str | None = None

    def to_dict(self) -> dict:
        return {
            "passed": self.passed,
            "blocked_by": self.blocked_by,
            "reason": self.reason,
            "rewritten": self.rewritten,
        }


@dataclass
class Decision:
    """一条弹幕的完整处理记录。审计 CSV 就是它的扁平化。"""
    seq: int
    ts: str
    epoch_ms: int
    room_id: str
    nickname: str
    text: str
    msg_kind: str               # chat / enter / gift ...

    intent: Intent
    reply: Reply | None
    gate: GateResult | None

    sent: bool = False
    send_result: str = "skipped"    # sent / shadowed / send_failed / send_unverified / skipped

    # 评论情感：positive / negative / neutral（纯规则，见 classifier.classify_sentiment）
    sentiment: str = "neutral"

    # 延迟分解（毫秒）
    lat_classify_ms: int = 0
    lat_generate_ms: int = 0
    lat_send_ms: int = 0

    # 后续反应追踪（指标 3 用）
    had_reaction: bool = False
    reaction_type: str = ""

    @property
    def lat_total_ms(self) -> int:
        return self.lat_classify_ms + self.lat_generate_ms + self.lat_send_ms

    @property
    def need_reply(self) -> bool:
        """这条弹幕算不算「需要回复」——自动应答率的分母。

        两个条件缺一不可：
        1. 得是真正的聊天弹幕。"xxx 来了"这种进场消息不是提问，不该进分母；
           早先只看意图（进场被记成 social），结果真实直播间里 30 条进场把
           自动应答率压到 3%，指标直接失真。
        2. 意图在需要回复的那几类里。**包含被风控拦截的**——被频率闸挡住没答，
           本质上就是没答上，从分母里剔除等于作弊。
        """
        return self.msg_kind == "chat" and self.intent.label in ("product_qa", "social")

    @property
    def drafted(self) -> bool:
        """话术生成合格并通过风控了——不管最后发没发出去。

        审核期限流运行（shadow）时，这个才是「我们本来能答多少」的真实反映。
        live 模式下它恒等于 sent 的超集，两者差值就是发送失败的那些。
        """
        if self.msg_kind != "chat":
            return False
        if not (self.reply and self.reply.text):
            return False
        return bool(self.gate and self.gate.passed)

    def to_dict(self) -> dict:
        return {
            "seq": self.seq,
            "ts": self.ts,
            "epoch_ms": self.epoch_ms,
            "room_id": self.room_id,
            "nickname": self.nickname,
            "text": self.text,
            "msg_kind": self.msg_kind,
            "intent": self.intent.label,
            "intent_cn": self.intent.label_cn,
            "confidence": round(self.intent.confidence, 3),
            "evidence": self.intent.evidence,
            "slots": self.intent.slots,
            "reply": self.reply.text if self.reply else "",
            "reply_source": self.reply.source if self.reply else "none",
            "kb_hit": self.reply.kb_hit if self.reply else None,
            "gate_passed": bool(self.gate and self.gate.passed),
            "blocked_by": self.gate.blocked_by if self.gate else None,
            "gate_reason": self.gate.reason if self.gate else "",
            "rewritten": self.gate.rewritten if self.gate else None,
            "sent": self.sent,
            "send_result": self.send_result,
            "need_reply": self.need_reply,
            "had_reaction": self.had_reaction,
            "lat_classify_ms": self.lat_classify_ms,
            "lat_generate_ms": self.lat_generate_ms,
            "lat_send_ms": self.lat_send_ms,
            "lat_total_ms": self.lat_total_ms,
        }

    # ---------------- 审计 CSV 用扁平字段（不含嵌套 dict）

    CSV_FIELDS = [
        "seq", "ts", "epoch_ms", "room_id", "nickname", "text", "msg_kind",
        "intent", "intent_cn", "confidence", "evidence",
        "reply", "reply_source", "kb_hit",
        "gate_passed", "blocked_by", "gate_reason", "rewritten",
        "sent", "send_result", "need_reply", "had_reaction",
        "lat_classify_ms", "lat_generate_ms", "lat_send_ms", "lat_total_ms",
    ]

    def csv_row(self) -> dict:
        d = self.to_dict()
        d["evidence"] = d["evidence"].replace("\n", " ")
        d["reply"] = d["reply"].replace("\n", " ")
        d["gate_reason"] = d["gate_reason"].replace("\n", " ")
        d["slots"] = None      # CSV 里不放嵌套
        return {k: d.get(k) for k in self.CSV_FIELDS}

    def compact(self) -> dict:
        """给前端弹幕流用的精简版。"""
        return {
            "seq": self.seq,
            "ts": self.ts,
            "nick": self.nickname,
            "text": self.text,
            "kind": self.msg_kind,
            "intent": self.intent.label,
            "intent_cn": self.intent.label_cn,
            "conf": round(self.intent.confidence, 2),
            "evidence": self.intent.evidence,
            "reply": self.reply.text if self.reply else "",
            "source": self.reply.source if self.reply else "none",
            "blocked_by": self.gate.blocked_by if self.gate else None,
            "gate_reason": self.gate.reason if self.gate else "",
            "sent": self.sent,
            "send_result": self.send_result,
            "sentiment": self.sentiment,
            "lat": self.lat_total_ms,
        }
