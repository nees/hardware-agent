# 本机定制记录 — 改了原版哪些地方

> 这份记录的是**这台机器上的改动**，上游仓库里没有。
> 换机器、重装、或者上游更新后重新合并时，照这份改回去。

最后核对时间：2026-12-10

---

## 一、设备端 AEC（最重要的一条）

### 为什么改

原版默认是**服务端做回声消除**（`CONFIG_USE_SERVER_AEC`）。这台机器上要反过来，**让设备自己做**（`CONFIG_USE_DEVICE_AEC`）。

不打开的话有两个症状，其实是**同一个原因**：

- 唤醒后 3 秒内说话，它听不见
- 它说话的时候打断不了

### 根因在哪

`main/application.cc:1294` 的 `GetDefaultListeningMode()`：

```cpp
return aec_mode_ == kAecOff ? kListeningModeAutoStop : kListeningModeRealtime;
```

AEC 没开 → 返回 `kListeningModeAutoStop`（等我说完再开麦）→ `application.cc:1073` 挂起开麦 → `application.cc:241` 要等播放队列排空才开麦。

所以这不是两个 bug，是一个。

### 具体怎么改

**`sdkconfig` 不能手改。** 它是生成物，被 `.gitignore` 忽略，`ninja` 一跑 cmake reconfigure 就被 Kconfig 按 `sdkconfig.defaults*` 覆盖回去。

正确做法是走 ESP-IDF 自带的 `confgen.py`。

**第一步：从 `build/config.env` 生成两个 source 列表**

`confgen.py` 的 `COMPONENT_KCONFIGS` 环境变量要的不是路径列表，而是一个**含 `source "路径"` 行的文件**。这一步最容易漏。

```bash
cd ~/Documents/esp32/xiaozhi-esp32

# 从 config.env 里抠出两个分号分隔的列表，转成 source 行
~/.espressif/tools/python/v6.1.1/venv/bin/python - <<'EOF'
import json
env = json.load(open('build/config.env'))
for key, out in [('COMPONENT_KCONFIGS', '/tmp/srctree_COMPONENT_KCONFIGS.txt'),
                 ('COMPONENT_KCONFIGS_PROJBUILD', '/tmp/srctree_COMPONENT_KCONFIGS_PROJBUILD.txt')]:
    parts = env[key].split(';')
    with open(out, 'w') as f:
        for p in parts:
            f.write(f'source "{p}"\n')
    print(key, len(parts), '->', out)
EOF
```

跑完应该看到 `COMPONENT_KCONFIGS 94 -> ...`，两个文件都生成了。

**第二步：关旧的开新的**

```bash
~/.espressif/tools/python/v6.1.1/venv/bin/python \
  ~/.espressif/v6.1.1/esp-idf/tools/kconfig_new/confgen.py \
  --config sdkconfig \
  --kconfig /tmp/srctree_COMPONENT_KCONFIGS.txt \
  --kconfig /tmp/srctree_COMPONENT_KCONFIGS_PROJBUILD.txt \
  --env COMPONENT_KCONFIGS=/tmp/srctree_COMPONENT_KCONFIGS.txt \
  --env COMPONENT_KCONFIGS_PROJBUILD=/tmp/srctree_COMPONENT_KCONFIGS_PROJBUILD.txt \
  --env IDF_TARGET=esp32s3 \
  --env IDF_PATH=~/.espressif/v6.1.1/esp-idf \
  --dont-write-deprecated \
  --output config sdkconfig
```

**第三步：验证**

```bash
grep "CONFIG_USE_DEVICE_AEC" sdkconfig
```

要看到：

```
CONFIG_USE_DEVICE_AEC=y
# CONFIG_USE_SERVER_AEC is not set
```

**第四步：编译烧录**

```bash
export IDF_PATH=~/.espressif/v6.1.1/esp-idf
export ESP_IDF_VERSION=6.1.1
export PATH="$HOME/.espressif/tools/python/v6.1.1/venv/bin:$PATH"
~/.espressif/tools/ninja/1.12.1/ninja -C build
```

