"""Hardening regression tests (Tech Lead review: registry, scope, DB, MCP)."""

import io
import json
import os
import sqlite3
import stat
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from google_multi import cli, mailindex, mcp_server, photos


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.cfg = self.root / "config"
        self.data = self.root / "data"
        self.accounts = self.cfg / "accounts.json"
        self.tokens = self.cfg / "tokens"
        self.env = mock.patch.dict(
            os.environ,
            {"GOOGLE_MULTI_CONFIG": str(self.cfg), "GOOGLE_MULTI_DATA": str(self.data)},
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        for attr, value in (
            ("CONFIG_DIR", self.cfg),
            ("TOKENS_DIR", self.tokens),
            ("ACCOUNTS_FILE", self.accounts),
            ("PENDING_DIR", self.cfg / "pending"),
            ("DEFAULT_CLIENT", self.cfg / "client_secret.json"),
        ):
            patcher = mock.patch.object(cli, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def write_registry(self, text: str, mode: int = 0o600) -> None:
        self.cfg.mkdir(parents=True, exist_ok=True)
        self.accounts.write_text(text, encoding="utf-8")
        os.chmod(self.accounts, mode)


class RegistryFailClosedTests(Base):
    def test_corrupt_registry_is_not_overwritten(self):
        self.write_registry('{broken json')
        before = self.accounts.read_bytes()
        with self.assertRaises(cli.CliError):
            cli.register_account("new", cli.PROVIDER_OAUTH)
        self.assertEqual(self.accounts.read_bytes(), before)

    def test_load_registry_raises_on_corruption(self):
        self.write_registry("[1,2,3]")
        with self.assertRaises(cli.CliError):
            cli.load_registry()

    def test_save_keeps_backup_and_top_level_metadata(self):
        self.write_registry(
            json.dumps(
                {
                    "version": 2,
                    "owner": "oat",
                    "notes": {"pin": "keep"},
                    "accounts": {"old": {"provider": "gmail-oauth"}},
                }
            )
        )
        cli.save_registry({"new": {"provider": "gmail-oauth"}})
        data = json.loads(self.accounts.read_text(encoding="utf-8"))
        self.assertEqual(data["owner"], "oat")
        self.assertEqual(data["notes"], {"pin": "keep"})
        self.assertEqual(sorted(data["accounts"]), ["new"])
        backup = self.accounts.with_name(self.accounts.name + ".bak")
        self.assertTrue(backup.exists())
        self.assertIn("old", json.loads(backup.read_text(encoding="utf-8"))["accounts"])
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)

    def test_save_refuses_unparseable_file(self):
        self.write_registry("{still broken")
        before = self.accounts.read_bytes()
        with self.assertRaises(cli.CliError):
            cli.save_registry({"x": {"provider": "gmail-oauth"}})
        self.assertEqual(self.accounts.read_bytes(), before)

    def test_register_account_keeps_other_accounts(self):
        self.write_registry(json.dumps({"version": 2, "accounts": {"one": {"provider": "gmail-oauth"}}}))
        cli.register_account("two", cli.PROVIDER_OAUTH)
        self.assertEqual(sorted(cli.load_registry()), ["one", "two"])


class ScopeTests(Base):
    READONLY = "https://www.googleapis.com/auth/gmail.readonly"
    MODIFY = "https://www.googleapis.com/auth/gmail.modify"

    def test_auth_url_does_not_include_granted_scopes(self):
        url = cli.build_auth_url({"client_id": "i", "client_secret": "s"}, "http://127.0.0.1/", "st", "ch")
        self.assertNotIn("include_granted_scopes", url)
        self.assertIn("gmail.readonly", url)

    def test_granted_scope_must_be_a_subset(self):
        self.assertEqual(cli.check_readonly_scope({"scope": self.READONLY}), [self.READONLY])
        with self.assertRaises(cli.CliError) as ctx:
            cli.check_readonly_scope({"scope": f"{self.READONLY} {self.MODIFY}"})
        self.assertIn("เกิน read-only", str(ctx.exception))
        with self.assertRaises(cli.CliError):
            cli.check_readonly_scope({})  # missing scope fails closed

    def test_stored_broader_scope_blocks_refresh(self):
        self.tokens.mkdir(parents=True, exist_ok=True)
        token = self.tokens / "a.json"
        token.write_text(json.dumps({"refresh_token": "R", "expiry": 0, "scope": self.MODIFY}), encoding="utf-8")
        os.chmod(token, 0o600)
        with mock.patch.object(cli, "_post_token") as post:
            with self.assertRaises(cli.CliError):
                cli.access_token_for("a")
            post.assert_not_called()

    def test_refresh_with_broader_scope_is_rejected_and_not_saved(self):
        self.tokens.mkdir(parents=True, exist_ok=True)
        token = self.tokens / "a.json"
        token.write_text(json.dumps({"refresh_token": "R", "expiry": 0, "scope": self.READONLY}), encoding="utf-8")
        os.chmod(token, 0o600)
        before = token.read_bytes()
        client = {"client_id": "i", "client_secret": "s", "path": "x"}
        with mock.patch.object(cli, "_post_token", return_value={"access_token": "x", "scope": self.MODIFY}):
            with self.assertRaises(cli.CliError):
                cli.access_token_for("a", client=client)
        self.assertEqual(token.read_bytes(), before)

    def complete(self, scope: str) -> int:
        self.cfg.mkdir(parents=True, exist_ok=True)
        (self.cfg / "pending").mkdir(exist_ok=True)
        pending = self.cfg / "pending" / "a.json"
        pending.write_text(
            json.dumps({"state": "s", "redirect_uri": "http://127.0.0.1/", "verifier": "v"}),
            encoding="utf-8",
        )
        token = {"access_token": "at", "refresh_token": "rt", "expires_in": 3600, "scope": scope}
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "exchange_code", return_value=dict(token)), mock.patch.object(
            cli, "load_client", return_value={"client_id": "i", "client_secret": "s", "path": "x"}
        ), mock.patch.object(cli, "_safe_identity", return_value="me@example.com"), redirect_stdout(out), redirect_stderr(err):
            return cli.main(["auth", "complete", "--account", "a", "--url", "http://127.0.0.1/?state=s&code=c"])

    def test_complete_stores_the_real_granted_scope(self):
        self.assertEqual(self.complete(self.READONLY), 0)
        entry = json.loads(self.accounts.read_text(encoding="utf-8"))["accounts"]["a"]
        self.assertEqual(entry["scopes"], [self.READONLY])

    def test_complete_rejects_a_wider_grant(self):
        self.assertEqual(self.complete(self.MODIFY), 2)
        self.assertFalse((self.tokens / "a.json").exists())


