#!/usr/bin/env python3
"""
WAL-safe online SQLite backup, integrity verification, retention pruning, and restore.

Uses Python's sqlite3.Connection.backup() API so backups are transactionally
consistent even while the POS server is running in WAL mode (never raw file copy).

Usage:
    python scripts/backup_db.py
    python scripts/backup_db.py --backup-dir D:/POS-Backups --keep-days 30
    python scripts/backup_db.py --restore D:/POS-Backups/pos.backup-20261203-030000.db --target pos.db
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def verify_integrity(db_path: Path) -> list[str]:
    """Run PRAGMA integrity_check on ``db_path`` and return result messages."""
    path = Path(db_path)
    if not path.is_file():
        raise FileNotFoundError(f"Database file not found: {path}")
    conn = sqlite3.connect(str(path), timeout=30.0)
    try:
        rows = conn.execute("PRAGMA integrity_check").fetchall()
    finally:
        conn.close()
    messages = [str(row[0]) for row in rows]
    if messages != ["ok"]:
        raise RuntimeError(f"SQLite integrity check failed for {path}: {messages}")
    return messages


def _default_source_path() -> Path:
    from database import DATABASE_URL, resolve_sqlite_db_path

    db_path = resolve_sqlite_db_path(DATABASE_URL)
    if db_path is None:
        raise RuntimeError(
            f"Backup script only supports file-backed SQLite databases (got: {DATABASE_URL})"
        )
    return db_path


def _default_backup_dir(explicit: str | Path | None = None) -> Path:
    if explicit is not None and str(explicit).strip():
        p = Path(str(explicit).strip())
    elif os.getenv("POS_BACKUP_DIR", "").strip():
        p = Path(os.getenv("POS_BACKUP_DIR", "").strip())
    else:
        p = PROJECT_ROOT / "backups"
    return p.resolve() if p.is_absolute() else (PROJECT_ROOT / p).resolve()


def _next_backup_path(source: Path, backup_dir: Path, now: datetime) -> Path:
    stamp = now.strftime("%Y%m%d-%H%M%S")
    stem = source.stem or "pos"
    candidate = backup_dir / f"{stem}.backup-{stamp}.db"
    if not candidate.exists():
        return candidate
    for idx in range(1, 100):
        numbered = backup_dir / f"{stem}.backup-{stamp}-{idx:02d}.db"
        if not numbered.exists():
            return numbered
    raise FileExistsError(f"Could not allocate unique backup filename for stamp {stamp}")


def prune_old_backups(
    backup_dir: Path,
    *,
    stem: str,
    keep_days: int = 30,
    now: datetime | None = None,
) -> list[Path]:
    """Delete backup files matching ``<stem>.backup-*.db`` older than ``keep_days``."""
    if keep_days < 0:
        raise ValueError("keep_days must be >= 0")
    if not backup_dir.is_dir():
        return []
    reference_ts = (now or datetime.now(timezone.utc)).timestamp()
    cutoff_ts = reference_ts - (keep_days * 86400)
    removed: list[Path] = []
    for path in sorted(backup_dir.glob(f"{stem}.backup-*.db")):
        if not path.is_file():
            continue
        if path.stat().st_mtime < cutoff_ts:
            path.unlink()
            removed.append(path)
    return removed


def backup_sqlite(
    source_path: Path,
    backup_dir: Path,
    *,
    keep_days: int = 30,
    now: datetime | None = None,
) -> tuple[Path, list[Path]]:
    """Create a WAL-safe online backup, verify integrity, and prune old backups.

    Returns ``(backup_path, pruned_paths)``.
    """
    source = Path(source_path).resolve()
    if not source.is_file():
        raise FileNotFoundError(f"Source database file not found: {source}")

    target_dir = Path(backup_dir).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp_dt = now or datetime.now()
    target = _next_backup_path(source, target_dir, stamp_dt)

    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    integrity_rows: list[tuple[object, ...]] = []
    try:
        src_conn = sqlite3.connect(str(source), timeout=30.0)
        dst_conn = sqlite3.connect(str(target), timeout=30.0)
        src_conn.backup(dst_conn)
        dst_conn.commit()
        integrity_rows = dst_conn.execute("PRAGMA integrity_check").fetchall()
    except Exception:
        if dst_conn is not None:
            dst_conn.close()
            dst_conn = None
        if src_conn is not None:
            src_conn.close()
            src_conn = None
        if target.exists():
            target.unlink()
        raise
    finally:
        if dst_conn is not None:
            dst_conn.close()
        if src_conn is not None:
            src_conn.close()

    messages = [str(row[0]) for row in integrity_rows]
    if messages != ["ok"]:
        if target.exists():
            target.unlink()
        raise RuntimeError(f"Backup integrity check failed for {target}: {messages}")

    pruned = prune_old_backups(
        target_dir,
        stem=source.stem or "pos",
        keep_days=keep_days,
        now=now,
    )
    return target, pruned


def restore_sqlite(backup_path: Path, target_path: Path) -> Path:
    """Verify ``backup_path`` integrity and restore cleanly into ``target_path``."""
    backup = Path(backup_path).resolve()
    target = Path(target_path).resolve()
    verify_integrity(backup)
    target.parent.mkdir(parents=True, exist_ok=True)

    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    try:
        src_conn = sqlite3.connect(str(backup), timeout=30.0)
        dst_conn = sqlite3.connect(str(target), timeout=30.0)
        src_conn.backup(dst_conn)
        dst_conn.commit()
        rows = dst_conn.execute("PRAGMA integrity_check").fetchall()
    finally:
        if dst_conn is not None:
            dst_conn.close()
        if src_conn is not None:
            src_conn.close()

    messages = [str(row[0]) for row in rows]
    if messages != ["ok"]:
        raise RuntimeError(f"Restored database integrity check failed for {target}: {messages}")
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="WAL-safe SQLite backup & restore with PRAGMA integrity_check."
    )
    parser.add_argument(
        "--source",
        help="Path to source SQLite DB (defaults to configured POS DB path).",
    )
    parser.add_argument(
        "--backup-dir",
        help="Target backup directory (defaults to POS_BACKUP_DIR or <repo>/backups).",
    )
    parser.add_argument(
        "--keep-days",
        type=int,
        default=int(os.getenv("POS_BACKUP_KEEP_DAYS", "30")),
        help="Delete backups older than N days (default: 30).",
    )
    parser.add_argument(
        "--restore",
        help="Path to an existing backup file to verify and restore.",
    )
    parser.add_argument(
        "--target",
        help="Target DB path for --restore (defaults to --source or configured POS DB path).",
    )
    args = parser.parse_args(argv)

    try:
        if args.restore:
            target = (
                Path(args.target).resolve()
                if args.target
                else (Path(args.source).resolve() if args.source else _default_source_path())
            )
            restored = restore_sqlite(Path(args.restore), target)
            print(f"Restore verified (integrity_check=ok): {restored}")
            return 0

        source = Path(args.source).resolve() if args.source else _default_source_path()
        backup_dir = _default_backup_dir(args.backup_dir)
        backup_file, pruned = backup_sqlite(
            source,
            backup_dir,
            keep_days=args.keep_days,
        )
        print(f"Backup verified (integrity_check=ok): {backup_file}")
        if pruned:
            print(f"Pruned {len(pruned)} backup(s) older than {args.keep_days} days.")
        return 0
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        print(f"Backup/restore failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
