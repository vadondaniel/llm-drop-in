import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from core.importer import ImportItem
from core.preview import PreviewReader, _read_text


class PreviewReaderTests(unittest.TestCase):
    def test_binary_header_skips_rest_of_stream(self):
        stream = io.BytesIO(b"\0" * 100000)
        self.assertIsNone(_read_text(stream))
        self.assertEqual(stream.tell(), 8192)

    def test_unified_diff_cache_invalidates_on_local_edit(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "a.txt"
            target.write_bytes(b"old\n")
            archive = Path(tmp) / "update.zip"
            with ZipFile(archive, "w") as zf:
                zf.writestr(target.name, "new\n")
            item = ImportItem(target.name, target, "replace", 4)
            reader = PreviewReader(archive)
            try:
                with patch.object(reader, "_diff", wraps=reader._diff) as diff:
                    expected = "--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n-old\n+new"
                    self.assertEqual(reader.render(item, target.name), expected)
                    self.assertEqual(reader.render(item, target.name), expected)
                    self.assertEqual(diff.call_count, 1)
                    target.write_bytes(b"edited locally\n")
                    self.assertIn("-edited locally", reader.render(item, target.name))
                    self.assertEqual(diff.call_count, 2)
            finally:
                reader.close()
