"""Google Takeout photo index: SQLite, read-only search over a local export.

Takeout is the only practical way to search a full Google Photos library
offline: the Photos Library API no longer exposes full-library reads. This
module never uploads anything; it records file paths plus metadata so the
agent can answer "when did I first shoot with this camera" without the cloud.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import sys
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .exif import read_exif

MEDIA_EXTS = {
    ".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".gif", ".bmp", ".tif", ".tiff",
    ".mp4", ".mov", ".m4v", ".avi", ".mkv", ".3gp", ".webm",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS media (
  account TEXT NOT NULL,
  source TEXT NOT NULL,
  member TEXT NOT NULL,
  filename TEXT NOT NULL,
  taken_at TEXT,
  created_at TEXT,
  make TEXT,
  model TEXT,
  title TEXT,
  description TEXT,
  width INTEGER,
  height INTEGER,
  bytes INTEGER,
  content_hash TEXT,
  source_mtime INTEGER,
  missing_at TEXT,
  PRIMARY KEY (account, source, member)
);
CREATE INDEX IF NOT EXISTS idx_media_taken ON media(taken_at);
CREATE INDEX IF NOT EXISTS idx_media_model ON media(model);
"""


def default_db() -> Path:
    root = Path(os.environ.get("GOOGLE_MULTI_DATA", Path.home() / ".local" / "share" / "google-multi-agent"))
    return root / "photos.sqlite"


class IndexNotFound(FileNotFoundError):
    """The photo index does not exist; a read command must not create it."""


_WARNED_LOOSE_DIRS: set[str] = set()


def _warn_loose_dir(path: Path) -> None:
    key = str(path)
    if key in _WARNED_LOOSE_DIRS:
        return
    _WARNED_LOOSE_DIRS.add(key)
    print(
        f"คำเตือน: ไม่เปลี่ยนสิทธิ์โฟลเดอร์ที่ผู้ใช้กำหนดเอง {path} "
        f"(mode {oct(stat.S_IMODE(path.stat().st_mode))}) — พิจารณา chmod 700",
        file=sys.stderr,
    )


MEDIA_COLUMNS = (
    "account",
    "source",
    "member",
    "filename",
    "taken_at",
    "created_at",
    "make",
    "model",
    "title",
    "description",
    "width",
    "height",
    "bytes",
)


def _missing_columns(conn: sqlite3.Connection) -> list[str]:
    present = {str(row[1]) for row in conn.execute("PRAGMA table_info(media)")}
    return [name for name in MEDIA_COLUMNS if name not in present]


NEW_COLUMNS = (
    ("content_hash", "TEXT"),
    ("source_mtime", "INTEGER"),
    ("missing_at", "TEXT"),
)


def _columns(conn: sqlite3.Connection, table: str = "media") -> set[str]:
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}


def _migrate(conn: sqlite3.Connection) -> None:
    """Add the incremental-index columns to a v0.3 database without losing rows."""
    present = _columns(conn)
    for name, ddl in NEW_COLUMNS:
        if name not in present:
            conn.execute(f"ALTER TABLE media ADD COLUMN {name} {ddl}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_media_hash ON media(account, content_hash)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_media_missing ON media(missing_at)")
    conn.commit()


def connect(
    db_path: str | Path | None = None,
    create: bool = True,
    readonly: bool | None = None,
) -> sqlite3.Connection:
    """Open the photo index.

    `create=False` never creates the file or runs DDL. `readonly` defaults to
    `not create`; `forget` passes `False` so it can delete rows.
    """
    path = Path(db_path).expanduser() if db_path else default_db()
    default_dir = default_db().parent
    created_dir = not path.parent.exists()
    if not path.exists():
        if not create:
            raise IndexNotFound(f"ไม่พบ photo index: {path} — รัน photos index ก่อน")
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if created_dir or path.parent == default_dir:
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    elif path.parent.stat().st_mode & 0o077:
        _warn_loose_dir(path.parent)
    readonly = (not create) if readonly is None else readonly
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    if not create:
        has_media = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='media'"
        ).fetchone()
        missing = _missing_columns(conn) if has_media else list(MEDIA_COLUMNS)
        if missing:
            conn.close()
            raise IndexNotFound(
                f"schema ของ photo index เก่า/ไม่ครบ (ขาด {', '.join(missing)}) — "
                f"รัน photos index ก่อน ({path})"
            )
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA secure_delete=ON")
        if readonly:
            # Defence in depth: even a bug in a read command cannot write.
            conn.execute("PRAGMA query_only=ON")
        return conn
    try:
        os.chmod(path, 0o600)  # before WAL/schema so every side file inherits it
    except OSError:
        pass
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
    except sqlite3.DatabaseError:
        pass
    conn.execute("PRAGMA secure_delete=ON")
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


