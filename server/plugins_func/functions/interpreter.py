# -*- coding: utf-8 -*-
"""对话模式类技能的入口（dialog skill，定义在 data/skills.json）。

现在用它承载「中英/中日同声传译」：
  - 触发语命中 → 整段换系统提示词（原提示词留底），并关闭工具调用
  - 退出口令命中 → 还原提示词
  - 不在模式里说「退出同传」→ 不拦，交给 LLM 正常回答

由 connection.chat() 在调 LLM 之前调用 handle_command()。
"""
from core import skills as _skills
from core.providers.tts.dto.dto import ContentType, SentenceType, TTSMessageDTO


def _say(conn, sentence_id, text):
    """说一句固定台词：此时 FIRST 已在 chat() 里入队，这里补 MIDDLE + LAST。"""
    try:
        conn.tts.store_tts_text(sentence_id, text)
    except Exception:
        pass
    conn.tts.tts_text_queue.put(TTSMessageDTO(
        sentence_id=sentence_id, sentence_type=SentenceType.MIDDLE,
        content_type=ContentType.TEXT, content_detail=text))
    conn.tts.tts_text_queue.put(TTSMessageDTO(
        sentence_id=sentence_id, sentence_type=SentenceType.LAST,
        content_type=ContentType.ACTION))


def _drop_history(conn):
    """清掉非 system 的对话历史，免得上一轮语境把模型带跑。"""
    try:
        conn.dialogue.dialogue = [m for m in conn.dialogue.dialogue
                                  if m.role == "system"]
    except Exception:
        pass


def enter(conn, skill):
    if not getattr(conn, "dialog_skill_prev_prompt", None):
        conn.dialog_skill_prev_prompt = conn.prompt
    conn.dialog_skill_id = skill.get("id")
    conn.change_system_prompt(skill.get("prompt") or "")
    _drop_history(conn)


def leave(conn):
    prev = getattr(conn, "dialog_skill_prev_prompt", None)
    conn.dialog_skill_id = None
    conn.dialog_skill_prev_prompt = None
    if prev:
        conn.change_system_prompt(prev)
    _drop_history(conn)


def handle_command(conn, query, sentence_id) -> bool:
    """命中进入/退出口令则处理并返回 True（chat() 不再走 LLM）。"""
    q = (query or "").strip()
    if not q:
        return False
    cur_id = getattr(conn, "dialog_skill_id", None)
    if cur_id:
        sk = _skills.get(cur_id)
        if sk and _skills.match_exit(sk, q):
            leave(conn)
            _say(conn, sentence_id, sk.get("exit_reply") or "已退出%s。" % (sk.get("name") or ""))
            return True
        return False
    sk = _skills.match_dialog(q)
    if sk:
        enter(conn, sk)
        _say(conn, sentence_id,
             sk.get("enter_reply") or ("好的，%s已开启。" % (sk.get("name") or "")))
        return True
    return False
