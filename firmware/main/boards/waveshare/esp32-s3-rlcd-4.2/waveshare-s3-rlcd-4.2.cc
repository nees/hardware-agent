#include <esp_lcd_panel_vendor.h>
#include <display/display.h>
#include <driver/i2c_master.h>
#include <driver/spi_common.h>
#include <esp_log.h>
#include "custom_lcd_display.h"
#include "wifi_board.h"
#include "application.h"
#include "button.h"
#include "config.h"
#include "codecs/box_audio_codec.h"
#include "wifi_station.h"
#include "mcp_server.h"
#include "lvgl.h"
#include <esp_timer.h>
#include <vector>
#include "custom_lcd_display.h"
#include "http.h"
#include "network_interface.h"
#include "settings.h"

#define TAG "waveshare_rlcd_4_2"

class CustomBoard : public WifiBoard {
private:
    i2c_master_bus_handle_t i2c_bus_;
    Button boot_button_;
    Button key_button_;   // 板载 KEY，GPIO18，出厂未绑定
    bool   meeting_mode_ = false;
    esp_timer_handle_t meeting_finish_timer_ = nullptr;
    // 会议已结束但结果页（纪要二维码/摘要）还留在屏幕上
    bool meeting_finished_ = false;
    // 结果页上是否已经有二维码：有的话要多留一会儿让人扫码
    bool meeting_has_qr_ = false;
    // ---- 分页：KEY 短按循环切换 ----
    // 页序必须与服务器 core/notify/pages.py 的 PAGES 一致：
    // overview(总览) -> weather(天气) -> calendar(日程与播报) -> stocks(股市行情)
    // -> minutes(会议纪要) -> email(重要邮件) -> news(今日要闻) -> system(系统)
    static constexpr const char* kPageKeys[] = {
        "overview", "weather", "calendar", "stocks", "minutes", "email", "news", "system",
    };
    static constexpr int kPageCount = sizeof(kPageKeys) / sizeof(kPageKeys[0]);
    int page_index_ = 0;
    CustomLcdDisplay *display_;
    adc_oneshot_unit_handle_t adc1_handle;
    adc_cali_handle_t cali_handle;
    bool vbat_status = 0;

    // RLCD-SENSOR: 板载 SHTC3 温湿度传感器（I2C 0x70）。
    // SHTC3 协议要点：
    //   唤醒   0x3517，睡下 0xB098（每次测量前必须唤醒，否则不响应）
    //   测量   T first, clock stretching disabled: 0x7866
    //          读取长度固定 6 字节：T[15:8] T[7:0] CRC H[15:8] H[7:0] CRC
    //   换算   T = -45 + 175 * raw / 65536 ; RH = 100 * raw / 65536
    //   地址   SHTC3 = 0x70（官方示例 i2c_equipment.h）；0x51 是另一颗芯片
    static constexpr uint8_t kShtc3Wake[2] = {0x35, 0x17};
    static constexpr uint8_t kShtc3Measure[2] = {0x78, 0x66};

    static uint8_t Crc8(const uint8_t* data, int len) {
        // SHTC3 用 CRC-8 poly 0x31 init 0xFF
        uint8_t crc = 0xFF;
        for (int i = 0; i < len; i++) {
            crc ^= data[i];
            for (int b = 0; b < 8; b++) {
                crc = (crc & 0x80) ? ((crc << 1) ^ 0x31) : (crc << 1);
            }
        }
        return crc;
    }

    bool ReadShtc3(float* out_temp, float* out_humi) {
        // 地址 0x70 是 SHTC3！之前错用 0x51（那颗是另一颗未校准的传感器），
        // 地址错了但 ACK 正常、CRC 也"对"，所以一直在读全 0 还不报错。
        // 命令与时序全部对齐 Waveshare 官方示例 05_I2C_SHTC3。
        static constexpr uint8_t kAddr = 0x70;
        if (sensor_dev_ == nullptr) {
            i2c_device_config_t dev_cfg = {};
            dev_cfg.dev_addr_length = I2C_ADDR_BIT_LEN_7;
            dev_cfg.device_address = kAddr;
            dev_cfg.scl_speed_hz = 100000;
            if (i2c_master_bus_add_device(i2c_bus_, &dev_cfg, &sensor_dev_) != ESP_OK) {
                sensor_dev_ = nullptr;
                ESP_LOGE(TAG, "SHTC3 add device @0x70 failed");
                return false;
            }
        }

        // 诊断：先读芯片 ID（0xEFC8 → 3 字节，前 2 字节应为 0x0807）
        {
            uint8_t idcmd[2] = {0xEF, 0xC8};
            uint8_t idbuf[3] = {0};
            esp_err_t e = i2c_master_transmit_receive(
                sensor_dev_, idcmd, 2, idbuf, 3, 200);
            ESP_LOGI(TAG, "SHTC3 id rc=%d %02X %02X %02X",
                     (int)e, idbuf[0], idbuf[1], idbuf[2]);
        }

        // 1) 唤醒 0x3517，官方示例等 50ms
        if (i2c_master_transmit(sensor_dev_, kShtc3Wake, 2, 100) != ESP_OK) {
            ESP_LOGW(TAG, "SHTC3 wake failed");
            return false;
        }
        vTaskDelay(pdMS_TO_TICKS(50));

        // 2) 测量 T first、关闭 clock stretching：0x7866
        if (i2c_master_transmit(sensor_dev_, kShtc3Measure, 2, 100) != ESP_OK) {
            ESP_LOGW(TAG, "SHTC3 measure failed");
            return false;
        }
        vTaskDelay(pdMS_TO_TICKS(20));

        // 3) 单独读事务取 6 字节（官方就是写、读两次分开的）
        uint8_t buf[6] = {0};
        esp_err_t rr = i2c_master_receive(sensor_dev_, buf, sizeof(buf), 200);
        if (rr != ESP_OK) {
            ESP_LOGW(TAG, "SHTC3 read err=%d", (int)rr);
            return false;
        }
        ESP_LOGI(TAG, "SHTC3 rx=%02X %02X %02X %02X %02X %02X",
                 buf[0], buf[1], buf[2], buf[3], buf[4], buf[5]);

        // 4) CRC 校验（多项式 0x131，初值 0xFF）
        if (Crc8(buf, 2) != buf[2] || Crc8(buf + 3, 2) != buf[5]) {
            ESP_LOGW(TAG, "SHTC3 crc fail: t=%02X/%02X h=%02X/%02X",
                     Crc8(buf, 2), buf[2], Crc8(buf + 3, 2), buf[5]);
            return false;
        }

        uint16_t raw_t = ((uint16_t)buf[0] << 8) | buf[1];
        uint16_t raw_h = ((uint16_t)buf[3] << 8) | buf[4];
        float temp = 175.0f * raw_t / 65536.0f - 45.0f;
        float humi = 100.0f * raw_h / 65536.0f;
        if (!(temp > -45.0f && temp < 130.0f) || !(humi >= 0.0f && humi <= 100.0f)) {
            ESP_LOGW(TAG, "SHTC3 out of range t=%.1f h=%.1f", temp, humi);
            return false;
        }
        *out_temp = temp;
        *out_humi = humi;
        return true;
    }