烧录见 `DEPLOYMENT.md` 第八节。

**第五步：验证生效**

设备连上后看服务端日志：

```bash
grep '"type":"listen"' tmp/server.log | tail -3
```

看到 `"mode":"realtime"` 就成了。之前是 `"mode":"auto"`。

### 注意

- 每次 `ninja` 触发 cmake reconfigure，`sdkconfig` 都会被重算。所以**这个改动不会自己消失**（因为 `sdkconfig` 里有 `=y`，Kconfig 会保留显式设置）
- 但如果你删了 `sdkconfig` 重新生成，就得重跑一遍上面四步
- `confserver` 别用。它要占端口、要 TTY，非交互环境下不稳定

---

## 二、语音识别：断句参数

### 改了什么

```yaml
SileroVAD:
  min_silence_duration_ms: 700    # 原版 200
  threshold: 0.5                  # 不动
  threshold_low: 0.3              # 不动
```

### 为什么

200ms 太短。说一句长话，中间自然停顿就被判成"说完了"，一句话被切成三段，识别出来是散的。

改成 700 之后，一句话能完整识别。

### 代价

说完到出结果多等 0.5 秒。这是硬代价，没有两全的办法——要么等，要么断句。

### 怎么调

- 想更快：降到 400~500，但长句更容易被切
- 还是被切：往 900 试
- 别超过 1000，那样说完要愣一秒多

---

## 三、屏幕字体与图标

### 屏幕的约束

400×300 全反射屏，1bpp 或 4bpp。**所有文字都走设备里的字体包，字库没有的字就是空白或方块。**

### 字体包在哪

```
~/Documents/esp32/noto-v1-full/
├── 14_1/          14px 1bpp（极简，用于小字）
├── 16_4/          16px 4bpp
├── 20_4/          20px 4bpp（主用）
├── 30_4/          30px 4bpp
└── manifest.json  各尺寸的元数据
```

每个尺寸目录里按语种分文件：

```
cjk_sc.cbin     简体中文
cjk_tc.cbin     繁体中文
cjk_jp.cbin     日文
cjk_kr.cbin     韩文
latin.cbin      拉丁字母
arabic.cbin     阿拉伯文
thai.cbin       泰文
```

### 字体怎么挂进固件

`main/assets.cc` 里有：

```cpp
#include <cbin_font.h>
#include <noto_font_bundle.h>
```

加载逻辑在 `Assets::` 里，从 asset 分区读 `text_font` 字段指定的 cbin 文件。

**字体是烧在资产分区里的**，不是外挂文件。换字体要重新编译烧录。

### 设备实际用的是 common 字库，不是 basic

**这一节此前写错过，2026-12-10 已更正。**

`main/CMakeLists.txt:518` 写的是 `BUILTIN_TEXT_FONT font_noto_sans_basic_20_4`，
但那只是**编译期兜底**。运行时 `Assets::LvglStrategy::Apply`（`main/assets.cc:296-330`）
读资产分区里的 `text_font` 字段并调 `display->SetTextFont()` 把主题字体换掉：

```json
"text_font": "font_noto_sans_common_20_4.bin",
"text_font_meta": { "charset": "common", "size": 20, "bpp": 4, "bundle": "noto-v1" }
```

执行顺序也确认过：`main/application.cc:469` 的 `assets.Apply()` 早于 UI 构建，
所以建 UI 时 `lvgl_theme->text_font()` 拿到的已经是 common。

**覆盖范围对比：**

| charset | 请求字数 | 缺失 | 实际覆盖 |
|---------|---------|------|---------|
| basic | 914 | 24 | 890 |
| **common** | 7392 | 547 | **6845** |

### 常用字其实都有

| 字 | Unicode | common |
|----|---------|--------|
| 温 | U+6E29 | 有 |
| 湿 | U+6E7F | 有 |
| ❶ | U+2776 | 有 |
| ★ | U+2605 | 有 |
| ° | U+00B0 | 有 |
| ℃ | U+2103 | 有 |
| ％ | U+FF05 | 有 |

