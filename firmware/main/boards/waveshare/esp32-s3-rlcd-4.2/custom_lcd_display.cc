#include <vector>
#include <cstring>
#include <cstdio>
#include <mbedtls/base64.h>
#include <freertos/FreeRTOS.h>
#include <esp_lcd_panel_io.h>
#include <esp_log.h>
#include <esp_timer.h>
#include <esp_err.h>
#include "custom_lcd_display.h"
#include "lvgl_theme.h"
#include "lcd_display.h"
#include "esp_lvgl_port.h"
#include "assets/lang_config.h"
#include "settings.h"
#include "config.h"
#include "board.h"
#include "jpg/image_to_jpeg.h"

// 帧率日志：每 100 帧打一条，用来观察跑马灯的实际刷新帧率。
static uint32_t s_flush_cnt = 0;
static int64_t  s_flush_t0 = 0;
static uint32_t s_px_us = 0, s_restore_us = 0, s_push_us = 0, s_gap_us = 0, s_px_n = 0;
static int64_t  s_last_end = 0;

void CustomLcdDisplay::Lvgl_flush_cb(lv_display_t * disp, const lv_area_t * area, uint8_t * color_p)
{
    assert(disp != NULL);
    CustomLcdDisplay *Disp = (CustomLcdDisplay *)lv_display_get_user_data(disp);
    uint16_t *buffer = (uint16_t *)color_p;
    const int64_t t_begin = esp_timer_get_time();
    if (s_last_end != 0) s_gap_us += (uint32_t)(t_begin - s_last_end);
    for(int y = area->y1; y <= area->y2; y++)
    {
        for(int x = area->x1; x <= area->x2; x++)
        {
            // RLCD-FIX: 不能直接拿 RGB565 数值当亮度比。RGB565 数值的隐含权重是
            // R≈0.75 / G≈0.23 / B≈0.01，标准 luma 是 R 0.21 / G 0.72 / B 0.07，
            // 绿色被严重低估、红色被严重高估：偏绿的边缘判成黑（笔画变粗），
            // 偏红的边缘判成白（笔画变细）。按 luma 换算回 8bit 再比 128。
            // 权重 77/151/28 按 8bit 分量定，RGB565 的 5/6bit 分量要先放大，
            // 否则纯白也只算出 50，整屏都会被判成黑。
            uint16_t px = *buffer;
            uint32_t r = ((px >> 11) & 0x1F) << 3;
            uint32_t g = ((px >> 5) & 0x3F) << 2;
            uint32_t b = (px & 0x1F) << 3;
            uint8_t luma = (uint8_t)((r * 77 + g * 151 + b * 28) >> 8);
            uint8_t color = (luma < 128) ? ColorBlack : ColorWhite;
            Disp->RLCD_SetPixel(x,y,color);
            buffer++;
        }
    }
    const int64_t t_px = esp_timer_get_time();
    // RLCD-FIX: LVGL只重绘它自己管理的那部分，外挂位图必须在推屏前重贴。
    // 只重贴与本帧 area 相交的部分，避免每帧 86000 次无用 RLCD_SetPixel。
    Disp->RestoreMainBitmap(area);
    const int64_t t_restore = esp_timer_get_time();
    Disp->RLCD_Display();
    const int64_t t_push = esp_timer_get_time();
    lv_disp_flush_ready(disp);
    s_last_end = esp_timer_get_time();

    s_px_us += (uint32_t)(t_px - t_begin);
    s_restore_us += (uint32_t)(t_restore - t_px);
    s_push_us += (uint32_t)(t_push - t_restore);
    s_px_n += (uint32_t)(area->y2 - area->y1 + 1) * (uint32_t)(area->x2 - area->x1 + 1);

    if (s_flush_cnt == 0) {
        s_flush_t0 = esp_timer_get_time();
    }
    s_flush_cnt++;
    if (s_flush_cnt >= 100) {
        const int64_t span_us = esp_timer_get_time() - s_flush_t0;
        const double span_ms = span_us / 1000.0;
        ESP_LOGI("CustomDisplay", "PERF %u flush in %.0f ms => %.1f fps | px=%luus restore=%luus push=%luus gap=%luus px_n=%lu",
                 s_flush_cnt, span_ms, span_ms > 0 ? 1000.0 * s_flush_cnt / span_ms : 0.0,
                 s_px_us / s_flush_cnt, s_restore_us / s_flush_cnt, s_push_us / s_flush_cnt,
                 s_gap_us / s_flush_cnt, s_px_n / s_flush_cnt);
        s_flush_cnt = 0; s_px_us = 0; s_restore_us = 0; s_push_us = 0; s_gap_us = 0; s_px_n = 0;
    }
}

