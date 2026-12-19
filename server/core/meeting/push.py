# -*- coding: utf-8 -*-
"""把会议纪要推送到微信生态（企业微信群机器人）。

企业微信群机器人支持两种消息：
    markdown  文本消息，长度上限 4096 字节
    file      文件消息，需要先 upload_media 拿到 media_id

这里两种都用上：先发一段摘要 markdown，再把整份 .md 作为文件发出去，
这样接收方在微信/企微里拿到的是完整文档，而不是一个打不开的局域网链接。

配置放在 data/meeting_push.json：
    {
      "wecom_webhook": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxx",
      "wecom_secret": "机器人安全设置里的 Secret（没有就留空）"
    }
"""
import base64
import hashlib
import io
import json
import os
import time
import urllib.parse
import urllib.request
import uuid

TAG = __name__

CFG_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "data", "meeting_push.json")

MARKDOWN_LIMIT = 4000


def _load_cfg():
    try:
        if os.path.isfile(CFG_PATH):
            with io.open(CFG_PATH, encoding="utf-8") as f:
                return json.load(f) or {}
    except Exception:
        pass
    return {}


def _sign(secret: str, ts: str) -> str:
    """企微机器人签名：timestamp + secret 拼接后 sha1 再 base64。"""
    raw = "%s\n%s" % (ts, secret)
    return base64.b64encode(
        hashlib.sha1(raw.encode("utf-8")).digest()).decode("ascii")


def _webhook_url(cfg: dict) -> str:
    url = (cfg.get("wecom_webhook") or "").strip()
    if not url:
        return ""
    secret = (cfg.get("wecom_secret") or "").strip()
    if secret:
        ts = str(int(time.time()))
        sign = _sign(secret, ts)
        parts = urllib.parse.urlsplit(url)
        q = dict(urllib.parse.parse_qsl(parts.query))
        q["timestamp"] = ts
        q["sign"] = sign
        url = urllib.parse.urlunsplit(
            (parts.scheme, parts.netloc, parts.path,
             urllib.parse.urlencode(q), parts.fragment))
    return url


def _post_json(url: str, payload: dict, timeout: int = 15):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=data,
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _upload_file(url: str, path: str, timeout: int = 30):
    """把本地文件上传成企微素材，返回 media_id。"""
    key = ""
    try:
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        key = q.get("key", "")
    except Exception:
        pass
    if not key:
        return ""
    boundary = "----openclaw%s" % uuid.uuid4().hex
    name = os.path.basename(path)
    with open(path, "rb") as f:
        content = f.read()
    body = b"".join([
        ("--%s\r\n" % boundary).encode(),
        ('Content-Disposition: form-data; name="media"; filename="%s"\r\n'
         % name).encode("utf-8"),
        b"Content-Type: application/octet-stream\r\n\r\n",
        content,
        ("\r\n--%s--\r\n" % boundary).encode(),
    ])
    upload_url = ("https://qyapi.weixin.qq.com/cgi-bin/webhook/upload_media"
                  "?key=%s&type=file" % urllib.parse.quote(key))
    req = urllib.request.Request(
        upload_url, data=body,
        headers={"Content-Type":
                 "multipart/form-data; boundary=%s" % boundary})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        res = json.loads(r.read().decode("utf-8"))
    if res.get("errcode") == 0:
        return res.get("media_id", "")
    return ""


def push_minutes(name: str, md_text: str, summary: str) -> str:
    """推送纪要。返回简短结果说明，未配置则返回空串。"""
    cfg = _load_cfg()
    url = _webhook_url(cfg)
    if not url:
        return ""
    path = os.path.join(
        os.path.expanduser("~/Documents/mynotebook/会议纪要"), name)
    try:
        content = summary.strip() or md_text.strip()[:MARKDOWN_LIMIT]
        content = content[:MARKDOWN_LIMIT]
        res = _post_json(url, {
            "msgtype": "markdown",
            "markdown": {"content": content},
        })
        if res.get("errcode") != 0:
            return "markdown 推送失败: %s" % res.get("errmsg")
        if os.path.isfile(path):
            media_id = _upload_file(url, path)
            if not media_id:
                return "摘要已推送，但文件上传失败"
            res = _post_json(url, {
                "msgtype": "file",
                "file": {"media_id": media_id},
            })
            if res.get("errcode") != 0:
                return "摘要已推送，但文件消息失败: %s" % res.get("errmsg")
        return "已推送到企业微信"
    except Exception as e:
        return "推送异常: %s" % e
