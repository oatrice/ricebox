"""Tests for the read-only `doctor` command.

Every fixture lives in a temporary directory; no credential, email, or real
database is touched. The remote probe is always injected or mocked.
"""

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

from google_multi import cli, doctor, mailindex

TOKEN_SECRET = "1//SUPERSECRET-refresh-token-value"
READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
CLIENT_SECRET = "CS-SUPERSECRET-value"


def _mode(path: Path, mode: int) -> None:
    os.chmod(path, mode)


def _write(path: Path, text: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    _mode(path, mode)


class DoctorFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.cfg = root / "config"
        self.data = root / "data"
        self.cfg.mkdir(mode=0o700)
        self.data.mkdir(mode=0o700)
        _mode(self.cfg, 0o700)
        _mode(self.data, 0o700)
        self.tokens = self.cfg / "tokens"
        self.tokens.mkdir(mode=0o700)
        _mode(self.tokens, 0o700)
        _mode(root, 0o700)
        self.accounts = self.cfg / "accounts.json"
        self.client = self.cfg / "client_secret.json"
        self.env = mock.patch.dict(
            os.environ,
            {"GOOGLE_MULTI_CONFIG": str(self.cfg), "GOOGLE_MULTI_DATA": str(self.data)},
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        # Keep cli's module constants in step with the env-driven doctor paths.
        for attr, value in (
            ("CONFIG_DIR", self.cfg),
            ("TOKENS_DIR", self.tokens),
            ("ACCOUNTS_FILE", self.accounts),
            ("DEFAULT_CLIENT", self.client),
            ("PENDING_DIR", self.cfg / "pending"),
        ):
            patcher = mock.patch.object(cli, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)

    # -- fixtures ---------------------------------------------------------

    def write_registry(self, accounts: dict, version: int = 2) -> None:
        _write(self.accounts, json.dumps({"version": version, "accounts": accounts}))

    def write_token(self, alias: str = "oatrice", mode: int = 0o600) -> None:
        _write(
            self.tokens / f"{alias}.json",
            json.dumps(
                {"refresh_token": TOKEN_SECRET, "email": "someone@example.com", "scope": READONLY_SCOPE}
            ),
            mode,
        )

    def write_client(self, mode: int = 0o600) -> None:
        _write(self.client, json.dumps({"installed": {"client_id": "cid", "client_secret": CLIENT_SECRET}}), mode)

    def write_mail_db(self) -> Path:
        path = self.data / "mail.sqlite"
        conn = mailindex.connect(path)
        conn.close()
        return path

    def healthy(self) -> None:
        self.write_registry({"oatrice": {"provider": "gmail-oauth", "email": "someone@example.com"}})
        self.write_token()
        self.write_client()
        self.write_mail_db()

    # -- helpers ----------------------------------------------------------

    def run_checks(self, account: str = "all", check: bool = False, probe=None) -> dict:
        return doctor.run_checks(
            account=account,
            check=check,
            paths=doctor.default_paths(),
            probe=probe,
        )

    def statuses(self, report: dict) -> dict:
        return {c["id"] + (":" + c["account"] if c.get("account") else ""): c["status"] for c in report["checks"]}

    def find(self, report: dict, check_id: str, account: str | None = None) -> dict:
        for c in report["checks"]:
            if c["id"] == check_id and (account is None or c.get("account") == account):
                return c
        raise AssertionError(f"ไม่พบ check {check_id} account={account}: {report['checks']}")


class HealthyTests(DoctorFixture):
    def test_healthy_install_has_no_fail(self):
        self.healthy()
        report = self.run_checks()
        self.assertTrue(report["healthy"])
        self.assertEqual(report["summary"]["fail"], 0)
        self.assertEqual(self.find(report, "registry")["status"], "ok")
        self.assertEqual(self.find(report, "credential", "oatrice")["status"], "ok")
        self.assertEqual(self.find(report, "client")["status"], "ok")
        self.assertEqual(self.find(report, "sqlite:mail")["status"], "ok")
        self.assertEqual(self.find(report, "data-dir")["status"], "ok")
        self.assertEqual(self.find(report, "disk")["status"], "ok")

    def test_offline_by_default_never_calls_probe(self):
        self.healthy()

        def boom(alias):  # pragma: no cover - must not run
            raise AssertionError("probe called without --check")

        report = self.run_checks(probe=boom)
        self.assertTrue(report["healthy"])
        self.assertFalse(any(c["id"] == "api" for c in report["checks"]))

    def test_missing_databases_warn_but_stay_healthy(self):
        self.write_registry({"oatrice": {"provider": "gmail-oauth"}})
        self.write_token()
        self.write_client()
        report = self.run_checks()
        self.assertEqual(self.find(report, "sqlite:mail")["status"], "warn")
        self.assertEqual(self.find(report, "sqlite:photos")["status"], "warn")
        self.assertTrue(report["healthy"])

    def test_imap_account_checks_password_file(self):
        pw = self.cfg / "passwords" / "imap.txt"
        _write(pw, "app-password-value")
        self.write_registry(
            {"imap1": {"provider": "gmail-imap", "passwordFile": str(pw), "email": "x@example.com"}}
        )
        report = self.run_checks()
        self.assertEqual(self.find(report, "credential", "imap1")["status"], "ok")
        # No OAuth account -> client file is not required.
        self.assertEqual(self.find(report, "client")["status"], "ok")


class FailureTests(DoctorFixture):
    def test_missing_token_fails_with_remedy(self):
        self.write_registry({"oatrice": {"provider": "gmail-oauth"}})
        self.write_client()
        report = self.run_checks()
        cred = self.find(report, "credential", "oatrice")
        self.assertEqual(cred["status"], "fail")
        self.assertIn("auth login", cred["remedy"])
        self.assertFalse(report["healthy"])

    def test_wrong_credential_mode_fails(self):
        self.healthy()
        self.write_token(mode=0o644)
        cred = self.find(self.run_checks(), "credential", "oatrice")
        self.assertEqual(cred["status"], "fail")
        self.assertIn("chmod 600", cred["remedy"])

    def test_missing_client_secret_fails_for_oauth(self):
        self.write_registry({"oatrice": {"provider": "gmail-oauth"}})
        self.write_token()
        check = self.find(self.run_checks(), "client")
        self.assertEqual(check["status"], "fail")
        self.assertIn("client_secret", check["remedy"])

    def test_client_secret_wrong_mode_fails(self):
        self.healthy()
        self.write_client(mode=0o644)
        self.assertEqual(self.find(self.run_checks(), "client")["status"], "fail")

    def test_corrupt_registry_fails(self):
        _write(self.accounts, "{not json")
        check = self.find(self.run_checks(), "registry")
        self.assertEqual(check["status"], "fail")
        self.assertTrue(check["remedy"])

    def test_unknown_provider_and_bad_alias_fail(self):
        self.write_registry(
            {
                "Bad/Alias": {"provider": "gmail-oauth"},
                "ok1": {"provider": "carrier-pigeon"},
            }
        )
        self.write_token("ok1")
        self.write_client()
        report = self.run_checks()
        self.assertEqual(self.find(report, "alias", "Bad/Alias")["status"], "fail")
        self.assertEqual(self.find(report, "provider", "ok1")["status"], "fail")

    def test_corrupt_database_fails(self):
        self.healthy()
        (self.data / "mail.sqlite").write_bytes(b"this is not a sqlite database")
        check = self.find(self.run_checks(), "sqlite:mail")
        self.assertEqual(check["status"], "fail")
        self.assertIn("index rebuild", check["remedy"].lower())

    def test_data_dir_wrong_mode_fails(self):
        self.healthy()
        _mode(self.data, 0o755)
        self.assertEqual(self.find(self.run_checks(), "data-dir")["status"], "fail")

    def test_low_disk_is_reported(self):
        self.healthy()
        with mock.patch.object(doctor.shutil, "disk_usage") as usage:
            usage.return_value = mock.Mock(total=10**12, used=10**12 - 50 * 1024**2, free=50 * 1024**2)
            self.assertEqual(self.find(self.run_checks(), "disk")["status"], "fail")
        with mock.patch.object(doctor.shutil, "disk_usage") as usage:
            usage.return_value = mock.Mock(total=10**12, used=10**12 - 500 * 1024**2, free=500 * 1024**2)
            self.assertEqual(self.find(self.run_checks(), "disk")["status"], "warn")

    def test_unknown_account_requested_fails(self):
        self.healthy()
        check = self.find(self.run_checks(account="nope"), "account")
        self.assertEqual(check["status"], "fail")

    def test_account_filter_limits_credential_checks(self):
        self.healthy()
        self.write_registry(
            {
                "oatrice": {"provider": "gmail-oauth"},
                "second": {"provider": "gmail-oauth"},
            }
        )
        self.write_token("second")
        report = self.run_checks(account="second")
        accounts = [c["account"] for c in report["checks"] if c["id"] == "credential"]
        self.assertEqual(accounts, ["second"])


class CheckModeTests(DoctorFixture):
    def test_check_mode_probes_each_account(self):
        self.healthy()
        seen = []

        def probe(alias):
            seen.append(alias)
            return True, "อ่าน All Mail ได้"

        report = self.run_checks(check=True, probe=probe)
        self.assertEqual(seen, ["oatrice"])
        self.assertEqual(self.find(report, "api", "oatrice")["status"], "ok")

    def test_probe_exception_is_a_fail_not_a_crash(self):
        self.healthy()

        def boom(alias):
            raise TimeoutError("imap timeout")

        report = self.run_checks(check=True, probe=boom)
        api = self.find(report, "api", "oatrice")
        self.assertEqual(api["status"], "fail")
        self.assertIn("TimeoutError", api["detail"])
        self.assertFalse(report["healthy"])

    def test_check_mode_failure_is_a_fail(self):
        self.healthy()
        report = self.run_checks(check=True, probe=lambda alias: (False, "token หมดอายุ"))
        api = self.find(report, "api", "oatrice")
        self.assertEqual(api["status"], "fail")
        self.assertIn("auth login", api["remedy"])
        self.assertFalse(report["healthy"])


class OutputTests(DoctorFixture):
    def test_human_output_has_no_secret(self):
        self.healthy()
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(["doctor"])
        text = out.getvalue()
        self.assertEqual(code, 0, text)
        self.assertNotIn(TOKEN_SECRET, text)
        self.assertIn("ok", text)

    def test_json_output_shape_and_redaction(self):
        self.healthy()
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(["doctor", "--json"])
        text = out.getvalue()
        self.assertEqual(code, 0)
        data = json.loads(text)
        self.assertTrue(data["healthy"])
        self.assertIn("summary", data)
        self.assertIsInstance(data["checks"], list)
        for check in data["checks"]:
            self.assertIn(check["status"], {"ok", "warn", "fail"})
            self.assertTrue(check["remedy"] is not None)
        self.assertNotIn(TOKEN_SECRET, text)
        self.assertNotIn(CLIENT_SECRET, text)

    def test_json_output_on_failure_exits_one(self):
        self.write_registry({"oatrice": {"provider": "gmail-oauth"}})
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(["doctor", "--json", "--account", "oatrice"])
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out.getvalue())["healthy"])

    def test_bad_alias_argument_is_a_usage_error(self):
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            code = cli.main(["doctor", "--account", "Bad/Alias"])
        self.assertEqual(code, 2)
        self.assertIn("error:", err.getvalue())


