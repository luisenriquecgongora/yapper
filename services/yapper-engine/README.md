# ⚡ Yapper Engine (`services/yapper-engine`)

> **Production-grade, async Python 3.12 / FastAPI streaming speech-to-text service with Silero VAD gating, universal provider support (Local, OpenAI, Groq, vLLM), and conversational speech post-processing.**

[![Python 3.12](https://img.shields.io/badge/Python-3.12-blue.svg)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.111%2B-teal.svg)](https://fastapi.tiangolo.com)
[![Docker Ready](https://img.shields.io/badge/Docker-Multi--stage-2496ED.svg)](Dockerfile)
[![Idle Memory](https://img.shields.io/badge/Memory-%3C80MB_Idle-emerald.svg)](#-memory--resource-footprint)
[![Multi-Provider](https://img.shields.io/badge/Providers-Local_|_OpenAI_|_Groq_|_vLLM-purple.svg)](#-pluggable-transcription-providers)

---

## 🚀 Overview

`yapper-engine` is the high-throughput backend service for the Yapper speech-to-text ecosystem. It ingests 16kHz 16-bit mono PCM audio over duplex WebSockets, applies low-latency Silero Voice Activity Detection (VAD) gating, and executes transcription with conversational speech cleanup.

### Key Capabilities
- **Universal Provider Architecture**:
  - **100% Free Local (CTranslate2)**: Faster-Whisper `tiny.en` / `base` running entirely on your machine. **No API keys, no internet connection required.**
  - **OpenAI**: Cloud `whisper-1` + `gpt-4o-mini`.
  - **Groq**: Sub-150ms LPU-accelerated `whisper-large-v3` + `llama-3.1-8b-instant`.
  - **Self-Hosted / Third-Party**: Any OpenAI-compatible endpoint (Together AI, Fireworks AI, LocalAI, vLLM, Ollama).
- **Duplex WebSocket Ingestion (`/ws/audio`)**: Low-overhead binary streaming with zero disk I/O.
- **Neural Spectral Denoising (DSP)**: Real-time STFT 512-sample Hann-windowed spectral subtraction with SNR estimation (`src/engine/dsp.py`).
- **Low-Footprint Silero VAD**: Evaluates 32ms audio windows via ONNX Runtime (<1.8MB model) with adaptive fallback.
- **Autoregressive Hallucination Guard**: Shannon entropy $H(X)$ & Kolmogorov $zlib$ compressibility checks to halt decoder loops (`src/engine/hallucination.py`).
- **Conversational Text Post-Processor**: Strips filler words (`um`, `uh`, `you know`), heals conversational self-corrections (`table four, actually table five` $\to$ `Table five.`), and enforces punctuation via LLM or deterministic regex.
- **Structured Action Extraction**: Converts spoken thoughts into deterministic JSON schemas.

---

## 🏗️ Architecture & Component Interconnections

The following diagram illustrates the internal audio and tensor pipeline within `yapper-engine`, and how external clients interface with it:

```mermaid
flowchart TD
    subgraph Clients["Connected Client Applications"]
        Desktop["Desktop Voice HUD\n(Python / Tkinter GUI)"]
        WebPWA["Web Client & Showcase\n(yapper.plaatoos.com)"]
        ReactApp["Custom Frontend App\n(@yapper/react & @yapper/core)"]
        ThirdParty["Third-Party WebSockets / cURL"]
    end

    subgraph Network["Ingestion & Network Layer"]
        FastAPI["FastAPI ASGI Server (:8000)"]
        WS["Duplex WebSocket Endpoint\n(/ws/audio?language=en&mode=flow)"]
        REST["REST API Endpoint\n(/v1/audio/transcriptions)"]
        Health["Health Check & Telemetry\n(/health)"]

        FastAPI --> WS
        FastAPI --> REST
        FastAPI --> Health
    end

    subgraph AudioPipeline["Audio Pre-Processing & Safety Gate"]
        Buffer["Transient RAM PCM Ring Buffer\n(16kHz 16-bit Mono Float32)"]
        DSP["Spectral Denoiser\n(STFT Hann 512-window subtraction)"]
        SileroVAD["Silero VAD v5 ONNX\n(32ms neural speech filter)"]
        Gate{"Voice Activity?"}

        WS --> Buffer
        REST --> Buffer
        Buffer --> DSP
        DSP --> SileroVAD
        SileroVAD --> Gate
        Gate -->|Silence / Noise| Drop["Halt Compute / Drop Chunk"]
        Gate -->|Speech Detected| ActiveFrames["Accumulate Active Speech Window"]
    end

    subgraph ASRProviders["Pluggable Transcription Providers"]
        ActiveFrames --> Router{"INFERENCE_BACKEND"}
        LocalFW["Local faster-whisper\n(CTranslate2 int8/fp16)"]
        Groq["Groq Cloud LPU\n(whisper-large-v3 <150ms)"]
        OpenAI["OpenAI API\n(whisper-1 Cloud)"]
        Custom["Self-Hosted / OpenAI-Compatible\n(vLLM, Ollama, Together AI)"]

        Router -->|"local"| LocalFW
        Router -->|"groq"| Groq
        Router -->|"openai"| OpenAI
        Router -->|"custom"| Custom
    end

    subgraph PostProcessing["Conversational Text Cleaner & Normalization"]
        RawText["Raw Acoustic Transcript"]
        LocalFW --> RawText
        Groq --> RawText
        OpenAI --> RawText
        Custom --> RawText

        EntropyCheck["Hallucination Blocker\n(Shannon entropy & zlib ratio)"]
        TextFormatter["Conversational Text Cleaner\n(Filler words, casing, punctuation)"]

        RawText --> EntropyCheck
        EntropyCheck --> TextFormatter
    end

    TextFormatter -->|JSON interim/final streaming packets| WS
    TextFormatter -->|JSON transcription response| REST

    Clients <== "Duplex WebSocket / 16kHz PCM Stream" ==> WS
    Clients --> "HTTP POST Multipart Audio" --> REST
```

### How the Streaming Microservice Works
1. **Network Ingestion**: Audio enters via duplex WebSocket (`/ws/audio`) as raw 16 kHz 16-bit PCM binary chunks, bypassing disk writes entirely.
2. **Audio Conditioning & VAD**: The `DSP` stage applies real-time STFT spectral subtraction, while `Silero VAD ONNX` gates compute. When silence is detected, audio is dropped immediately to prevent GPU looping.
3. **Multi-Backend Inference**: The request is routed to your configured backend (`local` faster-whisper on GPU/CPU, `groq` LPU, `openai`, or self-hosted `vLLM`/`ollama`).
4. **Conversational Speech Post-Processing (Unified Pipeline)**: The raw text runs through `TranscriptionPipeline` (`src/engine/pipeline.py`), which consolidates DSP denoising, ASR decoding, Shannon entropy hallucination checking, and `FlowFormatter` filler stripping into a single DRY pipeline shared by both WebSocket and HTTP REST endpoints.

---

## 🛠️ Quickstart

### Option A: Docker Container (Recommended)

Build the multi-stage image once:
```bash
cd services/yapper-engine
docker build -t yapper-engine .
```

Choose your preferred provider mode:

#### 1. Free Local Mode (Zero Cloud, No Keys Needed)
```bash
docker run -d \
  --name yapper-engine \
  -p 8000:8000 \
  -e INFERENCE_BACKEND="local" \
  --memory=512m \
  yapper-engine
```

#### 2. OpenAI Mode
```bash
docker run -d \
  --name yapper-engine \
  -p 8000:8000 \
  -e INFERENCE_BACKEND="openai" \
  -e OPENAI_API_KEY="sk-..." \
  --memory=512m \
  yapper-engine
```

#### 3. Groq Mode (Sub-150ms Free Tier)
```bash
docker run -d \
  --name yapper-engine \
  -p 8000:8000 \
  -e INFERENCE_BACKEND="groq" \
  -e GROQ_API_KEY="gsk_..." \
  --memory=512m \
  yapper-engine
```

#### 4. Custom / Self-Hosted Endpoint (vLLM, LocalAI, Together AI)
```bash
docker run -d \
  --name yapper-engine \
  -p 8000:8000 \
  -e INFERENCE_BACKEND="custom" \
  -e API_BASE_URL="http://your-server:8080/v1" \
  -e API_KEY="optional-token" \
  --memory=512m \
  yapper-engine
```

Check health:
```bash
curl http://localhost:8000/health
```

---

### Option B: Local Python 3.12 Environment

```bash
cd services/yapper-engine

# Create and activate virtual environment
python -m venv .venv
source .venv/bin/activate  # On Windows: .venv\Scripts\activate

# Install dependencies
pip install -r requirements.txt

# Start server (defaults to local Faster-Whisper if no cloud keys are provided)
python -m src.main
```

---

### 🖥️ Desktop HUD Client (Floating Voice Pill)

Connect the floating desktop voice widget directly to this engine:
```bash
# In another terminal window:
python clients/desktop_hud.py
# (or double-click clients/run_desktop_hud.bat on Windows)
```
Once launched, press **`Alt+Space`** anywhere in Windows (VS Code, Notion, Slack, Chrome) to dictate and inject text directly at your active cursor. See [clients/README.md](../../clients/README.md) for full options.

---

### ✍️ Transcript Post-Processing (`POSTPROCESS_MODE`)

Speech-to-text writes down what was said, filler and false starts included. Post-processing turns
that into text that reads as sensible sentences. A small language model does this best, but it costs
about **1 GB of extra RAM**, so it is **off unless you opt in**.

| `POSTPROCESS_MODE` | What runs | Extra RAM | Network |
| :--- | :--- | :---: | :--- |
| `auto` (default) | Cloud LLM when the cloud backend has a key, otherwise the rules | none locally | cloud only with a key |
| `off` | Nothing: the raw transcript | none | none |
| `rules` | Regex cleanup: fillers, "X, actually Y" corrections, capital letter, "?" or "." at the end | <5 MB | none |
| `local_llm` | A small LLM through SyntheticBrain, or Ollama directly | none if another app loaded the model, else ~1-3 GB in Ollama | localhost only |

Turn it on with `POSTPROCESS_MODE=local_llm`. Where the request goes:

- **SyntheticBrain, when it runs** (`POSTPROCESS_LLM_PROVIDER=auto`, the default). SyntheticBrain is the local model
  manager shared by Yapper, Emiliano and other apps. Yapper sends cleanup to its gateway
  (`SYNTHETICBRAIN_URL`, default `http://127.0.0.1:11436`) and uses **the model active in SyntheticBrain**, so all
  apps share one loaded model. The token is read from the file the SyntheticBrain app writes
  (`%APPDATA%\com.plaatoos.brainito\api_token` on Windows) unless `SYNTHETICBRAIN_TOKEN` is set. While
  SyntheticBrain runs, Yapper never calls Ollama directly: a direct call with other settings would make Ollama
  load a second copy of the model.
- **Ollama directly, when SyntheticBrain is not running.** Yapper then shares models itself: it uses a model
  another app already loaded (`/api/ps`), else `POSTPROCESS_LLM_MODEL` if downloaded, else the smallest
  downloaded model. Embedding models are skipped. `POSTPROCESS_LLM_SHARE_LOADED=false` always uses
  `POSTPROCESS_LLM_MODEL`.

```bash
POSTPROCESS_MODE=local_llm python -m src.main     # SyntheticBrain or Ollama must be running
ollama pull qwen2.5:1.5b                          # only without SyntheticBrain and with no model downloaded
```

- **Licenses are checked.** Before using a model, Yapper reads its license from the model server
  (`/api/show`) and refuses research-only or non-commercial ones. On this machine that is
  `qwen2.5-coder:3b` (Qwen Research License); `llama3.2:3b` (Llama 3.2 Community License) and
  `qwen2.5-coder:7b` (Apache 2.0) are allowed. If SyntheticBrain's active model is refused, the rules run:
  activate another model in SyntheticBrain. `POSTPROCESS_LLM_COMMERCIAL_ONLY=false` turns the check off.
- **RAM is only held while you dictate**: the model lives in the Ollama process, not the engine, and
  Ollama unloads it after 5 idle minutes (`OLLAMA_KEEP_ALIVE`). Through SyntheticBrain, `llama3.2:3b` takes
  2.9 GB at SyntheticBrain's 8,192-token context on a 4 GB GTX 1650. Ollama reports models wherever
  `OLLAMA_MODELS` stores them, an external drive included; if that drive is unplugged, the rules run.
- **A cold model loads in the background.** Loading can take half a minute (31 s for `llama3.2:3b` on a
  GTX 1650). A request that waits longer than `POSTPROCESS_LLM_TIMEOUT` (10 s) gets the rule cleanup,
  and the engine finishes loading the model in the background so the next utterances take 1 to 2 s.
- **It cannot make things worse**: the transcript is passed in `<transcript>` tags with an instruction
  never to answer it. A reply is discarded for the rule cleanup when it grows too much, reuses under
  half of the spoken words, or adds more than 2 new words (or a quarter of the reply), digits and
  "gonna"-style forms aside. This caught a live case where a model answered "what time is the meeting
  tomorrow" with an invented "the meeting is scheduled for 2 PM tomorrow".
- `GET /health` reports the active mode as `postprocess`. The desktop HUD's in-process fallback reads
  the same setting.

### Desktop cleanup controls

HUD Settings > Cleanup offers Automatic, Off, Offline rules, and Local (SyntheticBrain / Ollama).
The selection persists and applies per transcription, including the HUD's local fallback.
Automatic leaves the choice to the server that answers (the engine's `POSTPROCESS_MODE`, or the cloud
gateway on port 8089) and may use a configured cloud provider; Local uses the shared gateway or Ollama and falls
back to rules when cleanup is unavailable. The Settings status label probes availability without
sending transcript text or loading a model.

HTTP clients can pass `postprocess=auto|off|rules|local_llm` to `POST /api/transcribe`.
Omitting it preserves `POSTPROCESS_MODE`. `GET /health` advertises `cleanup_modes`;
`GET /api/cleanup-status?mode=local_llm` returns a credential-free availability label.
Update both engine and HUD together: the HUD skips older engines that cannot honor the choice.

SyntheticBrain was called Brainito before. Its gateway still reports `brainito` and keeps its data under
`com.plaatoos.brainito`, and Yapper still accepts the old `BRAINITO_*` settings and
`POSTPROCESS_LLM_PROVIDER=brainito`. When both names are set, the new one wins.

### 🗣️ Vocabulary, Context, Wake Word and Speaker Labels

All four are off by default.

| Feature | Desktop HUD | `POST /api/transcribe` (multipart form) | WebSocket |
| :--- | :--- | :--- | :--- |
| Custom vocabulary (512 characters) | Settings > Custom vocabulary | `vocabulary` field | `CONFIG` message, `vocabulary` |
| Recent words as context | Settings > Remember recent words | `context` field (1,024 characters) | `?context_enabled=true` or `CONFIG` |
| Wake word | Settings > Hands-free microphone | - | `?wake_word=true` |
| Speaker labels | - | - | `?diarize=true` |

- **Vocabulary and context** are passed to Whisper as its prompt, so they are hints, not guarantees. With a
  cloud backend they are sent to that provider. Vocabulary is never accepted in a URL, because URLs end up
  in access logs. The HUD saves the vocabulary; context stays in memory (last 128 words) and is cleared by
  a reset, a language, model or vocabulary change, or closing the connection.
- **Wake word**: audio before the wake word is dropped and never transcribed. After it, you have 5 seconds to
  start speaking; a pause right after the wake word does not end the utterance. In the HUD, a manual recording
  turns hands-free off.
- **Speaker labels** (`SPEAKER_01`, ...) are anonymous, one per utterance, and forgotten when the connection
  closes. Utterances under 1 second, or beyond `DIARIZATION_MAX_SPEAKERS` voices, get `null`. Overlapping
  speakers are not separated.

The wake word and speaker labels need extra packages and model files that you supply; Yapper never downloads them:

```bash
uv pip install -r requirements-voice.txt
```

| Setting | File |
| :--- | :--- |
| `WAKEWORD_MODEL_PATH` | An OpenWakeWord `.onnx` wake-phrase model |
| `WAKEWORD_MELSPEC_PATH`, `WAKEWORD_EMBEDDING_PATH` | OpenWakeWord's `melspectrogram.onnx` and `embedding_model.onnx` |
| `DIARIZATION_MODEL_PATH` | A sherpa-onnx speaker embedding `.onnx` model |

> **License:** OpenWakeWord's code is Apache 2.0, but its pre-trained models are CC BY-NC-SA 4.0
> (non-commercial). Check the license of every model file before using it commercially.

The packaged Windows and macOS releases do not include these optional packages, so hands-free mode currently
needs a source checkout.

---

## 📡 API Specification

### 1. Health Probe (`GET /health`)

```json
{
  "status": "ok",
  "uptime_seconds": 128.45,
  "backend": "local",
  "postprocess": "auto",
  "cleanup_modes": ["auto", "off", "rules", "local_llm"],
  "sample_rate": 16000,
  "memory_rss_mb": 42.18
}
```

### 2. Streaming WebSocket (`WSS /ws/audio`)

#### Connection Handshake
```
ws://localhost:8000/ws/audio?language=en&mode=flow
```
- Query Parameters:
  - `language`: Target speech language code (`en`, `es`, `fr`, etc.). Default: `en`.
  - `mode`: `"flow"` (cleaned text), `"raw"` (raw ASR), or `"action"` (JSON schema extraction).
  - `context_enabled`, `wake_word`, `diarize`: `true` turns the feature on. Default: `false`.

#### Protocol
- **Binary Frames (`bytes`)**: Continuous 16kHz 16-bit mono signed PCM chunks.
- **Text Frames (`JSON`)**:
  - `{"type": "CONFIG", "language": "es", "mode": "flow"}`: Update session properties dynamically. Also accepts `vocabulary` and `context_enabled`.
  - `{"type": "FLUSH"}`: Force immediate transcription of currently buffered audio.
  - `{"type": "RESET"}`: Clear the audio buffer, context and speaker labels without processing.
- **Wake word events** (only with `wake_word=true`): `{"type": "WAKE"}` when it is heard, `{"type": "SLEEP"}` when no speech followed.

#### Outgoing Result Message (`JSON`)
```json
{
  "type": "RESULT",
  "raw": "uh reservation for four actually five people",
  "text": "Reservation for 5 people.",
  "action": null,
  "duration_ms": 138
}
```
With `diarize=true` the message also has `"speaker"`: `"SPEAKER_01"`, or `null` when unknown.

---

## ⚙️ Environment Variables

| Variable | Type | Default | Description |
| :--- | :---: | :---: | :--- |
| `INFERENCE_BACKEND` | `str` | `"auto"` | Provider: `"auto"` (auto-detected), `"local"`, `"openai"`, `"groq"`, `"custom"` |
| `OPENAI_API_KEY` | `str` | `""` | OpenAI API key for `whisper-1` + `gpt-4o-mini` |
| `OPENAI_MODEL` | `str` | `"whisper-1"` | OpenAI STT model |
| `GROQ_API_KEY` | `str` | `""` | Groq Cloud API key for `whisper-large-v3` + `llama-3.1-8b` |
| `GROQ_MODEL` | `str` | `"whisper-large-v3"` | Groq Whisper model |
| `API_BASE_URL` | `str` | `""` | Custom OpenAI-compatible URL (e.g. `http://localhost:8080/v1`) |
| `API_KEY` | `str` | `""` | Auth key for custom OpenAI-compatible endpoint |
| `POSTPROCESS_MODE` | `str` | `"auto"` | Text cleanup: `"auto"`, `"off"`, `"rules"`, `"local_llm"` (opt-in, ~1 GB RAM) |
| `POSTPROCESS_LLM_PROVIDER` | `str` | `"auto"` | `"auto"` (SyntheticBrain when running, else Ollama), `"syntheticbrain"` (alias `"brainito"`), `"ollama"` |
| `SYNTHETICBRAIN_URL` | `str` | `"http://127.0.0.1:11436"` | SyntheticBrain gateway, the shared local model manager |
| `SYNTHETICBRAIN_TOKEN` | `str` | `""` | SyntheticBrain token; empty reads the SyntheticBrain app's `api_token` file |
| `SYNTHETICBRAIN_TOKEN_FILE` | `str` | `""` | Path of that file, if not in the SyntheticBrain app-data folder |
| `POSTPROCESS_LLM_URL` | `str` | `"http://localhost:11434/v1"` | Ollama (OpenAI-compatible) for `local_llm` without SyntheticBrain |
| `POSTPROCESS_LLM_MODEL` | `str` | `"qwen2.5:1.5b"` | Model name on that server |
| `POSTPROCESS_LLM_SHARE_LOADED` | `bool` | `true` | Reuse a model another app already loaded in Ollama instead of loading a second |
| `POSTPROCESS_LLM_COMMERCIAL_ONLY` | `bool` | `true` | Refuse models whose license is research-only or non-commercial |
| `POSTPROCESS_LLM_TIMEOUT` | `float` | `10.0` | Seconds before falling back to the rules |
| `LOCAL_WHISPER_MODEL` | `str` | `"tiny.en"` | Faster-Whisper local model size |
| `LOCAL_WHISPER_DEVICE` | `str` | `"cpu"` | CTranslate2 device (`"cpu"` or `"cuda"`) |
| `VAD_THRESHOLD` | `float` | `0.5` | Silero VAD speech probability threshold |
| `VAD_SILENCE_DURATION_MS` | `int` | `400` | Trailing silence ms before utterance flush |
| `WAKEWORD_MODEL_PATH`, `WAKEWORD_MELSPEC_PATH`, `WAKEWORD_EMBEDDING_PATH` | `str` | `""` | Local OpenWakeWord files, all three required for the wake word |
| `WAKEWORD_THRESHOLD` | `float` | `0.5` | Wake-word score needed to start listening |
| `DIARIZATION_MODEL_PATH` | `str` | `""` | Local speaker embedding model for speaker labels |
| `DIARIZATION_THRESHOLD` | `float` | `0.6` | Similarity needed to count as the same speaker |
| `DIARIZATION_MAX_SPEAKERS` | `int` | `8` | Most speakers labelled per connection |
| `SAMPLE_RATE` | `int` | `16000` | Audio sampling frequency in Hz |
| `PORT` | `int` | `8000` | Server HTTP & WebSocket port |

---

## 💾 Memory & Resource Footprint

`yapper-engine` is engineered for hyper-efficient operation in edge, container, or cloud server environments.

### Model Inventory & Storage Footprint

| Component | Framework / Source | Parameters | Disk Size | RAM / VRAM | Notes |
| :--- | :--- | :---: | :---: | :---: | :--- |
| **Silero VAD** | ONNX Runtime (`src/engine/vad.py`) | 1.8M | **1.8 MB** | ~30 MB RAM | Evaluates 32ms frames; CPU-bound; zero GPU needed |
| **Faster-Whisper Tiny** (Default) | CTranslate2 `tiny.en` | 39M | **75 MB** | ~150 MB RAM | Int8 quantized; 45x–84x faster than real-time on CPU |
| **Faster-Whisper Base** | CTranslate2 `base.en` | 74M | **145 MB** | ~250 MB RAM | Balanced speed / vocabulary coverage |
| **Faster-Whisper Small** | CTranslate2 `small.en` | 244M | **480 MB** | ~800 MB RAM | Higher precision; suited for multicore CPUs / GPUs |
| **Faster-Whisper Large v3** | CTranslate2 `large-v3-turbo` | 809M | **1.6 GB** | ~2.5 GB VRAM | SOTA WER; recommended with CUDA / MPS |
| **Speech Cleaner (Regex Heuristics)**| Native Python Engine (`src/engine/formatter.py`) | N/A | **0 MB** | <5 MB RAM | Strips fillers & repairs stutter deterministic rules |
| **Speech Cleaner (Cloud LLM)** | Groq `llama-3.1-8b` / OpenAI `gpt-4o-mini` | Remote | **0 MB** | ~0 MB | Sub-100ms conversational formatting pass |
| **Speech Cleaner (Local SLM)** | Ollama / llama.cpp (`qwen2.5:1.5b` default, `qwen2.5:0.5b`) | 0.5B–1.5B | **400 MB–1 GB**| ~0.5 GB–1.2 GB | Opt-in with `POSTPROCESS_MODE=local_llm`; held in the LLM server, unloaded when idle |

### Container Runtime Profiles

| Mode | Active Modules | Container RAM Idle | Active Inference RAM | Disk Footprint |
| :--- | :--- | :---: | :---: | :---: |
| **Cloud Proxy (Groq/OpenAI)** | FastAPI + Silero VAD + Remote API | **~42 MB** | **~65 MB** | **~180 MB** (Docker base image) |
| **Local CPU (Default `tiny.en`)**| FastAPI + Silero VAD + CTranslate2 int8 | **~58 MB** | **~195 MB** | **~255 MB** (Image + Model weights) |
| **Local Studio (Large v3 Turbo)** | FastAPI + Silero VAD + CTranslate2 CUDA | **~85 MB** | **~2.6 GB VRAM** | **~1.8 GB** (Image + Model weights) |

> [!TIP]
> **Docker Volume Persistence**: To avoid re-downloading model weights on container restart when using local inference, mount the cache directory:
> ```bash
> docker run -d -p 8000:8000 \
>   -v $(pwd)/.cache/huggingface:/root/.cache/huggingface \
>   yapper-engine
> ```

---

## 🧪 Testing & Empirical Benchmarks

### 1. Run Unit & Acoustic Tests
```bash
pytest tests/ -v
```

### 2. Run WER/CER Corpus Evaluation
Evaluates Word Error Rate (WER) and Character Error Rate (CER) with exact Levenshtein alignment breakdowns ($S, D, I$):
```bash
python evals/eval_wer.py
```

### 3. Run Real-Time Factor (RTF) Latency Benchmark
Profiles latency and throughput across varying speech segment durations:
```bash
python benchmarks/pareto_latency.py
```

#### Empirical Benchmark Results (Tested on Standard CPU)
| Audio Duration (s) | DSP Denoise (ms) | VAD Gating (ms) | Total Prep (ms) | Real-Time Factor (RTF) | Speedup Factor |
| :---: | :---: | :---: | :---: | :---: | :---: |
| **0.5s** | 5.85ms | 5.24ms | 11.10ms | **0.0222** | **45.1x real-time** |
| **1.0s** | 5.75ms | 8.27ms | 14.02ms | **0.0140** | **71.3x real-time** |
| **2.5s** | 14.44ms | 21.21ms | 35.65ms | **0.0143** | **70.1x real-time** |
| **5.0s** | 22.72ms | 36.76ms | 59.48ms | **0.0119** | **84.1x real-time** |
| **10.0s** | 63.02ms | 86.14ms | 149.16ms | **0.0149** | **67.0x real-time** |

---

## 📄 License

MIT © Luis Enrique
