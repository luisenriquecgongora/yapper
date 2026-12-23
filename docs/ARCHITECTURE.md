# Architecture

The map of Yapper: what its parts are, how a spoken sentence becomes text, and where to change what.
Keep it current: a change that adds, removes or rewires a part updates the diagram in the same pull request
(`AGENTS.md`, section 11).

## Color palette

| Color | Meaning |
| :--- | :--- |
| 🟦 Blue | Our code: packages, services, apps |
| 🟪 Purple | Inputs: microphone, configuration |
| 🟨 Yellow | Checks and decisions |
| 🟩 Green | Outputs: text, downloaded models |
| ⬜ Grey | External systems we do not own |
| 🟥 Red | Personal data: raw audio and transcripts |

## The big picture

Yapper turns speech into text. It has two halves: **browser libraries** that web apps embed, and a **Python
engine** that does the heavy transcription. Both can also call cloud providers.

```mermaid
flowchart LR
    mic["🎙️ Microphone<br/>raw audio"]
    subgraph browser["In the browser · packages/"]
        direction TB
        react["@yapper/react<br/>useTalk, TalkOrb, TalkDictationPill"]
        core["@yapper/core<br/>TalkClient + audio processing"]
        react --> core
    end
    subgraph python["On a machine · Python"]
        direction TB
        engine["yapper-engine<br/>services/yapper-engine · port 8000"]
        hud["Desktop HUD<br/>clients/hud · Tkinter"]
        history_db[("Local SQLite WAL + FTS5<br/>~/.cache/yapper/history.db")]
        engine --> history_db
        hud --> history_db
    end
    mic --> core
    mic --> hud
    core -->|cloud engine| gateway["Gateway<br/>packages/server · Express"]
    core -->|cloud engine, self-hosted| engine
    hud -->|HTTP /api/transcribe| engine
    gateway --> cloud["OpenAI / Groq<br/>speech-to-text APIs"]
    engine -->|optional backends| cloud
    r2["Model CDN<br/>Cloudflare R2, Hugging Face fallback"] -->|Whisper models| engine
    r2 -->|Whisper models| core
    showcase["Showcase site<br/>apps/showcase · Vite"] --> react
    showcase -.->|optional /api/history| engine
    core --> text["📝 Text"]
    engine --> text

    classDef ours fill:#dbeafe,stroke:#2563eb,color:#1e3a8a
    classDef output fill:#dcfce7,stroke:#16a34a,color:#14532d
    classDef external fill:#f3f4f6,stroke:#6b7280,color:#374151
    classDef risk fill:#fee2e2,stroke:#dc2626,color:#7f1d1d
    class react,core,engine,hud,gateway,showcase ours
    class text output
    class cloud,r2 external
    class mic,history_db risk
    style browser fill:#eff6ff,stroke:#2563eb
    style python fill:#eff6ff,stroke:#2563eb
```

**Audio and transcripts are personal data** (red). Raw audio is not stored on disk, with one
exception the user has to turn on: test recordings in the HUD (Settings > Tests, `clients/hud/samples.py`), which
stay in a local folder and can be deleted there. The engine and gateway
transcribe and discard audio buffers immediately. Finalized transcript text is persisted **strictly on-device**
in a local SQLite WAL + FTS5 database (`~/.cache/yapper/history.db`, see `docs/HISTORY_ARCHITECTURE.md`) to
power the paginated History drawer in both the Desktop HUD and the Showcase UI, with instant delete and clear
controls (`HISTORY_ENABLED=false` disables engine persistence). Audio leaves the machine only when a cloud
backend (OpenAI, Groq) is chosen. The engine accepts browser requests only from localhost pages and the origins
in `CORS_ORIGINS`.

## How the browser picks an engine

`TalkClient.resolvedEngine` in `packages/core/src/TalkClient.ts` picks one of three engines, unless the app
sets `preferredEngine`:

