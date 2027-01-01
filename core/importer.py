from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
import os
import shutil
import subprocess
import tempfile
import uuid
import zipfile

from .file_io import hash_file, hash_stream, read_manifest, write_json_atomic
from .import_history import (
    UNDO_UNAVAILABLE,
    build_history_entry,
    record_applied_import,
    mark_undone,
    has_history_entry,
)
from .placeholders import ExportOnly, import_digest
from .settings import TRANSACTION_DIR
from .zip_analyzer import ZipEntry, relative_after_prefix, validate_relative_path


@dataclass(frozen=True)
class ImportItem:
    archive_path: str
    target_path: Path
    action: str  # new / replace / unchanged / conflict
    size: int
    old_hash: str | None = None
    new_hash: str | None = None


def make_plan(
    entries: list[ZipEntry],
    prefix: str,
    project_root: Path,
    *,
    existing_files: dict[str, tuple[Path, str | None]] | None = None,
    archive_hashes: dict[str, str] | None = None,
) -> list[ImportItem]:
    root = project_root.resolve()
    plan: list[ImportItem] = []
    destinations: set[str] = set()
    cache = existing_files if existing_files is not None else {}

    for entry in entries:
        if entry.is_dir:
            continue
        rel = relative_after_prefix(entry.archive_path, prefix)
        if not rel:
            continue
        rel_path = validate_relative_path(rel)
        key = rel.replace("\\", "/").casefold()
        if key in destinations:
            raise ValueError(
                f"Multiple ZIP entries map to the same destination: {rel}")
        destinations.add(key)
        target = (root / Path(*rel_path.parts)).resolve()
        try:
            target.relative_to(root)
        except ValueError as exc:
            raise ValueError(
                f"Destination escapes project root: {rel}") from exc
        if target.exists() and (target.is_symlink() or not target.is_file()):
            raise ValueError(f"Destination is not a regular file: {rel}")

        cached = cache.get(key)
        if cached is None:
            if target.is_file() and not target.is_symlink():
                cached = (target, hash_file(target))
                cache[key] = cached
        elif cached[1] is None:
            cached = (cached[0], hash_file(cached[0]))
            cache[key] = cached

        existing_path = cached[0] if cached is not None else None
        old_hash = cached[1] if cached is not None else None
        new_hash = archive_hashes.get(
            entry.archive_path) if archive_hashes else None
        if existing_path is None:
            action = "new"
        elif new_hash is not None and old_hash == new_hash:
            action = "unchanged"
        else:
            action = "replace"
        plan.append(
            ImportItem(
                entry.archive_path,
                target,
                action,
                entry.size,
                old_hash=old_hash,
                new_hash=new_hash,
            )
        )
    return plan


def enrich_plan_hashes(zip_path: Path, plan: list[ImportItem]) -> list[ImportItem]:
    with zipfile.ZipFile(zip_path) as zf:
        enriched: list[ImportItem] = []
        for item in plan:
            with zf.open(item.archive_path, "r") as src:
                new_hash = hash_stream(src)
            action = item.action
            if item.old_hash and item.old_hash == new_hash:
                action = "unchanged"
            enriched.append(replace(item, action=action, new_hash=new_hash))
    return enriched


def unblock_file(path: Path) -> None:
    if os.name != "nt":
        return
    try:
        os.remove(f"{path}:Zone.Identifier")
        return
    except FileNotFoundError:
        return
    except OSError:
        pass
    try:
        subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
             "Unblock-File -LiteralPath $args[0]", str(path)],
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        pass


def _validate_current_state(item: ImportItem) -> None:
    target = item.target_path
    if item.old_hash is None:
        if target.exists() or target.is_symlink():
            raise RuntimeError(
                f"The destination appeared after analysis: {target}. Re-analyze the ZIP before importing."
            )
    else:
        if not target.exists() or target.is_symlink() or not target.is_file():
            raise RuntimeError(
                f"The destination changed after analysis: {target}. Re-analyze the ZIP before importing."
            )
        current_hash = hash_file(target)
        if current_hash != item.old_hash:
            raise RuntimeError(
                f"The destination was modified after analysis: {target}. Re-analyze the ZIP before importing."
            )


def _transaction_dir(transaction_id: str) -> Path:
    return TRANSACTION_DIR / transaction_id


def _persist_history_best_effort(entry) -> None:
    try:
        record_applied_import(entry)
    except Exception:
        # The transaction manifest remains the durable recovery source.
        pass


def _cleanup_transaction_files(manifest: dict | None) -> None:
    if not manifest:
        return
    for item in manifest.get("files", []):
        for key in ("backup", "staged"):
            raw = item.get(key)
            if not raw:
                continue
            try:
                Path(raw).unlink(missing_ok=True)
            except OSError:
                pass


