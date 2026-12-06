"""Local, read-only cache of Gmail/IMAP search results.

The index is deliberately a cache, not a mirror: `index sync` runs the same
read-only search the CLI already uses and stores the rows so repeat questions
can be answered without another remote call. Every row keeps its account and
message id, so results stay attributable.
"""

from __future__ import annotations

import os
import re
import sqlite3
import stat
import sys
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
  account TEXT NOT NULL,
  id TEXT NOT NULL,
  thread_id TEXT,
  date TEXT,
  from_addr TEXT,
  to_addr TEXT,
  subject TEXT,
  snippet TEXT,
  body TEXT,
  mailbox TEXT,
  size INTEGER,
  provider TEXT,
  indexed_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  PRIMARY KEY (account, id)
);
CREATE INDEX IF NOT EXISTS idx_messages_date ON messages(date);
CREATE INDEX IF NOT EXISTS idx_messages_account_date ON messages(account, date);

CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
  subject, body, from_addr, to_addr, snippet,
  content='messages',
  content_rowid='rowid',
  tokenize='unicode61 remove_diacritics 2'
);

CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
  INSERT INTO messages_fts(rowid, subject, body, from_addr, to_addr, snippet)
  VALUES (new.rowid, new.subject, new.body, new.from_addr, new.to_addr, new.snippet);
END;
CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
  INSERT INTO messages_fts(messages_fts, rowid, subject, body, from_addr, to_addr, snippet)
  VALUES ('delete', old.rowid, old.subject, old.body, old.from_addr, old.to_addr, old.snippet);
END;
CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE ON messages BEGIN
  INSERT INTO messages_fts(messages_fts, rowid, subject, body, from_addr, to_addr, snippet)
  VALUES ('delete', old.rowid, old.subject, old.body, old.from_addr, old.to_addr, old.snippet);
  INSERT INTO messages_fts(rowid, subject, body, from_addr, to_addr, snippet)
  VALUES (new.rowid, new.subject, new.body, new.from_addr, new.to_addr, new.snippet);
END;

