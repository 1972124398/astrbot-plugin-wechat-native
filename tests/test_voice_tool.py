import asyncio
import json
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from astrbot.api.event import MessageChain, MessageEventResult
from astrbot.api.message_components import Plain, Record
from astrbot.api.provider import ProviderRequest
from astrbot.core.agent.tool import ToolSet
from astrbot.core.config import DEFAULT_CONFIG
from astrbot.core.message.message_event_result import ResultContentType
from astrbot.core.pipeline.result_decorate import stage as decorate_stage
from astrbot.core.provider.register import llm_tools
from conftest import module
from test_adapter import message, native_event
from test_history_tools import tool_event
from test_voice import WAV, env

VOICE_TEXT = "来听个小故事。有一盏灯在海上亮了一整夜，等着迟归的人。"
SECOND_VOICE_TEXT = "再讲一段故事吧。那盏小灯直到天亮，才终于等来了第一艘船。"


@pytest.fixture
async def voice_event(serve, tmp_path, monkeypatch):
    main = module("main")
    adapter, event, msg = await tool_event(serve, tmp_path)
    plugin = object.__new__(main.WeChatNativePlugin)
    provider = SimpleNamespace(get_audio=AsyncMock(return_value=str(tmp_path / "voice.wav")))
    plugin.context = SimpleNamespace(get_using_tts_provider_async=AsyncMock(return_value=provider))
    plugin.context.get_config = lambda _umo: {
        "provider_tts_settings": {"enable": True, "trigger_probability": 1},
        "platform_settings": {"reply_prefix": ""},
    }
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
        plugin.wechat_send_voice(event, VOICE_TEXT),
        plugin.wechat_send_voice(event, SECOND_VOICE_TEXT),
    )
    assert json.loads(first)["status"] == "success"
    assert json.loads(second)["replayed"] is True
    provider.get_audio.assert_awaited_once_with(VOICE_TEXT)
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
    unavailable = json.loads(await plugin.wechat_send_voice(event, VOICE_TEXT))
    assert unavailable["status"] == "not_available"
    provider.get_audio.assert_not_awaited()
    adapter._send_chain.assert_not_awaited()


async def test_voice_tool_respects_robot_switch(voice_event):
    plugin, adapter, event, _, provider = voice_event
    adapter.native_config = replace(adapter.native_config, enable_voice_tool=False)
    value = json.loads(await plugin.wechat_send_voice(event, VOICE_TEXT))
    assert value["status"] == "not_available"
    provider.get_audio.assert_not_awaited()


async def test_voice_tool_leaves_text_fallback_after_synthesis_error(voice_event):
    plugin, adapter, event, _, provider = voice_event
    provider.get_audio.side_effect = RuntimeError("test synthesis error")
    value = json.loads(await plugin.wechat_send_voice(event, VOICE_TEXT))
    assert value["status"] == "failed"
    assert not event.should_suppress_voice_followup()
    adapter._send_chain.assert_not_awaited()
    assert json.loads(await plugin.wechat_send_voice(event, SECOND_VOICE_TEXT))["replayed"] is True
    provider.get_audio.assert_awaited_once()


async def test_voice_tool_keeps_uncertain_receipt_and_does_not_retry(voice_event):
    plugin, adapter, event, _, provider = voice_event
    adapter._send_chain.side_effect = module("native_client").SendError("status_unavailable", "key")
    for _ in range(2):
        value = json.loads(await plugin.wechat_send_voice(event, VOICE_TEXT))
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
    value = json.loads(await plugin.wechat_send_voice(event, VOICE_TEXT))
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
        assert json.loads(await plugin.wechat_send_voice(event, VOICE_TEXT))["ok"]
        await event.send(MessageChain().message("语音发好了。"))
        [(filename, mime, audio)] = native.uploads
        assert (filename, mime) == ("voice.wav", "audio/wav")
        assert len(audio) > len(WAV)
        [(key, payload)] = native.posts
        assert payload == {"threadId": msg["threadId"], "kind": "voice", "sourceId": "src-0"}
        assert adapter.state.send_record(key)["state"] == "accepted"
    finally:
        await adapter.terminate()