def _iso(epoch: str | int | None) -> str:
    if not epoch:
        return ""
    try:
        return datetime.fromtimestamp(int(str(epoch)), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (ValueError, OSError, OverflowError):
        return ""


def _sidecar(data: bytes) -> dict[str, Any]:
    try:
        obj = json.loads(data.decode("utf-8", "replace"))
    except (ValueError, UnicodeDecodeError):
        return {}
    if not isinstance(obj, dict):
        return {}
    taken = obj.get("photoTakenTime") or {}
    created = obj.get("creationTime") or {}
    title = obj.get("title") or ""
    description = obj.get("description") or ""
    return {
        "taken_at": _iso(taken.get("timestamp") if isinstance(taken, dict) else None),
        "created_at": _iso(created.get("timestamp") if isinstance(created, dict) else None),
        "title": str(title)[:500],
        "description": str(description)[:2000],
    }


def _head(stream: Any, limit: int = 262144) -> bytes:
    try:
        return stream.read(limit)
    finally:
        try:
            stream.close()
        except Exception:
            pass


def _hash_stream(stream: Any) -> str:
    """sha256 of a stream in 1 MiB chunks: never loads a whole photo."""
    digest = hashlib.sha256()
    while True:
        chunk = stream.read(1024 * 1024)
        if not chunk:
            break
        digest.update(chunk)
    return digest.hexdigest()


def _hash_file(path: Path) -> str:
    with path.open("rb") as fh:
        return _hash_stream(fh)


def _row(
    account: str,
    source: str,
    member: str,
    filename: str,
    size: int | None,
    meta: dict[str, Any],
    exif: dict[str, Any],
    content_hash: str = "",
    source_mtime: int | None = None,
) -> dict[str, Any]:
    return {
        "account": account,
        "source": source,
        "member": member,
        "filename": filename,
        "taken_at": meta.get("taken_at") or exif.get("taken_at") or meta.get("created_at") or "",
        "created_at": meta.get("created_at") or "",
        "make": exif.get("make") or "",
        "model": exif.get("model") or "",
        "title": meta.get("title") or "",
        "description": meta.get("description") or "",
        "width": exif.get("width"),
        "height": exif.get("height"),
        "bytes": size,
        "content_hash": content_hash,
        "source_mtime": source_mtime,
    }


def _insert_or_update(conn: sqlite3.Connection, row: dict[str, Any]) -> None:
    conn.execute(
        """
        INSERT INTO media (account, source, member, filename, taken_at, created_at, make, model,
                           title, description, width, height, bytes, content_hash, source_mtime)
        VALUES (:account, :source, :member, :filename, :taken_at, :created_at, :make, :model,
                :title, :description, :width, :height, :bytes, :content_hash, :source_mtime)
        ON CONFLICT(account, source, member) DO UPDATE SET
          filename=excluded.filename, taken_at=excluded.taken_at, created_at=excluded.created_at,
          make=excluded.make, model=excluded.model, title=excluded.title,
          description=excluded.description, width=excluded.width, height=excluded.height,
          bytes=excluded.bytes, content_hash=excluded.content_hash,
          source_mtime=excluded.source_mtime, missing_at=NULL
        """,
        row,
    )


def _index_one(
    conn: sqlite3.Connection,
    row: dict[str, Any],
    size: int | None,
    mtime: int | None,
    compute_hash: Any,
    old_member_exists: Any,
) -> str:
    """Return added | updated | moved | skipped for one file."""
    account, source, member = row["account"], row["source"], row["member"]
    current = conn.execute(
        "SELECT rowid, bytes, source_mtime, content_hash FROM media "
        "WHERE account=? AND source=? AND member=?",
        (account, source, member),
    ).fetchone()
    # Fast path: unchanged size and mtime, hash already known -> no read at all.
    if (
        current is not None
        and current["content_hash"]
        and size is not None
        and current["bytes"] == size
        and current["source_mtime"] == mtime
    ):
        return "skipped"

    digest = compute_hash()
    row["content_hash"] = digest
    row["source_mtime"] = mtime
    if current is not None:
        _insert_or_update(conn, row)
        return "updated"

    # A hash that already exists at another path is a move when the old path is
    # gone. Duplicate copies that both still exist are not merged (out of scope).
    candidates = conn.execute(
        "SELECT rowid, source, member FROM media "
        "WHERE account=? AND content_hash=? AND missing_at IS NULL "
        "AND NOT (source=? AND member=?)",
        (account, digest, source, member),
    ).fetchall()
    for candidate in candidates:
        if not old_member_exists(candidate["source"], candidate["member"]):
            conn.execute(
                """
                UPDATE media SET source=?, member=?, filename=?, taken_at=?, created_at=?,
                  make=?, model=?, title=?, description=?, width=?, height=?, bytes=?,
                  content_hash=?, source_mtime=?, missing_at=NULL
                WHERE rowid=?
                """,
                (
                    source,
                    member,
                    row["filename"],
                    row["taken_at"],
                    row["created_at"],
                    row["make"],
                    row["model"],
                    row["title"],
                    row["description"],
                    row["width"],
                    row["height"],
                    row["bytes"],
                    digest,
                    mtime,
                    candidate["rowid"],
                ),
            )
            return "moved"
    _insert_or_update(conn, row)
    return "added"


def index_source(
    conn: sqlite3.Connection,
    account: str,
    source: str | Path,
    progress: Any = None,
    commit_every: int = 500,
    prune_missing: bool = False,
) -> dict[str, int]:
    """Index one export incrementally.

    Re-running an unchanged export reads no file body (size+mtime fast path).
    A file that moved keeps its row (hash match, old path gone). With
    `prune_missing`, rows whose file disappeared get `missing_at` set; they are
    hidden from search but never deleted.
    """
    src = Path(source).expanduser()
    if not src.exists():
        raise FileNotFoundError(f"ไม่พบ export: {src}")
    stats = {"media": 0, "added": 0, "updated": 0, "moved": 0, "skipped": 0, "with_exif": 0}
    if prune_missing:
        stats["missing"] = 0
    source_label = str(src.resolve())
    seen: set[str] = set()

    if src.is_dir():

        def old_member_exists(old_source: str, old_member: str) -> bool:
            return (Path(old_source) / old_member).is_file()

        for path in sorted(src.rglob("*")):
            if not path.is_file() or path.suffix.lower() not in MEDIA_EXTS:
                continue
            member = path.relative_to(src).as_posix()
            seen.add(member)
            sidecar = Path(str(path) + ".json")
            meta = _sidecar(sidecar.read_bytes()) if sidecar.exists() else {}
            try:
                stat_result = path.stat()
                size: int | None = stat_result.st_size
                mtime: int | None = stat_result.st_mtime_ns
            except OSError:
                size = mtime = None
            exif = read_exif(_head(path.open("rb")))
            row = _row(account, source_label, member, path.name, size, meta, exif)
            status = _index_one(
                conn, row, size, mtime, lambda p=path: _hash_file(p), old_member_exists
            )
            stats["media"] += 1
            stats["with_exif"] += 1 if exif.get("model") else 0
            stats[status] += 1
            if commit_every > 0 and stats["media"] % commit_every == 0:
                conn.commit()
            if progress and stats["media"] % 500 == 0:
                progress(stats)
    elif zipfile.is_zipfile(src):
        with zipfile.ZipFile(src) as zf:
            names = set(zf.namelist())

            def old_member_exists_zip(old_source: str, old_member: str) -> bool:
                return old_member in names if old_source == source_label else True

            for member in sorted(names):
                name = Path(member).name
                if not name or Path(member).suffix.lower() not in MEDIA_EXTS:
                    continue
                seen.add(member)
                meta: dict[str, Any] = {}
                for candidate in (member + ".json", member + ".supplemental-metadata.json"):
                    if candidate in names:
                        meta = _sidecar(zf.read(candidate))
                        break
                info = zf.getinfo(member)
                mtime = int(datetime(*info.date_time, tzinfo=timezone.utc).timestamp())
                exif = read_exif(_head(zf.open(member)))
                row = _row(account, source_label, member, name, info.file_size, meta, exif)
                status = _index_one(
                    conn,
                    row,
                    info.file_size,
                    mtime,
                    lambda z=zf, m=member: _hash_stream(z.open(m)),
                    old_member_exists_zip,
                )
                stats["media"] += 1
                stats["with_exif"] += 1 if exif.get("model") else 0
                stats[status] += 1
                if commit_every > 0 and stats["media"] % commit_every == 0:
                    conn.commit()
                if progress and stats["media"] % 500 == 0:
                    progress(stats)
    else:
        raise ValueError("source ต้องเป็นโฟลเดอร์ที่แตก Takeout แล้ว หรือไฟล์ .zip")

    if prune_missing:
        # Mark, never delete: a file may be temporarily unmounted.
        placeholders = "" if not seen else " AND member NOT IN (" + ",".join("?" for _ in seen) + ")"
        params: list[Any] = [time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), account, source_label]
        params.extend(sorted(seen))
        cur = conn.execute(
            "UPDATE media SET missing_at=? WHERE account=? AND source=? AND missing_at IS NULL"
            + placeholders,
            params,
        )
        stats["missing"] = cur.rowcount
    conn.commit()
    return stats