CustomLcdDisplay::CustomLcdDisplay(esp_lcd_panel_io_handle_t panel_io,
esp_lcd_panel_handle_t panel,
int width, 
int height, 
int offset_x, 
int offset_y,
bool mirror_x, 
bool mirror_y, 
bool swap_xy,
spi_display_config_t spiconfig,
spi_host_device_t spi_host) : LcdDisplay(panel_io, panel, width, height),
mosi_(spiconfig.mosi),
scl_(spiconfig.scl), 
dc_(spiconfig.dc), 
cs_(spiconfig.cs), 
rst_(spiconfig.rst), 
width_(width),
height_(height),
landscape_(width == 400)
{
	ESP_LOGI(TAG, "Initialize SPI");
	esp_err_t        ret;
    spi_bus_config_t buscfg   = {};
    int              transfer = width_ * height_;
    buscfg.miso_io_num                   = -1;
    buscfg.mosi_io_num                   = mosi_;
    buscfg.sclk_io_num                   = scl_;
    buscfg.quadwp_io_num                 = -1;
    buscfg.quadhd_io_num                 = -1;
    buscfg.max_transfer_sz               = transfer;
    ret                                  = spi_bus_initialize(spi_host, &buscfg, SPI_DMA_CH_AUTO);
    ESP_ERROR_CHECK(ret);
    esp_lcd_panel_io_spi_config_t io_config = {};
    io_config.dc_gpio_num = static_cast<gpio_num_t>(dc_);
    io_config.cs_gpio_num = static_cast<gpio_num_t>(cs_);
    io_config.pclk_hz = 40 * 1000 * 1000;
    io_config.lcd_cmd_bits = 8;
    io_config.lcd_param_bits = 8;
    io_config.spi_mode = 0;
    io_config.trans_queue_depth = 7;
    ESP_ERROR_CHECK(esp_lcd_new_panel_io_spi((esp_lcd_spi_bus_handle_t)spi_host, &io_config, &io_handle));
    gpio_config_t gpio_conf = {};
    gpio_conf.intr_type     = GPIO_INTR_DISABLE;
    gpio_conf.mode          = GPIO_MODE_OUTPUT;
    gpio_conf.pin_bit_mask  = (0x1ULL << rst_);
    gpio_conf.pull_down_en  = GPIO_PULLDOWN_DISABLE;
    gpio_conf.pull_up_en    = GPIO_PULLUP_ENABLE;
    ESP_ERROR_CHECK_WITHOUT_ABORT(gpio_config(&gpio_conf));
    Set_ResetIOLevel(1);

    DisplayLen                = transfer >> 3; //(1byte 8ipex)
    DispBuffer                = (uint8_t *) heap_caps_malloc(DisplayLen, MALLOC_CAP_SPIRAM);
    assert(DispBuffer);
    // RLCD-PERF: 原来这里建了两张 400x300 的查表(PixelIndexLUT/PixelBitLUT,
    // 合计 360KB PSRAM),布局是 [x][y]。逐像素查表时相邻 x 的地址相差 600/300
    // 字节,每次访问都是一次 PSRAM 随机访问(约 3us/像素),一帧 16000 像素要 47ms,
    // 帧率被压到 7fps —— 跑马灯看起来就是一顿一顿的。改成行内算术后
    // 既不用查表也不用占那 360KB。

    ESP_LOGI(TAG, "Initialize LVGL library");
    lv_init();
    lvgl_port_cfg_t port_cfg = ESP_LVGL_PORT_INIT_CONFIG();
    port_cfg.task_priority   = 2;
    // RLCD-SMOOTH: 原来是 50。tick 步长决定 lv_timer 的最小分辨率：
    // lv_timer_time_remaining 要求 elp >= period 才执行，tick=50 时
    // 动画 timer(period=33) 要等到 50ms 才跑，20fps 且位移步长 3px。
    // 改成 5（esp_lvgl_port 默认值），动画 timer 稳定 30~33ms 跑一次，
    // 位移步长降到 2px 以内，肉眼才连续。
    port_cfg.timer_period_ms = 5;
    lvgl_port_init(&port_cfg);
    lvgl_port_lock(0);

    display_ = lv_display_create(width, height); /* 以水平和垂直分辨率（像素）进行基本初始化 */
    lv_display_set_flush_cb(display_, Lvgl_flush_cb);
    lv_display_set_user_data(display_, this);
	size_t lvgl_buffer_size = LV_COLOR_FORMAT_GET_SIZE(LV_COLOR_FORMAT_RGB565) * transfer;
	uint8_t *lvgl_buffer1 = (uint8_t *) heap_caps_malloc(lvgl_buffer_size, MALLOC_CAP_SPIRAM);
    assert(lvgl_buffer1);
	lv_display_set_buffers(display_, lvgl_buffer1, NULL, lvgl_buffer_size, LV_DISPLAY_RENDER_MODE_PARTIAL);

    ESP_LOGI(TAG, "RLCD init");
    RLCD_Init();

    lvgl_port_unlock();
    if (display_ == nullptr) {
        ESP_LOGE(TAG, "Failed to add display");
        return;
    }

    // Note: SetupUI() should be called by Application::Initialize(), not in constructor
    // to ensure lvgl objects are created after the display is fully initialized.
}

CustomLcdDisplay::~CustomLcdDisplay() {
}

void CustomLcdDisplay::Set_ResetIOLevel(uint8_t level) {
    gpio_set_level((gpio_num_t) rst_, level ? 1 : 0);
}

void CustomLcdDisplay::RLCD_SendCommand(uint8_t Reg) {
    ESP_ERROR_CHECK(esp_lcd_panel_io_tx_param(io_handle, Reg, NULL, 0));
}

void CustomLcdDisplay::RLCD_SendData(uint8_t Data) {
    ESP_ERROR_CHECK(esp_lcd_panel_io_tx_param(io_handle, -1, &Data, 1));
}

void CustomLcdDisplay::RLCD_Sendbuffera(uint8_t *Data, int len) {
    ESP_ERROR_CHECK(esp_lcd_panel_io_tx_color(io_handle, -1, Data, len));
}

void CustomLcdDisplay::RLCD_Reset(void) {
    Set_ResetIOLevel(1);
    vTaskDelay(pdMS_TO_TICKS(50));
    Set_ResetIOLevel(0);
    vTaskDelay(pdMS_TO_TICKS(20));
    Set_ResetIOLevel(1);
    vTaskDelay(pdMS_TO_TICKS(50));
}

void CustomLcdDisplay::RLCD_ColorClear(uint8_t color) {
    memset(DispBuffer, color, DisplayLen);
}

void CustomLcdDisplay::RLCD_Init() {
    RLCD_Reset();

    RLCD_SendCommand(0xD6);  // NVM Load Control
	RLCD_SendData(0x17);
	RLCD_SendData(0x02);

	RLCD_SendCommand(0xD1); //Booster Enable
	RLCD_SendData(0x01);

	RLCD_SendCommand(0xC0); //Gate Voltage Control
	RLCD_SendData(0x11);   
	RLCD_SendData(0x04);   

	RLCD_SendCommand(0xC1); //VSHP Setting
	RLCD_SendData(0x69);
	RLCD_SendData(0x69);
	RLCD_SendData(0x69);
	RLCD_SendData(0x69);

	RLCD_SendCommand(0xC2);
	RLCD_SendData(0x19);
	RLCD_SendData(0x19);
	RLCD_SendData(0x19);
	RLCD_SendData(0x19);

	RLCD_SendCommand(0xC4);
	RLCD_SendData(0x4B);
	RLCD_SendData(0x4B);
	RLCD_SendData(0x4B);
	RLCD_SendData(0x4B);

	RLCD_SendCommand(0xC5);
	RLCD_SendData(0x19);
	RLCD_SendData(0x19);
	RLCD_SendData(0x19);
	RLCD_SendData(0x19);

	RLCD_SendCommand(0xD8);
	RLCD_SendData(0x80);
	RLCD_SendData(0xE9);

	RLCD_SendCommand(0xB2);
	RLCD_SendData(0x02);

	RLCD_SendCommand(0xB3);
	RLCD_SendData(0xE5);
	RLCD_SendData(0xF6);
	RLCD_SendData(0x05);
	RLCD_SendData(0x46);
	RLCD_SendData(0x77);
	RLCD_SendData(0x77);
	RLCD_SendData(0x77);
	RLCD_SendData(0x77);
	RLCD_SendData(0x76);
	RLCD_SendData(0x45);

	RLCD_SendCommand(0xB4);
	RLCD_SendData(0x05);
	RLCD_SendData(0x46);
	RLCD_SendData(0x77);
	RLCD_SendData(0x77);
	RLCD_SendData(0x77);
	RLCD_SendData(0x77);
	RLCD_SendData(0x76);
	RLCD_SendData(0x45);

	RLCD_SendCommand(0x62);
	RLCD_SendData(0x32);
	RLCD_SendData(0x03);
	RLCD_SendData(0x1F);

	RLCD_SendCommand(0xB7);
	RLCD_SendData(0x13);

	RLCD_SendCommand(0xB0);
	RLCD_SendData(0x64);

	RLCD_SendCommand(0x11); 
	vTaskDelay(pdMS_TO_TICKS(200));     
	RLCD_SendCommand(0xC9);
	RLCD_SendData(0x00);

	RLCD_SendCommand(0x36);
	RLCD_SendData(0x48); 

	RLCD_SendCommand(0x3A);
	RLCD_SendData(0x11); 

	RLCD_SendCommand(0xB9);
	RLCD_SendData(0x20);

	RLCD_SendCommand(0xB8);
	RLCD_SendData(0x29);

	RLCD_SendCommand(0x21);

	RLCD_SendCommand(0x2A); 
	RLCD_SendData(0x12);
	RLCD_SendData(0x2A);

	RLCD_SendCommand(0x2B); 
	RLCD_SendData(0x00);
	RLCD_SendData(0xC7);

	RLCD_SendCommand(0x35);
	RLCD_SendData(0x00);

	RLCD_SendCommand(0xD0);
	RLCD_SendData(0xFF);

	RLCD_SendCommand(0x38);
	RLCD_SendCommand(0x29);

    RLCD_ColorClear(ColorWhite);
}

