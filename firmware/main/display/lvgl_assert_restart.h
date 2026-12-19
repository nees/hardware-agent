// LVGL_ASSERT_RESTART
//
// FREEZE-FIX-3: LVGL 默认 LV_ASSERT_HANDLER 是 `while(1);`，断言一旦触发
// 就永久挂死：不重启、不 panic，IDLE0 被饿死、task_wdt 每 10 秒报警但永不自愈，
// 屏幕残留最后一帧（RLCD 双稳态），只有断电才能恢复。
//
// 这里接管断言处理：打印现场后走 esp_restart()，让设备自己重启爬起来。
// 通过 sdkconfig 的 CONFIG_LV_ASSERT_HANDLER_INCLUDE 指到本文件，
// 不改 managed_components/lvgl__lvgl（会被 idf.py reconfigure 覆盖）。
//
// 宏展开处是裸语句位置（LV_ASSERT_HANDLER 后面不保证有分号，见 lv_assert.h），
// 所以本宏必须自带 do/while 包裹。

#ifndef LVGL_ASSERT_RESTART_H
#define LVGL_ASSERT_RESTART_H

#include <stdio.h>
#include "esp_system.h"

/* 记录断言次数，便于从重启后的日志里判断是否反复触发（定义在 display/display.cc） */
extern volatile unsigned int g_lvgl_assert_count;

static inline void lvgl_assert_restart_handler(void) {
    g_lvgl_assert_count = g_lvgl_assert_count + 1;
    printf("[LVGL-ASSERT] triggered (count=%u), restarting...\n", g_lvgl_assert_count);
    fflush(stdout);
    esp_restart();
    while (1) {
        /* esp_restart 除非失败不会返回；保留兜底 */
    }
}

#undef LV_ASSERT_HANDLER
#define LV_ASSERT_HANDLER do { lvgl_assert_restart_handler(); } while (0);

#endif /* LVGL_ASSERT_RESTART_H */
