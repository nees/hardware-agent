#!/usr/bin/env python3
"""重要邮件：读 Gmail「重要」邮箱（IMAP 直连，或退回 Mail.app AppleScript）。

两路来源：
  - 配了 data/mail.json 的 email + app_password → imaplib 直连 imap.gmail.com:993，
    不需要 OpenClaw、不碰 TCC；
  - 没配凭据 → 退回 Mac mini 上 Mail.app 的 AppleScript（原方案；但 AppleEvent 授权
    只给 OpenClaw 命令上下文，由那条 "重要邮件缓存刷新" automation 每 5 分钟跑）。

fetch_important() 永远只读缓存 data/mail_cache.json（页面渲染毫秒级）。

data/mail.json：
    {"email": "chinaevan@gmail.com", "app_password": "xxxx xxxx xxxx xxxx",
     "mailbox": "重要", "scan": 30}
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from datetime import datetime

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CONF = os.path.join(BASE, "data", "mail.json")
CACHE = os.path.join(BASE, "data", "mail_cache.json")
DEFAULTS = {"account": "谷歌", "mailbox": "重要", "scan": 30,
            "email": "", "app_password": ""}

_SCRIPT = """
with timeout of 15 seconds
tell application "Mail"
  set out to ""
  repeat with mb in mailboxes of account "%(account)s"
    if (name of mb) is "%(mailbox)s" then
      set n to count of messages of mb
      if n > %(scan)d then set n to %(scan)d
      repeat with i from 1 to n
        set m to message i of mb
        set out to out & (date received of m as string) & "||" & (sender of m) & "||" & (subject of m) & "||" & (read status of m as string) & linefeed
      end repeat
    end if
  end repeat
  return out
