#include "lcd_display.h"
#include "assets/lang_config.h"
#include "gif/lvgl_gif.h"
#include "lvgl_theme.h"
#include "settings.h"

#include <esp_err.h>
#include <esp_heap_caps.h>
#include <esp_log.h>
#include <esp_lvgl_port.h>
#include <esp_psram.h>
#include <material_symbols.h>
#include <noto_emoji.h>
#include <src/misc/cache/lv_cache.h>
#include <algorithm>
#include <cstring>
#include <vector>

#include "board.h"
#include "application.h"
#include "device_state.h"

#define TAG "LcdDisplay"

LV_FONT_DECLARE(BUILTIN_TEXT_FONT);
LV_FONT_DECLARE(BUILTIN_ICON_FONT);
LV_FONT_DECLARE(font_material_symbols_30_4);
LV_FONT_DECLARE(font_noto_emoji_30_4);

void LcdDisplay::InitializeLcdThemes() {
    auto text_font = std::make_shared<LvglBuiltInFont>(&BUILTIN_TEXT_FONT);
    auto icon_font = std::make_shared<LvglBuiltInFont>(&BUILTIN_ICON_FONT);
    auto large_icon_font = std::make_shared<LvglBuiltInFont>(&font_material_symbols_30_4);
    auto emoji_font = std::make_shared<LvglBuiltInFont>(&font_noto_emoji_30_4);

    // light theme
    auto light_theme = new LvglTheme("light");
    light_theme->set_background_color(lv_color_hex(0xFFFFFF));
    light_theme->set_text_color(lv_color_hex(0x000000));
    light_theme->set_chat_background_color(lv_color_hex(0xE0E0E0));
    light_theme->set_user_bubble_color(lv_color_hex(0x00FF00));
    light_theme->set_assistant_bubble_color(lv_color_hex(0xDDDDDD));
    light_theme->set_system_bubble_color(lv_color_hex(0xFFFFFF));
    light_theme->set_system_text_color(lv_color_hex(0x000000));
    light_theme->set_border_color(lv_color_hex(0x000000));
    light_theme->set_low_battery_color(lv_color_hex(0x000000));
    light_theme->set_text_font(text_font);
    light_theme->set_icon_font(icon_font);
    light_theme->set_large_icon_font(large_icon_font);
    light_theme->set_emoji_font(emoji_font);

    // dark theme
    auto dark_theme = new LvglTheme("dark");
    dark_theme->set_background_color(lv_color_hex(0x000000));
    dark_theme->set_text_color(lv_color_hex(0xFFFFFF));
    dark_theme->set_chat_background_color(lv_color_hex(0x1F1F1F));
    dark_theme->set_user_bubble_color(lv_color_hex(0x00FF00));
    dark_theme->set_assistant_bubble_color(lv_color_hex(0x222222));
    dark_theme->set_system_bubble_color(lv_color_hex(0x000000));
    dark_theme->set_system_text_color(lv_color_hex(0xFFFFFF));
    dark_theme->set_border_color(lv_color_hex(0xFFFFFF));
    dark_theme->set_low_battery_color(lv_color_hex(0xFF0000));
    dark_theme->set_text_font(text_font);
    dark_theme->set_icon_font(icon_font);
    dark_theme->set_large_icon_font(large_icon_font);
    dark_theme->set_emoji_font(emoji_font);

    auto& theme_manager = LvglThemeManager::GetInstance();
    theme_manager.RegisterTheme("light", light_theme);
    theme_manager.RegisterTheme("dark", dark_theme);
}

LcdDisplay::LcdDisplay(esp_lcd_panel_io_handle_t panel_io, esp_lcd_panel_handle_t panel, int width,
                       int height)
    : panel_io_(panel_io), panel_(panel) {
    width_ = width;
    height_ = height;

    // Initialize LCD themes
    InitializeLcdThemes();

    // Load theme from settings
    Settings settings("display", false);
    std::string theme_name = settings.GetString("theme", "light");
    current_theme_ = LvglThemeManager::GetInstance().GetTheme(theme_name);

    // Create a timer to hide the preview image
    esp_timer_create_args_t preview_timer_args = {
        .callback =
            [](void* arg) {
                LcdDisplay* display = static_cast<LcdDisplay*>(arg);
                display->SetPreviewImage(nullptr);
            },
        .arg = this,
        .dispatch_method = ESP_TIMER_TASK,
        .name = "preview_timer",
        .skip_unhandled_events = false,
    };
    esp_timer_create(&preview_timer_args, &preview_timer_);
}

