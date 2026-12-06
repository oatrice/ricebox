"""Incremental photo index tests: re-index, move, prune, migration, zip."""

import os
import sqlite3
import tempfile
import unittest
import zipfile
from pathlib import Path

from google_multi import cli, photos


def photo(tag: str) -> bytes:
    return b"\xff\xd8\xff\xe0" + tag.encode() * 8


class PhotoIndexCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.src = self.root / "Google Photos"
        self.src.mkdir()
        self.db = self.root / "photos.sqlite"

    def conn(self):
        conn = photos.connect(self.db)
        self.addCleanup(conn.close)
        return conn

    def add(self, name: str, content: bytes | None = None) -> Path:
        path = self.src / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if content is not None else photo(name))
        return path

    def rows(self):
        check = sqlite3.connect(self.db)
        check.row_factory = sqlite3.Row
        try:
            return check.execute("SELECT rowid, * FROM media ORDER BY member").fetchall()
        finally:
            check.close()


class ReindexTests(PhotoIndexCase):
    def test_second_run_reads_nothing_and_reports_zero_changes(self):
        self.add("a.jpg")
        self.add("album/b.jpg")
        conn = self.conn()
        first = photos.index_source(conn, "a", self.src)
        self.assertEqual((first["added"], first["updated"], first["skipped"]), (2, 0, 0))
        second = photos.index_source(conn, "a", self.src)
        self.assertEqual((second["added"], second["updated"], second["skipped"]), (0, 0, 2))
        self.assertTrue(all(row["content_hash"] for row in self.rows()))

    def test_changed_content_updates_the_same_row(self):
        path = self.add("a.jpg", photo("one"))
        conn = self.conn()
        photos.index_source(conn, "a", self.src)
        path.write_bytes(photo("two"))
        os.utime(path, (1, 1))  # deterministic mtime change
        stats = photos.index_source(conn, "a", self.src)
        self.assertEqual((stats["added"], stats["updated"]), (0, 1))
        self.assertEqual(len(self.rows()), 1)


class MoveTests(PhotoIndexCase):
    def test_move_within_export_updates_the_path_without_a_second_row(self):
        self.add("2019/a.jpg")
        conn = self.conn()
        photos.index_source(conn, "a", self.src)
        before = self.rows()
        target = self.src / "2020" / "a-renamed.jpg"
        target.parent.mkdir()
        (self.src / "2019" / "a.jpg").rename(target)

        stats = photos.index_source(conn, "a", self.src)
        self.assertEqual((stats["added"], stats["moved"]), (0, 1))
        after = self.rows()
        self.assertEqual(len(after), 1)
        self.assertEqual(after[0]["rowid"], before[0]["rowid"])
        self.assertEqual(after[0]["member"], "2020/a-renamed.jpg")
        self.assertEqual(after[0]["filename"], "a-renamed.jpg")
        self.assertEqual(after[0]["content_hash"], before[0]["content_hash"])

    def test_duplicate_copy_at_a_live_path_is_a_new_row(self):
        self.add("a.jpg")
        conn = self.conn()
        photos.index_source(conn, "a", self.src)
        (self.src / "b.jpg").write_bytes((self.src / "a.jpg").read_bytes())
        stats = photos.index_source(conn, "a", self.src)
        self.assertEqual(stats["added"], 1)
        self.assertEqual(len(self.rows()), 2)


class MissingTests(PhotoIndexCase):
    def test_prune_marks_missing_and_search_hides_it(self):
        self.add("keep.jpg")
        gone = self.add("gone.jpg")
        conn = self.conn()
        photos.index_source(conn, "a", self.src)
        gone.unlink()

        # Without the flag nothing is marked.
        photos.index_source(conn, "a", self.src)
        self.assertEqual(len(photos.search(conn, ["a"])), 2)

        stats = photos.index_source(conn, "a", self.src, prune_missing=True)
        self.assertEqual(stats["missing"], 1)
        rows = {row["filename"]: row for row in self.rows()}
        self.assertIsNotNone(rows["gone.jpg"]["missing_at"])
        self.assertIsNone(rows["keep.jpg"]["missing_at"])
        self.assertEqual([r["filename"] for r in photos.search(conn, ["a"])], ["keep.jpg"])
        self.assertEqual(len(photos.search(conn, ["a"], include_missing=True)), 2)

    def test_returning_file_clears_missing(self):
        path = self.add("back.jpg")
        conn = self.conn()
        photos.index_source(conn, "a", self.src)
        content = path.read_bytes()
        path.unlink()
        photos.index_source(conn, "a", self.src, prune_missing=True)
        self.assertIsNotNone(self.rows()[0]["missing_at"])
        path.write_bytes(content)
        stats = photos.index_source(conn, "a", self.src)
        self.assertEqual(stats["skipped"], 0)
        self.assertIsNone(self.rows()[0]["missing_at"])
        self.assertEqual(len(photos.search(conn, ["a"])), 1)

    def test_prune_does_not_touch_another_source(self):
        other = self.root / "Other Export"
        other.mkdir()
        (other / "o.jpg").write_bytes(photo("o"))
        self.add("a.jpg")
        conn = self.conn()
        photos.index_source(conn, "a", self.src)
        photos.index_source(conn, "a", other)
        stats = photos.index_source(conn, "a", self.src, prune_missing=True)
        self.assertEqual(stats["missing"], 0)
        self.assertEqual(len(photos.search(conn, ["a"])), 2)


