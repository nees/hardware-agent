"""Ollama 原生 API 适配器。

为什么不用 core/providers/llm/ollama/ollama.py：
那个适配器走 OpenAI 兼容的 /v1/chat/completions 端点。实测在本机 Ollama 版本上，
/v1 端点会**静默丢弃** think:false 与 options.num_predict 参数：
  - qwen3.5 是 thinking 模型，/v1 关不掉思考 -> 思考过程泄漏进正文，
    一次简单问答生成 563 token、耗时 35 秒；极端情况生成到撑爆上下文(4096)，
    并且 ollama 默认只有 1 个推理槽(runner.parallel=1)，一个失控请求会把
    整个 ollama 堵死，后续请求全部排队超时。
  - /v1 也无法透传 tools 的流式增量格式。

原生 /api/chat 端点则完全可控：think:false 生效、thinking 字段为空、
tools 正常返回。代价是需要自己处理 NDJSON 流式解析和工具调用格式转换。
"""

import json
import urllib.error
import urllib.request

from config.logger import setup_logging
from core.providers.llm.base import LLMProviderBase

TAG = __name__
logger = setup_logging()


class _FunctionCall:
    """模拟 OpenAI SDK 的 tool_call.function 结构。

    connection.py 的 _merge_tool_calls 依赖 .id / .function.name /
    .function.arguments(字符串增量) / .index 这几个属性，
    原生 API 返回的 arguments 是 dict，需要转换。
    """

    def __init__(self, name, arguments):
        self.name = name
        self.arguments = arguments


class _ToolCall:
    def __init__(self, index, call_id, name, arguments):
        self.index = index
        self.id = call_id
        self.function = _FunctionCall(name, arguments)


class LLMProvider(LLMProviderBase):
    def __init__(self, config):
        self.model_name = config.get("model_name")
        self.base_url = (
            str(config.get("base_url") or "").strip() or "http://localhost:11434"
        ).rstrip("/")
        if self.base_url.endswith("/api/chat"):
            self.base_url = self.base_url[: -len("/api/chat")].rstrip("/")
        self.temperature = config.get("temperature", 0.7)
        self.max_tokens = config.get("max_tokens", 512)
        # qwen3 系列默认开启思考模式，必须显式关闭，否则会生成大量思考内容
        self.think = config.get("think", False)
        # 预留给后续的上下文长度设置
        self.num_ctx = config.get("num_ctx")
        # keep_alive: 模型在内存中保留多久(默认 ollama 5 分钟)。
        # 本机 16GB 内存, fallback 模型被卸载后每次都要重新加载 6-10GB,
        # 冷启动要 30-60 秒, 期间请求会排队甚至静默失败。
        # 设成 30m 让模型常驻, 换模型延迟大幅下降。
        self.keep_alive = config.get("keep_alive", "30m")
        self.timeout = config.get("timeout", 120)

    @staticmethod
    def _normalize_messages(dialogue):
        """把 OpenAI 格式的历史消息转成 Ollama 原生格式。

        两个必须处理的差异：
        1. assistant.tool_calls[].function.arguments 在 OpenAI 里是 JSON **字符串**，
           在 Ollama 原生 API 里必须是 **对象**。直接透传会让 Ollama 报
           HTTP 400 "Value looks like object, but can't find closing '}' symbol"。
        2. OpenAI 的 tool_calls 项带 id/type/index 字段，Ollama 只认 function。
           tool 角色消息 Ollama 用 tool_name 关联，也一并补上。
        """
        if not dialogue:
            return []
        normalized = []
        # 记录每个 tool_call 的名字，供后续 tool 消息填 tool_name
        last_tool_name = None
        for raw in dialogue:
            if not isinstance(raw, dict):
                continue
            msg = {"role": raw.get("role", "user"), "content": raw.get("content") or ""}
            tool_calls = raw.get("tool_calls")
            if tool_calls:
                converted = []
                for call in tool_calls:
                    fn = call.get("function") or {}
                    args = fn.get("arguments")
                    if isinstance(args, str):
                        try:
                            args = json.loads(args) if args.strip() else {}
                        except json.JSONDecodeError:
                            args = {}
                    elif not isinstance(args, dict):
                        args = {}
                    name = fn.get("name") or ""
                    last_tool_name = name
                    converted.append({"function": {"name": name, "arguments": args}})
                msg["tool_calls"] = converted
            elif msg["role"] == "tool":
                if last_tool_name:
                    msg["tool_name"] = last_tool_name
            normalized.append(msg)
        return normalized

    def _build_payload(self, dialogue, functions=None, stream=True):
        options = {"temperature": self.temperature, "num_predict": self.max_tokens}
        if self.num_ctx:
            options["num_ctx"] = self.num_ctx
        payload = {
            "model": self.model_name,
            "messages": self._normalize_messages(dialogue),
            "stream": stream,
            "think": self.think,
            "options": options,
        }
        if self.keep_alive:
            payload["keep_alive"] = self.keep_alive
        if functions:
            # 原生 API 的 tools 格式与 OpenAI 一致，直接透传
            payload["tools"] = functions
        return payload

    def _post(self, payload):
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self.base_url + "/api/chat",
            data=body,
            headers={"Content-Type": "application/json"},
        )
        # 本地 Ollama 必须绕过系统代理。
        # urllib 默认读取环境变量 HTTP_PROXY/http_proxy，而服务由 `zsh -lc` 启动，
        # 会加载 ~/.zshrc 里的代理设置。一旦代理程序没运行(如 Clash 主进程未启动)，
        # 请求会被发到死代理端口，表现为 [Errno 61] Connection refused，
        # 明明本机 11434 有监听却连不上。
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return opener.open(req, timeout=self.timeout)

    def _iter_stream(self, dialogue, functions=None):
        """逐行解析 NDJSON 流式响应，产出 (content, tool_calls)。"""
        payload = self._build_payload(dialogue, functions=functions, stream=True)
        with self._post(payload) as resp:
            for raw in resp:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    chunk = json.loads(line)
                except json.JSONDecodeError:
                    logger.bind(tag=TAG).warning("ollama 返回非 JSON 行: %s" % line[:120])
                    continue
                message = chunk.get("message") or {}
                tool_calls = message.get("tool_calls") or []
                if tool_calls:
                    converted = []
                    for i, call in enumerate(tool_calls):
                        fn = call.get("function") or {}
                        args = fn.get("arguments")
                        if isinstance(args, dict):
                            # OpenAI SDK 里 arguments 是字符串增量
                            args = json.dumps(args, ensure_ascii=False)
                        converted.append(
                            _ToolCall(
                                fn.get("index", i),
                                call.get("id", ""),
                                fn.get("name", ""),
                                args or "",
                            )
                        )
                    yield None, converted
                    continue
                content = message.get("content") or ""
                if content:
                    yield content, None

    def response(self, session_id, dialogue, **kwargs):
        try:
            for content, _ in self._iter_stream(dialogue):
                if content:
                    yield content
        except urllib.error.HTTPError as e:
            body = e.read()[:300].decode("utf-8", "replace")
            raise RuntimeError("ollama HTTP %s: %s" % (e.code, body)) from e

    def response_with_functions(self, session_id, dialogue, functions=None):
        try:
            for content, tool_calls in self._iter_stream(dialogue, functions=functions):
                if tool_calls:
                    yield None, tool_calls
                elif content:
                    yield content, None
        except urllib.error.HTTPError as e:
            body = e.read()[:300].decode("utf-8", "replace")
            raise RuntimeError("ollama HTTP %s: %s" % (e.code, body)) from e
