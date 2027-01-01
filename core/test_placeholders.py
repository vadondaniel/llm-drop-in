from io import BytesIO
from pathlib import Path
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image, features

from core import importer
from core.packer import (
    PACKAGE_HEAD, PACKAGE_STAGED, PACKAGE_WORKTREE, PACKAGE_WORKTREE_IGNORED,
    discover_latest_package, package_project,
)
from core.placeholders import ExportOnly, ImageExport, import_digest
from core.zip_analyzer import analyze_for_import


class ImageTests(unittest.TestCase):
    def test_formats_preserve_dimensions_and_contain_no_source_pixels(self):
        for fmt, ext in (("PNG", "PNG"), ("JPEG", "jpg"), ("GIF", "gif"),
                         ("WEBP", "webp"), ("BMP", "bmp"), ("TIFF", "tiff"),
                         ("ICO", "ico"), ("AVIF", "avif")):
            with self.subTest(format=fmt):
                if fmt == "AVIF" and not features.check("avif"):
                    continue
                stream = BytesIO()
                size = (64, 64) if fmt == "ICO" else (127, 81)
                Image.new("RGB", size, "red").save(stream, fmt)
                with Image.open(stream) as source:
                    sizes = source.ico.sizes() if fmt == "ICO" else None
                blank = ImageExport().convert(f"asset.{ext}", stream, len(stream.getvalue()))
                self.assertIsNotNone(blank)
                self.assertIs(import_digest(BytesIO(blank)), ExportOnly.IMAGE)
                with Image.open(BytesIO(blank)) as image:
                    self.assertEqual(image.format, fmt)
                    self.assertEqual(image.size, size)
                    if sizes:
                        self.assertEqual(image.ico.sizes(), sizes)
                    rgba = image.convert("RGBA")
                    if fmt in ("BMP", "JPEG", "TIFF"):
                        self.assertEqual(rgba.getextrema(), ((255, 255),) * 4)
                    else:
                        self.assertEqual(rgba.getchannel("A").getextrema(), (0, 0))

    def test_real_blank_image_is_not_a_placeholder(self):
        stream = BytesIO()
        Image.new("RGBA", (30, 30)).save(stream, "PNG")
        stream.seek(0)
        self.assertIsInstance(import_digest(stream), str)