// RLCD-PERF: 位寻址的布局是 2列x4行为一个字节(横屏):
//   字节序号 = (x>>1)*(height/4) + ((height-1-y)>>2)
//   位序号   = 7 - ((((height-1-y)&3)<<1) | (x&1))
// 竖屏是 4列x2行:
//   字节序号 = (y>>1)*(width/4) + (x>>2)
//   位序号   = 7 - (((x&3)<<1) | (y&1))
// 两条公式与原来的查表逐位等价(0/120000 不一致),但纯 ALU,不再碰 PSRAM。
void CustomLcdDisplay::RLCD_SetPixel(uint16_t x, uint16_t y, uint8_t color) {
    uint32_t idx;
    uint8_t  mask;
    if (landscape_) {
        const uint16_t inv_y = (uint16_t)(height_ - 1 - y);
        idx  = (uint32_t)(x >> 1) * (uint32_t)(height_ >> 2) + (uint32_t)(inv_y >> 2);
        mask = (uint8_t)(1u << (7 - (int)(((inv_y & 3) << 1) | (x & 1))));
    } else {
        idx  = (uint32_t)(y >> 1) * (uint32_t)(width_ >> 2) + (uint32_t)(x >> 2);
        mask = (uint8_t)(1u << (7 - (int)(((x & 3) << 1) | (y & 1))));
    }

    uint8_t *p = &DispBuffer[idx];

    if (color)
        *p |= mask;
    else
        *p &= ~mask;
}

// RLCD-SNAPSHOT: 反解 RLCD_SetPixel 写进去的打包位。
// 打包公式必须与 SetPixel 完全一致（含 landscape 的 inv_y 翻转），
// 否则读出来的图会整体上下颠倒或左右镜像。
uint8_t CustomLcdDisplay::RLCD_GetPixel(uint16_t x, uint16_t y) {
    if (DispBuffer == nullptr || x >= (uint16_t)width_ || y >= (uint16_t)height_) {
        return ColorWhite;
    }
    uint32_t idx;
    uint8_t  mask;
    if (landscape_) {
        const uint16_t inv_y = (uint16_t)(height_ - 1 - y);
        idx  = (uint32_t)(x >> 1) * (uint32_t)(height_ >> 2) + (uint32_t)(inv_y >> 2);
        mask = (uint8_t)(1u << (7 - (int)(((inv_y & 3) << 1) | (x & 1))));
    } else {
        idx  = (uint32_t)(y >> 1) * (uint32_t)(width_ >> 2) + (uint32_t)(x >> 2);
        mask = (uint8_t)(1u << (7 - (int)(((x & 3) << 1) | (y & 1))));
    }
    // 语义必须与 RLCD_SetPixel 严格对应：SetPixel 里 `if (color) *p |= mask`，
    // 而 ColorWhite = 0xff（真）、ColorBlack = 0（假），所以位=1 表示白色，
    // 位=0 表示黑色。反过来就会截出黑白颠倒的图。
    return (DispBuffer[idx] & mask) ? ColorWhite : ColorBlack;
}

// RLCD-SNAPSHOT: 直接从帧缓冲生成 JPEG。
// 1) 拿显示锁，保证 flush 回调不会同时改 DispBuffer
// 2) 逐像素反解成 RGB565（这块屏是 1bpp，黑白二色）
// 3) 交给 image_to_jpeg_cb 编码
bool CustomLcdDisplay::SnapshotToJpeg(std::string& jpeg_data, int quality) {
    DisplayLockGuard lock(this);
    if (!lock) {
        ESP_LOGE(TAG, "display lock timeout, skip snapshot");
        return false;
    }
    if (DispBuffer == nullptr) {
        ESP_LOGE(TAG, "DispBuffer is null, cannot snapshot");
        return false;
    }

    const int w = width_;
    const int h = height_;
    const size_t px_count = (size_t)w * (size_t)h;
    uint16_t* rgb565 = (uint16_t*)heap_caps_malloc(px_count * sizeof(uint16_t), MALLOC_CAP_SPIRAM);
    if (rgb565 == nullptr) {
        ESP_LOGE(TAG, "snapshot rgb565 alloc %u bytes failed", (unsigned)(px_count * 2));
        return false;
    }

    for (int y = 0; y < h; y++) {
        uint16_t* row = rgb565 + (size_t)y * w;
        for (int x = 0; x < w; x++) {
            row[x] = (RLCD_GetPixel((uint16_t)x, (uint16_t)y) == ColorBlack) ? 0x0000 : 0xFFFF;
        }
    }

    jpeg_data.clear();
    bool ret = image_to_jpeg_cb(
        (uint8_t*)rgb565, px_count * sizeof(uint16_t), (uint16_t)w, (uint16_t)h,
        V4L2_PIX_FMT_RGB565, (uint8_t)quality,
        [](void* arg, size_t index, const void* data, size_t len) -> size_t {
            std::string* output = static_cast<std::string*>(arg);
            if (data && len > 0) {
                output->append(static_cast<const char*>(data), len);
            }
            return len;
        },
        &jpeg_data);
    heap_caps_free(rgb565);
    if (!ret) {
        ESP_LOGE(TAG, "Failed to convert framebuffer to JPEG");
    }
    return ret;
}

// 只重贴与 clip 相交的主区像素。clip 为 nullptr 时重贴整块主区。
// LVGL 每帧只 invalidate 一小块（滚新闻时就是底栏 400x28），把整块
// 400x215 = 86000 像素全重贴一遍纯属白烧 CPU：求交后不相交直接
// return，一帧省掉全部 RLCD_SetPixel 调用。
void CustomLcdDisplay::RestoreMainBitmap(const lv_area_t* clip) {
    if (meeting_on_) {
        return;   // 会议模式：全屏字幕期间不还原主区位图
    }
    if (MainBitmap == nullptr || DispBuffer == nullptr) {
        return;
    }

    int y0 = MainBmpY;
    int y1 = MainBmpY + MainBmpH - 1;
    int x0 = 0;
    int x1 = MainBmpW - 1;
    if (clip != nullptr) {
        if (clip->y2 < y0 || clip->y1 > y1 || clip->x2 < x0 || clip->x1 > x1) {
            return;   // 与主区不相交
        }
        if (clip->y1 > y0) y0 = clip->y1;
        if (clip->y2 < y1) y1 = clip->y2;
        if (clip->x1 > x0) x0 = clip->x1;
        if (clip->x2 < x1) x1 = clip->x2;
    }
    if (y1 >= height_) y1 = height_ - 1;
    if (x1 >= width_) x1 = width_ - 1;
    if (y0 > y1 || x0 > x1) {
        return;
    }

    const int stride = (MainBmpW + 7) >> 3;
    for (int y = y0; y <= y1; y++) {
        const uint8_t* line = MainBitmap + (y - MainBmpY) * stride;
        for (int x = x0; x <= x1; x++) {
            const bool on = (line[x >> 3] >> (7 - (x & 7))) & 0x01;
            RLCD_SetPixel(static_cast<uint16_t>(x), static_cast<uint16_t>(y),
                          on ? ColorBlack : ColorWhite);
        }
    }
}

