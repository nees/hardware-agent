# 小智桌面智能体 — 部署文档

> 本文记录的是**这台机器上实际在跑的那一套**，不是上游仓库的通用说明。
> 上游文档在 `main/README.md`、`main/xiaozhi-server/docs/`，随上游更新，本文不重复。

最后核对时间：2026-12-19

---

## 一、这套系统由什么组成

四块：

| 组件 | 位置 | 作用 |
|------|------|------|
| 设备固件 | `~/Documents/esp32/xiaozhi-esp32` | ESP32-S3 板子上的程序，负责拾音、播放、屏幕 |
| 对话服务端 | `~/Documents/esp32/xiaozhi-server/main/xiaozhi-server` | 核心。接设备、跑识别、调大模型、合成语音、推新闻；由 launchd `ai.xiaozhi.server` 托管 |
| 小智服务台 | 同一进程的 8003 端口（`core/web/admin.py`） | 后台管理页面（总览 / 设备 / 通知与屏幕 / 会议 / 数据 / 能力 / 模型 / 音色库 / 日志）+ `/m` 纪要短链；详见 `SERVICE_DESK.md` |
| 外部服务 | — | 大模型 / EdgeTTS / 和风天气等走云端；识别、MOSS-TTS、MCP 工具调用在本机 |

---

## 二、硬件

```
板子        WaveShare ESP32-S3-RLCD-4.2
芯片        ESP32-S3-WROOM-1-N16R8
Flash       16MB
PSRAM       8MB
屏幕        400×300 全反射（无背光，靠环境光看）
MAC         3c:0f:02:fa:85:80
设备 ID     clientId = 3c_0f_02_fa_85_80
固定 IP     192.168.1.6（在路由器上做的 DHCP 绑定）
串口        /dev/cu.usbmodem3101
```

**为什么用全反射屏**：不发光，不刺眼，放桌上当信息站看。代价是暗处看不见，也没有彩色动画。

---

## 三、端口分配

一台 Mac 上跑这么多服务，端口必须记清楚。

| 端口 | 谁在用 | 干什么 |
|------|--------|--------|
| 8000 | `app.py`（对话服务端） | WebSocket 主通道，设备语音全走这里 |
| 8003 | `app.py`（OTA + 小智服务台） | 设备开机拉配置、固件升级、MCP 接口；后台页面、`/m` 纪要短链、`/api/*` |
| 8004 | `app.py`（notify 服务） | 文字推送、新闻 / 天气 / 行情缓存、设备状态查询 |

本机 IP：`192.168.1.4`

设备能访问到的几个地址：

```
ws://192.168.1.4:8000/xiaozhi/v1/        语音主通道
http://192.168.1.4:8003/xiaozhi/ota/     OTA 配置
http://192.168.1.4:8003/                 小智服务台（后台，本机免 token；外机读要 token）
http://192.168.1.4:8003/m/<short_id>     会议纪要短链（公开，设备二维码指向它）
http://192.168.1.4:8004/devices          设备在线状态（自己查用）
http://192.168.1.4:8004/notify           文字推送（POST）
```

**验证设备在不在线**：

```bash
curl -s http://127.0.0.1:8004/devices
```

返回 `{"devices":[]}` 就是没连上，返回带设备信息的 JSON 就是在线。

---

## 四、依赖安装（从零开始）

### 1. Python 环境

用 3.12，虚拟环境建在服务端目录里。