if __name__ == "__main__":
    unittest.main()


class FtsSyncTests(DoctorFixture):
    def seed_messages(self) -> None:
        conn = mailindex.connect(self.data / "mail.sqlite")
        try:
            for i in range(2):
                mailindex.upsert_message(
                    conn,
                    "a",
                    {"id": f"m{i}", "date": "2026-01-01", "subject": "hello", "body": "hello world", "size": 11},
                    "gmail-oauth",
                )
            conn.commit()
        finally:
            conn.close()

    def seed_identical(self) -> None:
        conn = mailindex.connect(self.data / "mail.sqlite")
        try:
            for i in range(2):
                mailindex.upsert_message(
                    conn,
                    "a",
                    {
                        "id": f"same{i}",
                        "date": "2026-01-01",
                        "from": "a@x.com",
                        "subject": "hello",
                        "snippet": "hello world",
                        "body": "hello world hello",
                        "size": 17,
                    },
                    "gmail-oauth",
                )
            conn.commit()
        finally:
            conn.close()

    def test_repeated_words_are_not_a_false_warning(self):
        self.seed_identical()
        check = self.find(self.run_checks(), "sqlite:mail")
        self.assertEqual(check["status"], "ok", check)

    def test_empty_document_is_not_a_false_failure(self):
        conn = mailindex.connect(self.data / "mail.sqlite")
        try:
            mailindex.upsert_message(conn, "a", {"id": "empty", "date": "2026-01-01"}, "gmail-oauth")
            conn.commit()
        finally:
            conn.close()
        check = self.find(self.run_checks(), "sqlite:mail")
        self.assertEqual(check["status"], "ok", check)

    def test_extra_index_document_fails(self):
        self.seed_identical()
        conn = sqlite3.connect(self.data / "mail.sqlite")
        conn.execute(
            "INSERT INTO messages_fts(rowid, subject, body, from_addr, to_addr, snippet) "
            "VALUES (999, 'ghost', '', '', '', '')"
        )
        conn.commit()
        conn.close()
        check = self.find(self.run_checks(), "sqlite:mail")
        self.assertEqual(check["status"], "fail", check)
        self.assertIn("index rebuild", check["remedy"])

    def test_partially_indexed_messages_warn(self):
        self.seed_identical()
        conn = sqlite3.connect(self.data / "mail.sqlite")
        row = conn.execute(
            "SELECT rowid, subject, body, from_addr, to_addr, snippet FROM messages ORDER BY rowid LIMIT 1"
        ).fetchone()
        conn.execute(
            "INSERT INTO messages_fts(messages_fts, rowid, subject, body, from_addr, to_addr, snippet) "
            "VALUES('delete', ?, ?, ?, ?, ?, ?)",
            tuple(row),
        )
        conn.commit()
        conn.close()
        check = self.find(self.run_checks(), "sqlite:mail")
        self.assertEqual(check["status"], "warn", check)
        self.assertIn("index rebuild", check["remedy"])

    def test_desynced_fts_is_reported_and_rebuild_repairs_it(self):
        self.seed_messages()
        conn = sqlite3.connect(self.data / "mail.sqlite")
        conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('delete-all')")
        conn.commit()
        conn.close()

        check = self.find(self.run_checks(), "sqlite:mail")
        self.assertEqual(check["status"], "fail")
        self.assertIn("index rebuild", check["remedy"])

        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(["index", "rebuild"])
        self.assertEqual(code, 0)

        conn = mailindex.connect(self.data / "mail.sqlite")
        try:
            self.assertEqual(len(mailindex.search(conn, None, "hello", 10)), 2)
        finally:
            conn.close()
        self.assertEqual(self.find(self.run_checks(), "sqlite:mail")["status"], "ok")