class DatabaseHardeningTests(Base):
    def test_db_is_600_and_dir_is_700_under_umask_022(self):
        old = os.umask(0o022)
        try:
            db = self.data / "mail.sqlite"
            conn = mailindex.connect(db)
            conn.close()
            pdb = self.data / "photos.sqlite"
            photos.connect(pdb).close()
        finally:
            os.umask(old)
        for path in (db, pdb):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, path)
            self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700, path.parent)

    def test_wal_and_busy_timeout_are_set(self):
        conn = mailindex.connect(self.data / "mail.sqlite")
        try:
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
            self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone()[0], 5000)
        finally:
            conn.close()
        pconn = photos.connect(self.data / "photos.sqlite")
        try:
            self.assertEqual(pconn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
            self.assertEqual(pconn.execute("PRAGMA busy_timeout").fetchone()[0], 5000)
        finally:
            pconn.close()

    def test_reader_on_a_second_connection_is_not_locked_during_a_write(self):
        path = self.data / "mail.sqlite"
        writer = mailindex.connect(path)
        reader = mailindex.connect(path)
        try:
            writer.execute(
                "INSERT INTO messages (account, id, date, from_addr, subject, snippet, body, size, provider) "
                "VALUES ('a','m1','2026-01-01','x@example.com','s','sn','body',4,'gmail-oauth')"
            )
            # Uncommitted writer + a second reader: WAL + busy_timeout must not raise.
            self.assertEqual(mailindex.search(reader, None, "", 10), [])
            writer.commit()
            self.assertEqual([row["id"] for row in mailindex.search(reader, None, "", 10)], ["m1"])
            self.assertEqual(reader.execute("PRAGMA busy_timeout").fetchone()[0], 5000)
        finally:
            writer.close()
            reader.close()

    def test_sync_commits_in_batches_and_keeps_every_row(self):
        rows = [
            {"id": f"m{i}", "date": "2026-01-01", "from": "a@x.com", "subject": "s", "snippet": "sn"}
            for i in range(7)
        ]
        conn = mailindex.connect(self.data / "mail.sqlite")
        try:
            with mock.patch.object(cli, "account_provider", return_value=cli.PROVIDER_OAUTH), mock.patch.object(
                cli, "gmail_search", return_value=rows
            ):
                stats = mailindex.sync_account(conn, "a", commit_every=2)
            self.assertEqual(stats["added"], 7)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 7)
        finally:
            conn.close()

    def test_photos_index_commits_in_batches(self):
        src = self.root / "takeout"
        src.mkdir()
        for i in range(5):
            (src / f"p{i}.jpg").write_bytes(b"\xff\xd8\xff" + b"0" * 20)
        conn = photos.connect(self.data / "photos.sqlite")
        try:
            stats = photos.index_source(conn, "a", src, commit_every=2)
            self.assertEqual(stats["media"], 5)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM media").fetchone()[0], 5)
        finally:
            conn.close()