```bash
cd ~/Documents/esp32/xiaozhi-server/main/xiaozhi-server
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

关键依赖版本（这套组合验证过能跑）：

```
torch        2.2.2
funasr       1.4.16
websockets   14.2
edge-tts     7.3.1
openai       2.8.1
```

**注意**：`torch` 必须是 2.2.2。升到 2.3 以上，`funasr` 加载 SenseVoice 会报符号错误。

### 2. 模型文件

两个模型，都要先下到本地：

```
models/SenseVoiceSmall/          894MB   语音识别
models/snakers4_silero-vad/      6.9MB   语音活动检测（判断说没说完）
```

SenseVoice 首次启动会自动下载，也可以手动从 ModelScope 拉。放对目录就行，配置里写的是相对路径。

### 3. 固件编译环境

```bash
# ESP-IDF
export IDF_PATH=~/.espressif/v6.1.1/esp-idf
export ESP_IDF_VERSION=6.1.1
export PATH="$HOME/.espressif/tools/python/v6.1.1/venv/bin:$PATH"
```

**这个 `PATH` 必须加。** 不加的话，编译 `generated_assets.bin` 会报 `/bin/sh: python: command not found`——`ninja` 在子 shell 里找不到 python。

编译命令：

```bash
cd ~/Documents/esp32/xiaozhi-esp32
~/.espressif/tools/ninja/1.12.1/ninja -C build
```

注意不是 `idf.py build`，这台机器上 `idf.py` 不在 PATH 里。要用的话得写全路径：

```bash
python $IDF_PATH/tools/idf.py build
```

---

## 五、配置文件

只有一个文件真正生效：

```
data/.config.yaml
```

根目录那个 `config.yaml`（59KB）是**模板**，不生效，别改错。

### 关键配置项

```yaml
selected_module:
  VAD: SileroVAD          # 判断说话结束
  ASR: FunASR             # 本地识别
  LLM: ResilientLLM       # 故障转移链：主 DeepSeekLLM → MiniMaxLLM → OllamaNativeLLM
  VLLM: OllamaVisionLLM   # 视觉模型
  TTS: MossNanoTTS        # 本地 MOSS-TTS-Nano（可被 meeting_runtime.json 的 tts_engine 覆盖，见下）
  Memory: nomem           # 不存记忆
  Intent: function_call   # 工具调用靠模型自己判断
```

**改配置前必须备份**：

```bash
cd ~/Documents/esp32/xiaozhi-server/main/xiaozhi-server
cp data/.config.yaml data/.config.yaml.bak.$(date +%Y%m%d%H%M%S)
```

改坏了回滚：

```bash
cp data/.config.yaml.bak.20261210001856 data/.config.yaml
```

### 各模块的实际参数

**识别（ASR）**

```yaml
FunASR:
  type: fun_local
  model_dir: models/SenseVoiceSmall
  language: auto          # 自动检测语种，中英混说也能识别
```

`language` 可选 `auto` / `zh` / `en` / `ja` / `ko` / `yue`。
中文短句偶尔被误判成韩文的话，改成 `zh` 能解决，但就听不懂英语了。

**判断断句（VAD）**

```yaml
SileroVAD:
  threshold: 0.5
  threshold_low: 0.3
  min_silence_duration_ms: 700
```

`min_silence_duration_ms` 是**静音多久算一句话说完**。默认 200 太短，一句话中间喘口气就被切断，变成三段。改成 700 之后长句能完整识别。

代价是说完到出结果中间多等 0.5 秒。

**大模型（LLM）**

```yaml
ResilientLLM:
  type: fallback
  primary: DeepSeekLLM
  fallback: [MiniMaxLLM, OllamaNativeLLM]
DeepSeekLLM:
  type: openai
  model_name: deepseek-chat
  base_url: https://api.deepseek.com
  max_tokens: 200
```

`max_tokens: 200` 是故意压低的。语音播报不需要长回复，200 个 token 大约 10 秒语音，再长就听不下去了。
模型参数可在服务台「模型」页直接改（只改 YAML 对应行，写前备份 + 回读校验）。

**语音合成（TTS）**

```yaml
MossNanoTTS:
  type: moss_nano_local
  model_dir: models/MOSS-TTS-Nano-100M-ONNX
  voices: [Junhao, Zhiming, Weiguo, Xiaoyu, Yuewen, Lingyu]
  voice: Yuewen
