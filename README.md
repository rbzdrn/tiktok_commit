# 直播弹幕中控台（抖音 / 快手）

用真实浏览器打开直播间（抖音走 DOM，快手可走 DOM 或 WebSocket 旁路）→ 意图分类 → 知识库/模板/模型生成回复 → 风控 → 发送 → 看板与审计。

抖音不逆向协议、不抓 WebSocket、不解 protobuf；快手可选 WS 旁路，只复制页面自己已建立的连接，不裸连签名。平台改协议不影响，只有改 DOM 结构才需要动选择器。

**当前运行配置（`agent/data/config.json`）**：抖音、真实发送（`send.mode = live`）、看板端口 `8977`；`room_id`、`self_nickname` 和商品白名单 `commerce.rooms` 都是占位值，使用前改成你自己的。

> 代码里的内置默认值是快手 / `dry_run` / `8902`，但仓库里的 `config.json` 会覆盖它们。以 `config.json` 为准。

## 现在能做什么

- **实时采集**：抖音 / 快手网页直播间弹幕、进场、点赞、礼物；关注消息仅抖音。
- **自动回复**：商品咨询、互动闲聊、促单话术；规则优先，字符相似度兜底，模型可选。
- **欢迎 / 送别**：抖音支持进场欢迎和离开送别；快手支持进场欢迎，无离开事件。
- **真实发送**：抖音已验证；输入框定位 → 输入 → 回车 → 回读校验。
- **看板**：弹幕流、回复、在线人数、活跃观众、礼物、评论情感、违规提醒、趋势图。
- **商品页**：独立 `/products` 页面，读取 `agent/data/products.json` 快照（当前为空，页面显示空状态）。
- **审计**：每场一个 26 列 CSV，记录原文、意图、话术、拦截原因、发送结果和三段耗时。

## 平台能力对照

| 能力 | 抖音 | 快手 |
|---|---|---|
| 采集方式 | DOM（MutationObserver） | DOM，或 WebSocket 旁路（`--source ws`，默认） |
| 采集延迟 | 约 80–150ms | DOM 约 80–150ms；WS 毫秒级 |
| 消息类型 | `chat` / `enter` / `leave` / `follow` / `gift` / `like` / `system` | DOM：`chat` / `enter` / `gift` / `like` / `system`；WS：`chat` / `system` / `like` / `gift` / 分享 |
| 发送 | 已真实验证 | 输入框与发送按钮选择器已配置，当前主要在抖音回归 |
| 进场欢迎 | 支持 | DOM 模式支持；WS 模式没有进场事件，不触发 |
| 离开送别 | 支持（离开事件可能漏渲染） | 不支持（两个采集器都没有 `leave` 事件） |
| 商品知识库 / 带货话术 | 支持（白名单房间） | 支持（白名单房间） |
| 商品页 `/products` | 读取抖音商品快照 | 同一份快照，快手场景不适用 |
| 在线人数 | 页面读取 | 页面读取 |
| 点赞数 | 页面读取 | 网页端没有点赞计数，显示 `—` |
| 实时词云 | 支持（`douyin/live_wordcloud.py`） | 不支持 |
| 选房工具 | `douyin/pick_room.py` | `kuaishou/room_picker.py` |

共同能力：意图分类、知识库 / 模板 / 模型回复、四道风控、审计 CSV、看板、暂停 / 恢复。

`--source` 只对快手生效；抖音没有 WS 版采集器。

### 抖音已实现

- **采集**：DOM 方案，监听 `.webcast-chatroom___list` / `.webcast-chatroom` 下新增的 `.webcast-chatroom___item`；`MutationObserver` + 每 `150ms` 一次 `JS_DRAIN`；页面刷新/断流自动重新注入；Python 侧去重；统计每条从渲染到进 Python 的延迟。
- **消息类型**：`chat` / `enter` / `leave` / `follow` / `gift` / `like` / `system`。
- **页面数据**：在线人数、点赞数、标题。
- **发送**：定位 `.webcast-chatroom___input-container .zone-container`，`click → clear → input → Enter`；失败才点发送按钮；发送后每 `100ms` 回读，最多 `3s`；结果分 `sent` / `send_unverified` / `send_failed`，不重试。
- **互动**：进场欢迎、离开送别（带限流）；商品知识库 / 模型兜底；白名单房间才生成带货话术。
- **配套**：看板、`/products` 商品页、审计 CSV、实时词云、`douyin/pick_room.py` 选房。
- **纯监听**：`python douyin/start.py --listen-only <房间>`。

