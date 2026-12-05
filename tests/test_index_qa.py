"""Regression tests for the v0.3 QA/security findings (issue #5 follow-up).

Synthetic data only: no credential, no Gmail/IMAP call, every database lives in
a temporary directory.
"""

import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from google_multi import cli, mailindex, mcp_server, photos

MESSAGES_DDL = """
CREATE TABLE messages (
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
"""


class IndexCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.db = self.root / "mail.sqlite"
        self.env = mock.patch.dict(os.environ, {"GOOGLE_MULTI_DATA": str(self.root)})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.cfg = self.root / "config"
        for attr, value in (
            ("CONFIG_DIR", self.cfg),
            ("TOKENS_DIR", self.cfg / "tokens"),
            ("ACCOUNTS_FILE", self.cfg / "accounts.json"),
            ("PENDING_DIR", self.cfg / "pending"),
            ("DEFAULT_CLIENT", self.cfg / "client_secret.json"),
        ):
            patcher = mock.patch.object(cli, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def seed(self) -> sqlite3.Connection:
        conn = mailindex.connect(self.db)
        self.addCleanup(conn.close)
        mailindex.upsert_message(
            conn,
            "a",
            {
                "id": "m1",
                "date": "2026-01-01",
                "from": "oa@x.com",
                "subject": 'นัดประชุมวันศุกร์ วาระ a"b',
                "snippet": "นัดประชุมวันศุกร์",
                "body": 'นัดประชุมวันศุกร์ วาระสำคัญ a"b',
                "size": 9999,
            },
            "gmail-oauth",
        )
        mailindex.upsert_message(
            conn,
            "a",
            {"id": "m2", "date": "2026-01-02", "from": "other@example.com", "subject": "รายงาน", "snippet": "ประชุม", "body": "ประชุม"},
            "gmail-oauth",
        )
        conn.commit()
        return conn

    def ids(self, conn, query: str) -> list[str]:
        return [row["id"] for row in mailindex.search(conn, None, query, 20)]


class FtsSyntaxTests(IndexCase):
    def test_metacharacters_never_raise(self):
        conn = self.seed()
        for query in ['a"b', "(report", "AND", "NOT", "NEAR", '"', "foo*", "a:b", "col:x AND", "((("]:
            with self.subTest(query=query):
                mailindex.search(conn, None, query, 5)  # must not raise

    def test_quoted_quote_still_matches_text(self):
        conn = self.seed()
        self.assertEqual(self.ids(conn, 'a"b'), ["m1"])

    def test_boolean_only_query_returns_nothing(self):
        conn = self.seed()
        self.assertEqual(self.ids(conn, "AND"), [])


class ThaiQueryTests(IndexCase):
    def test_multi_word_thai_is_and_not_phrase(self):
        conn = self.seed()
        self.assertEqual(self.ids(conn, "ประชุม วาระ"), ["m1"])
        self.assertEqual(self.ids(conn, "ประชุม การเงิน"), [])

    def test_thai_path_keeps_from_filter(self):
        conn = self.seed()
        self.assertEqual(self.ids(conn, "from:other@example.com ประชุม"), ["m2"])
        self.assertEqual(self.ids(conn, "from:oa@x.com ประชุม"), ["m1"])

    def test_thai_path_keeps_subject_and_date_filters(self):
        conn = self.seed()
        self.assertEqual(self.ids(conn, "subject:รายงาน ประชุม"), ["m2"])
        self.assertEqual(self.ids(conn, "after:2026-01-02 ประชุม"), ["m2"])


class EnglishFilterTests(IndexCase):
    def test_english_path_keeps_from_filter(self):
        conn = self.seed()
        self.assertEqual(self.ids(conn, "from:example.com report"), [])
        self.assertEqual(self.ids(conn, 'from:"other@example.com" ประชุม'), ["m2"])

    def test_from_filter_is_substring_not_phrase_only(self):
        conn = self.seed()
        self.assertEqual(self.ids(conn, "from:oa@x.com"), ["m1"])


class FtsRepairTests(IndexCase):
    def test_preexisting_rows_are_indexed_on_connect(self):
        raw = sqlite3.connect(self.db)
        raw.executescript(MESSAGES_DDL)
        raw.execute(
            "INSERT INTO messages (account, id, date, from_addr, subject, snippet, body, size, provider) "
            "VALUES ('a','legacy','2026-01-01','oa@x.com','legacy subject','legacy','legacy body',10,'gmail-oauth')"
        )
        raw.commit()
        raw.close()

        conn = mailindex.connect(self.db)
        try:
            self.assertEqual(self.ids(conn, "legacy"), ["legacy"])
            self.assertEqual(
                conn.execute("PRAGMA user_version").fetchone()[0], mailindex.SCHEMA_VERSION
            )
        finally:
            conn.close()

    def test_rebuild_is_idempotent_and_keeps_rows(self):
        conn = self.seed()
        conn.close()
        conn = mailindex.connect(self.db)
        try:
            self.assertEqual(len(self.ids(conn, "ประชุม")), 2)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 2)
        finally:
            conn.close()


