"""Real-time duplex WebSocket route for 16kHz PCM audio streaming.

Performs Silero VAD gating, speech segment accumulation, and dispatches to
TranscriptionPipeline for transcription inference and conversational post-processing.
"""

import asyncio
import json
import logging
import time
from typing import Any, Dict, Optional
from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect

from ..config import settings
from ..engine.pipeline import TranscriptionPipeline
from ..engine.transcription import get_transcriber
from ..engine.vad import SileroVAD
from ..engine.context import MAX_VOCABULARY_CHARS, TranscriptContext
from ..engine.diarization import OnlineDiarizer
from ..engine.wakeword import WakeUtterance, WakeWordGate
from .origins import origin_allowed

logger = logging.getLogger(__name__)

router = APIRouter(tags=["websocket"])


@router.websocket("/ws/audio")
async def audio_websocket_endpoint(
    websocket: WebSocket,
    language: str = Query(default="en"),
    mode: str = Query(default="flow"),  # "flow", "raw", "action"
    denoise: bool = Query(default=True),
    context_enabled: bool = Query(default=False),
    wake_word: bool = Query(default=False),
    diarize: bool = Query(default=False),
) -> None:
    """Duplex streaming WebSocket endpoint.

    Ingests 16kHz 16-bit PCM binary frames, applies Silero VAD gating,
    and returns formatted transcripts upon voice completion without disk storage.
    """
    if not origin_allowed(websocket.headers.get("origin")):
        logger.warning("Rejected WebSocket from disallowed origin")
        await websocket.close(code=1008)
        return
    await websocket.accept()
    try:
        wake_gate = await asyncio.to_thread(WakeWordGate) if wake_word else None
        diarizer = await asyncio.to_thread(OnlineDiarizer) if diarize else None
    except (ImportError, ValueError, RuntimeError, OSError):
        await websocket.send_json({"type": "ERROR", "message": "Requested voice feature is unavailable; configure local models and optional voice dependencies"})
        await websocket.close(code=1011)
        return
    context_window = TranscriptContext()
    vocabulary = ""  # set by a CONFIG message, never the URL: request URLs end up in access logs
    wake_utterance = WakeUtterance()
    logger.info("WebSocket connection established (language=%s, mode=%s, denoise=%s)", language, mode, denoise)

    # Isolated per-connection VAD and transcription pipeline
    vad = SileroVAD(
        model_path=settings.SILERO_MODEL_PATH or None,
        sample_rate=settings.SAMPLE_RATE,
        threshold=settings.VAD_THRESHOLD,
    )
    pipeline = TranscriptionPipeline(sample_rate=settings.SAMPLE_RATE, default_denoise=denoise)

    session_lang = language
    session_mode = mode
    action_schema: Optional[Dict[str, Any]] = None

    # Audio accumulation state
    audio_buffer = bytearray()
    has_speech_started = False
    silence_start_time: Optional[float] = None
    bytes_per_second = settings.SAMPLE_RATE * 2  # 16,000 samples * 2 bytes/sample = 32,000 bytes/sec
    max_buffer_bytes = int(settings.MAX_BUFFER_SECONDS * bytes_per_second)
    silence_threshold_sec = settings.VAD_SILENCE_DURATION_MS / 1000.0

    async def flush_and_transcribe(reason: str = "silence") -> None:
        nonlocal audio_buffer, has_speech_started, silence_start_time

        if len(audio_buffer) < 3200:  # < 0.1s
            audio_buffer.clear()
            has_speech_started = False
            silence_start_time = None
            vad.reset_state()
            wake_utterance.reset()
            if wake_gate:
                wake_gate.reset()
            return

        pcm_to_process = bytes(audio_buffer)
        audio_buffer.clear()
        has_speech_started = False
        silence_start_time = None
        vad.reset_state()

        try:
            logger.debug("Transcribing utterance (%d bytes, reason: %s)...", len(pcm_to_process), reason)
            transcriber = get_transcriber()
            result = await pipeline.process(
                pcm_bytes=pcm_to_process,
                language=session_lang,
                mode=session_mode,
                denoise=denoise,
                action_schema=action_schema,
                transcriber=transcriber,
                vocabulary=vocabulary,
                context=context_window.text if context_enabled else "",
            )

            speaker = None
            if diarizer and result.text:
                try:
                    speaker = await asyncio.to_thread(diarizer.identify, pcm_to_process)
                except Exception:
                    logger.warning("Speaker embedding unavailable for this utterance")
            if context_enabled and result.text:
                context_window.commit(result.text)

            response_payload = {
                "type": "RESULT",
                "raw": result.raw,
                "text": result.text,
                "action": result.action,
                "duration_ms": result.duration_ms,
            }
            if diarizer:
                response_payload["speaker"] = speaker
            await websocket.send_text(json.dumps(response_payload))
        except Exception as exc:
            logger.error("Error during utterance processing: %s", exc)
            await websocket.send_text(
                json.dumps(
                    {
                        "type": "ERROR",
                        "message": str(exc),
                    }
                )
            )
        finally:
            wake_utterance.reset()
            if wake_gate:
                wake_gate.reset()

    try:
        while True:
            message = await websocket.receive()

            if "bytes" in message and message["bytes"]:
                chunk: bytes = message["bytes"]
                if len(chunk) > max_buffer_bytes or len(chunk) % 2:
                    await websocket.send_json({"type": "ERROR", "message": "Invalid PCM frame size"})
                    continue
                if wake_gate:
                    was_active = wake_gate.active
                    chunk = await asyncio.to_thread(wake_gate.feed, chunk)
                    if not chunk:
                        continue
                    if not was_active:
                        await websocket.send_json({"type": "WAKE"})
                audio_buffer.extend(chunk)

                # Evaluate VAD on the received chunk
                is_speech = vad.is_speech(chunk)
                now = time.perf_counter()

                if wake_gate:
                    wake_utterance.add(len(chunk), is_speech)
                    if wake_utterance.abandoned:
                        audio_buffer.clear()
                        has_speech_started = False
                        silence_start_time = None
                        vad.reset_state()
                        wake_utterance.reset()
                        wake_gate.reset()
                        await websocket.send_json({"type": "SLEEP"})
                        continue

                if is_speech:
                    has_speech_started = not wake_gate or wake_utterance.has_command
                    silence_start_time = None
                else:
                    if has_speech_started:
                        if silence_start_time is None:
                            silence_start_time = now
                        elif (now - silence_start_time) >= silence_threshold_sec:
                            # Silence window satisfied after speech -> flush segment
                            await flush_and_transcribe(reason="vad_silence")

                # Safeguard: Force flush if buffer hits max duration
                if len(audio_buffer) >= max_buffer_bytes:
                    await flush_and_transcribe(reason="max_buffer")

            elif "text" in message and message["text"]:
                try:
                    payload = json.loads(message["text"])
                    msg_type = payload.get("type", "").upper()

                    if msg_type == "CONFIG":
                        if "vocabulary" in payload:
                            value = payload["vocabulary"]
                            if not isinstance(value, str) or len(value) > MAX_VOCABULARY_CHARS:
                                await websocket.send_json({"type": "ERROR", "message": "Invalid vocabulary"})
                                continue
                            vocabulary = value
                            context_window.reset()
                        if "context_enabled" in payload:
                            if not isinstance(payload["context_enabled"], bool):
                                await websocket.send_json({"type": "ERROR", "message": "context_enabled must be boolean"})
                                continue
                            context_enabled = payload["context_enabled"]
                            context_window.reset()
                        if "language" in payload:
                            session_lang = payload["language"]
                            context_window.reset()
                        if "mode" in payload:
                            session_mode = payload["mode"]
                        if "schema" in payload:
                            action_schema = payload["schema"]
                        await websocket.send_text(
                            json.dumps({"type": "CONFIG_ACK", "language": session_lang, "mode": session_mode,
                                        "context_enabled": context_enabled, "wake_word": wake_word, "diarize": diarize})
                        )

                    elif msg_type == "FLUSH":
                        # Client requested explicit finalization
                        await flush_and_transcribe(reason="client_flush")

                    elif msg_type == "RESET":
                        audio_buffer.clear()
                        has_speech_started = False
                        silence_start_time = None
                        vad.reset_state()
                        context_window.reset()
                        wake_utterance.reset()
                        if wake_gate:
                            wake_gate.reset()
                        if diarizer:
                            diarizer.reset()
                        await websocket.send_text(json.dumps({"type": "RESET_ACK"}))

                except json.JSONDecodeError:
                    logger.warning("Received invalid non-JSON control frame")

    except WebSocketDisconnect:
        logger.info("Client disconnected from WebSocket cleanly")
    except Exception as exc:
        logger.warning("WebSocket session error or abort: %s", exc)
    finally:
        audio_buffer.clear()
        vad.reset_state()
        context_window.reset()
        if diarizer:
            diarizer.reset()
