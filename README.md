# 合并仓库：直播弹幕中控台 + 电商 AI 客服

本仓库把两个独立项目放在同一仓库下，各自保留依赖、配置和启动方式。

| 目录 | 项目 | 说明 |
|---|---|---|
| `tiktok/` | 抖音 / 快手弹幕监听与直播中控台 | DOM 采集弹幕，意图分类、知识库话术、风控、看板与审计 |
| `other/` | Agent-Customer 电商 AI 客服 | PyQt6 桌面程序，多渠道消息接入、AI 自动回复、商品/客服知识库 |

## 快速开始

两个项目必须分别进入各自目录启动，不要从仓库根目录直接运行。

### tiktok

```powershell
cd tiktok
uv sync
.\.venv\Scripts\python.exe start.py --demo
```

真实直播间：

```powershell
.\.venv\Scripts\python.exe start.py https://live.douyin.com/<房间号>
```

详细参数、看板、知识库和风控说明见 [tiktok/README.md](tiktok/README.md)。

### other

```powershell
cd other
uv sync
.\.venv\Scripts\python.exe app.py
```

首次运行会生成 `config.json`，在“系统设置 → LLM 模型配置”里填写模型和 API Key。详细说明见 [other/README.md](other/README.md)。

## 环境要求

- `tiktok/`：Python >= 3.9
- `other/`：Python >= 3.11（PyQt6 桌面程序）
- 两个项目各自执行 `uv sync`，各自生成 `.venv`，不要共用。

## 配置与敏感文件

- `tiktok/agent/data/config.json`：房间号、昵称、商品白名单已改为占位值，使用前改成自己的；不要提交真实值。
- `tiktok/.edge-douyin`、`.edge-ks` 等：浏览器登录态，只在本地保存，已忽略。
- `other/config.json`、`other/browser_data/`、`other/logs/`、`other/*.db`：运行时数据，已由子项目 `.gitignore` 忽略。
- 不要提交：`.env`、API Key、Cookie、浏览器 profile、`llm_key.txt`、审计 CSV。

根目录 `.gitignore` 只做通用兜底，两个子项目自己的 `.gitignore` 仍然生效。

## 分支

当前分支为 `master`；如果新建远程仓库，建议先执行 `git branch -M main`，再推送。
