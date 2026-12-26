# TG 视频下载控制台

基于已安装的 **TDLib 1.8.72**（`/data/apps/tdlib/install/lib/libtdjson.so`）搭建的轻量本地网页控制台，用来从 Telegram 频道 / 机器人里挑选并下载视频，并支持按规则自动追新。

## 访问

- 本机：`http://127.0.0.1:18899`
- 局域网：`http://<服务器IP>:18899`
- 公网访问请自行通过反向代理 / 隧道暴露 18899 端口（**控制台可以操作你的 Telegram 账号，不要随意公开暴露**）

## 首次使用步骤

1. 浏览器打开控制台，填入 `api_id` / `api_hash`（`https://my.telegram.org` 创建），点「保存凭据」。
2. 登录方式二选一：
   - **扫码登录**：点「扫码登录」，用手机 Telegram → 设置 → 设备 → 扫描二维码确认；
   - **手机号登录**：填带国家码的手机号（如 `+86138...`），验证码会发到你的 Telegram 客户端；开了两步验证再输入密码。
3. 登录成功后左侧会出现你加入的频道 / 机器人 / 群组列表：
   - **历史视频**：点会话 → 加载视频 → 可本地筛选（关键词 / 大小 / 时长）→ 勾选或单个下载；
   - **自动追新规则**：可配置关键词、排除词、大小/时长范围、是否包含视频文件、机器人内联按钮自动点击、触发消息；保存后对新消息自动生效，也可以点「立即检查最近 50 条」补扫历史。
4. 右上角「下载记录」查看进度、失败重试、保存位置。

## 文件位置

- 项目目录：`/data/apps/tg-video-downloader`
- 下载保存目录：`/data/downloads/tg-videos/<会话名>/<时间>_<消息ID>_<原文件名>`
- 凭据：`data/config.json`（600）
- TDLib 会话数据库：`data/tdlib/`（登录态保存在这里，重启不用重新登录）
- 记录/规则数据库：`data/state.db`
- 日志：`logs/server.log`

## 管理命令

```bash
cd /data/apps/tg-video-downloader

# 启动（后台）
sudo systemctl start tg-video-console   # 推荐（独立 systemd 服务，不受 QwenPaw 重启影响）
echo $! > server.pid

# 查看日志 / 停止
tail -f logs/server.log
./stop.sh   # 或 kill $(cat server.pid)

# 跑测试
.venv/bin/python -m unittest discover -s tests -v
```

环境变量可覆盖：`TGVD_HOST`（默认 0.0.0.0）、`TGVD_PORT`（默认 18899）、`TGVD_DOWNLOAD_DIR`、`TGVD_TDLIB_LIB`、`TGVD_DATA_DIR`。

## 注意

- 开启了「禁止保存内容」的会话，Telegram 协议层会限制下载，页面会标出「禁止保存」。
- 单账号下载过多/过快可能触发 Telegram 限流，建议控制频率。
- 磁盘空间：`/data` 盘剩余有限，注意定期清理 `/data/downloads/tg-videos`。

## 链接下载（集成 galaxy-downloader）

- 顶部「链接下载」标签：粘贴链接 → 调 `https://downloader-api.bhwa233.com/api/parse` 解析 → 点「下载视频 / 下载音频 / 下载图片」把文件保存到 VPS
- 支持 galaxy-downloader 公共 API 覆盖的平台（B站、抖音、小红书、Instagram、TikTok、X、Telegram、微博、微信公众号、SoundCloud、Apple Podcasts 等）
- 多 P、文章内嵌视频、Apple Podcasts 单集、图片帖会展开成可下载列表
- 文件保存到 `/data/downloads/galaxy/<platform>/<原文件名>`；链接下载记录在页面下方查看进度/重试/删除
- 解析服务地址可用 `TGVD_GALAXY_API` 覆盖；保存目录可用 `TGVD_LINK_DOWNLOAD_DIR` 覆盖
- 原 galaxy-downloader 网页版仍在 `http://<服务器IP>:3010/zh` 运行（高级音频提取/HLS 等功能可去那边用）

## 自建解析（yt-dlp，方案 2）

