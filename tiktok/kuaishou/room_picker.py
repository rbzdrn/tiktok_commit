"""直播间选址：从快手首页捞房间 → 排除已下播 → 测弹幕密度 → 挑一个能用的。

为什么需要它：快手直播间的开播/下播切换很频繁，写死一个房间号跑一晚，
第二天十有八九是「直播已结束」。而且弹幕密度差得极远（同一个首页上
既有 30 条/分的，也有 0 条/分的），随便挑一个会让看板一直是 0 条，
接手的人分不清是没人说话还是采集器坏了。

测量方法必须是**文本 diff**，不是数 DOM 节点：`.comment-cell` 的数量
恒定在 20~24（列表循环复用），数节点永远测不出速率。这是之前踩过的坑。

候选列表落在 agent/data/rooms.json，格式：
    {"updated_at": "...", "rooms": [{"url": "...", "title": "...", "rate": 12.0}]}

用法（在项目根目录运行）：
    python -m kuaishou.room_picker                 # 扫首页前 8 个房间，每房 20 秒
    python -m kuaishou.room_picker 12 30           # 扫 12 个，每房 30 秒
    python -m kuaishou.room_picker --list          # 只打印当前候选列表
    python -m kuaishou.room_picker --pick          # 只挑一个（用缓存列表，不重新扫）
"""
from __future__ import annotations

import json
import os
import re
import sys
import time

from danmaku_base import launch_page, make_browser_options

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOMS_PATH = os.path.join(ROOT, "agent", "data", "rooms.json")

# 这些房间不适合做演示：游戏黑话会 100% 落 unknown，看不出 Agent 在干活。
# 只是排序时降权，不是硬排除（快手首页本来就没有电商分类入口）。
GAME_HINTS = ("永劫", "和平精英", "王者", "英雄联盟", "lol", "dota", "游戏",
              "吃鸡", "csgo", "原神", "三角洲", "魔兽", "斗地主", "麻将")

JS_CARDS = r"""
const out = [];
const seen = new Set();
document.querySelectorAll('a[href*="/u/"]').forEach(a => {
  const h = a.getAttribute('href') || '';
  if (!h || seen.has(h)) return;
  let card = a;
  for (let i = 0; i < 5 && card.parentElement; i++) {
    card = card.parentElement;
    if (card.className && /live-card/i.test(card.className)) break;
  }
  const t = (card.innerText || '').trim().replace(/\n+/g, ' | ');
  if (!t) return;
  seen.add(h);
  out.push({h: h, t: t.slice(0, 160)});
});
return out;
"""

JS_SNAP = r"""
const box = document.querySelector('.chat-history');
if (!box) return null;
const w = box.querySelector('.wrapper') || box;
const out = [];
w.querySelectorAll('.comment-cell').forEach(c => {
  let txt = '';
  c.querySelectorAll('*').forEach(n => {
    if (n.children.length === 0) {
      if (n.tagName === 'IMG') txt += (n.getAttribute('alt') || '');
      else txt += (n.textContent || '');
    }
  });
  txt = txt.trim();
  if (txt) out.push(txt);
});
return out;
"""

JS_ALIVE = r"""
const v = document.querySelector('video');
const body = (document.body.innerText || '').slice(0, 6000);
return {
  hasVideo: !!v,
  ready: v ? v.readyState : -1,
  ended: /直播已结束|主播已离开|暂未开播|页面不存在|直播间不存在/.test(body),
  throttle: /请求过快/.test(body),
  title: document.title || '',
};
"""


def parse_hot(text: str) -> int:
    best = 0
    for m in re.finditer(r"([\d.]+)\s*([万wW]?)", text):
        try:
            v = float(m.group(1))
        except ValueError:
            continue
        if m.group(2):
            v *= 10000
        best = max(best, int(v))
    return best


def is_gamey(title: str) -> bool:
    low = (title or "").lower()
    return any(h in low for h in GAME_HINTS)


def load_rooms() -> list[dict]:
    try:
        with open(ROOMS_PATH, encoding="utf-8") as f:
            return json.load(f).get("rooms", [])
    except Exception:
        return []


