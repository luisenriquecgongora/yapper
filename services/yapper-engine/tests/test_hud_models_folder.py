"""Choosing where speech models are saved, and opening SyntheticBrain, from the HUD settings."""

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from clients.hud import apps, ui  # noqa: E402
from clients.hud import models as hud_models  # noqa: E402
from src.engine import model_loader  # noqa: E402


def add_model(root, name):
    (root / name).mkdir(parents=True)
    for file in model_loader.MODEL_FILES:
        (root / name / file).write_bytes(b"x" * 200)


@pytest.fixture
def default_dir(monkeypatch, tmp_path):
    folder = tmp_path / "default"
    monkeypatch.setattr(model_loader, "DEFAULT_CACHE_DIR", folder)
    monkeypatch.setattr(model_loader, "LOCAL_CACHE_DIR", folder)
    monkeypatch.setattr(model_loader, "_OTHER_DIRS", [])
    return folder


def test_new_downloads_use_the_folder_and_old_models_are_still_found(default_dir, tmp_path):
    add_model(default_dir, "tiny.en")
    chosen = tmp_path / "big drive"
    hud_models.use_models_dir(str(chosen))
    assert hud_models.models_dir() == chosen
    assert model_loader.get_local_model_dir("base.en") == chosen / "base.en"
    assert model_loader.ensure_model_ready("tiny.en") == str(default_dir / "tiny.en")
    assert not model_loader.is_model_cached_locally("base.en")
    add_model(chosen, "base.en")
    assert model_loader.is_model_cached_locally("base.en")

    hud_models.use_models_dir(None)
    assert hud_models.models_dir() == default_dir


def make_hud():
    hud = object.__new__(ui.YapperDesktopHUD)
    hud.downloading_models = {}
    hud.models_folder = ""
    hud.brainito_app = ""
    for name in ("models_dir_label", "brainito_label", "_save_settings", "_refresh_all_model_cards", "root"):
        setattr(hud, name, MagicMock())
    return hud


def test_unusable_folder_is_refused_and_the_old_one_kept(default_dir, tmp_path):
    blocked = tmp_path / "file"
    blocked.write_text("not a folder")
    hud = make_hud()
    hud._set_models_folder(str(blocked))
    assert hud.models_folder == ""
    assert hud_models.models_dir() == default_dir
    hud._save_settings.assert_not_called()
    assert "cannot write" in hud.models_dir_label.config.call_args.kwargs["text"]


def test_folder_cannot_change_during_a_download(default_dir, tmp_path):
    hud = make_hud()
    hud.downloading_models = {"small.en": "10%"}
    hud._set_models_folder(str(tmp_path / "other"))
    assert hud_models.models_dir() == default_dir


def test_open_brainito_starts_it_or_asks_once_where_it_is(monkeypatch, tmp_path):
    opened = []
    monkeypatch.setattr(ui, "open_path", opened.append)
    monkeypatch.setattr(apps, "_brainito_candidates", lambda: [])
    app = tmp_path / apps.BRAINITO_EXE
    app.write_bytes(b"")
    ask = MagicMock(return_value=str(app))
    monkeypatch.setattr(ui, "filedialog", SimpleNamespace(askopenfilename=ask))
    hud = make_hud()
    hud._open_brainito()
    hud._open_brainito()
    assert opened == [app, app]
    ask.assert_called_once()
    assert hud.brainito_app == str(app)


def test_finds_the_renamed_app_before_an_old_brainito_install(monkeypatch, tmp_path):
    monkeypatch.setattr(apps.sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.delenv("PROGRAMFILES", raising=False)
    old, new = (tmp_path / name / apps.BRAINITO_EXE for name in ("Brainito", "SyntheticBrain"))
    old.parent.mkdir()
    old.write_bytes(b"")
    assert apps.find_brainito() == old
    new.parent.mkdir()
    new.write_bytes(b"")
    assert apps.find_brainito() == new
