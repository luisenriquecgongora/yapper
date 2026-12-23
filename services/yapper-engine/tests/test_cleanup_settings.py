"""Cleanup choices are isolated per request, persisted, and safe with old engines."""

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from clients.hud.transcriber import TranscriptionClient  # noqa: E402
from src.config import settings  # noqa: E402
from src.engine import cleanup, local_llm  # noqa: E402
from src.engine.pipeline import TranscriptionPipeline  # noqa: E402


@pytest.mark.asyncio
async def test_pipeline_modes_are_isolated_and_default_is_preserved(monkeypatch):
    monkeypatch.setattr(settings, "POSTPROCESS_MODE", "rules")
    pipeline = TranscriptionPipeline()
    transcriber = SimpleNamespace(transcribe=AsyncMock(return_value="um hello world"))

    async def run(mode):
        return await pipeline.process(b"pcm", denoise=False, transcriber=transcriber, postprocess=mode)

    off, rules, default = await asyncio.gather(run("off"), run("rules"), run(None))
    assert off.text == "um hello world"
    assert rules.text == default.text == "Hello world."
    assert settings.POSTPROCESS_MODE == "rules"
    formatter = pipeline._cleanup_formatters["rules"]
    await run("rules")
    assert pipeline._cleanup_formatters["rules"] is formatter


def test_http_accepts_cleanup_mode_and_rejects_invalid_mode(client, monkeypatch):
    from src.api import transcribe

    process = AsyncMock(return_value=SimpleNamespace(text="hello", raw="hello", duration_ms=1, backend="local"))
    monkeypatch.setattr(transcribe._pipeline, "process", process)
    response = client.post("/api/transcribe?postprocess=off&save_history=false", content=b"x" * 128)
    assert response.status_code == 200
    assert process.call_args.kwargs["postprocess"] == "off"
    assert client.post("/api/transcribe?postprocess=invalid", content=b"x" * 128).status_code == 422
    assert process.await_count == 1
    assert "off" in client.get("/health").json()["cleanup_modes"]


def test_hud_skips_old_engine_and_sends_mode_to_supported_fallback(monkeypatch):
    import requests

    posts = []

    def get(url, **kwargs):
        modes = [] if ":8000" in url else ["off"]
        return SimpleNamespace(status_code=200, json=lambda: {"cleanup_modes": modes})

    def post(url, **kwargs):
        posts.append((url, kwargs))
        return SimpleNamespace(status_code=200, json=lambda: {"text": ""})

    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(requests, "post", post)
    hud_client = TranscriptionClient(engine_url="http://localhost:8000")
    assert hud_client._transcribe_via_http(b"wav", "en", "tiny.en", "off") == ""
    assert len(posts) == 1
    assert ":8089" in posts[0][0]
    assert posts[0][1]["params"]["postprocess"] == "off"


def test_automatic_keeps_the_gateway_fallback_and_the_engines_own_mode(monkeypatch):
    """The 8089 gateway has no cleanup modes; the default choice must still reach it."""
    import requests

    posts = []

    def post(url, **kwargs):
        if ":8000" in url:
            raise requests.ConnectionError("engine down")
        posts.append(kwargs)
        return SimpleNamespace(status_code=200, json=lambda: {"text": "From the gateway."})

    monkeypatch.setattr(requests, "get", MagicMock(return_value=SimpleNamespace(status_code=404)))
    monkeypatch.setattr(requests, "post", post)
    hud_client = TranscriptionClient(engine_url="http://localhost:8000")
    assert hud_client.transcribe(b"wav", b"pcm", postprocess="auto") == "From the gateway."
    assert "postprocess" not in posts[0]["params"]
    assert hud_client.cleanup_status("auto") == "Automatic: decided by the connected server"


@pytest.mark.asyncio
async def test_status_without_a_mode_describes_the_engines_setting(monkeypatch):
    monkeypatch.setattr(settings, "POSTPROCESS_MODE", "rules")
    assert (await cleanup.cleanup_status())["label"] == "Offline rules"


def test_hud_local_fallback_honors_and_reuses_cleanup_modes(monkeypatch):
    from src.engine import transcription

    monkeypatch.setattr(transcription, "get_transcriber", lambda **kwargs: SimpleNamespace(
        transcribe=AsyncMock(return_value="um hello world"),
    ))
    hud_client = TranscriptionClient()
    try:
        assert hud_client._transcribe_via_local_engine(b"pcm", "en", "tiny.en", "off") == "um hello world"
        assert hud_client._transcribe_via_local_engine(b"pcm", "en", "tiny.en", "rules") == "Hello world."
        formatter = hud_client._cleanup_formatters["rules"]
        hud_client._transcribe_via_local_engine(b"pcm", "en", "tiny.en", "rules")
        assert hud_client._cleanup_formatters["rules"] is formatter
    finally:
        hud_client.close()


def test_status_skips_legacy_engine_and_reports_supported_fallback(monkeypatch):
    import requests

    def get(url, **kwargs):
        if ":8000" in url:
            return SimpleNamespace(status_code=404)
        return SimpleNamespace(status_code=200, json=lambda: {"label": "SyntheticBrain: test-model"})

    monkeypatch.setattr(requests, "get", get)
    hud_client = TranscriptionClient(engine_url="http://localhost:8000")
    assert hud_client.cleanup_status("local_llm") == "SyntheticBrain: test-model"


