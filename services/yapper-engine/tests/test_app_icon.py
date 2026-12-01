"""Tests for Yapper's pixelated big-mouth application icon assets and wiring."""

from __future__ import annotations

import importlib.util
import struct
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_generated_icon_files_match_generator_deterministically():
    gen = _load_module("generate_app_icon", REPO_ROOT / "scripts" / "generate_app_icon.py")
    assert gen.grid_dimensions() == (16, 16)

    clients_assets = REPO_ROOT / "clients" / "assets"
    showcase_public = REPO_ROOT / "apps" / "showcase" / "public"

    expected_svg = gen.encode_svg().encode("utf-8")
    expected_png_256 = gen.encode_png(256)
    expected_png_180 = gen.encode_png(180)
    expected_ico = gen.encode_ico()
    expected_icns = gen.encode_icns()

    assert (clients_assets / "yapper.svg").read_bytes() == expected_svg
    assert (clients_assets / "yapper.png").read_bytes() == expected_png_256
    assert (clients_assets / "yapper.ico").read_bytes() == expected_ico
    assert (clients_assets / "yapper.icns").read_bytes() == expected_icns

    assert (showcase_public / "favicon.svg").read_bytes() == expected_svg
    assert (showcase_public / "favicon.ico").read_bytes() == expected_ico
    assert (showcase_public / "apple-touch-icon.png").read_bytes() == expected_png_180


def test_png_ico_icns_and_svg_headers_are_valid():
    clients_assets = REPO_ROOT / "clients" / "assets"
    showcase_public = REPO_ROOT / "apps" / "showcase" / "public"

    # Verify 256x256 RGBA PNG header
    png_data = (clients_assets / "yapper.png").read_bytes()
    assert png_data[:8] == b"\x89PNG\r\n\x1a\n"
    width, height, bit_depth, color_type = struct.unpack(">IIBB", png_data[16:26])
    assert (width, height, bit_depth, color_type) == (256, 256, 8, 6)

    # Verify 180x180 Apple touch icon PNG header
    touch_data = (showcase_public / "apple-touch-icon.png").read_bytes()
    t_w, t_h, t_depth, t_color = struct.unpack(">IIBB", touch_data[16:26])
    assert (t_w, t_h, t_depth, t_color) == (180, 180, 8, 6)

    # Verify multi-size Windows ICO container (7 sizes: 16..256)
    ico_data = (clients_assets / "yapper.ico").read_bytes()
    reserved, ico_type, count = struct.unpack("<HHH", ico_data[:6])
    assert (reserved, ico_type, count) == (0, 1, 7)
    seen_dims = []
    for i in range(count):
        entry = ico_data[6 + i * 16 : 6 + (i + 1) * 16]
        dim_w, dim_h, _pal, _res, _planes, bpp, size_bytes, offset = struct.unpack("<BBBBHHII", entry)
        assert bpp == 32
        assert dim_w == dim_h
        seen_dims.append(256 if dim_w == 0 else dim_w)
        frame = ico_data[offset : offset + size_bytes]
        if dim_w == 0:
            assert frame[:8] == b"\x89PNG\r\n\x1a\n"
        else:
            dib_size, dib_w, dib_h, dib_planes, dib_bpp = struct.unpack("<IIIHH", frame[:16])
            assert (dib_size, dib_w, dib_h, dib_planes, dib_bpp) == (40, dim_w, dim_w * 2, 1, 32)
        assert size_bytes > 0
    assert seen_dims == [16, 24, 32, 48, 64, 128, 256]

    # Verify macOS ICNS container
    icns_data = (clients_assets / "yapper.icns").read_bytes()
    assert icns_data[:4] == b"icns"
    total_len = struct.unpack(">I", icns_data[4:8])[0]
    assert total_len == len(icns_data)
    cursor = 8
    ostypes = []
    while cursor < total_len:
        ostype = icns_data[cursor : cursor + 4]
        chunk_len = struct.unpack(">I", icns_data[cursor + 4 : cursor + 8])[0]
        assert icns_data[cursor + 8 : cursor + 16] == b"\x89PNG\r\n\x1a\n"
        ostypes.append(ostype)
        cursor += chunk_len
    assert ostypes == [b"icp4", b"icp5", b"icp6", b"ic07", b"ic08", b"ic09"]

    # Verify crisp pixel-art SVG
    svg_text = (clients_assets / "yapper.svg").read_text(encoding="utf-8")
    assert 'viewBox="0 0 16 16"' in svg_text
    assert 'shape-rendering="crispEdges"' in svg_text
    assert "#E34A3B" in svg_text  # vermilion lips
    assert "#FF6B8B" in svg_text  # pink tongue
    assert "#FFFBF5" in svg_text  # white teeth


def test_hud_asset_path_resolution_dev_and_meipass(tmp_path, monkeypatch):
    hud_config = _load_module("hud_config_test", REPO_ROOT / "clients" / "hud" / "config.py")

    # Dev mode resolves directly to clients/assets/
    ico_dev = hud_config.get_asset_path("yapper.ico")
    png_dev = hud_config.get_asset_path("yapper.png")
    assert ico_dev.is_file()
    assert png_dev.is_file()

    # PyInstaller frozen bundle resolves via sys._MEIPASS/assets/
    bundle_assets = tmp_path / "assets"
    bundle_assets.mkdir()
    bundled_ico = bundle_assets / "yapper.ico"
    bundled_ico.write_bytes(b"ico-stub")

    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    assert hud_config.get_asset_path("yapper.ico") == bundled_ico


def test_showcase_index_and_release_builder_wire_app_icon():
    index_html = (REPO_ROOT / "apps" / "showcase" / "index.html").read_text(encoding="utf-8")
    assert 'href="/favicon.svg"' in index_html
    assert 'href="/favicon.ico"' in index_html
    assert 'href="/apple-touch-icon.png"' in index_html

    win_builder = (REPO_ROOT / "scripts" / "build_windows_release.py").read_text(encoding="utf-8")
    assert '"--icon"' in win_builder
    assert "yapper.ico" in win_builder
    assert '"--add-data"' in win_builder
