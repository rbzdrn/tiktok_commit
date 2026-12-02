"""快手入口（默认开中控台）。

用法（在任意目录都能跑）：
    python kuaishou/start.py                                # 问你要房间，然后开中控台
    python kuaishou/start.py "https://live.kuaishou.com/u/RU21999999"
    python kuaishou/start.py "https://live.kuaishou.com/u/RU21999999" --port 8902
    python kuaishou/start.py "...房间..." --source dom       # 用 DOM 版采集
    python kuaishou/start.py "...房间..." --listen-only      # 只打印弹幕，不开中控台

默认行为与根目录 start.py 一致（打印中控台地址、打开看板）。--listen-only 是旧
纯监听模式（参数与 kuaishou_danmaku.py 一致）。--http 是 --port 的别名。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _root_args(argv: list[str]) -> list[str] | None:
    """把参数翻译成 agent.main 的写法；返回 None 表示走纯监听。"""
    out: list[str] = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--listen-only":
            return None
        if a == "--http" and i + 1 < len(argv):
            out += ["--port", argv[i + 1]]
            i += 2
            continue
        out.append(a)
        i += 1
    return out


if __name__ == "__main__":
    args = _root_args(sys.argv[1:])
    if args is None:
        from kuaishou.kuaishou_danmaku import main as listen_main

        sys.argv = [sys.argv[0]] + [a for a in sys.argv[1:] if a != "--listen-only"]
        raise SystemExit(listen_main())
    from agent.main import main

    raise SystemExit(main(args))
