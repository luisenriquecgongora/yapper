"""The cleanup model list and the active model, both owned by SyntheticBrain.

Yapper keeps no copy of either: it asks the gateway, and a choice made in Yapper is a request to the gateway
to make that model active. Every app that uses the active model therefore sees the same one.
"""

import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Tuple

import httpx

from ..config import settings
from . import local_llm


# Another app that used the model this recently is likely to want it again.
IN_USE_SECONDS = 600


class SharedModelsError(Exception):
    """The gateway could not list or switch models; the message is fit to show to the user."""


@dataclass(frozen=True)
class Recommendation:
    name: str
    size: str
    note: str
    tested: bool = True


# Measured on 2026-12-23 with 18 dictated sentences through Yapper's own prompt and guard, next to
# llama3.2:3b and gemma3:1b: fewest changes of meaning and fastest. Its license is Apache 2.0.
RECOMMENDED = Recommendation(
    name="qwen2.5:1.5b", size="1 GB", note="Best pick: fastest and most accurate in our test. English only.",
)
# The other models of that test, so that a suggestion says what is known instead of "untested".
TEST_NOTES = {
    "llama3.2:3b": "Tested: slower, and changed the meaning more often than the best pick.",
    "gemma3:1b": "Tested: less accurate than the best pick.",
}
UNTESTED_NOTE = "Should run well on this computer, but we have not tested it for cleanup."
MAX_SUGGESTIONS = 5
# Read with nvidia-smi and the size of the llama-server process, at SyntheticBrain's 8,192-token context.
MEASURED_GB = {"qwen2.5:1.5b": 1.4, "llama3.2:3b": 2.6}


@dataclass(frozen=True)
class Download:
    active: bool
    percent: int
    error: str


@dataclass(frozen=True)
class ModelMemory:
    """Memory a model takes while loaded, in GB, as an approximation."""

    ram: float
    vram: float


@dataclass(frozen=True)
class SharedModels:
    active: str
    usable: List[str]
    # Installed, but the license forbids commercial use (see POSTPROCESS_LLM_COMMERCIAL_ONLY).
    blocked: List[str]
    # The recommended model first, then others that should work on this computer.
    suggestions: Tuple[Recommendation, ...] = (RECOMMENDED,)
    # By model name, for installed models and suggestions.
    memory: Dict[str, ModelMemory] = field(default_factory=dict)


def _client() -> httpx.AsyncClient:
    token = local_llm.brainito_token()
    if not token:
        raise SharedModelsError("SyntheticBrain has not been set up on this computer yet.")
    return httpx.AsyncClient(
        base_url=settings.BRAINITO_URL.rstrip("/"), timeout=30.0, headers={"Authorization": f"Bearer {token}"},
    )


async def _allowed(model: str) -> bool:
    base_url = settings.BRAINITO_URL.rstrip("/")
    headers = {"Authorization": f"Bearer {local_llm.brainito_token()}"}
    return await local_llm.model_allowed(f"{base_url}/ollama", model, headers=headers)


def _suggest(data: Dict[str, Any], blocked: List[str]) -> Tuple[Recommendation, ...]:
    """Models from SyntheticBrain's catalog and disk that suit cleanup on this computer.

    Dictation needs a quick, literal rewrite: the model has to fit on the graphics card, answer without
    a thinking phase, and not be a coding model.
    """
    found: Dict[str, float] = {}
    for entry in data.get("catalog", []):
        license_ok = local_llm.license_allows_commercial(str(entry.get("license") or ""))
        if license_ok and entry.get("category") != "code":
            found.update(_fitting(entry, float(entry.get("size_gb") or 0)))
    for entry in data.get("installed", []):
        if local_llm.is_chat_model(entry):
            found.update(_fitting(entry, float(entry.get("size") or 0) / 1e9))
    others = [
        Recommendation(name, f"{size:.1f} GB", TEST_NOTES.get(name, UNTESTED_NOTE), tested=name in TEST_NOTES)
        for name, size in sorted(found.items(), key=lambda item: item[1])
        if name != RECOMMENDED.name and name not in blocked
    ]
    return (RECOMMENDED, *others[: MAX_SUGGESTIONS - 1])


def _model_memory(data: Dict[str, Any]) -> Dict[str, ModelMemory]:
    """What each model takes: measured where we did, read from Ollama when loaded, else SyntheticBrain's estimate.

    A model on the graphics card takes about as much RAM as well: the server process keeps the model file
    mapped. The estimate leaves out SyntheticBrain's headroom, which is kept free and not used by the model.
    """
    memory: Dict[str, ModelMemory] = {}
    for entry in [*data.get("catalog", []), *data.get("installed", [])]:
        parts = entry.get("memory") or {}
        total = float(parts.get("weights_gb") or 0) + float(parts.get("kv_cache_gb") or 0)
        if total:
            on_gpu = entry.get("fit") == "fits_gpu"
            memory[str(entry.get("name"))] = ModelMemory(total, total if on_gpu else 0.0)
    for name, size in MEASURED_GB.items():
        if name not in memory or memory[name].vram:
            memory[name] = ModelMemory(size, size)
    for entry in data.get("loaded", []):
        vram = float(entry.get("vram_bytes") or 0) / 1e9
        total = float(entry.get("size") or 0) / 1e9
        memory[str(entry.get("name"))] = ModelMemory(total, vram)
    return memory


