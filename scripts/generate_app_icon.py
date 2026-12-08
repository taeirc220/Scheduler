"""Regenerates windows/scheduler.ico: the desktop-shortcut icon for the instructor's launcher
(see windows/setup_scheduler.ps1). Pure stdlib (struct + zlib) on purpose -- Pillow isn't a
project dependency and this runs once, not as part of the app -- drawing a simple steering-wheel
pictogram (car silhouette would need far more pixels to read at 16x16) in the UI's own blue.
Run with: python scripts/generate_app_icon.py
"""

import struct
import zlib
from pathlib import Path

_BLUE = (37, 99, 235, 255)  # tailwind-ish "blue-600", matches the frontend's accent color
_WHITE = (255, 255, 255, 255)
_TRANSPARENT = (0, 0, 0, 0)


def _wheel_pixel(x: int, y: int, size: int) -> tuple[int, int, int, int]:
    cx = cy = (size - 1) / 2
    r = size * 0.47
    dx, dy = x - cx, y - cy
    dist = (dx * dx + dy * dy) ** 0.5
    if dist > r:
        return _TRANSPARENT
    if dist > r - max(1.0, size * 0.09):
        return _WHITE  # outer rim
    hub_r = size * 0.14
    if dist < hub_r:
        return _WHITE  # hub
    # three spokes at 90/210/330 degrees
    import math

    angle = math.degrees(math.atan2(dy, dx)) % 180
    spoke_half_width = max(1.0, size * 0.07)
    for base in (0, 60, 120):
        # spoke thickness measured perpendicular to the spoke's own axis
        if abs(((angle - base + 90) % 180) - 90) < 90 and dist >= hub_r:
            perp = dist * abs(math.sin(math.radians(angle - base)))
            if perp < spoke_half_width:
                return _WHITE
    return _BLUE


def _render(size: int) -> bytes:
    rows = []
    for y in range(size):
        row = bytearray([0])  # filter type 0 (none)
        for x in range(size):
            row.extend(_wheel_pixel(x, y, size))
        rows.append(bytes(row))
    return b"".join(rows)


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))


def _png_bytes(size: int) -> bytes:
    raw = _render(size)
    header = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)  # 8-bit RGBA, no interlace
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", header)
        + _png_chunk(b"IDAT", zlib.compress(raw, 9))
        + _png_chunk(b"IEND", b"")
    )


def _ico_bytes(sizes: list[int]) -> bytes:
    images = [_png_bytes(size) for size in sizes]
    header = struct.pack("<HHH", 0, 1, len(images))
    entries = []
    offset = 6 + 16 * len(images)
    for size, png in zip(sizes, images, strict=True):
        width_byte = 0 if size >= 256 else size
        entries.append(
            struct.pack(
                "<BBBBHHII", width_byte, width_byte, 0, 0, 1, 32, len(png), offset,
            )
        )
        offset += len(png)
    return header + b"".join(entries) + b"".join(images)


def main() -> None:
    out = Path(__file__).resolve().parents[1] / "windows" / "scheduler.ico"
    out.parent.mkdir(exist_ok=True)
    out.write_bytes(_ico_bytes([16, 32, 48, 256]))
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
