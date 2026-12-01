"""抖音弹幕监听启动入口。

用法（在任意目录都能跑）：
    python douyin/start.py
    python douyin/start.py "https://live.douyin.com/213378626117"
    python douyin/start.py "https://live.douyin.com/213378626117" --http 8899
房间不给就用 douyin/douyin_danmaku.py 里的 DEFAULT_ROOM；参数与那边完全一致。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from douyin.douyin_danmaku import main  # noqa: E402


if __name__ == "__main__":
    raise SystemExit(main())
