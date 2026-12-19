"""LLM 故障转移提供者。

用途：主模型(云端 API)因欠费/限流/网络问题不可用时，自动切到备用模型
(通常是本机 ollama)，而不是直接播系统兜底话术。

配置示例(data/.config.yaml)：

    LLM:
      ResilientLLM:
        type: fallback
        primary: MiniMaxLLM
        fallback:
          - OllamaNativeLLM

切换规则：只有在还没产出任何内容时才会切换。
一旦已经往 TTS 队列吐了字，中途失败再换模型会导致设备先说半句再重复，
比直接报错更糟，所以此时直接向上抛异常。
"""

import importlib

from config.logger import setup_logging
from core.providers.llm.base import LLMProviderBase

TAG = __name__
logger = setup_logging()


def _build_provider(name, provider_config):
    """按 type 字段实例化一个 LLM 适配器。"""
    llm_type = provider_config.get("type") or name
    module_name = "core.providers.llm.%s.%s" % (llm_type, llm_type)
    module = importlib.import_module(module_name)
    return module.LLMProvider(provider_config)


class LLMProvider(LLMProviderBase):
    def __init__(self, llm_section, provider_config):
        """
        Args:
            llm_section: 整个 LLM 配置段，用于按名字解析其它模型
            provider_config: 当前这个 fallback 条目的配置
        """
        self.llm_section = llm_section or {}
        self.provider_config = provider_config or {}

        self.providers = []
        self.provider_names = []

        primary_name = self.provider_config.get("primary")
        fallback_names = self.provider_config.get("fallback") or []
        if isinstance(fallback_names, str):
            fallback_names = [fallback_names]

        chain = ([primary_name] if primary_name else []) + list(fallback_names)
        for name in chain:
            if not name:
                continue
            sub_config = self.llm_section.get(name)
            if not sub_config:
                logger.bind(tag=TAG).warning(
                    "fallback 模型 %s 未在 LLM 配置中找到，跳过" % name
                )
                continue
            try:
                self.providers.append(_build_provider(name, sub_config))
                self.provider_names.append(name)
            except Exception as e:
                logger.bind(tag=TAG).error("fallback 模型 %s 初始化失败: %s" % (name, e)
                )

        if not self.providers:
            raise ValueError("fallback 没有可用模型，请检查 LLM 配置")

        # 供 memory 等模块读取
        self.model_name = getattr(self.providers[0], "model_name", self.provider_names[0])

    def _iter_with_fallback(self, call):
        """按顺序尝试各模型，失败且尚未产出内容时切到下一个。"""
        last_error = None
        for index, provider in enumerate(self.providers):
            name = self.provider_names[index]
            produced = False
            try:
                for item in call(provider):
                    produced = True
                    yield item
                if not produced:
                    # 模型一个 token 都没产出就正常结束，等于这次调用白跑。
                    # 典型场景: 本地 ollama 冷加载/推理槽排队时返回空流。
                    # 必须当成失败继续切下一个模型, 否则会静默结束、既不报错
                    # 也不兜底, 表现为设备那边完全没反应。
                    raise RuntimeError("%s 未产出任何内容" % name)
                return
            except Exception as e:
                last_error = e
                if produced:
                    # 已经吐过内容，不能换模型重来，否则会重复说话
                    logger.bind(tag=TAG).error("LLM %s 中途失败: %s" % (name, e)
                    )
                    raise
                logger.bind(tag=TAG).error("LLM %s 调用失败: %s，尝试下一个模型" % (name, e)
                )
        raise last_error

    def response(self, session_id, dialogue, **kwargs):
        def call(provider):
            return provider.response(session_id, dialogue, **kwargs)

        yield from self._iter_with_fallback(call)

    def response_with_functions(self, session_id, dialogue, functions=None, **kwargs):
        def call(provider):
            return provider.response_with_functions(
                session_id, dialogue, functions=functions, **kwargs
            )

        yield from self._iter_with_fallback(call)
