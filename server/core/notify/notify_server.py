"""
notify 播报服务：HTTP 接口 + TTS 合成 + 静态音频文件服务。

对外接口
--------
POST /notify
    {"device_id": "可选，不填则广播给所有在线设备",
     "text": "主人，你有新邮件啦",
     "subtitles": [{"start_ms": 0, "text": "..."}]   # 可选，不填自动按句子切
    }
GET  /devices        列出在线设备
GET  /notify_audio/<name>.ogg   设备下载音频用
GET  /health         存活探针

跑法
----
    python -m core.notify.notify_server
（需要和 xiaozhi-server 同进程内运行才能拿到在线连接表，见 patch 说明）
"""

import asyncio
import hashlib
import hmac
import json
import os
import secrets
import subprocess
import tempfile
import threading
import time
import urllib.request
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from config.logger import setup_logging
from core.notify.registry import registry, NotifyAudioStore

TAG = __name__

# 当前进程里的 NotifyService 实例。后台页面（core.web.admin）要读它来渲染
# 分页位图预览、查服务状态；通知服务没在本进程起就是 None。
_CURRENT_SERVICE = None


def current_service():
    """拿到本进程的 NotifyService；没有就 None。"""
    return _CURRENT_SERVICE


# 点阵中文字体不含 emoji 字形，直接显示会变成方框或乱码。
# 只保留 ASCII、中文（含扩展 A）、中文标点与常见全角符号。
import re as _re
_EMOJI_RE = _re.compile(
    "[\U0001F000-\U0001FAFF"      # Emoji 主体区
    "\U00002600-\U000027BF"        # 杂项符号 + Dingbats
    "\U0001F1E6-\U0001F1FF"        # 区域旗帜
    "\U0000FE00-\U0000FE0F"        # 变体选择符
    "\U00002B00-\U00002BFF"        # 杂项箭头
    "\U00002000-\U0000206F"        # 通用标点（含零宽连接符）保留与否见下
    "]+")


def _strip_emoji(text: str) -> str:
    """剥掉 emoji 与不可见字符，避免点阵屏渲染成豆腐块。"""
    if not text:
        return ""
    out = _EMOJI_RE.sub("", text)
    return out.replace("\u200d", "").replace("\ufe0f", "").strip()


# 已经以这些标点结尾就不再补，避免「。」「。」叠两个
_SENTENCE_END = ("\u3002", "\uff01", "\uff1f", "\uff0e", "\uff1b", ".", "!", "?", "\u2026", "\u2025")


def _ensure_period(text: str) -> str:
    """给新闻条目补句末句号。

    简报源文本是「标题式」的，本身不带句号：屏幕跑马灯和语音播报读出来
    都缺少语气落点。这里统一在条目末尾补一个中文句号，已带标点的不重复补。
    """
    t = text.strip()
    if not t:
        return t
    if t.endswith(_SENTENCE_END):
        return t
    return t + "\u3002"


# ---------------- 访问令牌（RLCD-SEC）----------------
# notify 服务（页面位图 / 新闻 / 室内上报）一旦暴露到公网，任何人都能拉走
# 邮件摘要、天气、会议纪要标题。所以给它加一道令牌：
#   令牌来源：notify.token 配置 → data/notify_token.txt → 自动生成并落盘(0600)
#   设备侧：OTA 响应里的 server.token → NVS "server" → 请求带 X-Notify-Token 头
def _token_path(config: dict) -> str:
    data_dir = (config or {}).get("data_dir") or "data"
    return os.path.join(data_dir, "notify_token.txt")


def load_access_token(config: dict, create: bool = True) -> str:
    """取 notify 访问令牌；没有就生成一个落盘。"""
    notify_cfg = (config or {}).get("notify") or {}
    token = str(notify_cfg.get("token") or "").strip()
    if token:
        return token
    path = _token_path(config)
    try:
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as f:
                token = f.read().strip()
            if token:
                return token
        if create:
            token = secrets.token_hex(16)
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(token)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
    except OSError:
        pass
    return token


# ---------------- 限时签名 URL（RLCD-SEC）----------------
# 设备下载播报 TTS 音频走的是 notify_player.cc 里的裸 HTTP GET，
# 那条路不带 X-Notify-Token（固件没为此改），开了 require_token 就是 401 → 播报静音。
# 所以给音频/位图 URL 加 HMAC 签名 + 过期时间：
# 链接本身即凭证，且会自动过期，比给接口开豁免安全得多。
URL_SIGN_TTL = 7200   # 2 小时：够设备排队下载，也够本机 ffprobe 测时长


def _url_sign_key(token: str) -> bytes:
    """签名密钥由访问令牌派生，和令牌本体分开，签名串泄露不等于泄露令牌。"""
    return hashlib.sha256(
        ("notify-url-sign:" + (token or "")).encode("utf-8")).digest()


