# 固件改动记录 — ESP32-S3-RLCD-4.2

> 记录这台机器上**固件相对上游的所有改动**。
> 上游更新后重新合并时照这份改；换板子或重装也照这份。
>
> 统计依据：`git diff` / `git status`，核对时间 2026-12-10

---

## 零、改动总览

| 文件 | 改动量 | 干什么 |
|------|--------|--------|
| `main/CMakeLists.txt` | +3 / -2 | 字体图标从 30px 换 20px |
| `main/boards/waveshare/esp32-s3-rlcd-4.2/config.json` | +2 / -1 | 开多行消息；FreeRTOS tick 提到 1000Hz |
| `main/boards/.../custom_lcd_display.h` | +47 | 位图缓存接口 |
| `main/boards/.../custom_lcd_display.cc` | +164 | 防止主区被刷白；RGB565 → 1bit 的亮度换算 |
| `main/boards/.../waveshare-s3-rlcd-4.2.cc` | +371 | 温湿度传感器、新闻轮播、主区拉图 |
| `main/display/lcd_display.h` | +12 | 新闻/温湿度组件 |
| `main/display/lcd_display.cc` | +250 / -33 | 顶栏三段式布局 |

**7 个文件，810 行新增，35 行删除。**

当前固件版本：`PROJECT_VER "2.6.6"`（`CMakeLists.txt:12`）

> **2026-12-11 补充**：之后又改了 5 个文件（卡死修复 3 处 + 截图帧缓冲直读 2 个文件），
> 全量 `git diff --stat` 变成 **12 个文件，1519 行新增，111 行删除**。
> 新增内容见第十五～十八节。

---

## 一、屏幕布局（先理解这个，后面才看得懂）

400×300 全反射屏，垂直切成三段：

```
y = 0   ┌──────────────────────────────────────┐
        │  WiFi   时间     温度计 23.1° 41%  图标 │  顶栏 0..37（38px）
y = 38  ├──────────────────────────────────────┤
        │                                      │
        │            主区位图                   │  主区 38..252（215px）
        │      （日历/股票/天气，服务端渲染）      │
        │                                      │
y = 253 ├──────────────────────────────────────┤
        │   [1] 新闻标题一                     │  字幕/新闻 253..299（47px）
y = 300 └──────────────────────────────────────┘
```

代码里的常量：

```cpp
static constexpr int kMainY = 38;    // 主区起点
static constexpr int kMainH = 215;   // 主区高度
static constexpr int kSubY  = 253;   // 副区（字幕/新闻）起点
static constexpr int kSubH  = 47;    // 副区高度
static constexpr int kSubW  = 400;   // 全宽
```

**三段互不重叠，各管各的。**

---

## 二、字体与图标：30px 改 20px

### 改了什么

`main/CMakeLists.txt`，RLCD 板子那段：

```cmake
elseif(CONFIG_BOARD_TYPE_WAVESHARE_ESP32_S3_RLCD_4_2)
    set(BOARD_DIR "waveshare/esp32-s3-rlcd-4.2")
-   set(BUILTIN_TEXT_FONT font_noto_sans_basic_30_4)
-   set(BUILTIN_ICON_FONT font_material_symbols_30_4)
+   set(BUILTIN_TEXT_FONT font_noto_sans_basic_20_4)
+   # 图标 30px -> 20px：与文字同号，顶栏不再被图标撑高（用户反馈过大）。
+   set(BUILTIN_ICON_FONT font_material_symbols_20_4)
```

**两个都要改。** 只改文字不改图标，顶栏高度还是被 30px 图标撑着，下面所有东西被往下挤。

### 为什么

30px 在 400×300 的屏上太大：顶栏占了将近 50px，主区被压到 200px 不到，一行日历都放不下。

20px 之后顶栏 38px，主区 215px，正好。

### 副作用

`font_noto_sans_basic_20_4` 是 **basic** 字库，字比 full 少。缺的字见 `CUSTOMIZATIONS.md` 第三节（"温""湿"就没有）。

---

## 三、多行消息开关

`main/boards/waveshare/esp32-s3-rlcd-4.2/config.json`：

```json
"sdkconfig_append": [
    "CONFIG_USE_WECHAT_MESSAGE_STYLE=n",
-   "CONFIG_USE_DEVICE_AEC=y"
+   "CONFIG_USE_DEVICE_AEC=y",
+   "CONFIG_USE_MULTILINE_CHAT_MESSAGE=y"
]
```

**这个文件是"板子级"的 sdkconfig 追加。** 编译时会被追加到 `sdkconfig.defaults` 链上，所以这里的设置不会被 `ninja` 覆盖——这是比手改 `sdkconfig` 更干净的做法。

`CONFIG_USE_MULTILINE_CHAT_MESSAGE=y`：字幕可以多行，长句不会被截成一行滚动。

### 和 AEC 的关系

`CONFIG_USE_DEVICE_AEC=y` 本来就在这个文件里。所以 AEC 其实**有两条生效路径**：

1. 这个 `config.json` 的 `sdkconfig_append`（板子级）
2. `confgen.py` 直接写 `sdkconfig`（工程级）

**`sdkconfig_append` 优先级更高**，因为它是在生成 `sdkconfig` 之后追加的。

这意味着：即便 `sdkconfig` 被删了重建，只要 `config.json` 里有这一行，AEC 还是开的。`CUSTOMIZATIONS.md` 第一节那套 confgen 流程是"确保生效"的保险手段，不是唯一途径。

### 协议上报的 `aec` 字段是 `false`，这是对的

设备 hello 里上报：

```json
"features": { "mcp": true, "udp_probe": true, "aec": false, "glyph_push": true }
```

看到 `aec: false` 不要以为是 AEC 没开。看 `main/protocols/protocol.cc:16-20`：

```cpp
#if CONFIG_USE_SERVER_AEC
    cJSON_AddBoolToObject(features, "aec", true);
#else
    cJSON_AddBoolToObject(features, "aec", false);
#endif
```

**这个字段的语义是「服务端要不要做 AEC」，不是「设备做不做 AEC」。**