def _fitting(entry: Dict[str, Any], size_gb: float) -> Dict[str, float]:
    name = str(entry.get("name") or "")
    suits = entry.get("fit") == "fits_gpu" and not entry.get("thinking") and "coder" not in name.lower()
    return {name: size_gb} if name and suits else {}


async def list_shared_models() -> SharedModels:
    """Chat models installed in SyntheticBrain, and which one is active."""
    async with _client() as http:
        try:
            response = await http.get("/api/models")
            response.raise_for_status()
            data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise SharedModelsError("SyntheticBrain is not running. Open it to see your models.") from exc
    if not data.get("provider_running", True):
        raise SharedModelsError("SyntheticBrain is open, but its model engine (Ollama) is stopped. Start it there.")
    names = sorted(str(entry["name"]) for entry in data.get("installed", []) if local_llm.is_chat_model(entry))
    usable, blocked = [], []
    for name in names:
        (usable if await _allowed(name) else blocked).append(name)
    return SharedModels(active=str(data.get("active") or ""), usable=usable, blocked=blocked,
                        suggestions=_suggest(data, blocked), memory=_model_memory(data))


def _download(pulls: dict, model: str) -> Download:
    state = pulls.get(model) or {}
    status = str(state.get("status") or "")
    return Download(
        active=status in ("starting", "downloading", "verifying"),
        percent=int(state.get("percent") or 0),
        error=str(state.get("error") or "download failed") if status == "error" else "",
    )


async def download_shared_model(model: str) -> Download:
    """Ask SyntheticBrain to download ``model``; it goes on there even if Yapper is closed."""
    async with _client() as http:
        try:
            response = await http.post("/api/models/pull/start", json={"name": model})
            response.raise_for_status()
            return _download(response.json().get("pulls") or {}, model)
        except (httpx.HTTPError, ValueError) as exc:
            raise SharedModelsError("SyntheticBrain did not start the download. Is it running?") from exc


async def download_progress(model: str) -> Download:
    async with _client() as http:
        try:
            response = await http.get("/api/models/pulls")
            response.raise_for_status()
            return _download(response.json().get("pulls") or {}, model)
        except (httpx.HTTPError, ValueError) as exc:
            raise SharedModelsError("SyntheticBrain stopped answering.") from exc


async def activate_shared_model(model: str) -> str:
    """Make ``model`` the active one in SyntheticBrain, for every app that uses it; returns the active model."""
    if not await _allowed(model):
        raise SharedModelsError(f"{model} may not be used commercially, so Yapper does not use it.")
    async with _client() as http:
        try:
            response = await http.post("/api/models/activate", json={"model": model})
            response.raise_for_status()
            active = str(response.json().get("active") or "")
        except (httpx.HTTPError, ValueError) as exc:
            raise SharedModelsError("SyntheticBrain did not switch the model. Is it running?") from exc
    local_llm.forget_active_model()
    return active


async def release_if_unused() -> str:
    """Free the memory of the cleanup model Yapper used, unless another app uses it; returns its name or "".

    Called when Yapper closes. Any doubt (no record of Yapper using it, another caller, a request in
    progress, a model loaded by hand) leaves it loaded: Ollama then frees it after its own idle time.
    """
    since = time.time() - IN_USE_SECONDS
    async with _client() as http:
        runs = (await http.get("/api/history", params={"page_size": 100})).raise_for_status().json()["items"]
        events = (await http.get("/api/events/recent", params={"limit": 50})).raise_for_status().json()["events"]
        recent = [run for run in runs if run["created_at"] >= since]
        ours = [run for run in recent if run["origin"] == local_llm.CALLER_NAME]
        if not ours:
            return ""
        model = ours[0]["resolved_model"]
        if any(run["resolved_model"] == model and run["origin"] != local_llm.CALLER_NAME for run in recent):
            return ""
        our_requests = {run["request_id"] for run in ours}
        our_requests |= {
            event["data"].get("request_id") for event in events if event["data"].get("origin") == local_llm.CALLER_NAME
        }
        for event in events:
            data = event["data"]
            about_model = model in (data.get("resolved_model"), data.get("model"))
            switched = event["type"] == "model_activated"
            if about_model and event["ts"] >= since and not switched and data.get("request_id") not in our_requests:
                return ""
        loaded = (await http.get("/ollama/api/ps")).raise_for_status().json().get("models", [])
        if model not in [entry.get("name") for entry in loaded]:
            return ""
        (await http.post("/api/models/unload", json={"name": model})).raise_for_status()
    return model