class NotifyService:
    def __init__(self, config: dict, tts_provider, base_url: str, port: int = 8004):
        self.config = config
        self.tts = tts_provider
        self.base_url = base_url.rstrip("/")
        self.port = port
        self.logger = setup_logging(config)
        self.audio_dir = os.path.join(tempfile.gettempdir(), "xiaozhi-notify-audio")
        import threading
        self._main_data_lock = threading.Lock()
        self.main_data = None
        # RLCD-DEDUP: 新闻轮播序号。slot_key 记住"当前服务到哪个 10s 片"，
        # 同片内重复请求返回同一 idx，避免每条播两遍。
        self._news_lock = threading.Lock()
        self._news_slot_key = None
        self._news_idx = -1
        self.indoor = None   # 设备上报的室内温湿度 {"temp": "21.3°", "humi": "45%"}
        self.started_at = time.time()   # 系统页显示服务运行时长
        self.store = NotifyAudioStore(self.audio_dir, ttl_seconds=config.get(
            "notify", {}).get("audio_ttl_seconds", 600))
        self.default_subtitle_ms = config.get("notify", {}).get(
            "default_subtitle_interval_ms", 2000)
        # RLCD-SEC: 访问令牌。require_token=false 时先放行（灰度），
        # 设备升级到 2.7.7（会带 X-Notify-Token）后再打开。
        self.token = load_access_token(config)
        self.require_token = bool((config.get("notify") or {}).get(
            "require_token", False))

    # ---------------- 限时签名 URL（RLCD-SEC）----------------

    def signed_path(self, path: str, ttl: int = URL_SIGN_TTL) -> str:
        """给内部路径加签名，返回带 exp/sig 查询串的路径。

        签名只覆盖路径本身，所以换域名/IP 访问同一个链接仍然有效；
        exp 用服务端自己的时钟，设备时钟不准也不影响校验。
        """
        exp = int(time.time()) + int(ttl)
        sig = hmac.new(_url_sign_key(self.token),
                       f"{path}|{exp}".encode("utf-8"),
                       hashlib.sha256).hexdigest()
        return f"{path}?exp={exp}&sig={sig}"

    def verify_signed_path(self, path: str, exp: str, sig: str) -> bool:
        """校验限时签名：未过期 + 签名匹配（常量时间比较）。"""
        try:
            exp_i = int(exp)
        except (TypeError, ValueError):
            return False
        if exp_i < int(time.time()):
            return False
        expect = hmac.new(_url_sign_key(self.token),
                          f"{path}|{exp_i}".encode("utf-8"),
                          hashlib.sha256).hexdigest()
        return hmac.compare_digest(str(sig or ""), expect)

    # ---------------- 新闻条（副区轮播） ----------------

    NEWS_INTERVAL_MS = 10_000

    def news_interval_ms(self) -> int:
        """新闻条切换间隔（毫秒）。后台「数据源与频率」页可改，立即生效。"""
        from . import page_config
        return page_config.get_int("news_interval_ms")

    def news_slot_path(self, slot_ms: int):
        """给定 10s 时间片，返回该片应显示的新闻位图路径（必要时现渲染落盘）。

        固件按 epoch 计算 slot 直接请求，所以展示顺序、更新节奏全在服务端控制，
        固件无需额外协议。同一 slot 结果缓存，避免重复渲染。
        """
        name = f"news-{slot_ms}.bin"
        full = os.path.join(self.store.root, name)
        if os.path.isfile(full):
            return full
        try:
            from . import news_feed
            from . import news_render
        except Exception as e:
            self.logger.bind(tag=TAG).error(f"news import failed: {e}")
            return None
        try:
            items = news_feed.fetch_items()
            if not items:
                return None
            idx = (slot_ms // self.news_interval_ms()) % len(items)
            it = items[idx]
            img = news_render.render(it["title"], it.get("source", ""), it.get("clock", ""))
            blob = news_render.to_1bpp(img)
            tmp = full + ".tmp"
            with open(tmp, "wb") as f:
                f.write(blob)
            os.replace(tmp, full)
            self.logger.bind(tag=TAG).info(
                f"新闻条 slot={slot_ms} idx={idx} {it['title'][:24]}")
            return full
        except Exception as e:
            self.logger.bind(tag=TAG).error(f"news slot render failed: {e}")
            return None

    def main_screen_path(self):
        """渲染主区总览（400x215@y38）并落盘为 demo.bin，供固件定时自检拉取。

        这个文件是固件拿主区位图的旧入口（2.7.3 及以前），
        新固件用 page-overview.bin，两者同一份图。
        """
        from . import pages
        full = os.path.join(self.store.root, "demo.bin")
        try:
            img = pages.render_overview(self)
            blob = pages.to_1bpp(img)
            tmp = full + ".tmp"
            with open(tmp, "wb") as f:
                f.write(blob)
            os.replace(tmp, full)
            return full
        except Exception as e:
            self.logger.bind(tag=TAG).error(f"main screen render failed: {e}")
            return full if os.path.isfile(full) else None

    def page_screen_path(self, key: str):
        """渲染分页位图并落盘为 page-<key>.bin；未知页返回 None。"""
        from . import pages
        if key not in pages.PAGE_KEYS:
            return None
        if key == "overview":
            # 总览页与 demo.bin 同一份渲染结果，复用旧入口
            return self.main_screen_path()
        full = os.path.join(self.store.root, f"page-{key}.bin")
        try:
            img = pages.render_page(key, self)
            blob = pages.to_1bpp(img)
            tmp = f"{full}.{threading.get_ident()}.tmp"
            with open(tmp, "wb") as f:
                f.write(blob)
            os.replace(tmp, full)
            return full
        except Exception as e:
            self.logger.bind(tag=TAG).error(f"page {key} render failed: {e}")
            return full if os.path.isfile(full) else None

    def set_main_data(self, data: dict) -> None:
        """外部（cron / 推送脚本）注入主区数据，下一次渲染即生效。"""
        with self._main_data_lock:
            self.main_data = data

    def news_text(self, slot_ms: int | None = None):
        """返回新闻条纯文本（UTF-8）。slot_ms 为空时取"现在"。

        文字由 LVGL 渲染，固件不再需要位图：换内容只更新字符串，
        且与字幕同一套布局，天然不会互相遮挡。
        """
        import time as _t
        if slot_ms is None:
            slot_ms = int(_t.time() / 10) * 10000
        try:
            from . import news_feed
            items = news_feed.fetch_items()
        except Exception as e:
            self.logger.bind(tag=TAG).error(f"news fetch failed: {e}")
            return None
        if not items:
            return None
        # RLCD-DEDUP: 同一时间片内重复请求必须返回同一条，否则每 2s 一次的
        # 固件轮询会命中相邻两个片，屏幕上每条新闻都"播两遍"。
        # 用单调递增的序号而不是 (slot // 10s) 直接取模：设备重启、断网
        # 重连都不会跳号，且同片内 idx 恒定。
        slot_key = slot_ms // self.news_interval_ms()
        with self._news_lock:
            if slot_key != self._news_slot_key:
                self._news_slot_key = slot_key
                self._news_idx = (self._news_idx + 1) % len(items)
            idx = self._news_idx
        it = items[idx]
        # 序号用圆圈数字 ①..⑦（U+2460..U+2466）。
        # 实测 common 字库（6845 字）只收了 ①~⑦，⑧(U+2468) 及之后缺失会画成空白，
        # 所以超过 7 条时退回 [n] 方括号写法，绝不出现空序号。
        n = idx + 1
        mark = f"\u3010{n}\u3011"   # RLCD-NEWS-MARK: 统一用【1】【2】
        # 不再带「热点」「clock」前缀（用户明确不要），序号后直接接标题。
        # 标题里的 emoji 要剥掉：点阵字体没有彩色字形，只会渲染成方框/乱码。
        text = f"{mark} {_ensure_period(_strip_emoji(it.get('title', '')))}".strip()
        self.logger.bind(tag=TAG).info(f"news text slot={slot_ms} idx={idx} {text[:30]}")
        return text

    def news_roll(self) -> str | None:
        """返回"8 条新闻拼成一句"的滚动文本，供固件整句跑马灯。

        与 news_text() 的区别：不再按 10s 时间片轮换单条，而是把全部条目
        顺序拼成一行，固件拉到一次就连续滚到底。分隔符用全角空格 U+3000：
        LVGL 的 LV_LABEL_LONG_SCROLL_CIRCULAR 遇到 \n 会分行，长句会变成
        两行滚动，所以绝不能拼换行。
        """
        try:
            from . import news_feed
            items = news_feed.fetch_items()
        except Exception as e:
            self.logger.bind(tag=TAG).error(f"news roll fetch failed: {e}")
            return None
        if not items:
            return None

        parts = []
        for idx, it in enumerate(items):
            n = idx + 1
            # RLCD-NEWS-MARK: 用户指定用【1】【2】这种格式。
            # 之前用 ①~⑦ + [8] 混排：字库只收 U+2460..U+2466，⑧ 起没有字形，
            # 第八条会渲染成 "[8]"，一条新闻里两种编号样式，很突兀。
            # 【】是 U+3010/U+3011，属 CJK 标点，basic 与 common 两套字集都收。
            mark = f"\u3010{n}\u3011"
            title = _strip_emoji(it.get("title", "")).strip()
            if not title:
                continue
            # RLCD-NEWS-PERIOD: 条目补句号，屏显与语音播报都能有落点
            parts.append(f"{mark} {_ensure_period(title)}")
        if not parts:
            return None

        text = "\u3000".join(parts)
        self.logger.bind(tag=TAG).info(
            f"news roll {len(text)} chars / {len(text.encode('utf-8'))} bytes "
            f"items={len(parts)}")
        return text

    # ---------------- 音频合成 ----------------

    def _mp3_to_ogg(self, mp3_path: str, ogg_path: str) -> None:
        """EdgeTTS 输出 mp3，设备要求单声道 Ogg Opus。"""
        cmd = [
            "ffmpeg", "-nostdin", "-y", "-loglevel", "error",
            "-i", mp3_path,
            "-c:a", "libopus", "-b:a", "32k",
            "-ac", "1", "-ar", "48000",
            # 固定 60ms 帧，对齐固件「常规包时长」，避免帧长判定的边界情况
            "-frame_duration", "60",
            "-f", "ogg", ogg_path,
        ]
        res = subprocess.run(cmd, capture_output=True, timeout=60)
        if res.returncode != 0:
            raise RuntimeError(
                "ffmpeg 转 ogg 失败: " + res.stderr.decode("utf-8", "ignore")[:400])
        if not os.path.isfile(ogg_path) or os.path.getsize(ogg_path) == 0:
            raise RuntimeError("ffmpeg 输出为空：" + ogg_path)

    def _sync_voice(self):
        """播报前按 runtime_settings 刷新音色，和对话保持一致。

        话题：对话的 TTS 在每个连接初始化时读 data/meeting_runtime.json；
        播报用的是启动时创建的共享 self.tts，创建后不会再读设置，
        所以语音指令/页面切换音色后，播报还是旧音色。
        """
        try:
            from core.meeting import runtime_settings as rs
            t = self.tts
            if t is None:
                return
            if rs.get("tts_engine") != "moss":
                return
            voice = str(rs.get("tts_moss_voice") or "").strip()
            voices = getattr(t, "voices", None)
            if (voice and hasattr(t, "voice") and voices
                    and voice in voices):
                t.voice = voice
            if hasattr(t, "prompt_audio_path"):
                cid = str(rs.get("tts_moss_clone") or "").strip()
                p = None
                if cid:
                    try:
                        from core import voice_store
                        p = voice_store.path_of(cid)
                    except Exception:
                        p = None
                t.prompt_audio_path = p if p and os.path.isfile(p) else None
        except Exception:
            pass

    async def synthesize_to_ogg(self, text: str) -> str:
        """用服务端已初始化的 TTS 合成，再转码成 Ogg Opus，返回绝对路径。"""
        self._sync_voice()
        mp3_path = self.store.new_path().replace(".ogg", ".mp3")
        ogg_path = mp3_path[:-4] + ".ogg"
        try:
            await self.tts.text_to_speak(text, mp3_path)
            if not os.path.isfile(mp3_path) or os.path.getsize(mp3_path) == 0:
                raise RuntimeError("TTS 未产生音频文件")
            await asyncio.get_running_loop().run_in_executor(
                None, self._mp3_to_ogg, mp3_path, ogg_path)
            return ogg_path
        finally:
            if os.path.isfile(mp3_path):
                try:
                    os.remove(mp3_path)
                except OSError:
                    pass

    # ---------------- 推送 ----------------

    @staticmethod
    def _auto_subtitles(text: str, interval_ms: int):
        """按中英文句末标点切分，生成字幕时间轴。"""
        import re
        parts = [p.strip() for p in re.split(r"(?<=[。！？!?\n])", text) if p.strip()]
        if not parts:
            return []
        out = []
        for i, p in enumerate(parts):
            out.append({"start_ms": i * interval_ms, "text": p})
        return out

    async def push(self, device_id: str, text: str, subtitles=None) -> dict:
        conn = registry.get(device_id)
        if conn is None:
            raise LookupError(f"设备不在线: {device_id}")

        ogg_path = await self.synthesize_to_ogg(text)
        audio_url = (f"{self.base_url}"
                     f"{self.signed_path(self.store.url_path(ogg_path))}")
        if not subtitles:
            subtitles = self._auto_subtitles(
                text, self.default_subtitle_ms)

        payload = {"type": "notify", "audio_url": audio_url}
        if subtitles:
            payload["subtitles"] = subtitles

        # 投递到目标连接所在的事件循环
        loop = getattr(conn, "loop", None)
        if loop is None or loop.is_closed():
            raise RuntimeError("目标连接的事件循环不可用")

        async def _send():
            # 2026-12-20: 设备接通知时会回一条 listen stop；先清掉残留 asr_audio，
            # 免得那一停被当成“用户说完话了”再识别一次残音、又起一轮对话。
            try:
                conn.reset_audio_states()
            except Exception:
                pass
            await conn.websocket.send(json.dumps(payload, ensure_ascii=False))

        fut = asyncio.run_coroutine_threadsafe(_send(), loop)
        await asyncio.get_running_loop().run_in_executor(None, fut.result, 10)

        # 日志里不写签名查询串：签名本身就是 2 小时有效的凭证
        self.logger.bind(tag=TAG).info(
            f"已推送 notify 到 {device_id}: {text[:30]}... "
            f"url={audio_url.split('?')[0]}")
        return {"device_id": device_id, "audio_url": audio_url,
                "bytes": os.path.getsize(ogg_path)}

    async def synthesize_only(self, text: str, subtitles=None) -> dict:
        """只合成音频、返回可下载 URL，不做推送。

        MQTT 网关模式下设备不在 registry 里（连接挂在网关侧），
        由调用方拿到 audio_url 后走网关 /api/notify 下发。
        """
        ogg_path = await self.synthesize_to_ogg(text)
        audio_url = (f"{self.base_url}"
                     f"{self.signed_path(self.store.url_path(ogg_path))}")
        if not subtitles:
            subtitles = self._auto_subtitles(text, self.default_subtitle_ms)
        payload = {"type": "notify", "audio_url": audio_url}
        if subtitles:
            payload["subtitles"] = subtitles
        return {"audio_url": audio_url, "bytes": os.path.getsize(ogg_path),
                "message": payload}

    def _gateway_cfg(self):
        cfg = (self.config.get("notify") or {}).get("gateway") or {}
        return cfg

    @staticmethod
    def _signature_key():
        """从网关 .env 读 MQTT_SIGNATURE_KEY。"""
        path = os.path.expanduser(
            "~/Documents/esp32/xiaozhi-mqtt-gateway/.env")
        try:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    if line.startswith("MQTT_SIGNATURE_KEY="):
                        return line.split("=", 1)[1].strip()
        except Exception:
            pass
        return ""

    async def gateway_notify(self, text: str):
        """MQTT 网关模式下的主动播报：合成音频后推给网关 /api/notify。

        设备连接挂在网关侧，不在本进程的 registry 里，broadcast 会是空列表，
        必须走这条路径才能在设备空闲时也能出声。
        """
        cfg = self._gateway_cfg()
        client_id = cfg.get("client_id")
        if not client_id:
            return None
        base = cfg.get("url", "http://127.0.0.1:8007")
        key = cfg.get("signature_key") or self._signature_key()
        if not key:
            return None
        info = await self.synthesize_only(text)
        token = hashlib.sha256(
            (datetime.now().strftime("%Y-%m-%d") + key).encode("utf-8")
        ).hexdigest()
        body = json.dumps({"clientId": client_id,
                           "message": info["message"]}).encode("utf-8")

        def _post():
            req = urllib.request.Request(
                base.rstrip("/") + "/api/notify", data=body,
                headers={"Content-Type": "application/json",
                         "Authorization": "Bearer " + token})
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode("utf-8"))

        return await asyncio.to_thread(_post)

    async def broadcast(self, text: str, subtitles=None) -> list:
        results = []
        for device_id in registry.device_ids():
            try:
                results.append(await self.push(device_id, text, subtitles))
            except Exception as e:  # 单台失败不影响其它
                results.append({"device_id": device_id, "error": str(e)})
        return results