我们开的是 `CONFIG_USE_DEVICE_AEC=y`，`CONFIG_USE_SERVER_AEC` 关闭，
所以上报 `false` 正是告诉服务端「你自己别做回声消除了，设备这边处理了」。

服务端收到后（`core/handle/helloHandle.py:71`）：

```python
if features.get("aec"):
    conn.client_aec = True
```

`client_aec` 为假 → 服务端不做 AEC。**链路前后一致，不是 bug。**

**判断 AEC 到底有没有生效，看服务端日志里的 `"mode"`，不是看这个字段：**

```bash
grep '"type":"listen"' tmp/server.log | tail -3
# "mode":"realtime"  → AEC 生效
# "mode":"auto"      → 没开
```

---

## 四、顶栏重做：三段绝对定位

### 原来什么样

`main/display/lcd_display.cc` 里顶栏用的是 flex `SPACE_BETWEEN`，元素自动分布。

问题是：元素一多，就互相推挤；字数一变，位置就跳。

### 改成什么

```cpp
// RLCD-TOPBAR: 顶栏改为绝对定位三段式 —— 左 WiFi / 1/4 处时间 /
// 1/2 处起温湿度 / 右端图标。flex SPACE_BETWEEN 会把元素推来推去，
// 无法满足"固定分数位置"的排版要求。
lv_obj_set_style_layout(top_bar_, LV_LAYOUT_NONE, 0);
```

位置全写死：

```cpp
lv_obj_align(network_label_, LV_ALIGN_LEFT_MID, 0, 0);                      // 左端 WiFi
lv_obj_align(notification_label_, LV_ALIGN_LEFT_MID, LV_HOR_RES / 4, 0);    // 1/4 处
lv_obj_align(indoor_icon_, LV_ALIGN_LEFT_MID, LV_HOR_RES / 2 + 12, 0);      // 1/2 偏右
lv_obj_align(right_icons, LV_ALIGN_RIGHT_MID, 0, 0);                        // 右端
```

**温湿度为什么不挂在 `right_icons` 里**：那是右对齐容器，挂进去会被推到最右边。所以单独挂在 `top_bar_` 上。

### 温湿度显示

```cpp
indoor_icon_  →  温度计图标（Material Symbols）
indoor_label_ →  "23.1° 41%"
```

图标只创建一次，`indoor_icon_ready_` 标记；首次有数据时按图标实际宽度对齐文字，之后不再动。

**顶栏不写"温度""湿度"两个字**，因为 basic 字库没有。只写数字和符号。

---

## 五、SHTC3 温湿度传感器

### 文件

`main/boards/waveshare/esp32-s3-rlcd-4.2/waveshare-s3-rlcd-4.2.cc`

### 踩过的坑（重要）

```cpp
// 地址 0x70 是 SHTC3！之前错用 0x51（那颗是另一颗未校准的传感器），
// 地址错了但 ACK 正常、CRC 也"对"，所以一直在读全 0 还不报错。
// 命令与时序全部对齐 Waveshare 官方示例 05_I2C_SHTC3。
static constexpr uint8_t kAddr = 0x70;
```

**I2C 地址写错，总线上却有人应答**，所以读出来是全 0 而不报错。这种错误最难查。

### 时序

```cpp
static constexpr uint8_t kShtc3Wake[2]    = {0x35, 0x17};   // 唤醒，等 50ms
static constexpr uint8_t kShtc3Measure[2] = {0x78, 0x66};   // 测量
```

CRC8 自己实现（`Crc8()`），多项式 0x31。

### 自检

每次读之前先读芯片 ID（命令 `0xEFC8`），日志里会打：

```
SHTC3 id rc=0 08 07 XX
```

前两字节是 `0x0807` 才对。看到 `00 00` 就是没通。

### 数据去哪

三处：

1. **顶栏立即显示**（不等主区刷新）
2. **POST 到服务端** `http://192.168.1.4:8004/api/indoor?t=23.1&h=41`
3. 服务端存下来，下次渲染主区位图时画进图里

---

## 六、主区位图：防白屏

### 问题

主区位图是**直接写进 `DispBuffer`** 的，LVGL 完全不知道有这块内容。

结果：LVGL 每次整屏重绘（比如字幕变化、图标刷新），就把主区一起刷白。

### 解法

`custom_lcd_display.h` 加一个位图缓存：

```cpp
// RLCD-FIX: LVGL 每次 flush 都会把整个 DispBuffer 推给屏幕，而主区位图是
// 直接写进 DispBuffer 的，LVGL 不知道它，整屏重绘时会把它刷成白色。
// 这里缓存一份位图，flush 推屏前重新贴回主区，保证主区永不被抹掉。
uint8_t *MainBitmap = NULL;   // 1bpp 裸位图（stride=ceil(w/8)）
int MainBmpY = 0;
int MainBmpW = 0;
int MainBmpH = 0;
void RestoreMainBitmap();
```

`RestoreMainBitmap()` 在每次 flush 前把缓存的位图重新画一遍：

```cpp
void CustomLcdDisplay::RestoreMainBitmap() {
    if (MainBitmap == nullptr || DispBuffer == nullptr) return;
    const int stride = (MainBmpW + 7) >> 3;
    for (int row = 0; row < MainBmpH; row++) {
        const uint8_t* line = MainBitmap + row * stride;
        const int y = MainBmpY + row;
        if (y < 0 || y >= height_) continue;
        for (int x = 0; x < MainBmpW; x++) {
            if (x >= width_) break;
            const bool on = (line[x >> 3] >> (7 - (x & 7))) & 0x01;
            RLCD_SetPixel(x, y, on ? ColorBlack : ColorWhite);
        }
    }
}
```

**这是整个固件改动里最关键的一处。** 没有它，主区位图会不停闪白。

### 对外接口

```cpp
bool RLCD_DrawBitmap(int y_start, int h, int w, const uint8_t* bmp);      // 画一次
bool RLCD_SetMainBitmap(int y_start, int h, int w, const uint8_t* bmp);   // 画 + 长期持有
bool RLCD_SetSubBitmap(int y_start, int h, int w, const uint8_t* bmp);    // 副区
```