```mermaid
flowchart TD
    start["TalkClient.start()"] --> pref{"preferredEngine set?"}
    pref -->|yes| chosen["use it"]
    pref -->|"no (auto)"| local{"Local Whisper model<br/>downloaded or loading?"}
    local -->|yes| lw["🟦 LocalWhisperEngine<br/>Whisper in a Web Worker,<br/>audio never leaves the browser"]
    local -->|no| native{"Browser has<br/>SpeechRecognition?"}
    native -->|yes| bs["🟦 BrowserSpeechEngine<br/>the browser's built-in recognizer"]
    native -->|no| cloudq{"Cloud endpoint<br/>configured?"}
    cloudq -->|yes| cs["🟦 CloudStreamEngine<br/>sends audio to the endpoint"]
    cloudq -->|no| none["❌ no engine ready"]
    lw -->|fails to load| bs

    classDef gate fill:#fef9c3,stroke:#ca8a04,color:#713f12
    classDef ours fill:#dbeafe,stroke:#2563eb,color:#1e3a8a
    classDef bad fill:#fee2e2,stroke:#dc2626,color:#7f1d1d
    class pref,local,native,cloudq gate
    class chosen,lw,bs,cs ours
    class none bad
```

Before any engine sees it, `packages/core/src/audio/` downsamples the microphone to 16 kHz mono with an
AudioWorklet (inline code in `audioProcessor.ts`) and detects speech by energy.

## One utterance through the engine

`services/yapper-engine` receives 16 kHz, 16-bit mono audio on the WebSocket `/ws/audio` (streaming) or
`POST /api/transcribe` (one file):

```mermaid
flowchart TD
    pcm["Audio frames<br/>WebSocket /ws/audio"] --> origin{"Origin allowed?<br/>src/api/origins.py"}
    origin -->|no| reject["❌ closed (1008)"]
    origin -->|yes| wake{"Wake word on?<br/>wakeword.py"}
    wake -->|"on, not heard yet"| dropped["Drop the audio"]
    wake -->|"off, or heard"| vad{"Silero VAD<br/>is someone speaking?"}
    vad -->|speech| buffer["Buffer the utterance"]
    vad -->|silence long enough,<br/>or buffer full| pipe
    buffer --> vad
    subgraph pipe["TranscriptionPipeline · src/engine/pipeline.py"]
        direction TB
        dsp["1. Denoise<br/>dsp.py"] --> asr["2. Transcribe<br/>transcription.py"]
        asr --> hall["3. Drop hallucinations<br/>hallucination.py"]
        hall --> fmt["4. Format<br/>formatter.py: flow, raw or action mode"]
        fmt --> guard{"LLM reply passes<br/>the guard?"}
    end
    hints["Vocabulary + recent words<br/>context.py (opt-in)"] -.-> asr
    out -.-> speaker["Speaker label<br/>diarization.py (opt-in)"]
    asr -.-> backends["Backend, from INFERENCE_BACKEND:<br/>local Faster-Whisper · OpenAI · Groq · custom"]
    fmt -.-> cleaner["Cleanup, from POSTPROCESS_MODE:<br/>auto · off · rules · local_llm (opt-in, via SyntheticBrain or Ollama)"]
    guard -->|no, or LLM unreachable| rules["Rule cleanup<br/>(regex, offline)"]
    guard -->|yes| out["📝 transcript JSON<br/>back over the WebSocket"]
    rules --> out

    classDef risk fill:#fee2e2,stroke:#dc2626,color:#7f1d1d
    classDef gate fill:#fef9c3,stroke:#ca8a04,color:#713f12
    classDef ours fill:#dbeafe,stroke:#2563eb,color:#1e3a8a
    classDef output fill:#dcfce7,stroke:#16a34a,color:#14532d
    classDef external fill:#f3f4f6,stroke:#6b7280,color:#374151
    class pcm,hints risk
    class origin,vad,wake gate
    class buffer,dsp,asr,hall,fmt,rules,dropped,speaker ours
    class guard gate
    class out output
    class backends,cleaner external
    class reject risk
    style pipe fill:#eff6ff,stroke:#2563eb
```

