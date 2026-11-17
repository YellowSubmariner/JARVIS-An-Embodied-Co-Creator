"""LLM 适配层：DeepSeek（OpenAI 兼容接口）+ 测试用脚本化 LLM。"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Callable, Protocol


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str


@dataclass
class LLMReply:
    content: str
    tool_calls: list[ToolCall]
    message: dict                       # 原样追加进对话历史的 assistant 消息
    usage: dict = field(default_factory=dict)


class LLM(Protocol):
    def complete(self, messages: list[dict], tools: list[dict]) -> LLMReply: ...


def _assistant_message(content: str, tool_calls: list[ToolCall], reasoning: str | None = None) -> dict:
    msg: dict = {"role": "assistant", "content": content or ""}
    if tool_calls:
        msg["tool_calls"] = [{"id": c.id, "type": "function",
                              "function": {"name": c.name, "arguments": c.arguments}} for c in tool_calls]
    if reasoning:
        # DeepSeek 思考模式下，同一轮工具调用循环需回传 reasoning_content
        msg["reasoning_content"] = reasoning
    return msg


class DeepSeekLLM:
    def __init__(self, model: str | None = None, api_key: str | None = None,
                 base_url: str | None = None, thinking: bool | None = None, temperature: float = 0.3):
        from openai import OpenAI

        key = api_key or os.environ.get("DEEPSEEK_API_KEY")
        if not key:
            raise RuntimeError("缺少 DEEPSEEK_API_KEY 环境变量")
        self.client = OpenAI(api_key=key, base_url=base_url or os.environ.get(
            "DEEPSEEK_BASE_URL", "https://api.deepseek.com"))
        self.model = model or os.environ.get("JARVIS_MODEL", "deepseek-flash")
        if thinking is None:
            thinking = os.environ.get("JARVIS_THINKING", "0") == "1"
        self.thinking = thinking
        self.temperature = temperature

    def complete(self, messages: list[dict], tools: list[dict]) -> LLMReply:
        extra = {"thinking": {"type": "enabled" if self.thinking else "disabled"}}
        kwargs = dict(model=self.model, messages=messages, tools=tools, extra_body=extra)
        if not self.thinking:
            kwargs["temperature"] = self.temperature
        response = self.client.chat.completions.create(**kwargs)
        m = response.choices[0].message
        calls = [ToolCall(c.id, c.function.name, c.function.arguments or "{}") for c in (m.tool_calls or [])]
        reasoning = getattr(m, "reasoning_content", None)
        usage = response.usage.model_dump() if response.usage else {}
        return LLMReply(m.content or "", calls, _assistant_message(m.content or "", calls, reasoning), usage)


class ScriptedLLM:
    """按脚本返回回复，用于离线测试。

    每个脚本项可以是：
    - ``str``：最终文字回复；
    - ``list[tuple[name, args_dict]]``：一组工具调用；
    - ``callable(messages) -> 上述两种之一``：根据上下文动态决定。
    """

    def __init__(self, script: list):
        self.script = list(script)
        self.seen: list[list[dict]] = []
        self._n = 0

    def complete(self, messages: list[dict], tools: list[dict]) -> LLMReply:
        import json

        self.seen.append([dict(m) for m in messages])
        if not self.script:
            item = "（脚本结束）"
        else:
            item = self.script.pop(0)
        if callable(item):
            item = item(messages)
        if isinstance(item, str):
            return LLMReply(item, [], _assistant_message(item, []))
        calls = []
        for name, args in item:
            self._n += 1
            calls.append(ToolCall(f"call_{self._n}", name, json.dumps(args, ensure_ascii=False)))
        return LLMReply("", calls, _assistant_message("", calls))


LLMFactory = Callable[[], LLM]