**所以顶栏可以正常写「温度」「湿度」，新闻序号也可以用「❶❷❸」。**

当前代码里用 `23.1° 41%` 和 `[1] [2]` 是历史遗留——当年在 basic 字库上被缺字
逼出来的写法。**不是必须，改了更好看，但不改也没有任何问题。**

### common 缺的那 547 个字怎么办

走 **glyph_push** 通路。设备在 hello 里上报
`"features":{"glyph_push":true}` 和字体能力
`{"bundle":"noto-v1","charset":"common","size":20,"bpp":4}`，
服务端 `_build_glyph_payload`（`core/handle/sendAudioHandle.py`）会挑出
**设备字体包之外**的字，从官方 full bundle（覆盖 48662 字）取字形，
随 `sentence_start` 消息一起下发。

判定逻辑在 `core/utils/official_glyph_provider.py:174`：

```python
if codepoint < 0x20 or codepoint in seen or codepoint in device_charset:
    continue      # common 里有的字，不推
```

**关键结论：glyph_push 是给 common 之外的生僻字兜底的，不是补 common 缺字的。**
common 自带的 6845 个字直接由设备字库渲染，不走网络。

设备端在 `main/protocols/text_glyph_payload.cc` 解析并校验
（bundle/size/bpp 必须与本地字体能力完全一致，最多 64 字形、64KB 位图）。

### 想加字到 common 里

往 `noto-v1-full/20_4/cjk_sc.cbin` 里补字形，重新生成资产分区、编译、烧录。

**这条路没实际走过**，不确定怎么干净地增量补字。真有 common 缺字的需求，
优先用 glyph_push；实在要改字体包，先在一份拷贝上试验。

---

## 四、股价查询：模板直出

### 原版怎么走

```
用户说"交通银行多少钱"
→ 大模型判断要调 get_stock
→ 执行 get_stock，拿到行情数据
→ 数据再发回大模型
→ 大模型组织成一句话
→ TTS 播报
```

**两次大模型往返**，实测 4 秒左右。

### 改成什么

`plugins_func/functions/get_stock.py` 里已经有格式化函数：

```python
def _fmt(symbol: str, q: dict) -> str:
    ...
    return (
        f"{q['name']} 最新价 {q['price']}{unit}，{direction}，"
        f"较昨收 {q['prev_close']}{unit} 变动 {q['change']:+.2f}{unit}{when}"
    )
```

这个格式已经是完整的一句话了，**不需要大模型再润色**。

### 怎么改

`Action` 枚举（`plugins_func/register.py:25`）里有这些：

```python
NONE     = (1, "啥也不干")
RESPONSE = (2, "直接回复")
REQLLM   = (3, "调用函数后再请求llm生成回复")
RECORD   = (4, "记录工具调用到对话历史，不调用LLM")
```

把 `get_stock` 结尾的返回从 `REQLLM` 改成 `RESPONSE`：

```python
# 改前
return ActionResponse(Action.REQLLM, text, None)

# 改后
return ActionResponse(Action.RESPONSE, None, text)
```

注意**参数位置不一样**：
- `REQLLM` 用 `result`（第二个参数），数据交给大模型
- `RESPONSE` 用 `response`（第三个参数），直接说给用户听

### 效果

省一次大模型往返，大约 1.5~2 秒。4 秒降到 2 秒出头。

### 代价

回复固定成模板，不能"顺带多说两句"。股价查询本来就是问数字，这个损失可接受。

**同样的思路适用于任何"答案已经是完整句子"的工具**：天气、时间、新闻标题。

---

## 五、新闻条的序号

### 现状

新闻条用 `[1] [2] [3]` 这样的 ASCII 方括号加数字。

### 这不是必须的，是历史遗留

曾经用 ❶❷❸❹❺（U+2776 起）：

```
chr(0x2775 + n)   →  ❶ ❷ ❸
```

