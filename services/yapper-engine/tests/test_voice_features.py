"""Local models and audio are mocked; test session boundaries and feature behavior."""

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.config import settings  # noqa: E402
from src.engine.context import TranscriptContext, build_prompt  # noqa: E402
from src.engine.diarization import OnlineDiarizer  # noqa: E402
from src.engine.wakeword import WakeUtterance, WakeWordGate  # noqa: E402
from clients.hud.handsfree import HandsFreeListener, UtteranceCollector, wav_from_pcm  # noqa: E402
from clients.hud.transcriber import TranscriptionClient  # noqa: E402


class Detector:
    def __init__(self):
        self.calls = 0

    def predict(self, samples):
        self.calls += 1
        return {"wake": 0.9 if np.max(samples) > 0 else 0.0}

    def reset(self):
        pass


class VAD:
    def __init__(self, **kwargs):
        pass

    def is_speech(self, pcm):
        return any(pcm)

    def reset_state(self):
        pass


def test_context_is_bounded_and_resettable():
    context = TranscriptContext()
    context.commit(" ".join(str(i) for i in range(500)))
    assert context.text.split() == [str(i) for i in range(372, 500)]
    prompt = build_prompt("term " * 1000, context.text)
    assert len(prompt) <= 1024
    assert prompt.startswith("Vocabulary: term")
    context.reset()
    assert context.text == ""
    assert build_prompt() == ""


@pytest.mark.asyncio
async def test_backends_receive_prompt_without_global_mutation():
    from src.engine.transcription import LocalFasterWhisperTranscriber, OpenAICompatibleTranscriber

    pcm = b"\x01\x00" * 3200
    cloud = OpenAICompatibleTranscriber(api_key="test")
    create = AsyncMock(return_value=SimpleNamespace(text="Yapper"))
    cloud._client = SimpleNamespace(audio=SimpleNamespace(transcriptions=SimpleNamespace(create=create)))
    assert await cloud.transcribe(pcm, prompt="Yapper, Synthetic Brain") == "Yapper"
    assert create.call_args.kwargs["prompt"] == "Yapper, Synthetic Brain"

    local = LocalFasterWhisperTranscriber()
    model = MagicMock()
    model.transcribe.return_value = ([SimpleNamespace(text="Yapper")], None)
    local._model = model
    assert await local.transcribe(pcm, prompt="Yapper") == "Yapper"
    assert model.transcribe.call_args.kwargs["initial_prompt"] == "Yapper"
    await local.transcribe(pcm)
    assert "initial_prompt" not in model.transcribe.call_args.kwargs


def test_http_hints_are_validated_and_forwarded_from_body(client, monkeypatch):
    from src.api import transcribe

    process = AsyncMock(return_value=SimpleNamespace(text="Yapper", raw="Yapper", duration_ms=1, backend="local"))
    monkeypatch.setattr(transcribe._pipeline, "process", process)
    response = client.post("/api/transcribe?save_history=false", files={"file": ("speech.wav", b"x" * 128)},
                           data={"vocabulary": "Yapper", "context": "Earlier words"})
    assert response.status_code == 200
    assert process.call_args.kwargs["vocabulary"] == "Yapper"
    assert process.call_args.kwargs["context"] == "Earlier words"
    response = client.post("/api/transcribe", files={"file": ("speech.wav", b"x" * 128)},
                           data={"vocabulary": "x" * 513})
    assert response.status_code == 422
    assert process.await_count == 1


def test_hud_context_is_opt_in_and_clears_on_language_change(monkeypatch):
    hud_client = TranscriptionClient()
    http = MagicMock(return_value="First sentence")
    monkeypatch.setattr(hud_client, "_transcribe_via_http", http)
    hud_client.transcribe(b"wav", b"pcm", vocabulary="Yapper", use_context=True)
    hud_client.transcribe(b"wav", b"pcm", vocabulary="Yapper", use_context=True)
    assert http.call_args.args[-1] == "First sentence"
    hud_client.transcribe(b"wav", b"pcm", language="es", vocabulary="Yapper", use_context=True)
    assert http.call_args.args[-1] == ""
    hud_client.transcribe(b"wav", b"pcm", use_context=False)
    assert hud_client._context_text == ""