end tell
end timeout
"""

_DATE_RE = re.compile(r"(\d{4})年(\d{1,2})月(\d{1,2})日.*?(\d{1,2}):(\d{2})")


def _cfg() -> dict:
    cfg = dict(DEFAULTS)
    try:
        with open(CONF, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            for k in DEFAULTS:
                if d.get(k) not in (None, ""):
                    cfg[k] = d[k]
    except Exception:
        pass
    return cfg


def _run(script: str) -> tuple[str, str]:
    p = subprocess.run(["osascript", "-e", script], capture_output=True,
                       text=True, timeout=25)
    return p.stdout or "", (p.stderr or "").strip()


def _sender_name(raw: str) -> str:
    raw = (raw or "").strip().strip('"')
    m = re.match(r"^(.*?)\s*<[^>]+>", raw)
    if m and m.group(1).strip():
        return m.group(1).strip().strip('"')
    return raw


def _parse(out: str) -> list[dict]:
    today = datetime.now().date()
    rows = []
    for line in out.splitlines():
        parts = line.split("||", 3)
        if len(parts) < 4:
            continue
        dstr, sender, subject, read = parts
        subject = subject.replace("\n", " ").strip() or "(无主题)"
        m = _DATE_RE.search(dstr)
        ts = 0.0
        tstr = ""
        if m:
            y, mo, d, hh, mm = (int(x) for x in m.groups())
            dt = datetime(y, mo, d, hh, mm)
            tstr = f"{hh:02d}:{mm:02d}" if dt.date() == today else f"{mo}/{d}"
            ts = dt.timestamp()
        rows.append({
            "from": _sender_name(sender),
            "subject": subject,
            "time": tstr,
            "unread": read.strip().lower() == "false",
            "ts": ts,
        })
    rows.sort(key=lambda r: r["ts"], reverse=True)
    return rows


def has_imap_credentials() -> bool:
    c = _cfg()
    return bool(str(c.get("email") or "").strip()
                and str(c.get("app_password") or "").strip())


def _decode_header_value(raw) -> str:
    try:
        from email.header import decode_header
        parts = decode_header(raw or "")
        out = []
        for txt, enc in parts:
            if isinstance(txt, bytes):
                out.append(txt.decode(enc or "utf-8", "replace"))
            else:
                out.append(txt)
        return "".join(out).replace("\n", " ").strip()
    except Exception:
        return str(raw or "").strip()


def _imap_utf7_encode(s: str) -> str:
    """IMAP modified UTF-7 编码（邮箱名的线上格式，如 重要 -> &kc2Lbg-）。"""
    import base64
    out = []
    buf = []

    def flush():
        if buf:
            b = "".join(buf).encode("utf-16-be")
            out.append("&" + base64.b64encode(b).decode("ascii").rstrip("=").replace("/", ",") + "-")
            buf.clear()

    for ch in s:
        o = ord(ch)
        if ch == "&":
            flush()
            out.append("&-")
        elif 0x20 <= o <= 0x7E:
            flush()
            out.append(ch)
        else:
            buf.append(ch)
    flush()
    return "".join(out)


def _imap_utf7_decode(s: str) -> str:
    import base64
    out = []
    i = 0
    while i < len(s):
        if s[i] == "&":
            j = s.find("-", i)
            if j == -1:
                break
            if j == i + 1:
                out.append("&")
            else:
                b64 = s[i + 1:j].replace(",", "/")
                pad = (-len(b64)) % 4
                try:
                    out.append(base64.b64decode(b64 + "=" * pad).decode("utf-16-be"))
                except Exception:
                    pass
            i = j + 1
        else:
            out.append(s[i])
            i += 1
    return "".join(out)


def _imap_refresh(cfg):
    """IMAP 直连 Gmail：返回 (rows, err)。"""
    import imaplib
    import email as _email
    from email.utils import parsedate_to_datetime

    user = str(cfg.get("email") or "").strip()
    pwd = str(cfg.get("app_password") or "").replace(" ", "").strip()
    mailbox = str(cfg.get("mailbox") or "重要").strip()
    try:
        scan = max(1, min(60, int(cfg.get("scan") or 30)))
    except Exception:
        scan = 30
    try:
        M = imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=20)
        M.login(user, pwd)
    except Exception as e:
        return [], "imap 登录失败: %s" % str(e)[:120]
    try:
        # Gmail 的「重要」标签：LIST 拿到的是 modified UTF-7 的线上名（[Gmail]/&kc2Lbg-），
        # 比之前先解码看着比，再拿线上名去 SELECT（imaplib 只认 ASCII）
        sel = None
        try:
            typ, data = M.list()
            for line in (data or []):
                s = (line.decode("utf-8", "replace") if isinstance(line, bytes)
                     else str(line))
                raw = s.rsplit(' "/" ', 1)[-1].strip().strip('"')
                if not raw:
                    continue
                name = _imap_utf7_decode(raw)
                if name == mailbox or mailbox in name or "Important" in name or "重要" in name:
                    sel = raw
                    break
        except Exception:
            sel = None
        if not sel:
            sel = _imap_utf7_encode(mailbox)
        quoted = '"' + sel.replace('"', "") + '"'
        typ, dat = M.select(quoted, readonly=True)
        if typ != "OK":
            try:
                M.logout()
            except Exception:
                pass
            return [], "imap 选择邮箱失败: %s" % (str(dat[0] if dat else sel)[:100])
        typ, dat = M.search(None, "ALL")
        ids = (dat[0] or b"").split() if dat else []
        ids = ids[-scan:]
        rows = []
        today = datetime.now().date()
        for mid in ids:
            try:
                typ, msgdat = M.fetch(mid, "(FLAGS BODY.PEEK[])")
                if typ != "OK" or not msgdat:
                    continue
                raw = None
                flags = ""
                for part in msgdat:
                    if isinstance(part, tuple) and len(part) >= 2:
                        head = (part[0].decode("utf-8", "replace")
                                if isinstance(part[0], bytes) else str(part[0]))
                        flags = head
                        raw = part[1]
                        break
                if not raw:
                    continue
                msg = _email.message_from_bytes(raw)
                subject = _decode_header_value(msg.get("Subject")) or "(无主题)"
                sender = _decode_header_value(msg.get("From"))
                dt = None
                try:
                    dt = parsedate_to_datetime(msg.get("Date"))
                except Exception:
                    dt = None
                ts = dt.timestamp() if dt else 0.0
                tstr = ""
                if dt:
                    tstr = ("%02d:%02d" % (dt.hour, dt.minute)
                            if dt.date() == today
                            else "%d/%d" % (dt.month, dt.day))
                rows.append({
                    "from": _sender_name(sender),
                    "subject": subject[:200],
                    "time": tstr,
                    "unread": "\\Seen" not in flags,
                    "ts": ts,
                })
            except Exception:
                continue
        rows.sort(key=lambda r: r["ts"], reverse=True)
        try:
            M.logout()
        except Exception:
            pass
        return rows, None
    except Exception as e:
        try:
            M.logout()
        except Exception:
            pass
        return [], "imap: %s" % str(e)[:120]


def _write_cache(rows):
    try:
        tmp = CACHE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"ts": time.time(), "items": rows}, f, ensure_ascii=False)
        os.replace(tmp, CACHE)
        return None
    except Exception as e:
        return "cache: %s" % str(e)[:80]


def refresh():
    """跑一次刷新并写缓存。返回 (rows, err)。

    有 IMAP 凭据 → imaplib 直连 Gmail；否则退回 Mail.app AppleScript。
    """
    cfg = _cfg()
    if has_imap_credentials():
        rows, err = _imap_refresh(cfg)
        if err:
            return [], err
        werr = _write_cache(rows)
        if werr:
            return rows, werr
        return rows, None
    try:
        out, err = _run(_SCRIPT % cfg)
    except Exception as e:
        return [], f"mail: {str(e)[:100]}"
    if err and not out:
        return [], f"mail: {err[:100]}"
    rows = _parse(out)
    werr = _write_cache(rows)
    if werr:
        return rows, werr
    return rows, None


def fetch_important(limit: int = 5):
    """页面用：只读缓存，返回 (items, err)。"""
    try:
        with open(CACHE, encoding="utf-8") as f:
            d = json.load(f)
        items = d.get("items") or []
        return items[:limit], None
    except Exception:
        return [], "mail cache missing"


if __name__ == "__main__":
    rows, err = refresh()
    print(f"mail refresh: {len(rows)} items, err={err}")
