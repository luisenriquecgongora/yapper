"""Choosing the local LLM used for transcript cleanup (``POSTPROCESS_MODE=local_llm``).

Yapper shares models with other local apps instead of loading its own copy, so this module asks the
model server which models are in memory or downloaded and picks one.
"""

from typing import Any, Dict, List

import httpx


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
