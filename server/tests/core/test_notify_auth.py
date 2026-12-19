# -*- coding: utf-8 -*-
"""notify 访问令牌 + 限时签名 URL 的回归测试（RLCD-SEC）。

背景（2026-12-17）：
  开了 notify.require_token 之后，设备下载播报 TTS 音频的那条路
  （notify_player.cc 的裸 GET，不带 X-Notify-Token）会 401 → 播报静音。
  所以给音频/位图 URL 加 HMAC 签名 + 过期时间，链接本身就是凭证。
  这里锁死三件事：
    1. 签名 URL 能通过校验，被篡改/过期/换路径的一律拒绝；
    2. 无令牌请求 401、带令牌 200；
    3. /health 永远放行（探针不能被令牌挡住）。
"""
import os
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from core.notify import notify_server

TOKEN = "0123456789abcdef0123456789abcdef"


class _Logger:
    def bind(self, **kw):
        return self

    def debug(self, *a, **k):
        pass

    def info(self, *a, **k):
        pass

    def error(self, *a, **k):
        pass


class _Store:
    def __init__(self, root):
        self.root = root

    def resolve(self, name):
        if not name or "/" in name or name.startswith("."):
            return None
        full = os.path.join(self.root, name)
        return full if os.path.isfile(full) else None

    def url_path(self, full_path):
        return "/notify_audio/" + os.path.basename(full_path)


class _Service:
    """只实现 handler 用到的那几个接口，够测鉴权路径了。"""

    def __init__(self, tmpdir, require_token=True, token=TOKEN):
        self.require_token = require_token
        self.token = token
        self.tts = None
        self.base_url = "http://127.0.0.1:8004"
        self.logger = _Logger()
        self.config = {"notify": {}}
        self.indoor = None
        self.store = _Store(tmpdir)
        self._main = os.path.join(tmpdir, "demo.bin")
        with open(self._main, "wb") as f:
            f.write(b"\x00" * 8)

    def main_screen_path(self):
        return self._main

    def news_text(self, slot_ms=None):
        return "新闻测试"

    def news_slot_path(self, slot_ms):
        return None

    def page_screen_path(self, key):
        return None

    # 复用真实实现，避免测试里再抄一遍签名逻辑
    signed_path = notify_server.NotifyService.signed_path
    verify_signed_path = notify_server.NotifyService.verify_signed_path


@pytest.fixture()
def server(tmp_path):
    svc = _Service(str(tmp_path))
    httpd = ThreadingHTTPServer(("127.0.0.1", 0),
                                notify_server._make_handler(svc))
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}", svc
    finally:
        httpd.shutdown()
        httpd.server_close()


def _get(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def test_health_always_open(server):
    base, _ = server
    assert _get(f"{base}/health")[0] == 200


def test_without_token_is_401(server):
    base, _ = server
    assert _get(f"{base}/notify_audio/demo.bin")[0] == 401


def test_with_token_header_is_200(server):
    base, _ = server
    code, body = _get(f"{base}/notify_audio/demo.bin",
                      {"X-Notify-Token": TOKEN})
    assert code == 200
    assert len(body) == 8


def test_with_token_query_is_200(server):
    base, _ = server
    assert _get(f"{base}/notify_audio/demo.bin?token={TOKEN}")[0] == 200


def test_signed_url_is_accepted(server):
    base, svc = server
    signed = svc.signed_path("/notify_audio/demo.bin")
    assert _get(f"{base}{signed}")[0] == 200


def test_signed_url_rejected_when_tampered(server):
    base, svc = server
    signed = svc.signed_path("/notify_audio/demo.bin")
    bad = signed.replace("sig=", "sig=x")
    assert _get(f"{base}{bad}")[0] == 401


def test_signed_url_rejected_when_path_swapped(server):
    base, svc = server
    # 拿 demo.bin 的签名去取别的文件（这里换 news 文本）
    signed = svc.signed_path("/notify_audio/demo.bin")
    assert _get(f"{base}/notify_audio/news.txt?{signed.split('?')[1]}")[0] == 401


def test_signed_url_rejected_when_expired(server):
    base, svc = server
    expired = svc.signed_path("/notify_audio/demo.bin", ttl=-10)
    assert _get(f"{base}{expired}")[0] == 401


def test_signature_bound_to_token():
    """同一个令牌签名出来的链接，换个令牌就验不过。"""
    svc_a = _Service("/tmp", token=TOKEN)
    svc_b = _Service("/tmp", token="ffffffffffffffffffffffffffffffff")
    signed = svc_a.signed_path("/notify_audio/demo.bin")
    exp = signed.split("exp=")[1].split("&")[0]
    sig = signed.split("sig=")[1]
    assert svc_a.verify_signed_path("/notify_audio/demo.bin", exp, sig)
    assert not svc_b.verify_signed_path("/notify_audio/demo.bin", exp, sig)


def test_expired_signature_fails_verify():
    svc = _Service("/tmp")
    signed = svc.signed_path("/notify_audio/demo.bin", ttl=-1)
    exp = signed.split("exp=")[1].split("&")[0]
    sig = signed.split("sig=")[1]
    assert not svc.verify_signed_path("/notify_audio/demo.bin", exp, sig)


def test_require_token_false_allows_anonymous(tmp_path):
    svc = _Service(str(tmp_path), require_token=False)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0),
                                notify_server._make_handler(svc))
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        assert _get(f"{base}/notify_audio/demo.bin")[0] == 200
    finally:
        httpd.shutdown()
        httpd.server_close()

