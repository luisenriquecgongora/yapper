"""HTTP audio transcription endpoint supporting both raw binary streams and multipart uploads."""

import asyncio
import io
import logging
import wave
from typing import Any, Dict, Literal, Optional
from fastapi import APIRouter, HTTPException, Query, Request

from ..config import settings
from ..engine.pipeline import TranscriptionPipeline
from ..engine.context import MAX_CONTEXT_CHARS, MAX_VOCABULARY_CHARS
from .history import get_history_store

logger = logging.getLogger(__name__)

router = APIRouter(tags=["transcribe"])

# Reusable shared transcription pipeline
_pipeline = TranscriptionPipeline()


def extract_pcm_from_wav(wav_bytes: bytes) -> bytes:
    """Extract raw 16kHz 16-bit mono PCM frames from WAV container."""
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            return wf.readframes(wf.getnframes())
    except Exception:
        # If not a standard WAV or already raw PCM, return bytes as-is
        return wav_bytes


@router.post("/api/transcribe")
async def transcribe_audio_endpoint(
    request: Request,
    language: str = Query(default="en"),
    mode: str = Query(default="flow"),
    denoise: bool = Query(default=True),
    model: Optional[str] = Query(default=None),
    save_history: bool = Query(default=True),
    postprocess: Optional[Literal["auto", "off", "rules", "local_llm"]] = Query(default=None),
) -> Dict[str, Any]:
    """Transcribe an audio payload (WAV or 16-bit PCM) into clean text with conversational post-processing.

    Accepts:
    - Raw binary audio body with Content-Type: audio/wav or application/octet-stream
    - Multipart form-data with 'file' field
    """
    content_type = request.headers.get("content-type", "")
    vocabulary = ""
    context = ""

    # 1. Parse audio payload
    if "multipart/form-data" in content_type:
        form = await request.form()
        uploaded_file = form.get("file")
        if not uploaded_file or not hasattr(uploaded_file, "read"):
            raise HTTPException(status_code=400, detail="Missing 'file' field in multipart form data.")
        raw_audio_bytes = await uploaded_file.read()
        if not model and "model" in form:
            model = str(form.get("model"))
        if language == "en" and "language" in form:
            language = str(form.get("language"))
        vocabulary = str(form.get("vocabulary", ""))
        context = str(form.get("context", ""))
        if len(vocabulary) > MAX_VOCABULARY_CHARS or len(context) > MAX_CONTEXT_CHARS:
            raise HTTPException(status_code=422, detail="Transcription hints exceed their length limit")
    else:
        raw_audio_bytes = await request.body()

    if not raw_audio_bytes or len(raw_audio_bytes) < 64:
        raise HTTPException(status_code=400, detail="Empty or invalid audio payload.")

    # 2. Extract PCM from WAV header if present
    pcm_bytes = extract_pcm_from_wav(raw_audio_bytes)

    # 3. Process via unified pipeline
    try:
        result = await _pipeline.process(
            pcm_bytes=pcm_bytes,
            language=language,
            mode=mode,
            denoise=denoise,
            model=model,
            postprocess=postprocess,
            vocabulary=vocabulary,
            context=context,
        )
    except Exception as exc:
        logger.error("Transcription execution error: %s", exc)
        raise HTTPException(status_code=500, detail=f"Transcription failed: {str(exc)}")

    if settings.HISTORY_ENABLED and save_history and result.text and result.text.strip():
        try:
            store = get_history_store()
            await asyncio.to_thread(
                store.add,
                text=result.text,
                raw_text=result.raw,
                language=language,
                model=model or settings.LOCAL_WHISPER_MODEL,
                backend=result.backend,
                duration_ms=result.duration_ms,
            )
        except Exception as hist_exc:
            logger.warning("Could not persist transcription to history: %s", hist_exc)

    return {
        "text": result.text,
        "raw": result.raw,
        "duration_ms": result.duration_ms,
        "backend": result.backend,
    }