def test_wake_gate_drops_ambient_audio_and_handles_split_frames():
    detector = Detector()
    gate = WakeWordGate(detector=detector)
    assert gate.feed(b"\x00" * 2560) == b""
    assert gate.feed(b"\x01\x00" * 100) == b""
    tail = b"\x01\x00" * 1300
    accepted = gate.feed(tail)
    assert len(accepted) == 2800
    assert gate.active
    assert gate.feed(b"speech") == b"speech"
    gate.reset()
    assert not gate.active
    assert gate.feed(b"\x00" * 2560) == b""


def test_missing_models_fail_before_any_download(monkeypatch):
    monkeypatch.setattr(settings, "WAKEWORD_MODEL_PATH", "")
    monkeypatch.setattr(settings, "DIARIZATION_MODEL_PATH", "")
    with pytest.raises(ValueError, match="local WAKEWORD"):
        WakeWordGate()
    with pytest.raises(ValueError, match="local DIARIZATION"):
        OnlineDiarizer()


def test_speaker_clusters_are_bounded_anonymous_and_session_local():
    diarizer = OnlineDiarizer(extractor=object(), max_speakers=2)
    assert diarizer.assign(np.array([1.0, 0])) == "SPEAKER_01"
    assert diarizer.assign(np.array([0.98, 0.02])) == "SPEAKER_01"
    assert diarizer.assign(np.array([0, 1.0])) == "SPEAKER_02"
    assert diarizer.assign(np.array([-1.0, 0])) is None
    assert diarizer.assign(np.array([np.nan, 0])) is None
    assert diarizer.assign(np.zeros(2)) is None
    assert diarizer.identify(b"\x00" * 100) is None
    other = OnlineDiarizer(extractor=object())
    assert other.assign(np.array([0, 1.0])) == "SPEAKER_01"
    diarizer.reset()
    assert diarizer.assign(np.array([0, 1.0])) == "SPEAKER_01"


def test_collector_requires_wake_and_stops_after_silence():
    gate = WakeWordGate(detector=Detector())
    collector = UtteranceCollector(gate, VAD(), WakeUtterance(), silence_ms=80)
    assert collector.feed(b"\x00" * 2560) is None
    assert collector.buffer == b""
    speech = b"\x01\x00" * 1280
    for _ in range(4):
        assert collector.feed(speech) is None
    result = collector.feed(b"\x00" * 2560)
    assert result == speech * 4 + b"\x00" * 2560
    assert not gate.active
    assert collector.buffer == b""
    assert wav_from_pcm(result).startswith(b"RIFF")


def test_pause_after_wake_word_does_not_end_the_utterance():
    collector = UtteranceCollector(WakeWordGate(detector=Detector()), VAD(), WakeUtterance(), silence_ms=80)
    speech, silence = b"\x01\x00" * 1280, b"\x00" * 2560
    assert collector.feed(speech) is None  # the end of the wake phrase
    for _ in range(12):  # about one second of thinking
        assert collector.feed(silence) is None
    for _ in range(4):
        assert collector.feed(speech) is None
    assert collector.feed(silence).count(speech) == 5


def test_wake_word_without_a_command_goes_back_to_sleep():
    gate = WakeWordGate(detector=Detector())
    collector = UtteranceCollector(gate, VAD(), WakeUtterance(), silence_ms=80)
    collector.feed(b"\x01\x00" * 1280)
    assert gate.active
    for _ in range(63):
        assert collector.feed(b"\x00" * 2560) is None
    assert not gate.active
    assert collector.buffer == b""


def test_streaming_wake_word_without_a_command_goes_back_to_sleep(client, streaming, monkeypatch):
    websocket, captured = streaming
    monkeypatch.setattr(websocket, "WakeWordGate", lambda: WakeWordGate(detector=Detector()))
    with client.websocket_connect("/ws/audio?wake_word=true") as ws:
        ws.send_bytes(b"\x01\x00" * 1280)
        assert ws.receive_json()["type"] == "WAKE"
        ws.send_bytes(b"\x00" * 160000)
        assert ws.receive_json()["type"] == "SLEEP"
    assert captured == []


