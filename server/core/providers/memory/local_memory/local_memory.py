# -*- coding: utf-8 -*-
"""本地长期记忆 provider（data/memories.json）。

query_memory(query) -> 按相关度拼出的记忆文本，注入 system 的 <memory>
save_memory(msgs)   -> 对话结束自动提炼稳定事实/偏好（可在后台关闭）
"""

import asyncio

from ..base import MemoryProviderBase, logger
from core import local_memory as lm

TAG = __name__


class MemoryProvider(MemoryProviderBase):
    def __init__(self, config, summary_memory=None):
        super().__init__(config)
        self.config = config or {}

    async def query_memory(self, query: str) -> str:
        try:
            return await asyncio.to_thread(lm.build_prompt, query)
        except Exception as e:
            logger.bind(tag=TAG).warning("local_memory query failed: %s" % e)
            return ""

    async def save_memory(self, msgs, session_id=None):
        try:
            await asyncio.to_thread(lm.auto_save_from_dialogue, msgs, session_id)
        except Exception as e:
            logger.bind(tag=TAG).warning("local_memory save failed: %s" % e)
        return None