async def test_short_tool_reply_stays_text(voice_event):
    plugin, adapter, event, _, provider = voice_event
    outcome = json.loads(await plugin.wechat_send_voice(event, "好呀！"))
    assert outcome["reason"] == "voice_text_too_short"
    assert not event.should_suppress_voice_followup()
    provider.get_audio.assert_not_awaited()
    adapter._send_chain.assert_not_awaited()


@pytest.mark.parametrize("dual_output", [False, True])
async def test_auto_tts_synthesizes_whole_reply_once(voice_event, dual_output):
    plugin, _, event, _, provider = voice_event
    original = [Plain("来听个小故事。"), Plain("有一盏灯在海上亮了一整夜，等着迟归的人。")]
    conf = plugin.context.get_config(event.unified_msg_origin)
    conf["provider_tts_settings"]["dual_output"] = dual_output
    conf["platform_settings"]["reply_prefix"] = "旅人说："
    plugin.context.get_config = lambda _umo: conf
    event.set_result(
        MessageEventResult(chain=original, result_content_type=ResultContentType.LLM_RESULT)
    )
    await plugin.prepare_voice_reply(event)
    reply = event.get_result()
    provider.get_audio.assert_awaited_once_with(
        "旅人说：来听个小故事。\n有一盏灯在海上亮了一整夜，等着迟归的人。"
    )
    assert reply.is_model_result() and not reply.is_llm_result()
    assert isinstance(reply.chain[0], Record)
    assert reply.chain[1:] == (original if dual_output else [])


@pytest.mark.parametrize(
    "text,probability,fail",
    [
        ("好呀。", 1, False),
        (VOICE_TEXT, 0, False),
        (VOICE_TEXT, 1, True),
    ],
)
async def test_auto_voice_fallback_preserves_text(voice_event, text, probability, fail):
    plugin, _, event, _, provider = voice_event
    conf = plugin.context.get_config(event.unified_msg_origin)
    conf["provider_tts_settings"]["trigger_probability"] = probability
    plugin.context.get_config = lambda _umo: conf
    if fail:
        provider.get_audio.side_effect = RuntimeError("service unavailable")
    original = [Plain(text)]
    event.set_result(
        MessageEventResult(chain=original, result_content_type=ResultContentType.LLM_RESULT)
    )
    await plugin.prepare_voice_reply(event)
    reply = event.get_result()
    assert provider.get_audio.await_count == int(fail)
    assert reply.chain == original
    assert reply.is_model_result() and not reply.is_llm_result()


@pytest.mark.parametrize("probability", [0, 1])
async def test_native_voice_with_astrbot_text_segmentation(voice_event, monkeypatch, probability):
    plugin, _, event, _, provider = voice_event
    config = deepcopy(DEFAULT_CONFIG)
    config["provider_tts_settings"].update(enable=True, trigger_probability=probability)
    config["platform_settings"]["segmented_reply"].update(enable=True, only_llm_result=True)
    config["platform_settings"].update(reply_prefix="听我说。", reply_with_quote=True)
    plugin.context.get_config = lambda _umo: config
    handler = SimpleNamespace(
        handler_module_path="test_native_voice",
        handler_name="voice",
        handler=plugin.prepare_voice_reply,
    )
    monkeypatch.setitem(decorate_stage.star_map, "test_native_voice", SimpleNamespace(name="voice"))
    monkeypatch.setattr(
        decorate_stage.star_handlers_registry,
        "get_handlers_by_event_type",
        lambda *_a, **_k: [handler],
    )
    stage = decorate_stage.ResultDecorateStage()
    await stage.initialize(
        SimpleNamespace(
            astrbot_config=config, plugin_manager=SimpleNamespace(context=plugin.context)
        )
    )
    event.set_result(
        MessageEventResult(
            chain=[Plain(VOICE_TEXT)], result_content_type=ResultContentType.LLM_RESULT
        )
    )
    async for _ in stage.process(event):
        pass
    chain = event.get_result().chain
    if probability:
        provider.get_audio.assert_awaited_once_with("听我说。" + VOICE_TEXT)
        assert len(chain) == 1 and isinstance(chain[0], Record)
    else:
        provider.get_audio.assert_not_awaited()
        assert [part.text for part in chain if isinstance(part, Plain)] == [
            "听我说。",
            "来听个小故事。",
            "有一盏灯在海上亮了一整夜，等着迟归的人。",
        ]
        assert chain[0].type.name == "Reply"


