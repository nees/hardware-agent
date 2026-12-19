# -*- coding: utf-8 -*-
"""服务端「技能」登记表（data/skills.json）。

技能 = 给一类语音能力起名、可编辑的最小单位：
  id / name / kind / enabled / triggers / exit_triggers / prompt / enter_reply

kind:
  - prompt  提示词型：prompt 会拼进系统提示词（语音换页就是这样，由模型按提示自己判断调工具）
  - dialog  对话模式型：命中 triggers 时整段换掉系统提示词并关闭工具调用，
            命中 exit_triggers 时还原（中英/中日同声传译）

load() 按文件 mtime 缓存，改了立刻能看到；prompt 型要等设备下次连上来
（系统提示词在连接初始化时组装）。
"""
import json
import os

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PATH = os.path.join(_ROOT, "data", "skills.json")

_cache = {"mtime": None, "data": None}

DEFAULT_SKILLS = [
    {
        "id": "screen_pages",
        "name": "语音换页",
        "kind": "prompt",
        "enabled": True,
        "triggers": ["查看天气", "看股市行情", "打开会议纪要", "看邮件", "看新闻",
                     "看系统信息", "今日日程", "回到总览"],
        "exit_triggers": [],
        "prompt": (
            "屏幕分页：\n"
            "- 这台设备有一块小屏，能切到 8 个页面：总览/天气/日程/股市行情/会议纪要/重要邮件/今日要闻/系统。\n"
            "- 用户说「查看天气」「看股市行情」「打开会议纪要」「看邮件」「看新闻」「看系统信息」「今日日程」「回到总览」"
            "这类话时，是让你切换屏幕页面：调用 self_screen_show_page 工具，"
            "page 取 overview/weather/calendar/stocks/minutes/email/news/system，"
            "然后一句话确认即可（例如「切到天气页了」）。\n"
            "- 用户问「今天天气怎么样」「大盘怎么样」是在问内容，不是切屏，不要调这个工具。"
        ),
        "enter_reply": "",
    },
    {
        "id": "interpreter_en",
        "name": "中英同声传译",
        "kind": "dialog",
        "enabled": True,
        "triggers": ["开始中英同传", "开始同声传译", "中英同传", "同声传译", "同传模式",
                     "开始同传", "翻译模式", "中英翻译", "中译英", "英译中"],
        "exit_triggers": ["结束同传", "退出同传", "停止同传", "结束翻译", "退出翻译",
                          "停止翻译", "结束同声传译", "退出同声传译"],
        "prompt": (
            "你是同声传译员，正在做中↔英同声传译。用户每说一句话，你只输出它的译文："
            "中文→英文；英文→中文。只输出译文本身，不要解释、不要寒暄、不要加引号或括号，"
            "不要调用任何工具。人名、地名、数字、单位原样保留。"
        ),
        "enter_reply": "好的，中英同传已开启，请直接说话。",
    },
    {
        "id": "interpreter_ja",
        "name": "中日同声传译",
        "kind": "dialog",
        "enabled": True,
        "triggers": ["开始中日同传", "中日同传", "中日翻译", "中译日", "日译中", "开始中日翻译"],
        "exit_triggers": ["结束同传", "退出同传", "停止同传", "结束翻译", "退出翻译",
                          "停止翻译", "结束同声传译", "退出同声传译"],
        "prompt": (
            "你是同声传译员，正在做中↔日同声传译。用户每说一句话，你只输出它的译文："
            "中文→日文；日文→中文。只输出译文本身，不要解释、不要寒暄、不要加引号或括号，"
            "不要调用任何工具。人名、地名、数字、单位原样保留。"
        ),
        "enter_reply": "好的，中日同传已开启，请直接说话。",
    },
]


def path():
    return _PATH


def _read():
    try:
        with open(_PATH, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return None
    if isinstance(d, dict) and isinstance(d.get("skills"), list):
        return d["skills"]
    if isinstance(d, list):
        return d
    return None


def load():
    """读 skills.json；文件不存在/读失败就返回默认（不写盘）。"""
    try:
        mt = os.path.getmtime(_PATH)
    except OSError:
        return [dict(s) for s in DEFAULT_SKILLS]
    if _cache["mtime"] == mt and _cache["data"] is not None:
        return _cache["data"]
    data = _read()
    if data is None:
        data = [dict(s) for s in DEFAULT_SKILLS]
    _cache.update(mtime=mt, data=data)
    return data


def save(skills):
    tmp = _PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(skills, f, ensure_ascii=False, indent=2)
    os.replace(tmp, _PATH)
    _cache["mtime"] = None
    _cache["data"] = None


def ensure_file():
    if not os.path.isfile(_PATH):
        save([dict(s) for s in DEFAULT_SKILLS])


def get(skill_id):
    for s in load():
        if s.get("id") == skill_id:
            return s
    return None


def enabled(kind=None):
    return [s for s in load()
            if s.get("enabled", True) and (kind is None or s.get("kind") == kind)]


def prompt_suffix():
    """启用中的 prompt 型技能 → 拼进系统提示词的文本。"""
    parts = []
    for s in enabled("prompt"):
        p = (s.get("prompt") or "").strip()
        if p:
            parts.append("# 技能：%s\n%s" % (s.get("name") or s.get("id"), p))
    return "\n\n".join(parts)


def _match(text, patterns):
    t = (text or "").strip()
    for p in (patterns or []):
        p = str(p).strip()
        if p and p in t:
            return True
    return False


def match_dialog(text):
    for s in enabled("dialog"):
        if _match(text, s.get("triggers") or []) and not _match(text, s.get("exit_triggers") or []):
            return s
    return None


def match_exit(skill, text):
    return bool(skill) and _match(text, skill.get("exit_triggers") or [])