    // RLCD-SERVER-CFG: 业务服务地址 + 访问令牌。
    // 由 OTA 响应里的 "server" 段下发，存 NVS 命名空间 "server"
    // （base_url / token）。换服务器地址、加公网入口时只改服务端配置，
    // 不用再重刷固件 —— 这三处以前写死 192.168.1.4:8004。
    static constexpr const char* kDefaultServerBaseUrl = "http://192.168.1.4:8004";

    std::string ServerBaseUrl() {
        Settings settings("server", false);
        std::string url = settings.GetString("base_url");
        if (url.empty()) {
            url = kDefaultServerBaseUrl;
        }
        while (!url.empty() && url.back() == '/') {
            url.pop_back();
        }
        return url;
    }

    std::string ServerToken() {
        Settings settings("server", false);
        return settings.GetString("token");
    }

    // 读一次并上报服务端（主区图由服务端渲染，室内数值走这里）
    void PublishIndoor() {
        float t = 0, h = 0;
        if (!ReadShtc3(&t, &h)) {
            ESP_LOGW(TAG, "SHTC3 read failed");
            return;
        }
        ESP_LOGI(TAG, "indoor t=%.1fC h=%.1f%%", t, h);
        // 顶栏直接显示，不等 5 分钟一次的主区刷新
        {
            // 顶栏格式 "温:23.1° 湿:41%"。
            // 之前不敢写汉字是因为 CMakeLists 里只引了 basic 字库，
            // 但设备实际加载的是 common 字库（assets.cc 运行时换字体），
            // "温"(U+6E29) "湿"(U+6E7F) 都在 common 的 6845 字里，能正常渲染。
            // 汉字靠 UTF-8 字面量直接写，不再用 \u 转义，改起来不用数字符。
            char topbuf[48];
            snprintf(topbuf, sizeof(topbuf), "温:%.1f\u00B0 湿:%.0f%%", t, h);
            display_->SetIndoorText(topbuf);
        }
        char q[128];
        snprintf(q, sizeof(q), "?t=%.1f&h=%.1f", t, h);
        Http* http = GetHttp();
        if (http == nullptr) {
            return;
        }
        http->SetTimeout(5000);
        // POST 无 body 时 HttpClient 会默认发 Transfer-Encoding: chunked（但不发结束块），
        // nginx 会一直等请求体直到超时（实测 5s 后才 400）——显式给 Content-Length: 0。
        http->SetHeader("Content-Length", "0");
        std::string url = ServerBaseUrl() + "/api/indoor" + q;
        std::string token = ServerToken();
        if (!token.empty()) {
            http->SetHeader("X-Notify-Token", token.c_str());
        }
        if (auto opened = http->Open("POST", url); opened) {
            auto status = http->GetStatusCode();
            if (!status || *status != 200) {
                ESP_LOGW(TAG, "indoor post status=%d", status ? *status : -1);
                http->Close();
            } else {
                http->ReadAll();  // 读完响应体，keep-alive 连接才能被下个请求复用
            }
        } else {
            ESP_LOGW(TAG, "indoor post open failed");
            http->Close();
        }
    }

    void InitializeI2c() {
        i2c_master_bus_config_t i2c_bus_cfg = {};
        i2c_bus_cfg.i2c_port = ESP32_I2C_HOST;
        i2c_bus_cfg.sda_io_num = AUDIO_CODEC_I2C_SDA_PIN;
        i2c_bus_cfg.scl_io_num = AUDIO_CODEC_I2C_SCL_PIN;
        i2c_bus_cfg.clk_source = I2C_CLK_SRC_DEFAULT;
        i2c_bus_cfg.glitch_ignore_cnt = 7;
        i2c_bus_cfg.intr_priority = 0;
        i2c_bus_cfg.trans_queue_depth = 0;
        i2c_bus_cfg.flags.enable_internal_pullup = 1;
        ESP_ERROR_CHECK(i2c_new_master_bus(&i2c_bus_cfg, &i2c_bus_));
        // 传感器读放在主区刷新回调里，见 ScheduleScreenDemo
    }