def test_listener_stops_accepting_audio_when_paused_or_stopped():
    listener = HandsFreeListener(MagicMock(), MagicMock())
    audio = np.zeros((1280, 1), dtype=np.int16)
    listener._paused.set()
    listener._callback(audio, 1280, {}, None)
    assert listener._queue.empty()
    listener.resume()
    listener._callback(audio, 1280, {}, None)
    assert listener._queue.qsize() == 1
    listener.stop()
    listener._callback(audio, 1280, {}, None)
    assert listener._queue.empty()


@pytest.fixture
def streaming(monkeypatch):
    from src.api import websocket

    captured = []

    class Pipeline:
        def __init__(self, **kwargs):
            pass

        async def process(self, **kwargs):
            captured.append(kwargs)
            return SimpleNamespace(raw="hello", text="Hello world.", action=None, duration_ms=1)

    monkeypatch.setattr(websocket, "SileroVAD", VAD)
    monkeypatch.setattr(websocket, "TranscriptionPipeline", Pipeline)
    monkeypatch.setattr(websocket, "get_transcriber", lambda: None)
    return websocket, captured


def test_streaming_context_is_reset_and_never_crosses_connections(client, streaming):
    _, captured = streaming
    with client.websocket_connect("/ws/audio?context_enabled=true") as ws:
        ws.send_json({"type": "CONFIG", "vocabulary": "Yapper"})
        assert ws.receive_json()["type"] == "CONFIG_ACK"
        for _ in range(2):
            ws.send_bytes(b"\x01\x00" * 2000)
            ws.send_json({"type": "FLUSH"})
            assert ws.receive_json()["type"] == "RESULT"
        assert captured[0]["context"] == ""
        assert captured[1]["context"] == "Hello world."
        assert captured[1]["vocabulary"] == "Yapper"
        ws.send_json({"type": "RESET"})
        assert ws.receive_json()["type"] == "RESET_ACK"
        ws.send_bytes(b"\x01\x00" * 2000)
        ws.send_json({"type": "FLUSH"})
        ws.receive_json()
        assert captured[-1]["context"] == ""
    with client.websocket_connect("/ws/audio?context_enabled=true") as ws:
        ws.send_bytes(b"\x01\x00" * 2000)
        ws.send_json({"type": "FLUSH"})
        ws.receive_json()
        assert captured[-1]["context"] == ""
        assert captured[-1]["vocabulary"] == ""


def test_streaming_dormant_audio_never_transcribes_and_labels_are_optional(client, streaming, monkeypatch):
    websocket, captured = streaming
    monkeypatch.setattr(websocket, "WakeWordGate", lambda: WakeWordGate(detector=Detector()))
    diarizer = MagicMock()
    diarizer.identify.return_value = "SPEAKER_01"
    monkeypatch.setattr(websocket, "OnlineDiarizer", lambda: diarizer)
    with client.websocket_connect("/ws/audio?wake_word=true&diarize=true") as ws:
        ws.send_bytes(b"\x00" * 5120)
        ws.send_json({"type": "CONFIG"})
        assert ws.receive_json()["type"] == "CONFIG_ACK"
        assert captured == []
        ws.send_bytes(b"\x01\x00" * 2000)
        assert ws.receive_json()["type"] == "WAKE"
        ws.send_json({"type": "FLUSH"})
        result = ws.receive_json()
        assert result["speaker"] == "SPEAKER_01"
        ws.send_bytes(b"\x00" * 5120)
        ws.send_json({"type": "CONFIG"})
        assert ws.receive_json()["type"] == "CONFIG_ACK"
        assert len(captured) == 1
    diarizer.reset.assert_called()


def test_unavailable_wake_feature_returns_error_instead_of_listening(client, streaming, monkeypatch):
    websocket, captured = streaming
    monkeypatch.setattr(websocket, "WakeWordGate", MagicMock(side_effect=ValueError("missing")))
    with client.websocket_connect("/ws/audio?wake_word=true") as ws:
        assert ws.receive_json()["type"] == "ERROR"
    assert captured == []
