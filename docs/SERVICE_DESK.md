# 小智服务台（8003）— 功能地图与使用说明

> 服务地址：`http://192.168.1.4:8003/`（本机 `http://127.0.0.1:8003/`）
> 最后核对：2026-12-19
> 服务由 `ai.xiaozhi.server`（launchd）承载；8000 / 8003 / 8004 同属一个 Python 进程。

## 一、访问与权限

- **本机访问**（127.0.0.1 / 局域网本机地址）：免 token。
- **其他设备**：读页面需要 token，写操作必须有 token。
- 获取 token：`data/meeting_settings_token.txt`。
- 用法：`http://192.168.1.4:8003/?token=xxx`，命中后会种 `xz_admin` cookie 并跳回干净地址。
- API key / 密码在后台页面一律打码显示。

## 二、左侧导航

| 一级 | 二级 / 路径 | 说明 |
|------|-------------|------|
| 总览 | `/` | 6 张状态卡（设备 / 通知服务 / 当前模型 / 当前音色 / 技能 / 今日播报）、今日日程、今日播报、分组快捷入口、最近配置变更 |
| 设备 | `/devices` | 设备列表、在线状态、固件版本；刷固件 / 重启走设备 MCP（`self.upgrade_firmware` / `self.reboot`）|
| 通知与屏幕 | `/notify` | 通知服务状态、8 个屏幕分页实时预览（1bpp 位图解 PNG）、刷新频率（main_loop_sec / mem_ttl） |
| 会议 | `/meeting/settings`、`hotwords`、`roster`、`minutes`、`audit` | 运行配置、热词、花名册、会议纪要目录（卡片 + 二维码）、审计 |
| 数据 | 天气 `/sources/weather`、新闻 `/sources/news`、股市 `/sources/stocks`、日程与播报 `/schedule`、邮箱 `/mail` | 各数据域独立配置；股市页含行情源 + 刷新 + 自选股编辑 |
| 能力 | 技能 `/skills`、MCP `/mcp` | 技能卡片列表 / 编辑 / 新增；MCP 设备工具 + 本地函数 + 外部接入点 |
| 模型 | `/llm` | LLM / VLLM / ASR / TTS 配置；可编辑参数写入 `data/.config.yaml`（写前备份 + 回读校验） |
| 音色库 | `/voice` | 音色浏览、试听、克隆、删除；不选当前音色 |
| 日志 | `/logs` | `tmp/server.log` 末尾，1.5s 增量轮询；暂停 / 清屏 / 自动滚动 |

旧地址仍可用：`/sources` → `/notify`，`/watchlist` → `/sources/stocks`。

## 三、TTS：模型页配引擎，音色库管音色

- **音色库 `/voice`**：只读展示 MOSS 内置、MOSS 克隆、Edge 音色；每项可试听（固定文本「你好，我是小智，非常乐意为您效劳！」）；克隆音色可删除；底部可上传 wav/mp3/m4a 或本机（127.0.0.1 / https）浏览器录音克隆。当前正在用的音色显示「当前使用」。
- **模型页 `/llm` TTS 区**：选引擎（MossNanoTTS / EdgeTTS / 若配置则 KokoroLocalTTS）及对应音色（MOSS 面板含内置 + 克隆；Edge 面板列出 14 个音色；Kokoro 面板输入 sid）。点底部「保存模型配置」才生效。
- 保存行为：模型字段走 `/api/llm`（逐行改 YAML、备份、回读校验、同步进程内配置）；TTS 引擎 / 音色 / 克隆选择走 `/api/voices`（写 `data/meeting_runtime.json` 的 `tts_engine`、`tts_moss_voice`、`tts_moss_clone`、`tts_kokoro_sid` 及 YAML 的 `TTS.EdgeTTS.voice`）。
- `tts_engine` 取值：`moss` / `edge` / `kokoro`。若旧数据里仍是 `config`，模型页会按 YAML 的 `selected_module.TTS` 推导出实际引擎显示。
- **设备下次连接才生效**（TTS 实例在连接初始化时创建）。
- **语音切换音色**：这是「技能」里的提示词型技能「语音切换音色」（id `voice_switch`，结构与「语音换页」相同）：用户说「换成北京话」「用 Eric 说话」「换成 Xiaoyu」时，由提示词引导 LLM 调用 `set_voice` 工具，切换 MOSS 内置 / 克隆音色并写入 runtime；当前连接如果就是 MossNanoTTS，会直接改 provider 的 voice / prompt_audio_path，**接下来这句回复就用新音色**。说「现在是什么音色」可查询。
- 克隆数据：`data/voices/index.json` + `data/voices/<id>.wav`（24kHz 单声道）；可用 `/api/tts/preview` 测试合成。
- 说明：音色库里的 9 个 Qwen3-TTS 克隆音色（Dylan 北京话、Eric 四川话等）是用 Qwen3-TTS 离线生成的参考音，再克隆进 MOSS；Qwen3-TTS 本身不作为实时 TTS 引擎。
- 内置 MOSS 音色：Junhao / Zhiming / Weiguo / Xiaoyu / Yuewen / Lingyu（默认 Yuewen）。

