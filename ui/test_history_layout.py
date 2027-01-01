import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core.import_history import HistoryEntry

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
try:
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from ui.main_window import MainWindow
except ModuleNotFoundError as exc:
    if exc.name != "PySide6":
        raise
    raise unittest.SkipTest("History layout tests require PySide6") from exc


class HistoryLayoutTests(unittest.TestCase):
    def test_source_disappears_and_returns_while_list_is_open(self):
        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            paths = [Path(tmp) / name for name in ("first.zip", "second.zip")]
            for path in paths:
                path.touch()
            entries = [
                HistoryEntry(
                    id=path.name, created_at="2026-10-25T18:00:00+00:00",
                    project_key=tmp, project_path=tmp, source_zip_path=str(path),
                    source_zip_name=path.name, file_count=1, new_count=1,
                    replaced_count=0, unchanged_count=0,
                )
                for path in paths
            ]
            with (
                patch("ui.main_window.load_settings", return_value={}),
                patch.object(MainWindow, "_cleanup_stale_transactions"),
                patch.object(MainWindow, "_history_for_current_project", return_value=entries),
            ):
                window = MainWindow()
            self.addCleanup(window.close)
            window.show()
            history = window.history
            history.setCurrentRow(1)
            app.processEvents()
            first, second = history.item(0), history.item(1)
            original = history.visualItemRect(first)
            second_top = history.visualItemRect(second).top()

            def wait_for_warning(visible):
                for _ in range(100):
                    if ("no longer available" in first.toolTip()) == visible:
                        break
                    QTest.qWait(20)
                app.processEvents()

            paths[0].unlink()
            history.viewport().repaint()
            wait_for_warning(True)
            expanded = history.visualItemRect(first)
            self.assertGreater(expanded.height(), original.height())
            self.assertGreater(history.visualItemRect(second).top(), second_top)
            self.assertGreater(history.visualItemRect(second).top(), expanded.bottom())
            self.assertIn("no longer available", first.toolTip())
            self.assertIs(history.currentItem(), second)

            paths[0].touch()
            wait_for_warning(False)
            self.assertEqual(history.visualItemRect(first), original)
            self.assertEqual(history.visualItemRect(second).top(), second_top)
            self.assertNotIn("no longer available", first.toolTip())
            self.assertIs(history.currentItem(), second)
