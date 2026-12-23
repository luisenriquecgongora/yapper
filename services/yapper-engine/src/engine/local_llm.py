"""Choosing the local LLM used for transcript cleanup (``POSTPROCESS_MODE=local_llm``).

SyntheticBrain is the model manager on this machine: when its gateway runs, cleanup goes through it and uses
the model active there, so every app shares one loaded model. Without SyntheticBrain, Yapper talks to Ollama
directly and shares models itself: it asks which models are in memory or downloaded and picks one. Models whose license forbids
commercial use (such as the Qwen Research License of ``qwen2.5-coder:3b``) are skipped unless
``POSTPROCESS_LLM_COMMERCIAL_ONLY`` is off.
"""

import logging
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

from ..config import settings

logger = logging.getLogger(__name__)

# Phrases that mark a license as research-only or non-commercial, matched in lower case.
NONCOMMERCIAL_MARKERS = (
    "research license",
    "non-commercial",
    "noncommercial",
    "non commercial",
    "cc-by-nc",
    "cc by-nc",
)

_license_cache: Dict[str, bool] = {}

# SyntheticBrain's active model, cached so each utterance does not ask SyntheticBrain's slower /api/status.
BRAINITO_STATUS_TTL_SECONDS = 30.0
_brainito_cache: Dict[str, Tuple[float, Optional[str]]] = {}

BRAINITO_APP_ID = "com.plaatoos.brainito"

# How Yapper appears in SyntheticBrain's run history, which labels a caller by its Referer.
CALLER_NAME = "yapper"


@dataclass(frozen=True)
class LocalLLMTarget:
    """Where a cleanup request goes: an OpenAI-compatible URL, its key, and the model name."""

    provider: str  # "brainito" or "ollama"
    base_url: str
    api_key: str
    model: str


def default_brainito_token_file() -> Path:
    """Where the SyntheticBrain desktop app keeps its gateway token (its Tauri app-data folder)."""
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return base / BRAINITO_APP_ID / "api_token"


def brainito_token() -> str:
    """BRAINITO_TOKEN, else the token file the SyntheticBrain app writes; "" when there is none."""
    if settings.BRAINITO_TOKEN:
        return settings.BRAINITO_TOKEN.strip()
    path = Path(settings.BRAINITO_TOKEN_FILE) if settings.BRAINITO_TOKEN_FILE else default_brainito_token_file()
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def license_allows_commercial(license_text: str) -> bool:
    """False when the license text says research-only or non-commercial. Unknown or empty text passes."""
    text = license_text.lower()
    return not any(marker in text for marker in NONCOMMERCIAL_MARKERS)


def native_base_url(openai_base_url: str) -> str:
    """Ollama's native API root from its OpenAI-compatible URL (``.../v1`` -> ``...``)."""
    url = openai_base_url.rstrip("/")
    return url[: -len("/v1")] if url.endswith("/v1") else url


def is_chat_model(entry: Dict[str, Any]) -> bool:
    """True for a model that can chat; embedding models are listed by Ollama too."""
    name = str(entry.get("name") or entry.get("model") or "").lower()
    family = str((entry.get("details") or {}).get("family") or "").lower()
    return bool(name) and "embed" not in name and "bert" not in family


def _model_name(entry: Dict[str, Any]) -> str:
    return str(entry.get("name") or entry.get("model"))


def choose_shared_model(
    configured: str, loaded: List[Dict[str, Any]], installed: List[Dict[str, Any]]
) -> str:
    """Pick the local LLM so that Yapper shares memory with other apps instead of loading a second model.

    Order: the configured model if already in memory; else the smallest model already in memory
    (another app's, e.g. Emiliano's); else the configured model if downloaded; else the smallest
    downloaded model; else the configured name (the request then fails over to the rules).
    """
    for pool in (loaded, installed):
        chat_models = sorted((m for m in pool if is_chat_model(m)), key=lambda m: m.get("size") or 0)
        names = [_model_name(m) for m in chat_models]
        if configured in names:
            return configured
        if chat_models:
            return names[0]
    return configured


async def _ollama_models(native_base_url: str, path: str, timeout: float) -> List[Dict[str, Any]]:
    """List models from Ollama's native API (``/api/ps`` in memory, ``/api/tags`` on disk); [] if unavailable."""
    try:
        async with httpx.AsyncClient(timeout=timeout) as http:
            response = await http.get(f"{native_base_url}{path}")
            response.raise_for_status()
            return list(response.json().get("models") or [])
    except (httpx.HTTPError, ValueError):
        return []


async def _model_license(
    native_url: str, model: str, timeout: float, headers: Optional[Dict[str, str]] = None
) -> str:
    """The license text Ollama stores with ``model`` (``POST /api/show``); "" if unavailable."""
    try:
        async with httpx.AsyncClient(timeout=timeout, headers=headers) as http:
            response = await http.post(f"{native_url}/api/show", json={"model": model})
            response.raise_for_status()
            license_text = response.json().get("license") or ""
    except (httpx.HTTPError, ValueError):
        return ""
    if isinstance(license_text, list):
        license_text = "\n".join(str(part) for part in license_text)
    return str(license_text)


