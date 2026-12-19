import asyncio
from aiohttp import web
from config.logger import setup_logging
from core.api.ota_handler import OTAHandler
from core.api.vision_handler import VisionHandler
from core.meeting.minutes_view import MeetingMinutesView
from core.meeting.settings_view import SettingsView
from core.web.admin import AdminView

TAG = __name__


def _redirect(to: str):
    """做一个 302 跳转处理器（/settings -> /meeting/settings 这类老地址用）。"""

    async def handler(request):
        raise web.HTTPFound(to)

    return handler


class SimpleHttpServer:
    def __init__(self, config: dict):
        self.config = config
        self.logger = setup_logging()
        self.ota_handler = OTAHandler(config)
        self.vision_handler = VisionHandler(config)
        self.minutes_view = MeetingMinutesView()
        self.settings_view = SettingsView(self.config)
        self.admin_view = AdminView(self.config)

    def _get_websocket_url(self, local_ip: str, port: int) -> str:
        """获取websocket地址

        Args:
            local_ip: 本地IP地址
            port: 端口号

        Returns:
            str: websocket地址
        """
        server_config = self.config["server"]
        websocket_config = server_config.get("websocket")

        if websocket_config and "你" not in websocket_config:
            return websocket_config
        else:
            return f"ws://{local_ip}:{port}/xiaozhi/v1/"

    async def start(self):
        try:
            server_config = self.config["server"]
            read_config_from_api = self.config.get("read_config_from_api", False)
            host = server_config.get("ip", "0.0.0.0")
            port = int(server_config.get("http_port", 8003))

            if port:
                # 音乐上传/克隆音色都是多 MB 的音频，默认 1MB 上限不够
                app = web.Application(client_max_size=80 * 1024 * 1024)

                if not read_config_from_api:
                    # 如果没有开启智控台，只是单模块运行，就需要再添加简单OTA接口，用于下发websocket接口
                    app.add_routes(
                        [
                            web.get("/xiaozhi/ota/", self.ota_handler.handle_get),
                            web.post("/xiaozhi/ota/", self.ota_handler.handle_post),
                            web.options(
                                "/xiaozhi/ota/", self.ota_handler.handle_options
                            ),
                            # 下载接口，仅提供 data/bin/*.bin 下载
                            web.get(
                                "/xiaozhi/ota/download/{filename}",
                                self.ota_handler.handle_download,
                            ),
                            web.options(
                                "/xiaozhi/ota/download/{filename}",
                                self.ota_handler.handle_options,
                            ),
                        ]
                    )
                # 添加路由
                app.add_routes(
                    [
                        web.get("/mcp/vision/explain", self.vision_handler.handle_get),
                        web.post(
                            "/mcp/vision/explain", self.vision_handler.handle_post
                        ),
                        web.options(
                            "/mcp/vision/explain", self.vision_handler.handle_options
                        ),
                    ]
                )

                # 会议纪要短链页面：设备上扫二维码就能在手机里打开
                app.add_routes(
                    [
                        web.get("/m", _redirect("/meeting/minutes")),
                        # 目录不再公开：/m/ 也跳后台纪要页（要 token）
                        web.get("/m/", _redirect("/meeting/minutes")),
                        web.get("/m/{mid}", self.minutes_view.handle),
                        web.get("/m/{mid}/qr.png", self.minutes_view.handle_qr),
                        web.post("/m/{mid}/push", self.minutes_view.handle_push),
                    ]
                )

                # 会议设置页：热词维护 + 运行配置（/settings）。
                # 本机免 token；外机要带 ?token= 或 X-Settings-Token 头。
                # 写操作改成运行时配置后立刻生效（不用重启服务）。
                app.add_routes(
                    [
                        web.get("/settings", _redirect("/meeting/settings")),
                        web.get("/settings/api", self.settings_view.handle_api),
                        web.post("/settings/api", self.settings_view.handle_api),
                    ]
                )

                # 小智服务台：左侧导航的多页后台。
                # ?token=xxx 命中后种 cookie（xz_admin）并跳到干净地址。
                app.add_routes(
                    [
                        web.get("/", self.admin_view.handle_overview),
                        web.get("/meeting", _redirect("/meeting/settings")),
                        web.get("/meeting/settings", self.admin_view.handle_settings),
                        web.get("/meeting/hotwords", self.admin_view.handle_hotwords),
                        web.get("/meeting/roster", self.admin_view.handle_roster),
                        web.get("/meeting/minutes", self.admin_view.handle_minutes),
                        web.get("/meeting/audit", self.admin_view.handle_audit),
                        web.get("/api/roster", self.admin_view.handle_roster_api),
                        web.post("/api/roster", self.admin_view.handle_roster_api),
                        web.get("/devices", self.admin_view.handle_devices),
                        web.get(
                            "/api/hub/projects",
                            self.admin_view.handle_hub_projects,
                        ),
                        web.post(
                            "/api/hub/download",
                            self.admin_view.handle_hub_download,
                        ),
                        web.get(
                            "/api/device/firmware",
                            self.admin_view.handle_device_firmware_api,
                        ),
                        web.post(
                            "/api/device/firmware",
                            self.admin_view.handle_device_firmware_api,
                        ),
                        web.get("/notify", self.admin_view.handle_notify),
                        web.get(
                            "/api/page-preview/{key}",
                            self.admin_view.handle_page_preview,
                        ),
                        web.get("/logs", self.admin_view.handle_logs),
                        web.get("/api/logs/tail", self.admin_view.handle_logs_tail),
                        web.get("/sources", self.admin_view.handle_sources),
                        web.get("/sources/weather", self.admin_view.handle_weather_page),
                        web.get("/sources/news", self.admin_view.handle_news_page),
                        web.get("/sources/stocks", self.admin_view.handle_stocks_page),
                        web.get("/memory", self.admin_view.handle_memory),
                        web.get("/api/memory", self.admin_view.handle_memory_api),
                        web.post("/api/memory", self.admin_view.handle_memory_api),
                        web.get("/memory/meetings", self.admin_view.handle_meeting_kb),
                        web.get("/api/meeting-kb/search",
                                self.admin_view.handle_meeting_kb_search),
                        web.post("/api/meeting-kb/rebuild",
                                 self.admin_view.handle_meeting_kb_rebuild),
                        web.get("/music", self.admin_view.handle_music),
                        web.get("/api/music/file", self.admin_view.handle_music_file),
                        web.post("/api/music/upload", self.admin_view.handle_music_upload),
                        web.post("/api/music/delete", self.admin_view.handle_music_delete),
                        web.post("/api/music/online", self.admin_view.handle_music_online),
                        web.get("/api/music/search", self.admin_view.handle_music_search),
                        web.post("/api/music/search/preview",
                                 self.admin_view.handle_music_search_preview),
                        web.post("/api/music/search/save",
                                 self.admin_view.handle_music_search_save),
                        web.post("/api/music/cache/promote",
                                 self.admin_view.handle_music_cache_promote),
                        web.post("/api/music/cache/remove",
                                 self.admin_view.handle_music_cache_remove),
                        web.post("/api/music/cache/clear",
                                 self.admin_view.handle_music_cache_clear),
                        web.get("/watchlist", self.admin_view.handle_watchlist),
                        web.get("/schedule", self.admin_view.handle_schedule),
                        web.get("/skills", self.admin_view.handle_skills),
                        web.get("/skills/new", self.admin_view.handle_skill_new),
                        web.get("/skills/{sid}", self.admin_view.handle_skill_detail),
                        web.get("/api/skills", self.admin_view.handle_skills_api),
                        web.post("/api/skills", self.admin_view.handle_skills_api),
                        web.post("/api/skills/generate",
                                 self.admin_view.handle_skill_generate),
                        web.get("/mcp", self.admin_view.handle_mcp),
                        web.post(
                            "/api/schedule/test",
                            self.admin_view.handle_schedule_test,
                        ),
                        web.get("/mail", self.admin_view.handle_mail),
                        web.get("/api/mail", self.admin_view.handle_mail_api),
                        web.post("/api/mail", self.admin_view.handle_mail_api),
                        web.get("/api/cron", self.admin_view.handle_cron_api),
                        web.post("/api/cron", self.admin_view.handle_cron_api),
                        web.get("/llm", self.admin_view.handle_llm),
                        web.get("/api/llm", self.admin_view.handle_llm_api),
                        web.post("/api/llm", self.admin_view.handle_llm_api),
                        web.post("/api/tts/voice", self.admin_view.handle_tts_voice_api),
                        web.post("/api/tts/preview", self.admin_view.handle_tts_preview),
                        web.get("/voice", self.admin_view.handle_voice),
                        web.get("/api/voices", self.admin_view.handle_voices_api),
                        web.post("/api/voices", self.admin_view.handle_voices_api),
                        web.post("/api/voices/clone", self.admin_view.handle_voice_clone),
                        web.get(
                            "/api/page-config",
                            self.admin_view.handle_page_config_api,
                        ),
                        web.post(
                            "/api/page-config",
                            self.admin_view.handle_page_config_api,
                        ),
                        web.get("/api/watchlist", self.admin_view.handle_watchlist_api),
                        web.post(
                            "/api/watchlist", self.admin_view.handle_watchlist_api
                        ),
                        web.get("/api/reminders", self.admin_view.handle_reminders_api),
                        web.post(
                            "/api/reminders", self.admin_view.handle_reminders_api
                        ),
                    ]
                )

                # 运行服务
                runner = web.AppRunner(app)
                await runner.setup()
                site = web.TCPSite(runner, host, port)
                await site.start()

                # 保持服务运行
                while True:
                    await asyncio.sleep(3600)  # 每隔 1 小时检查一次
        except Exception as e:
            self.logger.bind(tag=TAG).error(f"HTTP服务器启动失败: {e}")
            import traceback

            self.logger.bind(tag=TAG).error(f"错误堆栈: {traceback.format_exc()}")
            raise