@unittest.skipUnless(shutil.which("git"), "Git is required for export tests")
class ExportTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / "demo"
        self.root.mkdir()
        self.git("init", "-q")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")
        (self.root / ".gitignore").write_text("ignored.png\n")
        (self.root / "code.py").write_bytes(b"old")
        self.image = self.root / "icon.png"
        Image.new("RGB", (20, 32), "red").save(self.image)
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        Image.new("RGB", (64, 41), "green").save(self.image)
        self.git("add", "icon.png")
        Image.new("RGB", (128, 99), "blue").save(self.image)
        shutil.copyfile(self.image, self.root / "ignored.png")

    def git(self, *args):
        subprocess.run(["git", "-C", str(self.root), *args], check=True)

    def test_all_scopes_and_normal_archives_are_independent(self):
        original = self.image.read_bytes()
        full = package_project(self.root)
        for scope, size in ((PACKAGE_HEAD, (20, 32)), (PACKAGE_STAGED, (64, 41)),
                            (PACKAGE_WORKTREE, (128, 99)), (PACKAGE_WORKTREE_IGNORED, (128, 99))):
            with self.subTest(scope=scope):
                result = package_project(self.root, scope=scope, image_placeholders=True)
                self.assertTrue(result.path.name.endswith("-placeholders.zip"))
                self.assertEqual(result.placeholders, 2 if scope == PACKAGE_WORKTREE_IGNORED else 1)
                with ZipFile(result.path) as archive:
                    note = archive.read("IMAGE-PLACEHOLDERS.md").decode()
                    self.assertIn("Intentionally blank", note)
                    self.assertIn('"icon.png"', note)
                    self.assertEqual('"ignored.png"' in note, scope == PACKAGE_WORKTREE_IGNORED)
                    self.assertEqual(archive.read("code.py"), b"old")
                    self.assertEqual("ignored.png" in archive.namelist(), scope == PACKAGE_WORKTREE_IGNORED)
                    with Image.open(BytesIO(archive.read("icon.png"))) as image:
                        self.assertEqual(image.size, size)
                        self.assertEqual(image.convert("RGBA").getpixel((0, 0))[3], 0)
        self.assertEqual(self.image.read_bytes(), original)
        with ZipFile(full.path) as archive:
            self.assertEqual(archive.read("icon.png"), original)
        newest = max(path.stat().st_mtime_ns for path in self.root.parent.glob("*.zip"))
        os.utime(result.path, ns=(newest, newest + 2_000_000_000))
        self.assertEqual(discover_latest_package(self.root), result)
        os.utime(full.path, ns=(newest, newest + 4_000_000_000))
        self.assertEqual(discover_latest_package(self.root), full)

    def test_unconvertible_assets_are_retained_and_reported(self):
        for name in ("broken.jpg", "art.psd", "source.svg"):
            (self.root / name).write_bytes(b"unchanged")
        result = package_project(self.root, image_placeholders=True)
        self.assertEqual(result.retained_images, 2)
        with ZipFile(result.path) as archive:
            for name in ("broken.jpg", "art.psd", "source.svg"):
                self.assertEqual(archive.read(name), b"unchanged")

    def test_repacked_zip_applies_code_only_and_direct_apply_refuses_placeholder(self):
        result = package_project(self.root, image_placeholders=True)
        original = self.image.read_bytes()
        with ZipFile(result.path) as archive:
            blank = archive.read("icon.png")
            note = archive.read("IMAGE-PLACEHOLDERS.md")
        returned = self.root.parent / "returned.zip"
        with ZipFile(returned, "w") as archive:
            archive.writestr("icon.png", blank)
            archive.writestr("renamed.png", blank)
            archive.writestr("IMAGE-PLACEHOLDERS.md", note)
            archive.writestr("code.py", b"new")
        analysis = analyze_for_import(returned, self.root)
        self.assertEqual(analysis.skipped_placeholders, 2)
        plan = importer.make_plan(analysis.included_entries, "", self.root,
                                  archive_hashes=analysis.archive_hashes)
        self.assertEqual([item.archive_path for item in plan], ["code.py"])
        with patch.object(importer, "TRANSACTION_DIR", self.root.parent / "tx"):
            count, tx = importer.apply_import(returned, plan)
            self.assertEqual(count, 1)
            self.assertEqual((self.root / "code.py").read_bytes(), b"new")
            self.assertEqual(importer.undo_import(tx), 1)
            unsafe = importer.ImportItem("icon.png", self.image, "replace", len(blank),
                                         old_hash=importer.hash_file(self.image))
            with self.assertRaisesRegex(ValueError, "placeholder"):
                importer.apply_import(returned, [unsafe])
        self.assertEqual(self.image.read_bytes(), original)
        self.assertFalse((self.root / "renamed.png").exists())

    def test_note_avoids_existing_files_and_is_filtered_by_content(self):
        existing = self.root / "image-placeholders.md"
        existing.write_bytes(b"project documentation")
        (self.root / "AGENTS.md").write_bytes(b"project instructions")
        result = package_project(self.root, image_placeholders=True)
        with ZipFile(result.path) as archive:
            self.assertEqual(archive.read(existing.name), existing.read_bytes())
            self.assertEqual(archive.read("AGENTS.md"), b"project instructions")
            note = archive.read("IMAGE-PLACEHOLDERS-2.md")
        returned = self.root.parent / "wrapped.zip"
        with ZipFile(returned, "w") as archive:
            archive.writestr("demo/renamed.md", note)
            archive.writestr(f"demo/{existing.name}", existing.read_bytes())
        analysis = analyze_for_import(returned, self.root)
        self.assertEqual(list(analysis.archive_hashes), [f"demo/{existing.name}"])
        self.assertEqual(analysis.skipped_placeholders, 0)
        self.assertFalse((self.root / "IMAGE-PLACEHOLDERS-2.md").exists())

    def test_no_note_without_actual_conversions(self):
        with ZipFile(package_project(self.root).path) as archive:
            self.assertNotIn("IMAGE-PLACEHOLDERS.md", archive.namelist())
        self.image.unlink()
        with ZipFile(package_project(self.root, image_placeholders=True).path) as archive:
            self.assertNotIn("IMAGE-PLACEHOLDERS.md", archive.namelist())