    // 会议模式：全屏字幕 + 手动聆听（持续上行音频直到主动停止）
    void MeetingStart(bool on) {
        auto& app = Application::GetInstance();

        if (!on) {
            // 结束会议：先停音频，但字幕页不立刻隐藏。
            // 服务端随后会推「生成纪要中…」「纪要已生成 xxx.md」，
            // 直接隐藏字幕页的话用户根本看不到结果。
            meeting_mode_ = false;
            if (display_ != nullptr) {
                DisplayLockGuard lock(display_);
                static_cast<CustomLcdDisplay*>(display_)->MeetingStatus("正在结束会议…");
            }
            app.StopListening();
            ESP_LOGI(TAG, "meeting mode STOP");
            return;
        }

        meeting_mode_ = true;
        meeting_finished_ = false;
        meeting_has_qr_ = false;
        if (display_ != nullptr) {
            DisplayLockGuard lock(display_);
            auto* disp = static_cast<CustomLcdDisplay*>(display_);
            disp->MeetingShow(true);
            disp->MeetingClear();
        }
        app.StartListeningManual();
        ESP_LOGI(TAG, "meeting mode START");
    }

    // 连接断开（服务端超时、掉网、网关重连）后，meeting_mode_ 会残留成 true。
    // 用设备实际状态对账：不在聆听状态却还挂着会议标志，说明会议已经死了，
    // 此时应复位并把字幕页收掉，避免下次按 KEY 走错分支。
    void ReconcileMeetingState() {
        if (!meeting_mode_) {
            return;
        }
        auto state = Application::GetInstance().GetDeviceState();
        if (state == kDeviceStateListening || state == kDeviceStateConnecting) {
            return;
        }
        ESP_LOGW(TAG, "meeting mode stale (state=%d), reset", (int)state);
        meeting_mode_ = false;
        if (display_ != nullptr) {
            DisplayLockGuard lock(display_);
            static_cast<CustomLcdDisplay*>(display_)->MeetingShow(false);
        }
    }

    // 会议字幕页收尾：显示结果若干秒后关闭字幕页，恢复顶栏/底栏。
    // 必须走 esp_timer 真正延时；Application::Schedule 是下一轮主循环就跑，
    // 不能当延时器用。LVGL 不能在 timer 上下文里动，所以定时器只负责
    // 置位，真正的界面操作再通过 Schedule 回到主任务。
    void MeetingFinish(const std::string& message) {
        if (display_ != nullptr) {
            DisplayLockGuard lock(display_);
            static_cast<CustomLcdDisplay*>(display_)->MeetingStatus(message.c_str());
        }
        meeting_finished_ = true;
        if (meeting_finish_timer_ != nullptr) {
            esp_timer_stop(meeting_finish_timer_);
            // 有二维码就留 60 秒给用户扫码，没有就 5 秒后收工
            uint32_t delay = meeting_has_qr_ ? 60000000 : 5000000;
            esp_timer_start_once(meeting_finish_timer_, delay);
        }
    }

    void OnMeetingFinishTimer() {
        auto* self = this;
        Application::GetInstance().Schedule([self]() {
            if (self->display_ != nullptr) {
                DisplayLockGuard lock(self->display_);
                self->display_->MeetingShow(false);
            }
            ESP_LOGI(TAG, "meeting screen closed");
        });
    }

    void InitializeButtons() { 
        boot_button_.OnClick([this]() {
            auto& app = Application::GetInstance();
            if (app.GetDeviceState() == kDeviceStateStarting) {
                EnterWifiConfigMode();
                return;
            }
            app.ToggleChatState();
        });

        // BOOT 长按：任何时候都回到第 1 页（总览），切页的兜底出口
        boot_button_.OnLongPress([this]() {
            ShowPage(0);
        });

        // KEY（GPIO18）：短按翻页（会议中 = 结束会议）；长按 = 开始会议。
        // 会议相关分支必须排在最前面：会议优先，不能被翻页抢走。
        key_button_.OnClick([this]() {
            // 连接在会议中途断掉时，meeting_mode_ 会残留成 true，
            // 这时再按 KEY 会走「结束会议」分支。先用实际设备状态对一次账。
            ReconcileMeetingState();
            // 会议已经结束、结果页（纪要二维码）还留在屏幕上时，
            // 再按 KEY 是「关掉结果页」，而不是直接开下一场会。
            if (meeting_finished_) {
                meeting_finished_ = false;
                meeting_has_qr_ = false;
                meeting_mode_ = false;
                if (display_ != nullptr) {
                    DisplayLockGuard lock(display_);
                    static_cast<CustomLcdDisplay*>(display_)->MeetingShow(false);
                }
                ESP_LOGI(TAG, "meeting result page closed by key");
                return;
            }
            if (meeting_mode_) {
                MeetingStart(false);   // 会议中：短按结束会议
                return;
            }
            NextPage();                // 非会议：切到下一页
        });

        key_button_.OnDoubleClick([this]() {
            if (meeting_mode_ && display_ != nullptr) {
                DisplayLockGuard lock(display_);
                static_cast<CustomLcdDisplay*>(display_)->MeetingAppend(
                    "这是测试行：全屏字幕每句一行，一屏满了自动翻页。");
                return;
            }
            // 非会议：立即重拉当前页
            RequestScreenRefresh();
        });

        key_button_.OnLongPress([this]() {
            ReconcileMeetingState();
            if (meeting_mode_ || meeting_finished_) {
                MeetingStart(false);
                return;
            }
            MeetingStart(true);        // 非会议：长按开始会议
        });

#if CONFIG_USE_DEVICE_AEC
        boot_button_.OnDoubleClick([this]() {
            auto& app = Application::GetInstance();
            if (app.GetDeviceState() == kDeviceStateIdle) {
                app.SetAecMode(app.GetAecMode() == kAecOff ? kAecOnDeviceSide : kAecOff);
            }
        });
#endif
    }

