"""Draws the app icons as PNGs with nothing but the standard library (§12 phase 7).

Rendered at 4x and box-filtered down, which is enough anti-aliasing for a flat two-colour
mark. Run from the repo root: ``uv run python tools/make_icons.py``.
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "src" / "carhelper" / "static" / "icons"
ACCENT = (255, 209, 102)  # #ffd166, the theme colour
INK = (22, 23, 15)  # #16170f
WHITE = (255, 255, 255)
SCALE = 4


def png(width: int, height: int, rows: list[list[tuple[int, int, int, int]]]) -> bytes:
    raw = b"".join(b"\x00" + b"".join(bytes(pixel) for pixel in row) for row in rows)

    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        crc = struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
        return struct.pack(">I", len(data)) + body + crc

    header = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )


def rounded_rect(x: float, y: float, w: float, h: float, r: float):
    def inside(px: float, py: float) -> bool:
        left, top, right, bottom = x, y, x + w, y + h
        if px < left or px > right or py < top or py > bottom:
            return False
        # clamp to the inner rectangle; distance to the nearest corner decides
        cx = min(max(px, left + r), right - r)
        cy = min(max(py, top + r), bottom - r)
        return (px - cx) ** 2 + (py - cy) ** 2 <= r * r or (
            left + r <= px <= right - r or top + r <= py <= bottom - r
        )

    return inside


def circle(cx: float, cy: float, r: float):
    return lambda px, py: (px - cx) ** 2 + (py - cy) ** 2 <= r * r


def render(size: int, *, maskable: bool = False, background=ACCENT, ink=INK) -> bytes:
    big = size * SCALE
    pad = 0.20 if maskable else 0.10  # maskable icons keep the glyph inside the safe zone
    left, right = pad + 0.04, 0.96 - pad
    width = right - left

    # the car: body, cabin, two wheels — all in 0..1 space, like the pixels are
    body = rounded_rect(left, 0.44, width, 0.24, 0.06)
    roof = rounded_rect(left + 0.12, 0.28, width - 0.24, 0.22, 0.07)
    wheel_l = circle(left + 0.14, 0.70, 0.075)
    wheel_r = circle(right - 0.14, 0.70, 0.075)
    window = rounded_rect(left + 0.17, 0.33, width - 0.34, 0.12, 0.04)

    rows: list[list[tuple[int, int, int, int]]] = []
    for y in range(big):
        row: list[tuple[int, int, int, int]] = []
        for x in range(big):
            px, py = x / big, y / big
            colour = background if rounded_rect(0.02, 0.02, 0.96, 0.96, 0.20)(px, py) else None
            if colour is not None:
                if wheel_l(px, py) or wheel_r(px, py):
                    colour = ink
                elif window(px, py):
                    colour = background
                elif body(px, py) or roof(px, py):
                    colour = ink
            row.append((*colour, 255) if colour else (0, 0, 0, 0))
        rows.append(row)

    return downsample(rows, big // size, size)


def render_badge(size: int = 96) -> bytes:
    """A white-on-transparent car for Android's notification badge."""
    big = size * SCALE
    body = rounded_rect(0.14, 0.44, 0.72, 0.24, 0.06)
    roof = rounded_rect(0.28, 0.28, 0.44, 0.22, 0.07)
    wheel_l = circle(0.26, 0.70, 0.07)
    wheel_r = circle(0.74, 0.70, 0.07)

    rows = []
    for y in range(big):
        row = []
        for x in range(big):
            px, py = x / big, y / big
            hit = body(px, py) or roof(px, py) or wheel_l(px, py) or wheel_r(px, py)
            row.append((*WHITE, 255) if hit else (0, 0, 0, 0))
        rows.append(row)
    return downsample(rows, big // size, size)


def downsample(rows: list[list[tuple[int, int, int, int]]], factor: int, size: int):
    out = []
    for y in range(size):
        line = []
        for x in range(size):
            r = g = b = a = 0
            for dy in range(factor):
                for dx in range(factor):
                    pr, pg, pb, pa = rows[y * factor + dy][x * factor + dx]
                    weight = pa / 255
                    r += pr * weight
                    g += pg * weight
                    b += pb * weight
                    a += pa
            count = factor * factor
            alpha = a // count
            if alpha == 0:
                line.append((0, 0, 0, 0))
                continue
            total_weight = a / 255
            line.append(
                (
                    round(r / total_weight),
                    round(g / total_weight),
                    round(b / total_weight),
                    alpha,
                )
            )
        out.append(line)
    return png(size, size, out)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "icon-192.png").write_bytes(render(192))
    (OUT / "icon-512.png").write_bytes(render(512))
    (OUT / "icon-maskable-512.png").write_bytes(render(512, maskable=True))
    (OUT / "badge.png").write_bytes(render_badge(96))
    print("wrote", *(path.name for path in sorted(OUT.glob("*.png"))))


if __name__ == "__main__":
    main()
