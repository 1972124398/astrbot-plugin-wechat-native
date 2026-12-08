"""Model-selected voice replies through the current chat's normal send pipeline."""

import asyncio
import random
from dataclasses import fields
from pathlib import Path

from astrbot.api.event import AstrMessageEvent, MessageChain, MessageEventResult
from astrbot.api.message_components import Plain, Record
from astrbot.core.star.session_llm_manager import SessionServiceManager
from astrbot.core.utils.astrbot_path import get_astrbot_temp_path

from .adapter import track_send_task
from .event import VOICE_TOOL_RESULT
from .native_client import SendError
from .reply_mode import REPLY_MODE_KEY, requested_mode
from .tool_support import ToolError, context, encode, error_result, is_native_event, result

VOICE_TOOL = "wechat_send_voice"
MIN_VOICE_CHARS = 18


class VoiceHandledResult(MessageEventResult):
    def is_llm_result(self) -> bool:
        # Core uses this check to invoke its per-segment TTS. is_model_result()
        # still uses the original content type, preserving text segmentation.
        return False


def can_speak(text: str) -> bool:
    return sum(char.isalnum() for char in text) >= MIN_VOICE_CHARS


def temporary_audio(audio_path):
    path = Path(audio_path).resolve()
    if path.is_relative_to(Path(get_astrbot_temp_path()).resolve()):
        return str(path)
    return None


async def voice_provider(event, astrbot_context):
    ctx = context(event, send=True)
    if not ctx.adapter.native_config.enable_voice_tool or event.should_suppress_sticker_followup():
        raise ToolError("not_available")
    preference = requested_mode(event.get_message_str())
    if (preference or ctx.adapter.reply_modes.current(event.unified_msg_origin)) == "text":
        raise ToolError("not_available", "text_reply_in_progress")
    if not await SessionServiceManager.should_process_tts_request(event):
        raise ToolError("not_available")
    provider = await astrbot_context.get_using_tts_provider_async(event.unified_msg_origin)
    if provider is None:
        raise ToolError("not_available")
    return provider


async def synthesize_voice(event, provider, text):
    audio_path = await provider.get_audio(text)
    if not isinstance(audio_path, str) or not audio_path:
        raise ToolError("not_available")
    if path := await asyncio.to_thread(temporary_audio, audio_path):
        event.track_temporary_local_file(path)
    return Record.fromFileSystem(audio_path, text=text)


async def prepare_auto_voice(event, astrbot_context):
    reply = event.get_result()
    if event.is_stopped() or reply is None or not reply.chain or not reply.is_llm_result():
        return
    config = astrbot_context.get_config(event.unified_msg_origin)
    settings = config.get("provider_tts_settings", {})
    if not settings.get("enable"):
        return

    # Keep all SDK result fields. Only the legacy per-segment TTS check changes.
    handled = VoiceHandledResult(
        **{field.name: getattr(reply, field.name) for field in fields(MessageEventResult)}
    )
    event.set_result(handled)
    if not all(isinstance(part, Plain) for part in reply.chain):
        return
    text = "\n".join(part.text.strip() for part in reply.chain if part.text.strip())
    if not text:
        return
    raw = event.message_obj.raw_message
    thread = raw.get("threadId") if isinstance(raw, dict) else None
    session = event.unified_msg_origin
    async with track_send_task(event.adapter), event.adapter.loop_guard.gate(thread or session):
        preference = requested_mode(event.get_message_str()) or event.adapter.reply_modes.current(
            session
        )
        record = await automatic_record(event, astrbot_context, config, settings, text, preference)
        if event.get_result() is not handled or event.is_stopped():
            return
        if record:
            handled.chain = [record, *reply.chain] if settings.get("dual_output") else [record]
        event.set_extra(
            REPLY_MODE_KEY, event.adapter.reply_modes.begin(session, "voice" if record else "text")
        )


async def automatic_record(event, astrbot_context, config, settings, text, preference):
    if preference == "text" or not can_speak(text) or event.get_extra(VOICE_TOOL_RESULT):
        return None
    try:
        probability = float(settings.get("trigger_probability", 1))
    except (TypeError, ValueError):
        probability = 1.0
    if preference is None and (not 0 < probability or random.random() >= probability):
        return None

    try:
        if not await SessionServiceManager.should_process_tts_request(event):
            return None
        provider = await astrbot_context.get_using_tts_provider_async(event.unified_msg_origin)
        if provider is None:
            return None
        prefix = config.get("platform_settings", {}).get("reply_prefix", "")
        return await synthesize_voice(event, provider, prefix + text)
    except Exception as error:
        error_result("send_voice", error)
        return None


async def run_voice(event, text, astrbot_context):
    action = "send_voice"
    try:
        if is_native_event(event) and (previous := event.get_extra(VOICE_TOOL_RESULT)):
            return encode(dict(previous, replayed=True))
        if not isinstance(text, str) or not 1 <= len(text.strip()) <= 600:
            raise ToolError("invalid_request")
        if not can_speak(text):
            return encode(
                result(
                    action,
                    "invalid_request",
                    reason="voice_text_too_short",
                    message="这句直接用文字回复即可。语音适合连贯的一段话。",
                )
            )
        ctx = context(event, send=True)
        adapter = ctx.adapter
        async with track_send_task(adapter), adapter.loop_guard.gate(ctx.thread):
            if previous := event.get_extra(VOICE_TOOL_RESULT):
                return encode(dict(previous, replayed=True))
            provider = await voice_provider(event, astrbot_context)
            try:
                record = await synthesize_voice(event, provider, text.strip())
            except Exception as error:
                value = error_result(action, error)
                event.set_extra(VOICE_TOOL_RESULT, value)
                return encode(value)
            ctx = context(event, send=True)
            chain = MessageChain([record])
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
                session = event.unified_msg_origin
                selection = adapter.reply_modes.begin(session, "voice")
                adapter.reply_modes.finish(session, selection, delivered=True)
                await AstrMessageEvent.send(event, chain)
            return encode(value)
    except ToolError as error:
        if error.reason == "text_reply_in_progress":
            return encode(
                result(
                    action,
                    error.status,
                    reason=error.reason,
                    message="这几轮正在用文字交流，请直接用文字回复。",
                )
            )
        return encode(error_result(action, error))
    except Exception as error:
        return encode(error_result(action, error))