    void InitializeTools() {
        auto& mcp_server = McpServer::GetInstance();
        mcp_server.AddTool("self.disp.network", "重新配网", PropertyList(),
        [this](const PropertyList&) -> ReturnValue {
            EnterWifiConfigMode();
            return true;
        });

        mcp_server.AddTool("self.meeting.show", "进入或退出会议全屏字幕模式",
            PropertyList({Property("on", kPropertyTypeBoolean, true)}),
            [this](const PropertyList& props) -> ReturnValue {
                bool on = props["on"].value<bool>();
                meeting_mode_ = on;
                if (display_ != nullptr) {
                    DisplayLockGuard lock(display_);
                    auto* disp = static_cast<CustomLcdDisplay*>(display_);
                    disp->MeetingShow(on);
                    if (on) {
                        disp->MeetingClear();
                    }
                }
                return true;
            });

        mcp_server.AddTool("self.meeting.start", "开始会议录音（全屏字幕 + 持续聆听）",
            PropertyList(),
            [this](const PropertyList&) -> ReturnValue {
                MeetingStart(true);
                return true;
            });

        mcp_server.AddTool("self.meeting.stop", "结束会议录音",
            PropertyList(),
            [this](const PropertyList&) -> ReturnValue {
                MeetingStart(false);
                return true;
            });

        mcp_server.AddTool("self.meeting.text", "向会议全屏字幕追加一行文字",
            PropertyList({Property("text", kPropertyTypeString)}),
            [this](const PropertyList& props) -> ReturnValue {
                std::string text = props["text"].value<std::string>();
                if (display_ != nullptr) {
                    DisplayLockGuard lock(display_);
                    static_cast<CustomLcdDisplay*>(display_)->MeetingAppend(text.c_str());
                }
                return true;
            });

        mcp_server.AddTool("self.meeting.partial", "更新会议字幕的当前行（流式识别中间结果，允许后续改写）",
            PropertyList({Property("text", kPropertyTypeString)}),
            [this](const PropertyList& props) -> ReturnValue {
                std::string text = props["text"].value<std::string>();
                if (display_ != nullptr) {
                    DisplayLockGuard lock(display_);
                    static_cast<CustomLcdDisplay*>(display_)->MeetingPartial(text.c_str());
                }
                return true;
            });

        mcp_server.AddTool("self.meeting.status", "更新会议状态行",
            PropertyList({Property("text", kPropertyTypeString)}),
            [this](const PropertyList& props) -> ReturnValue {
                std::string text = props["text"].value<std::string>();
                // 会议进行中收到的「生成纪要中…」「纪要已生成」一定是上一场会议的
                // 收尾消息（设备被强关机过的话，旧会议的服务端任务还会把纪要状态推过来）。
                // 这一场正在转写，直接忽略，否则转圈动画会盖在正文上，
                // 「纪要已生成」还会把这一场的字幕页提前收掉。
                if (meeting_mode_ &&
                    (text.find("生成纪要") != std::string::npos ||
                     text.find("纪要已生成") != std::string::npos ||
                     text.find("纪要生成失败") != std::string::npos)) {
                    ESP_LOGW(TAG, "ignore stale meeting status: %s", text.c_str());
                    return true;
                }
                if (display_ != nullptr) {
                    DisplayLockGuard lock(display_);
                    static_cast<CustomLcdDisplay*>(display_)->MeetingStatus(text.c_str());
                }
                // 服务端报告纪要生成结果时，字幕页要留住这条信息一段时间，
                // 然后自动退回普通界面。
                if (text.rfind("纪要已生成", 0) == 0 ||
                    text.rfind("纪要生成失败", 0) == 0) {
                    MeetingFinish(text);
                }
                return true;
            });

        mcp_server.AddTool("self.meeting.qr", "在会议结果页显示会议纪要二维码",
            PropertyList({Property("data", kPropertyTypeString),
                          Property("size", kPropertyTypeInteger),
                          Property("url", kPropertyTypeString)}),
            [this](const PropertyList& props) -> ReturnValue {
                std::string data = props["data"].value<std::string>();
                std::string url = props["url"].value<std::string>();
                int size = props["size"].value<int>();
                if (display_ != nullptr && !data.empty() && size > 0) {
                    DisplayLockGuard lock(display_);
                    static_cast<CustomLcdDisplay*>(display_)->MeetingQr(
                        data.c_str(), size, url.c_str());
                    meeting_has_qr_ = true;
                }
                return true;
            });

        mcp_server.AddTool("self.meeting.summary", "显示会议结果信息（会议时间/时长/人数/主题）",
            PropertyList({Property("text", kPropertyTypeString)}),
            [this](const PropertyList& props) -> ReturnValue {
                std::string text = props["text"].value<std::string>();
                if (display_ != nullptr && !text.empty()) {
                    DisplayLockGuard lock(display_);
                    static_cast<CustomLcdDisplay*>(display_)->MeetingSummary(
                        text.c_str());
                }
                return true;
            });

        // 2026-12-17：语音切页。用户说「查看天气」「看股市行情」「打开会议纪要」等，
        // 服务端 LLM 调这个工具 → 切到对应页并立刻重拉位图。
        // page 传英文 key（overview/weather/...）或中文名（按包含匹配兜底）。
        mcp_server.AddTool("self.screen.show_page",
            "切换屏幕主页到指定页面并刷新显示。用户说「查看天气」「看股市行情」"
            "「打开会议纪要」「查看邮件」「查看新闻」「系统信息」「今日日程」"
            "「回到总览」等时调用。page 传页面名：weather / stocks / minutes / "
            "email / news / system / calendar / overview。",
            PropertyList({Property("page", kPropertyTypeString)}),
            [this](const PropertyList& props) -> ReturnValue {
                std::string page = props["page"].value<std::string>();
                int idx = -1;
                for (int i = 0; i < kPageCount; ++i) {
                    if (page == kPageKeys[i]) {
                        idx = i;
                        break;
                    }
                }
                if (idx < 0) {
                    static const struct {
                        const char* alias;
                        const char* key;
                    } kAliases[] = {
                        {"总览", "overview"}, {"概览", "overview"},
                        {"天气", "weather"},
                        {"日历", "calendar"}, {"日程", "calendar"}, {"播报", "calendar"},
                        {"股市", "stocks"}, {"股票", "stocks"}, {"行情", "stocks"},
                        {"会议", "minutes"}, {"纪要", "minutes"},
                        {"邮件", "email"}, {"邮箱", "email"},
                        {"新闻", "news"}, {"要闻", "news"},
                        {"系统", "system"},
                    };
                    for (const auto& a : kAliases) {
                        if (page.find(a.alias) != std::string::npos) {
                            for (int i = 0; i < kPageCount; ++i) {
                                if (std::string(kPageKeys[i]) == a.key) {
                                    idx = i;
                                    break;
                                }
                            }
                            break;
                        }
                    }
                }
                if (idx < 0) {
                    return std::string("未知页面: ") + page;
                }
                ShowPage(idx);
                return true;
            });
    }