```

- 本地 MOSS-TTS-Nano（ONNX CPU，流式，默认），无需联网；6 个内置音色，也可克隆（`data/voices/`）。
- `EdgeTTS` 仍保留为可选云端引擎（需在模型页 `/llm` 选 edge 才用；14 个中文音色，`TTS.EdgeTTS.voice` 可被 `/api/voices` 改写）。
- **引擎选择实际以 `data/meeting_runtime.json` 的 `tts_engine`（moss / edge / kokoro）为准**，在服务台「模型」页修改并「保存模型配置」；没有显式值时回落 `selected_module.TTS`。
- 音色库在服务台「音色库」`/voice`：查看 / 试听 / 克隆 / 删除；当前音色的选择在模型页。
- 用 Qwen3-TTS 离线生成的 9 个克隆参考音已放进音色库（含 Dylan 北京话 / Eric 四川话）；Qwen3-TTS 不作为实时引擎。

**文字推送（notify）**

```yaml
notify:
  enabled: true
  port: 8004
  max_text_len: 300        # 单条推送最长 300 字
  audio_ttl_seconds: 600   # 合成音频保留 10 分钟
```

---

## 六、启动顺序

服务端由 launchd 管理并开机自启（`ai.xiaozhi.server`）；正常重启用：

```bash
launchctl kickstart -k gui/$(id -u)/ai.xiaozhi.server
# 约 40~50 秒后可用
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8003/
```

plist 在 `~/Library/LaunchAgents/`，其中 `ai.xiaozhi.server.plist` 设置了 `KeepAlive` 和 `NO_PROXY`。

需要手工前台跑时（排障）：

```bash
cd ~/Documents/esp32/xiaozhi-server/main/xiaozhi-server && .venv/bin/python app.py
```

### 3. 确认服务都在

```bash
# 8000 / 8003 / 8004 由一个 python 进程提供
pgrep -f "app.py"

# 端口通不通
nc -z 127.0.0.1 8000 && nc -z 127.0.0.1 8004 && echo "服务端 OK"
```

启动成功的日志长这样：

```
INFO-ASR模块初始化完成
INFO-初始化组件: asr成功 FunASR
```

---

## 七、设备配网与连接

### 首次配网

设备开机如果没连过网，会自己开热点 `Xiaozhi-XXXX`。手机连上去，浏览器打开 `192.168.4.1`，填 WiFi 名和密码。

### 连接服务端

设备连上 WiFi 后会去 OTA 地址拉配置。OTA 地址有两种配置方式：

1. 配网/设置页面 → OTA → 自定义 OTA 地址，填 `http://<本机IP>:8003/xiaozhi/ota/`（不需要重新编译）；
2. 编译前修改 `CONFIG_OTA_URL`（需要重新编译）。

本机当前指向 `http://192.168.1.4:8003/xiaozhi/ota/`。建议在路由器上给电脑做 DHCP 静态绑定，避免 IP 变化。

### 确认连上了

- 服务端是否运行：打开 `http://127.0.0.1:8003/` 小智服务台；
- 服务端 WebSocket 注册表：`curl -s http://127.0.0.1:8004/devices` 应能看到设备；
- 最可靠：实际唤醒设备并完成一次对话，在服务端日志里看到 hello、识别文本和大模型请求。

```bash
curl -s http://127.0.0.1:8004/devices
grep -c "收到hello" tmp/server.log
```

---

## 八、固件烧录

**烧录前必须全盘备份。** 板子出厂固件刷丢了就找不回来。

### 备份

```bash
mkdir -p ~/Documents/esp32/firmware-backups
PY=~/.espressif/tools/python/v6.1.1/venv/bin/python

$PY -m esptool --port /dev/cu.usbmodem3101 read_flash 0 0x1000000 \
  ~/Documents/esp32/firmware-backups/esp32-s3-rlcd-4.2-full-$(date +%Y%m%d%H%M%S).bin

sha256sum ~/Documents/esp32/firmware-backups/*.bin | tail -1
```

### 烧录

四个偏移，一个都不能少：

```bash
$PY -m esptool --port /dev/cu.usbmodem3101 --baud 460800 write_flash \
  0x0      build/bootloader/bootloader.bin \
  0x8000   build/partition_table/partition-table.bin \
  0x20000  build/xiaozhi.bin \
  0x800000 build/generated_assets.bin
```

**偏移必须是这四个值。** 写到 `0x10000` 会 MMU abort，板子起不来。
`0x800000` 是 assets 分区（字库 + 语音模型）。

> 这块板子没有自动复位电路，串口烧录前必须手动进下载模式
> （拔 USB → 按住 BOOT → 插 USB → 松开 BOOT），见 `FLASHING.md` 4.2。
> 日常改代码走 OTA 更快，见 `FLASHING.md` 「三·补」。

