# -*- coding: utf-8 -*-
"""会议知识库检索工具：按关键词/问题检索历史会议纪要（含逐字稿原话）。"""

from plugins_func.register import register_function, ToolType, ActionResponse, Action

TAG = __name__

search_minutes_function_desc = {
    "type": "function",
    "function": {
        "name": "search_minutes",
        "description": (
            "检索历史会议纪要的知识库（包含摘要、要点、待办和逐字稿原话）。"
            "当用户问“上次会议/上周会上提到什么”“之前谁说过来着”“找一下那次会”"
            "“会议待办有哪些”时调用。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "检索关键词或问题，如“算力”“出口管制”“待办”",
                },
                "limit": {
                    "type": "integer",
                    "description": "返回片段数，默认 5，最多 8",
                },
            },
            "required": ["query"],
        },
    },
}


@register_function("search_minutes", search_minutes_function_desc,
                   ToolType.SYSTEM_CTL)
def search_minutes(conn, query: str = "", limit: int = 5):
    from core.meeting import kb
    q = str(query or "").strip()
    if not q:
        return ActionResponse(Action.REQLLM, "没有给出检索关键词。", None)
    try:
        lim = max(1, min(8, int(limit or 5)))
    except (TypeError, ValueError):
        lim = 5
    try:
        hits = kb.search(q, limit=lim)
    except Exception as e:
        return ActionResponse(Action.REQLLM, "会议知识库检索失败：%s" % str(e)[:120], None)
    if not hits:
        return ActionResponse(Action.REQLLM,
                              "会议知识库中没有找到与“%s”相关的内容。" % q, None)
    lines = []
    for h in hits:
        ts = int(h.get("ts") or 0)
        ts_str = ""
        if ts:
            ts_str = " [%02d:%02d:%02d]" % (ts // 3600, (ts % 3600) // 60, ts % 60)
        lines.append("·《%s》（%s，%s%s）：%s" % (
            h.get("title") or h.get("name", ""), h.get("date") or "日期未知",
            h.get("section") or "正文", ts_str, (h.get("snippet") or "")[:260]))
    content = ("以下是会议纪要里检索到的相关片段。请只依据这些内容，用口语简短回答用户"
               "问题（可以说哪场会、哪个时间段提到的；如果片段不足以回答就直说没找到）：\n"
               + "\n".join(lines))
    return ActionResponse(Action.REQLLM, content, None)
