"""快手弹幕监听启动入口（DOM 版，不需要登录态）。

用法（在任意目录都能跑）：
    python kuaishou/start.py
    python kuaishou/start.py "https://live.kuaishou.com/u/RU21999999"
    python kuaishou/start.py "https://live.kuaishou.com/u/RU21999999" --http 8899
房间不给就用 kuaishou/kuaishou_danmaku.py 里的 DEFAULT_ROOM；参数与那边完全一致。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from kuaishou.kuaishou_danmaku import main  # noqa: E402


if __name__ == "__main__":
    raise SystemExit(main())