### 验证

```bash
$PY -m esptool --port /dev/cu.usbmodem3101 verify_flash 0x20000 build/xiaozhi.bin
```

看到 `Verification successful (digest matched)` 才算真的写进去了。

---

## 九、跑起来的完整流程

说一句话，背后发生这些事：

1. 设备本地 VAD 检测到有人说话，开始录音
2. 音频编码后经 WebSocket 发到 `192.168.1.4:8000`
3. 服务端 VAD 判断说完（静音 700ms），把音频交给 SenseVoice
4. SenseVoice 转成文字
5. 文字 + 对话历史发给 DeepSeek
6. DeepSeek 返回回复文字；如果要查股价/天气/新闻，会返回工具调用
7. 服务端执行工具，拿到结果再让 DeepSeek 组织成一句话
8. 回复文字交给 EdgeTTS 合成 mp3
9. mp3 传回设备播放

**延迟大头在第 6、7 步。** 一次工具调用要两轮大模型往返，实测 4 秒左右。纯聊天不调工具，1~2 秒。

---

## 十、目录速查

```
~/Documents/esp32/
├── xiaozhi-esp32/                    固件源码
│   ├── build/                        编译产物
│   └── main/                         固件主程序
├── xiaozhi-server/main/
│   ├── README.md                     上游说明（别改）
│   ├── my-docs/                      我们自己写的文档（SERVICE_DESK / OPERATIONS / DEPLOYMENT / CUSTOMIZATIONS / FIRMWARE / FLASHING）
│   └── xiaozhi-server/               真正在跑的服务端
│       ├── app.py                    入口
│       ├── data/.config.yaml         唯一生效的配置
│       ├── data/meeting_runtime.json 会议运行项 + TTS 引擎/音色等（服务台写）
│       ├── data/page_config.json     数据页缓存/刷新配置
│       ├── data/cron.json            定时与提醒（周期/一次性 × 固定文本/技能）
│       ├── data/skills.json          技能定义（prompt / dialog / task）
│       ├── data/voices/              克隆音色库（index.json + wav）
│       ├── data/mail.json            邮箱 IMAP 配置（0600）
│       ├── core/web/admin.py         小智服务台页面 + API（8003）
│       ├── core/web/layout.py        后台统一布局 / design tokens
│       ├── core/meeting/runtime_settings.py  meeting_runtime.json 读写与校验
│       ├── core/meeting/minutes_view.py     /m 纪要短链、二维码、目录
│       ├── core/providers/asr|llm|tts/      识别 / 大模型 / 语音适配器
│       ├── core/notify/              推送 / 页面数据源 / 定时调度
│       ├── core/skill_runner.py      task 技能无头执行器
│       ├── core/skill_tools.py       news_list / stock_quotes / notify_speak
│       ├── plugins_func/functions/   工具（股价、天气、新闻、set_reminder…）
│       ├── models/                   识别与 TTS 模型
│       └── tmp/server.log            运行日志
└── firmware-backups/                 固件全盘备份（只增不删）
```

---

## 十一、重装时要特别记住的几件事

1. **`torch` 锁 2.2.2**，升级会坏
2. **编译必须把 venv 加进 `PATH`**，否则找不到 python
3. **烧录偏移是 `0x0` / `0x8000` / `0x20000` / `0x800000`**，不是 `0x10000`
4. **改 `sdkconfig` 无效**，它是生成物，`ninja` 会覆盖。要改得走 `confgen.py`（见 `CUSTOMIZATIONS.md`）
5. **`data/.config.yaml` 才是生效配置**，根目录的 `config.yaml` 是模板
6. **Mac IP 固定在 `192.168.1.4`**，变了要重编固件
7. **运行期状态不要只靠 YAML**：`meeting_runtime.json`（会议 + TTS 引擎/音色）、`page_config.json`、`cron.json`、`skills.json`、`data/voices/`、`mail.json`、`meeting_roster.json`、`data/mcp_device_tools.json` 都要一起备份
8. **后台是 8003**，旧 `/settings` 已 302 到 `/meeting/settings`：完整页面说明见 `SERVICE_DESK.md`

---