class AccessTokenRefreshTests(Base):
    READONLY = "https://www.googleapis.com/auth/gmail.readonly"

    def expired_token(self) -> Path:
        self.tokens.mkdir(parents=True, exist_ok=True)
        token = self.tokens / "a.json"
        token.write_text(
            json.dumps({"refresh_token": "R", "expiry": 0, "scope": self.READONLY}), encoding="utf-8"
        )
        os.chmod(token, 0o600)
        return token

    def test_refresh_is_called_once_and_save_false_skips_the_write(self):
        self.expired_token()
        client = {"client_id": "i", "client_secret": "s", "path": "x"}
        fresh = {"access_token": "new", "refresh_token": "R", "scope": self.READONLY}

        with mock.patch.object(cli, "refresh_access_token", return_value=fresh) as refresh, mock.patch.object(
            cli, "save_token"
        ) as save:
            self.assertEqual(cli.access_token_for("a", client=client, save=False), "new")
        self.assertEqual(refresh.call_count, 1)
        save.assert_not_called()

        with mock.patch.object(cli, "refresh_access_token", return_value=fresh) as refresh, mock.patch.object(
            cli, "save_token"
        ) as save:
            cli.access_token_for("a", client=client)
        self.assertEqual(refresh.call_count, 1)
        self.assertEqual(save.call_count, 1)

    def test_save_false_keeps_the_token_file_bytes(self):
        token = self.expired_token()
        before = token.read_bytes()
        client = {"client_id": "i", "client_secret": "s", "path": "x"}
        with mock.patch.object(
            cli,
            "refresh_access_token",
            return_value={"access_token": "new", "refresh_token": "R", "scope": self.READONLY},
        ):
            cli.access_token_for("a", client=client, save=False)
        self.assertEqual(token.read_bytes(), before)


