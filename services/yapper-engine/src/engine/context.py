"""Bounded, opt-in linguistic context; each caller owns its own memory window."""

from collections import deque

MAX_VOCABULARY_CHARS = 512
MAX_CONTEXT_CHARS = 1024
MAX_PROMPT_CHARS = 1024


def build_prompt(vocabulary: str = "", context: str = "") -> str:
    terms = " ".join(vocabulary.split())[:MAX_VOCABULARY_CHARS]
    previous = " ".join(context.split())[-MAX_CONTEXT_CHARS:]
    prefix = f"Vocabulary: {terms}. " if terms else ""
    return prefix + previous[-(MAX_PROMPT_CHARS - len(prefix)):]


class TranscriptContext:
    """Keep at most 128 words from accepted utterances, never audio or speaker embeddings."""

    def __init__(self) -> None:
        self._words: deque[str] = deque(maxlen=128)

    def commit(self, text: str) -> None:
        self._words.extend(text.split())

    @property
    def text(self) -> str:
        return " ".join(self._words)[-MAX_CONTEXT_CHARS:]

    def reset(self) -> None:
        self._words.clear()
