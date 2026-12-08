"""Model-selected voice replies through the current chat's normal send pipeline."""

import asyncio
from pathlib import Path

from astrbot.api.event import AstrMessageEvent, MessageChain
from astrbot.api.message_components import Record
from astrbot.core.star.session_llm_manager import SessionServiceManager
from astrbot.core.utils.astrbot_path import get_astrbot_temp_path

from .adapter import track_send_task
from .event import VOICE_TOOL_RESULT
from .native_client import SendError
from .tool_support import ToolError, context, encode, error_result, is_native_event, result

VOICE_TOOL = "wechat_send_voice"


def temporary_audio(audio_path):
    path = Path(audio_path).resolve()
    if path.is_relative_to(Path(get_astrbot_temp_path()).resolve()):
        return str(path)
    return None


async def voice_provider(event, astrbot_context):
    ctx = context(event, send=True)
    if not ctx.adapter.native_config.enable_voice_tool or event.should_suppress_sticker_followup():
        raise ToolError("not_available")
    if not await SessionServiceManager.should_process_tts_request(event):
        raise ToolError("not_available")
    provider = await astrbot_context.get_using_tts_provider_async(event.unified_msg_origin)
    if provider is None:
        raise ToolError("not_available")
    return provider


async def run_voice(event, text, astrbot_context):
    action = "send_voice"
    try:
        if is_native_event(event) and (previous := event.get_extra(VOICE_TOOL_RESULT)):
            return encode(dict(previous, replayed=True))
        if not isinstance(text, str) or not 1 <= len(text.strip()) <= 300:
            raise ToolError("invalid_request")
        ctx = context(event, send=True)
        adapter = ctx.adapter
        async with track_send_task(adapter), adapter.loop_guard.gate(ctx.thread):
            if previous := event.get_extra(VOICE_TOOL_RESULT):
                return encode(dict(previous, replayed=True))
            provider = await voice_provider(event, astrbot_context)
            try:
                audio_path = await provider.get_audio(text.strip())
            except Exception as error:
                value = error_result(action, error)
                event.set_extra(VOICE_TOOL_RESULT, value)
                return encode(value)
            if not isinstance(audio_path, str) or not audio_path:
                raise ToolError("not_available")
            if path := await asyncio.to_thread(temporary_audio, audio_path):
                event.track_temporary_local_file(path)

            ctx = context(event, send=True)
            chain = MessageChain([Record.fromFileSystem(audio_path)])
            try:
                # The thread gate is already held. The adapter owns the send lock and receipt.
                sent = await adapter._send_chain(
                    ctx.thread, chain, source=event.message_obj.raw_message, event=event
                )
            except SendError as error:
                status = "failed" if error.state in {"failed", "cancelled"} else "needs_review"
                value = result(action, status)
            else:
                if not sent:
                    raise ToolError("not_available")
                value = result(action, "success", message="Native 已接受当前聊天的语音回复")

            event.set_extra(VOICE_TOOL_RESULT, value)
            if value["ok"]:
                await AstrMessageEvent.send(event, chain)
            return encode(value)
    except Exception as error:
        return encode(error_result(action, error))
