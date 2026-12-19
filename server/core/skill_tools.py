# -*- coding: utf-8 -*-
"""task 型技能可用的工具（无头 LLM 执行器用）。

工具名/参数见 TOOL_SPECS（OpenAI function calling 格式）；实际执行在 call_tool()。
"""
import asyncio
import os
import subprocess

TAG = __name__

STOCK_SKILL = os.path.expanduser(
    "~/.openclaw/workspace/main/skills/stock-watch")

TOOL_SPECS = [
    {
        "type": "function",
        "function": {
            "name": "news_list",
            "description": "获取今天的热门 AI / 科技新闻标题列表（中文优先，兜底英文）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer",
                              "description": "要几条，默认 5，最多 10"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "stock_quotes",
            "description": "获取今天的盘后行情数据（大盘指数 + 自选股涨跌）。",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "now_time",
            "description": "获取当前本地日期、时间和星期（Asia/Shanghai）。",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "weather_now",
            "description": "获取当前所在地的实时天气（天气现象、温度、体感、湿度、风力）。",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "notify_speak",
            "description": "把一段文字播报出去：TTS 合成后推送到小智音箱（屏幕会显示字幕）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string",
                             "description": "要播报的文本（口语化，不要 markdown）"},
                },
                "required": ["text"],
            },
        },
    },
]


def _news_list(args):
    limit = args.get("limit") or 5
    try:
        limit = max(1, min(10, int(limit)))
    except (TypeError, ValueError):
        limit = 5
    from core.notify import news_feed
    items = news_feed.fetch_items(limit=limit, force=True)
    if not items:
        return "（没抓到新闻）"
    return "\n".join("%d. %s" % (i + 1, it.get("title", ""))
                      for i, it in enumerate(items))


def _stock_quotes():
    try:
        out = subprocess.run(
            ["python3", "scripts/push.py", "post", "--dry"],
            cwd=STOCK_SKILL, capture_output=True, text=True, timeout=60)
        text = (out.stdout or "").strip()
        if text:
            return text[:4000]
        return "取行情失败：%s" % ((out.stderr or "")[:200] or "空输出")
    except Exception as e:
        return "取行情失败：%s" % str(e)[:200]


def _now_time():
    from datetime import datetime
    wk = "一二三四五六日"[datetime.now().weekday()]
    return datetime.now().strftime("%Y-%m-%d %H:%M") + " 星期" + wk


def _weather_now():
    from core.notify import main_feed
    d, e = main_feed.fetch_weather_detail()
    if not d:
        return "取天气失败：%s" % (e or "空结果")
    return ("%s，%s（体感 %s），湿度 %s，%s风；今天 %s~%s" % (
        d.get("desc") or "--", d.get("temp") or "--",
        d.get("feels") or "--", d.get("humi") or "--",
        d.get("wind") or "--", d.get("tmin") or "--",
        d.get("tmax") or "--"))


async def call_tool(name, args):
    """执行一个工具，返回给 LLM 的字符串结果。"""
    args = args or {}
    if name == "now_time":
        return _now_time()
    if name == "weather_now":
        try:
            return await asyncio.to_thread(_weather_now)
        except Exception as e:
            return "weather_now 失败：%s" % str(e)[:200]
    if name == "news_list":
        try:
            return await asyncio.to_thread(_news_list, args)
        except Exception as e:
            return "news_list 失败：%s" % str(e)[:200]
    if name == "stock_quotes":
        try:
            return await asyncio.to_thread(_stock_quotes)
        except Exception as e:
            return "stock_quotes 失败：%s" % str(e)[:200]
    if name == "notify_speak":
        text = str(args.get("text") or "").strip()
        if not text:
            return "notify_speak 失败：text 为空"
        try:
            from core.notify import notify_server
            svc = notify_server.current_service()
            if svc is None:
                return "notify_speak 失败：通知服务未启动"
            res = await svc.broadcast(text[:500])
            if not res:
                res = await svc.gateway_notify(text[:500])
            if not res:
                # 设备不在线（比如服务重启后尚未重连）：挂起，等设备上线补播
                try:
                    from core.notify import pending
                    pending.add(text[:500], "skill")
                    return "已挂起：设备不在线，上线后自动补播"
                except Exception:
                    return "notify_speak 失败：未下发（无在线连接，网关也未响应）"
            return "已播报"
        except Exception as e:
            return "notify_speak 失败：%s" % str(e)[:200]
    return "未知工具：%s" % name