The wake word, context and speaker labels are off unless a client asks for them, and their state belongs to one
connection. Wake-word and speaker models are local files the user supplies; a request for a feature whose model
is missing gets an error instead of silently listening. See the engine README ("Vocabulary, Context, Wake Word
and Speaker Labels").

`INFERENCE_BACKEND=auto` picks a cloud backend when its API key is set, otherwise local Faster-Whisper.

Step 4 makes the transcript read as sensible sentences. `POSTPROCESS_MODE=auto` (the default) uses the
cloud LLM when the cloud backend has a key and the offline rules otherwise; `local_llm` is an opt-in
small model on a local Ollama-style server that costs about 1 GB of RAM while loaded. The guard drops an
LLM reply that answers or rewrites what was said, so the rules are the floor, never worse. See
[the engine README](../services/yapper-engine/README.md) ("Transcript Post-Processing").

### Which local model cleans the text (`POSTPROCESS_MODE=local_llm`)

Several local apps use language models on this machine. **SyntheticBrain** is the model manager they share:
a gateway in front of Ollama that decides which model is loaded. Yapper goes through it so that only
one model sits in memory, and refuses a model whose license forbids commercial use
(`src/engine/local_llm.py`).

```mermaid
flowchart TD
    req["Cleanup request<br/>formatter.py"] --> up{"SyntheticBrain running?<br/>GET /health"}
    up -->|yes| active["SyntheticBrain's active model<br/>GET /api/status, cached 30 s"]
    up -->|no| ps["Ollama directly:<br/>model already in memory (/api/ps),<br/>else configured or smallest downloaded"]
    active --> lic{"License allows<br/>commercial use?<br/>/api/show"}
    ps --> lic
    lic -->|yes| llm["LLM cleanup<br/>through SyntheticBrain or Ollama"]
    lic -->|no| rules["Rule cleanup"]
    active -.->|no answer or no token| rules
    llm --> guard{"Reply passes<br/>the guard?"}
    guard -->|yes| out["📝 cleaned text"]
    guard -->|no| rules
    llm -.->|timed out| warm["Finish loading the model<br/>in the background"]
    rules --> out

    classDef ours fill:#dbeafe,stroke:#2563eb,color:#1e3a8a
    classDef gate fill:#fef9c3,stroke:#ca8a04,color:#713f12
    classDef external fill:#f3f4f6,stroke:#6b7280,color:#374151
    classDef output fill:#dcfce7,stroke:#16a34a,color:#14532d
    class req,rules,warm ours
    class up,lic,guard gate
    class active,ps,llm external
    class out output
```

Legend: blue = Yapper engine code, yellow = decisions, grey = SyntheticBrain or Ollama (outside this repo),
green = result. While SyntheticBrain runs, Ollama is never called directly: a direct call with other
settings would load a second copy of the model.

## How models are downloaded

```mermaid
flowchart LR
    need["Engine or HUD needs<br/>Whisper model X"] --> cache{"In the local cache?"}
    cache -->|yes| use["✅ use it"]
    cache -->|no| r2["Download from R2<br/>(OS trust store for TLS)"]
    r2 --> sum{"SHA-256 matches<br/>model_checksums.py?"}
    sum -->|yes| extract["Extract safely<br/>(no links, no path traversal)"] --> use
    sum -->|"no, or model unknown"| hf["Fall back to Hugging Face"] --> use

    classDef gate fill:#fef9c3,stroke:#ca8a04,color:#713f12
    classDef ours fill:#dbeafe,stroke:#2563eb,color:#1e3a8a
    classDef output fill:#dcfce7,stroke:#16a34a,color:#14532d
    classDef external fill:#f3f4f6,stroke:#6b7280,color:#374151
    class cache,sum gate
    class need,extract ours
    class use output
    class r2,hf external
```

`scripts/upload_models_to_r2.py` publishes a model and rewrites `model_checksums.py` with its hash; the two are
always committed together (`publish-model` skill).

## Parts

| Part | Folder | What it does | Talks to |
| :--- | :--- | :--- | :--- |
| Core library | `packages/core` | `TalkClient`, audio processing, the three browser engines, streaming agreement | Gateway, engine, model CDN |
| React library | `packages/react` | `useTalk` hook and ready-made components | Core |
| Gateway | `packages/server` | Express proxy to OpenAI / Groq / self-hosted Whisper; stores no audio | Cloud APIs |
| Showcase | `apps/showcase` | Marketing and demo site (`src/App.tsx`) | React library |
| Engine | `services/yapper-engine` | FastAPI: `GET /health`, `POST /api/transcribe`, `/api/history`, WebSocket `/ws/audio` | Backends, model CDN, local SQLite |
| Desktop HUD | `clients/hud`, `clients/desktop_hud.py` | Records audio, transcribes through the engine or in-process, browses local SQLite history | Engine, local SQLite |
| Scripts | `scripts/` | Release builds, R2 publish and model upload, `doctor.py`, `verify.py` | R2 |

## Where to change what

| To change... | Look in | Skill |
| :--- | :--- | :--- |
| Add or change a transcription backend | `services/yapper-engine/src/engine/transcription.py`, `config.py` | `.agents/skills/add-stt-backend` |
| Publish or fix a model download | `scripts/upload_models_to_r2.py`, `model_loader.py` | `.agents/skills/publish-model` |
| How the browser picks an engine | `packages/core/src/TalkClient.ts` | `.agents/skills/review-change` |
| Cleanup of the text (fillers, actions) | `services/yapper-engine/src/engine/formatter.py` | `.agents/skills/review-change` |
| Which websites may call the engine | `CORS_ORIGINS`, `src/api/origins.py` | `.agents/skills/review-change` |

### Desktop cleanup settings

The HUD saves a cleanup choice alongside its model and language. **Automatic** sends no choice, so the
server that answers decides: the engine's `POSTPROCESS_MODE`, or the cloud gateway on port 8089, **Off** preserves raw wording, **Offline rules** uses
local text rules, and **Local (SyntheticBrain / Ollama)** opts into local model cleanup. These
choices control cleanup only; the speech-to-text backend has its own privacy settings.

The HUD passes `postprocess` on each HTTP request and applies the same choice to its in-process
fallback. Formatters are reused per mode, so switching modes preserves model warm-up tasks without
changing global engine settings or affecting another client. The optional query parameter leaves
existing HTTP and WebSocket clients unchanged. An older HTTP engine without `cleanup_modes` in
`/health` is skipped when the HUD supplies an explicit choice (anything but Automatic).

Opening Settings or changing Cleanup probes `/api/cleanup-status` on a worker thread. The label
shows provider/model availability, not a guarantee that the next cleanup will succeed. Probes do
not send transcript text or load a model. Unavailable or rejected local models fall back to rules.

SyntheticBrain was called Brainito before. Its gateway still reports `brainito` and uses
`com.plaatoos.brainito` for app data, so those identifiers stay in the code. Settings are named
`SYNTHETICBRAIN_*`; the old `BRAINITO_*` names and the `brainito` provider value keep working.

```mermaid
flowchart LR
    choice["HUD Cleanup choice<br/>saved per user"] --> request["HTTP postprocess parameter"]
    request --> supported{"Engine supports mode?"}
    supported -->|yes| modes["Reusable formatter per mode"]
    supported -->|no / unreachable| local["HUD in-process formatter per mode"]
    modes --> provider["SyntheticBrain / Ollama<br/>when Local is selected"]
    local --> provider
    provider --> guard{"Output accepted?"}
    guard -->|yes| text["Cleaned text"]
    guard -->|no / unavailable| rules["Offline rules"]
    rules --> text
    choice -.-> probe["Background availability probe<br/>no transcript submission"]
    classDef input fill:#f3e8ff,stroke:#9333ea,color:#581c87
    classDef ours fill:#dbeafe,stroke:#2563eb,color:#1e3a8a
    classDef gate fill:#fef9c3,stroke:#ca8a04,color:#713f12
    classDef external fill:#f3f4f6,stroke:#6b7280,color:#374151
    classDef output fill:#dcfce7,stroke:#16a34a,color:#14532d
    class choice input
    class request,modes,local,rules,probe ours
    class supported,guard gate
    class provider external
    class text output
```

Legend: purple = user configuration, blue = Yapper code, yellow = decisions, grey = external
local providers, green = output. Blast radius: HUD and optional HTTP cleanup; existing WebSocket
configuration and speech model selection stay compatible.

### One active cleanup model, owned by SyntheticBrain

Yapper stores no cleanup model of its own. The Cleanup tab lists what SyntheticBrain has installed and, on a
choice, asks its gateway to make that model active (`src/engine/shared_models.py`), so SyntheticBrain stays the
single source of truth. The HUD calls the gateway directly; the engine has no HTTP route for it, because a web
page must not be able to switch a model for every app.

```mermaid
flowchart LR
    tab["HUD Cleanup tab"] -->|"GET /api/models"| brain["SyntheticBrain gateway<br/>installed models + active model"]
    tab -->|"POST /api/models/activate"| brain
    brain -->|"active model"| yapper["Yapper cleanup"]
    brain -->|"active model"| others["Other apps that use<br/>the active model"]
    classDef ours fill:#dbeafe,stroke:#2563eb,color:#1e3a8a
    classDef external fill:#f3f4f6,stroke:#6b7280,color:#374151
    class tab,yapper ours
    class brain,others external
```

Legend: blue = Yapper, grey = outside this repository.

### Hands-free dictation in the HUD

`clients/hud/handsfree.py` runs the engine's wake-word gate and speech detector inside the HUD, on its own
microphone stream. It starts only from the Settings checkbox and is never remembered between launches.

```mermaid
flowchart LR
    mic["Microphone<br/>hands-free checked"] --> gate{"Wake word heard?"}
    gate -->|no| drop["Drop the audio"]
    gate -->|yes| speech{"Command spoken<br/>within 5 s?"}
    speech -->|no| sleep["Back to waiting"]
    speech -->|"yes, then silence"| transcribe["Same path as a<br/>manual recording"]
    transcribe --> text["Text typed at the cursor"]
    text --> sleep
    classDef risk fill:#fee2e2,stroke:#dc2626,color:#7f1d1d
    classDef gate fill:#fef9c3,stroke:#ca8a04,color:#713f12
    classDef ours fill:#dbeafe,stroke:#2563eb,color:#1e3a8a
    classDef output fill:#dcfce7,stroke:#16a34a,color:#14532d
    class mic risk
    class gate,speech gate
    class drop,sleep,transcribe ours
    class text output
```

Legend: red = personal audio, yellow = decisions, blue = Yapper code, green = result.

### Desktop release packaging

Windows ships a `Yapper` folder (a single-file executable would unpack itself on every launch, which took
over a minute). It freezes the engine's Python imports alongside the HUD, including
Faster-Whisper assets and CTranslate2 native libraries. The macOS source bundle includes both
requirements files; its launcher installs missing HUD and engine dependencies before starting.
This keeps local cleanup available when there is no separate engine server or source checkout. The optional
wake-word and speaker packages (`requirements-voice.txt`) are not bundled.

```mermaid
flowchart LR
    source["HUD + engine source"] --> windows["PyInstaller<br/>engine import path + inference assets"]
    source --> mac["macOS source archive<br/>HUD + engine requirements"]
    windows --> exe["Windows app folder (zip)"]
    mac --> launcher["Launcher installs missing dependencies"]
    launcher --> hud["HUD with local cleanup"]
    exe --> hud
    classDef ours fill:#dbeafe,stroke:#2563eb,color:#1e3a8a
    classDef output fill:#dcfce7,stroke:#16a34a,color:#14532d
    class source,windows,mac,launcher ours
    class exe,hud output
```

Legend: blue = build and startup steps, green = distributable application and running HUD.