## 四、日程与播报（统一一套）

核心数据：`data/cron.json`。一条任务 = **何时** + **做什么**：

- 何时：
  - `expr`：5 段 cron（分 时 日 月 周），周期任务；
  - `once`：`YYYY-MM-DD HH:MM`，一次性任务；执行后 `done=true`。
- 做什么：
  - `say`：固定文本，直接播报，不经过 LLM；
  - `skill`：task 型技能 id，由 `core.skill_runner` 无头执行（LLM + 工具）。
- 调度：`notify_server._schedule_loop` 每 20s 扫一次 `cron.json`。`say` 走 `broadcast`；`skill` 走 `skill_runner.run`。`last_run` 防同一分钟重复触发。
- 语音里说的「20 分钟后提醒我喝水」由 `set_reminder` 工具写成 `once + say`，文案套 `notify.reminder_template`（默认「时间到了，该{text}了。」）。
- 旧 `data/reminders.json` 已合并（备份 `data/reminders.json.bak.20261218`），`/api/reminders` 仅作兼容薄壳读写同一张表。
- 页面 `/schedule`：今日日程（只显示，不在此编辑）+ 定时与提醒（可新增 / 测试 / 停用启用 / 行内编辑 / 删除）；周期时间用「每天 / 每个工作日 / 每周几 / 每月几号 / 自定义 cron」表单生成，表内显示人话 + 原表达式；一次性时间用 date + time 选择器。
- 当前内置任务：`daily_news 0 7 * * *`、`evening_stock 0 20 * * 1-5`、`bath_reminder 0 22 * * *`、`sleep_reminder 0 23 * * *`（均绑定 task 技能）。

## 五、各功能页速览

### 天气 / 新闻 / 股市 / 邮箱
- 页面配置统一存 `data/page_config.json`，改完立即生效（写前自动备份）。
- 天气：屏幕天气源（`weather_source` 默认 `qweather`，失败回落 Open-Meteo）、城市 / 经纬度、天气缓存 `weather_ttl`、主区刷新 `weather_main_sec`；语音天气另走 `get_weather` 插件（主源和风，失败回落）。
- 新闻：`news_sources` 勾选、`aihot_url`、`hn_url`、`news_ttl`、`news_interval_ms`。
- 股市：行情源（只读腾讯 `qt.gtimg.cn` / `web.ifzq.gtimg.cn`）、行情刷新（交易 / 休市）、走势缓存；**自选股编辑也在这里**（唯一事实源 `~/.openclaw/workspace/main/skills/stock-watch/watchlist.json`）；`/api/watchlist` 不变。
- 邮箱：`data/mail.json` 存 Gmail 地址 + 应用专用密码（0600）；`mail_feed` 每 300s IMAP 直连 Gmail 刷新缓存；页面可改邮箱 / 密码 / 标签 / 扫描数，也支持「立即刷新」；`mail_ttl` 控制屏幕缓存。
- 日程缓存 / 服务端重抓：在 `/schedule` 页的「日程缓存 / 服务端重抓」输入 + 保存。

