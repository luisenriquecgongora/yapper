"""Opening folders and the Brainito desktop app from the HUD."""

import os
import subprocess
import sys
from pathlib import Path
from typing import List, Optional

BRAINITO_EXE = "brainito-desktop.exe"


def open_path(path: Path) -> None:
    """Open a folder or start an app the way a double-click would."""
    if sys.platform == "win32":
        os.startfile(str(path), cwd=str(path.parent if path.is_file() else path))  # noqa: S606
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(path)])


def _brainito_candidates() -> List[Path]:
    if sys.platform == "darwin":
        return [Path("/Applications/Brainito.app"), Path.home() / "Applications" / "Brainito.app"]
    candidates = []
    for variable in ("LOCALAPPDATA", "PROGRAMFILES"):
        if os.environ.get(variable):
            candidates.append(Path(os.environ[variable]) / "Brainito" / BRAINITO_EXE)
    # Source checkouts side by side: <parent>/yapper and <parent>/brainito
    workspace = Path(__file__).resolve().parents[3]
    candidates.append(workspace / "brainito" / "apps" / "desktop" / "src-tauri" / "target" / "release" / BRAINITO_EXE)
    return candidates


def find_brainito(saved: str = "") -> Optional[Path]:
    """The Brainito app: the one the user located before, else the usual places; None if not found."""
    for path in ([Path(saved)] if saved else []) + _brainito_candidates():
        if path.exists():
            return path
    return None
