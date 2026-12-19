# 运维手册 — 启动、日志、故障排查

> 对照 `DEPLOYMENT.md` 看结构，这份讲**日常怎么用、坏了怎么修**。

最后核对时间：2026-12-19

---

## 一、一个服务，记清端口

| 服务 | 进程 | 端口 |
|------|------|------|
| 对话服务端 | `.venv/bin/python app.py`（launchd `ai.xiaozhi.server`） | 8000、8003、8004 |

**一个 python 进程同时占 8000 / 8003 / 8004**，所以诊断时别以为有三个东西要修。

---

## 二、日常命令

### 看服务在不在

```bash
pgrep -f "app.py"                          # 服务端 PID
curl -s http://127.0.0.1:8004/devices      # 服务端 WebSocket 注册表（能看到设备）
```

上面都正常，才算整套跑通。

### 重启服务端

服务端由 launchd 托管（`ai.xiaozhi.server`），正常重启用：

```bash
launchctl kickstart -k gui/$(id -u)/ai.xiaozhi.server
# 约 40~50 秒后 8003 才重新可访问（要加载模型）
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8003/
```

**重启会踢掉设备连接。** 设备会自己重连（约 10~20 秒），也可以喊一声唤醒词催它。
plist 在 `~/Library/LaunchAgents/ai.xiaozhi.server.plist`（KeepAlive=true，挂了会被拉起）。

### 完整重启

```bash
launchctl kickstart -k gui/$(id -u)/ai.xiaozhi.server
sleep 50
curl -s http://127.0.0.1:8004/devices
```

### 开机自启 / 进程托管

已配 launchd（RunAtLoad + KeepAlive）：

- `ai.xiaozhi.server`：8000 / 8003 / 8004（plist 里有 NO_PROXY 环境变量）
- 另有 `ai.xiaozhi.monitor`、`ai.xiaozhi.shot`、`ai.xiaozhi.rlcd-capture` 等辅助任务

```bash
launchctl list | grep ai.xiaozhi
launchctl print gui/$(id -u)/ai.xiaozhi.server | grep -E 'state =|pid ='
```

重启 Mac 后一般自动拉起；没起来先看上面状态，再去 `~/Library/Logs/xiaozhi-server.err` 看错误。

---

## 三、日志怎么读

### 位置

```
~/Documents/esp32/xiaozhi-server/main/xiaozhi-server/tmp/server.log   # 应用日志（主要看这个）
~/Library/Logs/xiaozhi-server.log / xiaozhi-server.err              # launchd 捕获的 stdout / stderr
```

### 级别调到 DEBUG

```yaml
log:
  log_level: DEBUG     # INFO -> DEBUG（默认 INFO）
```

改完重启服务端。DEBUG 会打印大模型请求体，量大，排查完记得改回来。

### 关键日志长什么样

**识别成功**
```
[core.providers.asr.base]-INFO-识别文本: 天气预报。
```

**识别耗时**
```
语音识别耗时: 0.812s | 结果: 长江电力
```

**设备连接**
```
收到hello消息
```

**打断**
```
Abort message received
```

**AEC 是否生效**（看 `mode`）
```
"type":"listen","state":"start","mode":"realtime"    ← AEC 生效
"type":"listen","state":"start","mode":"auto"        ← AEC 没开
```

**常用过滤**

```bash
# 最近 20 条识别结果
grep "识别文本" tmp/server.log | tail -20

# 只看错误
grep -E "ERROR|Traceback" tmp/server.log | tail -30

# 看某次会话（按 session_id）
grep "2942f49d" tmp/server.log
```

---

## 四、故障排查表

### 症状 1：喊唤醒词没反应

按顺序查：

```bash
# 1. 设备在线吗
curl -s http://127.0.0.1:8004/devices
```

空数组 → 设备没连上，跳到「症状 2」。

有设备信息 → 继续：

