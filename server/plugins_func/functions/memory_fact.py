# -*- coding: utf-8 -*-
"""长期记忆的显式写入工具：记住 / 忘掉。"""

import re

from plugins_func.register import register_function, ToolType, ActionResponse, Action

TAG = __name__

remember_fact_function_desc = {
    "type": "function",
    "function": {
        "name": "remember_fact",
        "description": (
            "当用户明确要求你长期记住某件事/偏好时调用，例如“记住我的车停在B2区”"
            "“记住我不吃香菜”“记住我周五有例会”。只存长期有效的事实，不要存临时任务。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": "要记住的内容，第三人称陈述，如“用户的车停在B2区”",
                },
                "tags": {
                    "type": "string",
                    "description": "可选标签，逗号分隔",
                },
            },
            "required": ["content"],
        },
    },
}

forget_fact_function_desc = {
    "type": "function",
    "function": {
        "name": "forget_fact",
        "description": "当用户要求你忘掉某条长期记忆时调用，例如“忘掉我不吃香菜的記憶”。",
        "parameters": {
            "type": "object",
            "properties": {
                "keyword": {
                    "type": "string",
                    "description": "要忘掉的内容关键词，如“香菜”",
                },
            },
            "required": ["keyword"],
        },
    },
}


@register_function("remember_fact", remember_fact_function_desc, ToolType.SYSTEM_CTL)
def remember_fact(conn, content: str = "", tags=None):
    from core import local_memory as lm
    text = re.sub(r"\s+", " ", str(content or "")).strip()
    if not text:
        return ActionResponse(Action.RESPONSE, "没听清", "我没听清要记住什么。")
    tag_list = []
    if isinstance(tags, list):
        tag_list = [str(t) for t in tags]
    elif tags:
        tag_list = [x.strip() for x in re.split(r"[,，、;；\s]+", str(tags)) if x.strip()]
    item = lm.add(text, source="manual", tags=tag_list)
    if not item:
        return ActionResponse(Action.RESPONSE, "没记住", "刚才没记住，再说一遍？")
    try:
        lm._log().info("remember_fact: %s" % text)
    except Exception:
        pass
    return ActionResponse(Action.RESPONSE, "记住了", "记住了：%s" % text)


@register_function("forget_fact", forget_fact_function_desc, ToolType.SYSTEM_CTL)
def forget_fact(conn, keyword: str = ""):
    from core import local_memory as lm
    kw = str(keyword or "").strip()
    if len(kw) < 2:
        return ActionResponse(Action.RESPONSE, "需要关键词", "要忘掉什么呢？说具体点。")
    n = lm.forget(kw)
    if n:
        return ActionResponse(Action.RESPONSE, "已忘记",
                              "好，关于%s的记忆已经忘掉了。" % kw)
    return ActionResponse(Action.RESPONSE, "没找到",
                          "我没记过关于%s的事情。" % kw)