bool CustomLcdDisplay::RLCD_SetMainBitmap(int y_start, int h, int w, const uint8_t* bmp) {
    if (bmp == nullptr) {
        if (MainBitmap != nullptr) {
            free(MainBitmap);
            MainBitmap = nullptr;
        }
        MainBmpY = MainBmpW = MainBmpH = 0;
        return true;
    }
    if (y_start < 0 || h <= 0 || w <= 0 || (y_start + h) > height_ || w > width_) {
        ESP_LOGE(TAG, "RLCD_SetMainBitmap bad args: y=%d h=%d w=%d (screen %dx%d)",
                 y_start, h, w, width_, height_);
        return false;
    }
    const size_t stride = (w + 7) >> 3;
    const size_t bytes = stride * h;
    if (MainBitmap == nullptr || MainBmpY != y_start || MainBmpW != w || MainBmpH != h) {
        uint8_t* p = (uint8_t*)heap_caps_malloc(bytes, MALLOC_CAP_SPIRAM);
        if (p == nullptr) {
            ESP_LOGE(TAG, "RLCD_SetMainBitmap: malloc %u failed", (unsigned)bytes);
            return false;
        }
        if (MainBitmap != nullptr) {
            free(MainBitmap);
        }
        MainBitmap = p;
    }
    memcpy(MainBitmap, bmp, bytes);
    MainBmpY = y_start;
    MainBmpW = w;
    MainBmpH = h;
    ESP_LOGI(TAG, "main bitmap cached %dx%d@y%d (%u bytes)", w, h, y_start, (unsigned)bytes);
    return true;
}

bool CustomLcdDisplay::RLCD_DrawBitmap(int y_start, int h, int w, const uint8_t* bmp) {
    if (meeting_on_) {
        // 会议模式：不再直接把位图写进帧缓冲，否则会盖住全屏字幕
        return true;
    }
    if (bmp == nullptr || DispBuffer == nullptr) {
        ESP_LOGE(TAG, "RLCD_DrawBitmap null: bmp=%p buf=%p", (const void*)bmp, (void*)DispBuffer);
        return false;
    }
    if (y_start < 0 || h <= 0 || w <= 0) {
        ESP_LOGE(TAG, "RLCD_DrawBitmap bad args: y=%d h=%d w=%d", y_start, h, w);
        return false;
    }
    if ((y_start + h) > height_ || w > width_) {
        ESP_LOGE(TAG, "RLCD_DrawBitmap out of range: y=%d h=%d w=%d (screen %dx%d)",
                 y_start, h, w, width_, height_);
        return false;
    }

    const int stride = (w + 7) >> 3;
    for (int row = 0; row < h; row++) {
        const uint8_t* line = bmp + row * stride;
        const int y = y_start + row;
        for (int x = 0; x < w; x++) {
            const bool on = (line[x >> 3] >> (7 - (x & 7))) & 0x01;
            RLCD_SetPixel(static_cast<uint16_t>(x), static_cast<uint16_t>(y),
                          on ? ColorBlack : ColorWhite);
        }
    }
    return true;
}

void CustomLcdDisplay::RLCD_Display() {
    RLCD_SendCommand(0x2A);     // Column Address Set
  	RLCD_SendData(0x12);
  	RLCD_SendData(0x2A);

  	RLCD_SendCommand(0x2B);     // Page Address Set
  	RLCD_SendData(0x00);
  	RLCD_SendData(0xC7);

  	RLCD_SendCommand(0x2c);     // Page Address Set

	RLCD_Sendbuffera(DispBuffer,DisplayLen);

    // RLCD-DRAIN: esp_lcd_panel_io_tx_color 只是把事务塞进 DMA 队列就返回
    // (trans_queue_depth = 7)，函数返回时那 15000 字节还在 SPI 上跑
    // （40MHz 约 3ms）。这段窗口里 LVGL flush 或者 FetchScreen 改
    // DispBuffer，推出去的就是撕裂帧。再发一个空参数事务：它会
    // acquire bus 并等前序在途事务收干净，保证返回后缓冲区可安全改写。
    if (io_handle != nullptr) {
        esp_lcd_panel_io_tx_param(io_handle, -1, NULL, 0);
    }
}

// RLCD-NEWS2: 新闻条改由基类 LVGL 文字渲染（news_label_），
// 副区位图通道保留但不再使用；这里只做转发，语义清晰。
void CustomLcdDisplay::SetNewsText(const char* text) {
    if (meeting_on_) {
        return;   // 会议模式：不接受新闻更新，否则底栏会被重新显形
    }
    LcdDisplay::SetNewsText(text);
}

void CustomLcdDisplay::SetChatMessage(const char* role, const char* content) {
    if (meeting_on_) {
        return;   // 会议模式：底栏字幕通道关闭
    }
    LcdDisplay::SetChatMessage(role, content);
}