class RegistryLockTests(Base):
    def test_concurrent_register_keeps_every_account(self):
        import concurrent.futures

        def register(i: int) -> None:
            cli.register_account(f"acc{i}", cli.PROVIDER_OAUTH)

        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
            list(pool.map(register, range(5)))
        self.assertEqual(sorted(cli.load_registry()), [f"acc{i}" for i in range(5)])


class RegistryMutatorLockTests(Base):
    def test_logout_and_register_do_not_lose_each_other(self):
        import concurrent.futures

        cli.register_account("a", cli.PROVIDER_OAUTH)

        def logout() -> None:
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                cli.main(["auth", "logout", "--account", "a"])

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda fn: fn(), [logout, lambda: cli.register_account("b", cli.PROVIDER_OAUTH)]))
        self.assertEqual(sorted(cli.load_registry()), ["b"])

    def test_registry_lock_file_is_private(self):
        cli.register_account("a", cli.PROVIDER_OAUTH)
        lock = self.cfg / "accounts.lock"
        self.assertTrue(lock.exists())
        self.assertEqual(stat.S_IMODE(lock.stat().st_mode), 0o600)


class RetryScopeTests(Base):
    READONLY = ScopeTests.READONLY
    MODIFY = ScopeTests.MODIFY

    def test_401_refresh_with_wider_scope_is_rejected_before_saving(self):
        import urllib.error

        err = urllib.error.HTTPError("https://x/", 401, "unauthorized", {}, io.BytesIO(b"{}"))
        client = {"client_id": "i", "client_secret": "s", "path": "x"}
        with mock.patch.object(cli, "access_token_for", return_value="t"), mock.patch.object(
            cli, "load_client", return_value=client
        ), mock.patch.object(
            cli, "load_token", return_value={"refresh_token": "R", "scope": self.READONLY}
        ), mock.patch.object(
            cli, "refresh_access_token", return_value={"access_token": "n", "scope": self.MODIFY}
        ), mock.patch.object(
            cli, "save_token"
        ) as save, mock.patch.object(
            urllib.request, "urlopen", side_effect=err
        ):
            with self.assertRaises(cli.CliError):
                cli.gmail_request("a", "/messages", {"q": "x"})
        save.assert_not_called()