class MigrationTests(PhotoIndexCase):
    LEGACY_DDL = """
    CREATE TABLE media (
      account TEXT NOT NULL, source TEXT NOT NULL, member TEXT NOT NULL,
      filename TEXT NOT NULL, taken_at TEXT, created_at TEXT, make TEXT, model TEXT,
      title TEXT, description TEXT, width INTEGER, height INTEGER, bytes INTEGER,
      PRIMARY KEY (account, source, member)
    );
    """

    def legacy(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db)
        conn.executescript(self.LEGACY_DDL)
        conn.execute(
            "INSERT INTO media (account, source, member, filename, bytes) VALUES (?,?,?,?,?)",
            ("a", str(self.src.resolve()), "old.jpg", "old.jpg", 10),
        )
        conn.commit()
        return conn

    def test_migration_keeps_rows_and_adds_columns(self):
        raw = self.legacy()
        raw.close()
        self.add("old.jpg")
        conn = self.conn()
        cols = {row[1] for row in conn.execute("PRAGMA table_info(media)")}
        self.assertTrue({"content_hash", "source_mtime", "missing_at"} <= cols)
        self.assertEqual(len(self.rows()), 1)

        stats = photos.index_source(conn, "a", self.src)
        self.assertEqual(stats["added"], 0)
        self.assertEqual(stats["updated"], 1)
        row = self.rows()[0]
        self.assertTrue(row["content_hash"])
        self.assertEqual(row["member"], "old.jpg")

    def test_legacy_read_path_still_searches(self):
        raw = self.legacy()
        raw.close()
        conn = photos.connect(self.db, create=False)
        try:
            self.assertEqual(len(photos.search(conn, ["a"])), 1)  # no missing filter needed
        finally:
            conn.close()


class ZipTests(PhotoIndexCase):
    def test_zip_reindex_skips_and_move_is_not_a_duplicate(self):
        archive = self.root / "takeout.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("Takeout/Google Photos/a.jpg", photo("a"))
        conn = self.conn()
        first = photos.index_source(conn, "a", archive)
        self.assertEqual(first["added"], 1)
        second = photos.index_source(conn, "a", archive)
        self.assertEqual((second["added"], second["updated"], second["skipped"]), (0, 0, 1))

        renamed = self.root / "takeout2.zip"
        with zipfile.ZipFile(renamed, "w") as zf:
            zf.writestr("Takeout/Google Photos/b.jpg", photo("a"))
        third = photos.index_source(conn, "a", renamed)
        # A different archive cannot prove the old member is gone, so it is a
        # new source row rather than a risky move.
        self.assertEqual(third["added"], 1)


class CliTests(PhotoIndexCase):
    def test_cli_index_and_search_flags(self):
        import io
        from contextlib import redirect_stdout

        self.add("a.jpg")
        gone = self.add("b.jpg")
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(
                cli.main(["photos", "index", "--account", "a", "--source", str(self.src), "--db", str(self.db)]),
                0,
            )
        self.assertIn("ข้าม 0", out.getvalue())
        gone.unlink()
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(
                cli.main(
                    ["photos", "index", "--account", "a", "--source", str(self.src), "--db", str(self.db), "--prune-missing"]
                ),
                0,
            )
        self.assertIn("mark missing: 1", out.getvalue())

        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(
                cli.main(["photos", "search", "--account", "a", "--db", str(self.db), "--json"]), 0
            )
        self.assertEqual(len(__import__("json").loads(out.getvalue())), 1)

        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(
                cli.main(
                    ["photos", "search", "--account", "a", "--db", str(self.db), "--json", "--include-missing"]
                ),
                0,
            )
        self.assertEqual(len(__import__("json").loads(out.getvalue())), 2)


if __name__ == "__main__":
    unittest.main()