class SyncTests(IndexCase):
    def sync(self, full: bool, get_result=None, get_error=None) -> dict:
        rows = [
            {"id": "m1", "date": "2026-01-01", "from": "oa@x.com", "subject": "s", "snippet": "sn"},
        ]
        conn = mailindex.connect(self.db)
        self.addCleanup(conn.close)
        with mock.patch.object(cli, "account_provider", return_value=cli.PROVIDER_OAUTH), mock.patch.object(
            cli, "gmail_search", return_value=rows
        ), mock.patch.object(
            cli,
            "gmail_get",
            side_effect=get_error if get_error else None,
            return_value=get_result,
        ):
            return mailindex.sync_account(conn, "a", full=full)

    def stored(self) -> sqlite3.Row:
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute("SELECT * FROM messages WHERE id='m1'").fetchone()
        finally:
            conn.close()

    def test_failed_fetch_keeps_cached_body_and_size(self):
        self.sync(full=True, get_result={"body": "old body", "mailbox": "all", "attachments": []})
        stats = self.sync(full=True, get_error=cli.CliError("network down"))
        self.assertEqual(stats["fetchFailed"], 1)
        row = self.stored()
        self.assertEqual(row["body"], "old body")
        self.assertEqual(row["size"], len("old body"))

    def test_provider_size_is_not_replaced_by_body_length(self):
        self.sync(full=True, get_result={"body": "hello", "size": 9999})
        self.assertEqual(self.stored()["size"], 9999)

    def test_metadata_only_sync_keeps_body(self):
        self.sync(full=True, get_result={"body": "full body"})
        self.sync(full=False)
        row = self.stored()
        self.assertEqual(row["body"], "full body")
        self.assertEqual(row["size"], len("full body"))

    def test_empty_attachment_list_clears_old_rows(self):
        self.sync(full=True, get_result={"body": "b", "attachments": [{"filename": "a.pdf"}, {"filename": "b.pdf"}]})
        self.assertEqual(self.attachment_count(), 2)
        self.sync(full=True, get_result={"body": "b", "attachments": []})
        self.assertEqual(self.attachment_count(), 0)

    def attachment_count(self) -> int:
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute("SELECT COUNT(*) FROM attachments").fetchone()[0]
        finally:
            conn.close()


class AttachmentTests(IndexCase):
    def setUp(self):
        super().setUp()
        self.conn = mailindex.connect(self.db)

    def tearDown(self):
        self.conn.close()

    def test_duplicate_filenames_without_part_id_both_survive(self):
        mailindex.replace_attachments(
            self.conn, "a", "m1", [{"filename": "same.bin"}, {"filename": "same.bin"}]
        )
        self.conn.commit()
        rows = mailindex.search_attachments(self.conn, None)
        self.assertEqual(len(rows), 2)
        self.assertEqual(len({row["part_id"] for row in rows}), 2)

    def test_like_wildcards_are_literal(self):
        mailindex.replace_attachments(
            self.conn,
            "a",
            "m1",
            [{"filename": "100% off.pdf"}, {"filename": "100x off.pdf"}, {"filename": "a_b.pdf"}, {"filename": "axb.pdf"}],
        )
        self.conn.commit()
        self.assertEqual([r["filename"] for r in mailindex.search_attachments(self.conn, None, name="%")], ["100% off.pdf"])
        self.assertEqual([r["filename"] for r in mailindex.search_attachments(self.conn, None, name="_")], ["a_b.pdf"])


class ReadOnlyCommandTests(IndexCase):
    def run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_index_status_does_not_create_a_database(self):
        code, _, err = self.run_cli(["index", "status"])
        self.assertEqual(code, 2)
        self.assertIn("ไม่พบ index", err)
        self.assertFalse(self.db.exists())
        self.assertFalse((self.root / "photos.sqlite").exists())

    def test_photos_status_does_not_create_a_database(self):
        code, _, err = self.run_cli(["photos", "status"])
        self.assertEqual(code, 2)
        self.assertIn("ไม่พบ photo index", err)
        self.assertFalse((self.root / "photos.sqlite").exists())

    def test_corrupt_database_is_a_clean_exit_two(self):
        self.db.write_bytes(b"not a database at all")
        code, _, err = self.run_cli(["index", "status"])
        self.assertEqual(code, 2)
        self.assertIn("error:", err)
        self.assertNotIn("Traceback", err)

    def test_local_search_warns_about_ignored_operators(self):
        self.seed()
        code, _, err = self.run_cli(["gmail", "search", "--account", "a", "--local", "--query", "is:unread ประชุม"])
        self.assertEqual(code, 0)
        self.assertIn("is", err)

    def test_missing_alias_is_named_before_the_client_file(self):
        code, _, err = self.run_cli(["gmail", "get", "--account", "missing-alias", "--id", "x"])
        self.assertEqual(code, 2)
        self.assertIn("ยังไม่ได้ตั้งค่าบัญชี", err)
        self.assertNotIn("OAuth client", err)