# ---------------- HTTP 层 ----------------

def _make_handler(service: NotifyService):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            service.logger.bind(tag=TAG).debug(fmt % args)

        # ---- 访问令牌校验（RLCD-SEC）----
        def _client_token(self) -> str:
            tok = (self.headers.get("X-Notify-Token") or
                   self.headers.get("x-notify-token") or "").strip()
            if not tok:
                from urllib.parse import urlparse, parse_qs
                q = parse_qs(urlparse(self.path).query)
                tok = (q.get("token") or [""])[0].strip()
            return tok

        def _authorized(self, path: str) -> bool:
            if path == "/health":
                return True
            if not service.require_token:
                return True
            if not service.token:
                return False
            tok = self._client_token()
            if tok and hmac.compare_digest(tok, service.token):
                return True
            # 限时签名 URL：设备下载播报音频/位图走的是裸 GET，不带令牌头，
            # 所以允许 exp+sig 有效的链接通过（2 小时后自动失效）。
            from urllib.parse import urlparse, parse_qs
            q = parse_qs(urlparse(self.path).query)
            exp = (q.get("exp") or [""])[0]
            sig = (q.get("sig") or [""])[0]
            if exp and sig:
                return service.verify_signed_path(path, exp, sig)
            return False

        def _json(self, code: int, obj):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _screen(self):
            """POST /screen：body 为 1bpp 裸数据（行优先 MSB），落盘后返回可供设备下载的 URL。

            查询参数：w/h 分辨率，y 起始行（默认 38）。设备只下载、不解码。
            """
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length <= 0:
                    return self._json(400, {"error": "empty body"})
                raw = self.rfile.read(length)
            except Exception as e:
                return self._json(400, {"error": f"read failed: {e}"})

            from urllib.parse import urlparse, parse_qs
            q = parse_qs(urlparse(self.path).query)
            try:
                w = int(q.get("w", ["400"])[0])
                h = int(q.get("h", ["215"])[0])
                y = int(q.get("y", ["38"])[0])
            except ValueError:
                return self._json(400, {"error": "bad w/h/y"})

            expect = ((w + 7) // 8) * h
            if len(raw) != expect:
                return self._json(400, {
                    "error": f"size mismatch: got {len(raw)}, expect {expect}"})

            name = f"screen-{uuid.uuid4().hex}.bin"
            full = os.path.join(service.store.root, name)
            with open(full, "wb") as f:
                f.write(raw)

            # 位图 URL 同样带限时签名：谁下载都算凭证，2 小时后失效
            url = (f"{service.base_url}"
                   f"{service.signed_path('/notify_audio/' + name)}")
            payload = {"type": "screen", "bitmap_url": url,
                       "format": "1bpp", "width": w, "height": h, "y": y}
            service.logger.bind(tag=TAG).info(
                f"发屏幕位图: {w}x{h}@y{y} {len(raw)}B url={url}")
            return self._json(200, {"ok": True, "bytes": len(raw),
                                    "url": url, "message": payload})

        def _indoor(self):
            """POST /api/indoor?t=21.3&h=45.2 设备上报室内温湿度"""
            from urllib.parse import urlparse, parse_qs
            q = parse_qs(urlparse(self.path).query)
            try:
                t = float(q.get("t", [""])[0])
                h = float(q.get("h", [""])[0])
            except (ValueError, TypeError):
                return self._json(400, {"error": "bad t/h"})
            if not (-40 <= t <= 80) or not (0 <= h <= 100):
                return self._json(400, {"error": "out of range"})
            service.indoor = {"temp": f"{t:.1f}°", "humi": f"{h:.0f}%"}
            service.logger.bind(tag=TAG).info(f"indoor reported t={t:.1f} h={h:.1f}")
            return self._json(200, {"ok": True})

        def do_GET(self):
            path = self.path.split("?")[0]
            if not self._authorized(path):
                return self._json(401, {"error": "unauthorized"})
            # 设备每 60s 拉一次主区位图，这里记下它的来源 IP ——
            # 通知服务进程看不到设备的 WS 连接（那在 MQTT 网关进程里），
            # 靠这个反推"设备在线 + IP"，供系统页显示。
            if path.startswith("/notify_audio/page-") or path == "/notify_audio/demo.bin":
                try:
                    from core.notify import device_info as _di
                    _di.note_seen(self.client_address[0])
                except Exception:
                    pass
            if path == "/health":
                return self._json(200, {"ok": True, "tts": service.tts is not None})
            if path == "/devices":
                return self._json(
                    200, {"devices": list(registry.device_ids())})
            if path == "/api/indoor-data":
                return self._json(200, {"indoor": service.indoor})
            if path == "/pages":
                from . import pages as _pages
                return self._json(200, {"pages": [
                    {"key": k, "title": t,
                     "url": f"{service.base_url}/notify_audio/page-{k}.bin"}
                    for k, t in _pages.PAGES
                ]})
            if path.startswith("/notify_audio/"):
                name = path[len("/notify_audio/"):]
                # 新闻条按时间片命名 news-<slot_ms>.bin，固件按当前 epoch 直接取，
                # 服务端实时算该日期该条，落盘复用同一份 store。
                # 新闻纯文本：news-<slot>.txt，固件用 LVGL 文字直接显示（不再走位图）
                # 主区位图：固件定时自检拉取，服务端按需渲染（不再依赖人工预放文件）
                if name == "demo.bin":
                    full = service.main_screen_path()
                    if full is None or not os.path.isfile(full):
                        return self._json(503, {"error": "main screen unavailable"})
                    with open(full, "rb") as f:
                        body = f.read()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if name == "news.txt" or name == "news-latest.txt":
                    txt = service.news_text()
                    if txt is None:
                        return self._json(503, {"error": "news unavailable"})
                    body = txt.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if name == "news-roll.txt":
                    txt = service.news_roll()
                    if txt is None:
                        return self._json(503, {"error": "news unavailable"})
                    body = txt.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if name.startswith("news-") and name.endswith(".txt"):
                    try:
                        slot_ms = int(name[5:-4])
                    except ValueError:
                        return self._json(400, {"error": "bad slot"})
                    txt = service.news_text(slot_ms)
                    if txt is None:
                        return self._json(503, {"error": "news unavailable"})
                    body = txt.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if name.startswith("news-") and name.endswith(".bin"):
                    try:
                        slot_ms = int(name[5:-4])
                    except ValueError:
                        return self._json(400, {"error": "bad slot"})
                    full = service.news_slot_path(slot_ms)
                    if full is None:
                        return self._json(503, {"error": "news unavailable"})
                elif name.startswith("page-") and name.endswith(".bin"):
                    # 分页主区位图：page-<key>.bin，按需现渲染
                    full = service.page_screen_path(name[5:-4])
                    if full is None:
                        return self._json(404, {"error": "unknown page"})
                else:
                    full = service.store.resolve(name)
                if full is None:
                    return self._json(404, {"error": "not found"})
                try:
                    size = os.path.getsize(full)
                    ctype = ("image/x-bmp-1bpp" if full.endswith(".bin")
                             else "audio/ogg")
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(size))
                    self.end_headers()
                    with open(full, "rb") as f:
                        while chunk := f.read(16384):
                            self.wfile.write(chunk)
                except OSError as e:
                    return self._json(500, {"error": str(e)})
                return
            return self._json(404, {"error": "not found"})

        def do_POST(self):
            path = self.path.split("?")[0]
            if not self._authorized(path):
                return self._json(401, {"error": "unauthorized"})
            if path == "/screen":
                return self._screen()
            if path == "/api/indoor":
                return self._indoor()
            if path != "/notify":
                return self._json(404, {"error": "not found"})
            try:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length else b"{}"
                req = json.loads(raw.decode("utf-8"))
            except Exception as e:
                return self._json(400, {"error": f"bad request: {e}"})

            text = (req.get("text") or "").strip()
            if not text:
                return self._json(400, {"error": "text is required"})
            if len(text) > service.config.get("notify", {}).get("max_text_len", 300):
                return self._json(400, {"error": "text too long"})

            device_id = req.get("device_id")
            subtitles = req.get("subtitles")
            dry_run = bool(req.get("dry_run"))

            main_loop = service.main_loop
            if main_loop is None or main_loop.is_closed():
                return self._json(503, {"error": "server loop unavailable"})

            async def run():
                if dry_run:
                    return [await service.synthesize_only(text, subtitles)]
                if device_id:
                    return [await service.push(device_id, text, subtitles)]
                return await service.broadcast(text, subtitles)

            fut = asyncio.run_coroutine_threadsafe(run(), main_loop)
            try:
                results = fut.result(timeout=60)
            except LookupError as e:
                return self._json(404, {"error": str(e)})
            except Exception as e:
                return self._json(500, {"error": str(e)})
            return self._json(200, {"ok": True, "results": results})

    return Handler