- 「链接下载」页面顶部可选择解析方式：
  - **自建解析（yt-dlp · 走本机 VPS）**（默认）：后端用 `yt-dlp` 直接解析链接，支持 YouTube、SoundCloud、TikTok、X、Instagram、B 站等 yt-dlp 支持的平台；解析后可选择最佳画质 / 指定分辨率 / 仅音频，下载由 yt-dlp 在 VPS 上完成（需要 ffmpeg 合并音视频，已安装）
  - **galaxy 公共 API（备用）**：原来的 galaxy-downloader 公共 API，覆盖平台更全
- 新增接口：`POST /api/ytdlp/parse {url}`；下载记录字段新增 `mode`（http/ytdlp）与 `format`
- 平台限制说明：
  - B 站会对机房 IP 返回 `HTTP 412` 风控；可把浏览器导出的 cookies（Netscape 格式）保存为 `data/cookies.txt` 后重试，或临时切回 galaxy 公共 API
  - 需要登录的平台（如 Vimeo 网页端等）同理需要 `data/cookies.txt`
- 依赖：`.venv` 已安装 `yt-dlp 2026.12.12`；系统已有 `ffmpeg 7.1.6`

## 视频创作中心（NarratoAI + Hypit + 爆款复刻 集成）

控制台已升级为「🌰 视频创作中心」（`https://your-domain.example`），顶栏包含：
- **TG 下载**：原 Telegram 频道/机器人历史视频与自动追新（可直接发关键词给机器人）
- **链接下载**：yt-dlp 自建解析（默认）或 galaxy 公共 API 解析链接下载到 VPS
- **媒体库**：
  - 汇总 TG 下载、链接下载、上传素材、爆款复刻成品、NarratoAI 成品（`storage/tasks`）等视频
  - 支持在浏览器直接上传本地无水印原视频 / 参考视频（流式落盘到 `/data/downloads/uploads`）
  - 卡片操作：预览、下载、一键送「爆款复刻」、一键送「AI 解说」（硬链接到 NarratoAI `resource/videos` 并打开 NarratoAI）、一键送「Hypit 剪辑」（创建 Hypit 项目）
- **爆款复刻**：
  - 输入参考爆款视频 + 无水印原视频（也可静音输出）
  - 算法：ffmpeg 场景切点检测 + 32x18 灰度视觉指纹匹配（支持镜像 hflip 与亮度变化；低置信度回退时间比例映射）+ ffmpeg trim/concat 渲染
  - 保存目录 `/data/downloads/viral`，可在线预览、下载、删除
- **AI 剪辑**：
  - **NarratoAI**：源码部署在 `/data/apps/narratoai`（Streamlit v1.56，Python 3.12 venv），systemd 服务 `narratoai.service` 监听 `127.0.0.1:8501`（`baseUrlPath=/narratoai`），由控制台通过 `/narratoai` 反向代理（含 WebSocket 支持）
    - 默认 TTS 已改为免费 `edge_tts`（无需本地 IndexTTS 服务）
    - 首次生成需在 NarratoAI「设置」里填写 LLM（视觉 + 文本）API Key（当前 magpie 返回 403、lightvela 超时，未预填）
  - **Hypit**：`@hypit/hypit` 0.3.8 安装在 `/data/apps/hypit`（本地 workspace），Skill 已安装到 QwenPaw `skills/hypit`
    - 默认项目 `/data/apps/hypit/projects/default`（Managed Chrome Headless Shell 152 已装，本地 Runtime 已验证可 build/export，无需 API Key）
    - 控制台「AI 剪辑」页可创建项目、触发本地 `hypit build` + `hypit get` 导出 `result.mp4`（自动 `hypit runtime up`，失败自动重试一次）
    - 高级 AI 复刻（换人/换词/B-roll/卡拉OK字幕等）可结合 HypiHub Key 或让栗子用 hypit Skill 创作
- **下载记录**：含下载速度与剩余时间显示，可删除记录或永久删除视频文件

### 服务管理（全部为独立 systemd 服务，不受 QwenPaw 升级影响）
```bash
sudo systemctl status tg-video-console      # 控制台 + TDLib + 反代（18899）
sudo systemctl status narratoai             # NarratoAI Streamlit（127.0.0.1:8501）
sudo systemctl status tg-console-tunnel     # Cloudflare 隧道 tg-console
```

