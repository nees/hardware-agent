#ifndef __CUSTOM_LCD_DISPLAY_H__
#define __CUSTOM_LCD_DISPLAY_H__

#include <driver/gpio.h>
#include "lcd_display.h"

#include <deque>
#include <vector>
#include <string>

enum ColorSelection {
    ColorBlack = 0,    
    ColorWhite = 0xff
};

typedef struct {
    uint8_t mosi;
    uint8_t scl;
    uint8_t dc;
    uint8_t cs;
    uint8_t rst;
} spi_display_config_t;

class CustomLcdDisplay : public LcdDisplay {
private:
    esp_lcd_panel_io_handle_t io_handle = NULL;
    uint32_t            i2c_data_pdMS_TICKS = 0;
    uint32_t            i2c_done_pdMS_TICKS = 0;
    const char         *TAG                 = "CustomDisplay";
    int                 mosi_;
    int                 scl_;
    int                 dc_;
    int                 cs_;
    int                 rst_;
    int                 width_;
    int                 height_;
    uint8_t            *DispBuffer = NULL;
    int                 DisplayLen;
    // RLCD-FIX: LVGL 每次 flush 都会把整个 DispBuffer 推给屏幕，而主区位图是
    // 直接写进 DispBuffer 的，LVGL 不知道它，整屏重绘时会把它刷成白色。
    // 这里缓存一份位图，flush 推屏前重新贴回主区，保证主区永不被抹掉。
    uint8_t            *MainBitmap = NULL;   // 1bpp 裸位图（stride=ceil(w/8)）
    int                 MainBmpY   = 0;
    int                 MainBmpW   = 0;
    int                 MainBmpH   = 0;
    void RestoreMainBitmap(const lv_area_t* clip = nullptr);
    bool                landscape_ = false;
    lv_obj_t*           meeting_root_ = nullptr;
    lv_obj_t*           meeting_status_ = nullptr;
    lv_obj_t*           meeting_text_ = nullptr;
    lv_obj_t*           meeting_summary_ = nullptr;
    lv_obj_t*           meeting_hint_ = nullptr;
    // 纪要生成中的等待动画（转圈 + 提示文字）
    lv_obj_t*           meeting_spinner_ = nullptr;
    lv_obj_t*           meeting_spin_label_ = nullptr;
    bool                meeting_busy_ = false;
    // 「当前行」区：流式识别的中间结果单独放，保证最新内容永远完整可见
    lv_obj_t*           meeting_live_ = nullptr;
    lv_obj_t*           meeting_divider_ = nullptr;   // 正文与当前行之间的分隔线
    lv_obj_t*           meeting_page_ = nullptr;      // 右上角页码（第几页）
    int                 meeting_page_no_ = 1;         // 满屏上滚后 +1
    int                 meeting_body_h_ = 200;        // 正文区高度（固定）
    int                 meeting_live_h_ = 48;         // 当前行区高度
    // 正文视口：固定高度，超出的内容在这里被裁掉；正文在它里面整体上滚
    lv_obj_t*           meeting_body_ = nullptr;
    int                 meeting_page_h_ = 0;          // 当前页正文高度（上滚基准）
    size_t              meeting_scroll_old_ = 0;       // 上滚触发时旧页的行数
    bool                meeting_scroll_busy_ = false;  // 上滚动画进行中
    std::vector<lv_obj_t*> meeting_qr_cells_;
    std::deque<std::string> meeting_lines_;
    // 流式字幕的「当前行」：识别中间结果，下一次 partial 或定稿会改写它；
    // 不进入 meeting_lines_（正文页），单独显示在屏幕底部的「当前行」区
    std::string         meeting_partial_;
    bool                meeting_on_ = false;
    void MeetingRenderBody();          // 渲染正文：放得下往下长，放不下整页上滚
    void MeetingRenderLive();          // 渲染「当前行」
    void MeetingRenderPage();          // 刷新右上角页码
    void MeetingTurnPage();            // 页码 +1（旧屏已经滚出去了）
    void MeetingScrollUp(int32_t dist);            // 正文整体上滚 dist 像素
    void MeetingScrollStop();                      // 停掉正在跑的上滚动画
    void MeetingScrollFinish();                    // 上滚收尾：旧页裁掉，只留新行
    void MeetingScrollSettle();                    // 收尾动作：裁旧屏 + 重画 + 位置钳制
    static void MeetingScrollReady(lv_anim_t* a);  // 上滚动画结束回调
    void MeetingSetBodyVisible(bool on);            // 正文区（视口 + 文字）显隐
    void MeetingFooterVisible(bool on);  // 分隔线/当前行/页码 的显隐
    void Set_ResetIOLevel(uint8_t level);
    void RLCD_SendCommand(uint8_t Reg);
    void RLCD_SendData(uint8_t Data);
    void RLCD_Sendbuffera(uint8_t *Data, int len);
    void RLCD_Reset(void);
    static void Lvgl_flush_cb(lv_display_t * disp, const lv_area_t * area, uint8_t * color_p);

public:
    CustomLcdDisplay(esp_lcd_panel_io_handle_t panel_io, esp_lcd_panel_handle_t panel,
                  int width, int height, int offset_x, int offset_y,
                  bool mirror_x, bool mirror_y, bool swap_xy,spi_display_config_t spiconfig,spi_host_device_t spi_host = SPI3_HOST);
    ~CustomLcdDisplay();
    void RLCD_Init();
    void RLCD_ColorClear(uint8_t color);
    void RLCD_Display();
    // ---- 会议模式全屏字幕 ----
    void MeetingShow(bool on);
    void MeetingClear();
    void MeetingAppend(const char* text);
    // 更新「当前行」（流式识别中间结果，允许后续改写）；传空串清掉当前行
    void MeetingPartial(const char* text);
    void MeetingStatus(const char* text);
    // 纪要生成中：清掉字幕，显示转圈等待动画；false 收起动画
    void MeetingBusy(bool on);
    // 画会议纪要二维码（base64 位图，每行前有一个 0 分隔字节）
    void MeetingQr(const char* data_b64, int size, const char* url);
    // 二维码下方的纪要摘要
    void MeetingSummary(const char* text);
    // 清掉二维码，回到普通字幕
    void MeetingQrClear();
	void RLCD_SetPixel(uint16_t x, uint16_t y, uint8_t color);