class CredentialModeTests(IndexCase):
    def write(self, name: str, payload: dict, mode: int) -> Path:
        self.cfg.mkdir(parents=True, exist_ok=True)
        path = self.cfg / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        os.chmod(path, mode)
        return path

    def test_token_mode_fails_closed_but_status_still_renders(self):
        tokens = self.cfg / "tokens"
        tokens.mkdir(parents=True, exist_ok=True)
        token = tokens / "a.json"
        token.write_text(json.dumps({"refresh_token": "x"}), encoding="utf-8")
        os.chmod(token, 0o644)
        self.write("accounts.json", {"version": 2, "accounts": {"a": {"provider": "gmail-oauth"}}}, 0o600)

        with self.assertRaises(cli.CliError) as ctx:
            cli.load_token("a")
        self.assertIn("chmod 600", str(ctx.exception))

        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(["auth", "status", "--account", "a", "--json"])
        self.assertEqual(code, 0)
        data = json.loads(out.getvalue())
        self.assertEqual(data[0]["status"], "insecure")
        self.assertIn("chmod 600", data[0]["detail"])

    def test_client_and_app_password_modes_fail_closed(self):
        client = self.write("client_secret.json", {"installed": {"client_id": "i", "client_secret": "s"}}, 0o644)
        with self.assertRaises(cli.CliError) as ctx:
            cli.load_client(str(client))
        self.assertIn("chmod 600", str(ctx.exception))

        pw = self.cfg / "pw.txt"
        pw.write_text("abcdefghijklmnop", encoding="utf-8")
        os.chmod(pw, 0o640)
        with self.assertRaises(cli.CliError):
            cli._imap_password({"passwordFile": str(pw)})

    def test_private_files_still_load(self):
        client = self.write("client_secret.json", {"installed": {"client_id": "i", "client_secret": "s"}}, 0o600)
        self.assertEqual(cli.load_client(str(client))["client_id"], "i")


class McpBoundaryTests(IndexCase):
    def test_body_is_capped_and_marked_untrusted(self):
        payload = {
            "id": "abc",
            "body": "x" * 60_000,
            "attachments": [{"filename": "../../etc/passwd"}],
        }
        with mock.patch.object(cli, "_find_in_all", return_value=payload):
            data = mcp_server.get_email("a", "abc123")
        self.assertTrue(data["body_truncated"])
        self.assertEqual(data["content_trust"], "untrusted")
        self.assertIn(mcp_server.UNTRUSTED_OPEN, data["body"])
        self.assertIn(mcp_server.UNTRUSTED_CLOSE, data["body"])
        self.assertEqual(data["body"].count("x"), mcp_server.MAX_BODY_CHARS)
        self.assertEqual(data["attachments"][0]["filename"], "etcpasswd")

    def test_invalid_message_id_is_rejected(self):
        for bad in ("../../etc/passwd", "a b", "", "x" * 200):
            with self.subTest(bad=bad[:20]):
                with self.assertRaises(ValueError):
                    mcp_server.get_email("a", bad)

    def test_accounts_status_does_not_return_paths(self):
        tokens = self.cfg / "tokens"
        tokens.mkdir(parents=True, exist_ok=True)
        token = tokens / "a.json"
        token.write_text(json.dumps({"refresh_token": "x"}), encoding="utf-8")
        os.chmod(token, 0o600)
        data = mcp_server.accounts_status()
        self.assertEqual(data["accounts"][0]["credential"], "token")
        self.assertNotIn(str(self.cfg), json.dumps(data))


class RetentionTests(IndexCase):
    def test_forget_vacuum_removes_deleted_text_from_the_file(self):
        marker = "SECRETWORDXYZ123"
        conn = mailindex.connect(self.db)
        mailindex.upsert_message(
            conn, "a", {"id": "m1", "date": "2026-01-01", "body": f"body {marker}", "size": 20}, "gmail-oauth"
        )
        conn.commit()
        self.assertEqual(conn.execute("PRAGMA secure_delete").fetchone()[0], 1)
        self.assertEqual(mailindex.forget(conn, "a", vacuum=True), 1)
        self.assertEqual(mailindex.search(conn, None, marker, 10), [])
        conn.close()
        self.assertNotIn(marker.encode(), self.db.read_bytes())


class ConnectionModeTests(unittest.TestCase):
    def test_create_false_refuses_a_missing_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(mailindex.IndexNotFound):
                mailindex.connect(Path(tmp) / "nope.sqlite", create=False)
            with self.assertRaises(photos.IndexNotFound):
                photos.connect(Path(tmp) / "nope.sqlite", create=False)

    def test_written_index_is_private(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mail.sqlite"
            conn = mailindex.connect(path)
            conn.close()
            self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")
            self.assertEqual(oct((path.parent).stat().st_mode & 0o777), "0o700")


if __name__ == "__main__":
    unittest.main()
