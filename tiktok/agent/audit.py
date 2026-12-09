# -*- coding: utf-8 -*-
"""审计落盘。一场直播的每一条决策都写一行，事后能原样复盘。

为什么单开一个文件、而不是直接往 metrics 里塞：
metrics 是内存里的滚动窗口（deque 20000 条），进程一停就没了。复盘要的是
「这场直播几点几分对谁说了什么、为什么发/为什么没发」，这东西必须落盘，
而且必须在出事之后还查得到。所以写文件这一层不能依赖内存结构。

写完立刻 flush：演示时经常直接 Ctrl+C，缓冲区里剩的半场数据就白丢了。
"""

from __future__ import annotations

import csv
import os
import threading
import time
from pathlib import Path

from .models import Decision


class AuditLog:
    """把 Decision 逐行追加进 CSV。

    文件默认 agent/data/audit_YYYYmmdd_HHMMSS.csv，一次运行一个文件，
    这样同一台机器跑多场不会互相覆盖，也方便按场次出复盘报告。
    """

    def __init__(self, path: str | Path | None = None, enabled: bool = True):
        self.enabled = enabled and path != ""
        self.path: Path | None = None
        self.rows = 0
        self._lock = threading.Lock()
        self._fh = None
        self._writer = None

        if not self.enabled:
            return

        if path is None:
            stamp = time.strftime("%Y%m%d_%H%M%S")
            base = Path(__file__).resolve().parent / "data"
            base.mkdir(parents=True, exist_ok=True)
            path = base / f"audit_{stamp}.csv"

        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # utf-8-sig：Excel 直接双击打开中文不乱码。加了这个 BOM，
        # 用 pandas 读要 encoding="utf-8-sig"，别用默认。
        self._fh = open(self.path, "w", newline="", encoding="utf-8-sig")
        self._writer = csv.DictWriter(self._fh, fieldnames=Decision.CSV_FIELDS)
        self._writer.writeheader()
        self._fh.flush()

    # ------------------------------------------------------------------

    def write(self, d: Decision) -> None:
        if not self._writer:
            return
        try:
            with self._lock:
                self._writer.writerow(d.csv_row())
                self._fh.flush()
                self.rows += 1
        except Exception:
            # 审计写失败不能把主链路带崩——直播还在跑，先让它跑完
            pass

    def close(self) -> None:
        if self._fh:
            try:
                self._fh.flush()
                self._fh.close()
            except Exception:
                pass
            self._fh = None
            self._writer = None

    def snapshot(self) -> dict:
        return {
            "enabled": bool(self.enabled),
            "path": str(self.path) if self.path else None,
            "rows": self.rows,
        }


def replay_report(path: str | Path) -> dict:
    """读回审计 CSV，出一份「这场播得怎么样」的汇总。

    这是需求文档里「一场 30 分钟直播能一条命令导出复盘」那条验收标准。
    只做只读统计，不改任何东西。
    """
    from collections import Counter

    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"审计文件不存在：{p}")

    rows = []
    with open(p, "r", encoding="utf-8-sig", newline="") as fh:
        for r in csv.DictReader(fh):
            rows.append(r)

    chat = [r for r in rows if r.get("msg_kind") == "chat"]
    need = [r for r in chat if r.get("need_reply") == "True"]
    sent = [r for r in need if r.get("sent") == "True"]
    blocked = [r for r in need if r.get("sent") != "True" and r.get("gate_passed") == "False"]
    # 拟应答：话术合格且过闸，与是否真发出无关（审核期只读跑就看这个）
    drafted = [r for r in need
               if r.get("gate_passed") == "True" and (r.get("reply") or "").strip()]

    def _pct(a, b):
        return round(a / b * 100, 1) if b else None

    def _avg(key, rs):
        vals = [int(r[key]) for r in rs if r.get(key) not in (None, "")]
        return round(sum(vals) / len(vals), 1) if vals else 0

    return {
        "file": str(p),
        "total_rows": len(rows),
        "chat": len(chat),
        "enter": sum(1 for r in rows if r.get("msg_kind") == "enter"),
        "like": sum(1 for r in rows if r.get("msg_kind") == "like"),
        "need_reply": len(need),
        "answered": len(sent),
        "drafted": len(drafted),
        "blocked": len(blocked),
        "auto_reply_rate": _pct(len(sent), len(need)),
        "draft_rate": _pct(len(drafted), len(need)),
        "by_intent": dict(Counter(r.get("intent", "") for r in chat)),
        "block_dist": dict(Counter(r.get("blocked_by") or "" for r in blocked)),
        "send_results": dict(Counter(r.get("send_result", "") for r in chat)),
        "lat_avg_ms": {
            "classify": _avg("lat_classify_ms", chat),
            "generate": _avg("lat_generate_ms", chat),
            "send": _avg("lat_send_ms", sent),
        },
        "had_reaction": sum(1 for r in sent if r.get("had_reaction") == "True"),
    }


def main(argv=None) -> int:
    """命令行入口：python -m agent.audit <csv 或目录>"""
    import json
    import sys

    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        base = Path(__file__).resolve().parent / "data"
        cands = sorted(base.glob("audit_*.csv"))
        if not cands:
            print("agent/data 下没有审计文件")
            return 1
        target = cands[-1]
        print(f"（没给文件名，用最新的：{target.name}）")
    else:
        target = Path(argv[0])

    print(json.dumps(replay_report(target), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