当年设备加载的是 **basic** 字库（只覆盖 890 字），这些字符确实不在里面，
LVGL 遇到缺字不报错、直接留空，新闻条开头就一片空白。

**但现在设备实际加载的是 common 字库（6845 字），❶❷❸❹❺ 全都在里面**（见第三节）。
也就是说，**改成 ❶ 现在是完全可以的**，只是没人改回去。

要不要改回去看喜好：`[1]` 在 1bpp 小字号下笔画更清楚，`❶` 更省横向空间。
两者都不缺字，选哪个都行。

### 通用原则

**判断一个符号能不能用，标准是：它在 common 字库里吗？**

验证方法：查 `xiaozhi-server/main/xiaozhi-server/data/glyph/manifest.json`
里 `charsets.common.codepoints` 列表。

common 里有的（可放心用）：`[ ] ( ) : ; , . - + = / % ° ℃ ％ ￥ $` `❶ ② ❸ ★ ☆ → ·`
common 里没有的（显示为空白）：部分生僻汉字、大部分 emoji、★ 变体、许多箭头符号

**不确定就用 glyph_push 兜底**（见第三节），或者退回 ASCII。

---

## 六、服务端：新闻推送

### 文件

```
core/notify/news_feed.py     抓取 AIHOT 新闻
core/notify/news_render.py   渲染成 400×47 图片
core/notify/dashboard_render.py  主区位图（日历+股票+天气）
core/notify/main_feed.py     主区数据聚合
core/notify/notify_server.py HTTP 服务（8004）+ 推送逻辑
```

### 推送流程

```
news_feed 抓 AIHOT（curl 调用）
  → news_render 画成 400×47 的 1bpp 图
  → POST 到设备
```

### 已知问题

**AIHOT 接口会限流。** 日志里常见：

```
AIHOT 不可用（AIHOT http=567 {"error":"blocked",...}）
```

这是上游封的，不是本地问题。本地渲染推送是好的（日志有 `news text slot=...` 就是成功）。

### 主区数据源

`main_feed.py` 头部注释写得很清楚：

```
- 每个数据源独立失败，某一路挂了用空值占位，绝不让整块主区空白。
- 股票直接复用 stock-watch skill 的 quote.py / market.py，不硬编码代码。
- 天气用 Open-Meteo（免 key），上海坐标。
```

**三条设计原则**，改代码时别破坏。

---

## 七、设备端：室内温湿度上报

### 文件

```
main/boards/waveshare/esp32-s3-rlcd-4.2/waveshare-s3-rlcd-4.2.cc
```

### 逻辑

1. 读 SHTC3 传感器（I2C）
2. 顶栏立即显示 `23.1° 41%`（不写"温""湿"，缺字）
3. 同时 POST 到服务端：

```cpp
std::string url = std::string("http://192.168.1.4:8004/api/indoor") + q;
// ?t=23.1&h=41
```

**这个 IP 写死在代码里**，Mac 换 IP 要重编固件。

### 服务端接在哪

`core/notify/notify_server.py:450`：

```python
if path == "/api/indoor":
```

收到后存下来，给主区渲染用。

---

## 八、改了哪些文件（清单）

### 固件（`~/Documents/esp32/xiaozhi-esp32`）

| 文件 | 改了什么 |
|------|---------|
| `sdkconfig` | AEC 从 server 改 device（生成物，靠 confgen 改） |
| `main/boards/waveshare/esp32-s3-rlcd-4.2/waveshare-s3-rlcd-4.2.cc` | 温湿度上报、顶栏格式、IP 写死 |

### 服务端（`~/Documents/esp32/xiaozhi-server/main/xiaozhi-server`）

| 文件 | 改了什么 |
|------|---------|
| `data/.config.yaml` | VAD 700ms、模块选择 |
| `plugins_func/functions/get_stock.py` | 自己的行情解析 + 模板格式化 |
| `core/notify/*.py` | 新闻抓取、渲染、推送 |
| `requirements.txt` | 锁版本（torch 2.2.2 等） |

---

## 九、别碰的东西