### 快手已实现

- **采集 A（DOM）**：`.chat-history` / `.comment-cell`；用元素身份去重（WeakMap）；表情从 `<img alt>` 还原；识别 `chat` / `enter` / `gift` / `like` / `system`。
- **采集 B（WS 旁路，`--source ws` 默认）**：劫持页面 `window.WebSocket` 复制二进制帧，Python 侧解 protobuf；毫秒级延迟；识别 `chat` / `system` / `like` / `gift` / 分享；在线人数、点赞数从推送帧里取。
- **发送**：`.comment-input textarea` / `textarea[placeholder*='说点什么']` + `.submit-button`，同样优先 Enter、回读校验；选择器已配置，但当前主要在抖音回归。
- **互动**：进场欢迎（仅 DOM 模式）；没有离开事件，不发离开送别；没有关注事件。
- **页面数据**：在线人数取 `.billboard .top-count`；网页端无点赞计数，显示 `—`。
- **配套**：看板、审计 CSV、商品知识库、`kuaishou/room_picker.py` 选房；不支持实时词云。
- **纯监听**：`python kuaishou/start.py --listen-only <房间>`。

## 快速开始

```powershell
# 仓库已带 .venv，直接用
.\.venv\Scripts\python.exe -X utf8 start.py
```

不传直播间地址时，会提示你粘贴；直接回车则使用 `agent/data/config.json` 里的 `room_id`。

启动后终端打印横幅（看板地址、直播间、平台、发送模式、商品上下文、审计文件），并自动打开看板和直播间两个页面。

看板：`http://127.0.0.1:8977/`

首次使用需要准备三样东西：

| 需要 | 说明 |
|---|---|
| 登录态 | 抖音登录态保存在 `.edge-douyin` 目录；没有就按浏览器提示扫码一次 |
| 模型 key | 环境变量 `DSH_LLM_KEY`，或 `agent/data/llm_key.txt`（不随仓库分享） |
| 依赖 | `.venv` 已包含 DrissionPage 等依赖；重建用 `uv sync` 或 `pip install -e .` |

项目没有 `requirements.txt`：依赖声明在 [`pyproject.toml`](pyproject.toml)，精确版本锁在 `uv.lock`。用 `uv sync` 安装即可。

## 入口脚本的区别

| 入口 | 行为 |
|---|---|
| `start.py`（根目录，推荐） | 统一入口，等价于 `python -m agent.main`，开中控台 |
| `douyin/start.py` | **默认也开中控台**；加 `--listen-only` 才只做纯监听 |
| `kuaishou/start.py` | 同上，默认中控台；`--listen-only` 走纯监听 |
| `python -m agent.main` | 与根 `start.py` 完全相同 |
| `danmaku_live.py` | 旧版跨平台监看工具（终端 + 网页），**不是中控台主路径**，见文末附录 |

`douyin/start.py` / `kuaishou/start.py` 的 `--http` 参数会自动转换成中控台的 `--port`；纯监听模式（`--listen-only`）才使用自己的 `--http`。

## 常用参数