def _restore_file(item: dict) -> bool:
    """Restore a single import, returning False if already restored."""
    target = Path(item["target"])
    old_hash = item.get("old_hash")
    if target.is_symlink() or (target.exists() and not target.is_file()):
        raise RuntimeError(f"Cannot restore a non-regular file: {target}")
    current = hash_file(target) if target.exists() else None
    if current == old_hash:
        return False
    if current is None or current != item.get("new_hash"):
        raise RuntimeError(f"Cannot undo because the file changed after import: {target}")
    if old_hash is None:
        target.unlink()
        return True

    # AppData and the project can be on different drives. Replace only
    # from a validated copy on the target volume, keeping the backup for retry.
    if not item.get("backup"):
        raise RuntimeError(f"Missing backup for {target}")
    backup = Path(item["backup"])
    if backup.is_symlink() or not backup.is_file():
        raise RuntimeError(f"Missing backup for {target}")
    fd, name = tempfile.mkstemp(dir=target.parent, prefix=".llm-dropin-", suffix=".tmp")
    os.close(fd)
    tmp = Path(name)
    try:
        shutil.copy2(backup, tmp)
        if hash_file(tmp) != old_hash:
            raise RuntimeError(f"Backup verification failed for {target}")
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    return True


def _recover_interrupted_transaction(transaction_dir: Path, manifest: dict) -> bool:
    """Return whether the transaction can safely be discarded."""
    status = manifest.get("status")
    if status in {"undoing", "needs_manual_recovery"}:
        return False
    if status not in {"staging", "committing", "rolling_back"}:
        return True

    files = manifest.get("files")
    if not isinstance(files, list):
        return False

    complete = True
    for item in reversed(files):
        if not isinstance(item, dict):
            complete = False
            continue
        if not (item.get("commit_started") or item.get("committed")):
            continue
        try:
            if item.get("staged") and Path(item["staged"]).exists():
                continue
            _restore_file(item)
        except (OSError, RuntimeError, KeyError, TypeError, ValueError):
            # Other files can still be rolled back independently.
            complete = False
            continue
        item["commit_started"] = False
        item["committed"] = False

    if not complete:
        manifest["status"] = "needs_manual_recovery"
        write_json_atomic(transaction_dir / "manifest.json", manifest)
    return complete


def cleanup_orphaned_transactions(active_ids: set[str] | None = None) -> int:
    """Remove transaction data no longer referenced by import history.

    Transaction backups are owned by the corresponding history entry. This
    keeps project-side .bak files from accumulating forever while preserving
    explicit undo for retained history entries.
    """
    active_ids = active_ids or set()
    if not TRANSACTION_DIR.is_dir():
        return 0
    removed = 0
    for transaction_dir in TRANSACTION_DIR.iterdir():
        if not transaction_dir.is_dir() or transaction_dir.name in active_ids:
            continue
        manifest = read_manifest(transaction_dir / "manifest.json")
        if manifest and not _recover_interrupted_transaction(transaction_dir, manifest):
            continue
        _cleanup_transaction_files(manifest)
        shutil.rmtree(transaction_dir, ignore_errors=True)
        removed += 1
    return removed


