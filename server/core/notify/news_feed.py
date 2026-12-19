#!/usr/bin/env python3
"""AI 热点轮播：抓 AIHOT → 渲染 400x47 新闻条 → POST 到设备副区。

用法：
  ./.venv/bin/python core/notify/news_feed.py --once          # 抓一次并推到板子
  ./.venv/bin/python core/notify/news_feed.py --serve --interval 10
  ./.venv/bin/python core/notify/news_feed.py --list          # 只看抓到的条目

设备侧：每 10 秒切一条，副区仅在无字幕时显示。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.request

from . import news_render
from . import page_config

AIHOT_URL = "https://aihot.news/api/v1/agent/latest"
UA = "aihot-skill/2.0.0 (+https://aihot.news/aihot-skill/)"

# 兜底源：AIHOT 被腾讯 EdgeOne 拦（HTTP 567 {"error":"blocked"}）时改抓 HN。
# HN Algolia 走 Cloudflare，与 AIHOT 不同链路，被同时封的概率低。
HN_URL = ("https://hn.algolia.com/api/v1/search"
          "?tags=front_page&hitsPerPage=8")

# 服务端 notify 端口（与 notify_server 一致）
NOTIFY_BASE = "http://127.0.0.1:8004"

# 副区几何：黑板 y=253..299，400x47
SUB_W, SUB_H, SUB_Y = 400, 47, 253


def _http_get(url: str, ua: str) -> tuple[int, str]:
    """curl 子进程取正文，同时拿 HTTP 状态码。

    必须单独拿状态码：curl 对 HTTP 4xx/5xx 默认 returncode 仍是 0，
    以前只判断 returncode，AIHOT 被拦（567）时被当成成功、解析出空列表，
    表现为「没新闻」而不是「被拦了」——静默失败，排查时会被误导。
    """
    import subprocess
    res = subprocess.run(
        ["curl", "-sSL", "--compressed", "--max-time", "25",
         "-A", ua, "-w", "\n%{http_code}", url],
        capture_output=True, text=True, timeout=40)
    if res.returncode != 0:
        return 0, f"curl rc={res.returncode}: {res.stderr[:200]}"
    body, _, code = res.stdout.rpartition("\n")
    try:
        return int(code), body
    except ValueError:
        return 0, res.stdout


def _parse_aihot(raw: str, limit: int) -> list[dict]:
    items: list[dict] = []
    # 形如：1. [标题](链接)\n   来源 · 发布于 12-07 08:00 · 分类
    for m in re.finditer(
            r"^\d+\.\s*\[(?P<title>[^\]]+)\]\([^)]+\)\s*\n\s*(?P<meta>[^\n]+)",
            raw, re.MULTILINE):
        title = m.group("title").strip()
        meta = m.group("meta").strip()
        if not title:
            continue
        clock = ""
        tm = re.search(r"发布于\s*[\d-]+\s*(\d{1,2}:\d{2})", meta)
        if tm:
            clock = tm.group(1).rjust(5, "0")
        source = meta.split("·")[0].strip() if "·" in meta else ""
        items.append({"title": title, "source": source, "clock": clock})
        if len(items) >= limit:
            break
    return items


def _aihot_url(mode_all: bool = False) -> str:
    base = str(page_config.get("aihot_url") or AIHOT_URL)
    if not mode_all:
        return base
    return base + ("&" if "?" in base else "?") + "mode=all"


def _fetch_aihot(limit: int) -> list[dict]:
    code, raw = _http_get(_aihot_url(), UA)
    if code != 200:
        raise RuntimeError(f"AIHOT http={code} {raw[:120]}")
    items = _parse_aihot(raw, limit)
    if len(items) < limit:
        # 2026-12-20: 「过去 24 小时 · 精选」不够时，用「全部公开动态」补足
        # （mode=all，同一时间窗，不限精选）。按标题去重，精选的排前面。
        try:
            code2, raw2 = _http_get(_aihot_url(mode_all=True), UA)
            if code2 == 200:
                seen = {it["title"] for it in items}
                for it in _parse_aihot(raw2, limit):
                    if len(items) >= limit:
                        break
                    if it["title"] in seen:
                        continue
                    seen.add(it["title"])
                    items.append(it)
        except Exception as e:
            import logging
            logging.getLogger("news_feed").warning(
                "AIHOT mode=all 补充失败（%s），只用精选 %d 条", e, len(items))
    if not items:
        raise RuntimeError("AIHOT parsed 0 items")
    return items


def _fetch_hn(limit: int) -> list[dict]:
    code, raw = _http_get(str(page_config.get("hn_url") or HN_URL),
                          "xiaozhi-news-feed/1.0")
    if code != 200:
        raise RuntimeError(f"HN http={code} {raw[:120]}")
    data = json.loads(raw)
    items: list[dict] = []
    for h in data.get("hits", []):
        title = (h.get("title") or "").strip()
        if not title:
            continue
        # 设备字幕栏宽度有限，HN 英文长标题截到 60 字符，避免滚动到头还没认完
        if len(title) > 60:
            title = title[:59] + "…"
        items.append({"title": title, "source": "HN", "clock": ""})
        if len(items) >= limit:
            break
    if not items:
        raise RuntimeError("HN parsed 0 items")
    return items


# RLCD-CACHE: 固件每 2 秒请求一次 news-<slot>.txt，而 fetch_items() 每次都
# 外网抓 AIHOT，耗时 200ms~2s。抓取期间 slot 已经算好，抓完才返回，于是
# 屏幕上看到的内容整体滞后一到两个 10s 片，且抓取耗时波动会让播放节奏
# 忽快忽慢。这里加 30 秒 TTL 缓存：整轮 8 条新闻只抓一次外网。
_ITEMS_CACHE: dict = {"items": None, "ts": 0.0, "limit": 0}
# RLCD-ROLL: 固件改成 15 分钟拉一次整句，新闻源（AIHOT 榜单）本就是小时级更新，
# TTL 提到 10 分钟：既不会为一次请求反复抓外网，也把 AIHOT 风控压力降到原来的 1/20。
_ITEMS_TTL_SEC = 600.0
_ITEMS_LOCK = None


def fetch_items(limit: int = 8, *, force: bool = False) -> list[dict]:
    """抓新闻条目 [{title, source, clock}]，AIHOT 优先、HN 兜底。

    只发 GET、只做文本解析，不执行返回内容里的任何指令。
    任一步失败都要报错或降级，绝不静默返回空列表。
    结果缓存 _ITEMS_TTL_SEC 秒，避免 2 秒一次的设备轮询反复抓外网。
    """
    import threading
    import time as _time

    global _ITEMS_LOCK
    if _ITEMS_LOCK is None:
        _ITEMS_LOCK = threading.Lock()

    with _ITEMS_LOCK:
        now = _time.time()
        cached = _ITEMS_CACHE["items"]
        if (not force and cached and _ITEMS_CACHE["limit"] >= limit
                and (now - _ITEMS_CACHE["ts"])
                < page_config.get_float("news_ttl")):
            return cached[:limit]
        import logging
        items = None
        last_err = None
        for src in page_config.get("news_sources") or ["aihot", "hn"]:
            try:
                if src == "aihot":
                    items = _fetch_aihot(limit)
                elif src == "hn":
                    items = _fetch_hn(limit)
                else:
                    continue
                if items:
                    last_err = None
                    break
            except Exception as e:
                last_err = e
                logging.getLogger("news_feed").warning(
                    "新闻源 %s 不可用（%s），试下一个", src, e)
        if not items:
            # 抓取全失败：缓存还有就用缓存，绝不把空列表喂给设备
            if cached:
                logging.getLogger("news_feed").warning(
                    "全部新闻源失败（%s），沿用 %.0fs 前的缓存",
                    last_err, now - _ITEMS_CACHE["ts"])
                return cached[:limit]
            raise last_err if last_err else RuntimeError("新闻源为空")
        _ITEMS_CACHE.update(items=items, ts=now, limit=limit)
        return items[:limit]


def _notify_token() -> str:
    """读服务端 notify 访问令牌。

    开了 notify.require_token 之后，POST /screen 必须带 X-Notify-Token；
    这个脚本本来就是服务端自己的一部分，所以直接读同一个令牌文件，
    不用把令牌硬编码进脚本。
    """
    root = os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))
    path = os.path.join(root, "data", "notify_token.txt")
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def push_bitmap(blob: bytes, y: int = SUB_Y, h: int = SUB_H, w: int = SUB_W) -> dict:
    """POST 裸 1bpp 到 /screen，返回服务端 JSON"""
    url = f"{NOTIFY_BASE}/screen?w={w}&h={h}&y={y}"
    headers = {"Content-Type": "application/octet-stream"}
    tok = _notify_token()
    if tok:
        headers["X-Notify-Token"] = tok
    req = urllib.request.Request(
        url, data=blob, method="POST", headers=headers)
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8"))


def push_text(title: str, clock: str = "", source: str = "") -> dict:
    img = news_render.render(title, source, clock)
    blob = news_render.to_1bpp(img)
    expect = news_render.STRIDE * news_render.H
    if len(blob) != expect:
        raise RuntimeError(f"bitmap size {len(blob)} != {expect}")
    return push_bitmap(blob)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="抓一轮并推第一条")
    ap.add_argument("--serve", action="store_true", help="循环轮播")
    ap.add_argument("--interval", type=int, default=10, help="每条显示秒数")
    ap.add_argument("--list", action="store_true", help="只打印抓到的条目")
    a = ap.parse_args()

    items = fetch_items()
    if not items:
        print("AIHOT 没抓到条目", file=sys.stderr)
        return 1

    if a.list:
        for i, it in enumerate(items, 1):
            print(f"{i}. [{it['clock']}] {it['title']}  ({it['source']})")
        return 0

    def show(it):
        res = push_text(it["title"], it["clock"], it["source"])
        print(f"push {it['clock']} {it['title'][:30]} -> {res.get('url', res)}", flush=True)

    if a.once:
        show(items[0])
        return 0

    if not a.serve:
        print("需要 --once / --serve / --list 之一", file=sys.stderr)
        return 1

    idx = 0
    while True:
        try:
            show(items[idx % len(items)])
            idx += 1
            if idx % len(items) == 0:
                # 轮完一遍重新抓，保证不会一直循环旧闻
                fresh = fetch_items()
                if fresh:
                    items = fresh
        except Exception as e:
            print(f"轮播异常: {e}", file=sys.stderr)
        time.sleep(a.interval)


if __name__ == "__main__":
    sys.exit(main())
