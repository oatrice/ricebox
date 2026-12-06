import base64
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from google_multi import cli, exif, mailindex, mcp_server


def b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


class HelperTests(unittest.TestCase):
    def test_alias_rules(self):
        self.assertEqual(cli._check_alias("oatrice-dev"), "oatrice-dev")
        self.assertEqual(cli._check_alias("anirut-311"), "anirut-311")
        with self.assertRaises(cli.CliError):
            cli._check_alias("../evil")
        with self.assertRaises(cli.CliError):
            cli._check_alias("Oatrice")

    def test_pkce_is_s256(self):
        verifier, challenge = cli._pkce()
        import hashlib

        expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        self.assertEqual(challenge, expected)
        self.assertGreaterEqual(len(verifier), 43)

    def test_auth_url_has_only_readonly_scope(self):
        client = {"client_id": "cid", "client_secret": "secret"}
        url = cli.build_auth_url(client, "http://127.0.0.1:8765/", "st", "ch")
        self.assertIn("gmail.readonly", url)
        self.assertIn("access_type=offline", url)
        self.assertIn("select_account", url)
        self.assertNotIn("gmail.modify", url)
        self.assertNotIn("mail.google.com", url)

    def test_auth_login_reads_port_before_socket_closes(self):
        """A closed socket raises EBADF on getsockname; read the port inside."""
        import argparse

        class FakeSocket:
            def __init__(self):
                self.closed = False
                self.addr = None

            def __enter__(self):
                return self

            def __exit__(self, *_):
                self.closed = True

            def setsockopt(self, *_):
                return None

            def bind(self, addr):
                self.addr = addr

            def getsockname(self):
                if self.closed:
                    raise OSError(9, "Bad file descriptor")
                return ("127.0.0.1", 43210)

        fake = FakeSocket()
        args = argparse.Namespace(
            account="main", client_secret=None, port=0, timeout=1,
            no_wait=False, open=False, expect_email=None, source="gmail",
        )
        with mock.patch.object(cli.socket, "socket", return_value=fake), \
             mock.patch.object(cli, "load_client", return_value={"client_id": "c", "client_secret": "s"}), \
             mock.patch.object(cli, "HTTPServer", side_effect=RuntimeError("stop")):
            with self.assertRaises(RuntimeError):
                cli.cmd_auth_login(args)
        self.assertEqual(fake.addr, ("127.0.0.1", 0))

    def test_body_prefers_plain_over_html(self):
        payload = {
            "mimeType": "multipart/alternative",
            "parts": [
                {"mimeType": "text/html", "body": {"data": b64("<p>HTML <b>version</b></p>")}},
                {"mimeType": "text/plain", "body": {"data": b64("plain version")}},
            ],
        }
        self.assertEqual(cli._body_text(payload), "plain version")

    def test_body_falls_back_to_html(self):
        payload = {"mimeType": "text/html", "body": {"data": b64("<p>Hello<br>world &amp; all</p>")}}
        self.assertEqual(cli._body_text(payload), "Hello\nworld & all")

    def test_headers_and_summary(self):
        payload = {
            "headers": [
                {"name": "From", "value": "shop@example.com"},
                {"name": "Subject", "value": "Canon EOS RP"},
                {"name": "X-Ignored", "value": "no"},
            ]
        }
        h = cli._headers(payload)
        self.assertEqual(h["From"], "shop@example.com")
        self.assertNotIn("X-Ignored", h)
        row = cli._summary("oatrice-dev", {"id": "1", "threadId": "t", "internalDate": "1700000000000", "payload": payload})
        self.assertEqual(row["account"], "oatrice-dev")
        self.assertEqual(row["subject"], "Canon EOS RP")
        self.assertTrue(row["date"].startswith("2023-11-14"))

    def test_token_file_is_private(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with mock.patch.multiple(cli, CONFIG_DIR=root, TOKENS_DIR=root / "tokens", PENDING_DIR=root / "pending"):
                path = cli.save_token("demo", {"refresh_token": "r", "access_token": "a", "expiry": 1})
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
                self.assertEqual(cli.load_token("demo")["refresh_token"], "r")

    def test_resolve_all(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with mock.patch.multiple(
                cli,
                CONFIG_DIR=root,
                TOKENS_DIR=root / "tokens",
                PENDING_DIR=root / "pending",
                ACCOUNTS_FILE=root / "accounts.json",
            ):
                cli.save_token("b", {"refresh_token": "r"})
                cli.save_token("a", {"refresh_token": "r"})
                self.assertEqual(cli.resolve_accounts("all"), ["a", "b"])


class ImapTests(unittest.TestCase):
    def test_mailboxes_from_list(self):
        conn = mock.Mock()
        conn.list.return_value = (
            "OK",
            [
                b'(\\HasNoChildren \\All) "/" "[Gmail]/All Mail"',
                b'(\\HasNoChildren \\Junk) "/" "[Gmail]/Spam"',
                b'(\\HasNoChildren \\Trash) "/" "[Gmail]/Trash"',
            ],
        )
        boxes = cli._imap_mailboxes(conn)
        self.assertEqual(boxes["all"], "[Gmail]/All Mail")
        self.assertEqual(boxes["spam"], "[Gmail]/Spam")
        self.assertEqual(boxes["trash"], "[Gmail]/Trash")

    def test_search_uses_gmail_syntax_and_quotes(self):
        conn = mock.Mock()
        conn.uid.return_value = ("OK", [b"11 22 33"])
        got = cli._imap_search(conn, 'Canon OR "EOS RP"')
        self.assertEqual(got, [b"11", b"22", b"33"])
        args = conn.uid.call_args[0]
        self.assertEqual(args[1], "X-GM-RAW")
        self.assertEqual(args[2], '"Canon OR \\"EOS RP\\""')

    def test_search_rejects_anywhere(self):
        with self.assertRaises(cli.CliError):
            cli._imap_search(mock.Mock(), "in:anywhere canon")

    def test_internal_date_to_utc(self):
        self.assertEqual(cli._internaldate_iso("05-Dec-2026 10:00:00 +0700"), "2026-12-05T03:00:00Z")
        self.assertEqual(cli._internaldate_iso("garbage"), "")

    def test_snippet_strips_html(self):
        self.assertEqual(cli._snippet_from(b"<p>Hello&nbsp; world</p>"), "Hello world")

    def test_headers_decode_mime_words(self):
        import email

        raw = (
            "From: =?UTF-8?B?4LmC4Lij4LiH4Lia4Li04LmJ4LiH?= <shop@example.com>\r\n"
            "Subject: =?UTF-8?B?4LmE4Lih4LmI4Lih4Li1?= Canon EOS RP\r\n\r\n"
        ).encode()
        msg = email.message_from_bytes(raw)
        headers = cli._msg_headers(msg)
        self.assertIn("shop@example.com", headers["From"])
        self.assertIn("Canon EOS RP", headers["Subject"])

    def test_body_prefers_plain(self):
        import email

        raw = (
            "MIME-Version: 1.0\r\n"
            'Content-Type: multipart/alternative; boundary="b1"\r\n\r\n'
            "--b1\r\nContent-Type: text/html; charset=utf-8\r\n\r\n<p>html only</p>\r\n"
            "--b1\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nplain body\r\n"
            "--b1--\r\n"
        ).encode()
        self.assertEqual(cli._msg_text(email.message_from_bytes(raw)), "plain body")

    def test_password_space_stripped(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pw"
            path.write_text("abcd efgh ijkl mnop\n")
            # A real app-password file is 0600; the default umask (022) would make
            # it 0644 and _require_private would refuse to read it.
            path.chmod(0o600)
            self.assertEqual(cli._imap_password({"passwordFile": str(path)}), "abcdefghijklmnop")

    def test_registry_transport_and_aliases(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with mock.patch.multiple(
                cli,
                CONFIG_DIR=root,
                TOKENS_DIR=root / "tokens",
                PENDING_DIR=root / "pending",
                ACCOUNTS_FILE=root / "accounts.json",
            ):
                cli.save_registry({"oatrice-dev": {"transport": "imap", "email": "a@b.c", "passwordFile": "/tmp/x"}})
                self.assertEqual(cli.account_transport("oatrice-dev"), "imap")
                self.assertEqual(cli.account_transport("missing"), "oauth")
                self.assertEqual(cli.configured_aliases(), ["oatrice-dev"])


class RegistryTests(unittest.TestCase):
    def _patch(self, root: Path):
        return mock.patch.multiple(
            cli,
            CONFIG_DIR=root,
            TOKENS_DIR=root / "tokens",
            PENDING_DIR=root / "pending",
            ACCOUNTS_FILE=root / "accounts.json",
        )

    def test_v1_flat_registry_still_loads(self):
        import json as _json

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            root.mkdir(parents=True, exist_ok=True)
            (root / "accounts.json").write_text(
                _json.dumps({"old": {"transport": "imap", "email": "a@b.c", "passwordFile": "/tmp/x"}})
            )
            with self._patch(root):
                self.assertEqual(cli.account_provider("old"), cli.PROVIDER_IMAP)
                self.assertEqual(cli.account_transport("old"), "imap")

    def test_save_registry_writes_v2_without_secrets(self):
        import json as _json

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self._patch(root):
                cli.register_account("oa", cli.PROVIDER_OAUTH, "oa@example.com", scopes=[cli.SCOPE])
                raw = _json.loads((root / "accounts.json").read_text())
                self.assertEqual(raw["version"], cli.REGISTRY_VERSION)
                entry = raw["accounts"]["oa"]
                self.assertEqual(entry["provider"], cli.PROVIDER_OAUTH)
                self.assertEqual(entry["email"], "oa@example.com")
                self.assertNotIn("refresh_token", entry)
                self.assertNotIn("access_token", entry)
                self.assertEqual(stat.S_IMODE((root / "accounts.json").stat().st_mode), 0o600)

    def test_provider_wins_over_legacy_transport(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self._patch(root):
                cli.save_registry(
                    {
                        "switched": {
                            "provider": cli.PROVIDER_OAUTH,
                            "transport": "imap",
                            "email": "s@example.com",
                        }
                    }
                )
                self.assertEqual(cli.account_provider("switched"), cli.PROVIDER_OAUTH)
                self.assertEqual(cli.account_transport("switched"), "oauth")

    def test_unknown_provider_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self._patch(Path(tmp)):
                with self.assertRaises(cli.CliError):
                    cli.register_account("x", "carrier-pigeon")

    def test_email_backend_follows_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self._patch(Path(tmp)):
                cli.save_registry({"i": {"provider": cli.PROVIDER_IMAP}})
                self.assertIs(cli.email_backend("i")["search"], cli.imap_search)
                self.assertIs(cli.email_backend("unknown")["search"], cli.gmail_search)


def make_jpeg(make: str, model: str, dto: str = "2019:05:04 12:00:00") -> bytes:
    """Build a minimal JPEG with one EXIF APP1 segment (little-endian TIFF)."""
    import struct

    order = "little"
    ifd0_off = 8
    ifd0_count = 3
    data_off = ifd0_off + 2 + ifd0_count * 12 + 4
    make_b = make.encode() + b"\x00"
    model_b = model.encode() + b"\x00"
    dto_b = dto.encode() + b"\x00"
    make_off = data_off
    model_off = make_off + len(make_b)
    dto_off = model_off + len(model_b)
    exif_off = dto_off + len(dto_b)

    ifd0 = struct.pack("<H", ifd0_count)
    ifd0 += struct.pack("<HHII", 0x010F, 2, len(make_b), make_off)
    ifd0 += struct.pack("<HHII", 0x0110, 2, len(model_b), model_off)
    ifd0 += struct.pack("<HHII", 0x8769, 4, 1, exif_off)
    ifd0 += struct.pack("<I", 0)

    exif = struct.pack("<H", 3)
    exif += struct.pack("<HHII", 0x9003, 2, len(dto_b), dto_off)
    exif += struct.pack("<HHII", 0xA002, 4, 1, 6000)
    exif += struct.pack("<HHII", 0xA003, 4, 1, 4000)
    exif += struct.pack("<I", 0)

    tiff = b"II" + struct.pack("<HI", 42, ifd0_off) + ifd0 + make_b + model_b + dto_b + exif
    app1 = b"\xff\xe1" + struct.pack(">H", 2 + 6 + len(tiff)) + b"Exif\x00\x00" + tiff
    return b"\xff\xd8" + app1 + b"\xff\xd9"


class MailIndexTests(unittest.TestCase):
    def _conn(self, root: Path):
        return mailindex.connect(root / "mail.sqlite")

    def _row(self, msg_id: str, subject: str, date: str, sender: str = "shop@example.com"):
        return {
            "account": "demo",
            "id": msg_id,
            "threadId": "t" + msg_id,
            "date": date,
            "from": sender,
            "to": "me@example.com",
            "subject": subject,
            "snippet": "order receipt",
        }

    def test_upsert_search_and_filters(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = self._conn(Path(tmp))
            try:
                self.assertTrue(mailindex.upsert_message(conn, "demo", self._row("1", "Canon EOS RP receipt", "2024-03-01T00:00:00Z"), "gmail-oauth"))
                self.assertTrue(mailindex.upsert_message(conn, "demo", self._row("2", "Lazada order", "2025-01-01T00:00:00Z", "lazada@example.com"), "gmail-oauth"))
                self.assertFalse(mailindex.upsert_message(conn, "demo", self._row("1", "Canon EOS RP receipt updated", "2024-03-01T00:00:00Z"), "gmail-oauth"))
                conn.commit()

                hits = mailindex.search(conn, ["demo"], "Canon", 10)
                self.assertEqual([h["id"] for h in hits], ["1"])
                self.assertEqual(hits[0]["source"], "local")

                hits = mailindex.search(conn, ["demo"], "from:lazada", 10)
                self.assertEqual([h["id"] for h in hits], ["2"])

                hits = mailindex.search(conn, ["demo"], "after:2024-06-01", 10)
                self.assertEqual([h["id"] for h in hits], ["2"])

                hits = mailindex.search(conn, ["other"], "Canon", 10)
                self.assertEqual(hits, [])
            finally:
                conn.close()

    def test_thai_query_falls_back_to_like(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = self._conn(Path(tmp))
            try:
                row = self._row("3", "ใบเสร็จกล้อง Canon EOS RP", "2024-05-05T00:00:00Z", "bigcamera@example.com")
                row["snippet"] = "ใบเสร็จร้านบิ๊กคาเมร่า"
                mailindex.upsert_message(conn, "demo", row, "gmail-imap")
                conn.commit()
                hits = mailindex.search(conn, ["demo"], "ใบเสร็จ", 10)
                self.assertEqual([h["id"] for h in hits], ["3"])
            finally:
                conn.close()

    def test_sync_is_idempotent_and_indexes_attachments(self):
        rows = [self._row("10", "Canon invoice", "2024-02-02T00:00:00Z")]
        full = dict(rows[0])
        full["body"] = "invoice body"
        full["attachments"] = [{"part_id": "2", "filename": "invoice.pdf", "mime": "application/pdf", "size": 1234}]
        with tempfile.TemporaryDirectory() as tmp:
            conn = self._conn(Path(tmp))
            try:
                with mock.patch.object(cli, "account_provider", return_value=cli.PROVIDER_OAUTH), \
                     mock.patch.object(cli, "gmail_search", return_value=rows), \
                     mock.patch.object(cli, "gmail_get", return_value=full):
                    first = mailindex.sync_account(conn, "demo", "canon", 10, full=True)
                    second = mailindex.sync_account(conn, "demo", "canon", 10, full=True)
                self.assertEqual((first["added"], first["updated"]), (1, 0))
                self.assertEqual((second["added"], second["updated"]), (0, 1))
                hits = mailindex.search_attachments(conn, ["demo"], name="invoice")
                self.assertEqual(len(hits), 1)
                self.assertEqual(hits[0]["filename"], "invoice.pdf")
                self.assertEqual(hits[0]["mime"], "application/pdf")
            finally:
                conn.close()

    def test_gmail_attachment_metadata(self):
        payload = {
            "mimeType": "multipart/mixed",
            "parts": [
                {"mimeType": "text/plain", "body": {"data": "aGk="}},
                {
                    "partId": "2",
                    "mimeType": "application/pdf",
                    "filename": "receipt.pdf",
                    "body": {"size": 999},
                    "headers": [{"name": "Content-Disposition", "value": "attachment; filename=receipt.pdf"}],
                },
            ],
        }
        atts = cli._gmail_attachments(payload)
        self.assertEqual(len(atts), 1)
        self.assertEqual(atts[0]["filename"], "receipt.pdf")
        self.assertEqual(atts[0]["size"], 999)
        self.assertFalse(atts[0]["inline"])

    def test_imap_attachment_metadata(self):
        from email.message import EmailMessage

        msg = EmailMessage()
        msg["Subject"] = "receipt"
        msg.set_content("body")
        msg.add_attachment(b"%PDF-1.4", maintype="application", subtype="pdf", filename="receipt.pdf")
        atts = cli._imap_attachments(msg)
        self.assertEqual(len(atts), 1)
        self.assertEqual(atts[0]["filename"], "receipt.pdf")
        self.assertEqual(atts[0]["mime"], "application/pdf")


class McpToolTests(unittest.TestCase):
    def test_local_search_tool(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"GOOGLE_MULTI_DATA": tmp}):
                conn = mailindex.connect()
                try:
                    mailindex.upsert_message(
                        conn,
                        "demo",
                        {
                            "id": "1",
                            "threadId": "t1",
                            "date": "2024-01-01T00:00:00Z",
                            "from": "shop@example.com",
                            "to": "me@example.com",
                            "subject": "Canon EOS RP receipt",
                            "snippet": "order",
                        },
                        "gmail-oauth",
                    )
                    conn.commit()
                finally:
                    conn.close()
                out = mcp_server.search_email(account="all", query="Canon", max_results=5, local=True)
                self.assertEqual(out["count"], 1)
                self.assertEqual(out["results"][0]["id"], "1")
                self.assertEqual(out["results"][0]["account"], "demo")

    def test_accounts_status_shape(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with mock.patch.multiple(
                cli,
                CONFIG_DIR=root,
                TOKENS_DIR=root / "tokens",
                PENDING_DIR=root / "pending",
                ACCOUNTS_FILE=root / "accounts.json",
            ):
                cli.save_registry({"demo": {"provider": cli.PROVIDER_IMAP, "email": "a@b.c", "passwordFile": str(root / "missing")}})
                out = mcp_server.accounts_status()
                self.assertEqual(out["count"], 1)
                self.assertEqual(out["accounts"][0]["provider"], "gmail-imap")
                self.assertFalse(out["accounts"][0]["ready"])


class ExifTests(unittest.TestCase):
    def test_reads_make_model_datetime_and_size(self):
        info = exif.read_exif(make_jpeg("Canon", "Canon EOS RP"))
        self.assertEqual(info["make"], "Canon")
        self.assertEqual(info["model"], "Canon EOS RP")
        self.assertEqual(info["taken_at"], "2019-05-04T12:00:00")
        self.assertEqual((info["width"], info["height"]), (6000, 4000))

    def test_bad_input_returns_empty(self):
        self.assertEqual(exif.read_exif(b"not a jpeg"), {})
        self.assertEqual(exif.read_exif(b"\xff\xd8\xff\xe1\x00\x02"), {})


class PhotoIndexTests(unittest.TestCase):
    def _conn(self, root: Path):
        return cli.photos.connect(root / "index.sqlite")

    def test_index_dir_and_search(self):
        import json as _json

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            album = root / "Google Photos" / "2019"
            album.mkdir(parents=True)
            (album / "IMG_0001.JPG").write_bytes(make_jpeg("Canon", "Canon EOS RP"))
            (album / "IMG_0001.JPG.json").write_text(
                _json.dumps({"title": "first shot", "photoTakenTime": {"timestamp": "1557000000"}})
            )
            conn = self._conn(root)
            try:
                stats = cli.photos.index_source(conn, "oatrice-dev", root / "Google Photos")
                self.assertEqual(stats["media"], 1)
                self.assertEqual(stats["with_exif"], 1)
                rows = cli.photos.search(conn, ["oatrice-dev"], camera="EOS RP")
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["model"], "Canon EOS RP")
                self.assertEqual(rows[0]["taken_at"][:10], "2019-05-04")
                summary = cli.photos.stats(conn, ["oatrice-dev"])
                self.assertEqual(summary["accounts"][0]["n"], 1)
                self.assertEqual(summary["top_cameras"][0]["model"], "Canon EOS RP")
            finally:
                conn.close()

    def test_index_zip_and_date_filter(self):
        import json as _json
        import zipfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "takeout.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("Takeout/Google Photos/2020/IMG_2.JPG", make_jpeg("Canon", "Canon EOS RP"))
                zf.writestr(
                    "Takeout/Google Photos/2020/IMG_2.JPG.json",
                    _json.dumps({"photoTakenTime": {"timestamp": "1600000000"}}),
                )
            conn = self._conn(root)
            try:
                stats = cli.photos.index_source(conn, "anirut-311", archive)
                self.assertEqual(stats["media"], 1)
                self.assertEqual(cli.photos.search(conn, ["anirut-311"], date_from="2020-10-01"), [])
                hit = cli.photos.search(conn, ["anirut-311"], date_from="2020-09-01", date_to="2020-09-30")
                self.assertEqual(len(hit), 1)
                self.assertTrue(hit[0]["member"].endswith("IMG_2.JPG"))
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