async def model_allowed(native_url: str, model: str, headers: Optional[Dict[str, str]] = None) -> bool:
    """True when ``model`` may be used: its license allows commercial use, or the check is off."""
    if not settings.POSTPROCESS_LLM_COMMERCIAL_ONLY:
        return True
    key = f"{native_url}|{model}"
    if key not in _license_cache:
        license_text = await _model_license(native_url, model, timeout=2.0, headers=headers)
        if not license_text:
            return True  # unknown: do not cache, the server may be down or the model missing
        _license_cache[key] = license_allows_commercial(license_text)
    return _license_cache[key]


async def _allowed_models(native_url: str, entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [entry for entry in entries if await model_allowed(native_url, _model_name(entry))]


async def pick_local_model(configured: str) -> Optional[str]:
    """Model for a cleanup request on the local Ollama server, or None when none may be used.

    With POSTPROCESS_LLM_SHARE_LOADED, a model another app already loaded is preferred (see
    ``choose_shared_model``); models whose license forbids commercial use are never picked.
    """
    native = native_base_url(settings.POSTPROCESS_LLM_URL)
    chosen = configured
    if settings.POSTPROCESS_LLM_SHARE_LOADED:
        loaded = await _allowed_models(native, await _ollama_models(native, "/api/ps", timeout=1.0))
        installed: List[Dict[str, Any]] = []
        if not loaded:
            installed = await _allowed_models(native, await _ollama_models(native, "/api/tags", timeout=1.0))
        chosen = choose_shared_model(configured, loaded, installed)
    if not await model_allowed(native, chosen):
        logger.warning(
            "Not using %s for cleanup: its license forbids commercial use (POSTPROCESS_LLM_COMMERCIAL_ONLY)",
            chosen,
        )
        return None
    if chosen != configured:
        logger.info("Post-processing with %s, which is already available, instead of %s", chosen, configured)
    return chosen


def forget_active_model() -> None:
    """Ask the gateway again on the next cleanup, after the active model was changed."""
    _brainito_cache.clear()


async def _brainito_running(base_url: str) -> bool:
    """True when SyntheticBrain's gateway answers ``GET /health`` (no token needed)."""
    try:
        async with httpx.AsyncClient(timeout=1.0) as http:
            response = await http.get(f"{base_url}/health")
            return response.status_code == 200 and response.json().get("service") in ("brainito", "syntheticbrain")
    except (httpx.HTTPError, ValueError):
        return False


async def _brainito_active_model(base_url: str, token: str) -> Optional[str]:
    """The model active in SyntheticBrain (``GET /api/status``), cached briefly; None if it cannot say.

    /api/status also scans the hardware, which takes a few seconds, hence the cache.
    """
    cached = _brainito_cache.get(base_url)
    if cached and time.monotonic() - cached[0] < BRAINITO_STATUS_TTL_SECONDS:
        return cached[1]
    model: Optional[str] = None
    try:
        async with httpx.AsyncClient(timeout=6.0, headers={"Authorization": f"Bearer {token}"}) as http:
            response = await http.get(f"{base_url}/api/status")
            response.raise_for_status()
            model = str(response.json().get("model") or "") or None
    except (httpx.HTTPError, ValueError):
        model = None
    if model:
        _brainito_cache[base_url] = (time.monotonic(), model)
    return model


async def resolve_local_target() -> Optional[LocalLLMTarget]:
    """Where to send a local cleanup request, or None to use the rule cleanup.

    POSTPROCESS_LLM_PROVIDER: 'syntheticbrain' (or 'brainito') uses only SyntheticBrain, 'ollama' only Ollama directly, and 'auto'
    uses SyntheticBrain when it is running and Ollama otherwise. SyntheticBrain decides the model; Yapper only
    refuses it when its license forbids commercial use, and then falls back to the rules rather than
    loading a different model behind SyntheticBrain's back. While SyntheticBrain runs, Ollama is never called
    directly, even when SyntheticBrain cannot answer: a direct call with other settings would load a second
    copy of the model.
    """
    provider = settings.POSTPROCESS_LLM_PROVIDER
    if provider in ("auto", "brainito", "syntheticbrain"):
        base_url = settings.BRAINITO_URL.rstrip("/")
        token = brainito_token()
        running = await _brainito_running(base_url)
        model = await _brainito_active_model(base_url, token) if running and token else None
        if running and not model:
            logger.warning(
                "SyntheticBrain is running but did not name its active model%s; using the rule cleanup.",
                "" if token else " (no token: set SYNTHETICBRAIN_TOKEN or SYNTHETICBRAIN_TOKEN_FILE)",
            )
            return None
        if model:
            headers = {"Authorization": f"Bearer {token}"}
            if not await model_allowed(f"{base_url}/ollama", model, headers=headers):
                logger.warning(
                    "SyntheticBrain's active model %s has a non-commercial license; activate another model in "
                    "SyntheticBrain or set POSTPROCESS_LLM_COMMERCIAL_ONLY=false. Using the rule cleanup.",
                    model,
                )
                return None
            return LocalLLMTarget("brainito", f"{base_url}/v1", token, model)
        if provider in ("brainito", "syntheticbrain"):
            return None
    model = await pick_local_model(settings.POSTPROCESS_LLM_MODEL)
    if model is None:
        return None
    return LocalLLMTarget("ollama", settings.POSTPROCESS_LLM_URL, "local", model)
