from __future__ import annotations

from pathlib import Path

from .file_io import read_json, write_json_atomic

APP_DIR = Path.home() / "AppData" / "Local" / "LLM-Drop-In"
SETTINGS_FILE = APP_DIR / "settings.json"
TRANSACTION_DIR = APP_DIR / "transactions"


def load_settings() -> dict:
    settings = read_json(SETTINGS_FILE)
    if not isinstance(settings, dict):
        settings = {}
    recent = settings.get("recent_projects", [])
    if not isinstance(recent, list):
        recent = []
    cleaned = []
    seen = set()
    for value in recent:
        if not isinstance(value, str) or not value:
            continue
        key = value.casefold()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(value)
    settings["recent_projects"] = cleaned[:15]
    if not isinstance(settings.get("project"), str):
        settings["project"] = cleaned[0] if cleaned else ""
    if not isinstance(settings.get("download_monitor_enabled"), bool):
        settings["download_monitor_enabled"] = False
    download_folder = settings.get("download_folder")
    if not isinstance(download_folder, str) or not download_folder:
        settings["download_folder"] = str(Path.home() / "Downloads")
    return settings


def remember_project(settings: dict, project: Path, limit: int = 15) -> None:
    path = str(project.resolve())
    recent = settings.get("recent_projects", [])
    if not isinstance(recent, list):
        recent = []
    recent = [
        value for value in recent
        if isinstance(value, str) and value.casefold() != path.casefold()
    ]
    settings["recent_projects"] = [path, *recent][:limit]
    settings["project"] = path


def save_settings(settings: dict) -> None:
    write_json_atomic(SETTINGS_FILE, settings)
