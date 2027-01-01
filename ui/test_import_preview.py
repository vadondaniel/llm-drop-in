import os
from pathlib import Path
import tempfile
from threading import Event
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from core.importer import ImportItem

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
try:
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from ui.import_preview import ImportPreviewDialog
except ModuleNotFoundError as exc:
    if exc.name != "PySide6":
        raise
    raise unittest.SkipTest("Review tests require PySide6") from exc


class PreviewTests(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        archive = root / "update.zip"
        plan = []
        with ZipFile(archive, "w") as zf:
            for name in ("first", "second", "ignored"):
                zf.writestr(name, name)
                plan.append(ImportItem(name, root / name, "new", len(name)))
        self.dialog = ImportPreviewDialog(root, "project", "", plan[:2], plan, plan[2:], archive)
        self.addCleanup(self.close_dialog)
        self.dialog.show()

    def close_dialog(self):
        executor = self.dialog._executor
        self.dialog.reject()
        if executor:
            executor.shutdown(wait=True)
        self.dialog.deleteLater()

    def wait_for(self, condition):
        for _ in range(200):
            if condition():
                return
            QTest.qWait(10)
        self.fail("Timed out waiting for preview")

    def test_select_all_respects_ignored_files_and_manual_selection(self):
        d = self.dialog
        d.select_all.click()
        self.assertFalse(d.apply_button.isEnabled())
        d.select_all.click()
        self.assertEqual([i.archive_path for i in d._selected_items()], ["first", "second"])
        d.tree.topLevelItem(0).child(0).setCheckState(0, Qt.CheckState.Unchecked)
        self.assertEqual([i.archive_path for i in d._selected_items()], ["second"])
        d.include_gitignored_toggle.click()
        d.select_all.click()
        d.select_all.click()
        self.assertEqual(len(d._selected_items()), 3)

    def test_slow_diff_does_not_block_or_replace_newer_selection(self):
        d = self.dialog
        started, release = Event(), Event()
        render = d._reader.render

        def slow(item, rel):
            if rel == "first":
                started.set()
                release.wait(3)
            return render(item, rel)

        with patch.object(d._reader, "render", slow):
            try:
                self.wait_for(started.is_set)
                d.tree.setCurrentItem(d.tree.topLevelItem(0).child(1))
                self.assertIn("second", d.diff_title.text())
            finally:
                release.set()
            self.wait_for(lambda: "+second" in d.diff.toPlainText())
            self.assertNotIn("+first", d.diff.toPlainText())

    def test_large_diff_is_complete_and_can_be_replaced_mid_render(self):
        self.app.processEvents()
        d = self.dialog
        self.wait_for(lambda: "+first" in d.diff.toPlainText())
        text = "+line\n" * 3200 + "-" + "x" * 70000
        d.diff.show_diff(text)
        self.wait_for(lambda: d.diff.toPlainText() == text)
        d.diff.show_diff(text)
        d.diff.show_diff("new selection")
        QTest.qWait(30)
        self.assertEqual(d.diff.toPlainText(), "new selection")
