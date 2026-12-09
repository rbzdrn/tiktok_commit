# -*- coding: utf-8 -*-
"""配置。用 JSON 而不是 YAML——少一个依赖，反正这配置是人手改一次的。"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field, asdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "agent" / "data"
CONFIG_PATH = DATA_DIR / "config.json"


@dataclass
class RiskConfig:
    # 闸 A
    auto_allowed: list = field(default_factory=lambda: ["product_qa", "social"])
    # 闸 B 令牌桶
    global_capacity: int = 10
    global_refill_sec: float = 2.0
    user_capacity: int = 2
    user_refill_sec: float = 60.0
    # 闸 D 冷却期
    cooldown_sec: float = 60.0
    # 每小时硬上限
    hourly_max: int = 120


@dataclass
class SendConfig:
    mode: str = "dry_run"          # dry_run / live
    verify_delay: float = 1.5      # 发完等多久回读
    verify_timeout: float = 3.0    # 回读多久没看到就记 unverified
    account: str = "main"          # main / alt，仅做记录区分


@dataclass
class LLMConfig:
    enabled: bool = False
    # 是否让模型参与意图分类。分类走模型会让个别弹幕多等 1 秒，
    # 直播场景默认关掉，只保留规则分类；生成话术仍可用模型。
    classify: bool = True
    base_url: str = ""
    api_key_env: str = "DSH_LLM_KEY"
    model: str = "deepseek-chat"
    timeout: float = 8.0


def _room_key(room: str) -> str:
    """房间标识归一化：URL 取数字房间号，其他原样小写。"""
    s = (room or "").strip()
    m = re.search(r"(\d{5,})", s)
    return m.group(1) if m else s.lower()


@dataclass
class WelcomeConfig:
    """进场欢迎限流。

    热门直播间一分钟能进几十人，逐个欢迎会刷屏，还会很快撞到小时上限。
    这里用「全局最小间隔 + 同一用户冷却 + 每小时上限」三道限制；
    min_interval_sec=0 且 hourly_max=0 表示不限。
    """
    enabled: bool = True
    min_interval_sec: float = 20.0
    user_cooldown_sec: float = 600.0
    hourly_max: int = 60


@dataclass
class CommerceConfig:
    """商品上下文开关。

    只有白名单里的直播间才启用商品知识库和带货话术。别人（非带货）房间
    沿用同一套商品会答非所问：实测「键盘多少钱」回了咖啡价格，「福袋」也
    被当成促销问询。rooms 为空表示不限制（所有房间都启用）。
    """
    enabled: bool = True
    rooms: list = field(default_factory=list)

    def is_enabled(self, room_id: str) -> bool:
        if not self.enabled:
            return False
        if not self.rooms:
            return True
        key = _room_key(room_id)
        return any(key == _room_key(r) for r in self.rooms)


@dataclass
class Config:
    # kuaishou / douyin。切换平台只改这一行 + room_id；
    # 采集器、看板、提示音全是平台无关的，不用动。
    platform: str = "kuaishou"
    room_id: str = "https://live.kuaishou.com/u/a359505891"
    # 机器人自己账号的昵称。自己的发言会经 WS 回流，必须排除，否则会自己回自己
    self_nickname: str = ""
    http_port: int = 8902
    risk: RiskConfig = field(default_factory=RiskConfig)
    send: SendConfig = field(default_factory=SendConfig)
    llm: LLMConfig = field(default_factory=LLMConfig)
    commerce: CommerceConfig = field(default_factory=CommerceConfig)
    welcome: WelcomeConfig = field(default_factory=WelcomeConfig)
    # 看板告警阈值
    alert_online_drop_pct: float = 20.0
    alert_online_window_sec: float = 30.0
    alert_hostile_ratio: float = 0.15
    alert_silence_sec: float = 90.0

    @classmethod
    def load(cls, path: Path | str = CONFIG_PATH) -> "Config":
        p = Path(path)
        if not p.exists():
            c = cls()
            c.save(p)
            return c
        raw = json.loads(p.read_text(encoding="utf-8"))
        cfg = cls()
        for k, v in raw.items():
            if k == "risk":
                cfg.risk = RiskConfig(**v)
            elif k == "send":
                cfg.send = SendConfig(**v)
            elif k == "llm":
                cfg.llm = LLMConfig(**v)
            elif k == "commerce":
                cfg.commerce = CommerceConfig(**v)
            elif k == "welcome":
                cfg.welcome = WelcomeConfig(**v)
            elif hasattr(cfg, k):
                setattr(cfg, k, v)
        return cfg

    def save(self, path: Path | str = CONFIG_PATH) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            json.dumps(asdict(self), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )


DEFAULT_CONFIG = Config()
