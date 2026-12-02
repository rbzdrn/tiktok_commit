# 抖音 / 快手弹幕实时监听 + 直播中控台

打开网页直播间，把弹幕实时抓出来。不逆向、不抓 WebSocket、不解 protobuf。

**只想看弹幕** → `python danmaku_live.py`；
**要整个中控台（分类 + 话术 + 看板）** → `python start.py 直播间地址`。

## 目录结构

| 目录 / 文件 | 放什么 | 启动方式 |
|---|---|---|
| `start.py` | **统一入口：中控台**（= `python -m agent.main`） | `python start.py <直播间>` |
| `agent/` | 直播中控台 | `python -m agent.main` |
| `douyin/` | 抖音采集、词云、选房 | `python douyin/start.py` |
| `kuaishou/` | 快手采集（DOM / WS / 直连）、选房 | `python kuaishou/start.py` |
| `danmaku_base.py` | 两个平台共用的数据结构与输出管道 | — |
| `danmaku_live.py` | 跨平台实时监看（终端 + 网页） | `python danmaku_live.py` |

## 最常用的一条命令

```
python start.py https://live.douyin.com/230676653156
```

启动后终端打横幅（看板地址、直播间、平台、模式、审计文件），
并自动打开**看板 + 直播间**两个页面。改直播间就是 Ctrl+C 换一个地址重跑。

## 跑起来

```
.\.venv\Scripts\python.exe douyin\start.py
```

房间号改 [douyin/douyin_danmaku.py](douyin/douyin_danmaku.py) 顶部配置区的 `DEFAULT_ROOM`，
或者命令行直接给：

```
.\.venv\Scripts\python.exe douyin\start.py 871442823764 --http 8899
```

## 常用参数

| 参数 | 作用 |
|---|---|
| `room` | 直播间号或网址，不给就用 `DEFAULT_ROOM` |
| `--duration` | 跑多少秒，0（默认）是一直跑 |
| `--out` | CSV 路径，默认 `danmaku.csv` |
| `--jsonl` | 同时写一份 JSONL |
| `--http` | 起 HTTP 接口，如 `--http 8899` |
| `--interval` | 取数据间隔，默认 0.15 秒 |
| `--headless` | 无头模式（部分房间不出弹幕） |
| `--user-data` | Chrome 用户目录，想带登录态时用 |
| `--quiet` | 不逐条打印 |

## 三种接法

**命令行常驻** —— 上面那样，Ctrl+C 停。

**当库用**

```python
from douyin.douyin_danmaku import DanmakuListener

mon = DanmakuListener(room="213378626117", verbose=False)

@mon.on_message
def handle(msg):
    print(msg.kind, msg.nickname, msg.content)

mon.start()
# ...
mon.stop()
```

**HTTP**

- `GET /health` — 总数、分类统计、重连次数、运行秒数
- `GET /danmaku?since=<epoch_ms>&kind=chat` — 增量拉
- `GET /stream` — SSE，弹幕来了推 `data: {...}`，空闲 15 秒一个心跳

## 原理

抖音网页直播间的弹幕本来就渲染进 DOM：`.webcast-chatroom___list` 里不断插入
`.webcast-chatroom___item` 节点。所以用 DrissionPage 起真实 Chrome 打开直播间，
注入 `MutationObserver` 盯着节点新增，解析后送进 Python 侧缓冲区。

