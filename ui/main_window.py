from __future__ import annotations

from datetime import datetime, timezone
from html import escape
from pathlib import Path
from typing import Protocol, cast

from PySide6.QtCore import QFileSystemWatcher, QObject, QThread, Qt, Signal, QMimeData, QUrl, QPoint, QTimer, QRect, QSize
from PySide6.QtGui import QAction, QDrag, QDragEnterEvent, QDropEvent, QMouseEvent, QPainter, QPen, QFont, QFontMetrics
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit, QMainWindow,
    QMessageBox, QPushButton, QVBoxLayout, QWidget, QListWidget, QListWidgetItem,
    QDialog, QProgressBar, QAbstractItemView, QComboBox, QMenu, QStyledItemDelegate, QStyle, QStyleOptionViewItem,
)

from core.version import __version__
from core.download_monitor import DownloadFolderMonitor
from core.importer import apply_import, cleanup_orphaned_transactions, make_plan, undo_import
from core.import_history import (
    HistoryEntry,
    get_history_for_project,
    mark_undo_unavailable,
    reconcile_import_history,
    record_undo_failure,
    remove_history_entry,
)
from core.settings import load_settings, save_settings, remember_project
from core.zip_analyzer import (
    ImportAnalysis, ProjectMatchHandling, ProjectMatchLevel, assess_project_match,
    analyze_for_import, project_match_handling,
)
from core.packer import (
    PACKAGE_HEAD,
    PACKAGE_STAGED,
    PACKAGE_WORKTREE,
    PACKAGE_WORKTREE_IGNORED,
    PackageResult,
    package_project,
    discover_latest_package,
    generated_packages,
)
from ui.import_preview import ImportPreviewDialog
from ui.theme import apply_theme, set_style_class
from ui.formatting import format_bytes


class _PaintOption(Protocol):
    rect: QRect
    state: QStyle.StateFlag
    font: QFont


class HistoryItemDelegate(QStyledItemDelegate):
    """Compact, two-line presentation for a recent-import history entry."""

    SOURCE_MISSING_ROLE = Qt.ItemDataRole.UserRole + 1
    _ROW_HEIGHT = 72
    _ROW_HEIGHT_WITH_SOURCE_WARNING = 88

    def __init__(self, parent=None):
        super().__init__(parent)
        self._tokens = None

    def set_tokens(self, tokens) -> None:
        self._tokens = tokens

    @staticmethod
    def _timestamp(entry: HistoryEntry) -> str:
        return datetime.fromisoformat(entry.created_at).astimezone().strftime("%d %b · %H:%M")

    @staticmethod
    def _exact_timestamp(entry: HistoryEntry) -> str:
        return datetime.fromisoformat(entry.created_at).astimezone().strftime("%d %b %Y, %H:%M:%S")

    @staticmethod
    def _status(entry: HistoryEntry) -> tuple[str, str]:
        if entry.state == "UNDONE":
            return "Undone", "neutral"
        if entry.is_noop:
            return "No changes", "info"
        if entry.undo_state == "AVAILABLE":
            return "Undo", "success"
        if entry.undo_state == "FAILED":
            return "Failed", "danger"
        return "No undo", "warning"

    @staticmethod
    def _status_description(entry: HistoryEntry) -> str:
        if entry.state == "UNDONE":
            return "Undo completed"
        if entry.is_noop:
            return "No file changes"
        if entry.undo_state == "AVAILABLE":
            return "Undo available"
        if entry.undo_state == "FAILED":
            return "Undo failed"
        return "Undo unavailable"

    @staticmethod
    def _counts(entry: HistoryEntry) -> str:
        return (
            f"{entry.file_count:,} files · "
            f"{entry.replaced_count:,} modified · "
            f"{entry.new_count:,} new · "
            f"{entry.unchanged_count:,} unchanged"
        )

    def sizeHint(self, option, index) -> QSize:  # noqa: N802 - Qt API
        height = self._ROW_HEIGHT
        if index.data(self.SOURCE_MISSING_ROLE):
            height = self._ROW_HEIGHT_WITH_SOURCE_WARNING
        return QSize(0, height)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index) -> None:  # noqa: N802 - Qt API
        entry = index.data(Qt.ItemDataRole.UserRole)
        if not isinstance(entry, HistoryEntry):
            super().paint(painter, option, index)
            return

        tokens = self._tokens
        if tokens is None:
            super().paint(painter, option, index)
            return

        paint_option = cast(_PaintOption, option)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        rect = paint_option.rect.adjusted(4, 3, -4, -3)
        selected = bool(paint_option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(paint_option.state & QStyle.StateFlag.State_MouseOver)

        if selected:
            background = tokens.accent_soft
            border = tokens.accent
        elif hovered:
            background = tokens.surface_alt
            border = tokens.border_strong
        else:
            background = tokens.surface_alt
            border = tokens.border

        painter.setBrush(background)
        painter.setPen(QPen(border, 1))
        painter.drawRoundedRect(rect, 8, 8)

        left = rect.left() + 12
        right = rect.right() - 12
        top = rect.top() + 8

        name_font = QFont(paint_option.font)
        name_font.setBold(True)
        name_metrics = QFontMetrics(name_font)
        painter.setFont(name_font)
        painter.setPen(tokens.text)

        timestamp = self._timestamp(entry)
        time_font = QFont(paint_option.font)
        time_font.setPointSizeF(max(8.0, time_font.pointSizeF() - 1.0))
        time_metrics = QFontMetrics(time_font)
        time_width = time_metrics.horizontalAdvance(timestamp)
        time_rect = QRect(right - time_width, top,
                          time_width, name_metrics.height())

        name_width = max(30, time_rect.left() - left - 12)
        name_rect = QRect(left, top, name_width, name_metrics.height())
        name_text = name_metrics.elidedText(
            entry.source_zip_name,
            Qt.TextElideMode.ElideMiddle,
            name_rect.width(),
        )
        painter.drawText(name_rect, Qt.AlignmentFlag.AlignLeft |
                         Qt.AlignmentFlag.AlignVCenter, name_text)

        painter.setFont(time_font)
        painter.setPen(tokens.text_subtle)
        painter.drawText(time_rect, Qt.AlignmentFlag.AlignRight |
                         Qt.AlignmentFlag.AlignVCenter, timestamp)

        meta_font = QFont(paint_option.font)
        meta_font.setPointSizeF(max(8.0, meta_font.pointSizeF() - 1.0))
        meta_metrics = QFontMetrics(meta_font)
        painter.setFont(meta_font)
        painter.setPen(tokens.text_subtle)

        status_text, status_tone = self._status(entry)
        status_map = {
            "success": (tokens.success_bg, tokens.success_fg),
            "danger": (tokens.danger_bg, tokens.danger_fg),
            "warning": (tokens.warning_bg, tokens.warning_fg),
            "info": (tokens.info_bg, tokens.info_fg),
            "neutral": (tokens.neutral_bg, tokens.neutral_fg),
        }
        status_bg, status_fg = status_map[status_tone]
        status_width = meta_metrics.horizontalAdvance(status_text) + 18
        status_rect = QRect(
            right - status_width,
            top + name_metrics.height() + 9,
            status_width,
            meta_metrics.height() + 6,
        )
        painter.setBrush(status_bg)
        painter.setPen(QPen(status_fg, 1))
        painter.drawRoundedRect(status_rect, 7, 7)
        painter.setPen(status_fg)
        painter.drawText(
            status_rect.adjusted(9, 0, -9, 0),
            Qt.AlignmentFlag.AlignCenter,
            status_text,
        )

        counts = self._counts(entry)
        counts_right = status_rect.left() - 10
        counts_rect = QRect(
            left,
            top + name_metrics.height() + 9,
            max(24, counts_right - left),
            meta_metrics.height() + 6,
        )
        counts_text = meta_metrics.elidedText(
            counts,
            Qt.TextElideMode.ElideRight,
            counts_rect.width(),
        )
        painter.setPen(tokens.text_muted)
        painter.drawText(
            counts_rect,
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            counts_text,
        )

        if index.data(self.SOURCE_MISSING_ROLE):
            warning_font = QFont(meta_font)
            warning_font.setItalic(True)
            warning_metrics = QFontMetrics(warning_font)
            painter.setFont(warning_font)
            painter.setPen(tokens.warning_fg)
            warning_rect = QRect(
                left,
                status_rect.bottom() + 2,
                right - left,
                warning_metrics.height(),
            )
            painter.drawText(
                warning_rect,
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                "Source ZIP unavailable; history retained",
            )

        painter.restore()


class ZipWorker(QObject):
    analyzed = Signal(object, object, object, object)
    failed = Signal(str)
    finished = Signal()

    def __init__(self, path: Path, project: Path):
        super().__init__()
        self.path = path
        self.project = project

    def run(self):
        try:
            analysis = analyze_for_import(self.path, self.project)
            candidates = analysis.filtered_candidates or analysis.included_candidates
            # Resolving destinations and hashing uncached files can block on disk.
            plan = make_plan(
                analysis.included_entries, candidates[0].prefix, self.project,
                existing_files=analysis.existing_files,
                archive_hashes=analysis.archive_hashes,
            ) if candidates else []
            self.analyzed.emit(self.path, self.project, analysis, plan)
        except Exception as exc:
            self.failed.emit(str(exc))
        finally:
            self.finished.emit()


class ImportWorker(QObject):
    succeeded = Signal(int, object)
    failed = Signal(str)
    finished = Signal()

    def __init__(self, path: Path, project: Path, plan):
        super().__init__()
        self.path = path
        self.project = project
        self.plan = plan

    def run(self):
        try:
            applied, transaction_id = apply_import(
                self.path, self.plan, project_root=self.project)
            self.succeeded.emit(applied, transaction_id)
        except Exception as exc:
            self.failed.emit(str(exc))
        finally:
            self.finished.emit()


class PackageMenu(QMenu):
    """Allow changing export options and choosing a scope in one visit."""

    def mouseReleaseEvent(self, event):
        action = self.actionAt(event.position().toPoint())
        if event.button() == Qt.MouseButton.LeftButton and action and action.isCheckable():
            action.trigger()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        action = self.activeAction()
        if action and action.isCheckable() and event.key() in (
            Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter,
        ):
            action.trigger()
            event.accept()
            return
        super().keyPressEvent(event)


class PackageWorker(QObject):
    succeeded = Signal(object)
    failed = Signal(str)
    finished = Signal()

    def __init__(self, project: Path, scope: str, image_placeholders: bool):
        super().__init__()
        self.project = project
        self.scope = scope
        self.image_placeholders = image_placeholders

    def run(self):
        try:
            result = package_project(
                self.project, scope=self.scope, image_placeholders=self.image_placeholders
            )
            self.succeeded.emit(result)
        except Exception as exc:
            self.failed.emit(str(exc))
        finally:
            self.finished.emit()


class DropArea(QFrame):
    def __init__(self, callback, parent=None):
        super().__init__(parent)
        self.callback = callback
        self.setAcceptDrops(True)
        self.setObjectName("DropArea")
        set_style_class(self, "drop-area")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 28, 24, 28)
        layout.setSpacing(5)

        self.title = QLabel("Drop an LLM ZIP here")
        self.title.setObjectName("DropTitle")
        set_style_class(self.title, "drop-title")
        self.title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.title.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setToolTip("Drop a ZIP here, or click to choose one.")

        layout.addStretch()
        layout.addWidget(self.title)
        layout.addStretch()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.callback(None)
        super().mousePressEvent(event)

    def dragEnterEvent(self, event: QDragEnterEvent):
        if any(url.isLocalFile() and url.toLocalFile().lower().endswith(".zip") for url in event.mimeData().urls()):
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent):
        for url in event.mimeData().urls():
            if url.isLocalFile() and url.toLocalFile().lower().endswith(".zip"):
                self.callback(Path(url.toLocalFile()))
                event.acceptProposedAction()
                return
        event.ignore()