**位图格式**：row-major，1bpp，MSB 在前，stride = `ceil(w/8)`。这是服务端 `to_1bpp()` 的输出格式，两边必须一致。

### LVGL 刷出来的像素怎么变成 1bit

面板是全反射的黑白屏，LVGL 那边却是 RGB565。转换发生在
`custom_lcd_display.cc` 的 `Lvgl_flush_cb` 里，**每个像素都要判一次黑还是白**。

上游原版是这么判的：

```cpp
uint8_t color = (*buffer < 0x7fff) ? ColorBlack : ColorWhite;
```

**这是错的。** RGB565 的数值不是亮度：它的隐含权重是 R≈0.75 / G≈0.23 / B≈0.01，
而人眼亮度是 R 0.21 / G 0.72 / B 0.07。于是偏绿的边缘被判成黑（笔画变粗），
偏红的边缘被判成白（笔画变细），纯白（`0xFFFF`）勉强能过，纯黑（`0x0000`）也过。

正确的判法是按标准 luma 算，并且**先把 5/6bit 分量放大回 8bit**：

```cpp
uint16_t px = *buffer;
uint32_t r = ((px >> 11) & 0x1F) << 3;   // 5bit -> 8bit
uint32_t g = ((px >> 5)  & 0x3F) << 2;   // 6bit -> 8bit
uint32_t b = ( px        & 0x1F) << 3;   // 5bit -> 8bit
uint8_t luma = (uint8_t)((r * 77 + g * 151 + b * 28) >> 8);
uint8_t color = (luma < 128) ? ColorBlack : ColorWhite;
```

> **踩过的坑**：中间有一版忘了放大分量，直接拿 5/6bit 的值乘 8bit 权重，
> 结果 luma 最大只有 49，**整屏所有像素都判成黑**。表现是"顶栏底栏一片黑，
> 只有主区位图正常"——主区正常是因为位图走 `RLCD_DrawBitmap` 直接写点，
> 根本不经过 flush。纯白算出来是 250，纯黑是 0。

改这个函数之后，**一定要在真板子上看一眼**，编译通过不代表显示对。
用 `self.screen.snapshot` 把画面拉回来按同一套规则转成黑白，可以提前验一遍（见
`FLASHING.md` 3.7）。

---

## 七、主区拉图：从"一次就死"到"自动重试"

### 原来的问题

```cpp
// 原实现"12 秒拉一次，失败就再也没有"，服务端文件一缺失主区就永久空白。
```

### 现在

```cpp
void FetchScreenOnce() {
    PublishIndoor();
    const bool ok = FetchScreen("http://192.168.1.4:8004/notify_audio/demo.bin");
    if (screen_timer_ != nullptr) {
        const uint64_t next_us = ok ? (5ull * 60 * 1000 * 1000)   // 成功：5 分钟
                                    : (20ull * 1000 * 1000);      // 失败：20 秒重试
        esp_timer_start_once(screen_timer_, next_us);
    }
}
```

**成功 5 分钟刷新一次，失败 20 秒重试。**

主区位图是"常驻内容"，不是调试用的临时画面——日历股票天气不需要秒级更新，5 分钟够了。

### 尺寸校验

```cpp
constexpr size_t kExpect = ((kW + 7) >> 3) * kH;   // 400/8 * 215 = 50 * 215 = 10750
if (len != kExpect) {
    ESP_LOGE(TAG, "FetchScreen size=%u expect=%u", ...);
    return false;
}
```

**字节数不对就丢弃。** 防止服务端改尺寸后画面撕裂。

---

## 八、新闻条：位图改成纯文本

### 演进过程

1. 最初：服务端渲染 400×47 的 1bpp 位图，推给设备贴到副区
2. 问题：位图和字幕抢同一块地方，谁先画谁显示，会互相遮
3. 现在：**新闻改走纯文本**，LVGL 当字幕渲染，和聊天字幕共用同一套 flex 布局，天然不重叠

```cpp
// RLCD-NEWS2: 新闻改走纯文本，由 LVGL 渲染，与字幕共用字幕栏，天然不遮挡。
snprintf(url, sizeof(url), "http://192.168.1.4:8004/notify_audio/news-%lld.txt", slot);
```

### 二选一机制

```cpp
void LcdDisplay::SetNewsVisible(bool visible) {
    // 字幕和新闻，同一时刻只显示一个
    lv_obj_add_flag(chat_message_label_, LV_OBJ_FLAG_HIDDEN);   // 或 remove
    lv_obj_remove_flag(news_label_, LV_OBJ_FLAG_HIDDEN);        // 或 add
}
```

**有字幕显示字幕，没字幕显示新闻。**

### 时间片对齐

```cpp
// 关键：esp_timer_get_time() 是"开机后微秒"，不是 epoch。
// 服务端用 epoch 算时间片，必须用系统时钟换算，否则 slot 永远对不上。
time_t now = time(nullptr);
if (now < 1700000000) {   // 尚未对时，等下一轮
    ESP_LOGI(TAG, "news: waiting for time sync");
    return;
}
int64_t slot = (int64_t)(now / 10) * 10 * 1000;
```

**10 秒一个时间片**，服务端按 slot 命名文件（`news-<slot>.txt`），设备按 slot 拉。设备还没 NTP 对时（`now < 1700000000`）就跳过，避免拉到不存在的文件。

### 轮询周期 9s 改 2s

```cpp
// 原来 9s 周期：start_periodic 首次也要等满 9s，且对时未完成时静默跳过，
// 最坏要 18s 才出第一条新闻。改为 2s 周期，去重靠 last_news_slot_，
// 同一 slot 不会重复拉，所以周期变短不会增加流量。
static const uint64_t kPeriodUs = 2 * 1000 * 1000ULL;
```

**去重靠 `last_news_slot_`**：同一个 slot 只拉一次。所以 2 秒轮询不会增加流量，只是开机更快出第一条。

