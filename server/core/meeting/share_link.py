# -*- coding: utf-8 -*-
"""会议纪要短链的限时签名（/m/{mid}?exp=...&sig=...）。

公网 nginx 只放行 /m/ 的 GET/HEAD，但现在链接本身能被任何人打开；
给路径加 HMAC 签名 + 有效期（默认 7 天）后，过期链接自动失效。

签名只覆盖路径（不含域名和查询串），所以同一链接换域名/IP 仍有效；
.txt 下载和 qr.png 各自按自己的路径单独签名。
"""
import hashlib
import hmac
import os
import secrets
import time
import urllib.parse

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
SECRET_PATH = os.path.join(REPO_ROOT, "data", "meeting_link_secret")
TTL = 7 * 24 * 3600


def _secret() -> bytes:
    try:
        if os.path.isfile(SECRET_PATH):
            with open(SECRET_PATH, encoding="utf-8") as f:
                s = f.read().strip()
            if s:
                return s.encode("utf-8")
        s = secrets.token_hex(32)
        os.makedirs(os.path.dirname(SECRET_PATH), exist_ok=True)
        with open(SECRET_PATH, "w", encoding="utf-8") as f:
            f.write(s)
        try:
            os.chmod(SECRET_PATH, 0o600)
        except OSError:
            pass
        return s.encode("utf-8")
    except OSError:
        return b"xiaozhi-meeting-link-fallback"


def sign(path: str, ttl: int = None) -> str:
    """给路径加 exp/sig 查询串，返回带签名的路径。"""
    exp = int(time.time()) + int(ttl or TTL)
    sig = hmac.new(_secret(), ("%s|%d" % (path, exp)).encode("utf-8"),
                   hashlib.sha256).hexdigest()
    return "%s?exp=%d&sig=%s" % (path, exp, sig)


def verify(path: str, exp, sig) -> bool:
    try:
        exp_i = int(exp)
    except (TypeError, ValueError):
        return False
    if exp_i < int(time.time()):
        return False
    expect = hmac.new(_secret(), ("%s|%d" % (path, exp_i)).encode("utf-8"),
                      hashlib.sha256).hexdigest()
    return hmac.compare_digest(str(sig or ""), expect)


def signed_path(mid: str, suffix: str = "", ttl: int = None) -> str:
    path = "/m/%s%s" % (urllib.parse.quote(str(mid)), suffix)
    return sign(path, ttl)


def signed_url(base: str, mid: str, suffix: str = "", ttl: int = None) -> str:
    return base.rstrip("/") + signed_path(mid, suffix, ttl)