CREATE TABLE IF NOT EXISTS attachments (
  account TEXT NOT NULL,
  message_id TEXT NOT NULL,
  part_id TEXT NOT NULL,
  filename TEXT NOT NULL,
  mime TEXT,
  size INTEGER,
  inline INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (account, message_id, part_id)
);
CREATE INDEX IF NOT EXISTS idx_attachments_name ON attachments(filename);
CREATE INDEX IF NOT EXISTS idx_attachments_message ON attachments(account, message_id);
"""


SCHEMA_VERSION = 1


def default_db() -> Path:
    root = Path(os.environ.get("GOOGLE_MULTI_DATA", Path.home() / ".local" / "share" / "google-multi-agent"))
    return root / "mail.sqlite"


class IndexNotFound(FileNotFoundError):
    """The index file does not exist; a read command must not create it."""


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=?", (name,)
        ).fetchone()
        is not None
    )


REQUIRED_TABLES = ("messages", "messages_fts", "attachments")
_WARNED_LOOSE_DIRS: set[str] = set()


def _warn_loose_dir(path: Path) -> None:
    """Warn once per directory, not on every read command."""
    key = str(path)
    if key in _WARNED_LOOSE_DIRS:
        return
    _WARNED_LOOSE_DIRS.add(key)
    print(
        f"คำเตือน: ไม่เปลี่ยนสิทธิ์โฟลเดอร์ที่ผู้ใช้กำหนดเอง {path} "
        f"(mode {oct(stat.S_IMODE(path.stat().st_mode))}) — พิจารณา chmod 700",
        file=sys.stderr,
    )


def _missing_tables(conn: sqlite3.Connection, required: tuple[str, ...]) -> list[str]:
    names = {
        str(row[0])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")
    }
    return [name for name in required if name not in names]


def _ensure_schema(conn: sqlite3.Connection) -> None:
    """Create missing objects and repair an FTS table that was built empty.

    A database written before the FTS table existed (or one whose FTS table was
    dropped) has `messages` rows but an empty index, so every search silently
    returned nothing. Rebuilding is a cache repair: no real mail is touched.
    """
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    had_fts = _table_exists(conn, "messages_fts")
    conn.executescript(SCHEMA)
    messages = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    indexed = conn.execute(
        "SELECT COUNT(*) FROM messages_fts" if _table_exists(conn, "messages_fts") else "SELECT 0"
    ).fetchone()[0]
    if messages and (not had_fts or indexed == 0 or version < SCHEMA_VERSION):
        conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
        conn.commit()
    if version != SCHEMA_VERSION:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.commit()


def rebuild_fts(conn: sqlite3.Connection) -> int:
    """Rebuild the external-content FTS index from `messages`; returns row count.

    Needed when the index is empty or desynced after `delete-all`, a manual SQL
    edit, or a dropped table: COUNT(*) on the FTS table then still reports the
    content rows, so a rebuild is the only reliable repair.
    """
    conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
    conn.commit()
    return int(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0])


def connect(
    db_path: str | Path | None = None,
    create: bool = True,
    readonly: bool | None = None,
) -> sqlite3.Connection:
    """Open the index.

    `create=False` never creates the file or runs DDL; it is what read commands
    and `forget` use. `readonly` defaults to `not create` and adds
    `PRAGMA query_only`; `forget` passes `readonly=False` because deleting rows
    is a write on an index that must already exist.
    """
    path = Path(db_path).expanduser() if db_path else default_db()
    default_dir = default_db().parent
    created_dir = not path.parent.exists()
    if not path.exists():
        if not create:
            raise IndexNotFound(f"ไม่พบ index: {path} — รัน index sync --account all ก่อน")
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Only own directories we create or the default one; never re-mode a
    # directory the user pointed us at (it may be shared).
    if created_dir or path.parent == default_dir:
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    elif path.parent.stat().st_mode & 0o077:
        _warn_loose_dir(path.parent)
    readonly = (not create) if readonly is None else readonly
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    if not create:
        missing = _missing_tables(conn, REQUIRED_TABLES)
        if missing:
            conn.close()
            raise IndexNotFound(
                f"schema ของ index เก่า/ไม่ครบ (ขาด {', '.join(missing)}) — "
                "รัน index sync --account all ก่อน"
            )
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA secure_delete=ON")
        if readonly:
            # Defence in depth: even a bug in a read command cannot write.
            conn.execute("PRAGMA query_only=ON")
        return conn
    try:
        os.chmod(path, 0o600)  # mail bodies live here: never group/other readable
    except OSError:
        pass
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
    except sqlite3.DatabaseError:
        pass
    conn.execute("PRAGMA secure_delete=ON")
    _ensure_schema(conn)
    return conn


def upsert_message(conn: sqlite3.Connection, alias: str, row: dict[str, Any], provider: str) -> bool:
    """Insert or update one message. Returns True when the row is new."""
    msg_id = str(row.get("id") or "")
    if not msg_id:
        return False
    exists = conn.execute(
        "SELECT 1 FROM messages WHERE account=? AND id=?", (alias, msg_id)
    ).fetchone() is not None
    conn.execute(
        """
        INSERT INTO messages (account, id, thread_id, date, from_addr, to_addr, subject,
                              snippet, body, mailbox, size, provider)
        VALUES (:account, :id, :thread_id, :date, :from_addr, :to_addr, :subject,
                :snippet, :body, :mailbox, :size, :provider)
        ON CONFLICT(account, id) DO UPDATE SET
          thread_id=excluded.thread_id, date=excluded.date, from_addr=excluded.from_addr,
          to_addr=excluded.to_addr, subject=excluded.subject, snippet=excluded.snippet,
          body=CASE WHEN :has_body THEN excluded.body ELSE messages.body END,
          mailbox=CASE WHEN :has_mailbox THEN excluded.mailbox ELSE messages.mailbox END,
          size=CASE WHEN :has_size THEN excluded.size ELSE messages.size END,
          provider=excluded.provider, indexed_at=strftime('%Y-%m-%dT%H:%M:%SZ','now')
        """,
        {
            "account": alias,
            "id": msg_id,
            "thread_id": str(row.get("threadId") or ""),
            "date": str(row.get("date") or ""),
            "from_addr": str(row.get("from") or ""),
            "to_addr": str(row.get("to") or ""),
            "subject": str(row.get("subject") or ""),
            "snippet": str(row.get("snippet") or ""),
            "body": str(row.get("body") or "")[:200_000],
            "mailbox": str(row.get("mailbox") or ""),
            "size": int(row.get("size") or 0),
            "provider": provider,
            # A metadata-only sync must not wipe a body/size cached by --full.
            "has_body": 1 if "body" in row else 0,
            "has_mailbox": 1 if "mailbox" in row else 0,
            "has_size": 1 if int(row.get("size") or 0) else 0,
        },
    )
    return not exists


def replace_attachments(
    conn: sqlite3.Connection, alias: str, message_id: str, attachments: Iterable[dict[str, Any]]
) -> None:
    conn.execute("DELETE FROM attachments WHERE account=? AND message_id=?", (alias, message_id))
    rows = []
    for index, item in enumerate(attachments or []):
        filename = str(item.get("filename") or "").strip()
        if not filename:
            continue
        # Two attachments can share a filename and have no part_id; without a
        # stable per-position suffix the second would overwrite the first.
        part_id = str(item.get("part_id") or "").strip() or f"{filename}#{index}"
        rows.append(
            (
                alias,
                message_id,
                part_id,
                filename,
                str(item.get("mime") or ""),
                int(item.get("size") or 0),
                1 if item.get("inline") else 0,
            )
        )
    if rows:
        conn.executemany(
            "INSERT OR REPLACE INTO attachments (account, message_id, part_id, filename, mime, size, inline) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            rows,
        )


_FILTER_RE = re.compile(r'\b(from|to|subject):("[^"]+"|\S+)', re.I)
_DATE_RE = re.compile(r"\b(after|before):(\d{4}[-/]\d{1,2}[-/]\d{1,2})", re.I)
_THAI_RE = re.compile(r"[\u0e00-\u0e7f]")
# Gmail operators the local index does not implement. Left in the free text they
# would be searched literally and match nothing, so search() drops them and the
# CLI can tell the user which ones were ignored.
_UNSUPPORTED_RE = re.compile(
    r"\b(is|has|label|in|filename|larger|smaller|newer|older|rfc822msgid|cc|bcc|list):\S*", re.I
)
_BOOLEAN = {"OR", "AND", "NOT", "NEAR"}


def _quote(value: str) -> str:
    """A quoted FTS5 string; an inner double quote is escaped by doubling."""
    return '"' + value.replace('"', '""') + '"'


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _like(value: str) -> str:
    return f"%{_escape_like(value)}%"


def unsupported_operators(query: str) -> list[str]:
    """Gmail operators that search() ignores, for the CLI to warn about."""
    return sorted({m.group(1).lower() for m in _UNSUPPORTED_RE.finditer(query or "")})


def parse_query(query: str) -> dict[str, Any]:
    """Split Gmail-ish filters from the free text and return SQL pieces."""
    filters: dict[str, str] = {}
    for name, value in _FILTER_RE.findall(query or ""):
        filters[name.lower()] = value.strip('"')
    free = _FILTER_RE.sub(" ", query or "")

    dates: dict[str, str] = {}
    for name, value in _DATE_RE.findall(free):
        dates[name.lower()] = value.replace("/", "-")
    free = _DATE_RE.sub(" ", free)
    free = _UNSUPPORTED_RE.sub(" ", free)
    free = re.sub(r"\s+", " ", free).strip()

    return {"filters": filters, "dates": dates, "free": free}


def _fts_query(query: str) -> str:
    """Free text only, every token quoted: user input is never FTS syntax.

    `a"b`, `(report`, `AND` and friends used to reach FTS5 raw and raise
    OperationalError. Here they become literal terms (or are dropped), so a
    query can only ever match text, never break the statement.
    """
    free = parse_query(query)["free"]
    tokens = [token for token in free.split() if token and token.upper() not in _BOOLEAN]
    return " AND ".join(_quote(token) for token in tokens)


def _free_text_clause(free: str, thai: bool) -> tuple[str, list[Any], bool]:
    """Return (sql, params, uses_fts) for the free-text part of a query."""
    if not free:
        return "", [], False
    if thai:
        # Thai has no word spaces and FTS5 does not tokenise it, so each
        # whitespace-separated word is an AND-ed substring match instead of one
        # phrase; "ประชุม วาระ" now finds text that contains both words.
        parts: list[str] = []
        params: list[Any] = []
        for token in free.split():
            like = _like(token)
            parts.append(
                "(m.subject LIKE ? ESCAPE '\\' OR m.snippet LIKE ? ESCAPE '\\' "
                "OR m.body LIKE ? ESCAPE '\\' OR m.from_addr LIKE ? ESCAPE '\\' "
                "OR m.to_addr LIKE ? ESCAPE '\\')"
            )
            params.extend([like] * 5)
        return " AND ".join(parts), params, False
    fts = _fts_query(free)
    if not fts:
        return "", [], False
    return "messages_fts MATCH ?", [fts], True


def search(
    conn: sqlite3.Connection,
    accounts: Iterable[str] | None,
    query: str,
    limit: int = 50,
) -> list[dict[str, Any]]:
    parsed = parse_query(query)
    free = parsed["free"]
    thai = bool(_THAI_RE.search(free))
    free_sql, free_params, use_fts = _free_text_clause(free, thai)
    if free and not free_sql:
        # Only operators/quotes were supplied: nothing to search for.
        return []

    where: list[str] = []
    params: list[Any] = []
    if free_sql:
        where.append(free_sql)
        params.extend(free_params)
    # Field filters apply on every path; the Thai LIKE path used to drop them.
    for name, column in (("from", "m.from_addr"), ("to", "m.to_addr"), ("subject", "m.subject")):
        value = parsed["filters"].get(name)
        if value:
            where.append(f"{column} LIKE ? ESCAPE '\\'")
            params.append(_like(value))
    if parsed["dates"].get("after"):
        where.append("m.date >= ?")
        params.append(parsed["dates"]["after"])
    if parsed["dates"].get("before"):
        where.append("m.date < ?")
        params.append(parsed["dates"]["before"])
    account_list = list(accounts or [])
    if account_list:
        where.append("m.account IN (" + ",".join("?" for _ in account_list) + ")")
        params.extend(account_list)
    if not where:
        where.append("1=1")

    join = " JOIN messages_fts ON messages_fts.rowid = m.rowid" if use_fts else ""
    order = "bm25(messages_fts), m.date DESC" if use_fts else "m.date DESC"
    sql = f"SELECT m.* FROM messages m{join} WHERE {' AND '.join(where)} ORDER BY {order} LIMIT ?"
    params.append(max(1, int(limit)))
    try:
        rows = conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError:
        # Defence in depth: a malformed FTS expression must read as "no match".
        return []
    return [
        {
            "account": row["account"],
            "id": row["id"],
            "threadId": row["thread_id"],
            "date": row["date"],
            "from": row["from_addr"],
            "to": row["to_addr"],
            "subject": row["subject"],
            "snippet": row["snippet"],
            "source": "local",
        }
        for row in rows
    ]


def sync_account(
    conn: sqlite3.Connection,
    alias: str,
    query: str = "",
    limit: int = 500,
    full: bool = False,
    commit_every: int = 200,
) -> dict[str, Any]:
    """Run the existing read-only remote search and cache its rows."""
    from . import cli  # lazy: cli imports this module

    provider = cli.account_provider(alias)
    remote_query = query
    if not remote_query and provider == cli.PROVIDER_IMAP:
        # X-GM-RAW does not accept an empty string; this matches all mail.
        remote_query = "after:2000/01/01"

    if provider == cli.PROVIDER_IMAP:
        rows = cli.imap_search(alias, remote_query, limit)
    else:
        rows = cli.gmail_search(alias, remote_query, limit)

    added = updated = fetch_failed = 0
    for processed, row in enumerate(rows, start=1):
        data: dict[str, Any] | None = None
        if full:
            try:
                data = (
                    cli.imap_get(alias, row["id"])
                    if provider == cli.PROVIDER_IMAP
                    else cli.gmail_get(alias, row["id"])
                )
            except cli.CliError:
                # Keep the cached body/size/attachments instead of writing blanks.
                data = None
                fetch_failed += 1
            if data is not None:
                row.update({key: data[key] for key in ("body", "mailbox", "attachments") if key in data})
                # The provider size is authoritative; body length is only a fallback.
                if data.get("size"):
                    row["size"] = int(data["size"])
                elif not row.get("size"):
                    row["size"] = len(data.get("body") or "")
        if upsert_message(conn, alias, row, provider):
            added += 1
        else:
            updated += 1
        if full and data is not None:
            # Replace even when the list is empty, otherwise removed attachments linger.
            replace_attachments(conn, alias, str(row["id"]), data.get("attachments") or [])
        # Commit in batches so a long sync does not hold one write lock and
        # readers see progress; the final commit below covers the remainder.
        if commit_every > 0 and processed % commit_every == 0:
            conn.commit()
    conn.commit()
    return {
        "account": alias,
        "provider": provider,
        "fetched": len(rows),
        "added": added,
        "updated": updated,
        "fetchFailed": fetch_failed,
        "full": bool(full),
    }


def search_attachments(
    conn: sqlite3.Connection,
    accounts: Iterable[str] | None,
    name: str | None = None,
    mime: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    where: list[str] = []
    params: list[Any] = []
    if name:
        where.append("filename LIKE ? ESCAPE '\\'")
        params.append(_like(name))
    if mime:
        where.append("mime LIKE ? ESCAPE '\\'")
        params.append(_like(mime))
    account_list = list(accounts or [])
    if account_list:
        where.append("account IN (" + ",".join("?" for _ in account_list) + ")")
        params.extend(account_list)
    if not where:
        where.append("1=1")
    params.append(max(1, int(limit)))
    rows = conn.execute(
        f"SELECT * FROM attachments WHERE {' AND '.join(where)} ORDER BY filename, message_id LIMIT ?",
        params,
    ).fetchall()
    return [
        {
            "account": row["account"],
            "message_id": row["message_id"],
            "part_id": row["part_id"],
            "filename": row["filename"],
            "mime": row["mime"],
            "size": row["size"],
            "inline": bool(row["inline"]),
        }
        for row in rows
    ]


def stats(conn: sqlite3.Connection, accounts: Iterable[str] | None = None) -> dict[str, Any]:
    account_list = list(accounts or [])
    where = ""
    params: list[Any] = []
    if account_list:
        where = " WHERE account IN (" + ",".join("?" for _ in account_list) + ")"
        params.extend(account_list)
    rows = conn.execute(
        f"SELECT account, COUNT(*) AS n, MIN(date) AS first, MAX(date) AS last "
        f"FROM messages{where} GROUP BY account ORDER BY account",
        params,
    ).fetchall()
    total = conn.execute(f"SELECT COUNT(*) FROM messages{where}", params).fetchone()[0]
    attachments = conn.execute(f"SELECT COUNT(*) FROM attachments{where}", params).fetchone()[0]
    return {
        "messages": total,
        "attachments": attachments,
        "accounts": [
            {"account": row["account"], "n": row["n"], "first": row["first"], "last": row["last"]}
            for row in rows
        ],
    }


def forget(conn: sqlite3.Connection, alias: str, vacuum: bool = False) -> int:
    """Delete one account's cache. `vacuum=True` also rewrites the file so the
    deleted text is not left in free pages (secure_delete zeroes what it can)."""
    conn.execute("DELETE FROM attachments WHERE account=?", (alias,))
    cur = conn.execute("DELETE FROM messages WHERE account=?", (alias,))
    conn.commit()
    if vacuum:
        conn.execute("VACUUM")
    return cur.rowcount
