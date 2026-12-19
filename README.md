# hardware-agent · 基于 ESP32-S3 的自建硬件智能体平台

一套可以放在桌面上、真正能听会说还能看屏幕的智能体：ESP32-S3 设备（麦克风 / 喇叭 / 400×300 RLCD 屏幕，主显示区 400×215）+ 自建 xiaozhi-server（本地 ASR、大模型、TTS、MCP 工具、会议纪要、小智服务台）。

> 第一次来？按下面的「新手路线」一步步做；每一步都指向 `docs/` 里更详细的文档。  
> 固件成品可直接在 [Releases](https://github.com/nees/hardware-agent/releases) 下载（当前 v2.7.14，含**全量包**和新手用的应用包）。

---

## 截图

### 小智服务台（8003 网页后台）

| 总览 | 音色库 |
|------|--------|
| ![](assets/screenshots/overview.png) | ![](assets/screenshots/voice-library.png) |

| 模型页 · TTS 引擎与音色 | 会议纪要卡片（含扫码） |
|------|--------|
| ![](assets/screenshots/model-tts.png) | ![](assets/screenshots/meeting-minutes.png) |

| 日程与播报 | 手机端纪要阅读页（/m/&lt;id&gt;） |
|------|--------|
| ![](assets/screenshots/schedule.png) | ![](assets/screenshots/m-reader.png) |

### 设备屏幕（真实设备 400×300：顶栏 + 400×215 主区 + 底栏，由固件 MCP `self.screen.snapshot` 截取）

| 总览 | 天气 | 日程 | 行情 |
|------|------|------|------|
| ![](assets/screenshots/device-overview.jpg) | ![](assets/screenshots/device-weather.jpg) | ![](assets/screenshots/device-calendar.jpg) | ![](assets/screenshots/device-stocks.jpg) |

| 会议纪要 | 邮件 | 新闻 | 系统 |
|------|------|------|------|
| ![](assets/screenshots/device-minutes.jpg) | ![](assets/screenshots/device-email.jpg) | ![](assets/screenshots/device-news.jpg) | ![](assets/screenshots/device-system.jpg) |

> 截图来自本机演示环境，邮件页 / 系统页已做脱敏，部分内容为演示数据。

---

## 一、它能做什么

- **语音对话**：唤醒词唤醒 → 语音识别 → 大模型（可故障转移）→ 语音合成 → 设备播报。
- **小智服务台**（8003 网页后台）：总览、设备、通知与屏幕、会议、数据（天气 / 新闻 / 股市 / 日程与播报 / 邮箱）、能力（技能 / MCP）、模型、音色库、日志。
- **会议记录**：实时转写、按静音/说话人切句、说话人识别、生成会议纪要；`/meeting/minutes` 卡片列表，`/m/<id>` 手机阅读页 + 二维码分享。
- **TTS / 音色库**：本机 MOSS-TTS-Nano（6 个内置音色 + 克隆）、可选 EdgeTTS / Kokoro；支持语音说「换成北京话」切换音色；Qwen3-TTS 只用于离线生成克隆参考音。
- **定时与提醒**：统一的 `data/cron.json`（cron 周期 / 一次性 × 固定文本 / 技能），语音 `set_reminder` 写一次性提醒。
- **技能**：提示词型、对话模式（中英/中日同传）、任务型技能；支持语音换页、语音换音色；后台可人工创建或 AI 智能生成技能草稿。
- **屏幕分页**：天气、日程、行情、会议纪要、邮件、新闻、系统信息等 400×215 1bpp 页面，服务端渲染并由 notify 服务推送到设备。

## 二、系统架构与端口

```mermaid
flowchart TB
  subgraph DEV["ESP32-S3 设备"]
    MIC["麦克风 / 喇叭"]
    LCD["400×300 RLCD 全反射屏<br/>主显示区 400×215"]
  end

  subgraph SRV["xiaozhi-server（Python，单进程）"]
    WS["WebSocket 主通道 :8000"]
    ADMIN["小智服务台 / OTA :8003"]
    NOTIFY["notify 通知服务 :8004"]
    CORE["会议纪要 · 技能 · 定时播报 · 音色库 · 屏幕渲染"]
  end

  BROWSER["浏览器 / 手机"]
  EXT["LLM / ASR / TTS<br/>和风天气 · 新闻 · 股票 · Gmail IMAP"]

  DEV <-->|"WebSocket :8000 直连（默认）"| WS
  NOTIFY -->|"经 WS 下发 notify（audio_url）"| WS
  DEV -->|"HTTP 拉取播报音频 / 页面位图"| NOTIFY
  DEV -->|"获取 OTA 配置"| ADMIN
  BROWSER -->|"服务台 / 扫码查看纪要"| ADMIN
  CORE --- WS
  CORE --- ADMIN
  CORE --- NOTIFY
  CORE -->|"调用 / 抓取"| EXT
```

> 设备通过 **WebSocket 直连**服务端，地址由 OTA 下发（`server.websocket`，`ws://` 或 `wss://`）。

**一次语音对话流程**

```mermaid
sequenceDiagram
  participant D as ESP32-S3 设备
  participant S as xiaozhi-server
  participant L as 大模型
  participant E as 外部数据 / 工具
  D->>S: 唤醒词 + 录音（Opus，WebSocket :8000 直连）
  S->>S: VAD 切句 → ASR 识别文本
  S->>L: 系统提示词 + 对话历史 + 用户问题 + 工具列表
  alt 需要工具
    L-->>S: tool_calls
    S->>E: 执行工具（天气 / 股票 / 换页…）
    E-->>S: 工具结果
    S->>L: 回填工具结果
  end
  L-->>S: 流式文字回复
  S->>S: 分句 + TTS 合成（MOSS / Edge）
  S-->>D: 回复音频与字幕（同一条 WS）
  D->>D: 播放语音并刷新屏幕
  Note over D,S: 长连接：服务端每 45s 发 keepalive；静默 120s → 道别 → system/idle 回待机（不断线）
  Note over S,D: 空闲时：服务端经这条 WS 下发 notify（audio_url）→ 设备 HTTP 拉取音频播放
```

| 端口 | 进程 | 用途 |
|------|------|------|
| 8000 | server (`app.py`) | 设备 WebSocket 主通道 |
| 8003 | server | OTA 配置、小智服务台后台、`/m/<id>` 会议纪要短链 |
| 8004 | server | 通知服务（文字推送到设备 / 设备状态 / 通知音频） |

**一个 `app.py` 进程同时占用 8000 / 8003 / 8004。** 设备走 **WebSocket 直连**：只需能访问 8000（WS）和 8003（OTA），8004 给设备拉页面位图和播报音频。

## 三、目录结构

| 目录 | 内容 |
|------|------|
| `server/` | xiaozhi-server 服务端（Python 3.12）。等价于上游 monorepo 里的 `main/xiaozhi-server`：识别、大模型、TTS、插件/MCP、会议纪要、通知服务、小智服务台 |
| `firmware/` | ESP32-S3 设备固件源码（ESP-IDF + LVGL），板型 Waveshare ESP32-S3-RLCD-4.2 |
| `docs/` | 详细文档：部署、运维、服务台、定制、固件、烧录 |

服务端关键位置：

```
server/
├── app.py                  # 入口：WebSocket + 小智服务台 + notify 都在这里启动
├── config.yaml             # 上游默认配置模板（按环境填写）
├── data/                   # 不随仓库提交：运行期配置 / 运行时状态 / 密钥
│   ├── .config.yaml            # 真正生效的配置（必须创建，见下）
│   ├── meeting_runtime.json    # 会议/TTS 运行时配置
│   ├── cron.json               # 定时与提醒（周期/一次性 × 固定文本/技能）
│   ├── skills.json             # 技能定义
│   ├── voices/                 # 克隆音色（index.json + wav）
│   ├── page_config.json        # 数据页缓存/刷新配置
│   └── mail.json               # Gmail IMAP 配置（0600）
├── core/
│   ├── web/                # 8003 小智服务台（admin.py / layout.py）
│   ├── meeting/            # 会议转写、说话人、纪要渲染
│   ├── notify/             # 屏幕位图、通知服务、调度循环、数据源
│   ├── skills.py / skill_runner.py / skill_tools.py
│   ├── cron_store.py / voice_store.py
│   └── providers/          # ASR / LLM / TTS / VAD 适配器
├── plugins_func/functions/ # function call 工具（web_search、get_weather、set_voice...）
├── models/                 # 模型文件（不随仓库，需另下）
└── .venv/                  # 虚拟环境（不随仓库）
```

## 四、新手路线（按顺序做）

### 第 0 步：准备环境

- **服务端**：Python 3.12、ffmpeg；参考机器是 macOS 16GB。
- **LLM**：至少准备一个可用的大模型 API（DeepSeek / 通义 / MiniMax / 本地 Ollama 等），下面配置里填它的 key。
- **模型文件**：ASR 用 FunASR/SenseVoiceSmall、VAD 用 Silero；若要用本机 MOSS-TTS，还需下载 MOSS-TTS-Nano ONNX 模型（仓库不含，体积大）。完整清单见 `docs/MODELS.md`，也可以直接运行 `server/scripts/download_models.sh` 一键下载。
- **硬件（可选）**：一块 Waveshare ESP32-S3-RLCD-4.2；没有硬件也可以先把服务端和后台跑起来。

| 物料 | 说明 | 是否必需 | 链接 |
|------|------|----------|------|
| ESP32-S3-RLCD-4.2 开发板 | 16MB Flash / 8MB PSRAM / 400×300 RLCD；板载麦克风，包装附带外接喇叭 | 必需（没有可先跑服务端） | [微雪产品页](https://www.waveshare.com/esp32-s3-rlcd-4.2.htm) · [文档](https://docs.waveshare.net/ESP32-S3-RLCD-4.2/) |
| 外接喇叭 | 包装附带，插到背板 SPK 接口（板子没有内置喇叭） | 随板附带 | — |
| USB-C 数据线 | 需要支持数据传输，仅供电的线不行 | 必需 | 自备 |
| 支腿 / 电池 | 包装附带塑料支腿和电池；也可装 3D 打印外壳 | 可选 | [资料页](https://docs.waveshare.net/ESP32-S3-RLCD-4.2/Resources-And-Documents/) 有 3D 模型 |
| 供电 | USB-C 5V 或板载电池 | 必需 | — |

> 微雪固件广场：<https://hub.waveshare.net/>；浏览器烧录工具：<https://espressif.github.io/esptool-js/>。

### 第 1 步：把服务端跑起来

```bash
git clone https://github.com/nees/hardware-agent.git
cd hardware-agent/server

python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 下载必需模型（ASR；加 --moss / --kokoro / --all 可同时下载本地 TTS 模型）
./scripts/download_models.sh

mkdir -p data
cp config.example.yaml data/.config.yaml   # 最小配置示例；只写要覆盖的项，会与 config.yaml 深度合并
```

打开 `server/data/.config.yaml`，至少修改：

- `LLM.DeepSeekLLM.api_key` 填你的大模型 key（也可以换成其它模型节点，并对应修改 `selected_module.LLM`）；
- `server.websocket` / `server.vision_explain` 改成你的局域网 IP；
- 默认 TTS 是免 key 的 EdgeTTS，可直接用；想用本地 MOSS-TTS 见 `docs/MODELS.md`（下载模型）与 `docs/DEPLOYMENT.md`；

启动：

```bash
.venv/bin/python app.py
# 等日志出现 “ASR模块初始化完成 / 播报接口监听 ...:8004 / Websocket地址是 ws://...:8000” 即成功
```

### 第 2 步：打开小智服务台

浏览器访问：

```
http://127.0.0.1:8003/        （本机访问免 token）
http://<本机局域网IP>:8003/   （其它设备需要 ?token=...，token 在 data/meeting_settings_token.txt）
```

第一次进去可以先看：

1. **总览**：设备在线数、通知服务状态、当前模型/音色、今日播报；
2. **模型**：配置 LLM / VLM / ASR / TTS 引擎和音色；
3. **音色库**：试听 / 克隆 / 删除音色；
4. **通知与屏幕**：看 8 个屏幕分页渲染出来的位图；
5. **日程与播报**：新建一条「固定文本」定时提醒，点测试看设备是否播报。

> 没有硬件设备时：服务端和 8003 页面都能正常打开；通知/屏幕位图可以在「通知与屏幕」预览；语音链路需要设备或自行用测试工具联调。

### 第 3 步：让 ESP32-S3 设备连上来

按 `docs/DEPLOYMENT.md` 的「设备配网与连接」做：

1. 全新板子：从 Releases 下载 `esp32-s3-rlcd-4.2_2.7.14_full.bin`，用 esptool 烧到 `0x0`（会清空 NVS/WiFi 配置，需要重新配网）；已有同布局设备只更新应用：烧 `esp32-s3-rlcd-4.2_2.7.14.bin` 到 `0x20000`。也可以按 `docs/FIRMWARE.md` / `docs/FLASHING.md` 自行编译；
2. 设备配网后，在配网/设置页面的「OTA → 自定义 OTA 地址」填 `http://<本机IP>:8003/xiaozhi/ota/`（不需要重新编译）；WebSocket 地址由 OTA 返回；
3. 验证：打开 8003 服务台确认服务正常；看服务端日志有没有 `hello` / 识别文本 / 大模型请求；`curl http://127.0.0.1:8004/devices` 应能看到设备（WS 直连 + 长连接）；最终以实际唤醒并完成一次对话、以及服务台测试一条主动播报为准。

### 第 4 步：按兴趣继续探索

- **会议纪要**：开会前到「会议 → 运行配置」确认 partial ASR / 切句；结束后到「会议 → 会议纪要」看卡片、点二维码扫码阅读；`/m/<id>` 链接可转发。
- **定时播报**：把「每日新闻」「晚间股票」等 task 技能绑定到「日程与播报」的 cron；也可以新建周期 + 固定文本（如「上班提醒」）。
- **技能**：`/skills/new` 可以人工创建或「智能创建」；「语音切换音色」「语音换页」都是技能；中英/中日同传是 dialog 模式技能。
- **邮件**：到「数据 → 邮箱」填 Gmail 地址和 16 位应用专用密码（不是账号密码），每 5 分钟 IMAP 刷新。
- **屏幕**：看「通知与屏幕」的分页位图；服务端按 `data/page_config.json` 的间隔刷新。

## 五、常见问题速查

| 现象 | 先看哪里 / 怎么办 |
|------|-------------------|
| 8003 打不开 | `launchctl print gui/$(id -u)/ai.xiaozhi.server` 或确认 `app.py` 在跑；刚启动要等 40~50 秒（模型加载） |
| 设备语音没反应 | 先看「日志」：有没有 hello / 识别文本 / 大模型请求；再看设备是否在线（`/devices`） |
| 大模型卡住很久 | 检查 LLM 节点的 `timeout`（建议 20s，超时切备用模型）；看日志有没有 fallback |
| 改了 TTS 不生效 | 引擎/音色在「模型」页选并「保存模型配置」；TTS 在连接初始化时创建，**设备下次连接生效** |
| 定时播报不响 | 看 `data/cron.json` 的 `enabled/last_run/last_result`，再查日志 `say fired / schedule loop error` |
| 会议纪要手机扫码打不开 | 二维码用局域网 IP；手机与电脑需在同一 Wi-Fi；纪要文件在 `~/Documents/mynotebook/会议纪要` |
| 完整排错 | 见 `docs/OPERATIONS.md` 的故障排查表 |

## 六、文档地图

| 文档 | 什么时候看 |
|------|-----------|
| `docs/DEPLOYMENT.md` | 首次部署：依赖安装、配置项、启动顺序、设备配网、目录速查、重装注意事项 |
| `docs/OPERATIONS.md` | 日常运维：重启、日志、故障排查、服务台 / 定时播报 / TTS / 邮件 / 纪要的问题定位 |
| `docs/SERVICE_DESK.md` | 小智服务台每个页面、数据文件、TTS 与音色库分工、定时调度规则、技能/MCP 说明 |
| `docs/CUSTOMIZATIONS.md` | 这台设备/服务端相对上游改了哪些地方、为什么改、踩过什么坑 |
| `docs/FIRMWARE.md` / `docs/FLASHING.md` | 固件架构、编译、烧录、设备端配置 |
| `docs/MODELS.md` | ASR / VAD / 本地 TTS 模型的下载地址、大小、放置目录 |

## 七、来源与致谢（Attribution）

本项目是基于以下 MIT 许可开源项目的**非官方二次开发 / 定制版本**，与原作者及所属公司无隶属、合作或背书关系：

- [xinnan-tech/xiaozhi-esp32-server](https://github.com/xinnan-tech/xiaozhi-esp32-server) — `server/` 的基础框架、适配器与默认配置，MIT，© 2025 xinnan-tech（完整许可见 `server/LICENSE`）
- [78/xiaozhi-esp32](https://github.com/78/xiaozhi-esp32) — `firmware/` 固件基础，MIT，© 2025 Shenzhen Xinzhi Future Technology Co., Ltd. / Project Contributors（许可见 `firmware/LICENSE`）

本仓库相对上游新增/修改的部分（例如 `server/core/web/` 小智服务台、`server/core/meeting/` 会议纪要、`server/core/notify/` 通知与屏幕数据、`server/core/skills*.py`、`server/core/voice_store.py`、`server/core/cron_store.py`、`server/plugins_func/functions/set_voice.py`、`server/plugins_func/functions/get_stock.py`，以及 `docs/`）由本项目维护。

第三方依赖与模型保持各自许可证：MOSS-TTS-Nano（OpenMOSS，Apache-2.0）、Kokoro / sherpa-onnx（Apache-2.0）、FunASR / SenseVoice（按其模型与代码许可）、edge-tts、markdown-it-py、aiohttp 等。

如果你是从上游项目过来的使用者，请同时遵守上游的 LICENSE；若上游作者对本仓库引用或命名有异议，欢迎通过 issue 联系调整。

## 八、注意

- 仓库**不含**运行期配置 / 密钥：`server/data/` 下的 `.config.yaml`、`mail.json`、token、运行时 JSON 都需自己创建 / 填写（`.gitignore` 已忽略 `data/`、`models/`、`.venv/`、`node_modules/`、构建产物与备份）。
- 模型文件（SenseVoiceSmall、Silero VAD、MOSS-TTS-Nano、Kokoro 等）体积大，不随仓库提交，请按 `docs/DEPLOYMENT.md` 获取。
- 本仓库为当前本机运行版本的代码快照，文档中的路径示例（如 `~/Documents/esp32/...`、`main/xiaozhi-server`）对应本机部署布局；克隆后目录对应关系为：`server/` ↔ `main/xiaozhi-server`、`firmware/` ↔ `xiaozhi-esp32`、`docs/` ↔ `my-docs`。

---

## 作者

- **姓名**：李启平
- **微信公众号**：首义视界
- **联系邮箱**：chinaevan@gmail.com

<img src="assets/wechat-shouyi.png" alt="微信公众号：首义视界" width="420">

> 微信扫一扫，关注公众号「首义视界」。
