# -*- coding: utf-8 -*-
"""无头技能执行器：给 task 型技能跑一个带工具的 LLM 回合。

流程：system + 技能 prompt → LLM 返回 tool_calls → 执行（core.skill_tools）→ 回填 →
继续，直到 LLM 不再调工具（返回最终文字）。不依赖设备连接。
"""
import asyncio
import json
import re
import time

from config.logger import setup_logging
from core import skill_tools

TAG = __name__
logger = setup_logging()

_SYSTEM = (
    "你是一个自动化任务执行器。按下面给的指令一步步做完；需要数据或动作时调用工具。"
    "全部完成后用一句话汇报结果（不要寒暄、不要用 markdown）。"
)

MAX_STEPS = 8


def _candidates(config):
    """按 selected_module.LLM 的 fallback 链取 openai 类型的候选。"""
    sel = (config.get("selected_module") or {}).get("LLM")
    llm_all = config.get("LLM") or {}
    node = llm_all.get(sel) or {}
    if str(node.get("type")) == "fallback":
        names = [node.get("primary")] + list(node.get("fallback") or [])
    else:
        names = [sel]
    out = []
    for n in names:
        c = llm_all.get(n) or {}
        if str(c.get("type")) == "openai":
            out.append((n, c))
    return out


def _chat_once(node, messages, tools=None, max_tokens=None):
    import httpx
    import openai

    base = node.get("base_url") or node.get("url") or ""
    client = openai.OpenAI(
        api_key=node.get("api_key") or "x",
        base_url=base,
        timeout=90,
        http_client=httpx.Client(trust_env=False),
    )
    params = {"model": node.get("model_name"), "messages": messages}
    if max_tokens:
        params["max_tokens"] = int(max_tokens)
    if tools:
        params["tools"] = tools
    if "deepseek.com" in base:
        params["extra_body"] = {"thinking": {"type": "disabled"}}
    r = client.chat.completions.create(**params)
    msg = r.choices[0].message
    tcs = []
    for tc in (msg.tool_calls or []):
        tcs.append({"id": tc.id,
                    "name": tc.function.name,
                    "arguments": tc.function.arguments or "{}"})
    return {"content": msg.content or "", "tool_calls": tcs}


def _call_llm(config, messages):
    last = None
    for name, node in _candidates(config):
        try:
            return _chat_once(node, messages, skill_tools.TOOL_SPECS)
        except Exception as e:
            last = e
            logger.bind(tag=TAG).warning("skill llm %s failed: %s" % (name, e))
    raise RuntimeError("所有 LLM 都失败了：%s" % (
        str(last)[:200] if last else "没有可用的 openai 类型模型"))


def _call_llm_text(config, messages, max_tokens=1600):
    last = None
    for name, node in _candidates(config):
        try:
            r = _chat_once(node, messages, None, max_tokens=max_tokens)
            return r.get("content") or ""
        except Exception as e:
            last = e
            logger.bind(tag=TAG).warning("skill gen llm %s failed: %s" % (name, e))
    raise RuntimeError("所有 LLM 都失败了：%s" % (
        str(last)[:200] if last else "没有可用的 openai 类型模型"))


def _extract_json(text):
    s = str(text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    i, j = s.find("{"), s.rfind("}")
    if i >= 0 and j > i:
        s = s[i:j + 1]
    return json.loads(s)


def generate_skill(description, config):
    """用「创建技能」(skill_creator) 的提示词把描述生成为技能定义。"""
    from core import skills
    desc = str(description or "").strip()
    if not desc:
        raise ValueError("请填写技能描述")
    sk = skills.get("skill_creator")
    tpl = str((sk or {}).get("prompt") or "").strip()
    if not tpl:
        raise RuntimeError("找不到「创建技能」技能（skill_creator）")
    if "{{DESCRIPTION}}" in tpl:
        content = tpl.replace("{{DESCRIPTION}}", desc)
    else:
        content = tpl + "\n\n用户描述：" + desc
    text = _call_llm_text(config, [
        {"role": "system", "content": "你是技能设计器。只输出一个合法 JSON 对象，不要 markdown、不要解释。"},
        {"role": "user", "content": content},
    ])
    try:
        data = _extract_json(text)
    except Exception as e:
        raise RuntimeError("模型没有返回合法 JSON：%s" % str(text)[:160])
    if not isinstance(data, dict):
        raise RuntimeError("模型返回的不是 JSON 对象")
    name = str(data.get("name") or "").strip()[:40] or "新技能"
    sid = str(data.get("id") or data.get("skill_id") or "").strip().lower()
    sid = re.sub(r"[^a-z0-9_-]+", "_", sid).strip("_")[:40]
    if not re.match(r"^[a-z0-9][a-z0-9_-]{1,40}$", sid):
        sid = "skill_" + time.strftime("%m%d%H%M%S")
    kind = str(data.get("kind") or "dialog").strip().lower()
    if kind not in ("dialog", "prompt"):
        kind = "dialog"

    def _lst(v):
        if isinstance(v, list):
            return [str(x).strip() for x in v if str(x).strip()]
        return [x.strip() for x in re.split(r"[,，、;；\n]+", str(v or ""))
                if x.strip()]

    trg = _lst(data.get("triggers"))[:8] or [name]
    exits = _lst(data.get("exit_triggers"))[:8]
    if kind == "dialog" and not exits:
        exits = ["退出%s" % name, "结束%s" % name]
    prompt = str(data.get("prompt") or "").strip()
    if not prompt:
        raise RuntimeError("模型生成的提示词为空，请重试")
    return {
        "id": sid,
        "name": name,
        "kind": kind,
        "enabled": True,
        "triggers": trg,
        "exit_triggers": exits,
        "prompt": prompt,
        "enter_reply": str(data.get("enter_reply") or "").strip() or (
            "好的，%s已开启。" % name if kind == "dialog" else ""),
        "exit_reply": str(data.get("exit_reply") or "").strip() or (
            "已退出%s。" % name if kind == "dialog" else ""),
    }


async def run(skill, config):
    """执行一个 task 型技能，返回最终文字（没有则空串）。"""
    prompt = str(skill.get("prompt") or "").strip()
    if not prompt:
        return ""
    from datetime import datetime
    wk = "一二三四五六日"[datetime.now().weekday()]
    now_s = datetime.now().strftime("%Y-%m-%d %H:%M")
    messages = [
        {"role": "system", "content": _SYSTEM},
        {"role": "user", "content": prompt +
         "\n\n（当前本地时间：%s 星期%s，Asia/Shanghai；需要时可调用 now_time / weather_now 工具）" % (now_s, wk)},
    ]
    for step in range(MAX_STEPS):
        resp = await asyncio.to_thread(_call_llm, config, messages)
        calls = resp.get("tool_calls") or []
        if not calls:
            return (resp.get("content") or "").strip()
        messages.append({
            "role": "assistant",
            "content": resp.get("content") or "",
            "tool_calls": [
                {"id": c["id"], "type": "function",
                 "function": {"name": c["name"], "arguments": c["arguments"]}}
                for c in calls
            ],
        })
        for c in calls:
            try:
                args = json.loads(c["arguments"] or "{}")
            except Exception:
                args = {}
            out = await skill_tools.call_tool(c["name"], args)
            logger.bind(tag=TAG).info("skill tool %s -> %s" % (c["name"], str(out)[:120]))
            messages.append({"role": "tool", "tool_call_id": c["id"],
                             "content": str(out)[:4000]})
    logger.bind(tag=TAG).warning("skill run exceeded MAX_STEPS")
    return ""