### 开机占位

```cpp
display_->SetNewsText("你好，正在获取今日信息…");
```

主区位图要 3 秒后才到，这期间屏幕是空的。先放一句话，等真内容来了自然覆盖。

---

## 九、写死的 IP（隐患）

设备里三处写死 `192.168.1.4`：

| 行 | URL | 用途 |
|----|-----|------|
| 149 | `http://192.168.1.4:8004/api/indoor` | 上报温湿度 |
| 262 | `http://192.168.1.4:8004/notify_audio/news-%lld.txt` | 拉新闻 |
| 387 | `http://192.168.1.4:8004/notify_audio/demo.bin` | 拉主区位图 |

**Mac 换 IP 就得重编固件烧录。**

### 更好的做法（未实施）

设备启动时要连 OTA 地址（`8003`）拉配置，那个地址本来就从固件里配的，但服务端地址可以通过 OTA 返回给设备。

改法：OTA 响应里加一个字段，设备收到后存到 NVS，下次用 NVS 里的地址而不是硬编码。

**没做**，因为当前 IP 在路由器上做了 DHCP 绑定，实际不会变。但换网络环境（比如搬到公司）就得处理。

---

## 十、编译与烧录

### 编译

**推荐用 `scripts/build.py`**（上游的规范入口）。它会**每次重新生成 `sdkconfig`**，
把 `sdkconfig.defaults`、`sdkconfig.defaults.esp32s3` 和板子 `config.json` 里的
`sdkconfig_append` 合成一份新的 `sdkconfig`——改 Kconfig 选项必须走这条路，
因为 `sdkconfig.defaults` 只对「尚未设置」的项生效，光改 defaults 文件不重生成
是不生效的。

```bash
export IDF_PATH=~/.espressif/v6.1.1/esp-idf
export ESP_IDF_VERSION=6.1.1
export PATH="$HOME/.espressif/tools/xtensa-esp-elf/esp-15.2.0_20251204/xtensa-esp-elf/bin:$HOME/.espressif/tools/ninja/1.12.1:$HOME/.espressif/tools/python/v6.1.1/venv/bin:$PATH"
cd ~/Documents/esp32/xiaozhi-esp32
python3 scripts/build.py waveshare/esp32-s3-rlcd-4.2 --name esp32-s3-rlcd-4.2
```

**PATH 里必须有 venv、ninja 和 xtensa 工具链**，缺一个会分别报：

| 缺什么 | 报错 |
|--------|------|
| venv | `generated_assets.bin` 那步 `/bin/sh: python: command not found` |
| xtensa 工具链 | `The CMAKE_C_COMPILER: xtensa-esp32s3-elf-gcc is not a full path and was not found in the PATH` |
| ninja | cmake 退回 Unix Makefiles，和已有的 Ninja 构建目录冲突：`Does not match the generator used previously: Ninja` |

只想增量编译、已经有一份对的 `sdkconfig` 时，可以直接：

```bash
~/.espressif/tools/ninja/1.12.1/ninja -C build
```

产物：

```
build/bootloader/bootloader.bin            16,544 字节
build/partition_table/partition-table.bin
build/xiaozhi.bin                       2,709,568 字节
```

### 烧录

```bash
PY=~/.espressif/tools/python/v6.1.1/venv/bin/python
$PY -m esptool --port /dev/cu.usbmodem3101 --baud 460800 write_flash \
  0x0      build/bootloader/bootloader.bin \
  0x8000   build/partition_table/partition-table.bin \
  0x20000  build/xiaozhi.bin \
  0x800000 build/generated_assets.bin
```

**四个偏移：`0x0` / `0x8000` / `0x20000` / `0x800000`。** 写 `0x10000` 会 MMU abort。
`0x800000` 是 assets 分区（字库 + 语音模型），改字库或换模型时才需要烧。

> 串口烧录必须手动进下载模式（按住 BOOT 插 USB），见 `FLASHING.md` 4.2。
> 日常只改代码的话走 OTA，命令见 `FLASHING.md` 「三·补」。

全盘备份见 `DEPLOYMENT.md` 第八节。

---

## 十一、日志怎么看

设备串口输出，关键字：

| 日志 | 意思 |
|------|------|
| `SHTC3 id rc=0 08 07 XX` | 传感器正常 |
| `SHTC3 id rc=0 00 00 XX` | 传感器没通，查 I2C |
| `news poll started (2s period)` | 新闻轮询已启动 |
| `news: waiting for time sync` | 还没对时，正常，等一会儿 |
| `FetchScreen size=%u expect=%u` | 拉到的位图尺寸不对 |
| `FetchScreen open failed` | 连不上服务端 |
| `PERF 100 flush in ... fps` | 每 100 帧的刷屏性能，见第十四节 |

---

## 十二、这一份怎么用

**上游更新后**：

```bash
cd ~/Documents/esp32/xiaozhi-esp32
git stash                # 或 git diff > /tmp/my-firmware-changes.patch
git pull
# 照本文逐条改回去
```

**备份现在这一版**：

```bash
git diff > ~/Documents/esp32/firmware-backups/my-changes-$(date +%Y%m%d).patch
```

**注意**：`git diff` 不含新增文件。`custom_lcd_display.h/.cc` 里新增的函数都在已有文件里，所以 `git diff` 能覆盖。但如果你以后新建了 `.cc` 文件，要单独拷。

---

## 十三、目录里那些 .bak 文件

`git status` 能看到一堆备份：

```
main/CMakeLists.txt.bak.20261208-icon
main/boards/.../waveshare-s3-rlcd-4.2.cc.bak.20261208
main/boards/.../waveshare-s3-rlcd-4.2.cc.bak.20261208-2
main/boards/.../waveshare-s3-rlcd-4.2.cc.bak.20261208-topfmt
main/display/lcd_display.cc.bak.20261208-icon2
main/display/lcd_display.cc.bak.20261208-move
main/display/lcd_display.cc.bak.20261208-topbar
sdkconfig.bak.20261209225604
sdkconfig.bak.20261209230814
sdkconfig.bak.20261209230819
sdkconfig.bak.20261209230822
sdkconfig.pre_aec.230825
```