class DoctorHardeningTests(DoctorFixture):
    """Regression tests for the doctor QA round (D1–D6)."""

    def test_check_probe_passes_save_false(self):
        self.healthy()
        seen = []

        def spy(alias, save=True):
            seen.append(save)
            return True, "ok"

        with mock.patch.object(cli, "_check_credential", side_effect=spy):
            report = self.run_checks(check=True)
        self.assertEqual(seen, [False])
        self.assertTrue(report["healthy"])

    def test_access_token_save_false_does_not_rewrite_the_token(self):
        self.healthy()
        path = self.tokens / "oatrice.json"
        path.write_text(
            json.dumps({"refresh_token": "R", "expiry": 0, "scope": READONLY_SCOPE}), encoding="utf-8"
        )
        _mode(path, 0o600)
        before = path.read_bytes()
        fresh = {"access_token": "new-access", "expires_in": 3600}
        with mock.patch.object(cli, "_post_token", return_value=fresh):
            token = cli.access_token_for("oatrice", save=False)
        self.assertEqual(token, "new-access")
        self.assertEqual(path.read_bytes(), before)
        with mock.patch.object(cli, "_post_token", return_value=fresh):
            cli.access_token_for("oatrice", save=True)
        self.assertIn("new-access", json.loads(path.read_text(encoding="utf-8"))["access_token"])

    def test_broken_client_json_fails(self):
        self.write_registry({"oatrice": {"provider": "gmail-oauth"}})
        self.write_token()
        _write(self.client, "{not json")
        self.assertEqual(self.find(self.run_checks(), "client")["status"], "fail")

    def test_client_without_client_id_or_secret_fails(self):
        self.write_registry({"oatrice": {"provider": "gmail-oauth"}})
        self.write_token()
        _write(self.client, json.dumps({"installed": {}}))
        check = self.find(self.run_checks(), "client")
        self.assertEqual(check["status"], "fail")
        self.assertIn("client_id", check["remedy"])

    def test_web_client_is_rejected(self):
        self.write_registry({"oatrice": {"provider": "gmail-oauth"}})
        self.write_token()
        _write(
            self.client,
            json.dumps({"web": {"client_id": "i", "client_secret": "s"}}),
        )
        self.assertEqual(self.find(self.run_checks(), "client")["status"], "fail")

    def test_database_without_index_tables_fails(self):
        self.healthy()
        self.db = self.data / "mail.sqlite"
        self.db.unlink()
        conn = sqlite3.connect(self.db)
        conn.execute("CREATE TABLE unrelated (x INTEGER)")
        conn.commit()
        conn.close()
        check = self.find(self.run_checks(), "sqlite:mail")
        self.assertEqual(check["status"], "fail")
        self.assertIn("messages", check["detail"])

    def test_photo_db_without_media_table_fails(self):
        self.healthy()
        photos_db = self.data / "photos.sqlite"
        conn = sqlite3.connect(photos_db)
        conn.execute("CREATE TABLE unrelated (x INTEGER)")
        conn.commit()
        conn.close()
        self.assertEqual(self.find(self.run_checks(), "sqlite:photos")["status"], "fail")

    def test_config_and_tokens_dir_modes_are_checked(self):
        self.healthy()
        _mode(self.cfg, 0o755)
        self.assertEqual(self.find(self.run_checks(), "config-dir")["status"], "fail")
        _mode(self.cfg, 0o700)
        _mode(self.tokens, 0o755)
        self.assertEqual(self.find(self.run_checks(), "tokens-dir")["status"], "fail")

    def test_raw_provider_value_is_not_echoed(self):
        secret = "SUPER-SECRET-PROVIDER-VALUE"
        self.write_registry({"oatrice": {"provider": secret}})
        out = io.StringIO()
        with redirect_stdout(out):
            cli.main(["doctor", "--json"])
        self.assertNotIn(secret, out.getvalue())

    def test_token_with_wider_scope_is_a_fail(self):
        self.write_registry({"oatrice": {"provider": "gmail-oauth"}})
        _write(
            self.tokens / "oatrice.json",
            json.dumps(
                {
                    "refresh_token": "R",
                    "scope": f"{READONLY_SCOPE} https://www.googleapis.com/auth/gmail.modify",
                }
            ),
        )
        check = self.find(self.run_checks(), "credential", "oatrice")
        self.assertEqual(check["status"], "fail")
        self.assertIn("auth login", check["remedy"])

    def test_token_without_scope_is_a_fail(self):
        self.write_registry({"oatrice": {"provider": "gmail-oauth"}})
        _write(self.tokens / "oatrice.json", json.dumps({"refresh_token": "R"}))
        check = self.find(self.run_checks(), "credential", "oatrice")
        self.assertEqual(check["status"], "fail")
        self.assertIn("scope", check["detail"])

    def test_invalid_token_filename_is_reported(self):
        self.write_registry({"oatrice": {"provider": "gmail-oauth"}})
        self.write_token()
        _write(self.tokens / "BadAlias.json", json.dumps({"refresh_token": TOKEN_SECRET}))
        report = self.run_checks()
        self.assertEqual(self.find(report, "alias", "BadAlias")["status"], "fail")
        self.assertFalse(any(c.get("account") == "BadAlias" and c["status"] == "ok" for c in report["checks"]))
