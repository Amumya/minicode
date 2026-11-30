"""模型通信层。

把不同协议返回的东西归一成一个 ModelReply，主循环只认这个结构。
默认实现是 Anthropic 协议（DeepSeek 的 /anthropic 端点走的就是它）；
`OpenAIProvider` 只是 OpenAI 兼容协议的示例，默认不启用。
选型集中在 `build_provider()`，不要把具体 provider import 散到业务模块里。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Protocol

from minicode.config import Settings


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict


@dataclass
class ModelReply:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    stop_reason: str = ""
    usage: dict = field(default_factory=dict)
    # 模型返回的 thinking / redacted_thinking 块，原样保存：
    # 下一轮把 assistant 消息发回去时必须带上（尤其是 signature），
    # 否则开了 extended thinking 的模型会直接 400。
    thinking: list[dict] = field(default_factory=list)


class Provider(Protocol):
    def complete(self, system: str, messages: list[dict], tools: list[dict]) -> ModelReply: ...
    def stream(self, system: str, messages: list[dict], tools: list[dict], on_text) -> ModelReply: ...


class AnthropicProvider:
    def __init__(self, settings: Settings, max_tokens: int | None = None) -> None:
        import anthropic  # 延迟导入：跑不联网的测试时不需要装

        self._client = anthropic.Anthropic(
            api_key=settings.require_key(), base_url=settings.base_url
        )
        self.model = settings.model
        self.max_tokens = max_tokens if max_tokens is not None else getattr(settings, "max_tokens", 8192)

    def _request_kwargs(self, system: str, messages: list[dict], tools: list[dict]) -> dict:
        kwargs: dict = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "system": system,
            "messages": messages,
        }
        if tools:
            kwargs["tools"] = tools
        return kwargs

    def stream(self, system: str, messages: list[dict], tools: list[dict],
               on_text) -> ModelReply:
        """流式调用：每来一小段文字就回调 on_text，最后返回完整 ModelReply。

        为什么需要：非流式时界面要等整段回答生成完才显示，看起来像"卡住然后一次性跳出来"。
        """
        kwargs = self._request_kwargs(system, messages, tools)
        with self._client.messages.stream(**kwargs) as stream:
            for chunk in stream.text_stream:
                if chunk:
                    on_text(chunk)
            resp = stream.get_final_message()
        return self._to_reply(resp)

    def _to_reply(self, resp) -> ModelReply:
        text_parts: list[str] = []
        calls: list[ToolCall] = []
        thinking: list[dict] = []
        for block in getattr(resp, "content", []) or []:
            btype = getattr(block, "type", "")
            if btype == "text":
                text_parts.append(getattr(block, "text", ""))
            elif btype == "tool_use":
                calls.append(
                    ToolCall(
                        id=getattr(block, "id", ""),
                        name=getattr(block, "name", ""),
                        arguments=dict(getattr(block, "input", {}) or {}),
                    )
                )
            elif btype == "thinking":
                thinking.append(
                    {
                        "type": "thinking",
                        "thinking": getattr(block, "thinking", ""),
                        "signature": getattr(block, "signature", ""),
                    }
                )
            elif btype == "redacted_thinking":
                thinking.append(
                    {"type": "redacted_thinking", "data": getattr(block, "data", "")}
                )

        usage = getattr(resp, "usage", None)
        return ModelReply(
            text="".join(text_parts),
            tool_calls=calls,
            stop_reason=str(getattr(resp, "stop_reason", "")),
            usage={
                "input_tokens": int(getattr(usage, "input_tokens", 0) or 0),
                "output_tokens": int(getattr(usage, "output_tokens", 0) or 0),
            },
            thinking=thinking,
        )


class OpenAIProvider:
    """OpenAI 兼容协议的示例实现（默认不启用）。

    使用 stdlib urllib，不额外引入 openai SDK。示例覆盖：
    - system/messages 转换
    - tools 转换
    - tool_calls 解析
    - usage/stop_reason 映射

    注意：这是“可工作的最小示例”，不是完整生产实现；
    需要 vendor 特有字段（reasoning、流式增量、缓存等）时应在这一层扩展。
    """

    def __init__(self, settings: Settings, max_tokens: int | None = None) -> None:
        self.api_key = settings.require_key()
        base = (settings.base_url or "https://api.openai.com/v1").rstrip("/")
        # 允许配置成 https://host/v1 或 https://host；两种都尽量兼容
        if base.endswith("/v1") or base.endswith("/openai"):
            self.url = base + "/chat/completions"
        else:
            self.url = base + "/v1/chat/completions"
        self.model = settings.model
        self.max_tokens = (
            max_tokens if max_tokens is not None
            else getattr(settings, "max_tokens", 8192)
        )

    @staticmethod
    def _text(content) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: list[str] = []
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    parts.append(str(block.get("text", "")))
            return "".join(parts)
        return "" if content is None else str(content)

    def _messages(self, system: str, messages: list[dict]) -> list[dict]:
        out: list[dict] = []
        if system:
            out.append({"role": "system", "content": system})
        for message in messages:
            role = message.get("role", "user")
            content = message.get("content")
            if role == "assistant":
                text = self._text(content)
                calls: list[dict] = []
                if isinstance(content, list):
                    for block in content:
                        if not isinstance(block, dict) or block.get("type") != "tool_use":
                            continue
                        calls.append({
                            "id": str(block.get("id", "")),
                            "type": "function",
                            "function": {
                                "name": str(block.get("name", "")),
                                "arguments": json.dumps(
                                    block.get("input") or {}, ensure_ascii=False
                                ),
                            },
                        })
                item: dict = {"role": "assistant", "content": text or None}
                if calls:
                    item["tool_calls"] = calls
                out.append(item)
                continue

            if role == "user" and isinstance(content, list):
                # Anthropic 的 tool_result -> OpenAI 的 role=tool 消息
                text_parts: list[str] = []
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "tool_result":
                        out.append({
                            "role": "tool",
                            "tool_call_id": str(block.get("tool_use_id", "")),
                            "content": self._text(block.get("content", "")),
                        })
                    elif block.get("type") == "text":
                        text_parts.append(str(block.get("text", "")))
                if text_parts:
                    out.append({"role": "user", "content": "".join(text_parts)})
                continue

            out.append({"role": role, "content": self._text(content)})
        return out

    @staticmethod
    def _tools(tools: list[dict]) -> list[dict]:
        result = []
        for tool in tools:
            result.append({
                "type": "function",
                "function": {
                    "name": tool.get("name", ""),
                    "description": tool.get("description", ""),
                    "parameters": tool.get("input_schema") or {"type": "object"},
                },
            })
        return result

    def _payload(self, system: str, messages: list[dict], tools: list[dict]) -> dict:
        payload: dict = {
            "model": self.model,
            "messages": self._messages(system, messages),
            "max_tokens": self.max_tokens,
        }
        if tools:
            payload["tools"] = self._tools(tools)
        return payload

    @staticmethod
    def _stop_reason(reason: str) -> str:
        return {
            "stop": "end_turn",
            "length": "max_tokens",
            "tool_calls": "tool_use",
            "function_call": "tool_use",
            "content_filter": "refusal",
        }.get(reason or "", reason or "")

    def _to_reply(self, data: dict) -> ModelReply:
        choice = (data.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        text = self._text(message.get("content"))
        calls: list[ToolCall] = []
        for item in message.get("tool_calls") or []:
            fn = item.get("function") or {}
            raw_args = fn.get("arguments") or "{}"
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            except (TypeError, ValueError):
                args = {}
            calls.append(ToolCall(
                id=str(item.get("id", "")),
                name=str(fn.get("name", "")),
                arguments=args,
            ))
        usage = data.get("usage") or {}
        return ModelReply(
            text=text,
            tool_calls=calls,
            stop_reason=self._stop_reason(str(choice.get("finish_reason", ""))),
            usage={
                "input_tokens": int(usage.get("prompt_tokens", 0) or 0),
                "output_tokens": int(usage.get("completion_tokens", 0) or 0),
            },
        )

    def complete(self, system: str, messages: list[dict], tools: list[dict]) -> ModelReply:
        body = json.dumps(
            self._payload(system, messages, tools), ensure_ascii=False
        ).encode("utf-8")
        request = urllib.request.Request(
            self.url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                data = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"OpenAI 兼容接口错误 {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"OpenAI 兼容接口连接失败: {exc.reason}") from exc
        return self._to_reply(data)

    def stream(self, system: str, messages: list[dict], tools: list[dict],
               on_text) -> ModelReply:
        # 示例实现不处理 SSE 增量：先完整返回，再一次性回调。
        reply = self.complete(system, messages, tools)
        if reply.text:
            on_text(reply.text)
        return reply


def build_provider(settings: Settings) -> Provider:
    """唯一的 provider 选型入口。

    CLI / 服务端只调用这里；业务模块（loop/team/subagent）不 import 具体实现。
    默认 anthropic，保持原行为；未知名字直接报错，避免静默回退。
    """
    name = (getattr(settings, "provider", "") or "anthropic").strip().lower()
    if name in ("anthropic", "anthropic-compatible", "deepseek"):
        return AnthropicProvider(settings)
    if name in ("openai", "openai-compatible"):
        return OpenAIProvider(settings)
    raise ValueError(
        f"未知 provider: {name!r}（可用: anthropic, openai）"
    )