**这些是改动过程中的临时备份，不进版本库，留着确认稳定后可以删。**

真正该保留的备份是 `~/Documents/esp32/firmware-backups/` 里的全盘镜像。

---

## 十四、跑马灯卡顿：帧率从 7fps 提到 50fps

### 现象

底栏新闻向左滚动是**一顿一顿**的，不像平滑移动。

新闻滚动速度是 60 px/s（`lcd_display.cc` 里
`lv_obj_set_style_anim_duration(..., lv_anim_speed_clamped(60, 300, 60000))`）。
**只要帧率够高，这 60 px/s 看起来就是平滑的**；帧率一低，文字每次跳一大格，
就成了"一顿一顿"。所以问题不在动画速度，在帧率。

### 怎么量的

`custom_lcd_display.cc` 的 `Lvgl_flush_cb` 里加了一段计数，每 100 帧打一行：

```
I (122093) CustomDisplay: PERF 100 flush in 1984 ms => 50.4 fps | px=6652us restore=7us push=3452us gap=9953us px_n=13870
```

| 字段 | 意思 |
|------|------|
| `flush in 1984 ms` | 100 帧用了多久 |
| `fps` | 1000 / 每帧毫秒数 |
| `px` | RGB565 → 1bit 的转换耗时 |
| `restore` | 重新贴主区位图的耗时 |
| `push` | SPI 把 `DispBuffer` 推给屏幕的耗时 |
| `gap` | 上一帧推完到下一帧开始的空档 |
| `px_n` | 这一帧刷了多少像素 |

`px + restore + push + gap` 就是一帧的总时间。**要盯的是 fps 和 gap。**

### 病根一：查表在 PSRAM 里，每像素 3µs

原来的 `RLCD_SetPixel` 是查两张 PSRAM 查表算字节位置：

```cpp
// 已删除
uint16_t *PixelIndexLUT;   // uint16_t[400][300] = 240 KB
uint8_t  *PixelBitLUT;     // uint8_t [400][300] = 120 KB
```

两张表都是 **`[x][y]` 布局**，横屏时 x 的跨步是 300 字节（不是 4 字节），
所以每一次访问都是一次随机跳的 PSRAM 读，**每次约 3 µs**。一帧 13870 个像素
乘两次查表，就是 **约 47 ms**——一帧的绝大部分时间花在查表上。

**帧率只剩 7 fps**，文字每秒跳 8.4 px，所以是"一顿一顿"的。

**改法**：位寻址的布局是固定的（横屏 2 列 × 4 行一个字节），直接用算术算位置，
不用查表：

```cpp
// 横屏：字节序号 = (x>>1)*(height/4) + ((height-1-y)>>2)
//        位序号   = 7 - ((((height-1-y)&3)<<1) | (x&1))
// 竖屏：字节序号 = (y>>1)*(width/4) + (x>>2)
//        位序号   = 7 - (((x&3)<<1) | (y&1))
```

这两条公式和原来的查表**逐位等价**（400×300 横屏和 300×400 竖屏各验过，
120000 个像素 0 处不一致），但纯 ALU，不碰 PSRAM。

顺带把两张表（共 360 KB PSRAM）整个删掉。

**效果**：`px` 从 46932 µs 降到 5406 µs（快 8.7 倍），帧率 **7 → 31.6 fps**。

### 病根二：FreeRTOS tick 只有 100Hz

改完还是 31.6 fps，看 `gap`：**23 ms**。这 23 ms 不是 LVGL 的刷新周期
（`LV_DEF_REFR_PERIOD` 本来就是 16 ms，板子 `config.json` 里也显式写了
`CONFIG_LV_DEF_REFR_PERIOD=16`；`lv_conf_kconfig.h` 会 `#include "sdkconfig.h"`，
所以这个值是生效的）。

真正的限制在 `esp_lvgl_port` 的任务循环里：

```c
TickType_t wait = (pdMS_TO_TICKS(task_delay_ms) >= 1 ? pdMS_TO_TICKS(task_delay_ms) : 1);
events = xEventGroupWaitBits(lvgl_port_ctx.lvgl_events, 0xFF, pdTRUE, pdFALSE, wait);
...
task_delay_ms = lv_timer_handler();
...
vTaskDelay(1);
```

`CONFIG_FREERTOS_HZ=100` 时 tick 是 **10 ms**，于是：

- `xEventGroupWaitBits` 至少等 1 个 tick = 10 ms
- `vTaskDelay(1)` 又是 1 个 tick = 10 ms

**每轮循环固定 20 ms**，加上 8.8 ms 的刷屏 → 一帧 32 ms → 31 fps。天花板就在这儿，
跟刷屏代码优化无关。

**改法**：把 tick 提到 1000 Hz。走板子 `config.json` 的 `sdkconfig_append`
（见第十节，`sdkconfig.defaults` 对已存在的项不生效）：

```json
"sdkconfig_append": [
    "CONFIG_USE_WECHAT_MESSAGE_STYLE=n",
    "CONFIG_USE_DEVICE_AEC=y",
    "CONFIG_USE_MULTILINE_CHAT_MESSAGE=y",
    "CONFIG_LV_DEF_REFR_PERIOD=16",
    "CONFIG_FREERTOS_HZ=1000"
]
```

**效果**：空档从 23 ms 降到 10 ms，帧率 **31.6 → 50.4 fps**。

### 现在的成绩

| 版本 | px | gap | fps |
|------|----|-----|-----|
| 2.6.3（查表） | 46932 µs | — | **7** |
| 2.6.5（内联算术） | 5406 µs | 23231 µs | **31.6** |
| 2.6.6（tick 1000Hz） | 6300 µs | 10000 µs | **50.4** |

60 px/s 的滚动在 50 fps 下是每帧约 1.2 px，看起来已经连续了。

### 还能更快吗

