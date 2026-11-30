# -*- coding: utf-8 -*-
"""页面实时数据采集 + 模拟经营数据。

真实能拿到的（抖音网页直播间的公开信息）：
  在线人数、点赞数、标题、榜一（如果有）
拿不到的（所以是模拟，界面上必须标出来）：
  GMV、客单价、转化漏斗、成交件数

绝对不能把模拟数据混进真实数据里还不标——那是自欺，答辩被问一句就穿帮。
"""

from __future__ import annotations

import random
import re
import threading
import time

# 页面上的数字：'1.2万' / '3456' / '12.3w'
_NUM_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([万wW亿]?)")


def parse_count(s: str) -> int | None:
    if not s:
        return None
    m = _NUM_RE.search(s.replace(",", ""))
    if not m:
        return None
    v = float(m.group(1))
    unit = m.group(2)
    if unit in ("万", "w", "W"):
        v *= 10000
    elif unit == "亿":
        v *= 100000000
    return int(v)


# 各平台的候选选择器。2026-11 实测：
#   抖音：audience 那块是在线数；点赞藏在 rooom-info-bar-anchor 里
#         （抖音自己拼错了 rooom，三个 o，别改）
#   快手：.billboard 里固定是「在线观众 + 数字」，数字在 .top-count
#         页面上没有独立的点赞计数节点，所以 likes 会一直是 None——不编。
SEL_ONLINE = {
    "kuaishou": [
        "css:.billboard .top-count",
        "css:.billboard span.top-count",
    ],
    "douyin": [
        "css:[data-e2e='live-room-audience']",
        "css:[class*='audience']",
        "css:[class*='online']",
    ],
}
SEL_LIKE = {
    "kuaishou": [],                       # 快手网页端没有可见点赞数
    "douyin": [
        "css:[data-e2e='rooom-info-bar-anchor']",
        "css:[data-e2e='live-room-like-count']",
        "css:[class*='like-count']",
        "css:[class*='digg']",
    ],
}


class LiveStats:
    """从 DrissionPage 的 page 上刮可见数字。拿不到就返回 None，不编。"""

    def __init__(self, page_provider=None, platform: str = "kuaishou"):
        self.page_provider = page_provider
        self.platform = platform
        self.online: int | None = None
        self.likes: int | None = None
        self.title: str = ""
        self.last_ok: float = 0.0
        self.errors = 0

    def poll(self) -> dict:
        page = None
        try:
            page = self.page_provider() if self.page_provider else None
        except Exception:
            self.errors += 1
        if page is None:
            return self.snapshot()

        title = ""
        try:
            title = page.title or ""
        except Exception:
            pass

        online = self._probe(page, SEL_ONLINE.get(self.platform, []))
        likes = self._probe(page, SEL_LIKE.get(self.platform, []))

        if online is not None:
            self.online = online
            self.last_ok = time.time()
        if likes is not None:
            self.likes = likes
        if title:
            self.title = title
        return self.snapshot()

    def _probe(self, page, selectors) -> int | None:
        for sel in selectors:
            try:
                el = page.ele(sel, timeout=0.2)
                if el:
                    v = parse_count(el.text or "")
                    if v is not None:
                        return v
            except Exception:
                continue
        return None

    def snapshot(self) -> dict:
        return {
            "online": self.online,
            "likes": self.likes,
            "title": self.title,
            "platform": self.platform,
            "fresh": bool(self.last_ok and time.time() - self.last_ok < 15),
            "simulated": False,
        }

    def time_series(self) -> None:
        pass

    def feed_numbers(self, watching: str, likes: str) -> None:
        """WS 旁路版直接把帧里的在线/点赞喂进来，避免多线程同时操作页面。

        DrissionPage 的页面对象不是线程安全的：监听线程在 run_js 抽帧，
        后台线程再去 ele 查 DOM，很容易把页面连接搞断。所以 WS 模式下
        这里不碰页面，只吃数值。
        """
        v = parse_count(watching or "")
        if v is not None:
            self.online = v
            self.last_ok = time.time()
        lv = parse_count(likes or "")
        if lv is not None:
            self.likes = lv


