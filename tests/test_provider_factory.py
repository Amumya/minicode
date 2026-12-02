"""Provider 选型与 OpenAI 兼容适配器的离线测试。"""

from minicode.config import Settings
from minicode.provider import (
    AnthropicProvider,
    OpenAIProvider,
    build_provider,
)


def _settings(**overrides) -> Settings:
    values = {
        "api_key": "fake-key",
        "base_url": "https://api.example.com/v1",
        "model": "test-model",
    }
    values.update(overrides)
    return Settings(**values)


def test_default_provider_is_anthropic():
    settings = _settings()
    assert settings.provider == "anthropic"
    assert isinstance(build_provider(settings), AnthropicProvider)


def test_openai_provider_is_selectable_but_not_default():
    settings = _settings(provider="openai")
    provider = build_provider(settings)
    assert isinstance(provider, OpenAIProvider)
    assert provider.url == "https://api.example.com/v1/chat/completions"


def test_unknown_provider_fails_fast():
    try:
        build_provider(_settings(provider="nope"))
    except ValueError as exc:
        assert "未知 provider" in str(exc)
    else:  # pragma: no cover - 没抛异常才算失败
        raise AssertionError("unknown provider should raise")


def test_openai_adapter_converts_tool_messages_and_result():
    provider = OpenAIProvider(_settings(provider="openai"))
    messages = [
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "准备读取"},
                {"type": "tool_use", "id": "call_1", "name": "read_file",
                 "input": {"path": "a.txt"}},
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "call_1", "content": "hello"},
                {"type": "text", "text": "继续"},
            ],
        },
    ]
    converted = provider._messages("system", messages)

    assert converted[0] == {"role": "system", "content": "system"}
    assistant = converted[1]
    assert assistant["role"] == "assistant"
    assert assistant["content"] == "准备读取"
    assert assistant["tool_calls"][0]["id"] == "call_1"
    assert assistant["tool_calls"][0]["function"]["name"] == "read_file"

    tool = converted[2]
    assert tool == {"role": "tool", "tool_call_id": "call_1", "content": "hello"}
    assert converted[3] == {"role": "user", "content": "继续"}

    reply = provider._to_reply({
        "choices": [{
            "message": {
                "content": "完成",
                "tool_calls": [{
                    "id": "call_2",
                    "function": {"name": "write_file", "arguments": '{"path":"b.txt"}'},
                }],
            },
            "finish_reason": "tool_calls",
        }],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    })
    assert reply.text == "完成"
    assert reply.tool_calls[0].name == "write_file"
    assert reply.tool_calls[0].arguments == {"path": "b.txt"}
    assert reply.stop_reason == "tool_use"
    assert reply.usage == {"input_tokens": 10, "output_tokens": 5}
