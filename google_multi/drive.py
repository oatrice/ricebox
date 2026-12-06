"""Read-only Google Drive metadata index.

Drive is where the PDF invoices live, so `ricebox drive` answers "which file?"
without downloading anything: `files.list` returns metadata only, and the
index keeps that metadata in SQLite so repeat questions stay offline.

Design rules (mirror the rest of the package):

- only ``drive.readonly`` is ever requested or used;
- no upload, rename, share, trash, or delete endpoint is reachable from here;
- every row keeps its account alias, so a hit is attributable;
- the index is upsert-only, keyed on ``(account, id)``: re-running is idempotent
  and a renamed/moved file updates its row instead of duplicating it.
"""

from __future__ import annotations

import fnmatch
import os
import sqlite3
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
  account TEXT NOT NULL,
  id TEXT NOT NULL,
  name TEXT,
  mime TEXT,
  size INTEGER,
  owners TEXT,
  modified TEXT,
  parents TEXT,
  web_link TEXT,
  indexed_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  PRIMARY KEY (account, id)
);
CREATE INDEX IF NOT EXISTS idx_files_name ON files(name);
CREATE INDEX IF NOT EXISTS idx_files_modified ON files(modified);
CREATE INDEX IF NOT EXISTS idx_files_account_modified ON files(account, modified);
"""

SCHEMA_VERSION = 1


class IndexNotFound(FileNotFoundError):
    """The Drive index does not exist; a read command must not create it."""


def default_db() -> Path:
    root = Path(os.environ.get("GOOGLE_MULTI_DATA", Path.home() / ".local" / "share" / "google-multi-agent"))
    return root / "drive.sqlite"


def connect(path: str | os.PathLike[str] | None = None, create: bool = True) -> sqlite3.Connection:
    db = Path(path).expanduser() if path else default_db()
    if not create and not db.exists():
        raise IndexNotFound(str(db))
    db.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    return conn


def row_from_api(account: str, item: dict[str, Any]) -> dict[str, Any]:
    """Flatten one Drive `files.list` item into an index row."""
    if not item.get("id"):
        raise ValueError("Drive item has no id")
    owners = item.get("owners") or []
    if isinstance(owners, list):
        owners_text = ", ".join(
            str(o.get("emailAddress") or o.get("displayName") or "") for o in owners if isinstance(o, dict)
        )
    else:  # pragma: no cover - defensive; API always returns a list
        owners_text = str(owners)
    parents = item.get("parents") or []
    return {
        "account": account,
        "id": str(item["id"]),
        "name": str(item.get("name") or ""),
        "mime": str(item.get("mimeType") or ""),
        "size": int(item.get("size") or 0),
        "owners": owners_text.strip(", "),
        "modified": str(item.get("modifiedTime") or ""),
        "parents": ",".join(str(p) for p in parents) if isinstance(parents, list) else str(parents),
        "web_link": str(item.get("webViewLink") or ""),
    }


def upsert(conn: sqlite3.Connection, account: str, items: Iterable[dict[str, Any]]) -> int:
    """Insert or update rows; returns how many items were written."""
    rows = [row_from_api(account, item) for item in items]
    if not rows:
        return 0
    conn.executemany(
        """
        INSERT INTO files (account, id, name, mime, size, owners, modified, parents, web_link)
        VALUES (:account, :id, :name, :mime, :size, :owners, :modified, :parents, :web_link)
        ON CONFLICT(account, id) DO UPDATE SET
          name = excluded.name,
          mime = excluded.mime,
          size = excluded.size,
          owners = excluded.owners,
          modified = excluded.modified,
          parents = excluded.parents,
          web_link = excluded.web_link,
          indexed_at = strftime('%Y-%m-%dT%H:%M:%SZ','now')
        """,
        rows,
    )
    conn.commit()
    return len(rows)


def _date_bound(value: str | None, end: bool = False) -> str:
    if not value:
        return ""
    raw = value.strip()
    if len(raw) == 10:  # YYYY-MM-DD
        return raw + ("T23:59:59" if end else "T00:00:00")
    return raw


def search(
    conn: sqlite3.Connection,
    accounts: list[str] | None,
    name: str | None = None,
    mime: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Query the local index. Every filter is optional; rows carry the alias."""
    clauses: list[str] = []
    params: list[Any] = []
    if accounts:
        clauses.append("account IN (%s)" % ",".join("?" for _ in accounts))
        params.extend(accounts)
    if name:
        clauses.append("lower(name) GLOB ?")
        params.append(name.lower())
    if mime:
        if any(ch in mime for ch in "*?["):
            clauses.append("lower(mime) GLOB ?")
            params.append(mime.lower())
        else:
            clauses.append("mime = ?")
            params.append(mime)
    since_bound = _date_bound(since)
    if since_bound:
        clauses.append("modified >= ?")
        params.append(since_bound)
    until_bound = _date_bound(until, end=True)
    if until_bound:
        clauses.append("modified <= ?")
        params.append(until_bound)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = (
        "SELECT account, id, name, mime, size, owners, modified, parents, web_link, indexed_at"
        " FROM files" + where + " ORDER BY modified DESC LIMIT ?"
    )
    params.append(max(1, int(limit)))
    return [dict(r) for r in conn.execute(sql, params)]


def matches(name: str, pattern: str | None) -> bool:
    """Local glob check for API rows, which only support `name contains`."""
    if not pattern:
        return True
    return fnmatch.fnmatch(name.lower(), pattern.lower())