    void InitializeLcdDisplay() {
        spi_display_config_t spi_config = {};
        spi_config.mosi = RLCD_MOSI_PIN;
        spi_config.scl = RLCD_SCK_PIN;
        spi_config.dc = RLCD_DC_PIN;
        spi_config.cs = RLCD_CS_PIN;
        spi_config.rst = RLCD_RST_PIN;
        display_ = new CustomLcdDisplay(NULL, NULL, RLCD_WIDTH,RLCD_HEIGHT,DISPLAY_OFFSET_X,DISPLAY_OFFSET_Y,DISPLAY_MIRROR_X,DISPLAY_MIRROR_Y,DISPLAY_SWAP_XY,spi_config);
    }

    // ---- 新闻条轮询：定期拉服务端的时段索引，取当条新闻渲染到副区 ----
    // 时序全在服务端算（每条 10s），固件只负责"现在该显示第几条"。
    static constexpr int kNewsIntervalMs = 10000;

    void ScheduleNewsPoll() {
        static esp_timer_handle_t timer = nullptr;
        if (timer != nullptr) {
            return;
        }
        // RLCD-ROLL: 原来 9s -> 2s。现在服务端把 8 条拼成一句整句下发（news-roll.txt），
        // 固件拉到一次就连着滚 109 秒，不再按 10s 片换条。新闻源（AIHOT 榜单）
        // 本就是小时级更新，15 分钟拉一次足够；每次拉取的代价只有一次 ~700B GET。
        static const uint64_t kPeriodUs = 15ULL * 60 * 1000 * 1000;
        esp_timer_create_args_t args = {};
        args.callback = [](void* arg) { static_cast<CustomBoard*>(arg)->FetchNews(); };
        args.arg = this;
        args.dispatch_method = ESP_TIMER_TASK;
        args.name = "news_poll";
        if (esp_timer_create(&args, &timer) != ESP_OK) {
            return;
        }
        // RLCD-ROLL: 开机补拉用的单次重试定时器（网络/对时未就绪时每 2s 试一次）
        esp_timer_create_args_t retry_args = {};
        retry_args.callback = [](void* arg) { static_cast<CustomBoard*>(arg)->FetchNews(); };
        retry_args.arg = this;
        retry_args.dispatch_method = ESP_TIMER_TASK;
        retry_args.name = "news_boot";
        esp_timer_create(&retry_args, &boot_retry_timer_);
        esp_timer_start_periodic(timer, kPeriodUs);
        // RLCD-ROLL-FIX: 必须在这里主动踢一次。之前只 create 没 start，
        // 而 start_once 写在 FetchNews 自己的未对时分支里 —— FetchNews 是
        // boot_retry 的回调，boot_retry 又等 FetchNews 来启动，互相等，
        // 结果开机后一次都不拉，干等 15 分钟。这里直接排 2 秒后第一跑。
        if (boot_retry_timer_ != nullptr) {
            esp_timer_start_once(boot_retry_timer_, 2ULL * 1000 * 1000);
        }
        // 开机提示：主区位图要 3s 后才到，这段时间屏幕是空的，
        // 先在字幕栏放一句欢迎语，等新闻或字幕到来会被自然覆盖。
        if (display_ != nullptr) {
            display_->SetNewsText("\u4f60\u597d\uff0c\u6b63\u5728\u83b7\u53d6\u4eca\u65e5\u4fe1\u606f\u2026");
        }
        ESP_LOGI(TAG, "news poll started (15min period)");
    }