| 参数 | 作用 |
|---|---|
| `room` / `--room` | 直播间地址或 id；不给就用 `config.json` 里的 `room_id` |
| `--platform` | `douyin` / `kuaishou`；不传则按 room 地址自动判断 |
| `--port` | 看板端口。**显式指定时端口被占会直接报错**；不指定时从 `8977` 开始自动找空端口（最多顺延 20 个） |
| `--demo` | 假弹幕演示，不启动浏览器；只在内存放宽风控 |
| `--demo-speed` | 假弹幕平均间隔秒，默认 `1.2` |
| `--duration` | 跑多少秒后退出，`0` = 一直跑 |
| `--headless` | 无头浏览器（部分直播间不出弹幕） |
| `--user-data` | 浏览器用户目录 |
| `--source` | 快手弹幕来源：`ws`（默认）/ `dom`；抖音只有 DOM |
| `--shadow` | 只读：生成话术但不发送，并写回 `config.json` |
| `--live-send` | 切到真实发送，并写回 `config.json` |
| `--test-send` | 启动后先发一条指定文本，验证发送链路 |
| `--max-sends` | 发送成功达到 N 条后停止发送（测试用，`0` = 不限） |
| `--llm-only` | 跳过知识库/模板，只让模型回复（测试用） |
| `--send-interval` | 全局发送最小间隔，仅本次进程生效 |
| `--allow-self-events` | 允许机器人自己的进场/离开触发欢迎/送别（正式直播不要开） |
| `--ask-room` / `--no-ask` | 启动前询问房间 / 不询问（后台、定时任务用 `--no-ask`） |
| `--no-open` / `--no-open-room` | 两个页面都不自动打开 / 只开看板 |
| `--audit` / `--no-audit` | 指定审计 CSV 路径 / 不写审计 |

示例：

```powershell
# 只读观察别人的直播间
.\.venv\Scripts\python.exe -X utf8 start.py https://live.douyin.com/123456789 --shadow

# 后台跑，不提问、不开页面
.\.venv\Scripts\python.exe -X utf8 start.py --no-ask --no-open

# 验证发送链路（会真的发一条）
.\.venv\Scripts\python.exe -X utf8 start.py --test-send "测试发送，请忽略"
```

## 一条弹幕怎么走完

```
DanmakuListener ──收──▶ AgentCore.handle_message
                          ├ 非 chat（进场/点赞/礼物/关注）→ 只进统计，必要时欢迎/送别
                          ├ ① 分类    规则(0.95) → 字符 bigram 相似(0.5~0.85) → 模型可选兜底
                          ├ ② 记商品上下文（每条弹幕都扫一遍当前商品）
                          ├ ③ 意图不在风控白名单 → 直接拦，不生成
                          ├ ④ 生成    知识库固定问答 ▸ 模板 ▸ 模型 ▸ 不命中就反问
                          ├ ⑤ 风控    频率 / 词表 / 冷却（连拟发送文本一起审）
                          ├ ⑥ 发送    shadow 只记账 / dry_run 上屏 / live 真发 + 回读
                          └ ⑦ 记账    内存指标 + 审计 CSV 追加一行
```

六类意图：

| 意图 | 当前处置 |
|---|---|
| `product_qa` 商品咨询 | 自动回复 |
| `social` 互动闲聊 | 自动回复 |
| `order` 下单驱动 | 生成促单话术并发送（受风控） |
| `chitchat` 纯闲聊 | 不回复 |
| `hostile` 恶意/辱骂 | 拦截，不回复 |
| `unknown` 未判定 | 不回复 |

## 采集原理（抖音）

抖音网页直播间的弹幕本来就会渲染进 DOM：

- 列表容器：`.webcast-chatroom___list` / `.webcast-chatroom`
- 单条消息：`.webcast-chatroom___item`

用 DrissionPage 启动真实 Edge 打开直播间，注入 `MutationObserver` 监听节点新增，解析后放进页面侧缓冲区；Python 侧每 `150ms` 调一次 `JS_DRAIN` 取走新消息。

输出字段：`ts, epoch_ms, room_id, msg_id, kind, nickname, content, raw, latency_ms`。

`kind` 取值：`chat` / `enter` / `leave` / `follow` / `gift` / `like` / `system` / `unknown`。

耦合点集中在 `douyin/douyin_danmaku.py` 顶部的选择器；平台改类名时只需要改这里。

## 发送原理（抖音）

所有发送逻辑在 [`agent/sender.py`](agent/sender.py)：

1. **定位输入框**：`.webcast-chatroom___input-container .zone-container`（contenteditable），另有 `div[data-placeholder*='互动']`、`[contenteditable='true']`、`textarea`、`[data-e2e='chat-input']` 作为兜底。
2. **输入**：`click()` → 清空 → `input(text)`。回车前有 `30ms` 缓冲。
3. **发送**：优先按 `Enter`；失败才去找 `.webcast-chatroom___send*` 按钮。
4. **回读校验**：发送后每 `100ms` 读一次弹幕列表的 `innerText`，最多 `3s`。

