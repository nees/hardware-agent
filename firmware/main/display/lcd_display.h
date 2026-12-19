#ifndef LCD_DISPLAY_H
#define LCD_DISPLAY_H

#include "gif/lvgl_gif.h"
#include "lvgl_display.h"

#include <esp_lcd_panel_io.h>
#include <esp_lcd_panel_ops.h>
#include <atomic>
#include <string>
#include <vector>
#include <memory>

#define PREVIEW_IMAGE_DURATION_MS 5000

class LcdDisplay : public LvglDisplay {
protected:
    esp_lcd_panel_io_handle_t panel_io_ = nullptr;
    esp_lcd_panel_handle_t panel_ = nullptr;

    lv_draw_buf_t draw_buf_;
    lv_obj_t* top_bar_ = nullptr;
    lv_obj_t* status_bar_ = nullptr;
    lv_obj_t* content_ = nullptr;
    lv_obj_t* container_ = nullptr;
    lv_obj_t* side_bar_ = nullptr;
    lv_obj_t* bottom_bar_ = nullptr;
    lv_obj_t* preview_image_ = nullptr;
    lv_obj_t* emoji_label_ = nullptr;
    lv_obj_t* emoji_image_ = nullptr;
    std::unique_ptr<LvglGif> gif_controller_ = nullptr;
    bool emotion_uses_image_ = false;
    lv_obj_t* emoji_box_ = nullptr;
    lv_obj_t* chat_message_label_ = nullptr;
    // RLCD-NEWS: 无字幕时显示新闻热点，与 chat_message_label_ 二选一，
    // 同一套 flex 布局 → 天然不会互相遮挡。
    lv_obj_t* news_label_ = nullptr;
    // RLCD-NEWS-MARQUEE: 固定宽度的裁剪容器。flex 会强行把子对象的 x
    // 排到行起点，所以平移必须发生在这层容器内部，不能用 news_label_ 自己。
    lv_obj_t* news_clip_ = nullptr;
    // RLCD-NEWS-ONEBYONE: 服务端下发的是一条长句（全角空格分隔）。
    // 固件把它切成分段缓存在 news_items_ 里，跑马灯一次只给 LVGL 一条，
    // 每条滚完停 1s 再切下一条。这样 LVGL 每帧遍历的字符数从 300+ 降到 30 上下。
    std::vector<std::string> news_items_;
    size_t news_item_idx_ = 0;
    size_t news_next_idx_ = 0;
    esp_timer_handle_t news_cycle_timer_ = nullptr;
    esp_timer_handle_t news_roll_timer_ = nullptr;
    bool news_roll_running_ = false;
    // RLCD-NEWS-EMOJI: 新闻栏此刻是否占着底栏（决定左侧表情藏不藏）。
    // 各处显隐逻辑统一读这个位，别再用 HIDDEN flag 反推。
    bool news_visible_ = false;
    // RLCD-NEWS-TIMER: 滚动完全交给 LVGL 的 SCROLL_CIRCULAR（与对话字幕同一套），
    // 固件只按文本宽度估时间，到点换下一条。不再自定义动画/状态机。
    void ParseNewsItems(const char* text);
    void ShowNewsItem(size_t idx);
    void StartNewsCycleAt(size_t idx, uint64_t delay_us);
    static void NewsCycleTimerCb(void* arg);
    static void NewsRollStartCb(void* arg);
    static void NewsSlideExecCb(void* var, int32_t v);
    lv_coord_t news_slide_x_ = 0;
    // RLCD-TOPBAR: 顶栏右侧的室内温湿度（板载 SHTC3 读数）
    lv_obj_t* indoor_label_ = nullptr;
    lv_obj_t* indoor_icon_  = nullptr;   // 温度计图标，单独一个 label
    bool indoor_icon_ready_ = false;
    // RLCD-TOPBAR2: wifi 右侧蓝牙、电量左侧音量
    lv_obj_t* bluetooth_label_ = nullptr;
    lv_obj_t* volume_label_    = nullptr;
    void SetNewsVisible(bool visible);
    // RLCD-ROLL-SPEED: 按"每屏宽 10 秒"折算跑马灯时长（见 .cc 注释）
    void UpdateScrollDuration(lv_obj_t* label, const char* text);
    esp_timer_handle_t preview_timer_ = nullptr;
    std::unique_ptr<LvglImage> preview_image_cached_ = nullptr;
    bool hide_subtitle_ = false;  // Control whether to hide chat messages/subtitles

    void InitializeLcdThemes();
    void ShowEmotion();
    virtual bool Lock(int timeout_ms = 0) override;
    virtual void Unlock() override;

protected:
    // Add protected constructor
    LcdDisplay(esp_lcd_panel_io_handle_t panel_io, esp_lcd_panel_handle_t panel, int width,
               int height);

public:
    ~LcdDisplay();
    virtual bool SetEmotion(const char* emotion) override;
    virtual void SetChatMessage(const char* role, const char* content) override;
    // RLCD-NEWS: 新闻热点纯文本，无字幕时显示在同一字幕栏
    void SetNewsText(const char* text);
    // RLCD-TOPBAR: 更新顶栏温湿度，传 nullptr 表示暂无数据（显示 --）
    void SetIndoorText(const char* text);
    virtual void RemoveChatMessage(const char* role, const char* content) override;
    virtual void ClearChatMessages() override;
    virtual void SetPreviewImage(std::unique_ptr<LvglImage> image) override;
    virtual void SetupUI() override;
    // Add theme switching function
    virtual void SetTheme(Theme* theme) override;

    // Set whether to hide chat messages/subtitles
    virtual void SetHideSubtitle(bool hide) override;
};

// SPI LCD display
class SpiLcdDisplay : public LcdDisplay {
public:
    SpiLcdDisplay(esp_lcd_panel_io_handle_t panel_io, esp_lcd_panel_handle_t panel, int width,
                  int height, int offset_x, int offset_y, bool mirror_x, bool mirror_y,
                  bool swap_xy);
};

// RGB LCD display
class RgbLcdDisplay : public LcdDisplay {
public:
    RgbLcdDisplay(esp_lcd_panel_io_handle_t panel_io, esp_lcd_panel_handle_t panel, int width,
                  int height, int offset_x, int offset_y, bool mirror_x, bool mirror_y,
                  bool swap_xy);
};

// MIPI LCD display
class MipiLcdDisplay : public LcdDisplay {
public:
    MipiLcdDisplay(esp_lcd_panel_io_handle_t panel_io, esp_lcd_panel_handle_t panel, int width,
                   int height, int offset_x, int offset_y, bool mirror_x, bool mirror_y,
                   bool swap_xy);
};

#endif  // LCD_DISPLAY_H
