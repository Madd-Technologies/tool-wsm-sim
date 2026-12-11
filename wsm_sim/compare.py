"""Screenshot comparison with nothing beyond the standard library.

Reads and writes 8-bit PNGs, finds the pixels that differ between two images
of the same size (skipping areas to ignore), groups them into regions, and
draws a three-panel picture: the saved screen, the screen now, and what
changed in red.
"""

from __future__ import annotations

import struct
import zlib
from typing import Iterable, Optional

SIGNATURE = b"\x89PNG\r\n\x1a\n"
CELL = 8          # region grid, in comparison pixels (about one point each)
MIN_CELL = 3      # a cell with fewer changed pixels than this is resampling noise
MAX_REGIONS = 12


class ImageError(ValueError):
    """An image this module can't read."""


# ---------- PNG ----------

def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    return b if pb <= pc else c


def _unfilter(raw: bytes, w: int, h: int, bpp: int) -> bytearray:
    stride = w * bpp
    out = bytearray(h * stride)
    prev = bytearray(stride)
    pos = 0
    for y in range(h):
        if pos + 1 + stride > len(raw):
            raise ImageError("the PNG is cut short")
        ft = raw[pos]
        line = bytearray(raw[pos + 1:pos + 1 + stride])
        pos += 1 + stride
        if ft == 1:
            for i in range(bpp, stride):
                line[i] = (line[i] + line[i - bpp]) & 255
        elif ft == 2:
            line = bytearray((a + b) & 255 for a, b in zip(line, prev))
        elif ft == 3:
            for i in range(stride):
                left = line[i - bpp] if i >= bpp else 0
                line[i] = (line[i] + ((left + prev[i]) >> 1)) & 255
        elif ft == 4:
            for i in range(stride):
                if i >= bpp:
                    line[i] = (line[i] + _paeth(line[i - bpp], prev[i], prev[i - bpp])) & 255
                else:
                    line[i] = (line[i] + prev[i]) & 255
        elif ft != 0:
            raise ImageError(f"unknown PNG filter {ft}")
        out[y * stride:(y + 1) * stride] = line
        prev = line
    return out


def decode_png(data: bytes) -> tuple[int, int, bytearray]:
    """An 8-bit, non-interlaced PNG as (width, height, RGB bytes). Alpha is dropped."""
    if data[:8] != SIGNATURE:
        raise ImageError("not a PNG")
    pos, idat, palette = 8, [], b""
    w = h = depth = ctype = interlace = None
    while pos + 8 <= len(data):
        length, kind = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + length]
        pos += 12 + length
        if kind == b"IHDR":
            w, h, depth, ctype, _, _, interlace = struct.unpack(">IIBBBBB", body)
        elif kind == b"PLTE":
            palette = body
        elif kind == b"IDAT":
            idat.append(body)
        elif kind == b"IEND":
            break
    if w is None:
        raise ImageError("the PNG has no header")
    if depth != 8 or interlace:
        raise ImageError(f"only 8-bit, non-interlaced PNGs are supported (this one is {depth}-bit"
                         f"{', interlaced' if interlace else ''})")
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(ctype)
    if channels is None:
        raise ImageError(f"unsupported PNG colour type {ctype}")
    px = _unfilter(zlib.decompress(b"".join(idat)), w, h, channels)
    rgb = bytearray(w * h * 3)
    if ctype == 2:
        rgb = px
    elif ctype == 6:
        rgb[0::3], rgb[1::3], rgb[2::3] = px[0::4], px[1::4], px[2::4]
    elif ctype in (0, 4):
        grey = px[0::channels]
        rgb[0::3] = rgb[1::3] = rgb[2::3] = grey
    else:  # palette
        pal = palette + bytes(768 - len(palette))
        idx = bytes(px)
        rgb[0::3] = idx.translate(pal[0::3])
        rgb[1::3] = idx.translate(pal[1::3])
        rgb[2::3] = idx.translate(pal[2::3])
    return w, h, rgb