def next_turn(adapter, msg, index, **changes):
    raw = {**msg, "id": f"turn-{index}", "serverId": str(1000 + index), **changes}
    adapter.state.accept(str(index), raw["id"], raw["threadId"], raw["serverId"], "queued")
    return module("event").WeChatNativeEvent(
        module("event").convert_message(raw, adapter.native_config, "bot"), adapter
    )


async def prepare_turn(plugin, event, text=VOICE_TEXT):
    event.set_result(
        MessageEventResult(chain=[Plain(text)], result_content_type=ResultContentType.LLM_RESULT)
    )
    await plugin.prepare_voice_reply(event)
    return event.get_result()


async def test_short_reply_switches_voice_to_text_for_following_turns(voice_event):
    plugin, adapter, first, msg, provider = voice_event
    first_reply = await prepare_turn(plugin, first)
    await first.send(first_reply)
    assert isinstance(first_reply.chain[0], Record)
    second = next_turn(adapter, msg, 2)
    reply = await prepare_turn(plugin, second, "好呀。")
    await second.send(reply)
    third = next_turn(adapter, msg, 3)
    assert isinstance((await prepare_turn(plugin, third)).chain[0], Plain)
    provider.get_audio.assert_awaited_once()


async def test_model_voice_is_continued_then_expires(voice_event):
    plugin, adapter, first, msg, provider = voice_event
    conf = plugin.context.get_config(first.unified_msg_origin)
    conf["provider_tts_settings"]["trigger_probability"] = 0
    plugin.context.get_config = lambda _umo: conf
    now = 100.0
    adapter.reply_modes.clock = lambda: now
    assert json.loads(await plugin.wechat_send_voice(first, VOICE_TEXT))["ok"]
    now += 119
    second = next_turn(adapter, msg, 2)
    reply = await prepare_turn(plugin, second, SECOND_VOICE_TEXT)
    assert isinstance(reply.chain[0], Record)
    await second.send(reply)
    now += 120
    third = next_turn(adapter, msg, 3)
    assert isinstance((await prepare_turn(plugin, third)).chain[0], Plain)
    assert provider.get_audio.await_count == 2


async def test_text_window_blocks_voice_tool_except_for_explicit_voice_request(voice_event):
    plugin, adapter, first, msg, provider = voice_event
    await first.send(await prepare_turn(plugin, first, "好呀。"))
    second = next_turn(adapter, msg, 2)
    value = json.loads(await plugin.wechat_send_voice(second, VOICE_TEXT))
    assert value["reason"] == "text_reply_in_progress"
    provider.get_audio.assert_not_awaited()
    third = next_turn(adapter, msg, 3, body="用语音说")
    assert json.loads(await plugin.wechat_send_voice(third, VOICE_TEXT))["ok"]


async def test_reply_modes_isolate_chats_and_roll_back_failed_text(voice_event):
    plugin, adapter, first, msg, provider = voice_event
    await first.send(await prepare_turn(plugin, first, "好呀。"))
    separate = next_turn(adapter, msg, 2, threadId="another-peer")
    reply = await prepare_turn(plugin, separate)
    assert isinstance(reply.chain[0], Record)
    await separate.send(reply)
    switch = next_turn(adapter, msg, 3, threadId="another-peer", body="用文字回")
    text = await prepare_turn(plugin, switch)
    assert isinstance(text.chain[0], Plain)
    adapter._send_chain.return_value = False
    await switch.send(text)
    another = next_turn(adapter, msg, 4, threadId="another-peer")
    assert isinstance((await prepare_turn(plugin, another)).chain[0], Record)
    assert provider.get_audio.await_count == 2


async def test_overlapping_turns_reuse_pending_format(voice_event):
    plugin, adapter, first, msg, provider = voice_event
    await prepare_turn(plugin, first, "好呀。")
    second = next_turn(adapter, msg, 2)
    assert isinstance((await prepare_turn(plugin, second)).chain[0], Plain)
    provider.get_audio.assert_not_awaited()