能，但收益不大：现在一帧 19.8 ms，其中刷屏占 9.8 ms（`px` 6.3 + `push` 3.4）。
把 `px` 那 6.3 ms 优化到 2 ms 以内（改成按字节写、一次处理 2 个像素），
理论上能上 60 fps。代价是要重写 `Lvgl_flush_cb` 里的转换循环，
收益是 50 → 60 fps，**暂时没做**。

### 顺带记一笔：`lv_anim_speed_clamped` 的 max_time 会被截断

`lv_anim_speed_clamped(60, 300, 60000)` 里的 60000 ms 上限**不生效**：
`lv_anim_speed_clamped()` 内部把速度存成「10 单位/秒」，而 `max_time > 10000`
会被**静默截断到 10230**（LVGL 打个 WARN 就过去了）。
所以新闻文字超过约 613 px 时，实际滚动速度会**快于 60 px/s**。
现在这条新闻没超过，暂时看不出来，但新闻一变长就会露馅。


---

## 十五、屏幕卡死：LVGL 断言 + 帧缓冲并发（2026-12-11）

### 现象

昨夜 23:21 上电，约 **00:39 起屏幕冻结**：顶栏时间停 00:39、底栏新闻停滑、
画面完整不黑、**无法对话**。串口每 **10 秒**一条 `task_wdt`。
断电重启能恢复，但不是解决方案。

### 诊断结论（已实证）

**卡死点：`LV_ASSERT_MSG(!disp->rendering_in_progress, ...)` @ `lv_refr.c:286`**

栈（addr2line 打在 `build/xiaozhi.elf`）：

```
lv_inv_area                lv_refr.c:286
invalidate_area_core       lv_obj_pos.c:1632
lv_obj_invalidate          lv_obj_pos.c:1111
lv_label_mark_need_refr_text lv_label.c:1065
set_text_internal          lv_label.c:1019
LvglDisplay::SetStatus     lvgl_display.cc:160
LvglDisplay::UpdateStatusBar lvgl_display.cc:227
Application::Run           application.cc:...
```

`rendering_in_progress` 卡在 true → 说明**渲染线程（taskLVGL）在 flush 过程中死住了**，
主任务再动 LVGL 就撞断言。

### 三处修复（已实施、已编译、已烧录）

**① `FetchScreen` 的三个调用纳入同一把锁**

`main/boards/waveshare/esp32-s3-rlcd-4.2/waveshare-s3-rlcd-4.2.cc:430`

`FetchScreen` 跑在 **esp_timer 任务（ESP_TIMER_TASK）**，而 `Lvgl_flush_cb`
跑在 **taskLVGL**。两处都动 `DispBuffer`/`MainBitmap` 并推 SPI，
必须与 flush 共用同一把 `lvgl_mux` 串行化：

```cpp
DisplayLockGuard lock(display_);
if (!lock) {
    ESP_LOGE(TAG, "FetchScreen: display lock failed, drop frame");
    return false;          // ← 拿不到锁就丢这一帧
}
if (display_->RLCD_SetMainBitmap(kMainY, kH, kW, buffer.get())) {
    display_->RLCD_DrawBitmap(kMainY, kH, kW, buffer.get());
    display_->RLCD_Display();
}
```

否则两条任务并发往 SPI 队列塞事务，一方在 `spi_device_acquire_bus(portMAX_DELAY)`
上永久阻塞，另一方拿不到锁 → 渲染线程死。

顺带修掉 `RLCD_SetMainBitmap` 里 `free(MainBitmap)` 的 use-after-free。

**② 所有 `DisplayLockGuard` 锁失败后立即返回**

`main/display/lvgl_display/lvgl_display.cc` 多处。锁失败还继续执行 LVGL 操作，
照样能撞断言。锁失败 = 放弃这次操作，不是"继续试试"。

**③ `LV_ASSERT_HANDLER` 改为记录后 `esp_restart()`**

新建 `main/display/lvgl_assert_restart.h`：

```c
#define LV_ASSERT_HANDLER do { lvgl_assert_restart_handler(); } while (0);
```

通过 sdkconfig 的 `CONFIG_LV_ASSERT_HANDLER_INCLUDE="lvgl_assert_restart.h"` 接入。

**为什么必须改**：LVGL 默认 `LV_ASSERT_HANDLER` 是 `while(1);`
（`lv_conf_internal.h:1495`）→ 断言触发后**不重启、不 panic、永久自旋**，
IDLE0 被饿死，`task_wdt` 每 10 秒报警但永不自愈。
RLCD 是双稳态屏，残留最后一帧，看起来就是"冻结但画面完好"。

**不修改 `managed_components/lvgl__lvgl/`** —— 那个目录会被 `idf.py reconfigure` 覆盖。

### 未做：SPI 等待超时

`spi_device_acquire_bus` / `spi_device_get_trans_result` 的阻塞路径还没加超时。
待验证后再定。

---

## 十六、截图：LVGL 快照抓不到主区位图（2026-12-11）

### 需求

小智不在身边时，想主动截屏发出来看。设备本来就有 `self.screen.snapshot`
工具（`main/mcp_tools.cc:398`），但之前一直调不通。

### 三个坑，一个比一个隐蔽

**坑 1：服务端根本没去取 user-only 工具**

设备启动日志：

```
I (814) MCP: Add tool: self.screen.snapshot [user]
I (829) MCP: 11 tools registered: 4 visible to the model, 7 user-only
```

设备端 `main/mcp_server.cc` 的 `tools/list` 会跳过 user-only 工具，
除非请求带 `withUserTools`。而服务端
`core/providers/tools/device_mcp/mcp_handler.py` 原来发的是：

```json
{"jsonrpc":"2.0","id":2,"method":"tools/list"}
```

**没有 `params`** → 7 个 user-only 工具一个都拿不到，只看到 4 个。

改法（初次请求和分页请求都要加，否则分页会把 user-only 的丢掉）：

```python
"params": {"withUserTools": True},
```

**坑 2：设备的 HTTP 上传用 chunked 分块传输，没有 `Content-Length`**

第一版接收端按 `Content-Length` 读 → 收到 **0 字节** → 设备直接报：