class ReadPathTests(Base):
    def seed(self) -> Path:
        db = self.data / "mail.sqlite"
        conn = mailindex.connect(db)
        mailindex.upsert_message(
            conn, "a", {"id": "m1", "date": "2026-01-01", "body": "hello", "size": 5}, "gmail-oauth"
        )
        conn.commit()
        conn.close()
        return db

    @staticmethod
    def snapshot(path: Path) -> tuple[bytes, int]:
        stat = path.stat()
        return path.read_bytes(), stat.st_mtime_ns

    def test_read_commands_do_not_touch_the_database(self):
        db = self.seed()
        before = self.snapshot(db)
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["index", "status", "--db", str(db)]), 0)
        self.assertEqual(self.snapshot(db), before)

        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(
                cli.main(["gmail", "search", "--account", "a", "--local", "--db", str(db), "--query", "hello"]),
                0,
            )
        self.assertEqual(self.snapshot(db), before)

        conn = mailindex.connect(db, create=False)
        try:
            self.assertEqual([row["id"] for row in mailindex.search(conn, None, "hello", 5)], ["m1"])
        finally:
            conn.close()
        self.assertEqual(self.snapshot(db), before)

    def test_cli_max_is_capped_at_500(self):
        db = self.seed()
        seen: list[int] = []
        original = mailindex.search

        def spy(conn, accounts, query, limit):
            seen.append(limit)
            return original(conn, accounts, query, limit)

        out = io.StringIO()
        with mock.patch.object(mailindex, "search", side_effect=spy), redirect_stdout(out), redirect_stderr(io.StringIO()):
            self.assertEqual(
                cli.main(["gmail", "search", "--account", "a", "--local", "--db", str(db), "--query", "hello", "--max", "99999"]),
                0,
            )
        self.assertEqual(seen, [500])

    def test_read_path_reports_a_legacy_schema_instead_of_rebuilding(self):
        db = self.data / "mail.sqlite"
        self.data.mkdir(exist_ok=True)
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE messages (account TEXT, id TEXT)")
        conn.commit()
        conn.close()
        before = self.snapshot(db)
        with self.assertRaises(mailindex.IndexNotFound) as ctx:
            mailindex.connect(db, create=False)
        self.assertIn("index sync", str(ctx.exception))
        self.assertEqual(self.snapshot(db), before)

    def test_read_connections_refuse_writes(self):
        db = self.seed()
        conn = mailindex.connect(db, create=False)
        try:
            self.assertEqual(conn.execute("PRAGMA query_only").fetchone()[0], 1)
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("DELETE FROM messages")
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("CREATE TABLE sneaky (x INTEGER)")
        finally:
            conn.close()

        pdb = self.data / "photos.sqlite"
        photos.connect(pdb).close()
        pconn = photos.connect(pdb, create=False)
        try:
            with self.assertRaises(sqlite3.OperationalError):
                pconn.execute("DELETE FROM media")
        finally:
            pconn.close()

    def test_photos_read_path_checks_columns(self):
        db = self.data / "photos.sqlite"
        self.data.mkdir(exist_ok=True)
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE media (account TEXT)")
        conn.commit()
        conn.close()
        with self.assertRaises(photos.IndexNotFound) as ctx:
            photos.connect(db, create=False)
        self.assertIn("filename", str(ctx.exception))

    def test_photos_read_path_reports_a_missing_schema(self):
        db = self.data / "photos.sqlite"
        self.data.mkdir(exist_ok=True)
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE unrelated (x INTEGER)")
        conn.commit()
        conn.close()
        with self.assertRaises(photos.IndexNotFound) as ctx:
            photos.connect(db, create=False)
        self.assertIn("photos index", str(ctx.exception))

    def test_loose_directory_warning_is_printed_once(self):
        shared = self.root / "shared2"
        shared.mkdir(mode=0o755)
        os.chmod(shared, 0o755)
        err = io.StringIO()
        with redirect_stderr(err):
            for _ in range(3):
                mailindex.connect(shared / "mail.sqlite").close()
        self.assertEqual(err.getvalue().count("ไม่เปลี่ยนสิทธิ์"), 1)

    def test_existing_user_directory_mode_is_not_changed(self):
        shared = self.root / "shared"
        shared.mkdir(mode=0o750)
        os.chmod(shared, 0o750)
        err = io.StringIO()
        with redirect_stderr(err):
            conn = mailindex.connect(shared / "mail.sqlite")
            conn.close()
        self.assertEqual(stat.S_IMODE(shared.stat().st_mode), 0o750)
        self.assertIn("ไม่เปลี่ยนสิทธิ์", err.getvalue())