def search(
    conn: sqlite3.Connection,
    accounts: Iterable[str] | None,
    query: str | None = None,
    camera: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    limit: int = 50,
    ascending: bool = False,
    include_missing: bool = False,
) -> list[dict[str, Any]]:
    where: list[str] = []
    params: list[Any] = []
    if not include_missing and "missing_at" in _columns(conn):
        where.append("missing_at IS NULL")
    if accounts is not None:
        aliases = list(accounts)
        if not aliases:
            return []
        where.append(f"account IN ({','.join('?' * len(aliases))})")
        params.extend(aliases)
    if query:
        like = f"%{query}%"
        where.append("(title LIKE ? OR description LIKE ? OR filename LIKE ? OR model LIKE ? OR make LIKE ?)")
        params.extend([like] * 5)
    if camera:
        like = f"%{camera}%"
        where.append("(model LIKE ? OR make LIKE ?)")
        params.extend([like, like])
    if date_from:
        where.append("taken_at >= ?")
        params.append(date_from)
    if date_to:
        where.append("taken_at <= ?")
        params.append(date_to + "T23:59:59Z")
    order = "ASC" if ascending else "DESC"
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    sql = (
        "SELECT account, taken_at, filename, make, model, title, description, width, height, "
        "source, member FROM media" + clause
        + f" ORDER BY (taken_at IS NULL), taken_at {order} LIMIT ?"
    )
    params.append(max(1, limit))
    return [dict(r) for r in conn.execute(sql, params)]


