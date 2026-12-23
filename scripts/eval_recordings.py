"""Replay the HUD's test recordings to judge speech and cleanup models on a real voice.

Turn on "Save my recordings for testing" in the HUD (Settings > Tests), dictate, then run with the engine's Python:

    python scripts/eval_recordings.py                                  # downloaded speech models + offline rules
    python scripts/eval_recordings.py --reference small.en             # stronger model stands in for missing corrections
    python scripts/eval_recordings.py --cleanup rules,qwen2.5:1.5b     # also compare cleanup models

The truth is the text the user corrected; without it, the reference model's transcript, marked "(ref)", which can
be wrong too. The report has personal text, so it is written next to the recordings, never into the repository.
"""

import argparse
import asyncio
import json
import re
import sys
import time
import wave
from pathlib import Path
from typing import Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "services" / "yapper-engine")]

FILLERS = {"um", "uh", "er", "ah", "uhm", "hmm"}


def words(text: str) -> List[str]:
    return [w for w in re.findall(r"[^\W_]+(?:'[^\W_]+)?", text.lower().replace("\u2019", "'")) if w not in FILLERS]


def word_errors(truth: str, guess: str) -> int:
    """Fewest words to replace, add or remove to turn ``guess`` into ``truth``."""
    expected, actual = words(truth), words(guess)
    row = list(range(len(actual) + 1))
    for i, word in enumerate(expected, 1):
        previous, row[0] = row[0], i
        for j, other in enumerate(actual, 1):
            previous, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, previous + (word != other))
    return row[-1]


def read_pcm(path: Path) -> bytes:
    with wave.open(str(path), "rb") as audio:
        return audio.readframes(audio.getnframes())


def transcribe_all(model: str, samples: List[dict]) -> Dict[str, dict]:
    """Every recording through one speech model, which is freed again before the next one loads."""
    from src.engine.transcription import get_transcriber, release_other_local_models

    transcriber = get_transcriber("local", model)
    release_other_local_models(keep=model)
    transcriber._get_model()  # load it outside the timing
    results = {}
    for sample in samples:
        started = time.perf_counter()
        text = asyncio.run(transcriber.transcribe(read_pcm(sample["path"]), language=sample.get("language", "en")))
        results[sample["audio"]] = {"text": text, "seconds": time.perf_counter() - started}
    return results


async def clean_all(cleanup: str, texts: Dict[str, str]) -> Dict[str, dict]:
    from src.config import settings
    from src.engine import formatter as formatter_module
    from src.engine import local_llm

    if cleanup == "rules":
        formatter = formatter_module.FlowFormatter(mode="rules")
    else:
        settings.POSTPROCESS_LLM_TIMEOUT = 120.0  # judge the text; the first request also loads the model
        base_url = settings.BRAINITO_URL.rstrip("/")
        token = local_llm.brainito_token()
        if not await local_llm.model_allowed(f"{base_url}/ollama", cleanup, {"Authorization": f"Bearer {token}"}):
            raise SystemExit(f"{cleanup} may not be used commercially.")
        formatter = formatter_module.FlowFormatter(mode="local_llm")

        async def target() -> local_llm.LocalLLMTarget:
            return local_llm.LocalLLMTarget("brainito", f"{base_url}/v1", token, cleanup)

        formatter_module.resolve_local_target = target
        await formatter.format_transcript("hello there")  # load it outside the timing
    results = {}
    for key, text in texts.items():
        started = time.perf_counter()
        cleaned = await formatter.format_transcript(text)
        results[key] = {"text": cleaned, "by": formatter.last_method, "seconds": time.perf_counter() - started}
    return results


def summary_row(name: str, results: Dict[str, dict], truths: Dict[str, str]) -> str:
    errors = sum(word_errors(truths[key], result["text"]) for key, result in results.items())
    total = sum(len(words(truths[key])) for key in results) or 1
    exact = sum(word_errors(truths[key], result["text"]) == 0 for key, result in results.items())
    seconds = sum(result["seconds"] for result in results.values()) / (len(results) or 1)
    return f"| {name} | {100 * errors / total:.0f}% | {exact} of {len(results)} | {seconds:.1f} s |"