// ---------------- 会议模式：全屏字幕 ----------------
void CustomLcdDisplay::MeetingShow(bool on) {
    if (on) {
        // 新会议开始：清掉上一场残留的「生成纪要中」转圈动画，
        // 否则它会盖在这一场正在转写的正文上（上一场会议的收尾消息
        // 在设备强关机后仍会由服务端推过来）。
        MeetingBusy(false);
        // 上一场如果停在「生成纪要」状态，正文区是被隐藏的，这里恢复
        MeetingSetBodyVisible(true);
        // 也停掉可能还在跑的上滚动画
        MeetingScrollStop();
    }
    if (!on) {
        MeetingQrClear();
        MeetingBusy(false);
        MeetingFooterVisible(false);
        if (meeting_summary_ != nullptr) {
            lv_obj_add_flag(meeting_summary_, LV_OBJ_FLAG_HIDDEN);
        }
        if (meeting_hint_ != nullptr) {
            lv_obj_add_flag(meeting_hint_, LV_OBJ_FLAG_HIDDEN);
        }
        MeetingSetBodyVisible(true);
    }
    if (on && meeting_root_ == nullptr) {
        lv_obj_t* screen = lv_screen_active();
        auto* theme = static_cast<LvglTheme*>(current_theme_);
        const lv_font_t* font = theme->text_font()->font();

        meeting_root_ = lv_obj_create(screen);
        lv_obj_set_size(meeting_root_, 400, 300);
        lv_obj_set_pos(meeting_root_, 0, 0);
        lv_obj_set_style_radius(meeting_root_, 0, 0);
        lv_obj_set_style_border_width(meeting_root_, 0, 0);
        lv_obj_set_style_pad_all(meeting_root_, 0, 0);
        lv_obj_set_style_bg_color(meeting_root_, lv_color_white(), 0);
        lv_obj_set_style_bg_opa(meeting_root_, LV_OPA_COVER, 0);
        lv_obj_clear_flag(meeting_root_, LV_OBJ_FLAG_SCROLLABLE);

        // 版面（400x300）：
        //   y=2    状态行（左：记录状态，右：第N页）
        //   y=32   正文区（高度固定；放不下就丢最老的行；满屏自动翻页）
        //   底部   分隔线 + 「当前行」（流式中间结果，永远完整可见）
        const int lh = font->line_height > 0 ? font->line_height : 20;
        const int line_h = lh + 2;               // 行高 + 行距
        int live_h = 2 * line_h;                 // 当前行区：两行
        int body_h = 300 - 32 - live_h - 10;     // 正文区剩下的高度
        if (body_h < 3 * line_h) {
            live_h = line_h;
            body_h = 300 - 32 - live_h - 10;
        }
        meeting_body_h_ = body_h;
        meeting_live_h_ = live_h;

        meeting_status_ = lv_label_create(meeting_root_);
        lv_obj_set_pos(meeting_status_, 6, 2);
        lv_obj_set_width(meeting_status_, 388);
        lv_label_set_long_mode(meeting_status_, LV_LABEL_LONG_CLIP);
        lv_obj_set_style_text_font(meeting_status_, font, 0);
        lv_obj_set_style_text_color(meeting_status_, lv_color_black(), 0);
        lv_label_set_text(meeting_status_, "● 00:00:00  0句");

        // 正文区 = 固定高度的「视口」+ 视口里的正文 label。
        // 视口负责把超出的部分裁掉（文字再多也不会顶出屏幕）；
        // 一屏满了就把整个 label 往上移（向上滚动），最新的一行落到第一行。
        meeting_body_ = lv_obj_create(meeting_root_);
        lv_obj_set_pos(meeting_body_, 6, 32);
        lv_obj_set_size(meeting_body_, 388, body_h);
        lv_obj_set_style_radius(meeting_body_, 0, 0);
        lv_obj_set_style_border_width(meeting_body_, 0, 0);
        lv_obj_set_style_pad_all(meeting_body_, 0, 0);
        lv_obj_set_style_bg_opa(meeting_body_, LV_OPA_TRANSP, 0);
        lv_obj_clear_flag(meeting_body_, LV_OBJ_FLAG_SCROLLABLE);
        lv_obj_clear_flag(meeting_body_, LV_OBJ_FLAG_CLICKABLE);

        // 正文文字：宽度固定（横向自动折行），高度随内容增长，超出视口的部分被裁掉
        meeting_text_ = lv_label_create(meeting_body_);
        lv_obj_set_pos(meeting_text_, 0, 0);
        lv_obj_set_width(meeting_text_, 388);
        lv_obj_set_height(meeting_text_, LV_SIZE_CONTENT);
        lv_obj_set_style_pad_all(meeting_text_, 0, 0);
        lv_label_set_long_mode(meeting_text_, LV_LABEL_LONG_WRAP);
        lv_obj_clear_flag(meeting_text_, LV_OBJ_FLAG_SCROLLABLE);
        lv_obj_set_style_text_font(meeting_text_, font, 0);
        lv_obj_set_style_text_color(meeting_text_, lv_color_black(), 0);
        lv_obj_set_style_text_line_space(meeting_text_, 2, 0);
        lv_label_set_text(meeting_text_, "");

        // 正文与当前行之间的分隔线
        meeting_divider_ = lv_obj_create(meeting_root_);
        lv_obj_remove_style_all(meeting_divider_);
        lv_obj_set_size(meeting_divider_, 388, 1);
        lv_obj_set_pos(meeting_divider_, 6, 32 + body_h + 2);
        lv_obj_set_style_bg_color(meeting_divider_, lv_color_hex(0xCCCCCC), 0);
        lv_obj_set_style_bg_opa(meeting_divider_, LV_OPA_COVER, 0);
        lv_obj_clear_flag(meeting_divider_, LV_OBJ_FLAG_SCROLLABLE);

        // 「当前行」：流式识别的中间结果单独放底部，永远完整可见
        meeting_live_ = lv_label_create(meeting_root_);
        lv_obj_set_pos(meeting_live_, 6, 32 + body_h + 8);
        lv_obj_set_size(meeting_live_, 388, live_h);
        lv_obj_set_style_pad_all(meeting_live_, 0, 0);
        lv_label_set_long_mode(meeting_live_, LV_LABEL_LONG_WRAP);   // 要换行，不要 CLIP
        lv_obj_clear_flag(meeting_live_, LV_OBJ_FLAG_SCROLLABLE);
        lv_obj_set_style_text_font(meeting_live_, font, 0);
        lv_obj_set_style_text_color(meeting_live_, lv_color_hex(0x555555), 0);
        lv_obj_set_style_text_line_space(meeting_live_, 2, 0);
        lv_label_set_text(meeting_live_, "");
        lv_obj_add_flag(meeting_live_, LV_OBJ_FLAG_HIDDEN);

        // 右上角页码：翻页后告诉用户「这是第几页」，免得以为字幕被清没了
        meeting_page_ = lv_label_create(meeting_root_);
        lv_obj_set_pos(meeting_page_, 306, 2);
        lv_obj_set_size(meeting_page_, 88, lh + 4);
        lv_obj_set_style_pad_all(meeting_page_, 0, 0);
        lv_label_set_long_mode(meeting_page_, LV_LABEL_LONG_CLIP);
        lv_obj_set_style_text_align(meeting_page_, LV_TEXT_ALIGN_RIGHT, 0);
        lv_obj_set_style_text_font(meeting_page_, font, 0);
        lv_obj_set_style_text_color(meeting_page_, lv_color_hex(0x666666), 0);
        lv_label_set_text(meeting_page_, "");
        lv_obj_add_flag(meeting_page_, LV_OBJ_FLAG_HIDDEN);

        // 纪要生成中的等待动画（转圈 + 提示），平时隐藏
        meeting_spinner_ = lv_arc_create(meeting_root_);
        lv_obj_set_size(meeting_spinner_, 64, 64);
        lv_obj_set_pos(meeting_spinner_, 168, 104);
        lv_obj_set_style_bg_opa(meeting_spinner_, LV_OPA_TRANSP, 0);
        lv_obj_set_style_arc_width(meeting_spinner_, 8, LV_PART_MAIN);
        lv_obj_set_style_arc_width(meeting_spinner_, 8, LV_PART_INDICATOR);
        lv_obj_set_style_arc_color(meeting_spinner_, lv_color_white(), LV_PART_MAIN);
        lv_obj_set_style_arc_color(meeting_spinner_, lv_color_black(), LV_PART_INDICATOR);
        lv_obj_set_style_arc_opa(meeting_spinner_, LV_OPA_COVER, LV_PART_MAIN);
        lv_obj_set_style_opa(meeting_spinner_, LV_OPA_TRANSP, LV_PART_KNOB);
        lv_obj_clear_flag(meeting_spinner_, LV_OBJ_FLAG_CLICKABLE);
        lv_arc_set_bg_angles(meeting_spinner_, 0, 360);
        lv_arc_set_angles(meeting_spinner_, 0, 100);
        lv_obj_add_flag(meeting_spinner_, LV_OBJ_FLAG_HIDDEN);

        meeting_spin_label_ = lv_label_create(meeting_root_);
        lv_obj_set_pos(meeting_spin_label_, 6, 186);
        lv_obj_set_width(meeting_spin_label_, 388);
        lv_obj_set_style_text_align(meeting_spin_label_, LV_TEXT_ALIGN_CENTER, 0);
        lv_obj_set_style_text_font(meeting_spin_label_, font, 0);
        lv_obj_set_style_text_color(meeting_spin_label_, lv_color_black(), 0);
        lv_label_set_text(meeting_spin_label_, "正在生成会议纪要…");
        lv_obj_add_flag(meeting_spin_label_, LV_OBJ_FLAG_HIDDEN);

        // 纪要二维码下方的摘要与扫码提示
        meeting_summary_ = lv_label_create(meeting_root_);
        lv_obj_set_pos(meeting_summary_, 6, 236);
        lv_obj_set_width(meeting_summary_, 388);
        lv_label_set_long_mode(meeting_summary_, LV_LABEL_LONG_WRAP);
        lv_obj_set_style_text_font(meeting_summary_, font, 0);
        lv_obj_set_style_text_color(meeting_summary_, lv_color_black(), 0);
        lv_label_set_text(meeting_summary_, "");
        lv_obj_add_flag(meeting_summary_, LV_OBJ_FLAG_HIDDEN);

        meeting_hint_ = lv_label_create(meeting_root_);
        lv_obj_set_pos(meeting_hint_, 6, 282);
        lv_obj_set_width(meeting_hint_, 388);
        lv_label_set_long_mode(meeting_hint_, LV_LABEL_LONG_CLIP);
        lv_obj_set_style_text_font(meeting_hint_, font, 0);
        lv_obj_set_style_text_color(meeting_hint_, lv_color_black(), 0);
        lv_label_set_text(meeting_hint_, "扫码查看完整会议纪要");
        lv_obj_add_flag(meeting_hint_, LV_OBJ_FLAG_HIDDEN);

        ESP_LOGI(TAG, "meeting screen created");
    }

    meeting_on_ = on;

    // 顶栏/底栏（含新闻跑马灯）在会议模式下直接隐藏：
    // 它们在 SetupUI 里被 move_foreground，绘制顺序可能压过覆盖层。
    if (top_bar_ != nullptr) {
        if (on) {
            lv_obj_add_flag(top_bar_, LV_OBJ_FLAG_HIDDEN);
        } else {
            lv_obj_clear_flag(top_bar_, LV_OBJ_FLAG_HIDDEN);
        }
    }
    if (bottom_bar_ != nullptr) {
        if (on) {
            lv_obj_add_flag(bottom_bar_, LV_OBJ_FLAG_HIDDEN);
        } else {
            lv_obj_clear_flag(bottom_bar_, LV_OBJ_FLAG_HIDDEN);
        }
    }

    if (meeting_root_ == nullptr) {
        return;
    }
    if (on) {
        lv_obj_clear_flag(meeting_root_, LV_OBJ_FLAG_HIDDEN);
        lv_obj_move_foreground(meeting_root_);
    } else {
        lv_obj_add_flag(meeting_root_, LV_OBJ_FLAG_HIDDEN);
    }
    ESP_LOGI(TAG, "meeting mode %s", on ? "on" : "off");
}

