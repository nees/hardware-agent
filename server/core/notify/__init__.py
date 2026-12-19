"""
把 notify 播报服务接到 websocket_server 上：
  · 每个设备连接建立时登记进 registry
  · 断开时注销

用法：在 core/websocket_server.py 里
    from core.notify import registry as notify_registry
把 _handle_connection 里的 `await handler.handle_connection(websocket)`
前后各加一行（见 patches/README）。
"""

import weakref

from core.notify.registry import registry

TAG = __name__


def attach(server):
    """给 WebSocketServer 实例打上 notify 需要的钩子；幂等。"""
    if getattr(server, "_notify_attached", False):
        return server
    server._notify_attached = True
    server.notify_registry = registry
    return server


class ConnectionGuard:
    """上下文管理器：保证连接注册/注销成对发生。"""

    def __init__(self, device_id, handler):
        self.device_id = device_id
        self.handler = handler

    def __enter__(self):
        registry.register(self.device_id, self.handler)
        return self

    def __exit__(self, *exc):
        registry.unregister(self.device_id, self.handler)
        return False
