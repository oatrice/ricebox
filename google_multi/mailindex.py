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


def default_db() -> Path:
    root = Path(os.environ.get("GOOGLE_MULTI_DATA", Path.home() / ".local" / "share" / "google-multi-agent"))
    return root / "mail.sqlite"


def connect(db_path: str | Path | None = None) -> sqlite3.Connection:
    path = Path(db_path).expanduser() if db_path else default_db()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        os.chmod(path, 0o600)  # mail bodies live here: never group/other readable
    except OSError:
        pass
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
    except sqlite3.DatabaseError:
        pass
    conn.executescript(SCHEMA)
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
          body=excluded.body, mailbox=excluded.mailbox, size=excluded.size,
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
        },
    )
    return not exists


def replace_attachments(
    conn: sqlite3.Connection, alias: str, message_id: str, attachments: Iterable[dict[str, Any]]
) -> None:
    conn.execute("DELETE FROM attachments WHERE account=? AND message_id=?", (alias, message_id))
    rows = []
    for item in attachments or []:
        filename = str(item.get("filename") or "").strip()
        if not filename:
            continue
        rows.append(
            (
                alias,
                message_id,
                str(item.get("part_id") or filename),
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
_OPERATORS = {"OR", "AND", "NOT", "NEAR"}


def _quote(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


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
    free = re.sub(r"\s+", " ", free).strip()

    return {"filters": filters, "dates": dates, "free": free}


def _fts_query(query: str) -> str:
    parsed = parse_query(query)
    parts: list[str] = []
    for name, column in (("from", "from_addr"), ("to", "to_addr"), ("subject", "subject")):
        value = parsed["filters"].get(name)
        if value:
            parts.append(f"{column}:{_quote(value)}")
    free = parsed["free"]
    if free:
        tokens = free.split()
        if any(token.upper() in _OPERATORS for token in tokens) or '"' in free or "(" in free:
            parts.append(free)
        else:
            parts.extend(_quote(token) for token in tokens)
    return " ".join(parts)


def search(
    conn: sqlite3.Connection,
    accounts: Iterable[str] | None,
    query: str,
    limit: int = 50,
) -> list[dict[str, Any]]:
    parsed = parse_query(query)
    free = parsed["free"]
    thai = bool(_THAI_RE.search(free))
    fts = "" if thai else _fts_query(query)

    where: list[str] = []
    params: list[Any] = []
    if fts:
        where.append("messages_fts MATCH ?")
        params.append(fts)
    if thai and free:
        like = f"%{free}%"
        where.append(
            "(m.subject LIKE ? OR m.snippet LIKE ? OR m.body LIKE ? OR m.from_addr LIKE ? OR m.to_addr LIKE ?)"
        )
        params.extend([like] * 5)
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

    join = " JOIN messages_fts ON messages_fts.rowid = m.rowid" if fts else ""
    order = "bm25(messages_fts), m.date DESC" if fts else "m.date DESC"
    sql = f"SELECT m.* FROM messages m{join} WHERE {' AND '.join(where)} ORDER BY {order} LIMIT ?"
    params.append(max(1, int(limit)))
    rows = conn.execute(sql, params).fetchall()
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

    added = updated = 0
    for processed, row in enumerate(rows, start=1):
        if full:
            try:
                data = cli.imap_get(alias, row["id"]) if provider == cli.PROVIDER_IMAP else cli.gmail_get(alias, row["id"])
            except cli.CliError:
                data = {}
            row.update({key: data[key] for key in ("body", "mailbox", "attachments") if key in data})
            row["size"] = len(data.get("body") or "")
        if upsert_message(conn, alias, row, provider):
            added += 1
        else:
            updated += 1
        if full and row.get("attachments"):
            replace_attachments(conn, alias, str(row["id"]), row["attachments"])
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
        where.append("filename LIKE ?")
        params.append(f"%{name}%")
    if mime:
        where.append("mime LIKE ?")
        params.append(f"%{mime}%")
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


def forget(conn: sqlite3.Connection, alias: str) -> int:
    conn.execute("DELETE FROM attachments WHERE account=?", (alias,))
    cur = conn.execute("DELETE FROM messages WHERE account=?", (alias,))
    conn.commit()
    return cur.rowcount