def encode_png(w: int, h: int, rgb: bytes) -> bytes:
    stride = w * 3
    raw = b"".join(b"\x00" + bytes(rgb[y * stride:(y + 1) * stride]) for y in range(h))

    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)

    return (SIGNATURE + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


# ---------- comparing ----------

Rect = tuple[int, int, int, int]  # x, y, w, h


def _clip(r: Iterable[float], w: int, h: int) -> Optional[Rect]:
    x, y, rw, rh = (int(round(float(v))) for v in r)
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(w, x + rw), min(h, y + rh)
    return (x0, y0, x1 - x0, y1 - y0) if x1 > x0 and y1 > y0 else None


def diff(a: bytes, b: bytes, w: int, h: int, ignore: Iterable[Iterable[float]] = (), tolerance: int = 32) -> dict:
    """Pixels whose colour differs by more than tolerance (0-255, any channel) outside the ignored rectangles.

    Returns the pixel mask (0 same, 1 changed, 2 ignored), the changed regions and the counts. A changed pixel
    counts only when its grid cell holds a few of them, so resampling specks never fail a check."""
    if len(a) != w * h * 3 or len(b) != w * h * 3:
        raise ImageError("the two images are different sizes")
    mask = bytearray(w * h)
    ignored = 0
    for r in ignore:
        c = _clip(r, w, h)
        if not c:
            continue
        x, y, rw, rh = c
        for yy in range(y, y + rh):
            mask[yy * w + x:yy * w + x + rw] = b"\x02" * rw
    stride = w * 3
    gw, gh = -(-w // CELL), -(-h // CELL)
    cells = [0] * (gw * gh)
    for y in range(h):
        o = y * stride
        if a[o:o + stride] == b[o:o + stride]:
            continue
        row = y * w
        crow = (y // CELL) * gw
        for x in range(w):
            i = o + x * 3
            if mask[row + x] == 2:
                continue
            if (abs(a[i] - b[i]) > tolerance or abs(a[i + 1] - b[i + 1]) > tolerance
                    or abs(a[i + 2] - b[i + 2]) > tolerance):
                mask[row + x] = 1
                cells[crow + x // CELL] += 1
    ignored = mask.count(2)
    hot = [n >= MIN_CELL for n in cells]
    # Clear the specks in cells that didn't make it, so the picture and the count agree.
    changed = 0
    for ci, n in enumerate(cells):
        if not n:
            continue
        if hot[ci]:
            changed += n
            continue
        cx, cy = ci % gw, ci // gw
        for yy in range(cy * CELL, min(h, cy * CELL + CELL)):
            for xx in range(cx * CELL, min(w, cx * CELL + CELL)):
                if mask[yy * w + xx] == 1:
                    mask[yy * w + xx] = 0
    compared = w * h - ignored
    return {"mask": mask, "changed": changed, "compared": compared,
            "percent": round(100.0 * changed / compared, 3) if compared else 0.0,
            "regions": regions(hot, gw, gh, w, h)}


def regions(hot: list[bool], gw: int, gh: int, w: int, h: int) -> list[Rect]:
    """Group changed cells into rectangles. Cells one apart join, so a changed line of text is one region."""
    seen = [False] * len(hot)
    found: list[tuple[int, Rect]] = []
    for start, on in enumerate(hot):
        if not on or seen[start]:
            continue
        seen[start] = True
        stack, x0, y0, x1, y1, n = [start], gw, gh, -1, -1, 0
        while stack:
            ci = stack.pop()
            cx, cy = ci % gw, ci // gw
            n += 1
            x0, y0, x1, y1 = min(x0, cx), min(y0, cy), max(x1, cx), max(y1, cy)
            for dy in (-2, -1, 0, 1, 2):
                for dx in (-2, -1, 0, 1, 2):
                    nx, ny = cx + dx, cy + dy
                    if 0 <= nx < gw and 0 <= ny < gh:
                        ni = ny * gw + nx
                        if hot[ni] and not seen[ni]:
                            seen[ni] = True
                            stack.append(ni)
        rx, ry = x0 * CELL, y0 * CELL
        rect = (rx, ry, min(w, (x1 + 1) * CELL) - rx, min(h, (y1 + 1) * CELL) - ry)
        found.append((rect[2] * rect[3], rect))
    found.sort(key=lambda t: -t[0])
    out = [r for _, r in found[:MAX_REGIONS]]
    if len(found) > MAX_REGIONS:  # fold the rest into one box so nothing goes unreported
        rest = [r for _, r in found[MAX_REGIONS:]]
        x0 = min(r[0] for r in rest)
        y0 = min(r[1] for r in rest)
        x1 = max(r[0] + r[2] for r in rest)
        y1 = max(r[1] + r[3] for r in rest)
        out.append((x0, y0, x1 - x0, y1 - y0))
    return out


# ---------- the picture ----------

GAP = 6
YELLOW = (255, 214, 10)


def _outline(img: bytearray, iw: int, ox: int, r: Rect, w: int, h: int, colour=YELLOW, thick: int = 2) -> None:
    """A box just outside the region, clipped to its panel."""
    x, y, rw, rh = r
    px = bytes(colour)
    for yy in range(max(0, y - thick), min(h, y + rh + thick)):
        for xx in range(max(0, x - thick), min(w, x + rw + thick)):
            if x <= xx < x + rw and y <= yy < y + rh:
                continue
            i = (yy * iw + ox + xx) * 3
            img[i:i + 3] = px


def picture(a: bytes, b: bytes, w: int, h: int, result: dict) -> bytes:
    """Saved | now | changes, side by side. Changes shows the screen now faded to grey, changed pixels in red,
    ignored areas in blue and each region boxed in yellow (the boxes are on all three panels)."""
    mask = result["mask"]
    grey = bytes(b[1::3]).translate(bytes(40 + (v * 45) // 100 for v in range(256)))
    c = bytearray(w * h * 3)
    c[0::3] = c[1::3] = c[2::3] = grey
    for p in range(w * h):
        m = mask[p]
        if m == 1:
            c[p * 3:p * 3 + 3] = b"\xff\x2d\x2d"
        elif m == 2:
            i = p * 3
            c[i] = c[i] // 2
            c[i + 1] = c[i + 1] // 2 + 40
            c[i + 2] = min(255, c[i + 2] // 2 + 120)
    iw = w * 3 + GAP * 2
    img = bytearray(iw * h * 3)
    sep = b"\x30\x30\x30" * GAP
    stride = w * 3
    for y in range(h):
        o = y * stride
        img[y * iw * 3:(y + 1) * iw * 3] = bytes(a[o:o + stride]) + sep + bytes(b[o:o + stride]) + sep + bytes(c[o:o + stride])
    for r in result["regions"]:
        for panel in range(3):
            _outline(img, iw, panel * (w + GAP), r, w, h)
    return encode_png(iw, h, img)
