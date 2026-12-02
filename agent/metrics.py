# -*- coding: utf-8 -*-
"""指标。每个口径都在这里落地，看板直接读它算出来的数。

口径（来自需求分析 V1，不能偷偷改）：
- 自动应答率 = 已发 / 需回复。分母**包含被风控拦截的**，剔除等于作弊。
- 响应延迟报 p50/p95，并分解为分类/生成/发送三段。
- 互动率用「自动回复后 30 秒内有后续反应」作**相关性代理**，不是因果。
- 停留时长 V1 不做（抖音只给进场不给离场），用「活跃用户会话持续度」代替，并标注为代理。
"""

from __future__ import annotations

import math
import threading
import time
from collections import Counter, defaultdict, deque

from .classifier import classify_sentiment
from .models import INTENT_LABELS


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    if len(s) == 1:
        return float(s[0])
    k = (len(s) - 1) * (p / 100.0)
    f, c = int(k), min(int(k) + 1, len(s) - 1)
    if f == c:
        return float(s[f])
    return s[f] + (s[c] - s[f]) * (k - f)


class Metrics:
    """所有决策都从 add() 进来，统计随取随算。"""

    def __init__(self):
        self.decisions: deque = deque(maxlen=20000)
        self.started_at = time.time()
        # 每个用户的首末发言时间，算会话持续度
        self.user_first: dict[str, float] = {}
        self.user_last: dict[str, float] = {}
        # 待观察的回复：seq -> (deadline, nickname, ts)
        self.pending_reaction: dict[int, tuple[float, str, float]] = {}
        # 事件流（给看板的告警与时间线）
        self.events: deque = deque(maxlen=500)
        # 原始弹幕流：收到即入列，不等分类/生成完成，保证评论区实时
        self.feed: deque = deque(maxlen=400)
        # 评论情感：三项计数 + 最近样本（供后台总结用）
        self.by_sentiment: Counter = Counter({"positive": 0, "negative": 0, "neutral": 0})
        self.positive_samples: deque = deque(maxlen=50)
        self.negative_samples: deque = deque(maxlen=50)
        self._sent_lock = threading.Lock()

    # ---------------- 写入

    def add(self, d) -> None:
        self.decisions.append(d)
        now = d.epoch_ms / 1000.0
        if d.msg_kind == "chat" and d.nickname:
            self.user_first.setdefault(d.nickname, now)
            self.user_last[d.nickname] = now

        if d.msg_kind == "chat":
            sent = getattr(d, "sentiment", "neutral") or "neutral"
            with self._sent_lock:
                self.by_sentiment[sent] += 1
                if sent in ("positive", "negative"):
                    sample = {"nick": d.nickname or "匿名",
                              "text": d.text or "", "ts": d.ts}
                    (self.positive_samples if sent == "positive"
                     else self.negative_samples).append(sample)

        if d.sent:
            self.pending_reaction[d.seq] = (now + 30.0, d.nickname, now)

    def feed_add(self, msg) -> None:
        nick = getattr(msg, "nickname", "") or "匿名"
        text = getattr(msg, "content", "") or ""
        kind = getattr(msg, "msg_kind", None) or getattr(msg, "kind", "chat")
        self.feed.append({
            "ts": getattr(msg, "ts", time.strftime("%H:%M:%S")),
            "epoch_ms": getattr(msg, "epoch_ms", int(time.time() * 1000)),
            "nick": nick,
            "text": text,
            "kind": kind,
            "reply": "", "sent": False, "intent": "", "send_result": "",
            "sentiment": classify_sentiment(text) if kind == "chat" else "neutral",
        })

    def feed_attach(self, d) -> None:
        """决策完成后把话术补回原始那条，评论区原地出现回复，不重复一条。"""
        nick = getattr(d, "nickname", "") or "匿名"
        for it in reversed(self.feed):
            if it["epoch_ms"] == d.epoch_ms and it["nick"] == nick:
                r = getattr(d, "reply", None)
                it["reply"] = r.text if r else ""
                it["sent"] = bool(getattr(d, "sent", False))
                it["intent"] = d.intent.label if getattr(d, "intent", None) else ""
                it["send_result"] = getattr(d, "send_result", "") or ""
                it["sentiment"] = getattr(d, "sentiment", "neutral") or "neutral"
                break

    # ---------------- 情感统计

    def sentiment_stats(self) -> dict:
        with self._sent_lock:
            return {k: int(self.by_sentiment.get(k, 0))
                    for k in ("positive", "negative", "neutral")}

    def sentiment_samples(self) -> dict:
        with self._sent_lock:
            return {"positive": list(self.positive_samples),
                    "negative": list(self.negative_samples)}

    def feed_latest(self, n: int = 40) -> list[dict]:
        return list(self.feed)[-n:][::-1]

    def observe_message(self, nickname: str, epoch_ms: int) -> None:
        """新弹幕进来时调一次，用来判「回复后 30 秒内有后续反应」。"""
        now = epoch_ms / 1000.0
        for seq, (deadline, target, replied_at) in list(self.pending_reaction.items()):
            if now > deadline:
                self.pending_reaction.pop(seq, None)
                continue
            if nickname == target:
                self.pending_reaction.pop(seq, None)
                for d in reversed(self.decisions):
                    if d.seq == seq:
                        d.had_reaction = True
                        d.reaction_type = "same_user_again"
                        break

    def event(self, level: str, title: str, detail: str = "") -> None:
        self.events.append({
            "t": time.strftime("%H:%M:%S"),
            "epoch": int(time.time() * 1000),
            "level": level,     # info / warn / alert
            "title": title,
            "detail": detail,
        })

    # ---------------- 计算

    def summary(self, window_sec: float | None = None) -> dict:
        """window_sec=None 表示整场，否则只算最近 N 秒。"""
        now_ms = int(time.time() * 1000)
        if window_sec:
            items = [d for d in self.decisions if now_ms - d.epoch_ms <= window_sec * 1000]
        else:
            items = list(self.decisions)

        total = len(items)
        by_kind = Counter(d.msg_kind for d in items)
        need = [d for d in items if d.need_reply]
        answered = [d for d in need if d.sent]
        # 拟应答：话术合格且过了风控，不管发没发出去。
        # 审核期限流（shadow）时这是唯一有意义的口径——真发不出去是权限问题，
        # 不是 Agent 能力问题，两个数混在一起会既冤枉 Agent 又骗自己。
        drafted = [d for d in need if d.drafted]
        # 「拦截」只统计「本来该回、被风控挡住」的那些，跟 need_reply 同口径。
        # 风控卡上另有一个「累计拦截（全部聊天）」，两者不是一回事，别放一起比。
        blocked = [d for d in need if not d.sent and d.gate and not d.gate.passed]
        blocked_all = [d for d in items
                       if d.msg_kind == "chat" and not d.sent and d.gate and not d.gate.passed]

        # 延迟用「走完决策链路的聊天弹幕」做样本，不用 answered——
        # 只读模式（shadow）下一条都发不出去，按 answered 取样本会让延迟恒为 0ms。
        lat_src = [d for d in items if d.msg_kind == "chat"]
        lat = [d.lat_total_ms for d in lat_src if d.lat_total_ms > 0]
        lat_cls = [d.lat_classify_ms for d in lat_src if d.lat_classify_ms > 0]
        lat_gen = [d.lat_generate_ms for d in lat_src if d.lat_generate_ms > 0]
        lat_snd = [d.lat_send_ms for d in lat_src if d.lat_send_ms > 0]

        # 互动率代理：发出去的回复里，有多少在 30 秒内等到了后续
        reaction_denom = [d for d in answered if d.msg_kind == "chat"]
        reaction_num = [d for d in reaction_denom if d.had_reaction]

        # 活跃用户会话持续度（代理指标，不是停留时长）
        durs = []
        for u, first in self.user_first.items():
            last = self.user_last.get(u, first)
            if last >= first:
                durs.append(last - first)

        intents = Counter(d.intent.label for d in items if d.msg_kind == "chat")
        sends = Counter(d.send_result for d in items)

        return {
            "uptime_s": int(time.time() - self.started_at),
            "total_msgs": total,
            "by_kind": dict(by_kind),
            "by_intent": dict(intents),
            "by_intent_cn": {
                INTENT_LABELS.get(k, k): v for k, v in intents.items()
            },
            "by_send_result": dict(sends),
            # ---- 指标 1
            "need_reply": len(need),
            "answered": len(answered),
            "drafted": len(drafted),
            "blocked": len(blocked),
            "blocked_all": len(blocked_all),
            "auto_reply_rate": (len(answered) / len(need) * 100) if need else None,
            # 拟应答率：话术合格/需回。审核期只读跑的主指标（V2 F9）
            "draft_rate": (len(drafted) / len(need) * 100) if need else None,
            "block_dist": dict(Counter(d.gate.blocked_by for d in blocked if d.gate.blocked_by)),
            # ---- 指标 2 延迟
            "lat_p50": round(percentile(lat, 50), 1),
            "lat_p95": round(percentile(lat, 95), 1),
            "lat_max": round(max(lat), 1) if lat else 0,
            "lat_breakdown": {
                "classify_p50": round(percentile(lat_cls, 50), 1),
                "generate_p50": round(percentile(lat_gen, 50), 1),
                "send_p50": round(percentile(lat_snd, 50), 1),
            },
            # ---- 指标 3 互动（代理）
            "reaction_rate": (len(reaction_num) / len(reaction_denom) * 100) if reaction_denom else None,
            "reaction_denom": len(reaction_denom),
            # ---- 代理指标：会话持续度
            "session_dur_p50": round(percentile(durs, 50), 1) if durs else 0,
            "session_dur_p90": round(percentile(durs, 90), 1) if durs else 0,
            "active_users": len(self.user_first),
        }

    def timeseries(self, buckets: int | None = None, bucket_sec: int | None = None) -> dict:
        """按时间桶聚合，给看板画折线。

        桶宽固定 5 秒，桶数跟着运行时长走（12~60 格）。早先按运行时长倒推桶宽，
        开播 1 分钟就变成 1 秒一格，图上是一排锯齿加上大片空白，看着像坏了。
        现在是：刚开播 12 格铺满整张图，跑久了最多 60 格（5 分钟窗口）。
        """
        if bucket_sec is None:
            bucket_sec = 5
        if buckets is None:
            uptime = max(1.0, time.time() - self.started_at)
            buckets = int(min(60, max(12, math.ceil(uptime / bucket_sec))))
        now_ms = int(time.time() * 1000)
        span = buckets * bucket_sec * 1000
        start = now_ms - span
        labels, msgs, replies, blockeds, enters, drafteds = [], [], [], [], [], []
        for i in range(buckets):
            b0 = start + i * bucket_sec * 1000
            b1 = b0 + bucket_sec * 1000
            chunk = [d for d in self.decisions if b0 <= d.epoch_ms < b1]
            labels.append(time.strftime("%H:%M:%S", time.localtime(b0 / 1000)))
            msgs.append(sum(1 for d in chunk if d.msg_kind == "chat"))
            replies.append(sum(1 for d in chunk if d.sent))
            # 只读模式一条都发不出去，线会是平底——另给一条「拟回复」的线
            drafteds.append(sum(1 for d in chunk if d.drafted))
            blockeds.append(sum(1 for d in chunk if d.gate and not d.gate.passed))
            enters.append(sum(1 for d in chunk if d.msg_kind == "enter"))
        return {"labels": labels, "msgs": msgs, "replies": replies, "blocked": blockeds,
                "enters": enters, "drafted": drafteds, "bucket_sec": bucket_sec}

    def latest(self, n: int = 50) -> list[dict]:
        return [d.compact() for d in list(self.decisions)[-n:]][::-1]

    def activity(self, window_sec: int = 60, limit: int = 30) -> dict:
        """看板用的活动聚合：礼物、评论、活跃观众、近一分钟转化。

        这些都是「代理口径」：快手只给弹幕流，不给我们曝光/停留，
        所以只能用进入、发言、会话跨度去近似，页面上必须标注。
        """
        now = time.time()
        items = list(self.decisions)
        chats = [d for d in items if d.msg_kind == "chat"]
        gifts = [d for d in items if d.msg_kind == "gift"]
        likes = [d for d in items if d.msg_kind == "like"]
        enters = [d for d in items if d.msg_kind == "enter"]
        shares = [d for d in items if d.msg_kind == "share"]

        users: dict[str, dict] = {}
        for d in chats:
            u = (d.nickname or "").strip()
            if not u:
                continue
            r = users.get(u)
            if r is None:
                r = users[u] = {"nick": u, "count": 0, "first": d.epoch_ms, "last": d.epoch_ms}
            r["count"] += 1
            r["first"] = min(r["first"], d.epoch_ms)
            r["last"] = max(r["last"], d.epoch_ms)

        top = []
        for r in sorted(users.values(), key=lambda x: (-x["count"], -x["last"]))[:12]:
            span = max(1.0, (r["last"] - r["first"]) / 1000.0)
            ago = max(0.0, now - r["last"] / 1000.0)
            if r["count"] >= 5 and span >= 60:
                tag, level = "铁粉", "ok"
            elif ago <= 120:
                tag, level = "活跃", "blue"
            elif ago <= 600:
                tag, level = "即将流失", "warn"
            else:
                tag, level = "沉默", "dim"
            top.append({"nick": r["nick"], "count": r["count"], "tag": tag,
                        "level": level, "span_s": round(span), "ago_s": round(ago)})

        cutoff = (now - window_sec) * 1000
        rc = [d for d in items if d.epoch_ms >= cutoff and d.msg_kind == "chat"]
        rg = [d for d in items if d.epoch_ms >= cutoff and d.msg_kind == "gift"]
        rln = [d for d in items if d.epoch_ms >= cutoff and d.msg_kind == "like"]
        ren = [d for d in items if d.epoch_ms >= cutoff and d.msg_kind == "enter"]
        rsh = [d for d in items if d.epoch_ms >= cutoff and d.msg_kind == "share"]

        gift_users_all = {(d.nickname or "").strip() for d in gifts if d.nickname}
        chat_users_all = set(users)
        gift_by_user: dict[str, int] = {}
        for d in gifts:
            u = (d.nickname or "").strip() or "匿名"
            gift_by_user[u] = gift_by_user.get(u, 0) + 1

        return {
            "minute": {
                "window_sec": window_sec,
                "enter": len(ren),
                "enter_users": len({(d.nickname or "").strip() for d in ren if d.nickname}),
                "chat": len(rc),
                "chat_users": len({(d.nickname or "").strip() for d in rc if d.nickname}),
                "gift": len(rg),
                "gift_users": len({(d.nickname or "").strip() for d in rg if d.nickname}),
                "like": len(rln),
                "share": len(rsh),
            },
            "totals": {
                "chat": len(chats),
                "chat_users": len(chat_users_all),
                "gift": len(gifts),
                "gift_users": len(gift_users_all - {""}),
                "like": len(likes),
                "enter": len(enters),
                "share": len(shares),
            },
            "gifts": [
                {"nick": d.nickname or "匿名", "gift": d.text or "", "ts": d.ts,
                 "epoch_ms": d.epoch_ms}
                for d in gifts[-limit:]
            ][::-1],
            "gift_rank": [
                {"nick": k, "count": v}
                for k, v in sorted(gift_by_user.items(), key=lambda x: -x[1])[:12]
            ],
            "comments": [
                {"nick": d.nickname or "匿名", "text": d.text or "", "ts": d.ts,
                 "sent": bool(d.sent), "reply": (d.reply.text if d.reply else ""),
                 "intent": d.intent.label if d.intent else "unknown"}
                for d in chats[-limit:]
            ][::-1],
            "active_users": top,
            "violations": [
                {"nick": d.nickname or "匿名", "text": d.text or "", "ts": d.ts,
                 # gate.reason 里能看到是哪个词触发的（如「辱骂：垃圾」），
                 # 只说"被拦了"对复盘没用——得知道拦得对不对。
                 "why": (d.gate.reason if d.gate and not d.gate.passed else ""),
                 "gate": (d.gate.blocked_by if d.gate else "") or "",
                 "intent": d.intent.label if d.intent else "unknown"}
                for d in chats if d.intent and d.intent.label == "hostile"
            ][-20:][::-1],
        }

    def top_questions(self, n: int = 8) -> list[dict]:
        c = Counter()
        for d in self.decisions:
            if d.intent.label == "product_qa" and d.reply and d.reply.kb_hit:
                c[d.reply.kb_hit] += 1
        return [{"key": k, "count": v} for k, v in c.most_common(n)]

    def silence_sec(self) -> float:
        chats = [d.epoch_ms for d in self.decisions if d.msg_kind == "chat"]
        if not chats:
            return time.time() - self.started_at
        return time.time() - max(chats) / 1000.0
