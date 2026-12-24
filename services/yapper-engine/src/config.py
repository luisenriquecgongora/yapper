"""Configuration management for Yapper Engine using Pydantic Settings.

Supports multiple transcription providers: Local Faster-Whisper (zero-cloud default),
OpenAI, Groq, or any OpenAI-compatible API (Together, Fireworks, vLLM, Ollama).
"""

from typing import List, Literal, Optional
from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Global service settings loaded from environment variables or .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Server binding
    PORT: int = Field(default=8000, description="Port to bind the HTTP and WebSocket server")
    HOST: str = Field(
        default="127.0.0.1",
        description="Host interface to bind. Use 0.0.0.0 only to accept other devices on the network",
    )
    LOG_LEVEL: str = Field(default="INFO", description="Logging level")

    # Speech-to-Text inference provider
    # Options: "auto" (detect from keys), "local" (Faster-Whisper), "openai", "groq", "custom"
    INFERENCE_BACKEND: Literal["auto", "local", "openai", "groq", "custom"] = Field(
        default="auto",
        description="Active STT provider: 'local' (zero cloud/free), 'openai', 'groq', 'custom', or 'auto'",
    )

    # Generic / Custom OpenAI-compatible endpoint (vLLM, LocalAI, Together AI, Fireworks)
    API_BASE_URL: Optional[str] = Field(
        default=None,
        description="Custom base URL for any OpenAI-compatible audio API (e.g., http://localhost:8080/v1)",
    )
    API_KEY: Optional[str] = Field(
        default=None,
        description="API key for custom or third-party endpoint",
    )
    STT_MODEL: Optional[str] = Field(
        default=None,
        description="Override STT model identifier for the active backend",
    )
    LLM_MODEL: Optional[str] = Field(
        default=None,
        description="Override LLM model identifier for conversational text cleanup",
    )

    # OpenAI provider configuration
    OPENAI_API_KEY: str = Field(
        default="",
        description="OpenAI API key for whisper-1 and gpt-4o-mini",
    )
    OPENAI_MODEL: str = Field(
        default="whisper-1",
        description="OpenAI speech-to-text model ID",
    )
    OPENAI_LLM_MODEL: str = Field(
        default="gpt-4o-mini",
        description="OpenAI model for Flow text cleanup",
    )

    # Groq provider configuration
    GROQ_API_KEY: str = Field(
        default="",
        description="Groq API key for cloud Whisper and Llama inference",
    )
    GROQ_MODEL: str = Field(
        default="whisper-large-v3",
        description="Model identifier for Groq Whisper inference",
    )
    GROQ_LLM_MODEL: str = Field(
        default="llama-3.1-8b-instant",
        description="Model identifier for Groq Flow cleanup post-processor",
    )

    # Transcript post-processing ("make it make sense" cleanup after speech-to-text)
    POSTPROCESS_MODE: Literal["auto", "off", "rules", "local_llm"] = Field(
        default="auto",
        description=(
            "'auto' (cloud LLM when the cloud backend has a key, else rules), 'off' (raw text), "
            "'rules' (offline regex only), 'local_llm' (opt-in local LLM server; needs ~1 GB extra RAM)"
        ),
    )
    POSTPROCESS_LLM_PROVIDER: Literal["auto", "syntheticbrain", "brainito", "ollama"] = Field(
        default="auto",
        description=(
            "Local LLM for 'local_llm': 'auto' (SyntheticBrain when its gateway runs, else Ollama), "
            "'syntheticbrain' (legacy alias: 'brainito') or 'ollama' (only POSTPROCESS_LLM_URL)"
        ),
    )
    BRAINITO_URL: str = Field(
        validation_alias=AliasChoices("SYNTHETICBRAIN_URL", "BRAINITO_URL"),
        default="http://127.0.0.1:11436",
        description="SyntheticBrain gateway, the local model manager shared by Yapper, Emiliano and other apps",
    )
    BRAINITO_TOKEN: str = Field(
        validation_alias=AliasChoices("SYNTHETICBRAIN_TOKEN", "BRAINITO_TOKEN"),
        default="",
        description="SyntheticBrain gateway token; empty reads the token file the SyntheticBrain app writes",
    )
    BRAINITO_TOKEN_FILE: str = Field(
        validation_alias=AliasChoices("SYNTHETICBRAIN_TOKEN_FILE", "BRAINITO_TOKEN_FILE"),
        default="",
        description="Path of SyntheticBrain's api_token file; empty uses the SyntheticBrain app-data folder",
    )
    POSTPROCESS_LLM_URL: str = Field(
        default="http://localhost:11434/v1",
        description="OpenAI-compatible base URL of the local LLM server for 'local_llm' (Ollama by default)",
    )
    POSTPROCESS_LLM_MODEL: str = Field(
        default="qwen2.5:1.5b",
        description="Model name on the local LLM server used by 'local_llm'",
    )
    POSTPROCESS_LLM_SHARE_LOADED: bool = Field(
        default=True,
        description=(
            "In 'local_llm' mode, use a model another app already loaded in Ollama instead of loading a "
            "second one (no extra RAM); also use any downloaded model if POSTPROCESS_LLM_MODEL is missing"
        ),
    )
    POSTPROCESS_LLM_COMMERCIAL_ONLY: bool = Field(
        default=True,
        description=(
            "In 'local_llm' mode, never use a model whose license is research-only or non-commercial "
            "(read from the model server); the rules run instead"
        ),
    )
    POSTPROCESS_LLM_TIMEOUT: float = Field(
        default=10.0,
        gt=0.0,
        le=120.0,
        description="Seconds to wait for the local LLM before falling back to rules",
    )

    # Local Faster-Whisper configuration (Zero-cloud fallback)
    LOCAL_WHISPER_MODEL: str = Field(
        default="tiny.en",
        description="Faster-Whisper model size for local CTranslate2 inference",
    )
    LOCAL_WHISPER_DEVICE: str = Field(
        default="cpu",
        description="Execution device for Faster-Whisper ('cpu' or 'cuda')",
    )
    LOCAL_WHISPER_COMPUTE_TYPE: str = Field(
        default="int8",
        description="Compute precision for Faster-Whisper ('int8', 'float16', 'float32')",
    )

    # Audio & Voice Activity Detection
    SAMPLE_RATE: int = Field(default=16000, description="Target audio sample rate in Hz")
    VAD_THRESHOLD: float = Field(default=0.5, ge=0.0, le=1.0, description="Speech probability threshold for Silero VAD")
    VAD_SILENCE_DURATION_MS: int = Field(
        default=400,
        ge=50,
        le=2000,
        description="Continuous silence duration in ms that triggers transcription flush",
    )
    MAX_BUFFER_SECONDS: float = Field(
        default=30.0,
        ge=1.0,
        le=60.0,
        description="Maximum audio duration before forcing a transcription split",
    )
    SILERO_MODEL_PATH: str = Field(
        default="",
        description="Optional local filesystem path to silero_vad.onnx model",
    )

    # Optional wake word and speaker labels (requirements-voice.txt; models are never downloaded)
    WAKEWORD_MODEL_PATH: str = Field(default="", description="Local OpenWakeWord ONNX wake-phrase model")
    WAKEWORD_MELSPEC_PATH: str = Field(default="", description="Local OpenWakeWord melspectrogram.onnx")
    WAKEWORD_EMBEDDING_PATH: str = Field(default="", description="Local OpenWakeWord embedding_model.onnx")
    WAKEWORD_THRESHOLD: float = Field(default=0.5, gt=0.0, le=1.0)
    DIARIZATION_MODEL_PATH: str = Field(default="", description="Local sherpa-onnx speaker embedding model")
    DIARIZATION_THRESHOLD: float = Field(default=0.6, gt=0.0, le=1.0)
    DIARIZATION_MAX_SPEAKERS: int = Field(default=8, ge=1, le=32)

    # Security & CORS
    CORS_ORIGINS: List[str] = Field(
        default=[],
        description="Browser origins allowed besides localhost pages, e.g. https://app.example.com; '*' allows any site",
    )

    # Local SQLite Dictation History
    HISTORY_ENABLED: bool = Field(
        default=True,
        description="Persist finalized transcripts to the on-device SQLite history database",
    )
    HISTORY_DB_PATH: str = Field(
        default="",
        description="Optional path to SQLite history database (defaults to ~/.cache/yapper/history.db)",
    )
    HISTORY_MAX_ITEMS: int = Field(
        default=5000,
        ge=0,
        le=100000,
        description="Maximum number of dictation history entries to retain (0 disables pruning)",
    )

    @property
    def effective_backend(self) -> str:
        """Resolve the active backend taking environment variables and available credentials into account."""
        backend = (self.INFERENCE_BACKEND or "auto").lower()

        if backend != "auto":
            return backend

        # Automatic detection based on available credentials
        if self.GROQ_API_KEY:
            return "groq"
        if self.OPENAI_API_KEY:
            return "openai"
        if self.API_BASE_URL:
            return "custom"

        # Default to 100% free local inference if no API keys are supplied
        return "local"


settings = Settings()