class NotifyHTTPThread(threading.Thread):
    def __init__(self, service: NotifyService):
        super().__init__(daemon=True, name="notify-http")
        self.service = service
        self.httpd = ThreadingHTTPServer(
            ("0.0.0.0", service.port), _make_handler(service))

    def run(self):
        self.service.logger.bind(tag=TAG).info(
            f"播报接口监听 http://0.0.0.0:{self.service.port} "
            f"(POST /notify, GET /devices, GET /notify_audio/<f>)")
        self.httpd.serve_forever()

    def shutdown(self):
        try:
            self.httpd.shutdown()
        except Exception:
            pass


def start(config: dict, tts_provider, main_loop, base_url: str = None,
          port: int = None) -> NotifyService:
    """由 app.py 调用：起 HTTP 线程并返回 service 实例。"""
    notify_cfg = config.get("notify", {})
    if port is None:
        port = notify_cfg.get("port", 8004)
    if base_url is None:
        host = notify_cfg.get("public_host") or "127.0.0.1"
        base_url = f"http://{host}:{int(port)}"

    service = NotifyService(config, tts_provider, base_url, int(port))
    service.main_loop = main_loop
    global _CURRENT_SERVICE
    _CURRENT_SERVICE = service
    thread = NotifyHTTPThread(service)
    thread.start()
    service.thread = thread

    # 定期清理过期音频
    async def _prune_loop():
        while True:
            await asyncio.sleep(300)
            service.store.prune()

    try:
        asyncio.get_running_loop().create_task(_prune_loop())
    except RuntimeError:
        pass

    # 主区数据周期刷新。
    # 原实现只在 main_data 为 None 时抓一次，之后永不更新 —— 设备每 5 分钟来拉
    # 位图，拿到的永远是开机那一刻的天气/日程/行情。这里补上真正的刷新循环。
    async def _main_feed_loop():
        from . import main_feed
        from . import page_config
        # 股票：交易时段 30 秒，非交易 5 分钟；天气 15 分钟；日程 5 分钟。
        # 取三者最小间隔轮询，内部再按各自到期时间决定是否真抓。
        import time as _t

        def _in_trading() -> bool:
            now = _t.localtime()
            if now.tm_wday >= 5:
                return False
            hm = now.tm_hour * 60 + now.tm_min
            return (9 * 60 + 15) <= hm <= (11 * 60 + 30) or (13 * 60) <= hm <= (15 * 60)

        last = {"quotes": 0.0, "weather": 0.0, "calendar": 0.0}
        while True:
            try:
                now = _t.time()
                data = dict(service.main_data or {})
                changed = False

                q_gap = (page_config.get_int("quotes_trading_sec")
                         if _in_trading()
                         else page_config.get_int("quotes_off_sec"))
                if now - last["quotes"] >= q_gap:
                    try:
                        quotes, e = main_feed.fetch_quotes()
                        if not e:
                            data["indices"] = quotes["indices"]
                            data["stocks"] = quotes["stocks"]
                            changed = True
                        last["quotes"] = now
                    except Exception as e:
                        service.logger.bind(tag=TAG).warning(f"quotes refresh failed: {e}")

                if now - last["weather"] >= page_config.get_int("weather_main_sec"):
                    try:
                        wx, e = main_feed.fetch_weather()
                        if not e:
                            data["weather"] = wx
                            changed = True
                        last["weather"] = now
                    except Exception as e:
                        service.logger.bind(tag=TAG).warning(f"weather refresh failed: {e}")

                if now - last["calendar"] >= page_config.get_int("calendar_refresh_sec"):
                    try:
                        ev, e = main_feed.fetch_calendar()
                        if not e:
                            data["events"] = ev
                            changed = True
                        last["calendar"] = now
                    except Exception as e:
                        service.logger.bind(tag=TAG).warning(f"calendar refresh failed: {e}")

                if changed:
                    service.set_main_data(data)
            except Exception as e:
                service.logger.bind(tag=TAG).error(f"main feed loop error: {e}")
            await asyncio.sleep(page_config.get_int("main_loop_sec"))

    async def _run_scheduled_job(job):
        """执行一条到点任务：say 直接播报（不过 LLM）；skill 跑 task 型技能。"""
        from core import skills, skill_runner
        say_text = str(job.get("say") or "").strip()
        if say_text:
            spoken = "none"
            try:
                res = await service.broadcast(say_text)
                if res:
                    spoken = "registry"
                else:
                    res = await service.gateway_notify(say_text)
                    if res:
                        spoken = "gateway"
            except Exception as e:
                service.logger.bind(tag=TAG).warning(
                    "say %s failed: %s" % (job.get("name"), e))
            service.logger.bind(tag=TAG).info(
                "say fired: %s -> %s via %s" % (
                    job.get("name"), say_text[:80], spoken))
            if spoken == "none":
                try:
                    from core.notify import pending
                    pending.add(say_text, str(job.get("name") or ""))
                    return "设备不在线，已挂起：上线后自动补播"
                except Exception:
                    return "播报失败（通知服务/网关未下发）"
            return "已播报：" + say_text[:120]
        sid = str(job.get("skill") or "")
        sk = skills.get(sid)
        if not sk or str(sk.get("kind")) != "task" or not sk.get("enabled", True):
            return "技能不存在/未启用/不是 task 型：%s" % sid
        out = await skill_runner.run(sk, service.config)
        return (out or "")[:200]

    async def _schedule_loop():
        """统一的定时与提醒调度（data/cron.json）。

        每条任务的触发是 expr（cron 周期）或 once（一次性）；到点后：
          say   → 直接播报固定文本（不经过 LLM）
          skill → 跑 task 型技能（LLM + 工具）
        """
        from core import cron_store
        while True:
            try:
                jobs = cron_store.load()
                now = datetime.now()
                stamp = now.strftime("%Y-%m-%d %H:%M")
                changed = False
                for job in jobs:
                    if not job.get("enabled", True):
                        continue
                    once_s = str(job.get("once") or "").strip()
                    if once_s or (not job.get("expr")
                                  and (job.get("say") or job.get("skill"))):
                        dt = cron_store.parse_once(once_s)
                        if not dt or job.get("done"):
                            continue
                        if now < dt:
                            continue
                    else:
                        if not cron_store.cron_match(job.get("expr") or "", now):
                            continue
                        if job.get("last_run") == stamp:
                            continue
                    job["last_run"] = stamp
                    cron_store.save(jobs)   # 先落盘防重复
                    try:
                        out = await _run_scheduled_job(job)
                        job["last_result"] = (out or "")[:200]
                    except Exception as e:
                        job["last_result"] = ("失败：" + str(e))[:200]
                        service.logger.bind(tag=TAG).warning(
                            "schedule %s failed: %s" % (job.get("name"), e))
                    if once_s or not job.get("expr"):
                        job["done"] = True
                    changed = True
                    cron_store.save(jobs)
                if changed:
                    cron_store.save(jobs)
            except Exception as e:
                service.logger.bind(tag=TAG).error("schedule loop error: %s" % e)
            await asyncio.sleep(20)

    try:
        asyncio.get_running_loop().create_task(_main_feed_loop())
    except RuntimeError:
        pass
    try:
        asyncio.get_running_loop().create_task(_schedule_loop())
    except RuntimeError:
        pass

    async def _mail_loop():
        """有 IMAP 凭据时每 5 分钟刷新一次重要邮件缓存（不依赖 OpenClaw）。"""
        from core.notify import mail_feed
        while True:
            try:
                if mail_feed.has_imap_credentials():
                    rows, err = await asyncio.to_thread(mail_feed.refresh)
                    if err:
                        service.logger.bind(tag=TAG).warning(
                            "mail refresh: %s" % err)
            except Exception as e:
                service.logger.bind(tag=TAG).error("mail loop error: %s" % e)
            await asyncio.sleep(300)

    try:
        asyncio.get_running_loop().create_task(_mail_loop())
    except RuntimeError:
        pass

    return service