// 把多行拼成一段文本（行之间用换行）
static std::string MeetingJoinLines(const std::deque<std::string>& lines) {
    std::string all;
    for (const auto& l : lines) {
        if (!all.empty()) {
            all += "\n";
        }
        all += l;
    }
    return all;
}

// 丢掉第一个字符（UTF-8 安全，不把一个汉字劈成两半）
static std::string MeetingDropFirst(const std::string& s) {
    if (s.empty()) {
        return s;
    }
    size_t i = 1;
    while (i < s.size() && ((unsigned char)s[i] & 0xC0) == 0x80) {
        i++;
    }
    return s.substr(i);
}


void CustomLcdDisplay::MeetingClear() {
    MeetingBusy(false);
    // 先停掉可能还在跑的上滚动画：它每帧都在把正文往上推，
    // 不停掉的话新正文一显示就会被推出视口（正文区是空的）。
    MeetingScrollStop();
    meeting_lines_.clear();
    meeting_partial_.clear();
    meeting_page_no_ = 1;
    meeting_page_h_ = 0;
    meeting_scroll_old_ = 0;
    MeetingFooterVisible(true);
    if (meeting_text_ != nullptr) {
        lv_obj_set_y(meeting_text_, 0);
        // 空状态给提示，避免看起来像死机
        lv_label_set_text(meeting_text_,
                          "\n  会议模式\n\n  等待语音输入…\n"
                          "  短按 KEY 退出\n  双击 KEY 插入测试行");
    }
}

void CustomLcdDisplay::MeetingAppend(const char* text) {
    if (text == nullptr || text[0] == '\0') {
        return;
    }
    if (meeting_text_ == nullptr) {
        return;
    }
    // 上一次的上滚动画还没收尾：先停掉动画、再落地，保证状态干净。
    // 动画每帧都在把正文往上推，正文内容一变它就会把正文推出视口上界，
    // 正文区就变成空白，所以必须先停。
    if (meeting_scroll_busy_) {
        MeetingScrollStop();
        MeetingScrollSettle();
    }
    meeting_lines_.push_back(text);
    while (meeting_lines_.size() > 64) {
        meeting_lines_.pop_front();
    }
    // 定稿上屏：当前行被这一行取代
    meeting_partial_.clear();
    MeetingRenderBody();
    MeetingRenderLive();
    if (meeting_on_) {
        if (top_bar_ != nullptr) {
            lv_obj_add_flag(top_bar_, LV_OBJ_FLAG_HIDDEN);
        }
        if (bottom_bar_ != nullptr) {
            lv_obj_add_flag(bottom_bar_, LV_OBJ_FLAG_HIDDEN);
        }
    }
    ESP_LOGI(TAG, "meeting append: %s", text);
}

void CustomLcdDisplay::MeetingPartial(const char* text) {
    meeting_partial_ = (text != nullptr) ? text : "";
    MeetingRenderLive();
    if (meeting_on_) {
        if (top_bar_ != nullptr) {
            lv_obj_add_flag(top_bar_, LV_OBJ_FLAG_HIDDEN);
        }
        if (bottom_bar_ != nullptr) {
            lv_obj_add_flag(bottom_bar_, LV_OBJ_FLAG_HIDDEN);
        }
    }
    ESP_LOGI(TAG, "meeting partial: %s", text ? text : "");
}

