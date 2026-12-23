"""Automated Windows Release Builder for Yapper Desktop HUD.

Compiles clients/desktop_hud.py into a standalone Windows app folder using PyInstaller,
generates a release ZIP package with launcher, computes SHA-256 checksums,
and outputs version.json manifest for Cloudflare R2 distribution.

Usage:
    python scripts/build_windows_release.py [--version 1.0.0]
"""

import argparse
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s]: %(message)s")
logger = logging.getLogger("release.builder")

ROOT_DIR = Path(__file__).resolve().parent.parent
CLIENT_FILE = ROOT_DIR / "clients" / "desktop_hud.py"
ASSETS_DIR = ROOT_DIR / "clients" / "assets"
ICON_FILE = ASSETS_DIR / "yapper.ico"
DIST_DIR = ROOT_DIR / "dist"
BUILD_DIR = ROOT_DIR / "build"


def compute_sha256(filepath: Path) -> str:
    """Calculate SHA256 hash of a binary file."""
    hasher = hashlib.sha256()
    with open(filepath, "rb") as f:
        while chunk := f.read(1024 * 1024):
            hasher.update(chunk)
    return hasher.hexdigest()


def build_release(version: str = "1.0.0") -> Path:
    logger.info("==================================================================")
    logger.info("🔨 Building Yapper Desktop HUD Release v%s", version)
    logger.info("==================================================================")

    shown = re.search(r'^VERSION = "(.+)"$', (ROOT_DIR / "clients/hud/config.py").read_text(encoding="utf-8"), re.M)
    if shown is None or shown[1] != version:
        raise SystemExit(f"Set VERSION in clients/hud/config.py to {version}: the app shows it to users.")

    DIST_DIR.mkdir(parents=True, exist_ok=True)

    if not ICON_FILE.is_file():
        raise FileNotFoundError(
            f"Application icon not found at {ICON_FILE}. Run scripts/generate_app_icon.py first."
        )

    # 1. PyInstaller command
    pyinstaller_cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconsole",
        # A folder, not --onefile: a single file unpacks its 120+ MB on every launch, which took
        # over a minute before the window appeared.
        "--onedir",
        "--name",
        "Yapper",
        "--paths",
        str(ROOT_DIR / "services" / "yapper-engine"),
        "--icon",
        str(ICON_FILE),
        "--add-data",
        f"{ASSETS_DIR}{os.pathsep}assets",
        "--clean",
        "--collect-all",
        "sounddevice",
        "--collect-all",
        "pynput",
        "--collect-all",
        "faster_whisper",
        "--collect-all",
        "ctranslate2",
        "--hidden-import",
        "src.engine.cleanup",
        "--hidden-import",
        "requests",
        "--hidden-import",
        "numpy",
        "--hidden-import",
        "tkinter",
        "--hidden-import",
        "sqlite3",
        "--hidden-import",
        "psutil",
        str(CLIENT_FILE),
    ]

    logger.info("Executing PyInstaller compile step...")
    res = subprocess.run(pyinstaller_cmd, cwd=str(ROOT_DIR))
    if res.returncode != 0:
        raise RuntimeError(f"PyInstaller build failed with exit code {res.returncode}")

    app_dir = DIST_DIR / "Yapper"
    exe_path = app_dir / "Yapper.exe"
    if not exe_path.exists():
        raise FileNotFoundError(f"Expected binary not found at: {exe_path}")

    app_size_mb = sum(f.stat().st_size for f in app_dir.rglob("*") if f.is_file()) / (1024 * 1024)
    exe_sha256 = compute_sha256(exe_path)
    logger.info("✅ Compiled standalone app folder: %s (%0.2f MB)", app_dir.name, app_size_mb)
    logger.info("SHA256: %s", exe_sha256)

    # 2. Package into versioned release ZIP
    zip_name = f"Yapper-v{version}-windows-x64.zip"
    zip_path = DIST_DIR / zip_name
    logger.info("Packaging into portable archive: %s...", zip_name)

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zipf:
        for file in sorted(app_dir.rglob("*")):
            if file.is_file():
                zipf.write(file, arcname=file.relative_to(DIST_DIR).as_posix())

        # Include README instructions
        readme_content = (
            "==================================================================\n"
            f" 🎙️ YAPPER DESKTOP (v{version})\n"
            "==================================================================\n"
            "HOW TO USE:\n"
            "1. Extract the whole ZIP, then double-click Yapper.exe in the Yapper folder.\n"
            "   Keep Yapper.exe next to its _internal folder; for the desktop, make a shortcut to it.\n"
            "2. The floating paper pill will appear in the top-right corner.\n"
            "3. Click your cursor into ANY app (VS Code, Notion, Slack, Word, Chrome).\n"
            "4. Click the red orb or press Ctrl+Shift+Space to start speaking.\n"
            "5. Click the red orb again or press Ctrl+Shift+Space to stop and automatically paste your text.\n"
            "6. Drag the pill anywhere on your screen.\n"
            "==================================================================\n"
        )
        zipf.writestr("Yapper/README.txt", readme_content)

    zip_size_mb = zip_path.stat().st_size / (1024 * 1024)
    zip_sha256 = compute_sha256(zip_path)
    logger.info("✅ Portable release ZIP created: %s (%0.2f MB)", zip_path.name, zip_size_mb)
    logger.info("SHA256: %s", zip_sha256)

    # 3. Create version.json manifest for auto-updates & Cloudflare R2 hosting
    manifest = {
        "name": "Yapper",
        "version": version,
        "release_date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "platforms": {
            "windows-x64": {
                "binary": "Yapper/Yapper.exe",
                "binary_sha256": exe_sha256,
                "zip": zip_name,
                "zip_sha256": zip_sha256,
                "download_url": f"https://pub-fb9de4da4f48439ebb34b3795d05ab11.r2.dev/yapper/v{version}/{zip_name}",
                "latest_url": "https://pub-fb9de4da4f48439ebb34b3795d05ab11.r2.dev/yapper/latest/Yapper-windows-x64.zip",
            }
        },
        "changelog": f"Release v{version}: The end of the last word is no longer cut off, the history explains how to play and correct dictations, and the settings show the version.",
    }

    manifest_path = DIST_DIR / "version.json"
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)

    logger.info("✅ Created update manifest: %s", manifest_path.name)
    logger.info("==================================================================")
    logger.info("🎉 RELEASE BUILD SUCCESSFUL!")
    logger.info("Artifacts ready in: %s", DIST_DIR)
    logger.info("==================================================================")
    return zip_path


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Build Yapper Desktop Windows release package")
    parser.add_argument("--version", default="1.0.0", help="Release version semver (e.g. 1.0.0)")
    args = parser.parse_args()
    build_release(version=args.version)
