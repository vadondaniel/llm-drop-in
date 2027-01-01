"""Generate unified diffs on the review dialog's single background worker."""

from collections import OrderedDict
import difflib
from pathlib import Path
from zipfile import ZipFile

from .importer import ImportItem


def _read_text(stream) -> str | None:
    header = stream.read(8192)
    if b"\x00" in header:
        return None
    try:
        return (header + stream.read()).decode("utf-8")
    except UnicodeDecodeError:
        return None


class PreviewReader:
    _CACHE_CHARS = 2_000_000

    def __init__(self, path: Path):
        self._zip = ZipFile(path)
        self._cache = OrderedDict()
        self._chars = 0

    def close(self):
        self._zip.close()
        self._cache.clear()

    def render(self, item: ImportItem, rel: str) -> str:
        try:
            stat = item.target_path.stat()
        except FileNotFoundError:
            stat = None
        stamp = (stat.st_mtime_ns, stat.st_size, stat.st_ino) if stat else None
        key = (item.archive_path, stamp)
        if key in self._cache:
            self._cache.move_to_end(key)
            return self._cache[key]

        text = self._diff(item, rel, stat is not None)
        if len(text) <= self._CACHE_CHARS:
            while self._chars + len(text) > self._CACHE_CHARS or len(self._cache) >= 32:
                self._chars -= len(self._cache.popitem(last=False)[1])
            self._cache[key] = text
            self._chars += len(text)
        return text

    def _diff(self, item: ImportItem, rel: str, exists: bool) -> str:
        with self._zip.open(item.archive_path) as source:
            new = _read_text(source)
        if new is None:
            return "Binary file. Content is different."
        old = ""
        if exists:
            with item.target_path.open("rb") as source:
                old = _read_text(source)
            if old is None:
                return "Binary file. Content is different."
        lines = difflib.unified_diff(
            old.splitlines(), new.splitlines(), fromfile=f"a/{rel}",
            tofile=f"b/{rel}", lineterm="",
        )
        return "\n".join(lines) or "No textual differences."