def stats(conn: sqlite3.Connection, accounts: Iterable[str] | None) -> dict[str, Any]:
    clause = ""
    params: list[Any] = []
    if accounts is not None:
        aliases = list(accounts)
        if not aliases:
            return {"accounts": [], "top_cameras": []}
        clause = f" WHERE account IN ({','.join('?' * len(aliases))})"
        params = aliases
    rows = conn.execute(
        "SELECT account, COUNT(*) n, MIN(taken_at) first, MAX(taken_at) last FROM media"
        + clause + " GROUP BY account ORDER BY account",
        params,
    ).fetchall()
    top = conn.execute(
        "SELECT account, model, COUNT(*) n FROM media"
        + (clause + " AND" if clause else " WHERE") + " model != '' GROUP BY account, model "
        "ORDER BY n DESC LIMIT 15",
        params,
    ).fetchall()
    missing = 0
    if "missing_at" in _columns(conn):
        missing = int(
            conn.execute(
                "SELECT COUNT(*) FROM media" + (clause + " AND" if clause else " WHERE") + " missing_at IS NOT NULL",
                params,
            ).fetchone()[0]
        )
    return {
        "accounts": [dict(r) for r in rows],
        "top_cameras": [dict(r) for r in top],
        "missing": missing,
    }


def forget(conn: sqlite3.Connection, account: str, vacuum: bool = False) -> int:
    """Delete one account's rows; `vacuum=True` compacts away the deleted text."""
    cur = conn.execute("DELETE FROM media WHERE account=?", (account,))
    conn.commit()
    if vacuum:
        conn.execute("VACUUM")
    return cur.rowcount