1. **`main/README.md`、`main/xiaozhi-server/docs/`** — 上游的，更新会覆盖
2. **根目录 `config.yaml`** — 模板，不生效
3. **`managed_components/`** — 由 idf 管理，手改会被覆盖
4. **`build/`** — 全删重建都没事，但重建后要重跑 confgen

---

## 十、这些改动怎么带走到新机器

1. 代码类改动（`.py`、`.cc`）：直接拷文件，或者 `git diff` 出来打补丁
2. 配置类（`.config.yaml`、`sdkconfig`）：拷文件
3. 生成类（`sdkconfig` 里的 AEC）：**别直接拷，按第一节重跑 confgen**，因为路径和组件列表跟机器相关
4. 字体包（`noto-v1-full/`）：整个目录拷

---

## 十一、2026-12 服务台 / 数据 / 语音大改（补充）

> 这一节记录 2026-12-10 之后新增的能力与设计约定；页面与配置细节见 `SERVICE_DESK.md`。

### 服务台（8003，新增）

- 原来是单个 `/settings` 页，现在拆成：总览、设备、通知与屏幕、会议（运行配置/热词/花名册/会议纪要/审计）、数据（天气/新闻/股市/日程与播报/邮箱）、能力（技能/MCP）、模型、**音色库**、日志。
- 实现：`core/web/admin.py`（页面 + API）+ `core/web/layout.py`（NAV、design tokens、公共 JS：toast、表格横向滚动包装、focus-visible、skip link、aria-current）。
- 权限：本机免 token；外机读页面需 token、写必须 token（`data/meeting_settings_token.txt`，`?token=` 种 cookie `xz_admin`）；API key 打码。
- 旧地址：`/sources` 302 → `/notify`；`/watchlist` 302 → `/sources/stocks`。

### 会议纪要

- `/meeting/minutes` 改为双列书本式卡片（每页 12 份，共 42 份）；卡片右上角二维码 `/m/{mid}/qr.png`（按需生成 165px PNG，localhost 自动换局域网 IP），手机扫码看 `/m/{mid}` 阅读页。
- `/m/{mid}` 与 `/m` 独立移动阅读页（不带后台侧栏），统一 design tokens：阅读头、目录（h2/h3 自动生成）、表格横滚、复制全文 / 转发到微信 / 推企微 / 下载 .txt；复制/推送逻辑保持原样。
- 纪要文件仍在 `~/Documents/mynotebook/会议纪要`；短链 id = 文件名 sha1 前 8 位。

### 数据域拆分与原因

- 「数据源与频率」大杂烩拆成 天气 / 新闻 / 股市 / 日程与播报 / 邮箱 各自页面；全局的 `main_loop_sec`、`mem_ttl` 归到「通知与屏幕」的刷新频率。
- 股票行情源 + 刷新 + 自选股合并到 `/sources/stocks`（watchlist 文件唯一事实源）。
- 页面配置仍统一在 `data/page_config.json`，改完立即生效；天气默认为和风天气（QWeather），失败回落 Open-Meteo；语音天气走 `get_weather` 插件（主源和风）。
- 邮箱改为 IMAP 直连 Gmail：`data/mail.json`（0600）存邮箱 + 应用专用密码；`mail_feed` 每 300s 刷新；不再依赖 OpenClaw 的邮件 cron。

### 定时与播报（cron 与 skill 分离）

- 原「主动播报（reminders.json）」与「定时任务（cron.json）」合并为一张 `data/cron.json`：何时 = `expr`（cron 5 段）或 `once`（YYYY-MM-DD HH:MM）；做什么 = `say`（固定文本直接播，不过 LLM）或 `skill`（task 型技能，`skill_runner` 无头执行）。
- `notify_server._schedule_loop` 每 20s 扫描；`say` 走 broadcast；`once` 执行后 `done=true`；`last_run` 防重。
- 语音 `set_reminder` 现在写 `once + say`（文案套 `notify.reminder_template`），不再写 reminders.json；旧文件已迁移并备份。
- `/schedule` 页周期时间用「每天 / 每个工作日 / 每周几 / 每月几号 / 自定义 cron」表单生成并实时显示人话 + 原表达式；支持行内编辑。
- 内置 task 技能：daily_news（0 7 * * *）、evening_stock（0 20 * * 1-5）、bath_reminder（0 22 * * *）、sleep_reminder（0 23 * * *）。

