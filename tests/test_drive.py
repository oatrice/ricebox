import io
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from google_multi import cli, drive


def item(file_id="f1", name="invoice.pdf", mime="application/pdf", modified="2026-01-02T03:04:05Z", **extra):
    base = {
        "id": file_id,
        "name": name,
        "mimeType": mime,
        "size": "1234",
        "modifiedTime": modified,
        "owners": [{"emailAddress": "me@example.com"}],
        "parents": ["p1"],
        "webViewLink": f"https://drive.google.com/file/d/{file_id}/view",
    }
    base.update(extra)
    return base


class QueryTests(unittest.TestCase):
    def test_query_uses_literal_stem_and_dates(self):
        q = cli.build_drive_query("*.pdf", "application/pdf", "2026-01-01", "2026-02-01")
        self.assertIn("trashed = false", q)
        self.assertIn("name contains '.pdf'", q)
        self.assertIn("mimeType = 'application/pdf'", q)
        self.assertIn("modifiedTime >= '2026-01-01T00:00:00'", q)
        self.assertIn("modifiedTime <= '2026-02-01T23:59:59'", q)

    def test_query_skips_mime_glob_and_escapes_quote(self):
        q = cli.build_drive_query("o'brien*", "image/*")
        self.assertNotIn("mimeType", q)
        self.assertIn("name contains 'o\\'brien'", q)

    def test_glob_match_is_case_insensitive(self):
        self.assertTrue(drive.matches("Invoice-2026.PDF", "*.pdf"))
        self.assertFalse(drive.matches("Invoice-2026.PDF", "*.docx"))


class RowTests(unittest.TestCase):
    def test_row_flattens_owners_and_parents(self):
        row = drive.row_from_api("main", item())
        self.assertEqual(row["account"], "main")
        self.assertEqual(row["owners"], "me@example.com")
        self.assertEqual(row["parents"], "p1")
        self.assertEqual(row["size"], 1234)
        self.assertEqual(row["modified"], "2026-01-02T03:04:05Z")

    def test_row_requires_id(self):
        with self.assertRaises(ValueError):
            drive.row_from_api("main", {"name": "x"})


class IndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "drive.sqlite"

    def test_upsert_is_idempotent_and_updates(self):
        conn = drive.connect(self.db)
        self.addCleanup(conn.close)
        self.assertEqual(drive.upsert(conn, "main", [item()]), 1)
        self.assertEqual(drive.upsert(conn, "main", [item()]), 1)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 1)
        drive.upsert(conn, "main", [item(name="renamed.pdf", modified="2026-03-01T00:00:00Z")])
        rows = drive.search(conn, ["main"], name="*.pdf")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "renamed.pdf")
        self.assertEqual(rows[0]["modified"], "2026-03-01T00:00:00Z")

    def test_same_id_in_two_accounts_stays_separate(self):
        conn = drive.connect(self.db)
        self.addCleanup(conn.close)
        drive.upsert(conn, "main", [item()])
        drive.upsert(conn, "work", [item()])
        rows = drive.search(conn, None)
        self.assertEqual({r["account"] for r in rows}, {"main", "work"})

    def test_search_filters_name_mime_and_dates(self):
        conn = drive.connect(self.db)
        self.addCleanup(conn.close)
        drive.upsert(
            conn,
            "main",
            [
                item("a", "Invoice-Jan.pdf", "application/pdf", "2026-01-10T00:00:00Z"),
                item("b", "invoice-feb.pdf", "application/pdf", "2026-02-10T00:00:00Z"),
                item("c", "photo.jpg", "image/jpeg", "2026-02-11T00:00:00Z"),
            ],
        )
        self.assertEqual([r["id"] for r in drive.search(conn, ["main"], name="invoice*")], ["b", "a"])
        self.assertEqual([r["id"] for r in drive.search(conn, ["main"], mime="image/*")], ["c"])
        self.assertEqual(
            [r["id"] for r in drive.search(conn, ["main"], since="2026-02-01", until="2026-02-28")],
            ["c", "b"],
        )

    def test_missing_index_before_create(self):
        with self.assertRaises(drive.IndexNotFound):
            drive.connect(self.db, create=False)
        self.assertFalse(self.db.exists())


class PaginationTests(unittest.TestCase):
    def test_drive_list_follows_next_page_and_stops_at_limit(self):
        pages = [
            {"files": [item("a"), item("b")], "nextPageToken": "t2"},
            {"files": [item("c")]},
        ]
        with mock.patch.object(cli, "drive_request", side_effect=pages) as call:
            rows = cli.drive_list("main", "*.pdf", None, None, None, limit=2)
        self.assertEqual([r["id"] for r in rows], ["a", "b"])
        self.assertEqual(call.call_count, 1)

        with mock.patch.object(cli, "drive_request", side_effect=pages):
            rows = cli.drive_list("main", None, None, None, None, limit=3)
        self.assertEqual([r["id"] for r in rows], ["a", "b", "c"])

    def test_drive_list_applies_local_glob(self):
        with mock.patch.object(cli, "drive_request", return_value={"files": [item(name="a.doc")]}):
            rows = cli.drive_list("main", "*.pdf", None, None, None, limit=10)
        self.assertEqual(rows, [])


