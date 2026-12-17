"""Choosing the local LLM used for transcript cleanup (``POSTPROCESS_MODE=local_llm``).

Yapper shares models with other local apps instead of loading its own copy, so this module asks the
model server which models are in memory or downloaded and picks one. Models whose license forbids
commercial use (such as the Qwen Research License of ``qwen2.5-coder:3b``) are skipped unless
``POSTPROCESS_LLM_COMMERCIAL_ONLY`` is off.
"""

import logging
from typing import Any, Dict, List, Optional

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


def license_allows_commercial(license_text: str) -> bool:
    """False when the license text says research-only or non-commercial. Unknown or empty text passes."""
    text = license_text.lower()
    return not any(marker in text for marker in NONCOMMERCIAL_MARKERS)


def native_base_url(openai_base_url: str) -> str:
    """Ollama's native API root from its OpenAI-compatible URL (``.../v1`` -> ``...``)."""
    url = openai_base_url.rstrip("/")
    return url[: -len("/v1")] if url.endswith("/v1") else url


def _is_chat_model(entry: Dict[str, Any]) -> bool:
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
        chat_models = sorted((m for m in pool if _is_chat_model(m)), key=lambda m: m.get("size") or 0)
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


async def _model_license(native_url: str, model: str, timeout: float) -> str:
    """The license text Ollama stores with ``model`` (``POST /api/show``); "" if unavailable."""
    try:
        async with httpx.AsyncClient(timeout=timeout) as http:
            response = await http.post(f"{native_url}/api/show", json={"model": model})
            response.raise_for_status()
            license_text = response.json().get("license") or ""
    except (httpx.HTTPError, ValueError):
        return ""
    if isinstance(license_text, list):
        license_text = "\n".join(str(part) for part in license_text)
    return str(license_text)


async def model_allowed(native_url: str, model: str) -> bool:
    """True when ``model`` may be used: its license allows commercial use, or the check is off."""
    if not settings.POSTPROCESS_LLM_COMMERCIAL_ONLY:
        return True
    key = f"{native_url}|{model}"
    if key not in _license_cache:
        license_text = await _model_license(native_url, model, timeout=2.0)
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