平台改协议不影响这边，只有改 DOM 结构才会。耦合点就两行：
`SEL_CHATROOM` / `SEL_LIST`（[douyin/douyin_danmaku.py:44](douyin/douyin_danmaku.py#L44) 附近）。

## 输出字段

`ts, epoch_ms, room_id, msg_id, kind, nickname, content, raw, latency_ms`

`kind` 取值：`chat` / `enter` / `follow` / `gift` / `like` / `system` / `unknown`。
`latency_ms` 是从节点插入 DOM 到进 Python 的端到端耗时，实测 p50 约 100ms。

## 已知问题

- 隔夜常驻没实测过，跨直播间的重连路径是纸面逻辑。
- 抖音改类名就得回来改选择器。
- 冷门房间弹幕很少，压测要挑人气高的娱乐/游戏直播间（`douyin/pick_room.py` 可以列）。

---

# 实时弹幕词云

[douyin/douyin_danmaku.py](douyin/douyin_danmaku.py) 的搭档：[douyin/live_wordcloud.py](douyin/live_wordcloud.py)。
把最近 N 分钟的弹幕分词、统计词频、重画词云，在浏览器里自动刷新。

## 跑起来

```
.\.venv\Scripts\python.exe -X utf8 -m douyin.live_wordcloud
```

浏览器开 `http://127.0.0.1:8901`。

不想连直播间，先看效果：

```
.\.venv\Scripts\python.exe -X utf8 -m douyin.live_wordcloud --demo --http 0 --save demo.png
```

## 参数

| 参数 | 作用 |
|---|---|
| `room` | 直播间号，不给就用 `DEFAULT_ROOM` |
| `--http` | 网页端口，默认 8901，`0` = 不开 |
| `--window` | 统计时间窗（秒），默认 300 |
| `--refresh` | 重画间隔（秒），默认 3 |
| `--max-words` | 最多几个词，默认 150 |
| `--save` | 额外把最新一张图存到磁盘 |
| `--save-every` | 每多少秒存一次（0 = 只在退出时存） |
| `--duration` | 跑多久，0 = 一直跑 |
| `--demo` | 用内置假弹幕演示 |

## 接口

- `GET /` — 自动刷新的网页（左词云、右 TOP 词榜）
- `GET /wc.png` — 当前词云图
- `GET /api/state?v=N` — 版本号没变返回 304，省流量
- `GET /api/top?n=50` — 词频 JSON

## 怎么过滤的

jieba 分词后，单字、纯数字、`@提及`、链接、口头语（"哈哈""就是""刚才"）、
直播间套话（"主播""小黄车""关注"）全丢掉。只统计 `kind == "chat"`——
进场消息全是"来了"，混进来会把词云吃满。

滑动窗口用 deque 存 `(时间戳, 词列表)`，新词 +1、过期 -1，不用每次全量重算。

## 已知问题

- 中文必须有 `msyh.ttc` 之类字体，找不到会显示方块。
- 新梗/黑话 jieba 切不准，得自己加词典。实测游戏黑话（振刀、猛蓄、胡桃）还行。
- 一个 `WordStats` 只对应一个房间，多房间聚合得改。

---

# 直播中控台 Agent

`agent/` 是一整套：抓弹幕 → 分类意图 → 查知识库/套模板生成话术 → 四道风控闸 →
发送（或只上屏）→ 记账 → 在看板上实时可视化。需求推导见
[docs/需求分析_v2.md](docs/需求分析_v2.md)，代码是那份文档的实现
（[docs/需求分析_v1.md](docs/需求分析_v1.md) 已作废，仅留作变更记录）。

## 跑起来

**只读模式（审核期用）**——生成话术但不发送，主指标是「拟应答率」：

```
.\.venv\Scripts\python.exe -X utf8 -m agent.main --shadow --demo
```

**演练模式**（不连浏览器、只上屏，用 41 句内置假弹幕打满六类意图）

```
.\.venv\Scripts\python.exe -X utf8 -m agent.main --demo
```

**真实直播间**（抓真实弹幕，仍然生成但不发送）

```
.\.venv\Scripts\python.exe -X utf8 start.py https://live.douyin.com/230676653156 --shadow
```

`start.py` 是根目录的统一入口，跟 `python -m agent.main` 完全一样。
最常用的一条命令就是在终端里把直播间地址跟在后面：

```
python start.py 230676653156                  # 裸号：会追问一句是抖音还是快手
python start.py https://live.douyin.com/230676653156
```

启动后终端会打出一块横幅，里面有**看板地址**（端口被占会自动顺延，
横幅上是实际在用的那个）、直播间、平台、发送模式和审计文件路径。
默认还会把**看板和直播间两个页面**一起用默认浏览器打开——
把看板摆在副屏当背景、手机或另一个窗口看直播间，
不用自己想开哪几个标签页。不想要直播间那个页面就加 `--no-open-room`，
两个都不开就 `--no-open`。

不带房间号启动会先问你一句，直接粘贴直播间地址（或快手号 / 抖音号）回车即可：

```
[room] 直播间> https://live.kuaishou.com/u/130705998319
```

回车 = 用配置里那个；粘贴带 `kuaishou.com` / `douyin.com` 的地址会自动切平台；
只给裸号会追问一句是快手还是抖音（猜错会静默跑成 0 条，所以不猜）。
后台/定时启动加 `--no-ask` 跳过提问，也可以直接把地址当参数传
（位置参数和 `--room` 两种写法都认）：

```
.\.venv\Scripts\python.exe -X utf8 start.py --shadow "https://live.kuaishou.com/u/Ty66699987"
.\.venv\Scripts\python.exe -X utf8 start.py --shadow --room "https://live.douyin.com/230676653156"
```

加 `--live-send` 才会真的往直播间发送。

三种发送模式的区别是**「发没发出去」这一列诚实不诚实**：

| 模式 | 参数 | 发送结果 | 主指标 |
|---|---|---|---|
| `shadow` | `--shadow` | `shadowed`（没发） | 拟应答率：话术合格就算 |
| `dry_run` | 默认 | `sent`（假装发了） | 自动应答率 |
| `live` | `--live-send` | `sent` / `send_failed` / `send_unverified` | 自动应答率 |

拿 `dry_run` 顶 `shadow` 是错的：它会把 `answered` 撑起来，自动应答率看着很漂亮，
但一条都没真发出去。审核期要的是诚实——话术质量可以评估，发送是事实。

## 参数

| 参数 | 作用 |
|---|---|
| `room` | 直播间地址或 id，不给就用 `agent/data/config.json` 里的 |
| `--room` | 同上，等价于位置参数（`--room` 写法也认） |
| `--platform` | `kuaishou` / `douyin`；不传则按 room 地址自动判断，认不出用配置里的 |
| `--ask-room` | 启动前提示输入房间号（不给 room 参数时默认就会问） |
| `--no-ask` | 不问，直接用参数或配置里的房间（后台/定时启动用） |
| `--port` | 看板端口，默认 8902；**只在显式指定时才严格要求**，不指定就自动找空端口 |
| `--demo` | 假弹幕演示，不启动浏览器 |
| `--demo-speed` | 假弹幕平均间隔秒，默认 1.2 |
| `--duration` | 跑多少秒后退出，0 = 一直跑 |
| `--headless` | 无头浏览器 |
| `--user-data` | 浏览器用户目录（要登录态时用） |
| `--source` | 快手弹幕来源：`ws`（默认，WebSocket 旁路）/ `dom`（页面轮询）；抖音没有 ws 版 |
| `--shadow` | 只读：生成但不发送（审核期/别人直播间） |
| `--live-send` | 真发送（默认演练） |
| `--no-open` | 不自动打开浏览器（看板和直播间都不开） |
| `--no-open-room` | 只开看板，不额外打开直播间网页 |
| `--audit` | 指定审计 CSV 路径 |
| `--no-audit` | 不写审计文件 |

## 一条弹幕怎么走完的

```
DanmakuListener  ──收──▶  core.handle_message
                            ├ 非 chat（进场/点赞/礼物）→ 只进统计，直接返回
                            ├ ① 分类  规则(0.95) → bigram 相似(≤0.85) → LLM 兜底
                            ├ ② 记「主播当前在讲哪款」（每条弹幕都扫一遍）
                            ├ ③ order 意图（"上链接"）→ 只上屏提醒，不答
                            ├ ④ 闸 A 意图白名单（先拦，省一次生成）
                            ├ ⑤ 生成  知识库填槽 ▸ 模板 ▸ 不命中就反问
                            ├ ⑥ 闸 B 频率 / C 词表 / D 冷却（连拟发送文本一起审）
                            ├ ⑦ 发送  shadow 只记账 / dry_run 上屏 / live 真发+回读
                            └ ⑧ 记账  内存指标 + 审计 CSV 追加一行
```

六类意图和处置：`product_qa` 商品咨询 ✅自动 / `social` 互动话术 ✅自动 /
`order` 下单驱动 ⚠️只读不发 / `chitchat` 闲聊 ❌ / `hostile` 恶意 ❌拦截 /
`unknown` 未判定 ❌。

## 看板

单文件内嵌 HTML，零前端构建，1.5 秒 fetch 自刷新。左边六个 KPI 卡，中间
弹幕/回复趋势折线 + 意图分布环形，右边风控闸况、转化漏斗、事件告警、实时弹幕流。
带「模拟」角标的卡片（GMV、单价、漏斗）是假数据，因为抖音页面不给这些。

- `GET /` — 中控台
- `GET /api/state` — 当前全量状态 JSON
- `GET /audit.csv` — 下载本场审计 CSV
- `POST /api/control` — `{"paused": true}` 暂停/恢复自动接管

## 审计与复盘

每场一个文件：`agent/data/audit_<时间戳>.csv`，26 列，含弹幕原文、意图与判定依据、
回复文本与来源、被哪道闸拦的、发送结果、三段耗时。一进来就 flush，Ctrl+C 不丢。

事后出复盘汇总（不给文件名就用最新的那份）：

```
.\.venv\Scripts\python.exe -X utf8 -m agent.audit
.\.venv\Scripts\python.exe -X utf8 -m agent.audit agent/data/audit_20261127_165149.csv
```

输出自动应答率、意图分布、拦截原因分布、发送结果分布、三段平均耗时。

## 指标口径（这几个是坑）

- **自动应答率 = 已答 / 需答**。分母只算 `msg_kind == "chat"` 且意图在白名单里的，
  **包含被风控拦掉的**——把拦截的从分母里剔出去，指标立刻好看，那是作弊。
- **拟应答率 = 拟答 / 需答**。话术生成合格且过闸就算，跟发没发无关。只读跑的主指标，
  故意和自动应答率分开报：真发不出去是权限问题，不是 Agent 能力问题。
- **互动率是代理**。只给进场不给离场，只能算「自动回复后 30 秒内本人又说话」
  的比例，是相关性不是因果，看板上标了「非因果」。
- **停留时长不做归因**。个人停留是右截断的（潜水用户 Δ=0）只能报 `≥`；整场平均用
  Little 定律 `W = L̄ / λ` 覆盖潜水用户，但进场消息被折叠导致 λ 低估、W 高估，只能报 `≤`。
  两套并列报，差值本身就是「进场消息完整度」。要谈「提升」得做 A/B 对照，单账号单场做不到。
- **响应延迟**报 p50/p95，并拆成分类 / 生成 / 发送三段，哪段慢一眼看得出来。
  样本取「走完决策链路的聊天弹幕」，不取「已发送」——只读模式一条都发不出去，
  按已发送取样会让延迟恒为 0。

## 风控四道闸

顺序固定，前一道过了才看后一道：

| 闸 | 拦什么 |
|---|---|
| A 意图白名单 | 非 `product_qa` / `social` 一律不回 |
| B 频率 | 全局令牌桶 + 单用户令牌桶 + 每小时硬上限 |
| C 词表 | 用户原话含导流/辱骂/涉政/医疗/金融 → 拦；拟发送话术含绝对化用语 → 改写 |
| D 冷却期 | 同一用户 60 秒内只答一次 |

参数在 `agent/data/config.json`，`--demo` 会在内存里放宽（不写回文件，免得
演练一次把线上参数带歪）。

## 已知问题

- 商品是 4 个模拟 SKU，知识库得替成真实商品表才算上线。
- 真实发送（`--live-send`）还没在真实直播间验证过，`LiveSender` 的选择器是
  按 DOM 猜的，第一次用必须人盯着。快手的 `.chat-input` / `.chat-input-btn` 尤其没验过。
- 意图分类是规则 + 字符 bigram，游戏黑话和梗基本落到 `unknown`。要提升得靠
  LLM 兜底（`agent/data/config.json` 里 `llm.enabled` 打开并配 `DSH_LLM_KEY`）。
- 弹幕量上千条/分钟时 Python 侧单线程处理会积压，得加队列。
- 快手网页端没有可见的点赞计数，`likes` 恒为 null；在线人数取 `.billboard .top-count`。

### 别开两个实例抢同一个浏览器

一个历史 bug，现在已修，但值得知道它长什么样：采集器原来固定用 DrissionPage
默认的 `9222` 调试端口和同一个配置目录。Edge 发现 profile 已经被占用时，**新进程
只把网址转交给旧实例就退出了**，调试端口压根不开，上层却照样能附加成功——表现是
「看板有数据，但房间不是你输的那个」，或者直接卡 15 秒报。
现在 `danmaku_base.free_tcp_port()` 每次挑空闲端口、`claim_profile()` 会检测配置
目录是否被活着的浏览器占用（占用就自动换 `<dir>-<pid>`），三个采集器启动后还会
校验一次浏览器是否真停在目标房间。启动日志里那行
`[browser] edge port=127.0.0.1:9223 profile=...` 就是用来确认这件事的。

## Windows 上必须关浏览器沙箱（否则一条都抓不到）

`danmaku_base.make_browser_options()` 在 Windows 上会固定加上 `--no-sandbox`。
不是图省事，是不加就完全用不了：

浏览器调试端口能连上、`/json/version` 能取到版本、`Target.attachToTarget`
也能拿到 sessionId，但**任何带 sessionId 的 `Runtime.evaluate` 都永远不回包**，
DrissionPage 初始化第一步 `Page.getFrameTree` 直接卡到超时。表面现象是

```
TimeoutError: 浏览器调试端口 127.0.0.1:9222 15 秒内未就绪
```

看着像端口没起来，其实是端口起来了、CDP 被沙箱挡住了。实测 Edge 158.0.4370.45
和 Chrome 158.0.8127.89 都是这样，加 `--no-sandbox` 后立刻恢复（抖音直播间能拿到
30+ 个弹幕节点，延迟 p50 几十毫秒）。

排查时容易走错的方向（都验证过、都不是原因）：系统代理、Edge 企业策略、Fiddler
监听 8888、Windows 保留端口段、IFEO 劫持、第三方安全软件。

代价是渲染进程不再隔离。这个项目只在本机跑采集、不加载陌生页面，可以接受；
如果你要把它放到别的环境，记得评估这个风险。


---

# 实时弹幕监看（danmaku_live.py）

只负责「看」：把采集到的弹幕一条条打在终端，同时开一个网页。不分类、不回话。
要做中控台用 `agent.main`，要原始数据用 `python -m kuaishou.kuaishou_danmaku`。

## 跑起来

```bash
# 假弹幕，不开浏览器，验证界面
python danmaku_live.py --demo --http 8903

# 指定房间
python danmaku_live.py https://live.kuaishou.com/u/WZJ54321 --http 8903

# 让它自己挑一个弹幕最密的房间（推荐：快手上下播换得勤）
python danmaku_live.py --auto-room --http 8903

# 候选列表空了，重扫首页（约 20 秒/房，容易被限流，别频繁跑）
python danmaku_live.py --scan --auto-room
```

## 房间状态（为什么 0 条）

0 条弹幕有四种完全不同的原因，界面上会明确区分，不要猜：

| state | 含义 | 该怎么办 |
|---|---|---|
| `ok` | 正常，只是没人说话 | 等，或换个热闹的房间 |
| `ended` | 直播间已结束 | 换房间（监听会自动停） |
| `throttled` | 被快手限流，弹幕区冻在「请求过快」 | 换网络/等 10~30 分钟，别继续刷 |
| `stalled` | 视频没在播（`readyState=0`） | 刷新页面 |

**限流是真的会自己造出来**：同一 IP 连续 `get` 十几个直播间，之后所有房间都测成
0 条/分，看起来像采集器坏了。所以 `room_picker.scan()` 一探到 `throttled` 就整轮
中止，并且不覆盖已有的候选列表（全 0 的结果没有保存价值）。

## 选房间（kuaishou/room_picker.py）

```bash
python -m kuaishou.room_picker 6 20      # 扫首页 6 个房间，每房 20 秒，写候选列表
python -m kuaishou.room_picker --list    # 看当前候选
python -m kuaishou.room_picker --pick    # 挑一个（只读缓存，不开浏览器）
```

候选列表落在 `agent/data/rooms.json`。测速率必须用**文本 diff**，不能数 DOM
节点：快手的 `.comment-cell` 恒定 20~24 条（循环复用），数节点永远测不出速率。


