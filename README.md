# 视频创作中心（media 流水线）

一套自托管的「TG 下载 → 媒体库 → 爆款复刻 / AI 剪辑」视频创作流水线，包含三个组件：

| 目录 | 说明 |
|---|---|
| `tg-video-downloader/` | 视频创作中心 Web 控制台（Python 标准库 HTTP 服务，默认端口 `18899`）：TG 下载、链接下载、媒体库、爆款复刻、AI 剪辑入口、接口与设置；同时把 `/narratoai` 反向代理到 NarratoAI（支持 WebSocket） |
| `narratoai/` | NarratoAI（Streamlit，默认 `127.0.0.1:8501`，`baseUrlPath=/narratoai`）：AI 影视/短剧解说、字幕转写、TTS、裁剪拼接成片 |
| `hypit/` | Hypit 工作区配置（`@hypit/hypit`），用于精编渲染 / 爆款复刻模式 A |
| `deploy/` | systemd 服务文件、Cloudflare Tunnel 示例、各组件脱敏配置示例 |

## 功能模块

- **下载中心**：Telegram 频道/机器人找片与自动追新（TDLib）；网页链接解析下载（yt-dlp 自建解析 / galaxy 公共 API 备选）
- **媒体库**：汇总 TG 下载、链接下载、上传素材、爆款复刻成品、AI 解说成品；支持预览、截取、转网页版、送入 NarratoAI / Hypit
- **爆款复刻**：参考爆款视频 + 无水印原视频，场景切点检测 + 画面指纹匹配后重剪
- **AI 剪辑**：
  - 模式 A：参考片文案/配音复刻（faster-whisper ASR + LLM 仿写 + TTS + 画面匹配 + Hypit 渲染）
  - 模式 B：NarratoAI 无头解说流水线
  - NarratoAI 原生工作台（内嵌 iframe）：影视解说 / 短剧解说 / 画面解说 / 短剧混剪
- **接口与设置**：LLM / TTS / ASR 接口配置与测试连接

## 目录结构

```
.
├── tg-video-downloader/     # 控制台主程序、前端 static/index.html、测试
├── narratoai/               # NarratoAI 应用源码（app/、webui/、tests/、resource/ 占位）
├── hypit/                   # Hypit workspace 配置
└── deploy/
    ├── systemd/             # narratoai.service / tg-video-console.service / tg-console-tunnel.service
    ├── cloudflared/         # tg-console.example.yml
    └── examples/            # tgvd-config / ai_config / access 示例
```

## 快速部署

> 默认部署路径为 `/data/apps/...`、媒体目录为 `/data/downloads/...`，可按实际修改 systemd 与环境变量。

1. **准备 Python 环境**
   ```bash
   cd tg-video-downloader && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt  # 依赖见项目
   cd ../narratoai && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
   ```
2. **配置（不要把真实密钥提交到仓库）**
   - `narratoai/`：复制 `config.example.toml` 为 `config.toml`，填写 LLM（视觉/文案）、TTS、ASR（可选 OpenAI 兼容 ASR / 百炼）等配置
   - `tg-video-downloader/data/`：按 `deploy/examples/` 创建 `config.json`（TG api_id/api_hash）、`ai_config.json`、`access.json`（控制台登录密码）
   - `data/tdlib/` 会在首次登录 Telegram 后自动生成
3. **Hypit（可选）**
   ```bash
   cd hypit && pnpm install
   ```
4. **安装 systemd 服务**
   ```bash
   sudo cp deploy/systemd/*.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now tg-video-console narratoai
   # 需要公网访问时配置 Cloudflare Tunnel（参考 deploy/cloudflared/tg-console.example.yml）
   sudo systemctl enable --now tg-console-tunnel
   ```

## 常用环境变量（tg-video-downloader）

| 变量 | 默认值 | 说明 |
|---|---|---|
| `TGVD_HOST` / `TGVD_PORT` | `0.0.0.0` / `18899` | 控制台监听地址 |
| `TGVD_DATA_DIR` | `./data` | 配置、数据库、TDLib 会话目录 |
| `TGVD_DOWNLOAD_DIR` | `/data/downloads/tg-videos` | TG 下载目录 |
| `TGVD_LINK_DOWNLOAD_DIR` | `/data/downloads/galaxy` | 链接下载目录 |
| `TGVD_UPLOAD_DIR` | `/data/downloads/uploads` | 上传素材目录 |
| `TGVD_VIRAL_DIR` | `/data/downloads/viral` | 爆款复刻输出目录 |
| `TGVD_AI_OUTPUT_DIR` | `/data/downloads/ai` | AI 流水线输出目录 |
| `TGVD_NARRATOAI_DIR` | `/data/apps/narratoai` | NarratoAI 目录（用于同步配置/素材） |
| `TGVD_HYPIT_DIR` | `/data/apps/hypit` | Hypit 目录 |
| `TGVD_TDLIB_LIB` | `/data/apps/tdlib/install/lib/libtdjson.so` | TDLib 动态库 |

## 脱敏说明

本仓库已排除以下敏感/运行时数据，不会包含任何个人 Key、账号会话或媒体素材：

- `narratoai/config.toml`、`config.toml.bak*`、`storage/`（含任务产物与 UI 状态）、`logs/`、`.venv/`
- `narratoai/resource/` 下的生成脚本（`scripts/*.json`）、字幕（`srt/*.srt`）、视频/音频/字体大文件
- `tg-video-downloader/data/`（含 Telegram `api_id/api_hash`、TDLib 登录会话、`access.json` 密码、`ai_config.json` 接口 Key、`state.db` 下载/规则记录）
- `tg-video-downloader/.venv/`、`logs/`、`*.bak*`、`server.pid`
- `hypit/node_modules/`、`hypit/projects/`（含个人素材与构建产物）
- `.cloudflared/` 隧道凭据 JSON

README 中的个人域名、内网 IP 已替换为占位符（`your-domain.example`、`<服务器IP>`）。

## 免责声明

本项目仅用于个人学习与自建工具集成，请遵守 Telegram、各视频平台及第三方 API 的服务条款；下载和分发受版权保护的内容需自行承担相应责任。