def test_status_uses_local_probe_when_http_engines_are_unavailable(monkeypatch):
    import requests

    monkeypatch.setattr(requests, "get", MagicMock(side_effect=requests.ConnectionError()))
    probe = AsyncMock(return_value={"status": "ready", "label": "Offline rules"})
    monkeypatch.setattr(cleanup, "cleanup_status", probe)
    hud_client = TranscriptionClient()
    try:
        assert hud_client.cleanup_status("rules") == "Offline rules"
        probe.assert_awaited_once_with("rules")
    finally:
        hud_client.close()


def test_hud_cleanup_selection_persists_with_other_preferences(monkeypatch, tmp_path):
    from clients.hud import ui

    monkeypatch.setattr(ui, "SETTINGS_DIR", tmp_path)
    monkeypatch.setattr(ui, "SETTINGS_FILE", tmp_path / "settings.json")
    hud = object.__new__(ui.YapperDesktopHUD)
    hud.current_model = "tiny.en"
    hud.current_language = "es"
    hud.current_vocabulary = "SyntheticBrain"
    hud.use_context = False
    hud.save_recordings = False
    hud.models_folder = ""
    hud.brainito_app = ""
    hud.cleanup_hint_label = MagicMock()
    hud._sync_memory = MagicMock()
    hud._prepare_ai = MagicMock()
    hud._show_idle_title = MagicMock()
    hud._refresh_cleanup_status = MagicMock()
    hud._on_cleanup_changed("Local (SyntheticBrain / Ollama)")
    saved = json.loads((tmp_path / "settings.json").read_text())
    assert saved == {"model": "tiny.en", "language": "es", "cleanup": "local_llm",
                     "vocabulary": "SyntheticBrain", "use_context": False, "save_recordings": False,
                     "models_dir": "", "brainito_app": ""}
    assert hud._load_settings() == saved
    hud._refresh_cleanup_status.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["brainito", "syntheticbrain"])
async def test_provider_alias_preserves_gateway_routing(monkeypatch, provider):
    monkeypatch.setattr(settings, "POSTPROCESS_LLM_PROVIDER", provider)
    monkeypatch.setattr(local_llm, "brainito_token", lambda: "test-token")
    monkeypatch.setattr(local_llm, "_brainito_running", AsyncMock(return_value=True))
    monkeypatch.setattr(local_llm, "_brainito_active_model", AsyncMock(return_value="test-model"))
    monkeypatch.setattr(local_llm, "model_allowed", AsyncMock(return_value=True))
    direct = AsyncMock(side_effect=AssertionError("Must not bypass shared gateway"))
    monkeypatch.setattr(local_llm, "pick_local_model", direct)
    target = await local_llm.resolve_local_target()
    assert target.provider == "brainito"
    assert target.model == "test-model"
    direct.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["brainito", "syntheticbrain"])
async def test_explicit_gateway_alias_never_bypasses_unavailable_gateway(monkeypatch, provider):
    monkeypatch.setattr(settings, "POSTPROCESS_LLM_PROVIDER", provider)
    monkeypatch.setattr(local_llm, "brainito_token", lambda: "")
    monkeypatch.setattr(local_llm, "_brainito_running", AsyncMock(return_value=False))
    direct = AsyncMock(side_effect=AssertionError("Must not bypass explicit gateway choice"))
    monkeypatch.setattr(local_llm, "pick_local_model", direct)
    assert await local_llm.resolve_local_target() is None
    direct.assert_not_awaited()


@pytest.mark.asyncio
async def test_status_uses_current_name_without_exposing_credentials(monkeypatch):
    monkeypatch.setattr(cleanup, "resolve_local_target", AsyncMock(return_value=local_llm.LocalLLMTarget(
        "brainito", "http://localhost/v1", "private-test-value", "test-model",
    )))
    result = await cleanup.cleanup_status("local_llm")
    assert result == {"status": "available", "label": "SyntheticBrain: test-model"}
    assert "private-test-value" not in json.dumps(result)


@pytest.mark.asyncio
async def test_status_does_not_claim_missing_ollama_is_available(monkeypatch):
    monkeypatch.setattr(cleanup, "resolve_local_target", AsyncMock(return_value=local_llm.LocalLLMTarget(
        "ollama", "http://localhost/v1", "local", "missing-model",
    )))
    monkeypatch.setattr(cleanup, "_ollama_models", AsyncMock(return_value=[]))
    assert (await cleanup.cleanup_status("local_llm"))["status"] == "fallback"


def test_cleanup_status_endpoint_validates_mode(client, monkeypatch):
    from src.api import health

    probe = AsyncMock(return_value={"status": "ready", "label": "Offline rules"})
    monkeypatch.setattr(health, "cleanup_status", probe)
    assert client.get("/api/cleanup-status?mode=rules").json()["label"] == "Offline rules"
    assert client.get("/api/cleanup-status?mode=invalid").status_code == 422
    probe.assert_awaited_once_with("rules")


def test_settings_accept_the_new_and_the_old_names(monkeypatch):
    from src.config import Settings

    monkeypatch.setenv("BRAINITO_URL", "http://old:1")
    assert Settings(_env_file=None).BRAINITO_URL == "http://old:1"
    monkeypatch.setenv("SYNTHETICBRAIN_URL", "http://new:1")
    assert Settings(_env_file=None).BRAINITO_URL == "http://new:1"