class SimulatedBusiness:
    """模拟经营数据。带节奏：观众留得越久 GMV 越往上走，但会随机抖动。"""

    def __init__(self, seed: int | None = None):
        self.rng = random.Random(seed)
        self.started = time.time()
        self.orders = 0
        self.gmv = 0.0
        self.visitors = 0
        self.auv = 0.0
        self.history: list[tuple[float, float]] = []

    def tick(self, online: int | None) -> dict:
        """每 5 秒调一次。online 会影响成交概率——人多单多，这才像真的。

        用随机取整（stochastic rounding）：期望值 1.2 单时，有 20% 概率出 2 单、80% 出 1 单，
        不会像 round() 那样长期卡在 0 上，也不会像 ceil() 那样虚高。
        """
        base = online if online and online > 0 else 80
        # 每分钟约 1.5% 的在线用户下单（5 秒一轮，所以乘 5/60）
        expected = base * self.rng.uniform(0.010, 0.020) * (5.0 / 60.0)
        new_orders = int(expected) + (1 if self.rng.random() < (expected - int(expected)) else 0)
        self.orders += new_orders
        for _ in range(new_orders):
            self.gmv += self.rng.choice([39.9, 89.0, 199.0, 59.0, 118.0])
        self.visitors = max(self.visitors, self.orders * self.rng.randint(8, 25) + base)
        if self.orders:
            self.auv = self.gmv / self.orders
        self.history.append((time.time(), self.gmv))
        if len(self.history) > 2000:
            self.history = self.history[-2000:]

        # 转化漏斗（模拟）：曝光 -> 进房 -> 停留 30s -> 点购物车 -> 下单
        exposure = max(self.visitors * 6, 1)
        entered = max(self.visitors, 1)
        stayed = max(int(entered * self.rng.uniform(0.35, 0.55)), 1)
        clicked = max(int(stayed * self.rng.uniform(0.12, 0.3)), 1)
        paid = max(self.orders, 1)
        return {
            "gmv": round(self.gmv, 2),
            "orders": self.orders,
            "auv": round(self.auv, 2),
            "visitors": max(self.visitors, entered),
            "funnel": [
                {"stage": "曝光", "value": exposure},
                {"stage": "进房", "value": entered},
                {"stage": "停留30s", "value": stayed},
                {"stage": "点购物车", "value": clicked},
                {"stage": "成交", "value": paid},
            ],
            "simulated": True,
        }


class StatsHub:
    """把真实数据和模拟数据拼成看板要的一份快照。

    页面 DOM 的抓取放在后台线程里做：HTTP 线程绝不能直接碰 DrissionPage，
    否则页面忙（切场景、重载）时 /api/state 会一直挂着，前端看起来像断线。
    """

    def __init__(self, live: LiveStats, biz: SimulatedBusiness, interval: float = 3.0):
        self.live = live
        self.biz = biz
        self._lock = threading.Lock()
        self._online_hist: list[tuple[int, int]] = []
        self._interval = interval
        self._stop = threading.Event()
        self._snap = {"live": live.snapshot(),
                      "business": {**biz.tick(None), "simulated": True},
                      "online_series": []}
        self._th = threading.Thread(target=self._run, daemon=True, name="stats-poll")
        self._th.start()

    def _refresh(self) -> None:
        live = self.live.poll()
        online = live.get("online")
        if online:
            now = int(time.time())
            if not self._online_hist or now - self._online_hist[-1][0] >= 4:
                self._online_hist.append((now, int(online)))
                if len(self._online_hist) > 240:
                    self._online_hist = self._online_hist[-240:]
        biz = dict(self.biz.tick(online))
        biz["simulated"] = True
        snap = {"live": live, "business": biz,
                "online_series": self._online_hist[-60:]}
        with self._lock:
            self._snap = snap

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._refresh()
            except Exception:
                pass
            self._stop.wait(self._interval)

    def poll(self) -> dict:
        with self._lock:
            return dict(self._snap)

    def stop(self) -> None:
        self._stop.set()