def apply_import(
    zip_path: Path,
    plan: list[ImportItem],
    prefix: str | None = None,
    project_root: Path | None = None,
) -> tuple[int, str | None]:
    """Apply an import and retain only the undo state needed by history."""
    effective_plan = [item for item in plan if item.action != "unchanged"]
    if not effective_plan:
        if project_root is not None:
            # Even a no-op import needs a tiny durable recovery record. There
            # are no file backups and therefore nothing to undo, but a process
            # can still die while the history write is in flight. Keeping the
            # history record in a transaction manifest lets startup recover it.
            TRANSACTION_DIR.mkdir(parents=True, exist_ok=True)
            transaction_id = uuid.uuid4().hex
            transaction_dir = _transaction_dir(transaction_id)
            transaction_dir.mkdir()
            entry = build_history_entry(
                zip_path, project_root, plan, transaction_id=transaction_id
            )
            entry = replace(entry, undo_state=UNDO_UNAVAILABLE)
            manifest = {
                "id": transaction_id,
                "zip": str(zip_path),
                "project": str(project_root.resolve()),
                "history": entry.to_dict(),
                "files": [],
                "status": "history_only",
            }
            try:
                write_json_atomic(
                    transaction_dir / "manifest.json", manifest)
                _persist_history_best_effort(entry)
            finally:
                # A successfully persisted history row no longer needs the
                # recovery manifest. If the write failed, leave it in place
                # for startup reconciliation.
                if has_history_entry(entry.id):
                    shutil.rmtree(transaction_dir, ignore_errors=True)
        return 0, None

    for item in effective_plan:
        _validate_current_state(item)
    TRANSACTION_DIR.mkdir(parents=True, exist_ok=True)
    transaction_id = uuid.uuid4().hex
    transaction_dir = _transaction_dir(transaction_id)
    transaction_dir.mkdir()
    history = (
        build_history_entry(zip_path, project_root, plan,
                            transaction_id=transaction_id)
        if project_root is not None
        else None
    )
    manifest = {
        "id": transaction_id,
        "zip": str(zip_path),
        "project": str(project_root.resolve()) if project_root else None,
        "history": history.to_dict() if history is not None else None,
        "files": [],
        "status": "staging",
    }
    manifest_path = transaction_dir / "manifest.json"

    def save_manifest() -> None:
        write_json_atomic(manifest_path, manifest)

    try:
        for index, item in enumerate(effective_plan):
            target = item.target_path
            staged = target.with_name(
                f".{target.name}.llm-dropin-{transaction_id}-{index:08d}.tmp"
            )
            manifest["files"].append({
                "target": str(target),
                "backup": None,
                "staged": str(staged),
                "old_hash": item.old_hash,
                "new_hash": item.new_hash,
                "commit_started": False,
                "committed": False,
                "undone": False,
            })
        # Record all temporary paths before extracting anything.
        save_manifest()
        records = manifest["files"]
        with zipfile.ZipFile(zip_path) as zf:
            for index, (item, record) in enumerate(zip(effective_plan, records)):
                target = item.target_path
                target.parent.mkdir(parents=True, exist_ok=True)
                staged = Path(record["staged"])
                with zf.open(item.archive_path, "r") as src, staged.open("xb") as dst:
                    shutil.copyfileobj(src, dst, length=1024 * 1024)
                with staged.open("rb") as stream:
                    staged_hash = import_digest(stream)
                if isinstance(staged_hash, ExportOnly):
                    raise ValueError(f"Refusing to import {staged_hash.value}: {item.archive_path}")
                if item.new_hash and staged_hash != item.new_hash:
                    raise ValueError(f"Verification failed for {item.archive_path}")
                record["new_hash"] = staged_hash
                if item.old_hash is not None:
                    backup = transaction_dir / f"backup-{index:08d}{target.suffix}.bak"
                    shutil.copy2(target, backup)
                    if hash_file(backup) != item.old_hash:
                        raise RuntimeError(f"Destination changed during backup: {target}")
                    record["backup"] = str(backup)

        # One durable intent covers the batch. Atomic replacement consumes
        # the staged path, so recovery can identify untouched destinations.
        manifest["status"] = "committing"
        for record in records:
            record["commit_started"] = True
        save_manifest()
        for item, record in zip(effective_plan, records):
            _validate_current_state(item)
            target = item.target_path
            os.replace(Path(record["staged"]), target)
            record["staged"] = None
            record["committed"] = True
            unblock_file(target)

        manifest["status"] = "committed"
        save_manifest()
        if history is not None:
            _persist_history_best_effort(history)
        return len(effective_plan), transaction_id
    except Exception:
        manifest["status"] = "rolling_back"
        try:
            save_manifest()
        except OSError:
            # A failed manifest write must not prevent restoring the project.
            pass
        if not _recover_interrupted_transaction(transaction_dir, manifest):
            raise RuntimeError(
                f"Import rollback incomplete. Recovery files retained in {transaction_dir}"
            )
        _cleanup_transaction_files(manifest)
        shutil.rmtree(transaction_dir, ignore_errors=True)
        raise


def undo_import(transaction_id: str) -> int:
    transaction_dir = _transaction_dir(transaction_id)
    manifest = read_manifest(transaction_dir / "manifest.json")
    if manifest is None:
        raise ValueError("Import transaction no longer exists.")

    restored = 0
    files = manifest.get("files", [])
    manifest["status"] = "undoing"
    manifest_path = transaction_dir / "manifest.json"

    def save_manifest() -> None:
        write_json_atomic(manifest_path, manifest)

    # Restoration is idempotent. After interruption _restore_file recognizes
    # already restored content, including a removed newly added file.
    save_manifest()
    try:
        for item in reversed(files):
            if item.get("undone"):
                continue
            if _restore_file(item):
                restored += 1
            item["undone"] = True
    except Exception:
        save_manifest()
        raise

    manifest["status"] = "undone"
    save_manifest()
    history_payload = manifest.get("history")
    if isinstance(history_payload, dict):
        history_id = history_payload.get("id")
        if isinstance(history_id, str) and history_id:
            try:
                mark_undone(history_id)
            except Exception:
                # The manifest is authoritative recovery data if history persistence
                # is interrupted after the undo completes.
                pass
    return restored