// 正文渲染：正文区（视口）高度固定。
// 放得下就继续往下长；一屏满了就把整页往上滚，让最新的一行落到正文区第一行。
void CustomLcdDisplay::MeetingRenderBody() {
    if (meeting_text_ == nullptr) {
        return;
    }
    if (meeting_scroll_busy_) {
        return;   // 正在上滚，等动画收尾
    }

    int32_t old_page_h = meeting_page_h_;      // 上一屏正文的高度（上滚基准）
    std::string body = MeetingJoinLines(meeting_lines_);
    lv_label_set_text(meeting_text_, body.c_str());
    int32_t h = lv_obj_get_self_height(meeting_text_);
    if (h <= meeting_body_h_) {
        meeting_page_h_ = h;
        // 放得下就贴顶显示：位置归零，避免残留的上滚偏移把正文顶出视口
        lv_obj_set_y(meeting_text_, 0);
        return;
    }

    // 放不下了 → 整页上滚：旧的一屏滚出屏幕，最新的一行落在第一行
    int32_t new_line_h = h - old_page_h;                              // 最新一行折行后的高度
    int32_t dist = (new_line_h <= meeting_body_h_) ? old_page_h       // 新行接在旧屏后面：滚掉旧屏的高度
                                                    : (h - meeting_body_h_);  // 单行就超一屏：露出它的结尾
    if (dist <= 0) {
        meeting_page_h_ = meeting_body_h_;
        // 极端情况：正文比一屏还高，但算不出滚动距离。
        // 也要把结尾露出来 —— 最新内容必须看得见，不能停在视口上界之外。
        lv_obj_set_y(meeting_text_, -(h - meeting_body_h_));
        return;
    }
    meeting_scroll_old_ = meeting_lines_.size() > 0 ? meeting_lines_.size() - 1 : 0;  // 旧屏行数
    MeetingScrollUp(dist);
}

// 「当前行」渲染：流式中间结果太长时只留最新的部分（从头上砍）。
void CustomLcdDisplay::MeetingRenderLive() {
    if (meeting_live_ == nullptr) {
        return;
    }
    if (meeting_partial_.empty()) {
        lv_label_set_text(meeting_live_, "");
        lv_obj_add_flag(meeting_live_, LV_OBJ_FLAG_HIDDEN);
        return;
    }
    std::string p = meeting_partial_;
    for (int guard = 0; guard < 256 && !p.empty(); guard++) {
        lv_label_set_text(meeting_live_, p.c_str());
        if (lv_obj_get_self_height(meeting_live_) <= meeting_live_h_) {
            break;
        }
        p = MeetingDropFirst(p);
    }
    lv_label_set_text(meeting_live_, p.c_str());
    lv_obj_clear_flag(meeting_live_, LV_OBJ_FLAG_HIDDEN);
}

// 右上角页码：只有翻过页才显示，免得用户以为字幕被清没了
void CustomLcdDisplay::MeetingRenderPage() {
    if (meeting_page_ == nullptr) {
        return;
    }
    if (meeting_page_no_ > 1 && meeting_on_ && !meeting_busy_) {
        char buf[32];   // 「第N页」是 UTF-8，留够字节
        snprintf(buf, sizeof(buf), "第%d页", meeting_page_no_);
        lv_label_set_text(meeting_page_, buf);
        lv_obj_clear_flag(meeting_page_, LV_OBJ_FLAG_HIDDEN);
    } else {
        lv_label_set_text(meeting_page_, "");
        lv_obj_add_flag(meeting_page_, LV_OBJ_FLAG_HIDDEN);
    }
}

// 一屏满了：页码 +1（旧屏已经滚出去了）
void CustomLcdDisplay::MeetingTurnPage() {
    meeting_page_no_++;
    MeetingRenderPage();
    ESP_LOGI(TAG, "meeting turn page -> %d", meeting_page_no_);
}

// 正文整体上滚：旧的一屏滚出屏幕，最新的一行落到正文区第一行。
void CustomLcdDisplay::MeetingScrollUp(int32_t dist) {
    if (meeting_text_ == nullptr || dist <= 0) {
        return;
    }
    meeting_scroll_busy_ = true;

    lv_anim_t a;
    lv_anim_init(&a);
    lv_anim_set_var(&a, meeting_text_);
    lv_anim_set_exec_cb(&a, (lv_anim_exec_xcb_t)lv_obj_set_y);
    lv_anim_set_values(&a, 0, -dist);
    lv_anim_set_duration(&a, 260);
    lv_anim_set_path_cb(&a, lv_anim_path_ease_out);
    lv_anim_set_user_data(&a, this);
    lv_anim_set_ready_cb(&a, MeetingScrollReady);
    lv_anim_start(&a);

    MeetingTurnPage();   // 页码 +1
}

// 停掉正在跑的上滚动画。
// 动画每帧都会把正文往上推；正文内容一变（追加新行、清屏、出纪要），
// 旧动画还会继续把正文推出视口上界，正文区就变成空白。
void CustomLcdDisplay::MeetingScrollStop() {
    if (meeting_text_ != nullptr) {
        lv_anim_delete(meeting_text_, nullptr);
    }
    meeting_scroll_busy_ = false;
}

// 上滚收尾：旧屏已经在视口外滚掉了，正文数据同步成「只剩滚上来的新行」
void CustomLcdDisplay::MeetingScrollFinish() {
    if (!meeting_scroll_busy_) {
        return;
    }
    meeting_scroll_busy_ = false;
    MeetingScrollSettle();
}

// 收尾的实际动作：裁掉旧屏的行、重画正文、把位置钳制在合法范围内
void CustomLcdDisplay::MeetingScrollSettle() {
    if (meeting_text_ == nullptr) {
        return;
    }
    // 丢掉旧屏的行，只留下滚上来的新行
    for (size_t i = 0; i < meeting_scroll_old_ && meeting_lines_.size() > 1; i++) {
        meeting_lines_.pop_front();
    }
    meeting_scroll_old_ = 0;
    std::string body = MeetingJoinLines(meeting_lines_);
    lv_label_set_text(meeting_text_, body.c_str());
    int32_t h = lv_obj_get_self_height(meeting_text_);
    meeting_page_h_ = h;
    // 位置钳制：正文比一屏高时露出结尾（最新内容可见），否则贴顶。
    // 超出这个范围正文会被推出视口，正文区看起来就是空的。
    lv_obj_set_y(meeting_text_, (h > meeting_body_h_) ? -(h - meeting_body_h_) : 0);
}

// 上滚动画结束回调
void CustomLcdDisplay::MeetingScrollReady(lv_anim_t* a) {
    auto* self = (CustomLcdDisplay*)lv_anim_get_user_data(a);
    if (self != nullptr) {
        self->MeetingScrollFinish();
    }
}

// 正文区（视口 + 文字）显隐
void CustomLcdDisplay::MeetingSetBodyVisible(bool on) {
    if (meeting_body_ != nullptr) {
        if (on) {
            lv_obj_clear_flag(meeting_body_, LV_OBJ_FLAG_HIDDEN);
        } else {
            lv_obj_add_flag(meeting_body_, LV_OBJ_FLAG_HIDDEN);
        }
    }
    if (meeting_text_ != nullptr) {
        if (on) {
            lv_obj_clear_flag(meeting_text_, LV_OBJ_FLAG_HIDDEN);
        } else {
            lv_obj_add_flag(meeting_text_, LV_OBJ_FLAG_HIDDEN);
        }
    }
}

// 分隔线 / 当前行 / 页码 的显隐（生成纪要、显示二维码时收起来）
void CustomLcdDisplay::MeetingFooterVisible(bool on) {
    if (meeting_divider_ != nullptr) {
        if (on) {
            lv_obj_clear_flag(meeting_divider_, LV_OBJ_FLAG_HIDDEN);
        } else {
            lv_obj_add_flag(meeting_divider_, LV_OBJ_FLAG_HIDDEN);
        }
    }
    if (meeting_live_ != nullptr && !on) {
        lv_label_set_text(meeting_live_, "");
        lv_obj_add_flag(meeting_live_, LV_OBJ_FLAG_HIDDEN);
    }
    if (meeting_page_ != nullptr && !on) {
        lv_label_set_text(meeting_page_, "");
        lv_obj_add_flag(meeting_page_, LV_OBJ_FLAG_HIDDEN);
    }
}

