"""Release artifacts must support cleanup without a source checkout or running engine."""

import importlib.util
import re
import subprocess
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[3]
HUD_CONFIG = ROOT / "clients" / "hud" / "config.py"


def load_builder(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_windows_bundle_includes_engine_and_local_inference(monkeypatch, tmp_path):
    builder = load_builder("build_windows_release")
    monkeypatch.setattr(builder, "DIST_DIR", tmp_path)
    captured = []

    def compile_stub(command, **kwargs):
        captured.extend(command)
        (tmp_path / "Yapper" / "_internal").mkdir(parents=True)
        (tmp_path / "Yapper" / "Yapper.exe").write_bytes(b"mock executable")
        (tmp_path / "Yapper" / "_internal" / "python311.dll").write_bytes(b"mock library")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "run", compile_stub)
    archive = builder.build_release(re.search(r'^VERSION = "(.+)"$', HUD_CONFIG.read_text(encoding="utf-8"), re.M)[1])
    assert captured[captured.index("--paths") + 1] == str(ROOT / "services" / "yapper-engine")
    assert "--onedir" in captured and "--onefile" not in captured  # one file unpacks on every launch
    assert "src.engine.cleanup" in captured
    collections = [captured[i + 1] for i, flag in enumerate(captured) if flag == "--collect-all"]
    assert {"faster_whisper", "ctranslate2"} <= set(collections)
    with zipfile.ZipFile(archive) as release:
        assert release.read("Yapper/Yapper.exe") == b"mock executable"
        assert release.read("Yapper/_internal/python311.dll") == b"mock library"


def test_build_stops_when_the_app_would_show_another_version(monkeypatch, tmp_path):
    builder = load_builder("build_windows_release")
    monkeypatch.setattr(builder, "DIST_DIR", tmp_path)
    with pytest.raises(SystemExit, match="VERSION"):
        builder.build_release("0.0.1")


def test_macos_archive_carries_engine_and_installable_requirements(monkeypatch, tmp_path):
    builder = load_builder("build_macos_release")
    root = tmp_path / "source"
    clients = root / "clients"
    engine = root / "services" / "yapper-engine"
    (clients / "hud").mkdir(parents=True)
    (engine / "src" / "engine").mkdir(parents=True)
    (clients / "requirements.txt").write_text("requests\n")
    (engine / "requirements.txt").write_text("openai\n")
    (engine / "src" / "engine" / "cleanup.py").write_text("# fixture\n")
    monkeypatch.setattr(builder, "ROOT_DIR", root)
    monkeypatch.setattr(builder, "DIST_DIR", tmp_path / "dist")
    archive = builder.build_macos_release("1.0.4")
    with zipfile.ZipFile(archive) as release:
        assert "clients/requirements.txt" in release.namelist()
        assert "services/yapper-engine/src/engine/cleanup.py" in release.namelist()
        assert "services/yapper-engine/requirements.txt" in release.namelist()
        launcher = release.read("Yapper.command").decode()
        assert "set -e" in launcher
        assert "import sounddevice, pynput, requests, numpy, faster_whisper, openai" in launcher
        assert "-r clients/requirements.txt -r services/yapper-engine/requirements.txt" in launcher


def test_hud_requirements_allow_the_python_of_the_release_build():
    """numpy 2.5 dropped Python 3.11, so a higher minimum makes the release and Macs with 3.11 fail to install."""
    workflow = (ROOT / ".github" / "workflows" / "release-desktop.yml").read_text(encoding="utf-8")
    requirements = (ROOT / "clients" / "requirements.txt").read_text(encoding="utf-8")
    minimum = next(line for line in requirements.splitlines() if line.startswith("numpy>=")).split(">=")[1]
    if "python-version: '3.11'" in workflow:
        assert tuple(int(part) for part in minimum.split(".")[:2]) < (2, 5)