### 技能系统

- `core/skills.py` + `data/skills.json`：kind = `prompt`（提示词拼进系统提示词，下次连接生效）/ `dialog`（切换整段系统提示词并关工具，立即生效，中英/中日同传）/ `task`（`core/skill_runner.py`，LLM + `core/skill_tools.py` 工具循环：news_list / stock_quotes / notify_speak）。
- 页面 `/skills` 分组卡片（提示词/对话/任务）、`/skills/{id}` 编辑、`/skills/new` 新增；API `/api/skills`。

### TTS / 音色库

- 实时 TTS 引擎：本机 MOSS-TTS-Nano（ONNX CPU，默认）+ EdgeTTS（云端可选）+ KokoroLocalTTS（配置里有才显示）；Qwen3-TTS 1.7B CustomVoice 实测太慢（首音 ~6s+/句），**不作为实时引擎**，只离线生成参考音后克隆进 MOSS（9 个克隆：Dylan 北京话、Eric 四川话等）。
- `data/meeting_runtime.json` 的 `tts_engine`（moss / edge / kokoro）是引擎的运行时事实源；`/llm` 模型页选引擎 + 音色，底部「保存模型配置」一并保存（模型字段写 YAML，TTS 走 `/api/voices` save）。不再提供 `config` 选项；旧值 `config` 会按 YAML 的 `selected_module.TTS` 推导显示。
- `/voice` 更名「音色库」：只做浏览 / 试听 / 克隆 / 删除，不再选引擎或当前音色；音色库克隆数据在 `data/voices/index.json` + `*.wav`（24k 单声道）。
- 注意：TTS 实例在连接初始化时创建，改完要等**设备下次连接**生效。

### 安全与验证约定

- 后台页面写操作都要求本机或 token；模型页 / API key 打码。
- 修改后跑测试基线：
  ```bash
  cd ~/Documents/esp32/xiaozhi-server/main/xiaozhi-server
  .venv/bin/python -m pytest tests/ -q --ignore=tests/manual --ignore=tests/core/utils/test_current_time.py
  # 期望 440 passed / 5 skipped
  ```

### 语音指令工具（2026-12-19）

- `plugins_func/functions/set_voice.py` → `set_voice`：语音切换 MOSS 内置 / 克隆音色或查询当前音色；写 `meeting_runtime.json`；当前连接是 MossNanoTTS 时直接改 `conn.tts.voice` / `prompt_audio_path` 实时生效，其它引擎下次连接生效。
- `plugins_func/functions/create_skill.py` → `create_skill`：语音让 LLM 生成完整技能定义并追加到 `data/skills.json`（写前备份）；dialog 型触发语即时生效，prompt 型下次连接生效，task 型可在日程与播报绑定。
- 两个函数都已加入 `data/.config.yaml` 的 `Intent.function_call.functions`。

### 技能化收拾（2026-12-19 上午）

- 「语音切换音色」做成 prompt 型技能 `voice_switch`（与 `screen_pages` 语音换页同结构）：提示词引导 LLM 调 `set_voice` 工具。
- 删除了语音创建技能的 `create_skill` 工具（`plugins_func/functions/create_skill.py` 已移除，配置函数列表同步删除）——语音创建容易积累垃圾技能。
- 新增 task 型技能「创建技能」`skill_creator`（data/skills.json），定义“自然语言描述 → 技能 JSON”。
- `/skills/new` 增加「智能生成」：`POST /api/skills/generate` 调 `skill_runner.generate_skill`（调用 `skill_creator` 的提示词，max_tokens 1600）→ 返回字段回填表单，审核后再保存。
