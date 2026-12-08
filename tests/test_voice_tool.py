import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from astrbot.api.event import MessageChain
from astrbot.api.message_components import Record
from astrbot.api.provider import ProviderRequest
from astrbot.core.agent.tool import ToolSet
from astrbot.core.provider.register import llm_tools
from conftest import module
from test_adapter import message, native_event
from test_history_tools import tool_event
from test_voice import WAV, env


@pytest.fixture
async def voice_event(serve, tmp_path, monkeypatch):
    main = module("main")
    adapter, event, msg = await tool_event(serve, tmp_path)
    plugin = object.__new__(main.WeChatNativePlugin)
    provider = SimpleNamespace(get_audio=AsyncMock(return_value=str(tmp_path / "voice.wav")))
    plugin.context = SimpleNamespace(get_using_tts_provider_async=AsyncMock(return_value=provider))
    session = module("voice_tools").SessionServiceManager
    monkeypatch.setattr(session, "should_process_tts_request", AsyncMock(return_value=True))
    adapter._send_chain = AsyncMock(return_value=True)
    try:
        yield plugin, adapter, event, msg, provider
    finally:
        await adapter.terminate()


async def test_voice_tool_uses_session_tts_sends_once_and_suppresses_followup(voice_event):
    plugin, adapter, event, msg, provider = voice_event
    first, second = await asyncio.gather(
        plugin.wechat_send_voice(event, "来听个小故事。"),
        plugin.wechat_send_voice(event, "再来一条。"),
    )
    assert json.loads(first)["status"] == "success"
    assert json.loads(second)["replayed"] is True
    provider.get_audio.assert_awaited_once_with("来听个小故事。")
    plugin.context.get_using_tts_provider_async.assert_awaited_with(event.unified_msg_origin)
    (thread, chain), kwargs = adapter._send_chain.await_args
    assert thread == msg["threadId"] and kwargs == {"source": msg, "event": event}
    assert isinstance(chain.chain[0], Record)
    await event.send(MessageChain().message("语音发好了。"))
    assert adapter._send_chain.await_count == 1


async def test_voice_tool_is_scoped_and_retains_other_tools_without_tts(voice_event):
    plugin, adapter, event, _, provider = voice_event
    tools = ToolSet(
        [llm_tools.get_func(name) for name in ("wechat_send_voice", "wechat_send_sticker")]
    )
    request = ProviderRequest(func_tool=tools)
    await plugin.scope_voice_tool(object(), request)
    assert request.func_tool.names() == ["wechat_send_sticker"]
    request.func_tool = tools
    await plugin.scope_voice_tool(event, request)
    assert request.func_tool is tools
    plugin.context.get_using_tts_provider_async.return_value = None
    await plugin.scope_voice_tool(event, request)
    assert request.func_tool.names() == ["wechat_send_sticker"]
    assert "wechat_send_voice" in tools.names()
    assert json.loads(await plugin.wechat_send_voice(event, "你好。"))["status"] == "not_available"
    provider.get_audio.assert_not_awaited()
    adapter._send_chain.assert_not_awaited()


async def test_voice_tool_respects_robot_switch(voice_event):
    plugin, adapter, event, _, provider = voice_event
    adapter.native_config = replace(adapter.native_config, enable_voice_tool=False)
    value = json.loads(await plugin.wechat_send_voice(event, "你好。"))
    assert value["status"] == "not_available"
    provider.get_audio.assert_not_awaited()


async def test_voice_tool_leaves_text_fallback_after_synthesis_error(voice_event):
    plugin, adapter, event, _, provider = voice_event
    provider.get_audio.side_effect = RuntimeError("test synthesis error")
    value = json.loads(await plugin.wechat_send_voice(event, "你好。"))
    assert value["status"] == "failed"
    assert not event.should_suppress_voice_followup()
    adapter._send_chain.assert_not_awaited()
    assert json.loads(await plugin.wechat_send_voice(event, "再试试。"))["replayed"] is True
    provider.get_audio.assert_awaited_once()


async def test_voice_tool_keeps_uncertain_receipt_and_does_not_retry(voice_event):
    plugin, adapter, event, _, provider = voice_event
    adapter._send_chain.side_effect = module("native_client").SendError("status_unavailable", "key")
    for _ in range(2):
        value = json.loads(await plugin.wechat_send_voice(event, "你好。"))
        assert value["status"] == "needs_review"
    assert event.should_suppress_voice_followup()
    adapter._send_chain.assert_awaited_once()
    provider.get_audio.assert_awaited_once()


async def test_voice_tool_rechecks_original_message_after_synthesizing(voice_event):
    plugin, adapter, event, msg, provider = voice_event

    async def synthesize(_text):
        adapter.state.mark_message(msg["id"], "recalled")
        return "voice.wav"

    provider.get_audio.side_effect = synthesize
    value = json.loads(await plugin.wechat_send_voice(event, "你好。"))
    assert value["status"] == "permission_denied"
    adapter._send_chain.assert_not_awaited()


async def test_voice_tool_uploads_tts_and_records_native_receipt(serve, tmp_path, monkeypatch):
    msg = message()
    native = await env(serve, tmp_path, msg)
    adapter = native.adapter
    try:
        await adapter.process_native_event(native_event(msg))
        event = native.queue.get_nowait()
        wav = tmp_path / "voice.wav"
        wav.write_bytes(WAV)
        provider = SimpleNamespace(get_audio=AsyncMock(return_value=str(wav)))
        plugin = object.__new__(module("main").WeChatNativePlugin)
        plugin.context = SimpleNamespace(
            get_using_tts_provider_async=AsyncMock(return_value=provider)
        )
        session = module("voice_tools").SessionServiceManager
        monkeypatch.setattr(session, "should_process_tts_request", AsyncMock(return_value=True))
        assert json.loads(await plugin.wechat_send_voice(event, "你好。"))["ok"]
        await event.send(MessageChain().message("语音发好了。"))
        assert native.uploads == [("voice.wav", "audio/wav", WAV)]
        [(key, payload)] = native.posts
        assert payload == {"threadId": msg["threadId"], "kind": "voice", "sourceId": "src-0"}
        assert adapter.state.send_record(key)["state"] == "accepted"
    finally:
        await adapter.terminate()