class DraggableArchiveLabel(QLabel):
    """Tooltip-capable label that forwards drag gestures to its archive."""

    def __init__(self, archive, text: str = ""):
        super().__init__(text)
        self.archive = archive

    def mousePressEvent(self, event: QMouseEvent):
        if event.button() == Qt.MouseButton.LeftButton:
            self.archive._drag_press_global = event.globalPosition().toPoint()
        event.accept()

    def mouseMoveEvent(self, event: QMouseEvent):
        if event.buttons() & Qt.MouseButton.LeftButton:
            self.archive._try_start_drag(
                event.buttons(), event.globalPosition().toPoint())
        event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent):
        self.archive._drag_press_global = None
        event.accept()


class DraggableArchive(QFrame):
    """A visible file surface that can be dragged into another application."""

    def __init__(self, result: PackageResult, parent=None):
        super().__init__(parent)
        self.result = result
        self._drag_press_global: QPoint | None = None
        self._created_at = datetime.fromtimestamp(
            result.path.stat().st_mtime, tz=timezone.utc
        )
        self.setObjectName("DraggableArchive")
        set_style_class(self, "archive-surface")
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.setMouseTracking(True)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(11)

        self.file_badge = QFrame()
        self.file_badge.setObjectName("ArchiveFileBadge")
        set_style_class(self.file_badge, "archive-file-badge")
        self.file_badge.setFixedSize(42, 42)
        badge_layout = QVBoxLayout(self.file_badge)
        badge_layout.setContentsMargins(0, 0, 0, 0)
        badge_layout.setSpacing(0)
        badge_text = QLabel("ZIP")
        badge_text.setObjectName("ArchiveFileBadgeText")
        set_style_class(badge_text, "archive-file-badge-text")
        badge_text.setAlignment(Qt.AlignmentFlag.AlignCenter)
        badge_text.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        badge_layout.addWidget(badge_text)
        layout.addWidget(self.file_badge)

        content = QVBoxLayout()
        content.setContentsMargins(0, 0, 0, 0)
        content.setSpacing(2)

        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(7)

        self.name_label = DraggableArchiveLabel(self, result.path.name)
        self.name_label.setObjectName("ArchiveName")
        set_style_class(self.name_label, "archive-name")
        top_row.addWidget(self.name_label, 1)
        content.addLayout(top_row)

        metadata_layout = QHBoxLayout()
        metadata_layout.setContentsMargins(0, 0, 0, 0)
        metadata_layout.setSpacing(5)

        scope_names = {
            PACKAGE_WORKTREE: "Working tree",
            PACKAGE_WORKTREE_IGNORED: "Working tree + ignored",
            PACKAGE_STAGED: "Staged",
            PACKAGE_HEAD: "HEAD",
        }
        self.scope_label = DraggableArchiveLabel(
            self, scope_names.get(result.scope, result.scope)
        )
        self.scope_label.setObjectName("ArchiveMetadata")
        self.scope_label.setToolTip(self._scope_tooltip(result.scope))
        set_style_class(self.scope_label, "archive-metadata-strong")
        metadata_layout.addWidget(self.scope_label)

        details = f"{result.files:,} files · {format_bytes(result.size_bytes)}"
        if result.placeholders:
            noun = "placeholder" if result.placeholders == 1 else "placeholders"
            details += f" · {result.placeholders:,} {noun}"
        self.detail_label = QLabel(details)
        self.detail_label.setObjectName("ArchiveMetadata")
        self.detail_label.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        set_style_class(self.detail_label, "subtle")
        metadata_layout.addWidget(self.detail_label)

        if result.missing:
            missing_label = QLabel(f"· {len(result.missing):,} missing")
            missing_label.setObjectName("ArchiveMetadata")
            missing_label.setAttribute(
                Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            set_style_class(missing_label, "subtle")
            metadata_layout.addWidget(missing_label)

        metadata_layout.addStretch(1)
        content.addLayout(metadata_layout)
        layout.addLayout(content, 1)

        right_column = QVBoxLayout()
        right_column.setContentsMargins(0, 0, 0, 0)
        right_column.setSpacing(4)
        right_column.setAlignment(Qt.AlignmentFlag.AlignRight)

        # Keep the time and drag affordance in one explicit right-hand rail so
        # both share the same visual right edge instead of the time floating
        # between the filename and the drag hint.
        self.time_label = DraggableArchiveLabel(self)
        self.time_label.setObjectName("ArchiveTime")
        set_style_class(self.time_label, "subtle")
        self.time_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        right_column.addWidget(
            self.time_label, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )

        self.drag_hint = DraggableArchiveLabel(self, "↗  Drag into chat")
        self.drag_hint.setObjectName("ArchiveDragHint")
        set_style_class(self.drag_hint, "archive-drag-hint")
        self.drag_hint.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        right_column.addWidget(self.drag_hint)

        layout.addLayout(right_column)

        self._update_time_display()
        self._time_timer = QTimer(self)
        self._time_timer.setInterval(30_000)
        self._time_timer.timeout.connect(self._update_time_display)
        self._time_timer.start()

    @staticmethod
    def _scope_tooltip(scope: str) -> str:
        return {
            PACKAGE_WORKTREE: "Current project files, excluding files ignored by Git",
            PACKAGE_WORKTREE_IGNORED: "Current project files, including files ignored by Git",
            PACKAGE_STAGED: "Files currently staged in Git",
            PACKAGE_HEAD: "Latest committed version",
        }.get(scope, scope)

    @staticmethod
    def _relative_time(created_at: datetime, now: datetime | None = None) -> str:
        now = now or datetime.now(timezone.utc)
        seconds = int((now - created_at).total_seconds())
        if seconds < 0:
            seconds = 0
        if seconds < 10:
            return "just now"
        if seconds < 60:
            return f"{seconds}s ago"
        minutes = seconds // 60
        if minutes < 60:
            return f"{minutes} min ago"
        hours = minutes // 60
        if hours < 24:
            return f"{hours}h ago"
        days = hours // 24
        return f"{days}d ago"

    def _update_time_display(self) -> None:
        exact = self._created_at.astimezone().strftime("%d %b %Y, %H:%M:%S")
        relative = self._relative_time(self._created_at)
        self.time_label.setText(relative)
        self.time_label.setToolTip(f"<b>Created</b><br>{escape(exact)}")

    def _try_start_drag(self, buttons, global_pos: QPoint) -> None:
        if self._drag_press_global is None or not (
            buttons & Qt.MouseButton.LeftButton
        ):
            return
        distance = (global_pos - self._drag_press_global).manhattanLength()
        if distance < QApplication.startDragDistance():
            return

        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(self.result.path))])
        drag = QDrag(self)
        drag.setMimeData(mime)
        self.setCursor(Qt.CursorShape.ClosedHandCursor)
        try:
            drag.exec(Qt.DropAction.CopyAction)
        finally:
            self.setCursor(Qt.CursorShape.OpenHandCursor)
            self._drag_press_global = None

    def mousePressEvent(self, event: QMouseEvent):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_press_global = event.globalPosition().toPoint()
        event.accept()

    def mouseMoveEvent(self, event: QMouseEvent):
        if event.buttons() & Qt.MouseButton.LeftButton:
            self._try_start_drag(
                event.buttons(), event.globalPosition().toPoint()
            )
        event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent):
        self._drag_press_global = None
        event.accept()


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("LLM Drop-In")
        self.resize(940, 760)
        self.setMinimumSize(760, 640)
        self.settings = load_settings()
        self.project = Path(self.settings.get("project", "")
                            ) if self.settings.get("project") else None
        if not self._valid_project(self.project):
            self.project = next((Path(value) for value in self.settings.get(
                "recent_projects", []) if self._valid_project(Path(value))), None)
            if self.project:
                remember_project(self.settings, self.project)
                save_settings(self.settings)
        self.worker_thread: QThread | None = None
        self.worker: QObject | None = None
        self._pending_zip: Path | None = None
        self._pending_plan = None
        self._worker_kind: str | None = None
        self._package_artifact: DraggableArchive | None = None
        self._download_monitor = DownloadFolderMonitor(
            Path(self.settings.get("download_folder")
                 or (Path.home() / "Downloads"))
        )
        self._download_monitor_timer: QTimer | None = None
        self._download_queue: list[Path] = []
        self._download_queue_keys: set[str] = set()
        self._analysis_source: str = "manual"
        self._review_dialog_active = False
        self._cleanup_stale_transactions()
        self._build()
        app = QApplication.instance()
        if isinstance(app, QApplication):
            app.paletteChanged.connect(self._theme_changed)
        self._theme_changed()
        self._refresh()
        self._start_download_monitor_if_enabled()

    @staticmethod
    def _valid_project(path: Path | None) -> bool:
        return path is not None and path.exists() and path.is_dir()

    def _refresh_recent_projects(self) -> None:
        if not hasattr(self, "project_picker"):
            return
        project = self.project
        current = ""
        if project is not None and self._valid_project(project):
            current = str(project.resolve())
        values = []
        seen = set()
        for value in self.settings.get("recent_projects", []):
            if not isinstance(value, str):
                continue
            path = Path(value)
            if not self._valid_project(path):
                continue
            resolved = str(path.resolve())
            key = resolved.casefold()
            if key in seen:
                continue
            seen.add(key)
            values.append(resolved)
        if current and current.casefold() not in seen:
            values.insert(0, current)
        self.project_picker.blockSignals(True)
        self.project_picker.clear()
        self.project_picker.addItems(values)
        if current:
            index = self.project_picker.findText(current)
            if index >= 0:
                self.project_picker.setCurrentIndex(index)
        self.project_picker.blockSignals(False)

    def _select_recent_project(self, index: int) -> None:
        if index < 0:
            return
        value = self.project_picker.itemText(index)
        if not value:
            return
        path = Path(value)
        if not self._valid_project(path):
            self._refresh_recent_projects()
            return
        self.project = path.resolve()
        self._clear_package_artifact()
        remember_project(self.settings, self.project)
        save_settings(self.settings)
        self._refresh()

    def _download_monitor_toggled(self, enabled: bool) -> None:
        self.settings["download_monitor_enabled"] = bool(enabled)
        save_settings(self.settings)
        if not enabled:
            self._download_queue.clear()
            self._download_queue_keys.clear()
        self._sync_download_monitor()

    def _choose_download_folder(self) -> None:
        current = Path(
            self.settings.get("download_folder")
            or (Path.home() / "Downloads")
        )
        path = QFileDialog.getExistingDirectory(
            self,
            "Select downloads folder",
            str(current) if current.exists() else str(Path.home()),
        )
        if not path:
            return
        folder = Path(path).resolve()
        self.settings["download_folder"] = str(folder)
        save_settings(self.settings)
        self.download_folder.setText(str(folder))
        self._download_queue.clear()
        self._download_queue_keys.clear()
        self._sync_download_monitor(seed_existing=True)

    def _start_download_monitor_if_enabled(self) -> None:
        self._sync_download_monitor(seed_existing=True)

    def _sync_download_monitor(self, *, seed_existing: bool = True) -> None:
        enabled = bool(self.settings.get("download_monitor_enabled", False))
        folder = Path(
            self.settings.get("download_folder")
            or (Path.home() / "Downloads")
        ).expanduser()
        self.download_folder.setText(str(folder))
        if not enabled:
            self._download_monitor.stop()
            if self._download_monitor_timer is not None:
                self._download_monitor_timer.stop()
            return

        self._download_monitor.set_folder(folder, seed_existing=seed_existing)
        if self._download_monitor_timer is None:
            self._download_monitor_timer = QTimer(self)
            self._download_monitor_timer.setInterval(750)
            self._download_monitor_timer.timeout.connect(
                self._poll_download_monitor)
        self._download_monitor_timer.start()
        if not folder.is_dir():
            self._set_status("Download folder is unavailable", error=True)
        elif self.worker_thread is None and not self._download_queue:
            self._set_status("Watching downloads")

    @staticmethod
    def _path_key(path: Path) -> str:
        try:
            return str(path.resolve()).casefold()
        except OSError:
            return str(path).casefold()

    def _is_generated_package_for_project(self, path: Path) -> bool:
        project = self.project
        if project is None or not self._valid_project(project):
            return False
        resolved = path.resolve()
        return any(resolved == candidate for candidate, _ in generated_packages(project.resolve()))

    def _enqueue_download_zip(self, path: Path) -> None:
        if path.suffix.lower() != ".zip" or not path.is_file():
            return
        if self._is_generated_package_for_project(path):
            return
        key = self._path_key(path)
        if key in self._download_queue_keys:
            return
        if self._pending_zip is not None and self._path_key(self._pending_zip) == key:
            return
        self._download_queue.append(path)
        self._download_queue_keys.add(key)
        self._drain_download_queue()

    def _drain_download_queue(self) -> None:
        if self.worker_thread is not None or self._review_dialog_active:
            return
        project = self.project
        if project is None or not self._valid_project(project):
            return
        while self._download_queue:
            path = self._download_queue.pop(0)
            self._download_queue_keys.discard(self._path_key(path))
            if not path.is_file() or path.suffix.lower() != ".zip":
                continue
            self._analysis_source = "download"
            self._start_zip_analysis(path)
            return

    def _poll_download_monitor(self) -> None:
        ready = self._download_monitor.poll()
        for path in ready:
            self._enqueue_download_zip(path)
        if ready and self.worker_thread is None and self._download_queue:
            self._drain_download_queue()

    def _build(self):
        root = QWidget()
        self.setCentralWidget(root)
        layout = QVBoxLayout(root)
        layout.setContentsMargins(30, 26, 30, 26)
        layout.setSpacing(18)

        header = QHBoxLayout()
        header.setSpacing(16)
        title_block = QHBoxLayout()
        title_block.setSpacing(10)
        title = QLabel("LLM Drop-In")
        title.setObjectName("WindowTitle")
        set_style_class(title, "title")
        self._window_title_label = title
        title_block.addWidget(title, 0, Qt.AlignmentFlag.AlignTop)
        version = QLabel(f"v{__version__}")
        version.setObjectName("AppVersion")
        set_style_class(version, "subtle")
        self._version_label = version
        title_block.addWidget(version, 0, Qt.AlignmentFlag.AlignTop)
        title_block.addStretch()
        header.addLayout(title_block, 1)

        # The built-in QToolButton menu subcontrol gets awkward quickly: its
        # arrow sizing is style-dependent, while the clickable menu-button
        # region is separate from the main text layout. Use a real split
        # button instead so the hit target, padding, and arrow glyph are all
        # explicit and stable.
        self.package_button = QWidget()
        self.package_button.setObjectName("PackageButton")
        set_style_class(self.package_button, "primary-button")
        package_button_layout = QHBoxLayout(self.package_button)
        package_button_layout.setContentsMargins(0, 0, 0, 0)
        package_button_layout.setSpacing(0)

        self.package_main_button = QPushButton("Create ZIP")
        self.package_main_button.setObjectName("PackageMainButton")
        set_style_class(self.package_main_button, "primary-button")
        self.package_main_button.setMinimumHeight(40)
        self.package_main_button.setToolTip(
            "Create a ZIP from the current working tree."
        )
        self.package_main_button.clicked.connect(
            lambda _checked=False: self._create_package(PACKAGE_WORKTREE)
        )
        package_button_layout.addWidget(self.package_main_button)

        self.package_menu_button = QPushButton("▼")
        self.package_menu_button.setObjectName("PackageMenuButton")
        set_style_class(self.package_menu_button, "primary-button")
        self.package_menu_button.setFixedSize(28, 40)
        self.package_menu_button.setToolTip(
            "Choose what to include in the project ZIP."
        )
        package_menu = PackageMenu(self.package_menu_button)
        for scope, text in (
            (PACKAGE_WORKTREE, "Create from working tree"),
            (PACKAGE_WORKTREE_IGNORED,
             "Create from working tree (include ignored files)"),
            (PACKAGE_STAGED, "Create from staged state"),
            (PACKAGE_HEAD, "Create from HEAD"),
        ):
            action = QAction(text, self)
            action.setData(scope)
            action.triggered.connect(
                lambda _checked=False, scope=scope: self._create_package(scope)
            )
            package_menu.addAction(action)
        package_menu.addSeparator()
        self.placeholder_toggle = package_menu.addAction("Use image placeholders")
        self.placeholder_toggle.setCheckable(True)
        self.placeholder_toggle.setToolTip(
            "Export supported images as blank files with the same names, formats and pixel dimensions. "
            "LLM Drop-In skips marked placeholders on import."
        )
        package_menu.setToolTipsVisible(True)
        self.placeholder_toggle.triggered.connect(self._set_placeholder_mode)
        self.package_menu_button.clicked.connect(
            lambda _checked=False: package_menu.popup(
                self.package_menu_button.mapToGlobal(
                    QPoint(0, self.package_menu_button.height())
                )
            )
        )
        package_button_layout.addWidget(self.package_menu_button)
        header.addWidget(self.package_button)
        layout.addLayout(header)

        body = QWidget()
        body_layout = QHBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(16)

        main_column = QVBoxLayout()
        main_column.setContentsMargins(0, 0, 0, 0)
        main_column.setSpacing(14)

        project_card = QFrame()
        project_card.setObjectName("SectionCard")
        set_style_class(project_card, "surface")
        project_layout = QVBoxLayout(project_card)
        project_layout.setContentsMargins(18, 16, 18, 16)
        project_layout.setSpacing(10)
        project_header = QHBoxLayout()
        project_title = QLabel("Project")
        project_title.setObjectName("CardTitle")
        set_style_class(project_title, "card-title")
        project_header.addWidget(project_title)
        project_header.addStretch()
        project_layout.addLayout(project_header)
        project_row = QHBoxLayout()
        project_row.setSpacing(10)
        self.project_picker = QComboBox()
        set_style_class(self.project_picker, "input")
        self.project_picker.setMinimumHeight(40)
        self.project_picker.setPlaceholderText("No recent project")
        self.project_picker.currentIndexChanged.connect(
            self._select_recent_project)
        project_row.addWidget(self.project_picker, 1)
        choose = QPushButton("Choose folder")
        choose.setObjectName("SecondaryButton")
        set_style_class(choose, "secondary-button")
        choose.setMinimumHeight(40)
        choose.clicked.connect(self.choose_project)
        project_row.addWidget(choose)
        project_layout.addLayout(project_row)

        monitor_row = QHBoxLayout()
        monitor_row.setSpacing(8)
        self.download_monitor_toggle = QCheckBox("Watch downloads")
        self.download_monitor_toggle.setObjectName("DownloadMonitorToggle")
        set_style_class(self.download_monitor_toggle, "check-option")
        self.download_monitor_toggle.setToolTip(
            "Watch the selected folder for newly downloaded ZIPs. "
            "The app waits for the file to finish downloading before "
            "analyzing it for the current project."
        )
        self.download_monitor_toggle.setChecked(
            bool(self.settings.get("download_monitor_enabled", False))
        )
        self.download_monitor_toggle.toggled.connect(
            self._download_monitor_toggled
        )
        monitor_row.addWidget(self.download_monitor_toggle)

        self.download_folder = QLineEdit()
        self.download_folder.setReadOnly(True)
        self.download_folder.setMinimumHeight(34)
        set_style_class(self.download_folder, "input")
        self.download_folder.setText(
            str(self.settings.get("download_folder")
                or (Path.home() / "Downloads"))
        )
        monitor_row.addWidget(self.download_folder, 1)

        self.download_folder_button = QPushButton("Choose…")
        self.download_folder_button.setObjectName("SecondaryButton")
        set_style_class(self.download_folder_button, "secondary-button")
        self.download_folder_button.setMinimumHeight(34)
        self.download_folder_button.clicked.connect(
            self._choose_download_folder)
        monitor_row.addWidget(self.download_folder_button)
        project_layout.addLayout(monitor_row)

        main_column.addWidget(project_card)
        self._refresh_recent_projects()

        import_card = QFrame()
        import_card.setObjectName("SectionCard")
        set_style_class(import_card, "surface")
        import_layout = QVBoxLayout(import_card)
        import_layout.setContentsMargins(18, 16, 18, 16)
        import_layout.setSpacing(10)
        import_header = QHBoxLayout()
        import_title = QLabel("Import")
        import_title.setObjectName("CardTitle")
        set_style_class(import_title, "card-title")
        import_header.addWidget(import_title)
        import_header.addStretch()
        import_layout.addLayout(import_header)
        self.drop = DropArea(self.receive_zip)
        self.drop.setMinimumHeight(220)
        import_layout.addWidget(self.drop)
        main_column.addWidget(import_card, 1)

        self.package_artifact_host = QWidget()
        self.package_artifact_layout: QVBoxLayout = QVBoxLayout(
            self.package_artifact_host
        )
        self.package_artifact_layout.setContentsMargins(0, 0, 0, 0)
        self.package_artifact_layout.setSpacing(0)
        self.package_artifact_host.hide()
        main_column.addWidget(self.package_artifact_host)

        status_bar = QFrame()
        status_bar.setObjectName("AppStatusBar")
        status_layout = QHBoxLayout(status_bar)
        status_layout.setContentsMargins(2, 2, 2, 0)
        status_layout.setSpacing(9)
        self.status_dot: QLabel = QLabel("●")
        self.status_dot.setObjectName("StatusDot")
        set_style_class(self.status_dot, "status-dot")
        status_layout.addWidget(self.status_dot)
        self.status = QLabel("Select a project folder to get started.")
        self.status.setObjectName("AppStatus")
        set_style_class(self.status, "app-status")
        self.status.setWordWrap(True)
        status_layout.addWidget(self.status, 1)
        self.progress = QProgressBar()
        set_style_class(self.progress, "progress")
        self.progress.setRange(0, 0)
        self.progress.setFixedHeight(4)
        self.progress.setTextVisible(False)
        self.progress.setMaximumWidth(170)
        self.progress.hide()
        status_layout.addWidget(self.progress)
        main_column.addWidget(status_bar)

        history_card = QFrame()
        history_card.setObjectName("HistorySidebar")
        set_style_class(history_card, "surface-sidebar")
        history_card.setMinimumWidth(320)
        history_layout = QVBoxLayout(history_card)
        history_layout.setContentsMargins(16, 16, 16, 14)
        history_layout.setSpacing(10)

        history_header = QVBoxLayout()
        history_header.setSpacing(2)
        history_title = QLabel("Recent imports")
        history_title.setObjectName("CardTitle")
        set_style_class(history_title, "card-title")
        history_header.addWidget(history_title)
        history_layout.addLayout(history_header)

        self.history = QListWidget()
        set_style_class(self.history, "list")
        self.history.itemSelectionChanged.connect(
            self._history_selection_changed)
        # Double-click intentionally has no destructive action.
        self.history.setFrameShape(QFrame.Shape.NoFrame)
        self.history.setAlternatingRowColors(False)
        self.history.setVerticalScrollMode(
            QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.history.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.history.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.history.setUniformItemSizes(False)
        self.history.setWordWrap(False)
        self.history.setMouseTracking(True)
        self.history.setSpacing(2)
        self.history.setContextMenuPolicy(
            Qt.ContextMenuPolicy.CustomContextMenu)
        self.history.customContextMenuRequested.connect(
            self._history_context_menu)
        self.history_delegate = HistoryItemDelegate(self.history)
        self.history.setItemDelegate(self.history_delegate)
        # Watch folders so moving a ZIP back also clears its warning.
        self._history_sources = QFileSystemWatcher(self.history)
        self._history_sources.directoryChanged.connect(self._refresh_history_sources)
        history_layout.addWidget(self.history, 1)

        self.history_empty = QLabel("No recent imports for this project.")
        self.history_empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.history_empty.setWordWrap(True)
        self.history_empty.setMinimumHeight(40)
        set_style_class(self.history_empty, "subtle")
        history_layout.addWidget(self.history_empty)

        self.undo = QPushButton("Undo selected import")
        self.undo.setObjectName("SecondaryButton")
        set_style_class(self.undo, "secondary-button")
        self.undo.setMinimumHeight(38)
        self.undo.setEnabled(False)
        self.undo.setToolTip(
            "Revert the selected import while the imported files are still unchanged."
        )
        self.undo.clicked.connect(self._undo_history_item)
        history_layout.addWidget(self.undo)

        body_layout.addLayout(main_column, 3)
        body_layout.addWidget(history_card, 2)
        layout.addWidget(body, 1)

    def _theme_changed(self, _palette=None):
        self._theme_tokens = apply_theme(self)
        # Keep the smaller version label's text baseline aligned with the title.
        version_top = max(
            0,
            self._window_title_label.fontMetrics().ascent()
            - self._version_label.fontMetrics().ascent(),
        )
        self._version_label.setContentsMargins(0, version_top, 0, 0)
        if hasattr(self, "history_delegate"):
            self.history_delegate.set_tokens(self._theme_tokens)
            self.history.viewport().update()
        app = QApplication.instance()
        tooltip_controller = app.property(
            "tooltipController") if app is not None else None
        if tooltip_controller is not None and hasattr(tooltip_controller, "refresh_theme"):
            tooltip_controller.refresh_theme()
        self._apply_status_dot_style(self._theme_tokens)

    def _apply_status_dot_style(self, tokens):
        style_class = self.status_dot.property("styleClass")
        if style_class == "status-dot-error":
            color = tokens.danger_fg
        elif style_class == "status-dot-active":
            color = tokens.info_fg
        else:
            color = tokens.success_fg
        palette = self.status_dot.palette()
        palette.setColor(palette.ColorRole.WindowText, color)
        self.status_dot.setPalette(palette)

    def _cleanup_stale_transactions(self):
        active_ids = reconcile_import_history()
        cleanup_orphaned_transactions(active_ids)

    def _history_for_current_project(self) -> list[HistoryEntry]:
        if self.project is None or not self._valid_project(self.project):
            return []
        return get_history_for_project(self.project)

    def _set_status(self, text: str, *, active: bool = False, error: bool = False):
        self.status.setText(text)
        if error:
            set_style_class(self.status_dot, "status-dot-error")
        elif active:
            set_style_class(self.status_dot, "status-dot-active")
        else:
            set_style_class(self.status_dot, "status-dot")
        tokens = getattr(self, "_theme_tokens", None)
        if tokens is not None:
            self._apply_status_dot_style(tokens)

    def _set_placeholder_mode(self, enabled: bool):
        if self.project is None:
            return
        projects = self.settings.get("placeholder_projects", [])
        if not isinstance(projects, list):
            projects = []
        key = self._path_key(self.project)
        projects = [p for p in projects if isinstance(p, str) and p != key]
        if enabled:
            projects.append(key)
        self.settings["placeholder_projects"] = projects
        save_settings(self.settings)

    def _sync_placeholder_mode(self):
        projects = self.settings.get("placeholder_projects", [])
        enabled = bool(self.project and isinstance(projects, list)
                       and self._path_key(self.project) in projects)
        self.placeholder_toggle.setEnabled(self.project is not None)
        self.placeholder_toggle.setChecked(enabled)

    def _refresh(self):
        self._clear_package_artifact()
        if self.project and self.project.exists() and self.project.is_dir():
            self._refresh_recent_projects()
            self._sync_placeholder_mode()
            self._restore_latest_package()
            if not self.progress.isVisible():
                self._set_status("Ready")
            if self._download_queue and self.worker_thread is None:
                QTimer.singleShot(0, self._drain_download_queue)
        else:
            self.project = None
            self._sync_placeholder_mode()
            self._refresh_recent_projects()
            if not self.progress.isVisible():
                self._set_status("Select a project folder to get started.")
        self._refresh_import_history()

    def _refresh_import_history(self):
        selected_id = None
        current = self.history.currentItem() if hasattr(self, "history") else None
        current_entry = current.data(
            Qt.ItemDataRole.UserRole) if current else None
        if isinstance(current_entry, HistoryEntry):
            selected_id = current_entry.id

        self.history.clear()
        entries = self._history_for_current_project()
        self.history_empty.setVisible(not entries)
        folders = {
            str(Path(entry.source_zip_path).parent)
            for entry in entries if entry.source_zip_path
        }
        watched = set(self._history_sources.directories())
        if removed := watched - folders:
            self._history_sources.removePaths(list(removed))
        if added := folders - watched:
            self._history_sources.addPaths(list(added))
        selected_row = -1
        for row_index, entry in enumerate(entries):
            item = self._make_history_item(entry)
            self.history.addItem(item)
            if entry.id == selected_id:
                selected_row = row_index
        if selected_row >= 0:
            self.history.setCurrentRow(selected_row)
        elif entries:
            self.history.clearSelection()
        self._history_selection_changed()

    def _make_history_item(self, entry: HistoryEntry) -> QListWidgetItem:
        item = QListWidgetItem(entry.source_zip_name)
        item.setData(Qt.ItemDataRole.UserRole, entry)
        self._update_history_source(item, entry)
        return item

    def _refresh_history_sources(self):
        changed = False
        for row in range(self.history.count()):
            item = self.history.item(row)
            entry = item.data(Qt.ItemDataRole.UserRole)
            if self._update_history_source(item, entry):
                changed = True
        if changed:
            # Repainting alone leaves subsequent rows at their old positions.
            self.history.doItemsLayout()

    @staticmethod
    def _update_history_source(item: QListWidgetItem, entry: HistoryEntry) -> bool:
        missing = not (entry.source_zip_path and Path(entry.source_zip_path).is_file())
        if item.data(HistoryItemDelegate.SOURCE_MISSING_ROLE) == missing:
            return False
        item.setData(HistoryItemDelegate.SOURCE_MISSING_ROLE, missing)
        counts = HistoryItemDelegate._counts(entry)
        status_description = HistoryItemDelegate._status_description(entry)
        timestamp = HistoryItemDelegate._exact_timestamp(entry)
        source_path = entry.source_zip_path or "(source path unavailable)"

        tooltip = (
            f"<b>{escape(entry.source_zip_name)}</b><br>"
            f"{escape(counts)}<br>"
            f"{escape(timestamp)} · {escape(status_description)}<br>"
            f"{escape(source_path)}"
        )
        if missing:
            tooltip += "<br>Source ZIP is no longer available; history is retained."
        item.setToolTip(tooltip)
        return True

    def _history_context_menu(self, position):
        item = self.history.itemAt(position)
        if item is None:
            return
        self.history.setCurrentItem(item)
        entry = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(entry, HistoryEntry):
            return

        menu = QMenu(self)
        undo_action = menu.addAction("Undo import")
        undo_action.setEnabled(entry.can_undo and self.worker_thread is None)
        if entry.state == "UNDONE":
            undo_action.setText("Undo import (already undone)")
        elif entry.is_noop:
            undo_action.setText("Undo import (no file changes)")
            undo_action.setEnabled(False)
        elif entry.undo_state == "FAILED":
            undo_action.setText("Undo import (previous attempt failed)")
        elif entry.undo_state != "AVAILABLE":
            undo_action.setText("Undo import (undo data unavailable)")
        undo_action.triggered.connect(self._undo_history_item)

        menu.addSeparator()
        remove_action = menu.addAction("Remove from history")
        remove_action.setEnabled(self.worker_thread is None)
        remove_action.triggered.connect(
            lambda _checked=False, history_id=entry.id: self._remove_history_item(
                history_id)
        )
        menu.exec(self.history.viewport().mapToGlobal(position))

    def _remove_history_item(self, history_id: str):
        entry = None
        for index in range(self.history.count()):
            item = self.history.item(index)
            candidate = item.data(Qt.ItemDataRole.UserRole)
            if isinstance(candidate, HistoryEntry) and candidate.id == history_id:
                entry = candidate
                break
        if entry is None or self.worker_thread is not None:
            return

        if entry.can_undo:
            answer = QMessageBox.question(
                self,
                "Remove import history entry",
                (
                    f"Remove {entry.source_zip_name!r} from Recent imports?\n\n"
                    "This does not change the imported files, but it will permanently discard "
                    "the data needed to undo this import."
                ),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return

        if not remove_history_entry(history_id):
            return
        self._refresh_import_history()

    def _restore_latest_package(self):
        project = self.project
        if project is None or not self._valid_project(project):
            return
        result = discover_latest_package(project)
        if result is None:
            return
        self._package_artifact = DraggableArchive(
            result, self.package_artifact_host)
        self.package_artifact_layout.addWidget(self._package_artifact)
        # The archive surface is created after the main window's initial theme
        # pass, so explicitly theme this new widget subtree.
        apply_theme(self._package_artifact)
        self.package_artifact_host.show()

    def _history_selection_changed(self):
        row = self.history.currentItem()
        entry = row.data(Qt.ItemDataRole.UserRole) if row else None
        can_undo = isinstance(entry, HistoryEntry) and entry.can_undo
        self.undo.setEnabled(can_undo and self.worker_thread is None)

    def _clear_package_artifact(self):
        if self._package_artifact is not None:
            layout = self.package_artifact_host.layout()
            if layout is not None:
                layout.removeWidget(self._package_artifact)
            self._package_artifact.setParent(None)
            self._package_artifact.deleteLater()
            self._package_artifact = None
        if hasattr(self, "package_artifact_host"):
            self.package_artifact_host.hide()

    @staticmethod
    def _format_package_status(result: PackageResult) -> str:
        return (
            f"Created {result.path.name} · {result.files:,} files · "
            f"{format_bytes(result.size_bytes)}"
        )

    def _create_package(self, scope: str):
        if self.worker_thread is not None:
            return
        project = self.project
        if project is None or not project.exists() or not project.is_dir():
            QMessageBox.warning(
                self,
                "No project",
                "Select a project folder first.",
            )
            return

        self._worker_kind = "package"
        self.package_button.setEnabled(False)
        self.drop.setEnabled(False)
        self.progress.show()

        scope_text = {
            PACKAGE_WORKTREE: "working tree",
            PACKAGE_STAGED: "staged state",
            PACKAGE_HEAD: "HEAD",
        }.get(scope, scope)
        self._set_status(f"Creating ZIP from {scope_text}…", active=True)

        self.worker_thread = QThread(self)
        self.worker = PackageWorker(project, scope, self.placeholder_toggle.isChecked())
        self.worker.moveToThread(self.worker_thread)
        self.worker.succeeded.connect(self._package_succeeded)
        self.worker.failed.connect(self._package_failed)
        self.worker_thread.started.connect(self.worker.run)
        self.worker.finished.connect(self.worker_thread.quit)
        self.worker_thread.finished.connect(self._worker_finished)
        self._history_selection_changed()
        self.worker_thread.start()

    def _package_succeeded(self, result: PackageResult):
        self._clear_package_artifact()
        self._package_artifact = DraggableArchive(
            result, self.package_artifact_host)
        self.package_artifact_layout.addWidget(self._package_artifact)
        # The archive surface is created after the main window's initial theme
        # pass, so explicitly theme this new widget subtree.
        apply_theme(self._package_artifact)
        self.package_artifact_host.show()

        if result.retained_images:
            noun = "image" if result.retained_images == 1 else "images"
            warning = f"Included {result.retained_images:,} {noun} unchanged because conversion was unavailable"
            if result.missing:
                warning += f" · {len(result.missing):,} missing"
            self._set_status(warning, error=True)
        elif result.missing:
            self._set_status(
                self._format_package_status(result)
                + f" · {len(result.missing):,} missing on disk",
                error=True,
            )
        else:
            self._set_status(self._format_package_status(result))

    def _package_failed(self, message: str):
        QMessageBox.critical(self, "Could not create ZIP", message)
        self._set_status("ZIP creation failed", error=True)

    def choose_project(self):
        path = QFileDialog.getExistingDirectory(
            self,
            "Select project folder",
            str(self.project) if self.project else str(Path.home()),
        )
        if not path:
            return
        self.project = Path(path).resolve()
        self._clear_package_artifact()
        remember_project(self.settings, self.project)
        save_settings(self.settings)
        self._refresh_recent_projects()
        self._refresh()

    def receive_zip(self, path: Path | None):
        if self.worker_thread is not None:
            return
        self._analysis_source = "manual"
        if path is None:
            default_folder = Path(
                self.settings.get("download_folder")
                or (Path.home() / "Downloads")
            ).expanduser()
            if not default_folder.is_dir():
                default_folder = Path.home()
            path_str, _ = QFileDialog.getOpenFileName(
                self, "Select LLM ZIP", str(default_folder), "ZIP files (*.zip)")
            if not path_str:
                return
            path = Path(path_str)
        project = self.project
        if project is None or not project.exists() or not project.is_dir():
            QMessageBox.warning(self, "No project",
                                "Select a project folder first.")
            return
        if path.suffix.lower() != ".zip":
            QMessageBox.warning(self, "Invalid file",
                                "Please select a ZIP archive.")
            return
        self._start_zip_analysis(path)

    def _start_zip_analysis(self, path: Path) -> None:
        project = self.project
        if project is None or not project.exists() or not project.is_dir():
            return
        if not path.is_file() or path.suffix.lower() != ".zip":
            return
        self._pending_zip = path
        self._worker_kind = "analyze"
        self.drop.setEnabled(False)
        self.progress.show()
        prefix = "downloaded " if self._analysis_source == "download" else ""
        self._set_status(f"Analyzing {prefix}{path.name}…", active=True)
        self.worker_thread = QThread(self)
        self.worker = ZipWorker(path, project)
        self.worker.moveToThread(self.worker_thread)
        self.worker_thread.started.connect(self.worker.run)
        self.worker.analyzed.connect(self._analysis_ready)
        self.worker.failed.connect(self._analysis_failed)
        self.worker.finished.connect(self.worker_thread.quit)
        self.worker_thread.finished.connect(self._worker_finished)
        self._history_selection_changed()
        self.worker_thread.start()

    def _worker_finished(self):
        if self.worker:
            self.worker.deleteLater()
        if self.worker_thread:
            self.worker_thread.deleteLater()
        self.worker = None
        self.worker_thread = None
        self.progress.hide()
        self.drop.setEnabled(True)
        self.package_button.setEnabled(True)
        self._worker_kind = None
        self._history_selection_changed()
        if self._download_queue:
            QTimer.singleShot(0, self._drain_download_queue)

    def _analysis_failed(self, message: str):
        if self._analysis_source == "download":
            self._set_status(
                "Downloaded ZIP could not be analyzed", error=True)
        else:
            QMessageBox.critical(self, "Could not analyze ZIP", message)
            self._set_status("Analysis failed", error=True)

    def _analysis_ready(self, path, project, analysis: ImportAnalysis, included_plan):
        if project != self.project:
            self._pending_zip = None
            self._set_status("Project changed during analysis. Select the ZIP again.")
            return
        if project is None or not project.exists() or not project.is_dir():
            QMessageBox.warning(self, "No project",
                                "Select a project folder first.")
            return
        candidates = analysis.filtered_candidates
        included_candidates = analysis.included_candidates
        detection_candidates = candidates or included_candidates
        if not detection_candidates and analysis.skipped_placeholders and not analysis.archive_hashes:
            self._pending_zip = None
            noun = "placeholder" if analysis.skipped_placeholders == 1 else "placeholders"
            self._set_status(
                f"Nothing to import · {analysis.skipped_placeholders:,} image {noun} skipped"
            )
            return
        if not detection_candidates:
            if self._analysis_source == "download":
                self._set_status(
                    "Downloaded ZIP has no usable project structure", error=True)
            else:
                QMessageBox.warning(
                    self,
                    "No usable structure",
                    "The ZIP does not contain any safe file paths that can be mapped into this project.",
                )
            return

        match = assess_project_match(analysis)
        automatic = self._analysis_source == "download"
        handling = project_match_handling(match.level, automatic=automatic)

        if handling == ProjectMatchHandling.DISCARD:
            self._pending_zip = None
            self._set_status(
                "Downloaded ZIP was discarded: it does not appear to belong to this project"
            )
            return

        if handling == ProjectMatchHandling.WARN:
            if match.level == ProjectMatchLevel.UNLIKELY:
                title = "ZIP may belong to another project"
                message = (
                    "This ZIP does not contain meaningful evidence that it belongs to the current project.\n\n"
                    f"{match.reason}\n\n"
                    "Import it anyway?"
                )
                default = QMessageBox.StandardButton.No
            else:
                title = "ZIP project match is uncertain"
                message = (
                    "This downloaded ZIP may belong to the current project, but the match is uncertain.\n\n"
                    f"{match.reason}\n\n"
                    "Continue to the import review?"
                )
                default = QMessageBox.StandardButton.Yes

            answer = QMessageBox.warning(
                self,
                title,
                message,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                default,
            )
            if answer != QMessageBox.StandardButton.Yes:
                self._pending_zip = None
                self._set_status(
                    "Download discarded" if automatic else "Import cancelled"
                )
                return

        best = detection_candidates[0]
        ties = [c for c in detection_candidates if (
            c.considered_count, c.unchanged_count, c.mapped_count, round(
                c.score, 6)
        ) == (
            best.considered_count, best.unchanged_count, best.mapped_count, round(
                best.score, 6)
        )]
        if len(ties) > 1 and best.prefix != ties[1].prefix:
            if self._analysis_source == "download":
                self._set_status(
                    "Downloaded ZIP has ambiguous project structure", error=True)
            else:
                QMessageBox.warning(self, "Ambiguous ZIP structure",
                                    "More than one ZIP root fits the project equally well. The import was not applied.")
                self._set_status("Waiting for another archive")
            return
        plan, gitignored_plan = [], []
        for item in included_plan:
            if item.archive_path in analysis.ignored_archive_paths:
                gitignored_plan.append(item)
            else:
                plan.append(item)
        if not included_plan:
            if self._analysis_source == "download":
                self._set_status("Downloaded ZIP contains nothing to import")
            else:
                QMessageBox.warning(self, "Nothing to import",
                                    "No files were found after the detected ZIP root.")
                self._set_status("Nothing to import")
            return
        dialog = ImportPreviewDialog(
            project, project.name, best.prefix, plan, included_plan,
            gitignored_plan, path, self, skipped_placeholders=analysis.skipped_placeholders)
        self._review_dialog_active = True
        try:
            accepted = dialog.exec() == QDialog.DialogCode.Accepted
        finally:
            self._review_dialog_active = False
            dialog.deleteLater()
        if not accepted:
            self._set_status(
                "Download analysis cancelled" if self._analysis_source == "download" else "Import cancelled")
            self._pending_zip = None
            if self._download_queue:
                QTimer.singleShot(0, self._drain_download_queue)
            return
        selected = dialog.selected
        self._pending_zip = path
        self._pending_plan = selected
        self._worker_kind = "import"
        self.drop.setEnabled(False)
        self.progress.show()
        self._set_status(f"Applying {len(selected)} files…", active=True)
        self.worker_thread = QThread(self)
        self.worker = ImportWorker(path, project, selected)
        self.worker.moveToThread(self.worker_thread)
        self.worker_thread.started.connect(self.worker.run)
        self.worker.succeeded.connect(self._import_succeeded)
        self.worker.failed.connect(self._import_failed)
        self.worker.finished.connect(self.worker_thread.quit)
        self.worker_thread.finished.connect(self._worker_finished)
        self._history_selection_changed()
        self.worker_thread.start()

    def _import_succeeded(self, applied: int, transaction_id):
        path = self._pending_zip
        plan = self._pending_plan or []
        if path and self.project:
            self._cleanup_stale_transactions()
            self._refresh_import_history()
            self._set_status(f"Imported {applied} files from {path.name}")
        self._pending_zip = None
        self._pending_plan = None
        self._analysis_source = "manual"

    def _undo_history_item(self):
        if self.worker_thread is not None:
            return
        row = self.history.currentItem()
        if row is None:
            return
        entry = row.data(Qt.ItemDataRole.UserRole)
        if not isinstance(entry, HistoryEntry) or not entry.can_undo:
            return
        transaction_id = entry.transaction_id
        if not transaction_id:
            return
        if QMessageBox.question(
            self,
            "Undo import",
            "Undo this import? The current files must still match the imported versions.",
        ) != QMessageBox.StandardButton.Yes:
            return
        try:
            restored = undo_import(transaction_id)
        except Exception as exc:
            if isinstance(exc, ValueError) and str(exc) == "Import transaction no longer exists.":
                mark_undo_unavailable(entry.id)
                status = "Undo data is no longer available"
            else:
                record_undo_failure(entry.id)
                status = "Undo failed; the import remains applied"
            QMessageBox.critical(self, "Cannot undo import", str(exc))
            self._cleanup_stale_transactions()
            self._refresh_import_history()
            self._set_status(status, error=True)
            return
        self._cleanup_stale_transactions()
        self._refresh_import_history()
        self._set_status(f"Undid import: restored {restored} files")

    def _import_failed(self, message: str):
        QMessageBox.critical(
            self,
            "Import failed",
            f"The import was rolled back because of an error:\n\n{message}",
        )
        self._set_status("Import rolled back", error=True)
        self._pending_zip = None
        self._pending_plan = None

    def closeEvent(self, event):
        self._download_monitor.stop()
        if self._download_monitor_timer is not None:
            self._download_monitor_timer.stop()
        super().closeEvent(event)