class ScopeTests(unittest.TestCase):
    def test_drive_login_requests_both_scopes(self):
        url = cli.build_auth_url(
            {"client_id": "cid", "client_secret": "s"}, "http://127.0.0.1:1/", "st", "ch", cli.SOURCE_SCOPES["drive"]
        )
        self.assertIn("gmail.readonly", url)
        self.assertIn("drive.readonly", url)

    def test_gmail_login_keeps_single_scope(self):
        url = cli.build_auth_url({"client_id": "cid", "client_secret": "s"}, "http://127.0.0.1:1/", "st", "ch")
        self.assertNotIn("drive.readonly", url)

    def test_check_readonly_scope_allows_drive_and_rejects_unknown(self):
        ok = {"scope": " ".join(cli.SOURCE_SCOPES["drive"])}
        self.assertEqual(len(cli.check_readonly_scope(ok)), 2)
        bad = {"scope": "https://www.googleapis.com/auth/drive"}
        with self.assertRaises(cli.CliError):
            cli.check_readonly_scope(bad)

    def test_token_sources(self):
        tok = {"scope": " ".join(cli.SOURCE_SCOPES["drive"])}
        self.assertEqual(cli.token_sources(tok), ["gmail", "drive"])
        self.assertEqual(cli.token_sources({"scope": " ".join(cli.SOURCE_SCOPES["gmail"])}), ["gmail"])


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config = self.root / "config"
        self.data = self.root / "data"
        self.env = mock.patch.dict(
            os.environ,
            {"GOOGLE_MULTI_CONFIG": str(self.config), "GOOGLE_MULTI_DATA": str(self.data)},
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        self._originals = {name: getattr(cli, name) for name in ("CONFIG_DIR", "TOKENS_DIR", "PENDING_DIR", "DEFAULT_CLIENT", "ACCOUNTS_FILE")}
        cli.CONFIG_DIR = self.config
        cli.TOKENS_DIR = self.config / "tokens"
        cli.PENDING_DIR = self.config / "pending"
        cli.DEFAULT_CLIENT = self.config / "client_secret.json"
        cli.ACCOUNTS_FILE = self.config / "accounts.json"
        for name, value in self._originals.items():
            self.addCleanup(setattr, cli, name, value)

    def _token(self, alias="main", scope=None):
        cli.TOKENS_DIR.mkdir(parents=True, exist_ok=True)
        tok = {
            "access_token": "at",
            "refresh_token": "rt",
            "expiry": 9999999999,
            "scope": scope or " ".join(cli.SOURCE_SCOPES["drive"]),
            "alias": alias,
            "email": "me@example.com",
        }
        path = cli.TOKENS_DIR / f"{alias}.json"
        path.write_text(json.dumps(tok))
        path.chmod(0o600)
        cli.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        (cli.CONFIG_DIR / "client_secret.json").write_text(
            json.dumps({"installed": {"client_id": "cid", "client_secret": "sec", "redirect_uris": ["http://127.0.0.1"]}})
        )
        (cli.CONFIG_DIR / "client_secret.json").chmod(0o600)
        return tok

    def test_local_search_prints_account_and_index(self):
        conn = drive.connect(self.data / "drive.sqlite")
        drive.upsert(conn, "main", [item()])
        conn.close()
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            code = cli.main(["drive", "search", "--account", "main", "--name", "*.pdf", "--local"])
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn("[main]", text)
        self.assertIn("invoice.pdf", text)

    def test_search_requires_drive_scope(self):
        self._token(scope=" ".join(cli.SOURCE_SCOPES["gmail"]))
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            code = cli.main(["drive", "search", "--account", "main", "--name", "*.pdf"])
        self.assertEqual(code, 2)
        self.assertIn("--source drive", err.getvalue())

    def test_get_writes_private_file_and_refuses_overwrite(self):
        self._token()
        dest = self.root / "out" / "invoice.pdf"
        with mock.patch.object(cli, "drive_request", return_value={"name": "invoice.pdf", "mimeType": "application/pdf"}), \
             mock.patch.object(cli, "drive_download", return_value=b"PDFDATA"):
            code = cli.main(["drive", "get", "--account", "main", "--id", "f1", "--export-to", str(dest)])
        self.assertEqual(code, 0)
        self.assertEqual(dest.read_bytes(), b"PDFDATA")
        self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o600)
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            again = cli.main(["drive", "get", "--account", "main", "--id", "f1", "--export-to", str(dest)])
        self.assertEqual(again, 2)
        self.assertIn("มีอยู่แล้ว", err.getvalue())

    def test_get_google_doc_uses_export(self):
        self._token()
        dest = self.root / "doc.txt"
        with mock.patch.object(
            cli, "drive_request", return_value={"name": "notes", "mimeType": "application/vnd.google-apps.document"}
        ), mock.patch.object(cli, "drive_download", return_value=b"hello") as dl:
            code = cli.main(["drive", "get", "--account", "main", "--id", "d1", "--export-to", str(dest)])
        self.assertEqual(code, 0)
        self.assertEqual(dest.read_bytes(), b"hello")
        self.assertIn("/export", dl.call_args[0][1])

    def test_index_persists_metadata(self):
        self._token()
        with mock.patch.object(cli, "drive_request", return_value={"files": [item()]}):
            code = cli.main(["drive", "index", "--account", "main"])
        self.assertEqual(code, 0)
        conn = drive.connect(self.data / "drive.sqlite", create=False)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