### 会议
- `/meeting/settings`：`data/meeting_runtime.json` 的会议运行项（partial ASR、切句阈值、energy VAD 等）；改完立即生效。TTS 引擎 / 音色已统一到模型页。
- `/meeting/minutes`：卡片网格（每页 12 份，共 42 份）；标题第一行、更新时间紧随其下、摘要 3 行；卡片右上角二维码（`/m/{mid}/qr.png`）供手机扫码。
- 详情页 `/m/{mid}`（公开）：独立移动阅读版，含目录、复制全文、转发、推企微、下载 .txt；`/m` 是卡片目录。
- 纪要短链 id = 文件名 sha1 前 8 位；文件在 `~/Documents/mynotebook/会议纪要`。

### 能力：技能 / MCP
- 技能存 `data/skills.json`，kind：
  - `prompt`：提示词拼进系统提示词（下次设备连接生效）；
  - `dialog`：按触发语切换整段系统提示词并关闭工具（立即生效，如中英/中日同传）；
  - `task`：无头执行（`core.skill_runner` + `core.skill_tools`：news_list / stock_quotes / notify_speak），供定时任务或手动测试调用。
- `/skills` 按提示词 / 对话 / 任务分组卡片；`/skills/{id}` 编辑；`/skills/new` 新增。
- **智能创建技能**：`data/skills.json` 里有一个 task 型技能「创建技能」（id `skill_creator`），描述如何把自然语言描述转成技能 JSON。**不提供语音创建**；在后台 `/skills/new` 的「智能生成」区写一句描述，点「智能生成」，后端 `/api/skills/generate` 会调用该技能让 LLM 生成 id / 名称 / kind / 触发语 / 退出口令 / 提示词并回填表单，检查后点「保存」才落盘，避免语音误创建垃圾技能。
- MCP 页：设备上报工具（`data/mcp_device_tools.json`）、本地函数（`plugins_func` 注册 + `Intent.function_call.functions`）、外部接入点（`mcp_endpoint`）。

### 设备与日志
- 设备页：在线信息、固件列表（`data/bin` 18 个包）、社区包 TAB（微雪社区包只能整包 WebSerial/USB 烧录，不能 OTA）、刷固件走设备 MCP 的 `self.upgrade_firmware`。
- 日志页：`tmp/server.log` 末尾增量轮询（1.5s），支持暂停 / 清屏 / 自动滚动。

## 六、关键数据文件

| 文件 | 内容 |
|------|------|
| `data/.config.yaml` | 唯一生效配置（LLM / TTS / ASR / VAD / notify 等） |
| `data/meeting_runtime.json` | 会议运行项 + `tts_engine` / `tts_moss_voice` / `tts_moss_clone` / `tts_kokoro_sid` |
| `data/page_config.json` | 各数据页刷新 / 缓存 / 来源（天气、新闻、日程等） |
| `data/cron.json` | 定时与提醒总表（cron/once × say/skill） |
| `data/skills.json` | 技能定义 |
| `data/voices/index.json` + `*.wav` | 克隆音色库 |
| `data/mail.json` | 邮箱 IMAP 配置（0600） |
| `data/mcp_device_tools.json` | 设备最近一次上报的 MCP 工具 |
| `data/meeting_settings_token.txt` | 后台访问 token |
| `~/.openclaw/workspace/main/skills/stock-watch/watchlist.json` | 自选股唯一事实源 |

## 七、常用运维

```bash
# 服务状态
launchctl print gui/$(id -u)/ai.xiaozhi.server | grep -E 'state =|pid ='
curl -s http://127.0.0.1:8003/ -o /dev/null -w '%{http_code}\n'

# 重启服务端（launchd 管理）
launchctl kickstart -k gui/$(id -u)/ai.xiaozhi.server

# 服务端日志
tail -f ~/Documents/esp32/xiaozhi-server/main/xiaozhi-server/tmp/server.log

# 测试套件
cd ~/Documents/esp32/xiaozhi-server/main/xiaozhi-server
.venv/bin/python -m pytest tests/ -q \
  --ignore=tests/manual --ignore=tests/core/utils/test_current_time.py
```

- 重启大约 40~50 秒后 8003 才重新可访问（加载模型）。
- 生成配置 / 状态写入后自动备份；改 `data/.config.yaml`、`meeting_runtime.json` 等前仍建议手动 `cp` 备份。
- 后台的「刷新频率」在通知与屏幕页；改完立即生效，不用重启。