static void MeetingSpinExec(void* obj, int32_t v) {
    lv_arc_set_rotation((lv_obj_t*)obj, v);
}

// 纪要生成中：清掉屏幕上的字幕正文，改成转圈等待；完成后（false）收起。
// 由 MeetingStatus 收到「生成纪要中…」时触发。
void CustomLcdDisplay::MeetingBusy(bool on) {
    if (meeting_root_ == nullptr) {
        return;
    }
    meeting_busy_ = on;
    if (on) {
        // 出纪要时正文要清空，先停掉可能还在跑的上滚动画
        MeetingScrollStop();
        MeetingFooterVisible(false);
        if (meeting_text_ != nullptr) {
            lv_label_set_text(meeting_text_, "");
        }
        MeetingSetBodyVisible(false);
        if (meeting_summary_ != nullptr) {
            lv_obj_add_flag(meeting_summary_, LV_OBJ_FLAG_HIDDEN);
        }
        if (meeting_hint_ != nullptr) {
            lv_obj_add_flag(meeting_hint_, LV_OBJ_FLAG_HIDDEN);
        }
        if (meeting_spinner_ != nullptr) {
            lv_obj_clear_flag(meeting_spinner_, LV_OBJ_FLAG_HIDDEN);
            lv_anim_delete(meeting_spinner_, nullptr);
            lv_anim_t a;
            lv_anim_init(&a);
            lv_anim_set_var(&a, meeting_spinner_);
            lv_anim_set_exec_cb(&a, MeetingSpinExec);
            lv_anim_set_values(&a, 0, 360);
            lv_anim_set_duration(&a, 1200);
            lv_anim_set_repeat_count(&a, LV_ANIM_REPEAT_INFINITE);
            lv_anim_start(&a);
        }
        if (meeting_spin_label_ != nullptr) {
            lv_obj_clear_flag(meeting_spin_label_, LV_OBJ_FLAG_HIDDEN);
        }
    } else {
        if (meeting_spinner_ != nullptr) {
            lv_anim_delete(meeting_spinner_, nullptr);
            lv_arc_set_rotation(meeting_spinner_, 0);
            lv_obj_add_flag(meeting_spinner_, LV_OBJ_FLAG_HIDDEN);
        }
        if (meeting_spin_label_ != nullptr) {
            lv_obj_add_flag(meeting_spin_label_, LV_OBJ_FLAG_HIDDEN);
        }
    }
    ESP_LOGI(TAG, "meeting busy %s", on ? "on" : "off");
}

void CustomLcdDisplay::MeetingStatus(const char* text) {
    if (meeting_status_ != nullptr && text != nullptr) {
        lv_label_set_text(meeting_status_, text);
    }
    if (text != nullptr) {
        if (strstr(text, "生成纪要中") != nullptr) {
            MeetingBusy(true);
        } else if (strstr(text, "纪要已生成") != nullptr ||
                   strstr(text, "纪要生成失败") != nullptr) {
            MeetingBusy(false);
        }
    }
    ESP_LOGI(TAG, "meeting status: %s", text ? text : "(null)");
}

// ---------------- 会议纪要二维码 ----------------

void CustomLcdDisplay::MeetingQrClear() {
    for (auto* obj : meeting_qr_cells_) {
        if (obj != nullptr) {
            lv_obj_delete(obj);
        }
    }
    meeting_qr_cells_.clear();
}

void CustomLcdDisplay::MeetingQr(const char* data_b64, int size, const char* url) {
    if (meeting_root_ == nullptr || data_b64 == nullptr || size <= 0) {
        return;
    }
    MeetingQrClear();
    MeetingBusy(false);

    // base64 -> 二进制
    size_t b64_len = strlen(data_b64);
    std::vector<unsigned char> raw(b64_len / 4 * 3 + 3);
    size_t raw_len = 0;
    if (mbedtls_base64_decode(raw.data(), raw.size(),
                              &raw_len,
                              (const unsigned char*)data_b64, b64_len) != 0) {
        ESP_LOGE(TAG, "qr base64 decode failed");
        return;
    }
    // 布局：顶部状态行、底部两行会议信息 + 扫码提示，中间留给二维码
    const int top = 34;
    const int avail_h = 300 - top - 96;
    const int avail_w = 380;
    int px = avail_w / size;
    if (avail_h / size < px) {
        px = avail_h / size;
    }
    if (px < 2) {
        px = 2;
    }
    int qr_w = px * size;
    int x0 = (400 - qr_w) / 2;
    int y0 = top + (avail_h - qr_w) / 2;

    // 二维码下方那两行字（时间/时长/人数 + 主题）紧贴二维码排
    if (meeting_summary_ != nullptr) {
        lv_obj_set_pos(meeting_summary_, 6, y0 + qr_w + 4);
    }

    // 字幕让位给二维码
    MeetingFooterVisible(false);
    MeetingSetBodyVisible(false);
    if (meeting_summary_ != nullptr) {
        lv_obj_add_flag(meeting_summary_, LV_OBJ_FLAG_HIDDEN);
    }
    if (meeting_hint_ != nullptr) {
        lv_obj_add_flag(meeting_hint_, LV_OBJ_FLAG_HIDDEN);
    }

    // 逐行把连续的黑模块合并成一个矩形，减少对象数量
    for (int r = 0; r < size; r++) {
        size_t base = (size_t)r * (size_t)(size + 1) + 1;
        if (base + size > raw_len) {
            break;
        }
        int c = 0;
        while (c < size) {
            if (raw[base + c] == 0) {
                c++;
                continue;
            }
            int c2 = c;
            while (c2 < size && raw[base + c2] != 0) {
                c2++;
            }
            lv_obj_t* cell = lv_obj_create(meeting_root_);
            lv_obj_remove_style_all(cell);
            lv_obj_set_size(cell, (c2 - c) * px, px);
            lv_obj_set_pos(cell, x0 + c * px, y0 + r * px);
            lv_obj_set_style_bg_color(cell, lv_color_black(), 0);
            lv_obj_set_style_bg_opa(cell, LV_OPA_COVER, 0);
            lv_obj_clear_flag(cell, LV_OBJ_FLAG_SCROLLABLE);
            meeting_qr_cells_.push_back(cell);
            c = c2;
        }
    }
    ESP_LOGI(TAG, "meeting qr drawn: %dx%d modules, %d px, url=%s",
             size, size, px, url ? url : "");
}

void CustomLcdDisplay::MeetingSummary(const char* text) {
    if (meeting_summary_ == nullptr || text == nullptr) {
        return;
    }
    MeetingFooterVisible(false);
    if (meeting_text_ != nullptr) {
        lv_obj_add_flag(meeting_text_, LV_OBJ_FLAG_HIDDEN);
    }
    lv_obj_clear_flag(meeting_summary_, LV_OBJ_FLAG_HIDDEN);
    lv_label_set_text(meeting_summary_, text);
    ESP_LOGI(TAG, "meeting summary: %s", text);
}