```bash
# 2. 服务端日志有 hello 吗
grep "收到hello" tmp/server.log | tail -3

# 3. 有识别文本吗（说话时实时看）
tail -f tmp/server.log | grep "识别文本"
```

**有 hello 但没有识别文本** → 音频没进来。查设备麦克风、WiFi 信号强度。

### 症状 2：设备连不上（`devices` 为空）

```bash
# 1. 服务端活着吗
pgrep -f "app.py"
nc -z 127.0.0.1 8000 && echo "8000 OK"

# 2. Mac IP 还是 192.168.1.4 吗
ipconfig getifaddr en0
```

**IP 变了** → 设备按固件里写死的地址连，连不上。要么改回网络配置，要么重编固件。

```bash
# 3. 设备在线吗
curl -s http://127.0.0.1:8004/devices
```

### 症状 3：能听见，但回得很慢

先量一下是慢在哪：

```bash
grep -E "识别文本|语音识别耗时|LLM" tmp/server.log | tail -20
```

**判断依据：**

- 识别耗时 > 2 秒 → ASR 慢，机器在跑别的东西，看 `top`
- 识别快、回复慢 → 大模型慢，可能在调工具（两轮往返）
- 都正常但设备端延迟大 → WiFi 问题

**已知的慢**：调用工具（查股价、天气）要两轮大模型往返，4 秒左右是正常的。

### 症状 4：唤醒后 3 秒内说话听不见 / 不能打断

这是 **AEC 没开**的典型症状。

```bash
grep "CONFIG_USE_DEVICE_AEC" ~/Documents/esp32/xiaozhi-esp32/sdkconfig
```

如果是 `# CONFIG_USE_DEVICE_AEC is not set`，就得重新生成配置再编译烧录。见 `CUSTOMIZATIONS.md` 第一节。

**验证修好了**：日志里 `"mode":"realtime"`。

### 症状 5：识别总是错（专有名词）

SenseVoice 不支持热词。能做的是：

1. 把 `language: auto` 改成 `zh`（防中文短句被误判成韩文）
2. 换个说法，用能识别出来的词
3. 让它查代码而不是名字（例如不说"长江电力"说"600900"）

### 症状 6：服务端起来就退

```bash
tail -40 tmp/server.log
```

常见原因：

| 报错 | 原因 |
|------|------|
| `Address already in use` | 端口被占，`lsof -nP -iTCP:8000` 找出来杀掉 |
| `ModuleNotFoundError` | 依赖没装，`.venv/bin/pip install -r requirements.txt` |
| 模型加载失败 | `models/` 目录不对，检查 `data/.config.yaml` 的 `model_dir` |
| `torch` 符号错误 | torch 版本被升级了，锁回 2.2.2 |

### 症状 7：屏幕显示豆腐块（方块字）

字库里没这个字形。屏幕上所有文字都走 `noto-v1` 字体包，缺字就是空白或方块。

**处理**：改用有的字，或者往里补字形。见 `CUSTOMIZATIONS.md` 第三节。

### 症状 8：新闻不推送

```bash
grep "AIHOT" tmp/server.log | tail -5
```

看到 `AIHOT http=567 {"error":"blocked"}` 是**上游接口限流/封了**，不是本地问题。

```bash
grep "news text" tmp/server.log | tail -3
```

有 `news text slot=...` 说明本地渲染推送是好的，只是数据源拿不到。

### 症状 9：Docker 突然连不上

```bash
docker info
```

报 `failed to connect to the docker API at unix:///Users/evan/.docker/run/docker.sock` 就是 Docker Desktop 没跑。

```bash
open -a Docker
```

等 10~20 秒。

**注意**：目前 FunASR 容器已经删了，日常不需要 Docker。

---

## 五、小智服务台与常见问题（2026-12 新增）

后台地址：`http://192.168.1.4:8003/`（本机 `http://127.0.0.1:8003/`）。功能地图与每个页面的说明见 `SERVICE_DESK.md`。

### 后台打不开 / 全是旧内容