class ForgetTests(Base):
    def test_cli_forget_deletes_rows_with_vacuum(self):
        db = self.data / "mail.sqlite"
        conn = mailindex.connect(db)
        mailindex.upsert_message(conn, "a", {"id": "m1", "body": "hello", "size": 5}, "gmail-oauth")
        conn.commit()
        conn.close()

        pdb = self.data / "photos.sqlite"
        pconn = photos.connect(pdb)
        pconn.execute(
            "INSERT INTO media (account, source, member, filename) VALUES ('a','s','m','f.jpg')"
        )
        pconn.commit()
        pconn.close()

        for argv in (
            ["index", "forget", "--account", "a", "--db", str(db), "--vacuum"],
            ["photos", "forget", "--account", "a", "--db", str(pdb), "--vacuum"],
        ):
            with self.subTest(argv=argv[0]):
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    self.assertEqual(cli.main(argv), 0)

        check = sqlite3.connect(db)
        try:
            self.assertEqual(check.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0)
        finally:
            check.close()
        check = sqlite3.connect(pdb)
        try:
            self.assertEqual(check.execute("SELECT COUNT(*) FROM media").fetchone()[0], 0)
        finally:
            check.close()

    def test_forget_without_a_database_does_not_create_one(self):
        missing = self.data / "missing.sqlite"
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            self.assertEqual(cli.main(["index", "forget", "--account", "a", "--db", str(missing)]), 2)
        self.assertIn("ไม่พบ index", err.getvalue())
        self.assertFalse(missing.exists())

    def test_photos_status_on_a_loose_directory_does_not_crash(self):
        custom = self.root / "photos-store"
        custom.mkdir(mode=0o755)
        pdb = custom / "photos.sqlite"
        photos.connect(pdb).close()
        os.chmod(custom, 0o755)
        # The warning is printed once per path per process; the connect() above
        # already used it up, so reset the dedupe cache before the CLI call.
        photos._WARNED_LOOSE_DIRS.clear()
        err = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err):
            self.assertEqual(cli.main(["photos", "status", "--db", str(pdb)]), 0)
        self.assertIn("ไม่เปลี่ยนสิทธิ์", err.getvalue())


class McpInputTests(Base):
    def test_invalid_message_id_is_rejected(self):
        for bad in ("../../etc", "a/b", "a?x=1", "", "x" * 200):
            with self.subTest(bad=bad[:16]):
                with self.assertRaises(ValueError):
                    mcp_server.get_email("a", bad)

    def test_body_is_capped_with_flag_and_marker(self):
        with mock.patch.object(mcp_server, "MAX_BODY_CHARS", 100), mock.patch.object(
            cli, "_find_in_all", return_value={"id": "x", "body": "q" * 500}
        ):
            data = mcp_server.get_email("a", "abc")
        self.assertTrue(data["body_truncated"])
        self.assertEqual(data["body"].count("q"), 100)
        self.assertIn(mcp_server.UNTRUSTED_OPEN, data["body"])
        self.assertEqual(data["content_trust"], "untrusted")

    def test_imap_value_error_becomes_a_clean_error(self):
        with mock.patch.object(cli, "account_provider", return_value=cli.PROVIDER_IMAP), mock.patch.object(
            cli, "configured_aliases", return_value=["a"]
        ), mock.patch.object(cli, "imap_get", side_effect=ValueError("invalid literal for int()")):
            with self.assertRaises(ValueError) as ctx:
                mcp_server.get_email("a", "abc")
        self.assertIn("message_id ไม่ถูกต้อง", str(ctx.exception))

    def test_non_numeric_max_results_is_a_clean_error(self):
        with self.assertRaises(ValueError) as ctx:
            mcp_server.search_email("a", "x", "abc")
        self.assertIn("max_results", str(ctx.exception))
        with self.assertRaises(ValueError) as ctx:
            mcp_server.search_photos("a", limit="abc")
        self.assertIn("limit", str(ctx.exception))

    def test_accounts_status_hides_the_path(self):
        self.tokens.mkdir(parents=True, exist_ok=True)
        token = self.tokens / "a.json"
        token.write_text(json.dumps({"refresh_token": "R"}), encoding="utf-8")
        os.chmod(token, 0o600)
        data = mcp_server.accounts_status()
        self.assertEqual(data["accounts"][0]["credential"], "token")
        self.assertNotIn(str(self.cfg), json.dumps(data))

    def test_gmail_path_is_url_quoted(self):
        captured = {}

        def fake(alias, path, params=None, retries=2):
            captured["path"] = path
            return {"id": "x", "payload": {"headers": [], "body": {"data": ""}}}

        with mock.patch.object(cli, "gmail_request", side_effect=fake):
            cli.gmail_get("a", "a/b?c=d")
        self.assertEqual(captured["path"], "/messages/a%2Fb%3Fc%3Dd")


if __name__ == "__main__":
    unittest.main()