SpiLcdDisplay::SpiLcdDisplay(esp_lcd_panel_io_handle_t panel_io, esp_lcd_panel_handle_t panel,
                             int width, int height, int offset_x, int offset_y, bool mirror_x,
                             bool mirror_y, bool swap_xy)
    : LcdDisplay(panel_io, panel, width, height) {
    // draw white
    std::vector<uint16_t> buffer(width_, 0xFFFF);
    for (int y = 0; y < height_; y++) {
        esp_lcd_panel_draw_bitmap(panel_, 0, y, width_, y + 1, buffer.data());
    }

    // Set the display to on
    ESP_LOGI(TAG, "Turning display on");
    {
        esp_err_t __err = esp_lcd_panel_disp_on_off(panel_, true);
        if (__err == ESP_ERR_NOT_SUPPORTED) {
            ESP_LOGW(TAG, "Panel does not support disp_on_off; assuming ON");
        } else {
            ESP_ERROR_CHECK(__err);
        }
    }

    ESP_LOGI(TAG, "Initialize LVGL library");
    lv_init();

#if CONFIG_SPIRAM
    // lv image cache, currently only PNG is supported
    size_t psram_size_mb = esp_psram_get_size() / 1024 / 1024;
    if (psram_size_mb >= 8) {
#if CONFIG_LV_USE_BUILTIN_MALLOC
        // Base TLSF pool is CONFIG_LV_MEM_SIZE_KILOBYTES in PSRAM; grow it so
        // the 2MB decoded-image cache does not exhaust a 2MB-PSRAM-safe pool.
        // TLSF rejects any single pool larger than LV_MEM_SIZE when
        // LV_MEM_POOL_EXPAND_SIZE is 0 (block_size_max = 1 << ceil(log2(LV_MEM_SIZE))).
        const size_t extra_total = 2560 * 1024;
        const size_t chunk_size = LV_MEM_SIZE;
        size_t added = 0;
        while (added < extra_total) {
            size_t this_chunk = extra_total - added;
            if (this_chunk > chunk_size) {
                this_chunk = chunk_size;
            }
            void* pool = heap_caps_malloc(this_chunk, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
            if (pool == nullptr || lv_mem_add_pool(pool, this_chunk) == nullptr) {
                if (pool != nullptr) {
                    heap_caps_free(pool);
                }
                ESP_LOGE(TAG, "Failed to add %uKB LVGL PSRAM pool (added %uKB)",
                         (unsigned)(this_chunk / 1024), (unsigned)(added / 1024));
                break;
            }
            added += this_chunk;
        }
        if (added == extra_total) {
            ESP_LOGI(TAG, "Added %uKB LVGL pool in PSRAM", (unsigned)(added / 1024));
        }
#endif
        lv_image_cache_resize(2 * 1024 * 1024, true);
        ESP_LOGI(TAG, "Use 2MB of PSRAM for image cache");
    } else if (psram_size_mb >= 2) {
        lv_image_cache_resize(512 * 1024, true);
        ESP_LOGI(TAG, "Use 512KB of PSRAM for image cache");
    }
#endif

    ESP_LOGI(TAG, "Initialize LVGL port");
    lvgl_port_cfg_t port_cfg = ESP_LVGL_PORT_INIT_CONFIG();
    port_cfg.task_priority = 1;
#if CONFIG_SOC_CPU_CORES_NUM > 1
    port_cfg.task_affinity = 1;
#endif
    lvgl_port_init(&port_cfg);

    ESP_LOGI(TAG, "Adding LCD display");
    // SPI LCD still needs an internal DMA bounce buffer for PSRAM sources.
    // A full-frame transfer (~150KB) cannot allocate that bounce buffer, so
    // keep a small DMA strip in internal SRAM and partial refresh.
    const lvgl_port_display_cfg_t display_cfg = {
        .io_handle = panel_io_,
        .panel_handle = panel_,
        .control_handle = nullptr,
        .buffer_size = static_cast<uint32_t>(width_ * 20),
        .double_buffer = false,
        .trans_size = 0,
        .hres = static_cast<uint32_t>(width_),
        .vres = static_cast<uint32_t>(height_),
        .monochrome = false,
        .rotation =
            {
                .swap_xy = swap_xy,
                .mirror_x = mirror_x,
                .mirror_y = mirror_y,
            },
        .color_format = LV_COLOR_FORMAT_RGB565,
        .flags =
            {
                .buff_dma = 1,
                .buff_spiram = 0,
                .sw_rotate = 0,
                .swap_bytes = 1,
                .full_refresh = 0,
                .direct_mode = 0,
            },
    };

    display_ = lvgl_port_add_disp(&display_cfg);
    if (display_ == nullptr) {
        ESP_LOGE(TAG, "Failed to add display");
        return;
    }

    if (offset_x != 0 || offset_y != 0) {
        lv_display_set_offset(display_, offset_x, offset_y);
    }
}

// RGB LCD implementation
RgbLcdDisplay::RgbLcdDisplay(esp_lcd_panel_io_handle_t panel_io, esp_lcd_panel_handle_t panel,
                             int width, int height, int offset_x, int offset_y, bool mirror_x,
                             bool mirror_y, bool swap_xy)
    : LcdDisplay(panel_io, panel, width, height) {
    // draw white
    std::vector<uint16_t> buffer(width_, 0xFFFF);
    for (int y = 0; y < height_; y++) {
        esp_lcd_panel_draw_bitmap(panel_, 0, y, width_, y + 1, buffer.data());
    }

    ESP_LOGI(TAG, "Initialize LVGL library");
    lv_init();

    ESP_LOGI(TAG, "Initialize LVGL port");
    lvgl_port_cfg_t port_cfg = ESP_LVGL_PORT_INIT_CONFIG();
    port_cfg.task_priority = 1;
    port_cfg.timer_period_ms = 50;
    lvgl_port_init(&port_cfg);

    ESP_LOGI(TAG, "Adding LCD display");
    const lvgl_port_display_cfg_t display_cfg = {
        .io_handle = panel_io_,
        .panel_handle = panel_,
        .buffer_size = static_cast<uint32_t>(width_ * 20),
        .double_buffer = true,
        .hres = static_cast<uint32_t>(width_),
        .vres = static_cast<uint32_t>(height_),
        .rotation =
            {
                .swap_xy = swap_xy,
                .mirror_x = mirror_x,
                .mirror_y = mirror_y,
            },
        .flags =
            {
                .buff_dma = 1,
                .swap_bytes = 0,
                .full_refresh = 1,
                .direct_mode = 1,
            },
    };

    const lvgl_port_display_rgb_cfg_t rgb_cfg = {.flags = {
                                                     .bb_mode = true,
                                                     .avoid_tearing = true,
                                                 }};

    display_ = lvgl_port_add_disp_rgb(&display_cfg, &rgb_cfg);
    if (display_ == nullptr) {
        ESP_LOGE(TAG, "Failed to add RGB display");
        return;
    }

    if (offset_x != 0 || offset_y != 0) {
        lv_display_set_offset(display_, offset_x, offset_y);
    }
}

MipiLcdDisplay::MipiLcdDisplay(esp_lcd_panel_io_handle_t panel_io, esp_lcd_panel_handle_t panel,
                               int width, int height, int offset_x, int offset_y, bool mirror_x,
                               bool mirror_y, bool swap_xy)
    : LcdDisplay(panel_io, panel, width, height) {
    ESP_LOGI(TAG, "Initialize LVGL library");
    lv_init();

    ESP_LOGI(TAG, "Initialize LVGL port");
    lvgl_port_cfg_t port_cfg = ESP_LVGL_PORT_INIT_CONFIG();
    lvgl_port_init(&port_cfg);

    ESP_LOGI(TAG, "Adding LCD display");
    const lvgl_port_display_cfg_t disp_cfg = {
        .io_handle = panel_io,
        .panel_handle = panel,
        .control_handle = nullptr,
        .buffer_size = static_cast<uint32_t>(width_ * 50),
        .double_buffer = false,
        .hres = static_cast<uint32_t>(width_),
        .vres = static_cast<uint32_t>(height_),
        .monochrome = false,
        /* Rotation values must be same as used in esp_lcd for initial settings of the screen */
        .rotation =
            {
                .swap_xy = swap_xy,
                .mirror_x = mirror_x,
                .mirror_y = mirror_y,
            },
        .flags =
            {
                .buff_dma = true,
                .buff_spiram = false,
                .sw_rotate = true,
            },
    };

    const lvgl_port_display_dsi_cfg_t dpi_cfg = {.flags = {
                                                     .avoid_tearing = false,
                                                 }};
    display_ = lvgl_port_add_disp_dsi(&disp_cfg, &dpi_cfg);
    if (display_ == nullptr) {
        ESP_LOGE(TAG, "Failed to add display");
        return;
    }

    if (offset_x != 0 || offset_y != 0) {
        lv_display_set_offset(display_, offset_x, offset_y);
    }
}

LcdDisplay::~LcdDisplay() {
    SetPreviewImage(nullptr);

    // Clean up GIF controller
    if (gif_controller_) {
        gif_controller_->Stop();
        gif_controller_.reset();
    }

    if (preview_timer_ != nullptr) {
        esp_timer_stop(preview_timer_);
        esp_timer_delete(preview_timer_);
    }

    if (preview_image_ != nullptr) {
        lv_obj_del(preview_image_);
    }
    if (chat_message_label_ != nullptr) {
        lv_obj_del(chat_message_label_);
    }
    if (emoji_label_ != nullptr) {
        lv_obj_del(emoji_label_);
    }
    if (emoji_image_ != nullptr) {
        lv_obj_del(emoji_image_);
    }
    if (emoji_box_ != nullptr) {
        lv_obj_del(emoji_box_);
    }
    if (content_ != nullptr) {
        lv_obj_del(content_);
    }
    if (bottom_bar_ != nullptr) {
        lv_obj_del(bottom_bar_);
    }
    if (status_bar_ != nullptr) {
        lv_obj_del(status_bar_);
    }
    if (top_bar_ != nullptr) {
        lv_obj_del(top_bar_);
    }
    if (side_bar_ != nullptr) {
        lv_obj_del(side_bar_);
    }
    if (container_ != nullptr) {
        lv_obj_del(container_);
    }
    if (display_ != nullptr) {
        lv_display_delete(display_);
    }

    if (panel_ != nullptr) {
        esp_lcd_panel_del(panel_);
    }
    if (panel_io_ != nullptr) {
        esp_lcd_panel_io_del(panel_io_);
    }
}

bool LcdDisplay::Lock(int timeout_ms) { return lvgl_port_lock(timeout_ms); }

void LcdDisplay::Unlock() { lvgl_port_unlock(); }

void LcdDisplay::ShowEmotion() {
    // Message cleanup must restore the selected renderer, not the boot logo.
    if (emoji_label_ != nullptr) {
        // RLCD-NEWS-EMOJI4: 上一版靠查 news_clip_/bottom_bar_ 的 HIDDEN 标志
        // 判断"新闻在播"，不可靠 —— 布局重排、置顶、显隐切换都会动这些标志，
        // 结果表情又被放出来。改成查显式状态位 news_visible_，只有它是一个
        // 明确的布尔量，谁也不会误改。
        if (emotion_uses_image_ || news_visible_) {
            lv_obj_add_flag(emoji_label_, LV_OBJ_FLAG_HIDDEN);
        } else {
            lv_obj_remove_flag(emoji_label_, LV_OBJ_FLAG_HIDDEN);
        }
    }
    if (emoji_image_ != nullptr) {
        if (emotion_uses_image_) {
            lv_obj_remove_flag(emoji_image_, LV_OBJ_FLAG_HIDDEN);
        } else {
            lv_obj_add_flag(emoji_image_, LV_OBJ_FLAG_HIDDEN);
        }
    }
    if (emotion_uses_image_ && gif_controller_ && !gif_controller_->IsPlaying()) {
        gif_controller_->Start();
    }
}

// RLCD-NEWS: 字幕/新闻二选一，切换时同时控制两者的可见性。
// RLCD-ROLL-SPEED: 按"每滚过一屏宽用 10 秒"折算动画时长。
// LVGL 的 SCROLL_CIRCULAR 单程距离 = 文本宽 + 3 个空格宽，不是屏宽，
// 所以时长必须按实际文本宽度算，不能给固定值。
//   400px 屏宽 / 10s => 40ms per px
void LcdDisplay::UpdateScrollDuration(lv_obj_t* label, const char* text) {
    if (label == nullptr || text == nullptr) {
        return;
    }
    // lv_text_get_width 只支持 ASCII 子串，改用 LVGL 的测量接口
    lv_point_t sz;
    lv_text_get_size(&sz, text, lv_obj_get_style_text_font(label, LV_PART_MAIN), 0, 0,
                     LV_COORD_MAX, LV_TEXT_FLAG_NONE);
    const int32_t text_w = sz.x;
    if (text_w <= 0) {
        return;
    }
    const int32_t screen_w = LV_HOR_RES;   // 400
    // RLCD-ROLL-SPEED: 用户指定"一屏宽 8 秒"，即每 px 20ms
    // 单程距离 = 文本宽 + 3 空格（LV_LABEL_WAIT_CHAR_COUNT = 3）
    const int32_t dist = text_w + 3 * (int32_t)lv_font_get_glyph_width(
                                   lv_obj_get_style_text_font(label, LV_PART_MAIN), ' ', ' ');
    // RLCD-ROLL-SPEED2: 用户反馈"对话字幕滚太快"。
    // 原来 8000ms/屏宽 = 20ms/px，改 16000ms/屏宽 = 40ms/px（慢一倍）。
    // 新闻跑马灯不走这里（它用 ShowNewsItem 自己的 20ms/px），互不影响。
    int32_t dur_ms = (int32_t)((int64_t)dist * 16000 / screen_w);
    if (dur_ms < 3000) dur_ms = 3000;
    if (dur_ms > 600000) dur_ms = 600000;
    lv_obj_set_style_anim_duration(label, (uint32_t)dur_ms, LV_PART_MAIN);
    // 不在这里再 set_text：调用方刚设过文本，重复设置会重建动画并清零进度。
    // lv_obj_set_style_anim_duration 自带 refresh，下一次 lv_label_refr_text 就生效。
    lv_obj_send_event(label, LV_EVENT_STYLE_CHANGED, NULL);
    ESP_LOGI(TAG, "scroll duration %d ms (text %d px, dist %d px)", (int)dur_ms,
             (int)text_w, (int)dist);
}

// RLCD-NEWS-TIMER: 核心思路 —— 不自己驱动像素，交给 LVGL 的
// SCROLL_CIRCULAR（和对话字幕同一套机制），固件只负责"估时 + 换条"。
//
// 为什么这么算时长：SCROLL_CIRCULAR 一轮 = 文本宽 + 起点空白(3 空格)，
// 加上 LVGL 每轮开头会先停 right_pad 那么久（滚动动画的 delay）。
// 我们要的是"句尾完全滚出左边缘"那一刻，即 offset 走到 -(text_w) 附近。
// 这里取 conservative：进入动画从文本宽处开始（整条在右边界外），
// 到句尾离开左边缘共需 (text_w + visible_w) 距离，按 8 秒/屏宽折算。

static int32_t NewsEstimateItemWidth(lv_obj_t* label, const char* text) {
    if (label == nullptr || text == nullptr || text[0] == '\0') {
        return 0;
    }
    const lv_font_t* font = lv_obj_get_style_text_font(label, LV_PART_MAIN);
    if (font == nullptr) {
        return 0;
    }
    lv_point_t sz;
    lv_text_get_size(&sz, text, font, 0, 0, LV_COORD_MAX, LV_TEXT_FLAG_NONE);
    return sz.x;
}

// RLCD-NEWS-TIMER: 把服务端下发的长句切成单条。
// 服务端用全角空格 U+3000 分隔（不能用 \n，会分行）。
void LcdDisplay::ParseNewsItems(const char* text) {
    news_items_.clear();
    news_item_idx_ = 0;
    if (text == nullptr || text[0] == '\0') {
        news_roll_running_ = false;
        if (news_cycle_timer_ != nullptr) {
            esp_timer_stop(news_cycle_timer_);
        }
        return;
    }
    const char* kSep = "\xE3\x80\x80";   // U+3000 全角空格
    const char* p = text;
    std::string cur;
    while (*p) {
        if (strncmp(p, kSep, 3) == 0) {
            if (!cur.empty()) {
                news_items_.push_back(cur);
                cur.clear();
            }
            p += 3;
            continue;
        }
        if (*p == '\n' || *p == '\r') {
            if (!cur.empty()) {
                news_items_.push_back(cur);
                cur.clear();
            }
            p++;
            continue;
        }
        cur.push_back(*p++);
    }
    if (!cur.empty()) {
        news_items_.push_back(cur);
    }
    if (news_items_.empty() && text[0] != '\0') {
        news_items_.push_back(text);
    }
    ESP_LOGI(TAG, "news items parsed: %u", (unsigned)news_items_.size());
}

// RLCD-NEWS-TIMER: 播放第 idx 条。用户指定的三段节奏：
//   1. 静态显示 3 秒（文字从左对齐，不滚动）
//   2. 交给 SCROLL_CIRCULAR 向左滚（和对话字幕同一套机制）
//   3. 估一个"句尾滚出左边界"的时间，到点直接切下一条
// LVGL 的 style 没有 anim_delay，SCROLL_CIRCULAR 的起始停顿是
// lv_label.c 里硬编码的 LV_LABEL_SCROLL_DELAY(300ms)，模板覆盖不了。
// 所以静态 3 秒由固件自己做：先 show 但把 label 的 pattern 设成不滚，
// 3 秒后再改成 SCROLL_CIRCULAR 重新触发一次排版，动画此刻才开始。
void LcdDisplay::ShowNewsItem(size_t idx) {
    if (news_label_ == nullptr || news_items_.empty()) {
        return;
    }
    if (idx >= news_items_.size()) {
        idx = 0;
    }
    news_item_idx_ = idx;

    const char* ntx = news_items_[idx].c_str();

    // 第一段：静态。CLIP 模式既不滚也不换行，文字贴左边缘。
    // RLCD-NEWS-RESET: 先把上一条残留的平移动画/偏移清掉，
    // 否则新文本静 3 秒的位置会接在上一条的 translate_x 上。
    lv_anim_delete(news_label_, (lv_anim_exec_xcb_t)&LcdDisplay::NewsSlideExecCb);
    lv_obj_set_style_translate_x(news_label_, 0, LV_PART_MAIN);
    lv_label_set_long_mode(news_label_, LV_LABEL_LONG_CLIP);
    lv_label_set_text(news_label_, ntx);

    const int32_t text_w = NewsEstimateItemWidth(news_label_, ntx);
    const int32_t visible_w = LV_HOR_RES;   // RLCD-NEWS-FULLW: 新闻栏铺满整屏
    const bool scrolls = (text_w > visible_w);
    const uint32_t static_ms = 3000;

    int32_t dur_ms = 0;
    // RLCD-NEWS-SLIDE: 位移量按用户口径 —— 句子宽减屏宽。
    // 起点让句首刚好在右边界外，终点 0（句首贴左边界），
    // 走完这段 = 句尾从右边界外滑进右边界内。
    const int32_t dist = (text_w > visible_w) ? (text_w - visible_w) : 0;
    if (scrolls) {
        dur_ms = (int32_t)((int64_t)dist * 8000 / LV_HOR_RES);
        if (dur_ms < 500) dur_ms = 500;
        lv_obj_set_style_anim_duration(news_label_, (uint32_t)dur_ms, LV_PART_MAIN);
    }

    if (scrolls) {
        // RLCD-NEWS-HOLD1: 句尾滑进屏幕后停 1 秒再切，否则刚看清就跳走了。
        const uint64_t next_us = (uint64_t)(static_ms + dur_ms + 1000) * 1000ULL;
        ESP_LOGI(TAG, "news item %u/%u: %d px (visible %d) slide %d, 3000 + %d + 1000",
                 (unsigned)(idx + 1), (unsigned)news_items_.size(), (int)text_w,
                 (int)visible_w, (int)dist, (int)dur_ms);
        StartNewsCycleAt((idx + 1) % news_items_.size(), next_us);
    } else {
        const uint64_t next_us = (uint64_t)(static_ms + 2000) * 1000ULL;
        ESP_LOGI(TAG, "news item %u/%u: %d px (visible %d) fit, static 5000",
                 (unsigned)(idx + 1), (unsigned)news_items_.size(), (int)text_w, (int)visible_w);
        StartNewsCycleAt((idx + 1) % news_items_.size(), next_us);
    }

    // 第二段：3 秒后切到 SCROLL_CIRCULAR，动画从此刻开始。
    // 用独立的一次性定时器，避免和切条定时器抢同一个句柄。
    if (scrolls) {
        if (news_roll_timer_ == nullptr) {
            esp_timer_create_args_t args = {};
            args.callback = &LcdDisplay::NewsRollStartCb;
            args.arg = this;
            args.name = "news_roll";
            ESP_ERROR_CHECK(esp_timer_create(&args, &news_roll_timer_));
        }
        esp_timer_stop(news_roll_timer_);
        esp_timer_start_once(news_roll_timer_, (uint64_t)static_ms * 1000ULL);
    }
}

// RLCD-NEWS-TIMER: 静态 3 秒结束，切到滚动模式。
// lv_label_set_long_mode 会把 need_refr_text 置位，下一帧排版时
// SCROLL_CIRCULAR 分支会新建动画，offset.x 从 0 开始 —— 正好是我们要的。
void LcdDisplay::NewsRollStartCb(void* arg) {
    auto* self = static_cast<LcdDisplay*>(arg);
    if (self == nullptr || !self->news_roll_running_ || self->news_label_ == nullptr) {
        return;
    }
    if (!self->Lock(1000)) {
        esp_timer_start_once(self->news_roll_timer_, 50ULL * 1000ULL);
        return;
    }

    // RLCD-NEWS-SLIDE: 不再用 SCROLL_CIRCULAR。
    // 源码实证：它的动画是 lv_anim_set_values(0, 可视宽 - 文本宽)，
    // end 是负数 —— 起点文字就贴左边界，随后一路往左跑出屏外，
    // 所以"句尾从右边界滑进来"永远发生不了，只能看着它跑到左边消失。
    // 改成 CLIP 模式（不滚不换行）+ 自己动 translate_x：
    //   起点 = +(文本宽 - 可视宽)，即句首刚好在右边界外
    //   终点 = 0，句首贴左边界
    // 位移量正好是 (句宽 - 屏宽)，与用户口径一致。
    lv_obj_set_style_translate_x(self->news_label_, 0, LV_PART_MAIN);
    lv_label_set_long_mode(self->news_label_, LV_LABEL_LONG_CLIP);

    const char* ntx = lv_label_get_text(self->news_label_);
    const int32_t text_w = NewsEstimateItemWidth(self->news_label_, ntx);
    const int32_t visible_w = LV_HOR_RES;   // RLCD-NEWS-FULLW: 新闻栏铺满整屏
    const int32_t dist = (text_w > visible_w) ? (text_w - visible_w) : 0;
    if (dist <= 0) {
        self->Unlock();
        return;
    }

    // RLCD-NEWS-SLIDE2: 原地开始 —— 静态 3 秒时 translate_x = 0（句首贴左边界），
    // 滑动时整句向左移 dist，句尾正好滑进右边界内。
    lv_obj_set_style_translate_x(self->news_label_, 0, LV_PART_MAIN);

    // 动画：translate_x 从 dist 匀速走到 0。
    // exec_cb 不用 lv_obj_set_x（那会被 flex/align 覆盖），
    // 用 lv_obj_set_style_translate_x —— 它是纯渲染偏移，不参与布局。
    lv_anim_t a;
    lv_anim_init(&a);
    lv_anim_set_var(&a, self->news_label_);
    lv_anim_set_exec_cb(&a, (lv_anim_exec_xcb_t)&LcdDisplay::NewsSlideExecCb);
    // 从 0 走到 -dist：整句向左，句尾从屏外进入屏内右边界
    lv_anim_set_values(&a, 0, -dist);
    lv_anim_set_duration(&a, lv_obj_get_style_anim_duration(self->news_label_, LV_PART_MAIN));
    lv_anim_start(&a);

    self->Unlock();
}

// 动画 exec：只改 translate_x，不碰布局。
void LcdDisplay::NewsSlideExecCb(void* var, int32_t v) {
    lv_obj_set_style_translate_x((lv_obj_t*)var, (lv_coord_t)v, LV_PART_MAIN);
}

// RLCD-NEWS-TIMER: 安排下一次切条。
void LcdDisplay::StartNewsCycleAt(size_t idx, uint64_t delay_us) {
    if (news_items_.empty()) {
        return;
    }
    if (news_cycle_timer_ == nullptr) {
        esp_timer_create_args_t args = {};
        args.callback = &LcdDisplay::NewsCycleTimerCb;
        args.arg = this;
        args.name = "news_cycle";
        ESP_ERROR_CHECK(esp_timer_create(&args, &news_cycle_timer_));
    }
    esp_timer_stop(news_cycle_timer_);
    news_next_idx_ = idx;
    news_roll_running_ = true;
    // 创建了必须显式启动
    esp_timer_start_once(news_cycle_timer_, delay_us);
}

// RLCD-NEWS-TIMER: 定时器跑在 ESP_TIMER_TASK，碰 LVGL 必须锁。
void LcdDisplay::NewsCycleTimerCb(void* arg) {
    auto* self = static_cast<LcdDisplay*>(arg);
    if (self == nullptr || !self->news_roll_running_ || self->news_items_.empty()) {
        return;
    }
    if (!self->Lock(1000)) {
        esp_timer_start_once(self->news_cycle_timer_, 100ULL * 1000ULL);
        return;
    }
    self->ShowNewsItem(self->news_next_idx_);
    self->Unlock();
}

void LcdDisplay::SetNewsVisible(bool visible) {
    // RLCD-FLEX: 底栏是 LV_FLEX_FLOW_ROW，chat 和 news 各设了 376 宽。
    // 光是加 HIDDEN 不够 —— flex 仍会给隐藏对象留位，两个 376 装进 400 的条里，
    // 后一个（news）起点被推到 x≈382，只剩 18px 露在屏上，看起来就是"没有新闻"。
    // 所以这里必须连宽度一起切：谁显示谁占满，另一个宽度归零。
    if (chat_message_label_ != nullptr) {
        if (visible) {
            lv_obj_add_flag(chat_message_label_, LV_OBJ_FLAG_HIDDEN);
            lv_obj_set_width(chat_message_label_, 0);
        } else {
            lv_obj_set_width(chat_message_label_, LV_HOR_RES);
            lv_obj_remove_flag(chat_message_label_, LV_OBJ_FLAG_HIDDEN);
        }
    }
    // RLCD-NEWS-MARQUEE: 可见性切在容器上，label 自身的宽度永远是文本宽
    // （LV_SIZE_CONTENT），否则宽度被设成 0 后 CLIP 模式就什么都不显示。
    if (news_clip_ != nullptr) {
        if (visible) {
            lv_obj_set_width(news_clip_, LV_HOR_RES);
            lv_obj_remove_flag(news_clip_, LV_OBJ_FLAG_HIDDEN);
        } else {
            lv_obj_add_flag(news_clip_, LV_OBJ_FLAG_HIDDEN);
            lv_obj_set_width(news_clip_, 0);
        }
    }
}

// RLCD-TOPBAR: 顶栏温湿度。text 形如 "30.5° 35%"；nullptr/空串显示 "--"
void LcdDisplay::SetIndoorText(const char* text) {
    // 注意：这里的 text_font 是 SetupUI 的局部变量，ctor 阶段不可用；
    // 只在 UI 已建好（indoor_label_ 非空）之后才设字体，否则 LVGL 会拿空指针
    // 去取字形描述，直接 LoadProhibited 崩溃。
    if (indoor_label_ == nullptr) {
        return;
    }
    if (!Lock(1000)) {
        return;
    }
    // RLCD-TOPBAR: 文字已带「温:」「湿:」前缀，温度计图标去掉不再需要。
    // 图标 label 保留但仍为空，文字直接贴屏幕水平 1/2 处起步，
    // 不再拖一个看不见的图标宽度，也不会和右侧电池图标挤在一起。
    if (!indoor_icon_ready_) {
        if (indoor_icon_ != nullptr) {
            lv_label_set_text(indoor_icon_, "");
        }
        // RLCD-TOPBAR: 起点左移到 1/2 - 60px（即 140px）。全文字
        // "温:23.1° 湿:41%" 约 146px 宽，从 1/2 处（200px）起会顶到
        // 346px 压住右侧电池/静音图标；左移 60px 后终点 286px，留够安全距离。
        lv_obj_align(indoor_label_, LV_ALIGN_LEFT_MID, LV_HOR_RES / 2 - 60, 0);
        indoor_icon_ready_ = true;
    }
    lv_label_set_text(indoor_label_, (text && text[0]) ? text : "--");
    // RLCD-TOPBAR2: 顺手刷新音量图标。板子没有音量键，唯一可靠来源是
    // AudioCodec 的 output_volume（SetOutputVolume 会落 Settings）。
    // 0 -> VOLUME_OFF；<30 -> VOLUME_DOWN；<70 -> VOLUME_MUTE；否则 VOLUME_UP。
    if (volume_label_ != nullptr) {
        int vol = 70;
        if (auto codec = Board::GetInstance().GetAudioCodec()) {
            vol = codec->output_volume();
        }
        const char* icon = MATERIAL_SYMBOLS_VOLUME_UP;
        if (vol <= 0) {
            icon = MATERIAL_SYMBOLS_VOLUME_OFF;
        } else if (vol < 30) {
            icon = MATERIAL_SYMBOLS_VOLUME_DOWN;
        } else if (vol < 70) {
            icon = MATERIAL_SYMBOLS_VOLUME_MUTE;
        }
        lv_label_set_text(volume_label_, icon);
    }
    Unlock();
}

void LcdDisplay::SetNewsText(const char* text) {
    DisplayLockGuard lock(this);
    if (!lock) {
        ESP_LOGE(TAG, "display lock timeout, skip update");
        return;
    }
    if (news_label_ == nullptr) {
        return;
    }
    // RLCD-NEWS3: 不要手动 lv_anim_delete —— LVGL 9.5 的 label 在
    // lv_label_set_text() 里会 mark_need_refr_text，布局完成后由
    // lv_label_refr_text() 自己按 SCROLL_CIRCULAR 重建跑马灯动画，
    // 还会用 lv_anim_get() 继承当前进度，换文案时不会跳回开头。
    // 手动先删反而把动画清成 0，短文案那次之后再也不重建。
    //
    // RLCD-SMOOTH2: 固件每 2s 轮询一次，同一个 10s 时间片内会拿到
    // 一模一样的文案。之前无条件 set_text 会让 LVGL 每 2s 重建一次动画
    // （虽然继承 act_time，但每次都重新 resolve 时长 + 重排文字层），
    // 表现就是滚动"一顿一顿"。文案完全相同就直接 return，动画一路跑完。
    const char* ntx = (text != nullptr) ? text : "";
    // RLCD-DBG: 临时诊断，确认 SetNewsText 是否被调用、以及最终的可见性判定
    const auto st_dbg = Application::GetInstance().GetDeviceState();
    ESP_LOGI(TAG, "SetNewsText len=%u state=%d hide_sub=%d bottom=%d",
             (unsigned)strlen(ntx), (int)st_dbg, (int)hide_subtitle_,
             (int)(bottom_bar_ != nullptr));
    // RLCD-NEWS-ONEBYONE: 长句不再整条塞给 LVGL。
    // 原因（源码实证）：lv_draw_label 的横向裁剪只跳过"绘制"，不 break，
    // 每帧仍要遍历全文所有字符；SCROLL_CIRCULAR 为了无缝回绕还会把
    // 整句再遍历一遍。300+ 字 x2 => gap 从 10ms 涨到 85ms，帧率 50 -> 6fps。
    // 这里把长句按全角空格切片，跑马灯一次只承载一条（~30 字），
    // 遍历成本回到短字幕水平；切条由 news_cycle_timer_ 负责。
    ParseNewsItems(ntx);
    const bool has_news = (ntx[0] != '\0' && !hide_subtitle_);
    // RLCD-NEWS4: 判断"是否正在说话"必须看设备状态，不能看 chat_message_label_
    // 里残留的旧文本 —— 一句话说完后字幕文本还留着，旧逻辑会误判成
    // "有字幕"，于是每 10s 来一条新闻就把字幕重新隐藏一次，
    // 表现就是和小智对话时底栏完全没有字幕。
    const auto st = Application::GetInstance().GetDeviceState();
    // RLCD-NOTIFY: 必须把 kDeviceStateNotifying 也算进"正在说话"。
    // 盘后播报 / 邮件提醒走的是 notify 通道，播放期间状态是 Notifying，
    // 旧逻辑只认 Speaking/Listening -> has_chat 恒为 false -> 每个 10s
    // 新闻轮询都把 SetNewsVisible(has_news) 重新执行一遍，把 notify
    // 刚写进去的字幕又隐藏掉，表现就是"盘后播报没有字幕"。
    const bool speaking = (st == kDeviceStateSpeaking || st == kDeviceStateListening ||
                           st == kDeviceStateNotifying);
    const char* cur = (chat_message_label_ != nullptr) ? lv_label_get_text(chat_message_label_) : nullptr;
    const bool has_chat = speaking && cur != nullptr && cur[0] != '\0' && !hide_subtitle_;
    ESP_LOGI(TAG, "SetNewsText -> has_news=%d has_chat=%d", (int)has_news, (int)has_chat);
    // RLCD-NEWS-EMOJI: 播新闻时不要左侧那个机器人表情。
    // 表情原本跟着"有字幕"显示，字幕栏让位给新闻后表情还留在原位，
    // 看起来像一条空图标。新闻显示时这里一并隐藏。
    // RLCD-NEWS-EMOJI: 播新闻时不要左侧那个机器人表情。
    // 用显式状态位 news_visible_ 记录"新闻栏此刻是不是占着底栏"，
    // 所有会显示表情的路径（SetNewsText / ShowEmotion / 字幕可见性联动）
    // 统一读这个位，避免各处判断条件不一致导致表情反复冒出。
    news_visible_ = (has_news && !has_chat);
    if (emoji_label_ != nullptr) {
        if (news_visible_) {
            lv_obj_add_flag(emoji_label_, LV_OBJ_FLAG_HIDDEN);
        } else {
            lv_obj_remove_flag(emoji_label_, LV_OBJ_FLAG_HIDDEN);
        }
    }
    if (has_chat) {
        SetNewsVisible(false);   // 正在说话，字幕优先
    } else {
        SetNewsVisible(has_news);
        if (bottom_bar_ != nullptr) {
            if (has_news) {
                lv_obj_remove_flag(bottom_bar_, LV_OBJ_FLAG_HIDDEN);
                lv_obj_move_foreground(bottom_bar_);
            } else {
                lv_obj_add_flag(bottom_bar_, LV_OBJ_FLAG_HIDDEN);
            }
        }
        // RLCD-NEWS-ONEBYONE: 新闻有内容且正在显示，就跑轮播；
        // 没内容就把定时器停掉，避免空转刷屏。
        if (has_news && !news_items_.empty()) {
            if (!news_roll_running_) {
                StartNewsCycleAt(0, 200 * 1000);   // 0.2s 后开始第一条
            }
        } else {
            news_roll_running_ = false;
            if (news_cycle_timer_ != nullptr) {
                esp_timer_stop(news_cycle_timer_);
            }
        }
    }
}

#if CONFIG_USE_WECHAT_MESSAGE_STYLE
void LcdDisplay::SetupUI() {
    // Prevent duplicate calls - if already called, return early
    if (setup_ui_called_) {
        ESP_LOGW(TAG, "SetupUI() called multiple times, skipping duplicate call");
        return;
    }

    Display::SetupUI();  // Mark SetupUI as called
    DisplayLockGuard lock(this);
    if (!lock) {
        ESP_LOGE(TAG, "display lock timeout, skip update");
        return;
    }

    auto lvgl_theme = static_cast<LvglTheme*>(current_theme_);
    auto text_font = lvgl_theme->text_font()->font();
    auto icon_font = lvgl_theme->icon_font()->font();
    auto large_icon_font = lvgl_theme->large_icon_font()->font();

    auto screen = lv_screen_active();
    lv_obj_set_style_text_font(screen, text_font, 0);
    lv_obj_set_style_text_color(screen, lvgl_theme->text_color(), 0);
    lv_obj_set_style_bg_color(screen, lvgl_theme->background_color(), 0);

    /* Container */
    container_ = lv_obj_create(screen);
    lv_obj_set_size(container_, LV_HOR_RES, LV_VER_RES);
    lv_obj_set_style_radius(container_, 0, 0);
    lv_obj_set_flex_flow(container_, LV_FLEX_FLOW_COLUMN);
    lv_obj_set_style_pad_all(container_, 0, 0);
    lv_obj_set_style_border_width(container_, 0, 0);
    lv_obj_set_style_pad_row(container_, 0, 0);
    lv_obj_set_style_bg_color(container_, lvgl_theme->background_color(), 0);
    lv_obj_set_style_border_color(container_, lvgl_theme->border_color(), 0);

    /* Layer 1: Top bar - for status icons */
    top_bar_ = lv_obj_create(container_);
    lv_obj_set_size(top_bar_, LV_HOR_RES, LV_SIZE_CONTENT);
    lv_obj_set_style_radius(top_bar_, 0, 0);
    lv_obj_set_style_bg_opa(top_bar_, LV_OPA_50, 0);  // 50% opacity background
    lv_obj_set_style_bg_color(top_bar_, lvgl_theme->background_color(), 0);
    lv_obj_set_style_border_width(top_bar_, 0, 0);
    lv_obj_set_style_pad_all(top_bar_, 0, 0);
    lv_obj_set_style_pad_top(top_bar_, lvgl_theme->spacing(2), 0);
    lv_obj_set_style_pad_bottom(top_bar_, lvgl_theme->spacing(2), 0);
    lv_obj_set_style_pad_left(top_bar_, lvgl_theme->spacing(4), 0);
    lv_obj_set_style_pad_right(top_bar_, lvgl_theme->spacing(4), 0);
    // RLCD-TOPBAR: 顶栏改为绝对定位三段式 —— 左 WiFi / 1/4 处时间 /
    // 1/2 处起温湿度 / 右端图标。flex SPACE_BETWEEN 会把元素推来推去，
    // 无法满足"固定分数位置"的排版要求。
    lv_obj_set_style_layout(top_bar_, LV_LAYOUT_NONE, 0);
    lv_obj_set_scrollbar_mode(top_bar_, LV_SCROLLBAR_MODE_OFF);

    // Left icon
    network_label_ = lv_label_create(top_bar_);
    lv_label_set_text(network_label_, "");
    lv_obj_set_style_text_font(network_label_, icon_font, 0);
    lv_obj_set_style_text_color(network_label_, lvgl_theme->text_color(), 0);
    lv_obj_align(network_label_, LV_ALIGN_LEFT_MID, 0, 0);

    // Right icons container
    lv_obj_t* right_icons = lv_obj_create(top_bar_);
    lv_obj_set_size(right_icons, LV_SIZE_CONTENT, LV_SIZE_CONTENT);
    lv_obj_set_style_bg_opa(right_icons, LV_OPA_TRANSP, 0);
    lv_obj_set_style_border_width(right_icons, 0, 0);
    lv_obj_set_style_pad_all(right_icons, 0, 0);
    lv_obj_set_flex_flow(right_icons, LV_FLEX_FLOW_ROW);
    lv_obj_set_flex_align(right_icons, LV_FLEX_ALIGN_END, LV_FLEX_ALIGN_CENTER,
                          LV_FLEX_ALIGN_CENTER);
    lv_obj_align(right_icons, LV_ALIGN_RIGHT_MID, 0, 0);

    // RLCD-TOPBAR: 室内温湿度独立挂在 top_bar_ 上，定位到屏幕水平 1/2 处
    // （不能挂 right_icons —— 那是右对齐容器，会被推到最右边）
    indoor_icon_ = lv_label_create(top_bar_);
    lv_label_set_text(indoor_icon_, "");
    lv_obj_set_style_text_font(indoor_icon_, icon_font, 0);
    lv_obj_set_style_text_color(indoor_icon_, lvgl_theme->text_color(), 0);
    // RLCD-TOPBAR: 时间在 1/4 处、温湿度占中右，图标自身不显示宽度，
    // 这里预留 -24 偏移给「温度:」更长的文本，避免右侧字幕条被顶出去。
    lv_obj_align(indoor_icon_, LV_ALIGN_LEFT_MID, LV_HOR_RES / 2 + 12, 0);
    indoor_icon_ready_ = false;

    indoor_label_ = lv_label_create(top_bar_);
    lv_label_set_text(indoor_label_, "");
    lv_obj_set_style_text_color(indoor_label_, lvgl_theme->text_color(), 0);
    // 先放在图标右侧占位，首次 SetIndoorText 时按图标实际宽度重新对齐
    lv_obj_align_to(indoor_label_, indoor_icon_, LV_ALIGN_OUT_RIGHT_MID, 4, 0);

    mute_label_ = lv_label_create(right_icons);
    lv_label_set_text(mute_label_, "");
    lv_obj_set_style_text_font(mute_label_, icon_font, 0);
    lv_obj_set_style_text_color(mute_label_, lvgl_theme->text_color(), 0);

    battery_label_ = lv_label_create(right_icons);
    lv_label_set_text(battery_label_, "");
    lv_obj_set_style_text_font(battery_label_, icon_font, 0);
    lv_obj_set_style_text_color(battery_label_, lvgl_theme->text_color(), 0);
    lv_obj_set_style_margin_left(battery_label_, lvgl_theme->spacing(2), 0);

    /* Layer 2: Status bar - for center text labels */
    status_bar_ = lv_obj_create(screen);
    lv_obj_set_size(status_bar_, LV_HOR_RES, LV_SIZE_CONTENT);
    lv_obj_set_style_radius(status_bar_, 0, 0);
    lv_obj_set_style_bg_opa(status_bar_, LV_OPA_TRANSP, 0);  // Transparent background
    lv_obj_set_style_border_width(status_bar_, 0, 0);
    lv_obj_set_style_pad_all(status_bar_, 0, 0);
    lv_obj_set_style_pad_top(status_bar_, lvgl_theme->spacing(2), 0);
    lv_obj_set_style_pad_bottom(status_bar_, lvgl_theme->spacing(2), 0);
    lv_obj_set_scrollbar_mode(status_bar_, LV_SCROLLBAR_MODE_OFF);
    lv_obj_set_style_layout(status_bar_, LV_LAYOUT_NONE, 0);  // Use absolute positioning
    lv_obj_align(status_bar_, LV_ALIGN_TOP_MID, 0, 0);        // Overlap with top_bar_

    notification_label_ = lv_label_create(status_bar_);
    lv_obj_set_width(notification_label_, LV_HOR_RES * 0.8);
    lv_obj_set_style_text_align(notification_label_, LV_TEXT_ALIGN_CENTER, 0);
    lv_obj_set_style_text_color(notification_label_, lvgl_theme->text_color(), 0);
    lv_label_set_text(notification_label_, "");
    lv_obj_align(notification_label_, LV_ALIGN_LEFT_MID, LV_HOR_RES / 4, 0);
    lv_obj_add_flag(notification_label_, LV_OBJ_FLAG_HIDDEN);

    status_label_ = lv_label_create(status_bar_);
    lv_obj_set_width(status_label_, LV_HOR_RES * 0.8);
    lv_label_set_long_mode(status_label_, LV_LABEL_LONG_SCROLL_CIRCULAR);
    lv_obj_set_style_text_align(status_label_, LV_TEXT_ALIGN_CENTER, 0);
    lv_obj_set_style_text_color(status_label_, lvgl_theme->text_color(), 0);
    lv_label_set_text(status_label_, Lang::Strings::INITIALIZING);
    // RLCD-TOPBAR: 原来为给「温度: 23.1° 湿度: 41%」全文字腾地方，
    // 把这里压到 0.24 宽 + 左对齐，结果 "Listening..." 被截断、
    // 跑马灯也跑不起来（提示看起来像消失了）。顶栏已退回纯数字
    // "23.1° 41%"，右侧空间够了，恢复居中原宽度。
    // RLCD-TOPBAR: 时间放屏幕水平 1/6 处（66px），给右侧温湿度让位。
    // 宽度 0.3 -> 1/6 起算约到 186px，不会压到 212px 起的温湿度；
    // 长状态文字（Listening...）靠 SCROLL_CIRCULAR 跑马灯滚动。
    lv_obj_set_width(status_label_, LV_HOR_RES * 0.3);
    lv_obj_set_style_text_align(status_label_, LV_TEXT_ALIGN_LEFT, 0);
    lv_obj_align(status_label_, LV_ALIGN_LEFT_MID, LV_HOR_RES / 6, 0);

    /* Content - Chat area */
    content_ = lv_obj_create(container_);
    lv_obj_set_style_radius(content_, 0, 0);
    lv_obj_set_width(content_, LV_HOR_RES);
    lv_obj_set_flex_grow(content_, 1);
    lv_obj_set_style_pad_all(content_, lvgl_theme->spacing(4), 0);
    lv_obj_set_style_border_width(content_, 0, 0);
    lv_obj_set_style_bg_color(content_, lvgl_theme->chat_background_color(),
                              0);  // Background for chat area

    // Enable scrolling for chat content
    lv_obj_set_scrollbar_mode(content_, LV_SCROLLBAR_MODE_OFF);
    lv_obj_set_scroll_dir(content_, LV_DIR_VER);

    // Create a flex container for chat messages
    lv_obj_set_flex_flow(content_, LV_FLEX_FLOW_COLUMN);
    lv_obj_set_flex_align(content_, LV_FLEX_ALIGN_START, LV_FLEX_ALIGN_START, LV_FLEX_ALIGN_START);
    lv_obj_set_style_pad_row(content_, lvgl_theme->spacing(4), 0);  // Space between messages

    // We'll create chat messages dynamically in SetChatMessage
    chat_message_label_ = nullptr;

    low_battery_popup_ = lv_obj_create(screen);
    lv_obj_set_scrollbar_mode(low_battery_popup_, LV_SCROLLBAR_MODE_OFF);
    lv_obj_set_size(low_battery_popup_, LV_HOR_RES * 0.9, text_font->line_height * 2);
    lv_obj_align(low_battery_popup_, LV_ALIGN_BOTTOM_MID, 0, -lvgl_theme->spacing(4));
    lv_obj_set_style_bg_color(low_battery_popup_, lvgl_theme->low_battery_color(), 0);
    lv_obj_set_style_radius(low_battery_popup_, lvgl_theme->spacing(4), 0);
    low_battery_label_ = lv_label_create(low_battery_popup_);
    lv_label_set_text(low_battery_label_, Lang::Strings::BATTERY_NEED_CHARGE);
    lv_obj_set_style_text_color(low_battery_label_, lv_color_white(), 0);
    lv_obj_center(low_battery_label_);
    lv_obj_add_flag(low_battery_popup_, LV_OBJ_FLAG_HIDDEN);

    emoji_image_ = lv_img_create(screen);
    lv_obj_align(emoji_image_, LV_ALIGN_TOP_MID, 0,
                 text_font->line_height + lvgl_theme->spacing(8));
    lv_obj_add_flag(emoji_image_, LV_OBJ_FLAG_HIDDEN);

    /* RLCD-FIX: emoji_label_ 已建在 bottom_bar_ 最左侧（见上方），
     * 这里不再创建屏幕居中的第二个标签，否则表情会浮在主区中央。 */
}
#if CONFIG_IDF_TARGET_ESP32P4
#define MAX_MESSAGES 40
#else
#define MAX_MESSAGES 20
#endif
void LcdDisplay::SetChatMessage(const char* role, const char* content) {
    if (!setup_ui_called_) {
        ESP_LOGW(TAG, "SetChatMessage('%s', '%s') called before SetupUI() - message will be lost!",
                 role, content);
    }
    DisplayLockGuard lock(this);
    if (!lock) {
        ESP_LOGE(TAG, "display lock timeout, skip update");
        return;
    }
    if (content_ == nullptr) {
        if (setup_ui_called_) {
            ESP_LOGW(TAG,
                     "SetChatMessage('%s', '%s') failed: content_ is nullptr (SetupUI() was called "
                     "but container not created)",
                     role, content);
        }
        return;
    }

    // Check if message count exceeds limit
    uint32_t child_count = lv_obj_get_child_cnt(content_);
    if (child_count >= MAX_MESSAGES) {
        // Delete the oldest message (first child object)
        lv_obj_t* first_child = lv_obj_get_child(content_, 0);
        if (first_child != nullptr) {
            lv_obj_del(first_child);
            // Refresh child count after deletion
            child_count = lv_obj_get_child_cnt(content_);
        }
        // Scroll to the last message immediately (get last_child after deletion)
        if (child_count > 0) {
            lv_obj_t* last_child = lv_obj_get_child(content_, child_count - 1);
            if (last_child != nullptr && lv_obj_is_valid(last_child)) {
                lv_obj_scroll_to_view_recursive(last_child, LV_ANIM_OFF);
            }
        }
    }

    // Collapse system messages (if it's a system message, check if the last message is also a
    // system message)
    if (strcmp(role, "system") == 0) {
        // Refresh child count to get accurate count after potential deletion above
        child_count = lv_obj_get_child_cnt(content_);
        if (child_count > 0) {
            // Get the last message container
            lv_obj_t* last_container = lv_obj_get_child(content_, child_count - 1);
            if (last_container != nullptr && lv_obj_is_valid(last_container) &&
                lv_obj_get_child_cnt(last_container) > 0) {
                // Get the bubble inside the container
                lv_obj_t* last_bubble = lv_obj_get_child(last_container, 0);
                if (last_bubble != nullptr && lv_obj_is_valid(last_bubble)) {
                    // Check if bubble type is system message
                    void* bubble_type_ptr = lv_obj_get_user_data(last_bubble);
                    if (bubble_type_ptr != nullptr &&
                        strcmp((const char*)bubble_type_ptr, "system") == 0) {
                        // If the last message is also a system message, delete it
                        lv_obj_del(last_container);
                    }
                }
            }
        }
    } else {
        // Hide the centered AI logo
        lv_obj_add_flag(emoji_label_, LV_OBJ_FLAG_HIDDEN);
    }

    // Avoid empty message boxes
    if (strlen(content) == 0) {
        return;
    }

    auto lvgl_theme = static_cast<LvglTheme*>(current_theme_);

    // Create a message bubble
    lv_obj_t* msg_bubble = lv_obj_create(content_);
    lv_obj_set_style_radius(msg_bubble, 8, 0);
    lv_obj_set_scrollbar_mode(msg_bubble, LV_SCROLLBAR_MODE_OFF);
    lv_obj_set_style_border_width(msg_bubble, 0, 0);
    lv_obj_set_style_pad_all(msg_bubble, lvgl_theme->spacing(4), 0);

    // Create the message text
    lv_obj_t* msg_text = lv_label_create(msg_bubble);
    lv_label_set_text(msg_text, content);

    // Calculate bubble width constraints
    lv_coord_t max_width = LV_HOR_RES * 85 / 100 - 16;  // 85% of screen width
    lv_coord_t min_width = 20;

    // Let LVGL calculate the natural text width first
    lv_obj_set_width(msg_text, LV_SIZE_CONTENT);
    lv_obj_update_layout(msg_text);
    lv_coord_t text_width = lv_obj_get_width(msg_text);

    // Ensure text width is not less than minimum width
    if (text_width < min_width) {
        text_width = min_width;
    }

    // Constrain to max width
    lv_coord_t bubble_width = (text_width < max_width) ? text_width : max_width;

    // Set message text width
    lv_obj_set_width(msg_text, bubble_width);
    lv_label_set_long_mode(msg_text, LV_LABEL_LONG_WRAP);

    // Set bubble width
    lv_obj_set_width(msg_bubble, bubble_width);
    lv_obj_set_height(msg_bubble, LV_SIZE_CONTENT);

    // Set alignment and style based on message role
    if (strcmp(role, "user") == 0) {
        // User messages are right-aligned with green background
        lv_obj_set_style_bg_color(msg_bubble, lvgl_theme->user_bubble_color(), 0);
        lv_obj_set_style_bg_opa(msg_bubble, LV_OPA_70, 0);
        // Set text color for contrast
        lv_obj_set_style_text_color(msg_text, lvgl_theme->text_color(), 0);

        // Set custom attribute to mark bubble type
        lv_obj_set_user_data(msg_bubble, (void*)"user");

        // Set appropriate width for content
        lv_obj_set_width(msg_bubble, LV_SIZE_CONTENT);
        lv_obj_set_height(msg_bubble, LV_SIZE_CONTENT);

        // Don't grow
        lv_obj_set_style_flex_grow(msg_bubble, 0, 0);
    } else if (strcmp(role, "assistant") == 0) {
        // Assistant messages are left-aligned with white background
        lv_obj_set_style_bg_color(msg_bubble, lvgl_theme->assistant_bubble_color(), 0);
        lv_obj_set_style_bg_opa(msg_bubble, LV_OPA_70, 0);
        // Set text color for contrast
        lv_obj_set_style_text_color(msg_text, lvgl_theme->text_color(), 0);

        // Set custom attribute to mark bubble type
        lv_obj_set_user_data(msg_bubble, (void*)"assistant");

        // Set appropriate width for content
        lv_obj_set_width(msg_bubble, LV_SIZE_CONTENT);
        lv_obj_set_height(msg_bubble, LV_SIZE_CONTENT);

        // Don't grow
        lv_obj_set_style_flex_grow(msg_bubble, 0, 0);
    } else if (strcmp(role, "system") == 0) {
        // System messages are center-aligned with light gray background
        lv_obj_set_style_bg_color(msg_bubble, lvgl_theme->system_bubble_color(), 0);
        lv_obj_set_style_bg_opa(msg_bubble, LV_OPA_70, 0);
        // Set text color for contrast
        lv_obj_set_style_text_color(msg_text, lvgl_theme->system_text_color(), 0);

        // Set custom attribute to mark bubble type
        lv_obj_set_user_data(msg_bubble, (void*)"system");

        // Set appropriate width for content
        lv_obj_set_width(msg_bubble, LV_SIZE_CONTENT);
        lv_obj_set_height(msg_bubble, LV_SIZE_CONTENT);

        // Don't grow
        lv_obj_set_style_flex_grow(msg_bubble, 0, 0);
    }

    // Create a full-width container for user messages to ensure right alignment
    if (strcmp(role, "user") == 0) {
        // Create a full-width container
        lv_obj_t* container = lv_obj_create(content_);
        lv_obj_set_width(container, LV_HOR_RES);
        lv_obj_set_height(container, LV_SIZE_CONTENT);

        // Make container transparent and borderless
        lv_obj_set_style_bg_opa(container, LV_OPA_TRANSP, 0);
        lv_obj_set_style_border_width(container, 0, 0);
        lv_obj_set_style_pad_all(container, 0, 0);

        // Move the message bubble into this container
        lv_obj_set_parent(msg_bubble, container);

        // Right align the bubble in the container
        lv_obj_align(msg_bubble, LV_ALIGN_RIGHT_MID, -25, 0);

        // Auto-scroll to this container
        lv_obj_scroll_to_view_recursive(container, LV_ANIM_ON);
    } else if (strcmp(role, "system") == 0) {
        // Create full-width container for system messages to ensure center alignment
        lv_obj_t* container = lv_obj_create(content_);
        lv_obj_set_width(container, LV_HOR_RES);
        lv_obj_set_height(container, LV_SIZE_CONTENT);

        lv_obj_set_style_bg_opa(container, LV_OPA_TRANSP, 0);
        lv_obj_set_style_border_width(container, 0, 0);
        lv_obj_set_style_pad_all(container, 0, 0);

        lv_obj_set_parent(msg_bubble, container);
        lv_obj_align(msg_bubble, LV_ALIGN_CENTER, 0, 0);
        lv_obj_scroll_to_view_recursive(container, LV_ANIM_ON);
    } else {
        // For assistant messages
        // Left align assistant messages
        lv_obj_align(msg_bubble, LV_ALIGN_LEFT_MID, 0, 0);

        // Auto-scroll to the message bubble
        lv_obj_scroll_to_view_recursive(msg_bubble, LV_ANIM_ON);
    }

    // Store reference to the latest message label
    chat_message_label_ = msg_text;
}

void LcdDisplay::SetPreviewImage(std::unique_ptr<LvglImage> image) {
    DisplayLockGuard lock(this);
    if (!lock) {
        ESP_LOGE(TAG, "display lock timeout, skip update");
        return;
    }
    if (content_ == nullptr) {
        return;
    }

    if (image == nullptr) {
        return;
    }

    auto lvgl_theme = static_cast<LvglTheme*>(current_theme_);
    // Create a message bubble for image preview
    lv_obj_t* img_bubble = lv_obj_create(content_);
    lv_obj_set_style_radius(img_bubble, 8, 0);
    lv_obj_set_scrollbar_mode(img_bubble, LV_SCROLLBAR_MODE_OFF);
    lv_obj_set_style_border_width(img_bubble, 0, 0);
    lv_obj_set_style_pad_all(img_bubble, lvgl_theme->spacing(4), 0);

    // Set image bubble background color (similar to system message)
    lv_obj_set_style_bg_color(img_bubble, lvgl_theme->assistant_bubble_color(), 0);
    lv_obj_set_style_bg_opa(img_bubble, LV_OPA_70, 0);

    // Set custom attribute to mark bubble type
    lv_obj_set_user_data(img_bubble, (void*)"image");

    // Create the image object inside the bubble
    lv_obj_t* preview_image = lv_image_create(img_bubble);

    // Calculate appropriate size for the image
    lv_coord_t max_width = LV_HOR_RES * 70 / 100;   // 70% of screen width
    lv_coord_t max_height = LV_VER_RES * 50 / 100;  // 50% of screen height

    // Calculate zoom factor to fit within maximum dimensions
    auto img_dsc = image->image_dsc();
    lv_coord_t img_width = img_dsc->header.w;
    lv_coord_t img_height = img_dsc->header.h;
    if (img_width == 0 || img_height == 0) {
        img_width = max_width;
        img_height = max_height;
        ESP_LOGW(TAG, "Invalid image dimensions: %ld x %ld, using default dimensions: %ld x %ld",
                 img_width, img_height, max_width, max_height);
    }

    lv_coord_t zoom_w = (max_width * 256) / img_width;
    lv_coord_t zoom_h = (max_height * 256) / img_height;
    lv_coord_t zoom = (zoom_w < zoom_h) ? zoom_w : zoom_h;

    // Ensure zoom doesn't exceed 256 (100%)
    if (zoom > 256)
        zoom = 256;

    // Set image properties
    lv_image_set_src(preview_image, img_dsc);
    lv_image_set_scale(preview_image, zoom);

    // Add event handler to clean up LvglImage when image is deleted
    // We need to transfer ownership of the unique_ptr to the event callback
    LvglImage* raw_image = image.release();  // Release ownership of smart pointer
    lv_obj_add_event_cb(
        preview_image,
        [](lv_event_t* e) {
            LvglImage* img = (LvglImage*)lv_event_get_user_data(e);
            if (img != nullptr) {
                delete img;  // Properly release memory by deleting LvglImage object
            }
        },
        LV_EVENT_DELETE, (void*)raw_image);

    // Calculate actual scaled image dimensions
    lv_coord_t scaled_width = (img_width * zoom) / 256;
    lv_coord_t scaled_height = (img_height * zoom) / 256;

    // Set bubble size to be 16 pixels larger than the image (8 pixels on each side)
    lv_obj_set_width(img_bubble, scaled_width + 16);
    lv_obj_set_height(img_bubble, scaled_height + 16);

    // Don't grow in flex layout
    lv_obj_set_style_flex_grow(img_bubble, 0, 0);

    // Center the image within the bubble
    lv_obj_center(preview_image);

    // Left align the image bubble like assistant messages
    lv_obj_align(img_bubble, LV_ALIGN_LEFT_MID, 0, 0);

    // Auto-scroll to the image bubble
    lv_obj_scroll_to_view_recursive(img_bubble, LV_ANIM_ON);
}

void LcdDisplay::RemoveChatMessage(const char* role, const char* content) {
    DisplayLockGuard lock(this);
    if (!lock) {
        ESP_LOGE(TAG, "display lock timeout, skip update");
        return;
    }
    if (content_ == nullptr || role == nullptr || content == nullptr) {
        return;
    }
    for (uint32_t i = 0; i < lv_obj_get_child_cnt(content_); ++i) {
        auto container = lv_obj_get_child(content_, i);
        auto bubble = container;
        auto bubble_role = static_cast<const char*>(lv_obj_get_user_data(bubble));
        if (bubble_role == nullptr && lv_obj_get_child_cnt(bubble) > 0) {
            bubble = lv_obj_get_child(bubble, 0);
            bubble_role = static_cast<const char*>(lv_obj_get_user_data(bubble));
        }
        if (bubble_role == nullptr || strcmp(bubble_role, role) != 0 ||
            lv_obj_get_child_cnt(bubble) == 0) {
            continue;
        }
        auto label = lv_obj_get_child(bubble, 0);
        if (strcmp(lv_label_get_text(label), content) != 0) {
            continue;
        }
        if (chat_message_label_ == label) {
            chat_message_label_ = nullptr;
        }
        lv_obj_del(container);
        if (lv_obj_get_child_cnt(content_) == 0) {
            ShowEmotion();
        }
        return;
    }
}

void LcdDisplay::ClearChatMessages() {
    DisplayLockGuard lock(this);
    if (!lock) {
        ESP_LOGE(TAG, "display lock timeout, skip update");
        return;
    }
    if (content_ == nullptr) {
        return;
    }

    // Use lv_obj_clean to delete all children of content_ (chat message bubbles)
    lv_obj_clean(content_);

    // Reset chat_message_label_ as it has been deleted
    chat_message_label_ = nullptr;

    ShowEmotion();

    ESP_LOGI(TAG, "Chat messages cleared");
}
#else
void LcdDisplay::SetupUI() {
    // Prevent duplicate calls - if already called, return early
    if (setup_ui_called_) {
        ESP_LOGW(TAG, "SetupUI() called multiple times, skipping duplicate call");
        return;
    }

    Display::SetupUI();  // Mark SetupUI as called
    DisplayLockGuard lock(this);
    if (!lock) {
        ESP_LOGE(TAG, "display lock timeout, skip update");
        return;
    }
    LvglTheme* lvgl_theme = static_cast<LvglTheme*>(current_theme_);
    auto text_font = lvgl_theme->text_font()->font();
    auto icon_font = lvgl_theme->icon_font()->font();
    auto large_icon_font = lvgl_theme->large_icon_font()->font();

    auto screen = lv_screen_active();
    lv_obj_set_style_text_font(screen, text_font, 0);
    lv_obj_set_style_text_color(screen, lvgl_theme->text_color(), 0);
    lv_obj_set_style_bg_color(screen, lvgl_theme->background_color(), 0);

    /* Container - used as background */
    container_ = lv_obj_create(screen);
    lv_obj_set_size(container_, LV_HOR_RES, LV_VER_RES);
    lv_obj_set_style_radius(container_, 0, 0);
    lv_obj_set_style_pad_all(container_, 0, 0);
    lv_obj_set_style_border_width(container_, 0, 0);
    lv_obj_set_style_bg_color(container_, lvgl_theme->background_color(), 0);
    lv_obj_set_style_border_color(container_, lvgl_theme->border_color(), 0);

    /* Bottom layer: emoji_box_ - centered display */
    emoji_box_ = lv_obj_create(screen);
    lv_obj_set_size(emoji_box_, LV_SIZE_CONTENT, LV_SIZE_CONTENT);
    lv_obj_set_style_bg_opa(emoji_box_, LV_OPA_TRANSP, 0);
    lv_obj_set_style_pad_all(emoji_box_, 0, 0);
    lv_obj_set_style_border_width(emoji_box_, 0, 0);
    lv_obj_align(emoji_box_, LV_ALIGN_CENTER, 0, 0);

    emoji_label_ = lv_label_create(emoji_box_);
    lv_obj_set_style_text_font(emoji_label_, large_icon_font, 0);
    lv_obj_set_style_text_color(emoji_label_, lvgl_theme->text_color(), 0);
    lv_label_set_text(emoji_label_, MATERIAL_SYMBOLS_ROBOT_2);

    emoji_image_ = lv_img_create(emoji_box_);
    lv_obj_center(emoji_image_);
    lv_obj_add_flag(emoji_image_, LV_OBJ_FLAG_HIDDEN);

    /* Middle layer: preview_image_ - centered display */
    preview_image_ = lv_image_create(screen);
    lv_obj_set_size(preview_image_, width_ / 2, height_ / 2);
    lv_obj_align(preview_image_, LV_ALIGN_CENTER, 0, 0);
    lv_obj_add_flag(preview_image_, LV_OBJ_FLAG_HIDDEN);

    /* Layer 1: Top bar - for status icons */
    top_bar_ = lv_obj_create(screen);
    lv_obj_set_size(top_bar_, LV_HOR_RES, LV_SIZE_CONTENT);
    lv_obj_set_style_radius(top_bar_, 0, 0);
    lv_obj_set_style_bg_opa(top_bar_, LV_OPA_50, 0);  // 50% opacity background
    lv_obj_set_style_bg_color(top_bar_, lvgl_theme->background_color(), 0);
    lv_obj_set_style_border_width(top_bar_, 0, 0);
    lv_obj_set_style_pad_all(top_bar_, 0, 0);
    lv_obj_set_style_pad_top(top_bar_, lvgl_theme->spacing(2), 0);
    lv_obj_set_style_pad_bottom(top_bar_, lvgl_theme->spacing(2), 0);
    lv_obj_set_style_pad_left(top_bar_, lvgl_theme->spacing(4), 0);
    lv_obj_set_style_pad_right(top_bar_, lvgl_theme->spacing(4), 0);
    // RLCD-TOPBAR: 顶栏改为绝对定位三段式 —— 左 WiFi / 1/4 处时间 /
    // 1/2 处起温湿度 / 右端图标。flex SPACE_BETWEEN 会把元素推来推去，
    // 无法满足"固定分数位置"的排版要求。
    lv_obj_set_style_layout(top_bar_, LV_LAYOUT_NONE, 0);
    lv_obj_set_scrollbar_mode(top_bar_, LV_SCROLLBAR_MODE_OFF);
    lv_obj_align(top_bar_, LV_ALIGN_TOP_MID, 0, 0);

    // Left icon
    network_label_ = lv_label_create(top_bar_);
    lv_label_set_text(network_label_, "");
    lv_obj_set_style_text_font(network_label_, icon_font, 0);
    lv_obj_set_style_text_color(network_label_, lvgl_theme->text_color(), 0);
    lv_obj_align(network_label_, LV_ALIGN_LEFT_MID, 0, 0);

    // RLCD-TOPBAR2: 蓝牙图标紧贴 wifi 右侧。板子 CONFIG_BT_ENABLED 未开，
    // 所以这里不做真实状态轮询，默认置空；需要时由 SetBluetoothIcon 填。
    bluetooth_label_ = lv_label_create(top_bar_);
    lv_label_set_text(bluetooth_label_, "");
    lv_obj_set_style_text_font(bluetooth_label_, icon_font, 0);
    lv_obj_set_style_text_color(bluetooth_label_, lvgl_theme->text_color(), 0);
    lv_obj_align_to(bluetooth_label_, network_label_, LV_ALIGN_OUT_RIGHT_MID, 4, 0);

    // Right icons container
    lv_obj_t* right_icons = lv_obj_create(top_bar_);
    lv_obj_set_size(right_icons, LV_SIZE_CONTENT, LV_SIZE_CONTENT);
    lv_obj_set_style_bg_opa(right_icons, LV_OPA_TRANSP, 0);
    lv_obj_set_style_border_width(right_icons, 0, 0);
    lv_obj_set_style_pad_all(right_icons, 0, 0);
    lv_obj_set_flex_flow(right_icons, LV_FLEX_FLOW_ROW);
    lv_obj_set_flex_align(right_icons, LV_FLEX_ALIGN_END, LV_FLEX_ALIGN_CENTER,
                          LV_FLEX_ALIGN_CENTER);
    lv_obj_align(right_icons, LV_ALIGN_RIGHT_MID, 0, 0);

    // RLCD-TOPBAR: 室内温湿度独立挂在 top_bar_ 上，定位到屏幕水平 1/2 处
    // （不能挂 right_icons —— 那是右对齐容器，会被推到最右边）
    indoor_icon_ = lv_label_create(top_bar_);
    lv_label_set_text(indoor_icon_, "");
    lv_obj_set_style_text_font(indoor_icon_, icon_font, 0);
    lv_obj_set_style_text_color(indoor_icon_, lvgl_theme->text_color(), 0);
    // RLCD-TOPBAR: 图标不再使用（文字自带「温:」「湿:」），
    // 保留控件但置空，避免后续代码判空。
    lv_obj_align(indoor_icon_, LV_ALIGN_LEFT_MID, LV_HOR_RES / 2, 0);
    indoor_icon_ready_ = false;

    indoor_label_ = lv_label_create(top_bar_);
    lv_label_set_text(indoor_label_, "");
    lv_obj_set_style_text_color(indoor_label_, lvgl_theme->text_color(), 0);
    // 先放在图标右侧占位，首次 SetIndoorText 时按图标实际宽度重新对齐
    lv_obj_align_to(indoor_label_, indoor_icon_, LV_ALIGN_OUT_RIGHT_MID, 4, 0);

    // RLCD-TOPBAR2: 音量图标放在电量左边。flex 行内顺序即显示顺序：
    // volume → mute → battery，所以 volume 必须在 battery 之前创建。
    // 显示的是 AudioCodec::output_volume() 映射的档位，静音(0) 用 VOLUME_OFF。
    volume_label_ = lv_label_create(right_icons);
    lv_label_set_text(volume_label_, "");
    lv_obj_set_style_text_font(volume_label_, icon_font, 0);
    lv_obj_set_style_text_color(volume_label_, lvgl_theme->text_color(), 0);

    mute_label_ = lv_label_create(right_icons);
    lv_label_set_text(mute_label_, "");
    lv_obj_set_style_text_font(mute_label_, icon_font, 0);
    lv_obj_set_style_text_color(mute_label_, lvgl_theme->text_color(), 0);

    battery_label_ = lv_label_create(right_icons);
    lv_label_set_text(battery_label_, "");
    lv_obj_set_style_text_font(battery_label_, icon_font, 0);
    lv_obj_set_style_text_color(battery_label_, lvgl_theme->text_color(), 0);
    lv_obj_set_style_margin_left(battery_label_, lvgl_theme->spacing(2), 0);

    /* Layer 2: Status bar - for center text labels */
    status_bar_ = lv_obj_create(screen);
    lv_obj_set_size(status_bar_, LV_HOR_RES, LV_SIZE_CONTENT);
    lv_obj_set_style_radius(status_bar_, 0, 0);
    lv_obj_set_style_bg_opa(status_bar_, LV_OPA_TRANSP, 0);  // Transparent background
    lv_obj_set_style_border_width(status_bar_, 0, 0);
    lv_obj_set_style_pad_all(status_bar_, 0, 0);
    lv_obj_set_style_pad_top(status_bar_, lvgl_theme->spacing(2), 0);
    lv_obj_set_style_pad_bottom(status_bar_, lvgl_theme->spacing(2), 0);
    lv_obj_set_scrollbar_mode(status_bar_, LV_SCROLLBAR_MODE_OFF);
    lv_obj_set_style_layout(status_bar_, LV_LAYOUT_NONE, 0);  // Use absolute positioning
    lv_obj_align(status_bar_, LV_ALIGN_TOP_MID, 0, 0);        // Overlap with top_bar_

    notification_label_ = lv_label_create(status_bar_);
    lv_obj_set_width(notification_label_, LV_HOR_RES * 0.75);
    lv_obj_set_style_text_align(notification_label_, LV_TEXT_ALIGN_CENTER, 0);
    lv_obj_set_style_text_color(notification_label_, lvgl_theme->text_color(), 0);
    lv_label_set_text(notification_label_, "");
    lv_obj_align(notification_label_, LV_ALIGN_LEFT_MID, LV_HOR_RES / 4, 0);
    lv_obj_add_flag(notification_label_, LV_OBJ_FLAG_HIDDEN);

    status_label_ = lv_label_create(status_bar_);
    lv_obj_set_width(status_label_, LV_HOR_RES * 0.75);
    lv_label_set_long_mode(status_label_, LV_LABEL_LONG_SCROLL_CIRCULAR);
    lv_obj_set_style_text_align(status_label_, LV_TEXT_ALIGN_CENTER, 0);
    lv_obj_set_style_text_color(status_label_, lvgl_theme->text_color(), 0);
    lv_label_set_text(status_label_, Lang::Strings::INITIALIZING);
    // RLCD-TOPBAR: 恢复居中原宽度，让 "Listening..." 完整显示。
    // RLCD-TOPBAR: 时间放屏幕水平 1/6 处，规则同上。
    lv_obj_set_width(status_label_, LV_HOR_RES * 0.3);
    lv_obj_set_style_text_align(status_label_, LV_TEXT_ALIGN_LEFT, 0);
    lv_obj_align(status_label_, LV_ALIGN_LEFT_MID, LV_HOR_RES / 6, 0);

#if CONFIG_USE_MULTILINE_CHAT_MESSAGE
    /* RLCD-FIX: 位图主区与字幕栏共处一屏，字幕必须是固定高度的单行条，
     * 否则换行后 bottom_bar_ 向上生长会盖住主区位图，且退出会话后残留白底。
     * 高度取两行字高，给表情图标留出垂直空间。 */
    bottom_bar_ = lv_obj_create(screen);
    lv_obj_set_width(bottom_bar_, LV_HOR_RES);
    // RLCD-FIX6: 47px 装不下两行 20px/28 行高字，改回单行循环滚动（放弃两行）。
    lv_obj_set_height(bottom_bar_, 47);
    lv_obj_set_style_radius(bottom_bar_, 0, 0);
    lv_obj_set_style_bg_color(bottom_bar_, lvgl_theme->background_color(), 0);
    lv_obj_set_style_bg_opa(bottom_bar_, LV_OPA_50, 0);
    lv_obj_set_style_text_color(bottom_bar_, lvgl_theme->text_color(), 0);
    lv_obj_set_style_pad_all(bottom_bar_, 0, 0);
    lv_obj_set_style_border_width(bottom_bar_, 0, 0);
    lv_obj_set_scrollbar_mode(bottom_bar_, LV_SCROLLBAR_MODE_OFF);
    lv_obj_set_style_layout(bottom_bar_, LV_LAYOUT_FLEX, 0);
    lv_obj_set_flex_flow(bottom_bar_, LV_FLEX_FLOW_ROW);
    // RLCD-FIX4: 纵向改为 END（贴底），字向上溢出而不是上下均分被削顶。
    lv_obj_set_flex_align(bottom_bar_, LV_FLEX_ALIGN_START, LV_FLEX_ALIGN_END,
                          LV_FLEX_ALIGN_END);
    lv_obj_set_style_pad_column(bottom_bar_, lvgl_theme->spacing(2), 0);
    lv_obj_align(bottom_bar_, LV_ALIGN_BOTTOM_MID, 0, 0);
    // RLCD-FIX5: 字幕栏必须置顶且不裁子对象。LVGL9 顶层对象默认裁切，
    // 两行字向上溢出时会被条上沿切掉首行顶部，看起来就像被位图挡住。
    lv_obj_add_flag(bottom_bar_, LV_OBJ_FLAG_OVERFLOW_VISIBLE);
    lv_obj_move_foreground(bottom_bar_);

    /* RLCD-FIX: 表情图标放到字幕栏最左侧，不再占据屏幕中央 */
    emoji_label_ = lv_label_create(bottom_bar_);
    // RLCD-FIX2: 46px 条高内放不下 30px 图标字体（行高会撑爆），
    // 用 text_font 让表情与字幕同高，图标顶部也不会被裁。
    lv_obj_set_style_text_font(emoji_label_, text_font, 0);
    lv_obj_set_style_text_color(emoji_label_, lvgl_theme->text_color(), 0);
    lv_label_set_text(emoji_label_, MATERIAL_SYMBOLS_ROBOT_2);
    lv_obj_add_flag(emoji_label_, LV_OBJ_FLAG_HIDDEN);  // 有内容时才显示

    /* chat_message_label_ 单行跑马灯 */
    chat_message_label_ = lv_label_create(bottom_bar_);
    lv_label_set_text(chat_message_label_, "");
    lv_obj_set_width(chat_message_label_, LV_HOR_RES);
    // RLCD-ROLL3: 用户最终决定回到单行跑马灯，且不按文本长度算，
    // 每个句子固定滚 4 秒（4000ms）。速度 = 文本宽 / 4s，长句快、短句慢，
    // 但"这行字能看多久"是可预期的。
    lv_label_set_long_mode(chat_message_label_, LV_LABEL_LONG_SCROLL_CIRCULAR);
    lv_obj_set_style_anim_duration(chat_message_label_, 4000, LV_PART_MAIN);
    lv_obj_set_style_text_align(chat_message_label_, LV_TEXT_ALIGN_LEFT, 0);
    lv_obj_set_style_text_color(chat_message_label_, lvgl_theme->text_color(), 0);
    // RLCD-FIX3: 20px 字体 line_height=28，flex 居中后上下各留 9px，视觉重心偏下。
    // 行距压 0 + 条内 padding 0，让字形紧凑贴住条中线，字幕不再被位图压住一条。
    lv_obj_set_style_pad_ver(chat_message_label_, 0, 0);

    /* RLCD-NEWS: 新闻标签，与字幕二选一显示。同一 flex 行内，宽度一致，
     * 因此任何一个显示时都占满整条，绝不会叠在另一个上面。 */
    // RLCD-NEWS-MARQUEE: 关键结构变化 —— 原来 news_label_ 直接在 flex 行里，
    // flex 布局会把它的 x 强行排到"行起点"，我们再 set_x 平移会被
    // 下一次 flex 重排覆盖回去，表现就是"文字不动、只换内容"。
    // 所以外面套一层固定宽度的容器 news_clip_（不参与平移），
    // 里面 news_label_ 宽度按文本自身宽走，用 x 偏移在容器里滑动。
    news_clip_ = lv_obj_create(bottom_bar_);
    // RLCD-NEWS-FULLW: 铺满屏宽。底栏 pad_all=0，不需要再减任何边距，
    // 之前留的 spacing(8)+24 会在右侧露出一条空白。
    lv_obj_set_width(news_clip_, LV_HOR_RES);
    lv_obj_set_height(news_clip_, LV_PCT(100));
    lv_obj_set_style_pad_all(news_clip_, 0, 0);
    lv_obj_set_style_border_width(news_clip_, 0, 0);
    lv_obj_set_style_radius(news_clip_, 0, 0);
    lv_obj_set_style_bg_opa(news_clip_, LV_OPA_TRANSP, 0);
    lv_obj_set_scrollbar_mode(news_clip_, LV_SCROLLBAR_MODE_OFF);
    lv_obj_set_style_clip_corner(news_clip_, true, 0);
    lv_obj_clear_flag(news_clip_, LV_OBJ_FLAG_SCROLLABLE);
    lv_obj_add_flag(news_clip_, LV_OBJ_FLAG_HIDDEN);

    news_label_ = lv_label_create(news_clip_);
    lv_label_set_text(news_label_, "");
    // RLCD-NEWS-TIMER: 与对话字幕完全一致的机制 —— 用 LVGL 自带的
    // SCROLL_CIRCULAR 滚，不再自己 set_x。宽度占满容器，
    // 语义就是"这一栏里的文字超出就滚"。
    // RLCD-NEWS-WIDTH: 必须 LV_SIZE_CONTENT —— 宽度等于文本自身宽。
    // 之前是 LV_PCT(100)（=376），超过部分被 label 自己裁掉，
    // 再叠加 translate_x 平移，结果是"句头从屏幕中间某个位置冒出来"。
    // 宽度=文本宽后，label 框和文字一样长，平移才是整体平移。
    lv_obj_set_width(news_label_, LV_SIZE_CONTENT);
    lv_obj_align(news_label_, LV_ALIGN_LEFT_MID, 0, 0);
    lv_label_set_long_mode(news_label_, LV_LABEL_LONG_CLIP);
    lv_obj_set_style_text_align(news_label_, LV_TEXT_ALIGN_LEFT, 0);
    lv_obj_set_style_text_color(news_label_, lvgl_theme->text_color(), 0);
    lv_obj_set_style_pad_ver(news_label_, 0, 0);
    // 跑马灯：延迟 1s 后循环滚动，短文本不滚动
    static lv_anim_t sub_a;
    lv_anim_init(&sub_a);
    lv_anim_set_delay(&sub_a, 1000);
    lv_anim_set_repeat_count(&sub_a, LV_ANIM_REPEAT_INFINITE);
    lv_obj_set_style_anim(chat_message_label_, &sub_a, LV_PART_MAIN);
    // RLCD-ROLL-SPEED: 不再用 lv_anim_speed_clamped —— 它的 API 把速度按
    // (speed+5)/10 压缩成 0..1023 的"10px/s 单位"，<10 的输入会被压成 0，
    // 随后 lv_anim_resolve_speed 里 (d*100)/0 直接除零重启。
    // 改成"每屏宽 10 秒"：屏宽 400px => 40ms/px，时长在 SetNewsText /
    // SetChatMessage 里按实际文本宽度实时算（见 UpdateScrollDuration）。
    lv_obj_set_style_anim_duration(chat_message_label_, 4000, LV_PART_MAIN);

    static lv_anim_t sub_news_a;
    lv_anim_init(&sub_news_a);
    lv_anim_set_delay(&sub_news_a, 1000);
    lv_anim_set_repeat_count(&sub_news_a, LV_ANIM_REPEAT_INFINITE);
    lv_obj_set_style_anim(news_label_, &sub_news_a, LV_PART_MAIN);
    lv_obj_set_style_anim_duration(news_label_, 4000, LV_PART_MAIN);  // 见上，按文本宽动态重算

    lv_obj_add_flag(bottom_bar_, LV_OBJ_FLAG_HIDDEN);  // Hide until there is content
#else
    /* Top layer: Bottom bar - fixed height at bottom */
    bottom_bar_ = lv_obj_create(screen);
    lv_obj_set_size(bottom_bar_, LV_HOR_RES, text_font->line_height + lvgl_theme->spacing(8));
    lv_obj_set_style_radius(bottom_bar_, 0, 0);
    lv_obj_set_style_bg_color(bottom_bar_, lvgl_theme->background_color(), 0);
    lv_obj_set_style_text_color(bottom_bar_, lvgl_theme->text_color(), 0);
    lv_obj_set_style_pad_all(bottom_bar_, 0, 0);
    lv_obj_set_style_pad_left(bottom_bar_, lvgl_theme->spacing(4), 0);
    lv_obj_set_style_pad_right(bottom_bar_, lvgl_theme->spacing(4), 0);
    lv_obj_set_style_border_width(bottom_bar_, 0, 0);
    lv_obj_set_scrollbar_mode(bottom_bar_, LV_SCROLLBAR_MODE_OFF);
    lv_obj_align(bottom_bar_, LV_ALIGN_BOTTOM_MID, 0, 0);

    /* chat_message_label_ placed in bottom_bar_, single-line horizontal scroll */
    chat_message_label_ = lv_label_create(bottom_bar_);
    lv_label_set_text(chat_message_label_, "");
    lv_obj_set_width(chat_message_label_, LV_HOR_RES - lvgl_theme->spacing(8));
    lv_label_set_long_mode(chat_message_label_, LV_LABEL_LONG_SCROLL_CIRCULAR);
    lv_obj_set_style_text_align(chat_message_label_, LV_TEXT_ALIGN_CENTER, 0);
    lv_obj_set_style_text_color(chat_message_label_, lvgl_theme->text_color(), 0);
    lv_obj_align(chat_message_label_, LV_ALIGN_CENTER, 0, 0);

    // Start scrolling after a delay (short text won't scroll)
    static lv_anim_t a;
    lv_anim_init(&a);
    lv_anim_set_delay(&a, 1000);
    lv_anim_set_repeat_count(&a, LV_ANIM_REPEAT_INFINITE);
    lv_obj_set_style_anim(chat_message_label_, &a, LV_PART_MAIN);
    lv_obj_set_style_anim_duration(chat_message_label_, 4000, LV_PART_MAIN);
    lv_obj_add_flag(bottom_bar_, LV_OBJ_FLAG_HIDDEN);  // Hide until there is content
#endif

    low_battery_popup_ = lv_obj_create(screen);
    lv_obj_set_scrollbar_mode(low_battery_popup_, LV_SCROLLBAR_MODE_OFF);
    lv_obj_set_size(low_battery_popup_, LV_HOR_RES * 0.9, text_font->line_height * 2);
    lv_obj_align(low_battery_popup_, LV_ALIGN_BOTTOM_MID, 0, -lvgl_theme->spacing(4));
    lv_obj_set_style_bg_color(low_battery_popup_, lvgl_theme->low_battery_color(), 0);
    lv_obj_set_style_radius(low_battery_popup_, lvgl_theme->spacing(4), 0);

    low_battery_label_ = lv_label_create(low_battery_popup_);
    lv_label_set_text(low_battery_label_, Lang::Strings::BATTERY_NEED_CHARGE);
    lv_obj_set_style_text_color(low_battery_label_, lv_color_white(), 0);
    lv_obj_center(low_battery_label_);
    lv_obj_add_flag(low_battery_popup_, LV_OBJ_FLAG_HIDDEN);
}

void LcdDisplay::SetPreviewImage(std::unique_ptr<LvglImage> image) {
    DisplayLockGuard lock(this);
    if (!lock) {
        ESP_LOGE(TAG, "display lock timeout, skip update");
        return;
    }
    if (preview_image_ == nullptr) {
        ESP_LOGE(TAG, "Preview image is not initialized");
        return;
    }

    if (image == nullptr) {
        esp_timer_stop(preview_timer_);
        lv_obj_remove_flag(emoji_box_, LV_OBJ_FLAG_HIDDEN);
        lv_obj_add_flag(preview_image_, LV_OBJ_FLAG_HIDDEN);
        preview_image_cached_.reset();
        if (gif_controller_) {
            gif_controller_->Start();
        }
        return;
    }

    preview_image_cached_ = std::move(image);
    auto img_dsc = preview_image_cached_->image_dsc();
    lv_image_set_src(preview_image_, img_dsc);
    if (img_dsc->header.w > 0 && img_dsc->header.h > 0) {
        // zoom factor 0.5
        lv_image_set_scale(preview_image_, 128 * width_ / img_dsc->header.w);
    }

    // Hide emoji_box_
    if (gif_controller_) {
        gif_controller_->Stop();
    }
    lv_obj_add_flag(emoji_box_, LV_OBJ_FLAG_HIDDEN);
    lv_obj_remove_flag(preview_image_, LV_OBJ_FLAG_HIDDEN);
    esp_timer_stop(preview_timer_);
    ESP_ERROR_CHECK(esp_timer_start_once(preview_timer_, PREVIEW_IMAGE_DURATION_MS * 1000));
}

void LcdDisplay::SetChatMessage(const char* role, const char* content) {
    if (!setup_ui_called_) {
        ESP_LOGW(TAG, "SetChatMessage('%s', '%s') called before SetupUI() - message will be lost!",
                 role, content);
    }
    DisplayLockGuard lock(this);
    if (!lock) {
        ESP_LOGE(TAG, "display lock timeout, skip update");
        return;
    }
    if (chat_message_label_ == nullptr) {
        if (setup_ui_called_) {
            ESP_LOGW(TAG,
                     "SetChatMessage('%s', '%s') failed: chat_message_label_ is nullptr (SetupUI() "
                     "was called but label not created)",
                     role, content);
        }
        return;
    }
    // RLCD-ROLL-ARGS: 原来这里先 lv_anim_delete(nullptr) 再 set_text。
    // set_text 自己会重建动画，提前 delete 只是把动画杀掉再建一遍；
    // 更糟的是 set_text 之后调用方又 set_text 第二次（增量/最终整流），
    // 动画被反复归零 —— 看上去"忽快忽慢、不跟语速"。
    // 现在只保留 set_text，并立刻按最终文本重算时长。
    lv_label_set_text(chat_message_label_, content);
    // RLCD-ROLL3: 固定每句 4 秒。set_text 会重建动画，此刻再压一次时长，
    // 保证增量刷新后仍然是 4 秒，不会被 SetChatMessage 其它路径改回默认值。
    if (content != nullptr && content[0] != '\0') {
        lv_obj_set_style_anim_duration(chat_message_label_, 4000, LV_PART_MAIN);
    }
    // Show bottom_bar_ only when there is content (and subtitle is not globally hidden)
    if (bottom_bar_ != nullptr) {
        if (content == nullptr || content[0] == '\0') {
            // 字幕清空：若新闻有条目则切到新闻条，否则整条隐藏
            const char* nt = (news_label_ != nullptr) ? lv_label_get_text(news_label_) : nullptr;
            const bool has_news = (nt != nullptr && nt[0] != '\0' && !hide_subtitle_);
            SetNewsVisible(has_news);
            if (!has_news) {
                lv_obj_add_flag(bottom_bar_, LV_OBJ_FLAG_HIDDEN);
            } else {
                lv_obj_remove_flag(bottom_bar_, LV_OBJ_FLAG_HIDDEN);
                lv_obj_move_foreground(bottom_bar_);
            }
        } else if (!hide_subtitle_) {
            SetNewsVisible(false);   // 有字幕 → 新闻让位
            lv_obj_remove_flag(bottom_bar_, LV_OBJ_FLAG_HIDDEN);
            lv_obj_move_foreground(bottom_bar_);  // RLCD-FIX5: 重新显示时置顶
        }
    }
#if CONFIG_USE_MULTILINE_CHAT_MESSAGE
    /* RLCD-FIX: 字幕栏高度固定，不再随文本变化；只需切换左侧表情可见性。
     * 表情图标始终占据左侧固定位置，避免文字跳动。 */
    if (emoji_label_ != nullptr && bottom_bar_ != nullptr) {
        const char* txt = lv_label_get_text(chat_message_label_);
        // RLCD-NEWS-EMOJI5: 新闻占着底栏时，字幕栏残留文本也不能把表情放出来。
        if (txt != nullptr && txt[0] != '\0' && !hide_subtitle_ && !news_visible_) {
            lv_obj_remove_flag(emoji_label_, LV_OBJ_FLAG_HIDDEN);
        } else {
            lv_obj_add_flag(emoji_label_, LV_OBJ_FLAG_HIDDEN);
        }
    }
#endif
}

void LcdDisplay::RemoveChatMessage(const char* role, const char* content) {
    DisplayLockGuard lock(this);
    if (!lock) {
        ESP_LOGE(TAG, "display lock timeout, skip update");
        return;
    }
    if (chat_message_label_ == nullptr || content == nullptr ||
        strcmp(lv_label_get_text(chat_message_label_), content) != 0) {
        return;
    }
    // The classic layout has one text slot and does not distinguish message roles.
    lv_anim_delete(chat_message_label_, nullptr);
    lv_label_set_text(chat_message_label_, "");
    const char* nt = (news_label_ != nullptr) ? lv_label_get_text(news_label_) : nullptr;
    const bool has_news = (nt != nullptr && nt[0] != '\0' && !hide_subtitle_);
    SetNewsVisible(has_news);
    if (bottom_bar_ != nullptr && !has_news) {
        lv_obj_add_flag(bottom_bar_, LV_OBJ_FLAG_HIDDEN);
    }
}

void LcdDisplay::ClearChatMessages() {
    DisplayLockGuard lock(this);
    if (!lock) {
        ESP_LOGE(TAG, "display lock timeout, skip update");
        return;
    }
    // In non-wechat mode, just clear the chat message label and hide the bar
    if (chat_message_label_ != nullptr) {
        lv_label_set_text(chat_message_label_, "");
    }
    const char* nt = (news_label_ != nullptr) ? lv_label_get_text(news_label_) : nullptr;
    const bool has_news = (nt != nullptr && nt[0] != '\0' && !hide_subtitle_);
    SetNewsVisible(has_news);
    if (bottom_bar_ != nullptr && !has_news) {
        lv_obj_add_flag(bottom_bar_, LV_OBJ_FLAG_HIDDEN);
    }
}
#endif

bool LcdDisplay::SetEmotion(const char* emotion) {
    if (!setup_ui_called_) {
        ESP_LOGW(TAG, "SetEmotion('%s') called before SetupUI() - emotion will not be displayed!",
                 emotion);
    }
    if (emoji_image_ == nullptr) {
        if (setup_ui_called_) {
            ESP_LOGW(TAG,
                     "SetEmotion('%s') failed: emoji_image_ is nullptr (SetupUI() was called but "
                     "emoji image not created)",
                     emotion);
        }
        return false;
    }

    auto emoji_collection = static_cast<LvglTheme*>(current_theme_)->emoji_collection();
    auto image = emoji_collection != nullptr ? emoji_collection->GetEmojiImage(emotion) : nullptr;
    if (image == nullptr) {
        auto lvgl_theme = static_cast<LvglTheme*>(current_theme_);
        const char* utf8 = noto_emoji_get_utf8(emotion);
        const lv_font_t* emotion_font = lvgl_theme->emoji_font()->font();
        if (utf8 == nullptr) {
            utf8 = material_symbols_get_utf8(emotion);
            emotion_font = lvgl_theme->large_icon_font()->font();
        }
        if (utf8 == nullptr || emoji_label_ == nullptr) {
            // No image and no glyph for this name: nothing was shown for the request.
            return false;
        }
        DisplayLockGuard lock(this);
        if (!lock) {
            ESP_LOGE(TAG, "display lock timeout, skip update");
            return true;
        }
        if (gif_controller_) {
            gif_controller_->Stop();
            gif_controller_.reset();
        }
        lv_obj_set_style_text_font(emoji_label_, emotion_font, 0);
        lv_label_set_text(emoji_label_, utf8);
        emotion_uses_image_ = false;
        ShowEmotion();
        // The glyph is this emotion's own, from noto_emoji or material_symbols, not a
        // stand-in - so the request was honoured.
        return true;
    }

    DisplayLockGuard lock(this);
    if (!lock) {
        ESP_LOGE(TAG, "display lock timeout, skip update");
        return true;
    }
    // Stop any running GIF animation in the same lock scope as setting new image
    // to prevent LVGL from accessing freed image data between operations
    if (gif_controller_) {
        gif_controller_->Stop();
        gif_controller_.reset();
    }
    bool shown = false;
    if (image->IsGif()) {
        // Create new GIF controller
        gif_controller_ = std::make_unique<LvglGif>(image->image_dsc());

        if (gif_controller_->IsLoaded()) {
            // Set up frame update callback
            gif_controller_->SetFrameCallback(
                [this]() { lv_image_set_src(emoji_image_, gif_controller_->image_dsc()); });

            // Set initial frame and start animation
            lv_image_set_src(emoji_image_, gif_controller_->image_dsc());
            gif_controller_->Start();

            emotion_uses_image_ = true;
            ShowEmotion();
            shown = true;
        } else {
            // Keep a valid label fallback instead of a freed GIF descriptor.
            ESP_LOGE(TAG, "Failed to load GIF for emotion: %s", emotion);
            gif_controller_.reset();
            emotion_uses_image_ = false;
            ShowEmotion();
        }
    } else {
        lv_image_set_src(emoji_image_, image->image_dsc());
        emotion_uses_image_ = true;
        ShowEmotion();
        shown = true;
    }

#if CONFIG_USE_WECHAT_MESSAGE_STYLE
    // In WeChat message style, if emotion is neutral, don't display it
    uint32_t child_count = lv_obj_get_child_cnt(content_);
    if (strcmp(emotion, "neutral") == 0 && child_count > 0) {
        // Keep the descriptor alive so clearing the last bubble can show it again.
        if (gif_controller_) {
            gif_controller_->Pause();
        }

        lv_obj_add_flag(emoji_image_, LV_OBJ_FLAG_HIDDEN);
        lv_obj_add_flag(emoji_label_, LV_OBJ_FLAG_HIDDEN);
    }
#endif
    // The WeChat style deliberately hides a neutral emotion. That is a choice about
    // presentation, not a failure to honour the request, so `shown` stands as it was.
    return shown;
}

void LcdDisplay::SetTheme(Theme* theme) {
    DisplayLockGuard lock(this);
    if (!lock) {
        ESP_LOGE(TAG, "display lock timeout, skip update");
        return;
    }

    auto lvgl_theme = static_cast<LvglTheme*>(theme);

    // Get the active screen
    lv_obj_t* screen = lv_screen_active();

    // Set font
    auto text_font = lvgl_theme->text_font()->font();
    auto icon_font = lvgl_theme->icon_font()->font();
    auto large_icon_font = lvgl_theme->large_icon_font()->font();

    if (text_font->line_height >= 40) {
        lv_obj_set_style_text_font(mute_label_, large_icon_font, 0);
        lv_obj_set_style_text_font(battery_label_, large_icon_font, 0);
        lv_obj_set_style_text_font(network_label_, large_icon_font, 0);
        if (bluetooth_label_) lv_obj_set_style_text_font(bluetooth_label_, large_icon_font, 0);
        if (volume_label_)    lv_obj_set_style_text_font(volume_label_, large_icon_font, 0);
    } else {
        lv_obj_set_style_text_font(mute_label_, icon_font, 0);
        lv_obj_set_style_text_font(battery_label_, icon_font, 0);
        lv_obj_set_style_text_font(network_label_, icon_font, 0);
        if (bluetooth_label_) lv_obj_set_style_text_font(bluetooth_label_, icon_font, 0);
        if (volume_label_)    lv_obj_set_style_text_font(volume_label_, icon_font, 0);
    }

    // Set parent text color
    lv_obj_set_style_text_font(screen, text_font, 0);
    lv_obj_set_style_text_color(screen, lvgl_theme->text_color(), 0);

    // Set background image
    if (lvgl_theme->background_image() != nullptr) {
        lv_obj_set_style_bg_image_src(container_, lvgl_theme->background_image()->image_dsc(), 0);
    } else {
        lv_obj_set_style_bg_image_src(container_, nullptr, 0);
        lv_obj_set_style_bg_color(container_, lvgl_theme->background_color(), 0);
    }

    // Update top bar background color with 50% opacity
    if (top_bar_ != nullptr) {
        lv_obj_set_style_bg_opa(top_bar_, LV_OPA_50, 0);
        lv_obj_set_style_bg_color(top_bar_, lvgl_theme->background_color(), 0);
    }

    // Update status bar elements
    lv_obj_set_style_text_color(network_label_, lvgl_theme->text_color(), 0);
    lv_obj_set_style_text_color(status_label_, lvgl_theme->text_color(), 0);
    lv_obj_set_style_text_color(notification_label_, lvgl_theme->text_color(), 0);
    lv_obj_set_style_text_color(mute_label_, lvgl_theme->text_color(), 0);
    lv_obj_set_style_text_color(battery_label_, lvgl_theme->text_color(), 0);
    if (bluetooth_label_) lv_obj_set_style_text_color(bluetooth_label_, lvgl_theme->text_color(), 0);
    if (volume_label_)    lv_obj_set_style_text_color(volume_label_, lvgl_theme->text_color(), 0);
    lv_obj_set_style_text_color(emoji_label_, lvgl_theme->text_color(), 0);

    // If we have the chat message style, update all message bubbles
#if CONFIG_USE_WECHAT_MESSAGE_STYLE
    // Set content background opacity
    lv_obj_set_style_bg_opa(content_, LV_OPA_TRANSP, 0);

    // Iterate through all children of content (message containers or bubbles)
    uint32_t child_count = lv_obj_get_child_cnt(content_);
    for (uint32_t i = 0; i < child_count; i++) {
        lv_obj_t* obj = lv_obj_get_child(content_, i);
        if (obj == nullptr)
            continue;

        lv_obj_t* bubble = nullptr;

        // Check if this object is a container or bubble
        // If it's a container (user or system message), get its child as bubble
        // If it's a bubble (assistant message), use it directly
        if (lv_obj_get_child_cnt(obj) > 0) {
            // Might be a container, check if it's a user or system message container
            // User and system message containers are transparent
            lv_opa_t bg_opa = lv_obj_get_style_bg_opa(obj, LV_PART_MAIN);
            if (bg_opa == LV_OPA_TRANSP) {
                // This is a user or system message container
                bubble = lv_obj_get_child(obj, 0);
            } else {
                // This might be an assistant message bubble itself
                bubble = obj;
            }
        } else {
            // No child elements, might be other UI elements, skip
            continue;
        }

        if (bubble == nullptr)
            continue;

        // Use saved user data to identify bubble type
        void* bubble_type_ptr = lv_obj_get_user_data(bubble);
        if (bubble_type_ptr != nullptr) {
            const char* bubble_type = static_cast<const char*>(bubble_type_ptr);

            // Apply correct color based on bubble type
            if (strcmp(bubble_type, "user") == 0) {
                lv_obj_set_style_bg_color(bubble, lvgl_theme->user_bubble_color(), 0);
            } else if (strcmp(bubble_type, "assistant") == 0) {
                lv_obj_set_style_bg_color(bubble, lvgl_theme->assistant_bubble_color(), 0);
            } else if (strcmp(bubble_type, "system") == 0) {
                lv_obj_set_style_bg_color(bubble, lvgl_theme->system_bubble_color(), 0);
            } else if (strcmp(bubble_type, "image") == 0) {
                lv_obj_set_style_bg_color(bubble, lvgl_theme->system_bubble_color(), 0);
            }

            // Update border color
            lv_obj_set_style_border_color(bubble, lvgl_theme->border_color(), 0);

            // Update text color for the message
            if (lv_obj_get_child_cnt(bubble) > 0) {
                lv_obj_t* text = lv_obj_get_child(bubble, 0);
                if (text != nullptr) {
                    // Set text color based on bubble type
                    if (strcmp(bubble_type, "system") == 0) {
                        lv_obj_set_style_text_color(text, lvgl_theme->system_text_color(), 0);
                    } else {
                        lv_obj_set_style_text_color(text, lvgl_theme->text_color(), 0);
                    }
                }
            }
        } else {
            ESP_LOGW(TAG, "child[%lu] Bubble type is not found", i);
        }
    }
#else
    // Simple UI mode - just update the main chat message
    if (chat_message_label_ != nullptr) {
        lv_obj_set_style_text_color(chat_message_label_, lvgl_theme->text_color(), 0);
    }

    if (emoji_label_ != nullptr) {
        lv_obj_set_style_text_color(emoji_label_, lvgl_theme->text_color(), 0);
    }

    // Update bottom bar background color with 50% opacity
    if (bottom_bar_ != nullptr) {
        lv_obj_set_style_bg_opa(bottom_bar_, LV_OPA_50, 0);
        lv_obj_set_style_bg_color(bottom_bar_, lvgl_theme->background_color(), 0);
    }
#endif

    // Update low battery popup
    lv_obj_set_style_bg_color(low_battery_popup_, lvgl_theme->low_battery_color(), 0);

    // No errors occurred. Save theme to settings
    Display::SetTheme(lvgl_theme);
}

void LcdDisplay::SetHideSubtitle(bool hide) {
    DisplayLockGuard lock(this);
    if (!lock) {
        ESP_LOGE(TAG, "display lock timeout, skip update");
        return;
    }
    hide_subtitle_ = hide;

    // Immediately update UI visibility based on the setting
    if (bottom_bar_ != nullptr) {
        if (hide) {
            lv_obj_add_flag(bottom_bar_, LV_OBJ_FLAG_HIDDEN);
            if (emoji_label_ != nullptr) {
                lv_obj_add_flag(emoji_label_, LV_OBJ_FLAG_HIDDEN);
            }
        } else {
            // Only show if there is actual content to display
            const char* text =
                (chat_message_label_ != nullptr) ? lv_label_get_text(chat_message_label_) : nullptr;
            if (text != nullptr && text[0] != '\0') {
                lv_obj_remove_flag(bottom_bar_, LV_OBJ_FLAG_HIDDEN);
            }
        }
    }
}
