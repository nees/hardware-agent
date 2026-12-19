"""
播报（notify）模块 —— 让外部进程能给在线的小智设备推送一条单向语音通知。

设计要点
--------
1. 设备端只认 `{"type": "notify", "audio_url": "...", "subtitles": [...]}` 这条
   WebSocket JSON 消息（见 xiaozhi-esp32 docs/notify.md）。它收到后会先播内置
   popup 提示音（也就是"哔哔"），然后自己 HTTP 拉取 audio_url 边下边播。
2. 所以这里不需要往 WS 里塞 Opus 帧，只需要：
     a) 用服务端自己的 TTS 合成一段 Ogg Opus 文件
     b) 挂一个静态文件服务让设备能下载
     c) 给对应设备的连接发一条 notify JSON
3. ConnectionHandler 活在各自的 asyncio 事件循环里，外部线程不能直接 await。
   因此用 asyncio.run_coroutine_threadsafe 把协程投递到目标连接所在 loop。
"""

import asyncio
import os
import time
import uuid
from typing import Any, Dict, Optional

TAG = __name__


class ConnectionRegistry:
    """device_id -> ConnectionHandler 的在线连接表（线程安全）"""

    def __init__(self):
        self._conns: Dict[str, Any] = {}
        self._lock = None

    @property
    def lock(self):
        # 懒创建，避免在 import 时就绑定到某个 loop
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def register(self, device_id: str, conn: Any) -> None:
        if not device_id:
            return
        self._conns[device_id] = conn

    def unregister(self, device_id: str, conn: Any) -> None:
        if not device_id:
            return
        # 只有当前登记的仍是这条连接时才删，避免新连接被旧连接的清理逻辑误删
        if self._conns.get(device_id) is conn:
            self._conns.pop(device_id, None)

    def get(self, device_id: str) -> Optional[Any]:
        return self._conns.get(device_id)

    def list(self) -> Dict[str, Any]:
        return dict(self._conns)

    def device_ids(self):
        return list(self._conns.keys())


registry = ConnectionRegistry()


class NotifyAudioStore:
    """生成的 Ogg Opus 文件存放处 + 过期清理"""

    def __init__(self, root: str, ttl_seconds: int = 600):
        self.root = root
        self.ttl = ttl_seconds
        os.makedirs(self.root, exist_ok=True)

    def new_path(self) -> str:
        return os.path.join(self.root, f"notify-{uuid.uuid4().hex}.ogg")

    def url_path(self, full_path: str) -> str:
        return "/notify_audio/" + os.path.basename(full_path)

    def resolve(self, name: str) -> Optional[str]:
        # 只允许纯文件名，防止路径穿越
        if not name or "/" in name or "\\" in name or name.startswith("."):
            return None
        full = os.path.join(self.root, name)
        if not os.path.isfile(full):
            return None
        return full

    def prune(self) -> int:
        """删除超过 ttl 的文件，返回删除数量"""
        now = time.time()
        removed = 0
        try:
            for name in os.listdir(self.root):
                if not name.endswith((".ogg", ".bin")):
                    continue
                full = os.path.join(self.root, name)
                try:
                    if now - os.path.getmtime(full) > self.ttl:
                        os.remove(full)
                        removed += 1
                except OSError:
                    pass
        except OSError:
            pass
        return removed