```
{"success":false,"error":"Failed to upload screenshot: Transmit failed (transmit_failed)"}
```

接收端必须自己解析 chunk 边界：读 chunk size 行 → `read(size)` → 读尾部 CRLF →
size==0 结束。

**坑 3：主区位图根本不在 LVGL 对象树里（这个才是真问题）**

修完前两个坑，截图能上传了，但**主区整块是纯白**：

```
顶栏 0-37    dark%: 7.5     ← LVGL 对象
主区 38-252  dark%: 0.3     ← 几乎全白
底栏 253-299 dark%: 10.3    ← LVGL 对象
```

主区那 0.3% 集中在 `y=138~158, x≈200` —— 是中间那个 LVGL 机器人图标。

**根因**：这块屏是**两套并行绘制**：

| 区域 | 谁画的 | LVGL 对象树认不认 |
|---|---|---|
| 顶栏 / 底栏 | LVGL 对象 | ✅ |
| 主区位图 | `RLCD_DrawBitmap` → `RLCD_SetPixel()` 直接写 `DispBuffer` 内存 | ❌ |

`lv_snapshot_take()`（`managed_components/lvgl__lvgl/src/draw/snapshot/lv_snapshot.c:191`
→ `lv_snapshot_take_to_draw_buf`）是**从对象树重新渲染一份**，不是读帧缓冲。
对象树里没有主区位图 → 快照里主区全白。

**但数据完全正常**：串口有 `screen drawn 400x215@y38 (10750 bytes)`，
服务端 `demo.bin` 渲染出来 dark 11.2%，是「天气 + 股市看板」。

### 修法：帧缓冲直读（已实施）

`DispBuffer` 才是面板当前内容的**真实拷贝**（LVGL 也往里写）。
直接反解它，一比一还原物理屏幕。

**① `custom_lcd_display.h` 新增**

```cpp
uint8_t RLCD_GetPixel(uint16_t x, uint16_t y);
virtual bool SnapshotToJpeg(std::string& jpeg_data, int quality = 80) override;
```

**② `custom_lcd_display.cc` 新增实现**

打包公式必须与 `RLCD_SetPixel` 严格互逆（含 `landscape` 分支的 `inv_y` 翻转）：

```cpp
uint8_t CustomLcdDisplay::RLCD_GetPixel(uint16_t x, uint16_t y) {
    if (DispBuffer == nullptr || x >= (uint16_t)width_ || y >= (uint16_t)height_) {
        return ColorWhite;
    }
    uint32_t idx; uint8_t mask;
    if (landscape_) {
        const uint16_t inv_y = (uint16_t)(height_ - 1 - y);
        idx  = (uint32_t)(x >> 1) * (uint32_t)(height_ >> 2) + (uint32_t)(inv_y >> 2);
        mask = (uint8_t)(1u << (7 - (int)(((inv_y & 3) << 1) | (x & 1))));
    } else {
        idx  = (uint32_t)(y >> 1) * (uint32_t)(width_ >> 2) + (uint32_t)(x >> 2);
        mask = (uint8_t)(1u << (7 - (int)(((x & 3) << 1) | (y & 1))));
    }
    // 位=1 表示白色，位=0 表示黑色（见下方「颜色语义」）
    return (DispBuffer[idx] & mask) ? ColorWhite : ColorBlack;
}
```

覆写 `SnapshotToJpeg`：拿锁 → 逐像素反解成 RGB565（这块屏 1bpp，黑白二色）
→ `image_to_jpeg_cb` 编码。

**③ `lvgl_display.cc` 顺手修一个 bug**

```cpp
DisplayLockGuard lock(this);
if (!lock) {
    ESP_LOGE(TAG, "display lock timeout, skip snapshot");
    return false;      // ← 原来是 return true
}
```

锁失败返回 `true` 意味着**没截到图也告诉调用方"成功"**，然后把空/半截 JPEG 上传。

### ⚠️ 颜色语义：位=1 是白色，不是黑色

`RLCD_SetPixel` 里是：

```cpp
if (color) *p |= mask;   else   *p &= ~mask;
```

而 `custom_lcd_display.h:8-9`：

```cpp
ColorBlack = 0,     ColorWhite = 0xff
```

`ColorWhite` 是"真" → **`DispBuffer` 的位=1 表示白色，位=0 表示黑色**。

**第一次实现写成 `? ColorBlack : ColorWhite`，截出来黑白全反**
（暗像素 92% / 88% / 100%）。

**教训**：离线用 Python 验证打包公式时，我假设的是"位=1→黑"，与固件语义相反。
公式验证通过（**0 / 86000 误差**）但**颜色映射反了** —— 这类**自洽的错误**，
纯逻辑验证查不出来，必须真机截图 + 统计暗像素占比才能发现。

### 验证结果

```
             改前      改后      服务端原图
顶栏 0-37    7.5%     7.9%      —
主区 38-252  0.3%    11.4%     11.2%   ← 吻合
底栏 253-299 10.3%    9.0%      —
```

### 主动触发截图（不需要人在设备旁）

设备通过 WebSocket 直连服务端后，MCP 工具由服务端经这条连接下发。
在对话里让助手调用 `self.screen.snapshot`（或设备已注册的其它 MCP 工具）即可；
设备返回 `{"success":true,...,"text":"true"}` 才代表上传成功。

**配套的 `self.screen.preview_image`（user-only）** 能把一张图直接推到屏幕上显示，
调试布局比截屏还有用。

### 附带收获

以后这台小智**可以自己看屏了** —— 调主区位图布局、跑马灯、字幕栏，
直接截图自查，不用人在旁边描述。

### 烧录流程修正（esptool v5）

- `read-flash` 参数是 `ADDRESS SIZE`，**16MB 要写 `0x0 0x1000000`**。
  写 `0x1000000 0x1000000` 会报 `goes past 16MB by 0x1000000 bytes`
- 烧录后 `--after no-reset` 设备会停在 bootloader（`waiting for download`），
  需手动复位进 app：串口 `DTR=False, RTS=True`（EN 拉低复位，IO0 高 = 正常启动）