    // RLCD-ROLL: 拉整句新闻（8 条拼一行），连滚到底。不再按 10s 时间片换条。
    void FetchNews() {
        if (display_ == nullptr) {
            return;
        }
        // 第一轮：网络/对时还没就绪（board 构造函数里就会走到这里），
        // 用 2 秒单次定时器重试，而不是干等 15 分钟。就绪后立刻拉一次。
        time_t now = time(nullptr);
        if (now < 1700000000 || GetNetwork() == nullptr) {
            ESP_LOGI(TAG, "news: waiting for network/time, retry in 2s");
            if (boot_retry_timer_ != nullptr) {
                esp_timer_stop(boot_retry_timer_);
                esp_timer_start_once(boot_retry_timer_, 2ULL * 1000 * 1000);
            }
            return;
        }
        if (!news_loaded_) {
            news_loaded_ = true;
            ESP_LOGI(TAG, "news: network ready, loading roll");
        }
        // 新闻源与时间片解耦，服务端按内容返回，这里直接取固定 URL。
        FetchNewsText(ServerBaseUrl() + "/notify_audio/news-roll.txt");
    }

    // RLCD-NEWS-RETRY: 拉新闻失败时 2 秒后重试（最多 15 次）。
    // 2026-12-15 23:40:58 现场（OTA 重启后）：RTC 里已有时间，FetchNews 的
    // "没对时" 判断不成立，于是 WiFi 还没连上就去请求 news-roll.txt ->
    // connect_failed；旧代码直接 return，要干等 15 分钟的周期定时器，
    // 表现就是「固件更新后底栏新闻不见了」。
    void ScheduleNewsRetry(const char* why) {
        if (boot_retry_timer_ == nullptr) {
            return;
        }
        if (news_retry_count_ >= 15) {
            ESP_LOGW(TAG, "news: %s; retry exhausted, wait next 15min poll", why);
            return;
        }
        news_retry_count_++;
        ESP_LOGW(TAG, "news: %s; retry %d in 2s", why, news_retry_count_);
        esp_timer_stop(boot_retry_timer_);
        esp_timer_start_once(boot_retry_timer_, 2ULL * 1000 * 1000);
    }

    // 拉新闻纯文本（UTF-8），直接交给 LVGL 字幕栏显示
    void FetchNewsText(const std::string& url) {
        auto network = GetNetwork();
        if (network == nullptr || display_ == nullptr) {
            return;
        }
        auto http = network->CreateHttp(0);
        http->SetTimeout(8000);
        std::string token = ServerToken();
        if (!token.empty()) {
            http->SetHeader("X-Notify-Token", token.c_str());
        }
        if (auto opened = http->Open("GET", url); !opened) {
            http->Close();
            ScheduleNewsRetry("http open failed");
            return;
        }
        auto status = http->GetStatusCode();
        // GetBodyLength() 返回 size_t 值（非指针），见 ota.cc:364 用法
        size_t len = http->GetBodyLength();
        if (!status || *status != 200 || len == 0 || len > 4096) {
            http->Close();
            ScheduleNewsRetry("http status/len bad");
            return;
        }
        std::string body(len, '\0');
        size_t got = 0;
        while (got < body.size()) {
            auto n = http->Read(&body[got], body.size() - got);
            if (!n || *n <= 0) {
                http->Close();
                ScheduleNewsRetry("http read failed");
                return;
            }
            got += static_cast<size_t>(*n);
        }
        http->Close();
        news_retry_count_ = 0;
        // RLCD-ROLL: 内容没变就别碰 label —— set_text 会重置跑马灯，滚到一半被
        // 打回开头。服务端 15 分钟内基本恒定，这里按整句比对即可。
        if (body == last_news_text_) {
            return;
        }
        last_news_text_ = body;
        display_->SetNewsText(body.c_str());
        ESP_LOGI(TAG, "news text %u bytes: %.40s", (unsigned)body.size(), body.c_str());
    }

    // RLCD-ROLL: 上一次成功显示的整句新闻，用于内容去重（相同则不重置滚动）
    std::string last_news_text_;
    int news_retry_count_ = 0;
    esp_timer_handle_t boot_retry_timer_ = nullptr;
    bool news_loaded_ = false;
    esp_timer_handle_t screen_timer_ = nullptr;
    i2c_master_dev_handle_t sensor_dev_ = nullptr;

    // 2026-12-20: 复用同一条 keep-alive 连接。每次新建 HTTPS 连接要 ~2.4s 的
    // TLS 握手，切页请求要等两次握手才出图；复用后切页只花几百毫秒。
    std::unique_ptr<Http> http_client_;
    Http* GetHttp() {
        if (http_client_ == nullptr) {
            auto network = GetNetwork();
            if (network == nullptr) {
                return nullptr;
            }
            http_client_ = network->CreateHttp(0);
            http_client_->SetKeepAlive(true);
        }
        return http_client_.get();
    }

