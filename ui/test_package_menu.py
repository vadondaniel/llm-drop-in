import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
try:
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from ui.main_window import MainWindow, PackageMenu
    from ui.tooltip import StyledToolTipController
except ModuleNotFoundError as exc:
    if exc.name != "PySide6":
        raise
    raise unittest.SkipTest("Menu tests require PySide6") from exc


class PackageMenuTests(unittest.TestCase):
    def test_option_stays_open_and_persists_only_for_current_project(self):
        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            first, second = Path(tmp) / "first", Path(tmp) / "second"
            first.mkdir()
            second.mkdir()
            settings = {"project": str(first)}
            with (
                patch("ui.main_window.load_settings", return_value=settings),
                patch("ui.main_window.save_settings") as save,
                patch.object(MainWindow, "_cleanup_stale_transactions"),
                patch.object(MainWindow, "_history_for_current_project", return_value=[]),
            ):
                window = MainWindow()
                self.addCleanup(window.close)
                window.show()
                app.processEvents()
                window.package_menu_button.click()
                menu = window.package_menu_button.findChild(PackageMenu)
                toggle = window.placeholder_toggle
                self.assertIs(menu.actions()[-1], toggle)
                self.assertTrue(menu.actions()[-2].isSeparator())
                self.assertFalse(toggle.isChecked())
                QTest.mouseClick(menu, Qt.MouseButton.LeftButton, pos=menu.actionGeometry(toggle).center())
                self.assertTrue(menu.isVisible())
                self.assertTrue(toggle.isChecked())
                self.assertEqual(window.package_main_button.text(), "Create ZIP")
                save.assert_called_once_with(settings)
                menu.close()
                window.project = second
                window._refresh()
                self.assertFalse(toggle.isChecked())
                window.project = first
                window._refresh()
                self.assertTrue(toggle.isChecked())
                self.assertTrue(window._is_generated_package_for_project(
                    first.parent / "first-staged-placeholders.zip"
                ))
                window.package_menu_button.click()
                menu.setActiveAction(toggle)
                QTest.keyClick(menu, Qt.Key.Key_Space)
                self.assertFalse(toggle.isChecked())
                self.assertTrue(menu.isVisible())
                menu.close()

    def test_next_export_setting_does_not_change_last_archive(self):
        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "demo"
            project.mkdir()
            full = project.with_suffix(".zip")
            light = project.parent / "demo-placeholders.zip"
            with ZipFile(full, "w") as archive:
                archive.writestr("source.py", "code")
            with (
                patch("ui.main_window.load_settings", return_value={"project": str(project)}),
                patch("ui.main_window.save_settings"),
                patch.object(MainWindow, "_cleanup_stale_transactions"),
                patch.object(MainWindow, "_history_for_current_project", return_value=[]),
            ):
                window = MainWindow()
                self.addCleanup(window.close)
                window.show()
                app.processEvents()
                card = window._package_artifact
                self.assertEqual(card.result.path, full)
                self.assertNotIn("placeholder", card.detail_label.text())
                width = window.package_main_button.width()
                window.placeholder_toggle.trigger()
                app.processEvents()
                self.assertIs(window._package_artifact, card)
                self.assertEqual(window.package_main_button.width(), width)
                window._refresh()
                self.assertEqual(window._package_artifact.result.path, full)
                with ZipFile(light, "w") as archive:
                    archive.writestr("image.png", b"sample")
                    archive.comment = b"LLM-Drop-In placeholders 1 400 0"
                stamp = full.stat().st_mtime_ns + 2_000_000_000
                os.utime(light, ns=(stamp, stamp))
                window._refresh()
                card = window._package_artifact
                self.assertIn(" · 1 placeholder", card.detail_label.text())
                window.placeholder_toggle.trigger()
                self.assertIs(window._package_artifact, card)
                window._refresh()
                self.assertEqual(window._package_artifact.result.path, light)

    def test_styled_tooltip_only_appears_over_placeholder_option(self):
        app = QApplication.instance() or QApplication([])
        controller = StyledToolTipController(app)
        self.addCleanup(controller.deleteLater)
        self.addCleanup(app.removeEventFilter, controller)
        with (
            patch("ui.main_window.load_settings", return_value={"project": str(Path.cwd())}),
            patch.object(MainWindow, "_cleanup_stale_transactions"),
            patch.object(MainWindow, "_history_for_current_project", return_value=[]),
            patch("ui.main_window.discover_latest_package", return_value=None),
        ):
            window = MainWindow()
        self.addCleanup(window.close)
        window.show()
        window.activateWindow()
        app.processEvents()
        window.package_menu_button.click()
        menu = window.package_menu_button.findChild(PackageMenu)
        self.addCleanup(menu.close)
        toggle = window.placeholder_toggle
        for action, expected in ((toggle, True), (menu.actions()[0], False)):
            position = menu.mapToGlobal(menu.actionGeometry(action).center())
            with patch("ui.tooltip.QCursor.pos", return_value=position):
                controller._poll_hover()
                QTest.qWait(controller.SHOW_DELAY_MS + 80)
                self.assertEqual(controller._tooltip.isVisible(), expected)
                if expected:
                    self.assertEqual(controller._tooltip.label.text(), toggle.toolTip())
                self.assertTrue(menu.isVisible())
