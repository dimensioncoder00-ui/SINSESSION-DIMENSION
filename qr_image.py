from __future__ import annotations

import struct
import zlib
from pathlib import Path

import qrcode


def _chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)


def save_qr_png(value: str, path: Path, *, scale: int = 10, border: int = 4) -> Path:
    """Write a dependency-free RGB PNG, avoiding an optional Pillow runtime."""
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, border=0)
    qr.add_data(value); qr.make(fit=True)
    matrix = qr.get_matrix(); modules = len(matrix)
    width = (modules + border * 2) * scale
    rows = bytearray()
    for module_y in range(-border, modules + border):
        logical = matrix[module_y] if 0 <= module_y < modules else None
        scanline = bytearray([0])
        for module_x in range(-border, modules + border):
            dark = logical is not None and 0 <= module_x < modules and logical[module_x]
            scanline.extend((0, 0, 0) if dark else (255, 255, 255))
        expanded = bytearray([0])
        for offset in range(1, len(scanline), 3):
            expanded.extend(scanline[offset:offset + 3] * scale)
        for _ in range(scale): rows.extend(expanded)
    png = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", struct.pack(">IIBBBBB", width, width, 8, 2, 0, 0, 0))
    png += _chunk(b"IDAT", zlib.compress(bytes(rows), 9)) + _chunk(b"IEND", b"")
    path.write_bytes(png); path.chmod(0o600)
    return path