    // ---- 服务端位图：type:"screen" 下发，下载裸 1bpp 后画到主区 ----
    // 主区几何（LVGL 运行时实测）：顶栏 38px，主区 y=38..252 共 215px，字幕 253..299
    static constexpr int kMainY = 38;
    static constexpr int kMainH = 215;

    void ScheduleScreenDemo() {
        // 主区位图是常驻内容，不是一次性联调。
        // 原实现"12 秒拉一次，失败就再也没有"，服务端文件一缺失主区就永久空白。
        // 改为周期重试：成功后再按 5 分钟刷新，失败按 20 秒快速重试。
        static esp_timer_handle_t timer = nullptr;
        if (timer != nullptr) {
            return;
        }
        esp_timer_create_args_t args = {};
        args.callback = [](void* arg) {
            static_cast<CustomBoard*>(arg)->FetchScreenOnce();
        };
        args.arg = this;
        args.dispatch_method = ESP_TIMER_TASK;
        args.name = "screen_refresh";
        if (esp_timer_create(&args, &timer) != ESP_OK) {
            ESP_LOGE(TAG, "failed to create screen refresh timer");
            return;
        }
        screen_timer_ = timer;
        // 首次 8 秒（等联网+DNS），之后由回调自己排下一轮
        // 实测网络 3.0s 就绪（见串口 Got IP），8s 纯属空等。
        // 缩短到 3s，失败仍按 20s 重试，最坏不影响可用性。
        esp_timer_start_once(timer, 3 * 1000 * 1000);
        ESP_LOGI(TAG, "screen refresh scheduled");
    }

    // ---- 分页：当前页的位图 URL ----
    std::string PageUrl() {
        return ServerBaseUrl() + "/notify_audio/page-" +
               kPageKeys[page_index_] + ".bin";
    }

    // 立刻重拉当前页（10ms 后由 screen_timer_ 触发 FetchScreenOnce）
    void RequestScreenRefresh() {
        if (screen_timer_ != nullptr) {
            esp_timer_stop(screen_timer_);
            esp_timer_start_once(screen_timer_, 10 * 1000);
        }
    }

    // 切到指定页（越界回绕）并立刻重拉
    void ShowPage(int idx) {
        idx %= kPageCount;
        if (idx < 0) {
            idx += kPageCount;
        }
        page_index_ = idx;
        ESP_LOGI(TAG, "page -> %d/%d (%s)", page_index_ + 1, kPageCount,
                 kPageKeys[page_index_]);
        RequestScreenRefresh();
    }

    void NextPage() { ShowPage((page_index_ + 1) % kPageCount); }

    // 拉一次主区位图，并按成败排下一轮
    void FetchScreenOnce() {
        // 先拉位图再上报室内数据：切页时用户要的是图，不能被 indoor 的往返挡住
        const bool ok = FetchScreen(PageUrl());
        PublishIndoor();
        if (screen_timer_ != nullptr) {
            // 成功：60 秒。服务端交易时段每 30 秒重渲一次行情，原来 5 分钟一轮
            // 会让屏幕上的数字最多滞后 5 分钟；反射屏没有残影顾虑，拉取成本
            // 只是一次 10KB 的 HTTP GET。
            const uint64_t next_us = ok ? (60ull * 1000 * 1000)       // 成功：60 秒
                                        : (20ull * 1000 * 1000);      // 失败：20 秒重试
            esp_timer_start_once(screen_timer_, next_us);
        }
    }

    // 下载 1bpp 裸位图并绘制到主区。预期字节数 = ceil(w/8)*h。
    bool FetchScreen(const std::string& url) {
        Http* http = GetHttp();
        if (http == nullptr) {
            ESP_LOGE(TAG, "FetchScreen: no network");
            return false;
        }
        http->SetTimeout(10000);
        std::string token = ServerToken();
        if (!token.empty()) {
            http->SetHeader("X-Notify-Token", token.c_str());
        }
        if (auto opened = http->Open("GET", url); !opened) {
            ESP_LOGE(TAG, "FetchScreen open failed: %s", opened.error().ToString().c_str());
            return false;
        }
        auto status = http->GetStatusCode();
        if (!status || *status != 200) {
            ESP_LOGE(TAG, "FetchScreen status=%d", status ? *status : -1);
            http->Close();
            return false;
        }
        size_t len = http->GetBodyLength();
        constexpr int kW = RLCD_WIDTH;
        constexpr int kH = kMainH;
        constexpr size_t kExpect = ((kW + 7) >> 3) * kH;
        if (len != kExpect) {
            ESP_LOGE(TAG, "FetchScreen size=%u expect=%u", (unsigned)len, (unsigned)kExpect);
            http->Close();
            return false;
        }

        auto buffer = std::make_unique<uint8_t[]>(len);
        size_t got = 0;
        while (got < len) {
            auto n = http->Read(reinterpret_cast<char*>(buffer.get()) + got, len - got);
            if (!n || *n <= 0) {
                ESP_LOGE(TAG, "FetchScreen read stopped at %u/%u", (unsigned)got, (unsigned)len);
                http->Close();
                return false;
            }
            got += static_cast<size_t>(*n);
        }
        // 成功路径不 Close：连接留着 keep-alive，下次切页复用（省 2.4s TLS 握手）

        // RLCD-FIX: 交给显示屏长期持有，flush 时自动重贴，避免被 LVGL 整屏刷新覆盖
        //
        // FREEZE-FIX-1: 本函数跑在 esp_timer 任务（ESP_TIMER_TASK），而 Lvgl_flush_cb
        // 跑在 taskLVGL。三处调用（SetMainBitmap/DrawBitmap/Display）都会动
        // DispBuffer/MainBitmap 并推 SPI，必须与 flush 共用同一把 lvgl_mux 串行化。
        // 否则两条任务并发往 SPI 队列塞事务，一方在 spi_device_acquire_bus(
        // portMAX_DELAY) 上永久阻塞，另一方拿不到锁 → 渲染线程死，
        // rendering_in_progress 卡在 true → main 任务撞 LV_ASSERT 的 while(1)。
        // 顺带修掉 RLCD_SetMainBitmap 里 free(MainBitmap) 的 use-after-free。
        {
            DisplayLockGuard lock(display_);
            if (!lock) {
                ESP_LOGE(TAG, "FetchScreen: display lock failed, drop frame");
                return false;
            }
            if (display_->RLCD_SetMainBitmap(kMainY, kH, kW, buffer.get())) {
                display_->RLCD_DrawBitmap(kMainY, kH, kW, buffer.get());
                display_->RLCD_Display();
                ESP_LOGI(TAG, "screen drawn %ux%u@y%d (%u bytes)", kW, kH, kMainY, (unsigned)len);
                return true;
            }
        }
        ESP_LOGE(TAG, "screen draw failed");
        return false;
    }