发送结果：

| 结果 | 含义 |
|---|---|
| `sent` | 回读到了这条弹幕，确认发出 |
| `send_unverified` | 没有报错，但 3 秒内没回读到 |
| `send_failed` | 无页面、无输入框或抛异常 |
| `shadowed` | 只读模式，没有发送 |

**不重试。** 发送失败只记日志和审计，避免重复刷屏。

### 自己的回声

机器人自己发的弹幕会重新出现在弹幕流里。`self_nickname` 命中时：

- 非提问：跳过；
- 提问：允许回复；
- 最近 180 秒内发过的原文：跳过。

## 意图分类

[`agent/classifier.py`](agent/classifier.py) 三级：

1. **规则**：正则命中直接给 `0.95`。
2. **字符 bigram 相似度**：把问句清洗后取相邻两字集合，算 Jaccard 相似度；阈值 `0.34`，命中后置信度 `0.5~0.85`。
3. **模型兜底**：默认关闭（`llm.classify = false`）。打开后分类会多等一次模型调用。

游戏黑话、新梗基本会落到 `unknown`，这是规则方案的已知上限。

## 知识库与模型兜底

知识库**不是向量 RAG**，是固定问答 + 别名正则匹配：

- 商品定义在 [`agent/kb.py`](agent/kb.py) 的 `PRODUCTS`；
- 问答内容在 [`agent/data/kb.json`](agent/data/kb.json)，外置 QA 会合并进来；
- 当前两款商品：

| 商品 | 价格 | 库存 |
|---|---|---|
| 天水花牛苹果 | 39.9 元 / 5 斤装 | 200 箱 |
| 天水红富士苹果 | 39.9 元 / 5 斤装 | 150 箱 |

共同话术：原价 59.9，中通/邮政包邮，两箱减 5 元，7 天无理由 + 坏果包赔。

**生成顺序**：

1. 别名/关键词命中固定问答 → 直接返回，约 `1.3s` 端到端；
2. 没命中但像商品问题 → 调模型，prompt 带当前商品、top-2 商品资料、前 4 条问答，约 `2.3s`；
3. 模型不可用/无 key → 退回反问或引导下单。

模型配置在 `config.json` 的 `llm` 段：`base_url`、`model`、`timeout`、`api_key_env`。

## 欢迎、送别与商品上下文

### 欢迎 / 送别

进场（`kind=enter`）触发欢迎，离开（`kind=leave`）触发送别。限流三档，参数在 `config.json` 的 `welcome`。

抖音两种事件都有；快手只有进场，没有离开事件，所以只发欢迎、不发送别。

| 限制 | 当前值 |
|---|---|
| 全局最小间隔 | 20 秒 |
| 同一用户冷却 | 600 秒 |
| 每小时上限 | 60 条 |

时长约 `1.5s`。离开事件不一定每条都渲染，漏掉属正常。

### 商品上下文白名单

`commerce.rooms` 决定哪些直播间启用商品知识库和带货话术：

- 默认是占位房间号 `000000000000`，改成你自己的直播间号后才会启用带货话术；
- 非白名单房间：`product_qa` / `order` 不生成商品话术，欢迎使用通用模板；
- 这样做是为了避免在别人的直播间答非所问（例如把「键盘多少钱」回成苹果价格）。

## 看板与接口

看板是单文件内嵌 HTML，零前端构建，每 `700ms` 拉一次 `/api/state`。

实际版式（对齐快手直播中控）：

- 左列：流量转化、流量分析、评论情感、违规提醒；
- 中列：直播热度、活跃观众动态；
- 右列：礼物记录、互动评论。

拿不到的数据不编：GMV、客单价、成交件数、收获音浪、新增粉丝、加粉丝团等，平台页面没给就显示 `—`。**看板目前没有 GMV 卡、转化漏斗卡和六个 KPI 卡。**

接口：