def main(argv: Optional[List[str]] = None) -> int:
    from clients.hud.config import SETTINGS_FILE
    from clients.hud.samples import SAMPLES_DIR
    from src.engine import model_loader

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--folder", type=Path, default=SAMPLES_DIR)
    parser.add_argument("--models", default="", help="speech models, comma separated; default: the downloaded ones")
    parser.add_argument("--reference", default="", help="stronger speech model for recordings without a correction")
    parser.add_argument("--cleanup", default="rules", help="'rules' and/or SyntheticBrain model names")
    args = parser.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8")

    if SETTINGS_FILE.exists():
        model_loader.set_models_dir(json.loads(SETTINGS_FILE.read_text(encoding="utf-8")).get("models_dir") or None)
    samples = []
    for file in sorted(args.folder.glob("rec-*.json")):
        sample = json.loads(file.read_text(encoding="utf-8"))
        samples.append({**sample, "path": args.folder / sample["audio"]})
    if not samples:
        print(f"No recordings in {args.folder}. Turn on Settings > Tests in the HUD and dictate first.")
        return 1

    models = [m for m in args.models.split(",") if m] or [
        m for m in ("tiny.en", "base.en", "small.en", "tiny", "base", "small") if model_loader.is_model_cached_locally(m)
    ]
    uncorrected = [sample for sample in samples if not sample.get("correct_text")]
    reference = transcribe_all(args.reference, uncorrected) if args.reference and uncorrected else {}
    truths = {
        sample["audio"]: sample.get("correct_text") or reference.get(sample["audio"], {}).get("text", "")
        for sample in samples
    }
    scored = [sample for sample in samples if truths[sample["audio"]]]

    head = "| {} | words wrong | perfect | average time |\n| :--- | ---: | ---: | ---: |"
    lines = [f"# Yapper on {len(samples)} real recordings", ""]
    if len(scored) < len(samples):
        lines += [f"{len(samples) - len(scored)} without a correction are not scored; use --reference.", ""]
    speech = {model: transcribe_all(model, samples) for model in models}
    lines += [head.format("Speech model")]
    lines += [summary_row(m, {s["audio"]: r[s["audio"]] for s in scored}, truths) for m, r in speech.items()]
    lines += [summary_row("as typed at the time", {
        s["audio"]: {"text": s["typed"], "seconds": s.get("duration_ms", 0) / 1000} for s in scored}, truths)]

    heard = {s["audio"]: s.get("heard") or s["typed"] for s in samples}
    cleaned = {c: asyncio.run(clean_all(c, heard)) for c in args.cleanup.split(",") if c}
    lines += ["", head.format("Cleanup of what was heard")]
    lines += [summary_row(c, {s["audio"]: r[s["audio"]] for s in scored}, truths) for c, r in cleaned.items()]
    lines += ["", "Cleanup is meant to change some words, so read its texts below rather than trusting the number."]

    for sample in samples:
        key = sample["audio"]
        mark = "" if sample.get("correct_text") else " (ref)" if truths[key] else ""
        lines += ["", f"## {key}", f"- truth{mark}: {truths[key] or '(none)'}"]
        lines += [f"- heard by {model}: {results[key]['text']}" for model, results in speech.items()]
        lines += [f"- typed then ({sample.get('cleaned_by') or 'unknown'}): {sample['typed']}"]
        lines += [f"- cleaned by {r[key]['by'] or c}: {r[key]['text']}" for c, r in cleaned.items()]
    report = "\n".join(lines) + "\n"
    target = args.folder / "report.md"
    target.write_text(report, encoding="utf-8")
    print(report + f"\nSaved to {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