    uint16_t BatterygetVoltage(void) {
        static bool initialized = false;
        static adc_oneshot_unit_handle_t adc_handle;
        static adc_cali_handle_t cali_handle = NULL;
        if (!initialized) {
            adc_oneshot_unit_init_cfg_t init_config = {
                .unit_id = ADC_UNIT_1,
            };
            adc_oneshot_new_unit(&init_config, &adc_handle);
    
            adc_oneshot_chan_cfg_t ch_config = {
                .atten = ADC_ATTEN_DB_12,
                .bitwidth = ADC_BITWIDTH_12,
            };
            adc_oneshot_config_channel(adc_handle, ADC_CHANNEL_3, &ch_config);
    
            adc_cali_curve_fitting_config_t cali_config = {
                .unit_id = ADC_UNIT_1,
                .atten = ADC_ATTEN_DB_12,
                .bitwidth = ADC_BITWIDTH_12,
            };
            if (adc_cali_create_scheme_curve_fitting(&cali_config, &cali_handle) == ESP_OK) {
                initialized = true;
            }
        }

        if (initialized) {
            int raw_value = 0;
            int raw_voltage = 0;
            int voltage = 0; // mV
            adc_oneshot_read(adc_handle, ADC_CHANNEL_3, &raw_value);
            adc_cali_raw_to_voltage(cali_handle, raw_value, &raw_voltage);
            voltage =  raw_voltage * 3;
            // ESP_LOGI(TAG, "voltage: %dmV", voltage);
            return (uint16_t)voltage;
        }

        return 0;
    }

    uint8_t BatterygetPercent() {
        int voltage = 0;
        for (uint8_t i = 0; i < 10; i++) {
            voltage += BatterygetVoltage();
        }

        voltage /= 10;
        int percent = (-1 * voltage * voltage + 9016 * voltage - 19189000) / 10000;
        percent = (percent > 100) ? 100 : (percent < 0) ? 0 : percent;
        // ESP_LOGI(TAG, "voltage: %dmV, percentage: %d%%", voltage, percent);
        return (uint8_t)percent;
    }

public:
    CustomBoard() : boot_button_(BOOT_BUTTON_GPIO),
                    // KEY 低电平有效（按下接地）；此前误判为高有效，已改回
                    key_button_(GPIO_NUM_18, false, 1500) {    
        InitializeI2c();  
        InitializeButtons();     
        InitializeTools();
        InitializeLcdDisplay();
        ScheduleScreenDemo();
        ScheduleNewsPoll();
        InitializeMeetingTimer();
   }

    // 会议收尾定时器：纪要生成结果要在屏幕上停留几秒再退回普通界面。
    void InitializeMeetingTimer() {
        esp_timer_create_args_t args = {
            .callback = [](void* arg) {
                static_cast<CustomBoard*>(arg)->OnMeetingFinishTimer();
            },
            .arg = this,
            .dispatch_method = ESP_TIMER_TASK,
            .name = "meeting_finish",
            .skip_unhandled_events = true,
        };
        esp_timer_create(&args, &meeting_finish_timer_);
    }

    virtual AudioCodec* GetAudioCodec() override {
        static BoxAudioCodec audio_codec(
            i2c_bus_, 
            AUDIO_INPUT_SAMPLE_RATE, 
            AUDIO_OUTPUT_SAMPLE_RATE,
            AUDIO_I2S_GPIO_MCLK, 
            AUDIO_I2S_GPIO_BCLK, 
            AUDIO_I2S_GPIO_WS, 
            AUDIO_I2S_GPIO_DOUT, 
            AUDIO_I2S_GPIO_DIN,
            AUDIO_CODEC_PA_PIN, 
            AUDIO_CODEC_ES8311_ADDR, 
            AUDIO_CODEC_ES7210_ADDR, 
            AUDIO_INPUT_REFERENCE);
        return &audio_codec;
    }

    virtual Display* GetDisplay() override {
        return display_;
    }

    virtual bool GetBatteryLevel(int &level, bool& charging, bool& discharging) override {
        charging = false;
        discharging = !charging;
        level = (int)BatterygetPercent();

        return true;
    }
};

DECLARE_BOARD(CustomBoard);