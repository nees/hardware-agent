# 固件备份与烧录

> 适用：WaveShare ESP32-S3-RLCD-4.2（ESP32-S3-WROOM-1-N16R8，16MB Flash / 8MB PSRAM）
> 串口：`/dev/cu.usbmodem3101`　波特率：`460800`
> 最后核对：2026-12-10

---

## 零、先记住这三件事

1. **烧录偏移**：`0x0` / `0x8000` / `0x20000` / `0x800000`。写成 `0x10000` 会 MMU abort。
2. **`nvs` 分区（0x9000）里有 WiFi 密码**。全盘备份等同于把这些密码明文存盘。
3. **免按键的办法是 OTA，不是 DTR/RTS**。这块板子的 USB-Serial-JTAG 的 DTR/RTS
   没有接到 EN/IO0，esptool 的复位时序对芯片**无效**（实测见 4.2）。
   日常改代码后的烧录走 [三·补 OTA 烧录](#三补ota-烧录推荐全程不用按键)，
   串口烧录则必须手动进下载模式。

> 2026-12-10 实测更正：先前记的"esptool 能自动进下载模式"是错的。
> 判据：发完 DTR/RTS 时序后，设备到服务端的 TCP 连接源端口纹丝不动
> （`192.168.1.6:57374` → 仍是 `57374`），说明芯片根本没有复位。

---

## 一、当前分区表（实测，非推测）

从 `build/partition_table/partition-table.bin` 解析得到：

| 分区 | 类型 | 偏移 | 大小 |
|------|------|------|------|
| nvs | data/nvs | `0x009000` | 16KB |
| otadata | data/ota | `0x00D000` | 8KB |
| phy_init | data/phy | `0x00F000` | 4KB |
| ota_0 | app/ota_0 | `0x020000` | 4032KB |
| ota_1 | app/ota_1 | `0x410000` | 4032KB |
| assets | data/130 | `0x800000` | 8192KB |

**两个要点：**

- **双 OTA 分区**。`ota_0` 在 0x20000，`ota_1` 在 0x410000。当前启动的是 `ota_0`。如果走 OTA 升级，新固件会写到 `ota_1`，`otadata` 记录从哪个启动。
- **`assets` 分区 8MB，在 0x800000**。字库（`font_noto_sans_common_20_4.bin`，1.2MB）和语音模型（`srmodels.bin`）都在这里。**备份时不能漏。**

---

## 二、备份

### 2.1 全盘备份（16MB，最保险）

```bash
PY=~/.espressif/tools/python/v6.1.1/venv/bin/python
mkdir -p ~/Documents/esp32/firmware-backups
TS=$(date +%Y%m%d-%H%M%S)
OUT=~/Documents/esp32/firmware-backups/esp32-s3-rlcd-4.2-full-$TS.bin

$PY -m esptool --port /dev/cu.usbmodem3101 --baud 460800 \
    read_flash 0 0x1000000 "$OUT"

shasum -a 256 "$OUT"
```

- **`0x1000000` = 16MB**，一次读完。
- 耗时约 **1~2 分钟**，会显示进度。
- 成功输出形如：`Read 16777216 bytes at 0x00000000 in 68.4 seconds (1.9 Mbit/s)...`
- **把 sha256 记下来**。恢复后想验证是否一致就靠它。

**风险提示：** 这个文件里 `0x9000` 起 16KB 是 `nvs`，含 WiFi 密码和设备 ID 的明文。备份目录如果有别人能访问，就等同于把密码放在那块磁盘上。

### 2.2 关键分区备份（约 5MB，不含敏感信息）

```bash
PY=~/.espressif/tools/python/v6.1.1/venv/bin/python
TS=$(date +%Y%m%d-%H%M%S)
D=~/Documents/esp32/firmware-backups/parts-$TS
mkdir -p "$D"

$PY -m esptool --port /dev/cu.usbmodem3101 --baud 460800 read_flash 0x0      0x8000   "$D/bootloader.bin"
$PY -m esptool --port /dev/cu.usbmodem3101 --baud 460800 read_flash 0x8000   0x1000   "$D/partition-table.bin"
$PY -m esptool --port /dev/cu.usbmodem3101 --baud 460800 read_flash 0x20000  0x3F0000 "$D/ota_0.bin"
$PY -m esptool --port /dev/cu.usbmodem3101 --baud 460800 read_flash 0x800000 0x800000 "$D/assets.bin"

shasum -a 256 "$D"/*.bin
```

**故意跳过 `nvs`。** 恢复时重新配网即可，比把密码存盘干净。

### 2.3 备份时的注意点

- **别断电、别拔线**。`read_flash` 是只读操作，断电不会损坏设备，但备份文件会废掉，得重来。
- **别和烧录同时进行**。备份完再烧。
- **磁盘空间**。一份全盘备份 16MB。当前 `~/Documents/esp32/firmware-backups/` 已有 33 个文件（约 528MB）。攒多了该清理，只留修改前的关键几份。

### 2.4 备份文件命名

保持一致，好找：

```
esp32-s3-rlcd-4.2-full-<YYYYmmdd-HHMMSS>.bin    全盘 16MB
parts-<YYYYmmdd-HHMMSS>/                         分区备份目录
```

---

## 三、烧录

> **下面的命令要串口烧录，必须先手动进下载模式**（按住 BOOT 插 USB，见 4.2）。
> 日常改代码后的烧录请走 [三·补 OTA 烧录](#三补ota-烧录推荐全程不用按键)，全程不用碰板子。

### 3.1 场景 A：只重刷应用（最常见）

改代码后重新编译，只烧 `xiaozhi.bin`。

```bash
cd ~/Documents/esp32/xiaozhi-esp32

# 编译（PATH 里必须有 venv，否则 generated_assets.bin 那步报 python: command not found）
export IDF_PATH=~/.espressif/v6.1.1/esp-idf
export ESP_IDF_VERSION=6.1.1
export PATH="$HOME/.espressif/tools/python/v6.1.1/venv/bin:$PATH"
~/.espressif/tools/ninja/1.12.1/ninja -C build

# 烧录
PY=~/.espressif/tools/python/v6.1.1/venv/bin/python
$PY -m esptool --port /dev/cu.usbmodem3101 --baud 460800 write_flash \
    0x20000 build/xiaozhi.bin
```

**bootloader 和分区表没变就不要动。** 烧一个文件，十几秒。

> **注意双 OTA 分区：** 如果设备之前走过 OTA、当前从 `ota_1`（0x410000）启动，直接写 `0x20000`（ota_0）不会改变启动分区，重启后可能仍是旧版本。这种情况请走 OTA 更新，或直接用上面的全量包（烧 `0x0`）；不要只写 `0x20000` 就以为更新成功。

### 3.2 场景 B：全部重刷

> 新手可直接用 Releases 的全量包 `esp32-s3-rlcd-4.2_2.7.14_full.bin`（已合并 bootloader / 分区表 / otadata / 应用 / assets），烧到 `0x0` 一次完成。全量包会清空 NVS（WiFi 配置），烧完需要重新配网。
>
> ```bash
> $PY -m esptool --port /dev/cu.usbmodem3101 --baud 460800 write_flash 0x0 esp32-s3-rlcd-4.2_2.7.14_full.bin
> ```

换过分区表、改坏 bootloader、或者第一次烧：

```bash
PY=~/.espressif/tools/python/v6.1.1/venv/bin/python
$PY -m esptool --port /dev/cu.usbmodem3101 --baud 460800 write_flash \
    0x0      build/bootloader/bootloader.bin \
    0x8000   build/partition_table/partition-table.bin \
    0x20000  build/xiaozhi.bin \
    0x800000 build/generated_assets.bin
```

| 文件 | 偏移 | 备注 |
|------|------|------|
| `bootloader.bin` | `0x0` | 不是 `0x1000` |
| `partition-table.bin` | `0x8000` | |
| `xiaozhi.bin` | `0x20000` | 不是 `0x10000` |
| `generated_assets.bin` | `0x800000` | 字库 + 语音模型 |

**`generated_assets.bin` 只在字库或语音模型变动时才要烧。** 改代码不用它，省 100 秒。

### 3.3 场景 C：从备份还原

**全盘镜像：**

```bash
PY=~/.espressif/tools/python/v6.1.1/venv/bin/python
$PY -m esptool --port /dev/cu.usbmodem3101 --baud 460800 write_flash \
    0x0 ~/Documents/esp32/firmware-backups/esp32-s3-rlcd-4.2-full-20261210-080000.bin
```

**必须从 `0x0` 写**，因为它是从 `0x0` 读出来的整片 16MB，不是某个分区的裸数据。

**分区备份：**

```bash
PY=~/.espressif/tools/python/v6.1.1/venv/bin/python
D=~/Documents/esp32/firmware-backups/parts-20261210-080000

$PY -m esptool --port /dev/cu.usbmodem3101 --baud 460800 write_flash \
    0x0      "$D/bootloader.bin" \
    0x8000   "$D/partition-table.bin" \
    0x20000  "$D/ota_0.bin" \
    0x800000 "$D/assets.bin"
```

**注意：** 用分区备份还原时，`nvs` 没被覆盖，WiFi 配置还是现在的。这是好事——不用重新配网。

---

## 三·补、OTA 烧录（推荐，全程不用按键）

串口烧录必须手动进下载模式（见 4.2）。但**日常改代码后的烧录有更省事的路子**：
让设备自己下载固件、写入另一个 OTA 分区、重启。全程不用碰板子。

### 3.4 链路

```
设备 --MCP tools/call self.upgrade_firmware(url)--> 服务端（WebSocket 直连）
     --HTTP GET url--> 服务器 /xiaozhi/ota/download/<file>
     --写入 ota_1/ota_0--> 重启到新固件
```

### 3.5 三步

**1. 编译 + 发布。** 版本号要跟着涨（`CMakeLists.txt` 的 `PROJECT_VER`），
文件名必须是 `<型号>_<版本>.bin`：

```bash
cd ~/Documents/esp32/xiaozhi-esp32
export IDF_PATH=~/.espressif/v6.1.1/esp-idf
export ESP_IDF_VERSION=6.1.1
export PATH="$HOME/.espressif/tools/python/v6.1.1/venv/bin:$PATH"
~/.espressif/tools/ninja/1.12.1/ninja -C build

cp build/xiaozhi.bin \
   ~/Documents/esp32/xiaozhi-server/main/xiaozhi-server/data/bin/esp32-s3-rlcd-4.2_2.6.2.bin
```

**2. 确认下载地址可达**（设备是从局域网 IP 拉的，别用 127.0.0.1）：

```bash
curl -sI http://192.168.1.4:8003/xiaozhi/ota/download/esp32-s3-rlcd-4.2_2.6.2.bin | head -3
# HTTP/1.1 200 OK
# Content-Length: 2709568
```

**3. 下发升级指令。** 在服务台「设备」页点「刷此版本」（它会向设备下发 MCP
`self.upgrade_firmware(url)`，设备随后自己下载并刷写）。

### 3.6 怎么看成功没

- **接口返回不代表已经升完**：下发只是发一条 MCP 调用，设备随后在后台关音频通道、
  下载、写 flash。真正的判据是服务器日志里出现设备自己发的那条：
  ```
  "GET /xiaozhi/ota/download/esp32-s3-rlcd-4.2_2.6.2.bin HTTP/1.1" 200
  ```
- 重启后设备会自己 POST 一次 OTA 检查，User-Agent 带着版本号：
  ```
  "POST /xiaozhi/ota/ HTTP/1.1" 200 ... "esp32-s3-rlcd-4.2/2.6.2"
  ```
- 也可以直接问设备（同一条 MCP 路径，`self.get_system_info`），
  `application.version` 是新版本号、`ota.label` 是它现在跑在哪个分区。

### 3.7 用快照远程看屏幕

设备有个 MCP 工具 `self.screen.snapshot`：把当前 LVGL 画面截成 JPEG，POST 到你指定的 URL。
用它可以在电脑上看设备屏幕，不用凑到板子跟前。

先在电脑上起一个接收端（**要支持 chunked 请求体**，设备的 HTTP 客户端不带 Content-Length）：

```python
# /tmp/upload_server.py
import socket
PORT = 8099
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("0.0.0.0", PORT)); s.listen(5)
while True:
    c, _ = s.accept()
    f = c.makefile("rb")
    f.readline()                                   # 请求行
    headers = []
    while True:                                    # 请求头
        line = f.readline()
        if not line or line in (b"\r\n", b"\n"):
            break
        headers.append(line.decode("latin1").strip())
    body = b""
    if any(h.lower().startswith("transfer-encoding: chunked") for h in headers):
        while True:                                # chunked 解码
            n = int(f.readline().split(b";")[0], 16)
            if n == 0:
                f.readline(); break
            body += f.read(n); f.read(2)
    else:
        cl = int(next((h.split(":")[1] for h in headers
                       if h.lower().startswith("content-length")), 0))
        body = f.read(cl)
    open("/tmp/screen.jpg.raw", "wb").write(body)
    c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
    c.close()
```

再让设备把快照传过来（`mcp_call.py` 在 `/tmp/rlcd_flash/`）：

```bash
python3 /tmp/rlcd_flash/mcp_call.py tools/call \
  '{"name":"self.screen.snapshot","arguments":{"url":"http://192.168.1.4:8099/upload","quality":90}}'
```

返回 `{"success":true,...,"text":"true"}` 就是传完了。收到的 multipart 体里
`\xff\xd8\xff` 到 `\xff\xd9` 之间就是 JPEG。

> **注意**：快照拍的是 LVGL 的 RGB565 画面，**不是**面板上真正点亮的 1bit 效果。
> 1bit 转换发生在 `custom_lcd_display.cc` 的 `Lvgl_flush_cb` 里。
> 想看真实面板效果，得把这个 JPEG 再按同一套 luma 规则转成黑白。

### 3.8 出错了怎么退

新固件写在另一个分区，老的还在原地，而且开了
`CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y`：新固件起来后会在
`main/ota.cc` 里调 `esp_ota_mark_app_valid_cancel_rollback()` 把自己标成有效；
要是它起不来（没走到那行就崩），bootloader 会自动跳回上一个分区。
真要手动救场，再用串口烧录（手动进下载模式）。

---

## 四、故障处理

### 4.1 串口被占用

```
Could not open /dev/cu.usbmodem3101, the port is busy or doesn't exist
```

查谁占着：

```bash
lsof /dev/cu.usbmodem3101
```

常见占用者：串口监控脚本、`miniterm`、之前的 esptool 进程。`kill` 掉再烧。

### 4.2 手动进下载模式（串口烧录必须这么做）

**这块板子没有自动复位电路。** ESP32-S3 内置的 USB-Serial-JTAG 的 DTR/RTS
并没有接到 EN/IO0 上，所以 esptool 的 `default-reset` / `usb-reset` 时序对芯片
**完全无效**——esptool 会一直卡在 `Failed to connect ... No serial data received`。

2026-12-10 的判据：发完 DTR/RTS 时序后，设备到服务端的 TCP 连接
源端口纹丝不动（`192.168.1.6:57374` → 仍是 `57374`），芯片根本没复位。

**进下载模式的正确做法**：拔掉 USB → **按住 BOOT 键不放** → 插上 USB →
松开 BOOT → 再执行烧录命令。此时芯片已经在 ROM 下载模式，
esptool 用哪个 `--before` 都无所谓。

**日常改代码后别用这条路**，用 [三·补 OTA 烧录](#三补ota-烧录推荐全程不用按键)。

以下情况仍然只能手动进下载模式：

1. **烧错了分区表**，芯片启动即崩溃，USB-JTAG 都拉不起来
2. **固件里有死循环**，堵死中断，JTAG 无响应
3. **上一次烧录中途失败**，芯片停在不完整状态

### 4.3 波特率太高导致丢包

`460800` 稳定。想快可以试 `921600`，报错就退回 `460800`：

```
A fatal error occurred: Timed out waiting for packet header
```

### 4.4 烧完后卡在 boot 循环

三种可能：

1. **分区表和应用对不上** → 重刷场景 B 的四个文件
2. **`otadata` 指向了空分区** → 烧 `build/ota_data_initial.bin` 到 `0xD000`
3. **供电不足** → 换一根质量好的 USB 线，或换一个 USB 口（别用 hub）

### 4.5 烧完设备不出声 / AEC 异常

**先试试拔插 USB 冷启动。**

esptool 写完默认执行 hard reset（`--after hard_reset`），正常情况够用。但音频、AEC 相关的外设初始化在极少数情况下需要一次真正的断电上电——如果烧完发现麦克风不工作或回声消除异常，拔插一次 USB 再试。

**这不是必做步骤**，只是遇到异常时的第一个排查动作。

---

## 五、验证

### 5.1 看版本

```bash
~/.espressif/tools/python/v6.1.1/venv/bin/python -m serial.tools.miniterm /dev/cu.usbmodem3101 115200
```

看到这些就对了：

```
project version: 2.6.2
news poll started (2s period)
```

按 `Ctrl+]` 退出 miniterm。

### 5.2 看关键模块

串口日志里逐项确认：

| 日志 | 含义 |
|------|------|
| `SHTC3 id rc=0 08 07 XX` | 温湿度传感器通了 |
| `news poll started (2s period)` | 新闻轮询启动 |
| `Loaded custom text font` | 字库加载成功 |
| `Failed to get asset data` | assets 分区有问题，重烧 `0x800000` |

### 5.3 看设备是否连上服务端

```bash
curl -s http://127.0.0.1:8004/devices
```

> 这个接口只反映服务端 WebSocket 注册表；以实际唤醒对话和服务端日志为准。

有设备信息就说明 WiFi 连上了、WS 通了。

### 5.4 验证备份完整性（可选）

只在还原后怀疑数据有问题时才需要做。平时不用：再读一次 16MB 比对：

```bash
shasum -a 256 ~/Documents/esp32/firmware-backups/esp32-s3-rlcd-4.2-full-20261210-080000.bin
# 与备份时记下的值对比
```

---

## 六、完整流程（一次做完：备份 → 编译 → 烧录）

```bash
set -e
cd ~/Documents/esp32/xiaozhi-esp32

PY=~/.espressif/tools/python/v6.1.1/venv/bin/python
PORT=/dev/cu.usbmodem3101
BAUD=460800

# 1. 备份当前设备（先备份，后编译，确保备份的是"烧之前"的状态）
TS=$(date +%Y%m%d-%H%M%S)
mkdir -p ~/Documents/esp32/firmware-backups
$PY -m esptool --port $PORT --baud $BAUD \
    read_flash 0 0x1000000 \
    ~/Documents/esp32/firmware-backups/esp32-s3-rlcd-4.2-full-$TS.bin
echo "备份完成：$TS"

# 2. 编译
export IDF_PATH=~/.espressif/v6.1.1/esp-idf
export ESP_IDF_VERSION=6.1.1
export PATH="$HOME/.espressif/tools/python/v6.1.1/venv/bin:$PATH"
~/.espressif/tools/ninja/1.12.1/ninja -C build

# 3. 烧录（串口，必须先手动进下载模式：按住 BOOT 插 USB，见 4.2）
$PY -m esptool --port $PORT --baud $BAUD write_flash \
    0x20000 build/xiaozhi.bin

echo "烧录完成。看串口确认版本号。"
```

**顺序很重要：先备份再编译。** 这样备份的是设备上"烧之前"的固件，出了问题能退回去。

**进下载模式这一步必须有手。** 拔 USB → 按住 BOOT → 插 USB → 松开 BOOT，
然后再跑上面的命令。esptool 的自动复位对这块板子无效（见 4.2）。

**日常改代码建议走 OTA**（见 [三·补](#三补ota-烧录推荐全程不用按键)）：
既不用按键，也不用备份 16MB，30 秒就完事。串口这条路留给
"烧坏分区表 / 固件起不来 / 上次烧录中断"这类救场场景。

---

## 七、什么时候该备份

- **每次烧新固件之前**（哪怕只改了一行代码）
- **改分区表、改字库、改语音模型之前**（这三类影响 assets 分区）
- **上游代码大面积合并之后**
- 设备状态好、跑通了别的东西之后（留一个"已知良好"的快照）

**不必每次改代码都备份。** 如果只是调 UI 参数，编译产物在手，退回去重编译就行，不用占 16MB。

---

## 八、相关文档

- `DEPLOYMENT.md` — 从零搭建整机，含端口分配、依赖、配置项
- `FIRMWARE.md` — 固件相对上游的改动记录、编译参数、日志解读
- `OPERATIONS.md` — 日常运维与故障排查
- `CUSTOMIZATIONS.md` — 本机定制点与 AEC 的 confgen 流程
