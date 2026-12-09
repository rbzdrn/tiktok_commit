"""项目统一启动入口：中控台。

用法：
    python start.py                              # 启动后交互式输入房间号
    python start.py 213378626117                 # 抖音房间号（会问平台）
    python start.py "https://live.douyin.com/213378626117"
    python start.py --demo                       # 假弹幕演示，不连浏览器
    python start.py --help                       # 全部参数

跟 `python -m agent.main` 完全等价，只是少打一层包名。

注意：`douyin/start.py` 和 `kuaishou/start.py` 是**弹幕监听器**入口，
只把弹幕打出来、不开中控台。想看中控台用本文件。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent.main import main  # noqa: E402


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
