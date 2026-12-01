"""Deterministic pixel-art application icon generator for Yapper.

Generates Yapper's pixelated big open mouth with tongue emoji icon across all
desktop and web formats using Python's standard library only (zero Pillow/PIL
dependency):
  - clients/assets/yapper.svg
  - clients/assets/yapper.png (256x256, crisp nearest-neighbor)
  - clients/assets/yapper.ico (16, 24, 32, 48, 64, 128, 256 multi-size)
  - clients/assets/yapper.icns (macOS icon container: 16, 32, 64, 128, 256, 512)
  - apps/showcase/public/favicon.svg
  - apps/showcase/public/favicon.ico
  - apps/showcase/public/apple-touch-icon.png (180x180)

Usage:
    python scripts/generate_app_icon.py
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
CLIENTS_ASSETS_DIR = ROOT_DIR / "clients" / "assets"
SHOWCASE_PUBLIC_DIR = ROOT_DIR / "apps" / "showcase" / "public"

# 16x16 pixel-art grid: expressive big open mouth with tongue sticking out.
# Divides cleanly into standard OS icon sizes (16, 32, 48, 64, 128, 256, 512)
# so every pixel block stays razor-sharp without sub-pixel distortion.
ICON_GRID: tuple[str, ...] = (
    "................",
    "...KKKK..KKKK...",
    "..KHHHRKKRHRRK..",
    ".KRRRRRRRRRRRRK.",
    "KRRrWWWWWWWWrRRK",
    "KrDDwWWWWWWwDDrK",
    "KrDDDDDDDDDDDDrK",
    "KrDDDTTTTTTDDDrK",
    ".KRrKTTTTTTKrRK.",
    "..KKTTpgtTTtKK..",
    "...KTTpgtTTtK...",
    "...KTTTgtTTtK...",
    "...KTTTgtTTtK...",
    "....KTTttTtK....",
    ".....KttttK.....",
    "......KKKK......",
)

# Color palette (RGBA tuples + hex strings) harmonized with Yapper's warm
# vermilion & walnut-ink theme while reading immediately as an open-mouth
# tongue emoji on both light and dark OS surfaces.
PALETTE: dict[str, tuple[int, int, int, int]] = {
    ".": (0, 0, 0, 0),            # Transparent background
    "K": (37, 28, 23, 255),       # #251C17 Deep walnut-ink pixel outline
    "R": (227, 74, 59, 255),      # #E34A3B Vibrant vermilion lips
    "r": (176, 42, 30, 255),      # #B02A1E Shaded lower/corner lip crimson
    "H": (255, 136, 120, 255),    # #FF8878 Glossy upper lip highlight
    "D": (54, 15, 20, 255),       # #360F14 Deep open mouth cavity
    "W": (255, 251, 245, 255),    # #FFFBF5 Warm cotton-paper white teeth
    "w": (232, 220, 208, 255),    # #E8DCD0 Soft warm teeth edge shading
    "T": (255, 107, 139, 255),    # #FF6B8B Juicy emoji pink tongue
    "t": (224, 68, 107, 255),     # #E0446B Deeper rose tongue shading
    "g": (179, 39, 77, 255),      # #B3274D Center tongue groove crease
    "p": (255, 184, 202, 255),    # #FFB8CA Playful glossy tongue highlight
}


def grid_dimensions() -> tuple[int, int]:
    """Validate and return (width, height) of ICON_GRID."""
    height = len(ICON_GRID)
    width = len(ICON_GRID[0])
    for idx, row in enumerate(ICON_GRID):
        if len(row) != width:
            raise ValueError(f"Row {idx} has length {len(row)}, expected {width}")
        for ch in row:
            if ch not in PALETTE:
                raise ValueError(f"Unknown palette token {ch!r} in row {idx}")
    return width, height


def render_rgba(size: int) -> bytes:
    """Render ICON_GRID to an RGBA byte buffer of size x size via nearest-neighbor."""
    grid_w, grid_h = grid_dimensions()
    rows: list[bytes] = []
    for y in range(size):
        gy = (y * grid_h) // size
        row_str = ICON_GRID[gy]
        row_bytes = bytearray(size * 4)
        for x in range(size):
            gx = (x * grid_w) // size
            r, g, b, a = PALETTE[row_str[gx]]
            offset = x * 4
            row_bytes[offset] = r
            row_bytes[offset + 1] = g
            row_bytes[offset + 2] = b
            row_bytes[offset + 3] = a
        rows.append(bytes(row_bytes))
    return b"".join(rows)


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def encode_png(size: int) -> bytes:
    """Encode ICON_GRID as an RGBA PNG at `size` x `size` pixels."""
    rgba = render_rgba(size)
    stride = size * 4
    scanlines = bytearray()
    for y in range(size):
        scanlines.append(0)  # Filter type 0 (None)
        scanlines.extend(rgba[y * stride : (y + 1) * stride])

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(scanlines), level=9)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def _encode_ico_dib(size: int) -> bytes:
    """Encode a 32-bit BGRA BMP/DIB frame with 1-bit AND mask for Windows ICO."""
    rgba = render_rgba(size)
    stride = size * 4

    # XOR bitmap: bottom-up 32-bit BGRA rows
    xor_rows = bytearray()
    for y in range(size - 1, -1, -1):
        row = rgba[y * stride : (y + 1) * stride]
        for x in range(0, stride, 4):
            r, g, b, a = row[x], row[x + 1], row[x + 2], row[x + 3]
            xor_rows.extend((b, g, r, a))

    # AND mask: bottom-up 1-bit rows padded to 4-byte boundary (1 = transparent)
    and_row_bytes = ((size + 31) // 32) * 4
    and_rows = bytearray()
    for y in range(size - 1, -1, -1):
        row = rgba[y * stride : (y + 1) * stride]
        mask_row = bytearray(and_row_bytes)
        for x in range(size):
            alpha = row[x * 4 + 3]
            if alpha == 0:
                mask_row[x // 8] |= 1 << (7 - (x % 8))
        and_rows.extend(mask_row)

    image_size = len(xor_rows) + len(and_rows)
    header = struct.pack(
        "<IIIHHIIIIII",
        40,              # biSize (BITMAPINFOHEADER)
        size,            # biWidth
        size * 2,        # biHeight (XOR + AND)
        1,               # biPlanes
        32,              # biBitCount
        0,               # biCompression (BI_RGB)
        image_size,      # biSizeImage
        0,               # biXPelsPerMeter
        0,               # biYPelsPerMeter
        0,               # biClrUsed
        0,               # biClrImportant
    )
    return header + bytes(xor_rows) + bytes(and_rows)


def encode_ico(sizes: tuple[int, ...] = (16, 24, 32, 48, 64, 128, 256)) -> bytes:
    """Encode a multi-resolution Windows ICO container.

    Uses standard 32-bit BGRA DIB/BMP frames for sizes < 256 (maximum
    compatibility with Windows Explorer, .lnk shortcuts, PyInstaller, and
    Tkinter iconbitmap) and PNG encoding for 256x256.
    """
    frames = [(s, encode_png(s) if s >= 256 else _encode_ico_dib(s)) for s in sizes]
    header = struct.pack("<HHH", 0, 1, len(frames))
    directory = bytearray()
    payload = bytearray()
    offset = 6 + 16 * len(frames)

    for size, frame_bytes in frames:
        dim = 0 if size >= 256 else size
        directory.extend(
            struct.pack(
                "<BBBBHHII",
                dim,
                dim,
                0,
                0,
                1,
                32,
                len(frame_bytes),
                offset,
            )
        )
        payload.extend(frame_bytes)
        offset += len(frame_bytes)

    return header + bytes(directory) + bytes(payload)


def encode_icns() -> bytes:
    """Encode a macOS ICNS container with PNG-backed standard icon types."""
    # Standard PNG-based macOS ICNS chunk types:
    # icp4=16, icp5=32, icp6=64, ic07=128, ic08=256, ic09=512
    specs: tuple[tuple[bytes, int], ...] = (
        (b"icp4", 16),
        (b"icp5", 32),
        (b"icp6", 64),
        (b"ic07", 128),
        (b"ic08", 256),
        (b"ic09", 512),
    )
    body = bytearray()
    for ostype, size in specs:
        png_bytes = encode_png(size)
        body.extend(ostype + struct.pack(">I", 8 + len(png_bytes)) + png_bytes)

    total_len = 8 + len(body)
    return b"icns" + struct.pack(">I", total_len) + bytes(body)


def encode_svg() -> str:
    """Encode ICON_GRID as a crisp pixel-art SVG with run-length merged rects."""
    grid_w, grid_h = grid_dimensions()
    rects: list[str] = []
    for y, row in enumerate(ICON_GRID):
        x = 0
        while x < grid_w:
            ch = row[x]
            if ch == ".":
                x += 1
                continue
            run_end = x + 1
            while run_end < grid_w and row[run_end] == ch:
                run_end += 1
            r, g, b, _ = PALETTE[ch]
            color = f"#{r:02X}{g:02X}{b:02X}"
            w = run_end - x
            rects.append(f'  <rect x="{x}" y="{y}" width="{w}" height="1" fill="{color}"/>')
            x = run_end

    lines = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {grid_w} {grid_h}" shape-rendering="crispEdges">',
        *rects,
        "</svg>",
        "",
    ]
    return "\n".join(lines)


def generate_all_icons() -> list[Path]:
    """Generate and write all desktop and web icon assets."""
    CLIENTS_ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    SHOWCASE_PUBLIC_DIR.mkdir(parents=True, exist_ok=True)

    svg_text = encode_svg()
    png_256 = encode_png(256)
    png_180 = encode_png(180)
    ico_bytes = encode_ico()
    icns_bytes = encode_icns()

    outputs: list[tuple[Path, bytes]] = [
        (CLIENTS_ASSETS_DIR / "yapper.svg", svg_text.encode("utf-8")),
        (CLIENTS_ASSETS_DIR / "yapper.png", png_256),
        (CLIENTS_ASSETS_DIR / "yapper.ico", ico_bytes),
        (CLIENTS_ASSETS_DIR / "yapper.icns", icns_bytes),
        (SHOWCASE_PUBLIC_DIR / "favicon.svg", svg_text.encode("utf-8")),
        (SHOWCASE_PUBLIC_DIR / "favicon.ico", ico_bytes),
        (SHOWCASE_PUBLIC_DIR / "apple-touch-icon.png", png_180),
    ]

    written: list[Path] = []
    for path, content in outputs:
        path.write_bytes(content)
        written.append(path)
    return written


if __name__ == "__main__":
    paths = generate_all_icons()
    for p in paths:
        rel = p.relative_to(ROOT_DIR).as_posix()
        print(f"generated {rel} ({p.stat().st_size} bytes)")
