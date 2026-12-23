"""Read-only cleanup availability; probing never loads a model or submits text."""

from typing import Literal, Optional

from ..config import settings
from .local_llm import _ollama_models, native_base_url, resolve_local_target

CleanupMode = Literal["auto", "off", "rules", "local_llm"]


async def cleanup_status(mode: Optional[CleanupMode] = None) -> dict[str, str]:
    """Label for ``mode``; None describes this engine's own POSTPROCESS_MODE."""
    mode = mode or settings.POSTPROCESS_MODE
    if mode == "off":
        return {"status": "off", "label": "Cleanup off"}
    if mode == "rules":
        return {"status": "ready", "label": "Offline rules"}
    if mode == "auto":
        return {"status": "auto", "label": "Automatic: may use configured cloud provider"}

    target = await resolve_local_target()
    if target is None:
        return {"status": "fallback", "label": "Local cleanup unavailable; using rules"}
    if target.provider == "brainito":
        return {"status": "available", "label": f"Synthetic Brain: {target.model}"}

    # Resolution can select a configured model even if Ollama is stopped. Confirm
    # that the model exists before describing the provider as available.
    installed = await _ollama_models(native_base_url(settings.POSTPROCESS_LLM_URL), "/api/tags", timeout=1.0)
    names = {entry.get("name") or entry.get("model") for entry in installed}
    if target.model not in names and f"{target.model}:latest" not in names:
        return {"status": "fallback", "label": "Ollama/model unavailable; using rules"}
    return {"status": "available", "label": f"Ollama: {target.model}"}