- 正常启动标志：`rst:0x15 (USB_UART_CHIP_RESET),boot:0x2b (SPI_FAST_FLASH_BOOT)`

### 全盘备份记录

烧录前各做一次 16MB dump，sha256 追加进
`~/Documents/esp32/firmware-backups/SHA256SUMS.txt`：

| 文件 | sha256 |
|---|---|
| `esp32-s3-rlcd-4.2-full-20261211162825.bin` | `e5281f525f62600d3f4fcda15975de8a7082cc416bf36a25c4de3b761fe38a7d` |
| `esp32-s3-rlcd-4.2-full-20261211163216.bin` | `02e8d5adcae8df251f8eef1d0c119f30cc3ab10bcd8d1b86b4895898f920196b` |

---

## 十七、新闻/字幕栏跑马灯：踩过的坑（2026-12-11）

### 方案

`LV_LABEL_LONG_CLIP` + 自控 `translate_x`，不用 LVGL 的 `SCROLL_CIRCULAR`。

| 参数 | 值 |
|---|---|
| 新闻节奏 | 静 3000ms → 左滑 → 停 1000ms |
| 新闻滑动时长 | `dur_ms = dist × 8000 / LV_HOR_RES` |
| 字幕 | `LV_LABEL_LONG_SCIRCULAR`，每句 4000ms |
| 序号 | `【1】`～`【8】` |
| 句号 | 服务端 `_ensure_period()` 补 |

### 踩过的坑

**① `lv_obj_set_x` 在 flex 容器里会被 reflow 覆盖**

要平移文字必须用 `lv_obj_set_style_translate_x` —— 它是纯渲染偏移，不参与布局。

**② label 宽度必须是 `LV_SIZE_CONTENT`**

宽度被设成 0 后，`CLIP` 模式下**什么都不显示**。

**③ `LV_LABEL_LONG_SCROLL_CIRCULAR` 只能向左**

源码实证：它的动画是 `lv_anim_set_values(0, 可视宽 - 文本宽)`，
**end 是负数** —— 起点文字就贴左边界，随后一路往左跑出屏外。
"句尾从右边界滑进来"永远发生不了，只能看着它跑到左边消失。
所以新闻栏改用 `CLIP` + 自己动 `translate_x`。

**④ `lv_anim_speed_clamped` 的 `max_time` 会被静默截断**

`lv_anim_speed_clamped(60, 300, 60000)` 里的 60000 ms 上限**不生效**：
内部把速度存成「10 单位/秒」，而 `max_time > 10000` 会被**静默截断到 10230**
（LVGL 打个 WARN 就过去了）。新闻文字超过约 613 px 时，实际滚动速度会**快于 60 px/s**。

**⑤ 新建但未启动的定时器等于没有**

补拉/重试必须显式 `esp_timer_start_once`。

**⑥ `news_roll_timer_` 与 `news_cycle_timer_` 必须是两个独立句柄**

一个是滚动的定时器，一个是切条的定时器，不能复用。

**⑦ 服务端「整段拼接」→ 已改为「一次传输、逐条播放」**

服务端 `news_roll()` 把 8 条用全角空格 U+3000 拼成一句，
固件再按 U+3000 切分缓存成 `news_items_`，一次只给 LVGL 一条。
**不能用 `\n`** —— `SCROLL_CIRCULAR` 遇到换行会分成两行滚。

### 服务端改动

`core/notify/notify_server.py`：

- `_ensure_period(text)`：条目末尾统一补中文句号 `。`，
  已带标点的不重复补（`_SENTENCE_END` 列表）
- 序号统一 `【n】`（U+3010/U+3011，CJK 标点，basic 与 common 字库都收）。
  之前混排 `①~⑦` + `[8]` —— 字库只收 U+2460..U+2466，⑧ 起没字形会渲染成空白

### 铺满 400px 是否太贴边

待用户看屏确认。当前新闻栏/字幕栏都是满屏 400，
备选是留 4～8px 边距。

---

## 十八、教训清单（速查）

### LVGL

- `LV_ASSERT_HANDLER` 默认是 `while(1)` → 断言后**永久自旋**，
  不重启、不 panic、饿死 IDLE0。必须自己接管。
- `lv_snapshot_take()` 是**从对象树重新渲染**，不是读帧缓冲。
  任何绕过 LVGL 直接写帧缓冲的绘制，快照都抓不到。
- `lv_obj_set_x` 在 flex 容器里会被 reflow 覆盖 → 用 `translate_x`。
- label 宽 0 + `CLIP` → 全不显示。宽度必须 `LV_SIZE_CONTENT`。
- `SCROLL_CIRCULAR` 只能向左滑入，不能从右边界滑进来。
- `lv_anim_speed_clamped` 的 `max_time > 10000` 会被静默截断到 10230。
- LVGL 横向裁剪：`CLIP` 模式不换行不滚动。

### FreeRTOS / ESP-IDF

- `esp_timer` 回调跑在 **ESP_TIMER_TASK**，操作 LVGL 必须 `Lock(1000)`。
- `DisplayLockGuard` 锁失败 = **立即返回**，不是"继续试试"。
- 新建但未启动的定时器等于没有 → 补拉/重试要显式 `esp_timer_start_once`。
- `spi_device_acquire_bus(portMAX_DELAY)` 永久阻塞是死锁的常见形态。

### 这块屏（RLCD 4.2）

- **两套并行绘制**：LVGL 管顶栏底栏，`RLCD_DrawBitmap` 直接写 `DispBuffer` 管主区。
- `DispBuffer` 的位 **=1 表示白色**（因为 `ColorWhite=0xff` 是"真"）。
- `landscape_`（width==400）分支的打包公式带 `inv_y` 翻转，
  反解时漏了就会上下颠倒。

### esptool v5

- `read-flash` = `ADDRESS SIZE`，16MB 是 `0x0 0x1000000`。
- 写完 `--after no-reset` 设备停在 bootloader，要手动复位进 app。