```bash
launchctl print gui/$(id -u)/ai.xiaozhi.server | grep -E 'state =|pid ='
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8003/
# 刚 kickstart 完要等 40~50 秒；看到 200 再刷新页面
```

### 页面改了 TTS 没生效

- 引擎 / 音色在 **模型页 `/llm`** 的「语音合成（TTS）」区选，底部点「保存模型配置」。
- 保存后写 `data/meeting_runtime.json` 的 `tts_engine`（moss / edge / kokoro），**设备下次连接**才生效；可以等它自动重连或喊唤醒词。
- 音色库 `/voice` 只管理音色（试听 / 克隆 / 删除），不负责选当前音色。
- 看当前实际值：
  ```bash
  cat data/meeting_runtime.json
  grep -n 'TTS:' data/.config.yaml
  ```

### 定时播报没有响

1. 看 `data/cron.json`：对应条目的 `enabled` / `last_run` / `last_result`；
2. 看日志：`grep -E 'say fired|schedule [a-z_]+ failed|schedule loop error' tmp/server.log | tail`；
3. 端口 8004 是否正常，设备是否在线；
4. 页面「测试播报」能不能推到设备：不能就是通知链路问题，不是 cron 问题。

### 邮件不刷新

- 设置页 `/mail` 的 Gmail 应用专用密码是否填了（`data/mail.json`，0600）；每 300 秒自动刷新一次，也可以点「立即刷新」。
- 日志：`grep -E 'mail refresh|mail loop error' tmp/server.log | tail`。

### 会议纪要手机扫不开

- 短链是 `/m/<id>`，二维码图在 `/m/<id>/qr.png`；纪要文件在 `~/Documents/mynotebook/会议纪要`。
- 二维码使用局域网 IP `192.168.1.4`；手机需连同一 Wi-Fi。

### 后台编辑会改哪些文件

| 操作 | 文件 |
|------|------|
| 模型页改参数 / TTS 引擎音色 | `data/.config.yaml`（逐行改，备份 + 回读校验）、`data/meeting_runtime.json` |
| 会议运行配置 | `data/meeting_runtime.json` |
| 数据页刷新 / 来源 | `data/page_config.json` |
| 定时与提醒 | `data/cron.json` |
| 技能 | `data/skills.json` |
| 克隆音色 | `data/voices/index.json` + `*.wav` |
| 自选股 | `~/.openclaw/workspace/main/skills/stock-watch/watchlist.json` |
| 邮箱 | `data/mail.json` |

写前都会自动备份（除个别 JSON 只做原子写），但手动改配置前仍建议：

```bash
cp data/.config.yaml data/.config.yaml.bak.$(date +%Y%m%d%H%M%S)
```

---

## 六、改动前的规矩

1. **改配置必备份**
   ```bash
   cp data/.config.yaml data/.config.yaml.bak.$(date +%Y%m%d%H%M%S)
   ```

2. **改完先看日志再汇报**
   ```bash
   grep -E "asr成功|ERROR" tmp/server.log | tail -5
   ```

3. **烧录固件前必须全盘备份**（见 `DEPLOYMENT.md` 第八节）

4. **配置文件只改 `data/.config.yaml`**，根目录 `config.yaml` 是模板；运行时状态由服务台写 `data/*.json`。
5. **动代码后跑测试**：
   ```bash
   cd ~/Documents/esp32/xiaozhi-server/main/xiaozhi-server
   .venv/bin/python -m pytest tests/ -q --ignore=tests/manual --ignore=tests/core/utils/test_current_time.py
   ```

---

## 七、什么时候该怀疑设备而不是服务端

```bash
# 设备心跳在不在
curl -s http://127.0.0.1:8004/devices

# 服务端日志有没有新识别
wc -l tmp/server.log
```

两边都安静 → 大概率设备侧：WiFi 断了、死机了、没电了。按一下复位键（板子上那个小的）。

**板子没有电池**，得插着 USB。之前说"电池能撑一个月"那个说法是错的。
