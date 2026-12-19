import asyncio
import os
import subprocess
import time
from datetime import datetime, timedelta

from plugins_func.register import register_function, ToolType, ActionResponse, Action

TAG = __name__

STORE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "data", "cron.json")   # 统一进「定时与提醒」表（once + say）

set_reminder_function_desc = {
    "type": "function",
    "function": {
        "name": "set_reminder",
        "description": (
            "当用户要求设定定时提醒时调用，例如“20分钟后提醒我喝水”、"
            "“晚上9点提醒我做眼保健操”。相对时间用 minutes，绝对时间用 at。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": "提醒内容，例如“喝水”“做眼保健操”",
                },
                "minutes": {
                    "type": "integer",
                    "description": "多少分钟后提醒。用户说相对时间时使用。",
                },
                "at": {
                    "type": "string",
                    "description": "绝对时间，24小时制 HH:MM，例如 21:00。用户说几点几分时使用。",
                },
            },
            "required": ["text"],
        },
    },
}


def _say_template(conn, text):
    tpl = "时间到了，该{text}了。"
    try:
        tpl = (getattr(conn, "config", {}) or {}).get("notify", {}).get(
            "reminder_template", tpl)
    except Exception:
        pass
    return str(tpl).replace("{text}", text)


def _add_once_job(name, due_str, say):
    from core import cron_store
    jobs = cron_store.load()
    jid = "rem_%d" % int(time.time() * 1000)
    jobs.append({
        "id": jid,
        "name": name,
        "once": due_str,
        "say": say,
        "enabled": True,
        "done": False,
    })
    cron_store.save(jobs)
    return jid


@register_function("set_reminder", set_reminder_function_desc, ToolType.SYSTEM_CTL)
async def set_reminder(conn, text: str, minutes=None, at=None):
    now = datetime.now()
    if at:
        try:
            hh, mm = str(at).replace("：", ":").strip().split(":")
            due = now.replace(hour=int(hh), minute=int(mm),
                              second=0, microsecond=0)
            if due <= now:
                due += timedelta(days=1)
        except Exception:
            return ActionResponse(Action.REQLLM,
                                  "时间格式无法识别，请给出 HH:MM，例如 21:00", None)
    elif minutes is not None:
        try:
            due = now + timedelta(minutes=int(minutes))
        except Exception:
            return ActionResponse(Action.REQLLM, "分钟数无法识别", None)
    else:
        return ActionResponse(Action.REQLLM,
                              "缺少时间信息，请说明几分钟后或几点提醒", None)

    _add_once_job(text, due.strftime("%Y-%m-%d %H:%M"),
                  _say_template(conn, text))

    # 同步写进 macOS 提醒事项；失败不影响设备端提醒
    try:
        await asyncio.to_thread(
            subprocess.run,
            ["remindctl", "add", text, "-d", due.strftime("%Y-%m-%d %H:%M")],
            capture_output=True, timeout=15)
    except Exception:
        pass

    reply = f"好的，{due.strftime('%H:%M')} 我会提醒你{text}。"
    return ActionResponse(Action.RESPONSE, reply, reply)