## 完整 AI 流水线对接（LLM / TTS / ASR / NarratoAI / Hypit）

「AI 复刻」标签页（原「爆款复刻」）已升级为完整对接：
1. **🔑 AI 接口配置卡片（前端填 Key）**：
   - LLM：`llm_base_url` / `llm_api_key` / `llm_model` / `llm_vision_model`（OpenAI 兼容 `/chat/completions`）
   - TTS：`openai`（OpenAI 兼容 `/audio/speech`）或 `edge_tts`（本 VPS 实测被微软 403，留作备选）
   - ASR：本地 `faster-whisper`（tiny/base/small，已预下载 base，免 Key）
   - 「测试 LLM」「测试 TTS」按钮（可用未保存表单值测试）；「保存配置」写入 `data/ai_config.json`（600）并**同步到 NarratoAI 的 config.toml**
2. **模式 A：参考片文案/配音复刻（串联 ASR + LLM + TTS + 画面匹配 + Hypit）**
   - faster-whisper 识别参考片解说词（本地 CPU 免 Key，识别后立即释放模型与音频内存）→ 可选 LLM 仿写（有 Key 时）→ TTS 合成每段配音（按配音时长定时长）→ 画面指纹在原片匹配对应镜头 → **按 ~15 秒 / 最多 3 段拆成独立 Hypit 小工程分批渲染**（字幕/字号/颜色/圆角底框/淡入转场与整片完全一致），每批跑完退出 Chromium 释放内存并清理缓存 → 视频轨 `-c:v copy` 无损直拼、音轨统一拼接重编码保证段间无缝 → 成片输出 `/data/downloads/ai` 并回流媒体库（标签「AI流水线成品」），成功后自动清理中间临时文件
   - 不带 LLM Key 也能跑（提取原文案 + TTS 配音 + Hypit 渲染），只需 TTS Key
3. **模式 B：NarratoAI 后台无头解说（直接调 NarratoAI 引擎）**
   - `ai_worker.py`（在 NarratoAI `.venv` 运行）调 `app.services.task.start_subclip_unified`
   - 文案来源：LLM 视觉模型看抽帧自动写解说（或前端「手动粘贴解说文案」免 LLM Key）→ `video_clip_script.json`
   - TTS：若选 OpenAI 兼容 TTS，patch `voice.tts_multiple` 生成标准 wav+srt 喂给 NarratoAI；若选 edge_tts 用原生
   - patch `_update_video_generation_task` 把 NarratoAI 真实进度实时回传控制台
4. **管理与稳定性**
   - 任务表 `ai_jobs`，管理器 `ai_pipeline.py`（单任务串行子进程，Popen `start_new_session=True`，控制台重启/关闭时 `shutdown` 杀进程组；启动时清空旧 status.json 防残留状态）
   - Hypit `hypit.runtime.json` 统一低内存配置：`browserGpu: "software"` + `workers: 1` + `maxPendingFrameBytes: 32MB` + `maxDecodedSourceBytes: 128MB` + `artifactStagingConcurrency: 1`（纯内存限流，不改 30fps、不降画质）；保留 `quality: "standard"` 与 30fps，Timeline 窗口全部用整数帧 `Nf` 保证帧对齐
   - 渲染子进程使用 `nice -n 10` 降低 CPU 抢占优先级，`TMPDIR` 指向 `/data` 下工程内 `.tmp_hypit`（避开 2GB `/tmp` 内存盘），超时时 `killpg` 清理整个进程树；每批最多重试 4 次，**不再降级到 ffmpeg 字幕兜底**；旧的「纯镜头爆款复刻」前端卡片已移除（媒体库「爆款复刻」按钮直接填入模式 A 原视频下拉框）

### 注意
- **Edge-TTS 在本 VPS 出口 IP 被微软 403 拒绝**，配音建议填 OpenAI 兼容 TTS（如 OpenAI tts-1 / 硅基流动 CosyVoice / FishAudio 兼容网关等）。
- 手动粘贴解说文案 + OpenAI TTS 可以不填 LLM Key 直接出片。