    // RLCD-SNAPSHOT: 反解帧缓冲里的打包位，取出该点的实际颜色。
    // 与 RLCD_SetPixel 的打包公式严格互逆（landscape 分支带 inv_y 翻转）。
    uint8_t RLCD_GetPixel(uint16_t x, uint16_t y);

    // RLCD-SNAPSHOT: 覆写基类的 LVGL 快照实现。
    // 这块屏是两套并行绘制：顶栏/底栏由 LVGL 对象渲染，主区位图由
    // RLCD_DrawBitmap 直接写 DispBuffer 内存，LVGL 对象树里根本不知道它。
    // lv_snapshot_take() 是从对象树重新渲染一份（不是读帧缓冲），
    // 所以主区在快照里是全白的。DispBuffer 才是面板当前内容的真实拷贝，
    // 直接从它读像素才是物理屏幕的一比一还原。
    virtual bool SnapshotToJpeg(std::string& jpeg_data, int quality = 80) override;

    // Draw a standard row-major 1bpp bitmap (MSB first, stride = ceil(w/8)) into the
    // region starting at y_start. Pixels outside that region are left untouched so the
    // subtitle strip below the bitmap keeps whatever LVGL rendered there.
    // Returns false on invalid arguments. Does not refresh the panel; caller calls RLCD_Display().
    bool RLCD_DrawBitmap(int y_start, int h, int w, const uint8_t* bmp);

    // 把位图交给显示屏长期持有（拷贝一份），之后每次 flush 自动重贴。
    // 传 nullptr 清除缓存。缓冲区分配失败时返回 false。
    bool RLCD_SetMainBitmap(int y_start, int h, int w, const uint8_t* bmp);

    // 新闻条改由 LVGL 文字渲染（与字幕共用字幕栏），位图副区通道已废弃删除。
    void SetNewsText(const char* text);
    void SetChatMessage(const char* role, const char* content) override;

private:
};

#endif