def save_rooms(rooms: list[dict]) -> None:
    os.makedirs(os.path.dirname(ROOMS_PATH), exist_ok=True)
    data = {"updated_at": time.strftime("%Y-%m-%d %H:%M:%S"), "rooms": rooms[:30]}
    with open(ROOMS_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def pick_fastest(min_rate: float = 3.0, prefer_non_game: bool = True) -> dict | None:
    """从缓存的候选列表里挑一个，不重新扫页面。

    min_rate 是门槛：低于这个速率的房间跑起来看板几乎不动，
    演示时会被当成程序坏了。宁可多花几秒再扫，也别挑个哑巴房间。
    """
    rooms = load_rooms()
    if not rooms:
        return None
    cand = [r for r in rooms if (r.get("rate") or 0) >= min_rate]
    if not cand:
        cand = rooms  # 全都不达标就退而求其次，总比没有强
    if prefer_non_game:
        ng = [r for r in cand if not is_gamey(r.get("title"))]
        if ng:
            cand = ng
    return sorted(cand, key=lambda r: r.get("rate") or 0, reverse=True)[0]


def scan(top_n: int = 8, secs: float = 20.0, headless: bool = False,
         quiet: bool = False, gap: float = 4.0) -> list[dict]:
    """扫首页房间，返回按弹幕速率排序的候选列表（含已下播的，rate=0）。

    gap 是房间之间的间隔秒数。**这个不能省**：同一 IP 连续 get 十几个直播间，
    快手会在弹幕区回「请求过快，请稍后重试」并冻结内容，之后所有房间都测成
    0 条/分——看起来像采集器坏了，其实是自己把配额刷爆了（实测踩过）。
    一旦探到限流就整轮中止，别继续撞。
    """
    from DrissionPage import ChromiumPage

    def log(*a):
        if not quiet:
            print(*a, flush=True)

    co, name = make_browser_options(
        headless=headless,
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
    )
    co.set_argument("--autoplay-policy=no-user-gesture-required")
    co.set_argument("--disable-background-timer-throttling")
    log(f"[browser] {name}")
    page = launch_page(co)
    try:
        page.get("https://live.kuaishou.com/")
        time.sleep(5)
        for _ in range(2):
            page.run_js("window.scrollBy(0, 1600); return 1;")
            time.sleep(1.5)
        cards = page.run_js(JS_CARDS) or []
        log(f"[cards] 首页捞到 {len(cards)} 个房间")
        ranked = sorted(cards, key=lambda c: parse_hot(c["t"]), reverse=True)

        out: list[dict] = []
        throttled_hit = False
        for idx, c in enumerate(ranked[:top_n]):
            if idx:
                time.sleep(gap)   # 别贴着上一个房间打，容易被判成爬虫
            url = ("https://live.kuaishou.com" + c["h"]
                   if c["h"].startswith("/") else c["h"])
            item = {"url": url, "title": "", "rate": 0.0, "hot": parse_hot(c["t"])}
            try:
                page.get(url)
                time.sleep(4)
                try:
                    v = page.ele("css:video", timeout=2)
                    if v:
                        v.click()
                except Exception:
                    pass
                time.sleep(2)

                alive = page.run_js(JS_ALIVE) or {}
                item["title"] = (alive.get("title") or "")[:60]
                if alive.get("throttle"):
                    # 已经限流了，这一轮测什么都是 0，继续扫只会更糟
                    item["throttled"] = True
                    out.append(item)
                    log("  [throttle] 命中限流「请求过快」，本轮中止扫描")
                    log("             等 10~30 分钟再试，或换条网络")
                    throttled_hit = True
                    break
                if alive.get("ended") or not alive.get("hasVideo"):
                    log(f"  [dead] {url}  {item['title'][:24]}")
                    out.append(item)
                    continue

                a = page.run_js(JS_SNAP)
                if a is None:
                    log(f"  [skip] {url} 无弹幕区")
                    out.append(item)
                    continue

                t0 = time.time()
                while time.time() - t0 < secs:
                    time.sleep(2)
                b = page.run_js(JS_SNAP) or []
                base = set(a)
                new = [x for x in b if x not in base]
                item["rate"] = round(len(new) / secs * 60, 1)
                if alive.get("throttle"):
                    item["throttled"] = True
                log(f"  [test] {item['rate']:>5.1f}/分  新增{len(new):>2}  "
                    f"{url}  {item['title'][:26]}")
            except Exception as e:
                log(f"  [test] {url} ERR {type(e).__name__}: {e}")
                out.append(item)

        out.sort(key=lambda r: r.get("rate") or 0, reverse=True)
        # 限流那一轮的结果全是 0，写进缓存等于把上一份好名单也毁了
        if throttled_hit and not any(r.get("rate") for r in out):
            log("  [skip] 本轮全 0，不覆盖已有候选列表")
        else:
            save_rooms(out)
        return out
    finally:
        try:
            page.quit()
        except Exception:
            pass


def main(argv: list[str]) -> int:
    args = [a for a in argv[1:] if not a.startswith("--")]
    flags = {a for a in argv[1:] if a.startswith("--")}

    if "--list" in flags:
        rooms = load_rooms()
        if not rooms:
            print("候选列表是空的，先跑一次扫描")
            return 1
        print(f"候选房间（{ROOMS_PATH}）")
        for r in rooms:
            mark = "游戏" if is_gamey(r.get("title")) else "  "
            print(f"  {r.get('rate', 0):>6.1f}/分  {mark}  {r['url']}  {r.get('title', '')[:36]}")
        return 0

    if "--pick" in flags:
        r = pick_fastest()
        if not r:
            print("没有可用候选，先跑一次扫描")
            return 1
        print(r["url"])
        return 0

    top_n = int(args[0]) if args else 8
    secs = float(args[1]) if len(args) > 1 else 20.0
    gap = float(args[2]) if len(args) > 2 else 4.0
    rooms = scan(top_n=top_n, secs=secs, headless="--headless" in flags, gap=gap)
    best = rooms[0] if rooms else None
    if best and best.get("rate"):
        print(f"\n[best] {best['rate']:.1f}/分  {best['url']}  {best['title'][:30]}")
    elif any(r.get("throttled") for r in rooms):
        print("\n[best] 本轮被限流，没有可信结果。等一会儿再扫。")
    else:
        print("\n[best] 没扫到能用的房间")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
