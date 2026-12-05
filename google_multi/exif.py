"""Minimal, dependency-free EXIF reader for JPEG files.

Only what the photo index needs: camera make/model, original timestamp and
pixel size. Every read is bounds-checked and returns {} on anything unexpected;
this code parses untrusted files from a Google Takeout export.
"""

from __future__ import annotations

import struct
from typing import Any

_TYPE_SIZE = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8}

_TAG_MAKE = 0x010F
_TAG_MODEL = 0x0110
_TAG_EXIF_IFD = 0x8769
_TAG_DATETIME_ORIGINAL = 0x9003
_TAG_PIXEL_X = 0xA002
_TAG_PIXEL_Y = 0xA003


def read_exif(data: bytes) -> dict[str, Any]:
    """Return {make, model, taken_at, width, height} from JPEG bytes (best effort)."""
    if len(data) < 4 or data[0:2] != b"\xff\xd8":
        return {}
    tiff = _find_exif_app1(data)
    if not tiff:
        return {}
    try:
        return _parse_tiff(tiff)
    except (IndexError, ValueError, struct.error):
        return {}


def _find_exif_app1(data: bytes) -> bytes | None:
    pos = 2
    limit = min(len(data), 512 * 1024)
    while pos + 4 <= limit:
        if data[pos] != 0xFF:
            return None
        marker = data[pos + 1]
        if marker == 0xD8 or marker == 0x01 or 0xD0 <= marker <= 0xD7:
            pos += 2
            continue
        if marker == 0xDA:  # start of scan: no more metadata segments
            return None
        length = int.from_bytes(data[pos + 2:pos + 4], "big")
        if length < 2:
            return None
        payload = data[pos + 4: pos + 2 + length]
        if marker == 0xE1 and payload.startswith(b"Exif\x00\x00"):
            return payload[6:]
        pos += 2 + length
    return None


def _u16(t: bytes, off: int, order: str) -> int:
    return int.from_bytes(t[off: off + 2], order)


def _u32(t: bytes, off: int, order: str) -> int:
    return int.from_bytes(t[off: off + 4], order)


def _read_ifd(t: bytes, offset: int, order: str) -> dict[int, tuple[int, int, int]]:
    if offset < 0 or offset + 2 > len(t):
        return {}
    count = _u16(t, offset, order)
    if count > 512:
        return {}
    out: dict[int, tuple[int, int, int]] = {}
    base = offset + 2
    for i in range(count):
        entry = base + i * 12
        if entry + 12 > len(t):
            break
        tag = _u16(t, entry, order)
        typ = _u16(t, entry + 2, order)
        n = _u32(t, entry + 4, order)
        out[tag] = (typ, n, entry + 8)
    return out


def _entry_bytes(t: bytes, entry: tuple[int, int, int], order: str) -> bytes:
    typ, count, value_off = entry
    size = _TYPE_SIZE.get(typ, 1) * count
    if size > 4 * 1024 * 1024:
        return b""
    if size <= 4:
        return t[value_off: value_off + size]
    off = _u32(t, value_off, order)
    if off + size > len(t):
        return b""
    return t[off: off + size]


def _ascii(t: bytes, entry: tuple[int, int, int], order: str) -> str:
    raw = _entry_bytes(t, entry, order).split(b"\x00", 1)[0]
    return raw.decode("utf-8", "replace").strip()


def _int_value(t: bytes, entry: tuple[int, int, int], order: str) -> int | None:
    typ, _count, _off = entry
    raw = _entry_bytes(t, entry, order)
    if typ == 3 and len(raw) >= 2:
        return int.from_bytes(raw[:2], order)
    if typ in (4, 9) and len(raw) >= 4:
        return int.from_bytes(raw[:4], order)
    return None


def _parse_tiff(t: bytes) -> dict[str, Any]:
    if len(t) < 8:
        return {}
    order = "little" if t[0:2] == b"II" else "big" if t[0:2] == b"MM" else ""
    if not order:
        return {}
    if _u16(t, 2, order) != 42:
        return {}
    ifd0 = _read_ifd(t, _u32(t, 4, order), order)
    out: dict[str, Any] = {}
    if _TAG_MAKE in ifd0:
        out["make"] = _ascii(t, ifd0[_TAG_MAKE], order)
    if _TAG_MODEL in ifd0:
        out["model"] = _ascii(t, ifd0[_TAG_MODEL], order)
    exif: dict[int, tuple[int, int, int]] = {}
    if _TAG_EXIF_IFD in ifd0:
        ptr = _int_value(t, ifd0[_TAG_EXIF_IFD], order)
        if ptr:
            exif = _read_ifd(t, ptr, order)
    if _TAG_DATETIME_ORIGINAL in exif:
        raw = _ascii(t, exif[_TAG_DATETIME_ORIGINAL], order)
        iso = _exif_datetime(raw)
        if iso:
            out["taken_at"] = iso
    for key, tag in (("width", _TAG_PIXEL_X), ("height", _TAG_PIXEL_Y)):
        if tag in exif:
            value = _int_value(t, exif[tag], order)
            if value:
                out[key] = value
    return {k: v for k, v in out.items() if v not in ("", None)}


def _exif_datetime(raw: str) -> str:
    """EXIF 'YYYY:MM:DD HH:MM:SS' -> ISO-8601 (naive local, no offset)."""
    if len(raw) < 19:
        return ""
    date, _, clock = raw.partition(" ")
    parts = date.split(":")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        return ""
    if not clock[:8].replace(":", "").isdigit():
        return ""
    return f"{parts[0]}-{parts[1]}-{parts[2]}T{clock[:8]}"