| 路径 | 说明 |
|---|---|
| `GET /` | 主看板 |
| `GET /products` | 独立商品页，30 秒刷新 |
| `GET /api/state` | 当前全量状态 JSON（指标、最近弹幕、趋势、事件、情感、审计路径） |
| `GET /api/products` | 商品快照 JSON |
| `GET /api/sentiment` | 评论情感 JSON |
| `GET /health` | 健康检查 |
| `GET /audit.csv` | 下载本场审计 CSV |
| `POST /api/control` | `{"paused": true}` 暂停/恢复自动接管 |

商品页读取 `agent/data/products.json` 快照，当前为空，页面显示「还没有商品数据」。需要时再把对应直播间的商品快照写回去；它和知识库里的苹果**不是同一套数据**。库存字段平台未返回时显示「库存未返回」。

## 审计与复盘

- 每场一个文件：`agent/data/audit_<时间戳>.csv`
- 26 列：弹幕原文、意图与判定依据、回复文本与来源、被哪道闸拦的、发送结果、三段耗时
- 写入即 flush，Ctrl+C 不丢

复盘汇总（不给文件名就用最新一份）：

```powershell
.\.venv\Scripts\python.exe -X utf8 -m agent.audit
.\.venv\Scripts\python.exe -X utf8 -m agent.audit agent/data/audit_20261208_203000.csv
```

输出自动应答率、意图分布、拦截原因分布、发送结果分布、三段平均耗时。

## 风控

四道闸，顺序固定：

| 闸 | 拦什么 |
|---|---|
| A 意图白名单 | 只允许 `auto_allowed` 里的意图 |
| B 频率 | 全局令牌桶 + 单用户令牌桶 + 每小时硬上限 |
| C 词表 | 用户原话含导流/辱骂/涉政/医疗/金融 → 拦；拟发送话术含绝对化用语 → 改写 |
| D 冷却期 | 同一用户短时间内只答一次 |

当前 `config.json`：

| 参数 | 值 |
|---|---|
| `auto_allowed` | `product_qa` / `social` / `order` |
| 全局令牌桶 | 容量 20，每 0.6 秒回 1 个 |
| 单用户令牌桶 | 容量 3，每 4 秒回 1 个 |
| 冷却期 | 5 秒 |
| 每小时上限 | 150 条 |
| 发送模式 | `live` |

另外，机器人自己的发言有 180 秒回声去重窗口（见上文「自己的回声」），这和风控四道闸是两套逻辑。

`--demo` 只在内存里放宽风控，不写回配置文件。

## 指标口径

- **自动应答率 = 已答 / 需答**。分母只算 `chat` 且意图在白名单里的弹幕，**包含被风控拦掉的**。把拦截剔除会让指标虚高。
- **拟应答率 = 拟答 / 需答**。话术生成合格且过闸就算，与是否真的发出无关；只读模式的主指标。
- **互动率是代理**。只统计「自动回复后 30 秒内本人又说话」的比例，是相关性不是因果。
- **停留不做归因**。个人停留是右截断的，整场平均也只能近似；看板上的「停留率*」是用会话跨度做的代理，不是真实停留时长。要谈提升必须做 A/B 对照，单账号单场做不到。
- **响应延迟报 p50 / p95**，并拆成分类 / 生成 / 发送三段。样本取「走完决策链路的聊天弹幕」，不取「已发送」，否则只读模式下延迟恒为 0。

## 已知问题与限制

- **DOM 依赖**：抖音改类名就要回来改选择器；不抓 WebSocket，所以拿不到页面没渲染的信息。
- **离开事件不一定渲染**：送别会漏，属平台页面行为。
- **非白名单直播间不启用商品话术**：只会通用欢迎，不会答商品问题。
- **模型可能答偏**：知识库没命中且商品资料不足时，模型会给出泛化回答；靠 prompt 约束，不保证 100% 准确。
- **单账号、同步发送**：一套流程只操作一个浏览器、一个账号；发送是同步的，高频弹幕会排队。
- **页面偶发卡顿**：实测出现过一次回读阶段约 19 秒的页面卡顿；常规知识库回复约 1.3s、模型回复约 2.3s、欢迎约 1.5s。
- **快手发送未重点验证**：当前主要在抖音使用；快手的 `.chat-input` / `.chat-input-btn` 选择器没有像抖音这样完整验证。
- **GMV / 成交 / 停留**：平台页面不给，系统不接入、不编造；看板不展示这些卡片。

