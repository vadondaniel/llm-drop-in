"""Blank raster assets for code-only exports. Never modify source files."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from functools import lru_cache
from io import BytesIO
import json
from pathlib import Path
import struct
from typing import BinaryIO

from PIL import Image, PngImagePlugin

from .file_io import hash_stream


_FORMATS = {
    ".png": "PNG", ".apng": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG",
    ".jfif": "JPEG", ".gif": "GIF", ".webp": "WEBP", ".ico": "ICO",
    ".avif": "AVIF", ".bmp": "BMP", ".tif": "TIFF", ".tiff": "TIFF",
}
_OTHER_RASTERS = {".heic", ".heif", ".jxl", ".psd", ".tga", ".dds", ".exr"}
_MARKER = b"LLM-Drop-In: image placeholder v1"
_SIGNATURES = (b"\x89PNG", b"\xff\xd8", b"GIF8", b"RIFF", b"BM", b"II*\0", b"MM\0*", b"\0\0\1\0")
_PROBE = 16384
_MAX_PIXELS = 32 * 1024 * 1024


NOTE_MARKER = "<!-- LLM-Drop-In generated image placeholder note v1 -->"


class ExportOnly(Enum):
    NOTE = "placeholder note"
    IMAGE = "image placeholder"


def import_digest(stream: BinaryIO) -> str | ExportOnly:
    """A marker inside the image survives extraction, renaming and re-zipping."""
    header = stream.read(_PROBE)
    image = header.startswith(_SIGNATURES) or header[4:12] == b"ftypavif"
    note = header.removeprefix(b"\xef\xbb\xbf").startswith(NOTE_MARKER.encode())
    if note or (image and _MARKER in header):
        # Finish reading to validate ZIP CRC even for a skipped entry.
        while stream.read(1024 * 1024):
            pass
        return ExportOnly.NOTE if note else ExportOnly.IMAGE
    return hash_stream(stream, initial=header)


@lru_cache(maxsize=32)
def _blank(fmt: str, size: tuple[int, int], sizes: tuple = ()) -> bytes:
    output = BytesIO()
    if fmt in ("PNG", "ICO"):
        info = PngImagePlugin.PngInfo()
        info.add_text("Comment", _MARKER.decode())
        if fmt == "ICO":
            Image.new("RGBA", size).save(output, fmt, sizes=sizes, pnginfo=info)
            with Image.open(output) as icon:
                if icon.ico.sizes() != set(sizes):
                    raise ValueError("Unsupported icon sizes")
        else:
            Image.new("P", size).save(output, fmt, bits=1, transparency=0, pnginfo=info)
    elif fmt == "JPEG":
        Image.new("L", size, 255).save(output, fmt, comment=_MARKER)
    elif fmt == "GIF":
        Image.new("P", size).save(output, fmt, transparency=0, comment=_MARKER)
    elif fmt in ("WEBP", "AVIF"):
        xmp = b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><!--' + _MARKER + b'--></x:xmpmeta>'
        options = {"lossless": True} if fmt == "WEBP" else {"speed": 10, "max_threads": 2}
        Image.new("RGBA", size).save(output, fmt, xmp=xmp, **options)
    elif fmt == "TIFF":
        Image.new("1", size, 1).save(output, fmt, compression="tiff_deflate",
                                     description=_MARKER.decode())
    elif fmt == "BMP":
        Image.new("1", size, 1).save(output, fmt)
        # BMP allows a gap between the palette and the pixel array.
        data = bytearray(output.getvalue())
        offset = struct.unpack_from("<I", data, 10)[0]
        data[offset:offset] = _MARKER
        struct.pack_into("<I", data, 2, len(data))
        struct.pack_into("<I", data, 10, offset + len(_MARKER))
        return bytes(data)
    data = output.getvalue()
    if _MARKER not in data[:_PROBE]:
        raise ValueError("Encoder did not preserve the placeholder marker")
    return data


@dataclass
class ImageExport:
    paths: list[str] = field(default_factory=list)
    original_bytes: int = 0
    retained: int = 0

    @property
    def count(self) -> int:
        return len(self.paths)

    def note(self) -> str:
        paths = "\n".join("    " + json.dumps(path, ensure_ascii=False) for path in self.paths)
        return f"""{NOTE_MARKER}
# Intentionally blank images

LLM Drop-In replaced the images listed below with blank copies to reduce this ZIP's size.
The originals remain in the local project. Paths, formats and pixel dimensions are preserved.

Use these files for layout and path checks. Blank artwork is expected. Leave the files
and their references intact unless the task specifically requests an asset change.
Avoid regenerating or re-encoding them. Visual comparisons, animation and image hashes
require the originals.

This note is export-only. It can be omitted from the returned ZIP.

## Placeholder paths

{paths}
"""

    def supports(self, name: str) -> bool:
        suffix = Path(name).suffix.lower()
        if suffix in _OTHER_RASTERS:
            self.retained += 1
        return suffix in _FORMATS

    def convert(self, name: str, stream: BinaryIO, size: int) -> bytes | None:
        fmt = _FORMATS[Path(name).suffix.lower()]
        try:
            with Image.open(stream, formats=[fmt]) as image:
                width, height = image.size
                # Bound the allocation for the blank pixel buffer. Very tall
                # BMPs also incur four-byte padding on every scanline.
                pixels = width * height
                if (pixels > _MAX_PIXELS or (fmt == "AVIF" and pixels > 12_000_000)
                        or (fmt == "BMP" and ((width + 31) // 32) * 4 * height > 1_000_000)):
                    raise ValueError("Oversized image")
                sizes = tuple(sorted(image.ico.sizes())) if fmt == "ICO" else ()
                data = _blank(fmt, image.size, sizes)
        except (OSError, ValueError, SyntaxError, KeyError, EOFError, struct.error,
                Image.DecompressionBombError):
            self.retained += 1
            return None
        self.paths.append(name)
        self.original_bytes += size
        return data