### 不要同时开两个实例

同一套 `.edge-douyin` 配置目录被第二个进程占用时，`claim_profile()` 会自动改用 `.edge-douyin-<pid>` 这个**空 profile**。表现是：

- 新实例要求重新扫码；
- 或者看起来已启动，但页面不是登录态，一条弹幕都抓不到。

**只开一个中控台实例。** 启动日志里的 `profile=...` 和浏览器窗口可以确认当前用的是哪个目录。

### Windows 上必须关浏览器沙箱

`danmaku_base.make_browser_options()` 在 Windows 上固定加 `--no-sandbox`。不加的话调试端口能连上，但任何带 sessionId 的 `Runtime.evaluate` 都不回包，DrissionPage 初始化会卡到超时。

## 目录结构

| 路径 | 放什么 |
|---|---|
| `start.py` | 统一入口（推荐） |
| `pyproject.toml` / `uv.lock` | 依赖声明与版本锁；项目没有 `requirements.txt` |
| `danmaku_base.py` | 两平台共用的数据结构、浏览器启动、输出管道 |
| `agent/` | 中控台核心：采集编排、分类、生成、风控、发送、看板、审计 |
| `agent/main.py` | 参数解析、组装、生命周期 |
| `agent/core.py` | 单条弹幕的决策链路 |
| `agent/classifier.py` | 规则 + 字符 bigram 分类 |
| `agent/kb.py` / `agent/data/kb.json` | 商品知识库 |
| `agent/sender.py` | 输入框定位、回车发送、回读校验 |
| `agent/console.py` | 看板 + 商品页 + HTTP 接口 |
| `agent/audit.py` | 审计 CSV |
| `agent/data/config.json` | 运行配置（平台、房间、端口、风控、模型、商品白名单） |
| `douyin/` | 抖音采集、旧版词云、选房 |
| `kuaishou/` | 快手采集（DOM / WS）、选房 |
| `docs/需求分析_v2.md` | 当前需求与实现说明 |
| `danmaku_live.py` | 旧版跨平台监看入口（非中控台） |

## 合并 / 分享前排除

以下内容不要提交、不要打包给别人：

| 排除项 | 原因 |
|---|---|
| `.venv/` | 本机虚拟环境，体积大且不可移植 |
| `.edge-douyin/`、`.edge-ks/`、`.chrome-ks/` | 浏览器登录态（Cookie） |
| `agent/data/llm_key.txt` | 模型 API Key |
| `agent/data/audit_*.csv` | 真实弹幕与账号数据 |
| `*.log`、`*.err`、`*.out`、`console*.png`、`.screenshots/` | 运行产物 |

这些已在 [`.gitignore`](.gitignore) 里。审计 CSV 会在下次运行时重新生成，删除不影响代码。

根目录不再保留 `.bat` 双击启动器和临时诊断脚本（查登录状态、定位输入框、浏览器自检），统一用 `start.py` 启动。

---

## 附录：旧版监看 / 词云 / 选房

这三块不是中控台主路径，保留作为采集与调试工具。

### 跨平台实时监看 `danmaku_live.py`

终端打印 + 网页查看，默认端口 `8903`：

```powershell
python danmaku_live.py --http 8903
python danmaku_live.py https://live.kuaishou.com/u/WZJ54321 --http 8903
python danmaku_live.py --demo --http 8903
```

### 实时词云 `douyin/live_wordcloud.py`

默认端口 `8901`：

```powershell
.\.venv\Scripts\python.exe -X utf8 -m douyin.live_wordcloud
.\.venv\Scripts\python.exe -X utf8 -m douyin.live_wordcloud --demo --http 0 --save demo.png
```

中文需要 `msyh.ttc` 之类字体；新梗/黑话 jieba 可能切不准。

### 快手选房 `kuaishou/room_picker.py`

```powershell
python -m kuaishou.room_picker 6 20      # 扫首页 6 个房间，每房 20 秒
python -m kuaishou.room_picker --list    # 看候选
python -m kuaishou.room_picker --pick    # 挑一个
```

候选列表在 `agent/data/rooms.json`。测速率必须用文本 diff，不能数 DOM 节点（`.comment-cell` 会循环复用）。
