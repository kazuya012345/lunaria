"""Durability and upgrade checks for the local JSON store."""
import builtins
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import app
import storage


class StorageTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        for name, value in (("DATA", self.folder), ("_store", None)):
            patcher = patch.object(app, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_fresh_install_and_recovery_without_sqlite(self):
        original_import = builtins.__import__

        def without_sqlite(name, *args, **kwargs):
            if name in ("sqlite3", "_sqlite3"):
                self.fail("SQLite was imported")
            return original_import(name, *args, **kwargs)

        with patch("builtins.__import__", without_sqlite):
            app.setup()
            with app.database() as db:
                rid, = db.rooms
                anchor = app.insert_message(db, rid, "user", "text", "続きを", "pending")
                reply = app.insert_message(db, rid, "assistant", "text", "星空", "streaming", {"reply_to": anchor})
                db.preferences["model"] = "日本語"
            app.setup()
            with app.database(write=False) as db:
                self.assertEqual(db.message(rid, anchor)["status"], "failed")
                self.assertEqual(db.message(rid, reply)["status"], "interrupted")
                self.assertEqual(db.message(rid, reply)["meta"]["reply_to"], anchor)
                self.assertEqual(db.preferences["model"], "日本語")
            self.assertIn("星空", (self.folder / "lunaria.json").read_text(encoding="utf-8"))
            self.assertFalse(list(self.folder.glob("*.sqlite3*")))

    def test_failed_replace_preserves_previous_commit_on_disk_and_in_memory(self):
        app.setup()
        path = self.folder / "lunaria.json"
        previous = path.read_bytes()
        with self.assertRaises(OSError), patch.object(storage.os, "replace", side_effect=OSError("disk full")):
            with app.database() as db:
                db.rooms.clear()
        self.assertEqual(path.read_bytes(), previous)
        with app.database(write=False) as db:
            self.assertEqual(len(db.rooms), 1)
        self.assertFalse(list(self.folder.glob(".lunaria-*.tmp")))

    def test_concurrent_writers_preserve_ids_and_reader_snapshot(self):
        app.setup()
        barrier = threading.Barrier(4)
        with app.database(write=False) as before:
            rid, = before.rooms
            count = len(before.messages(rid))

            def append(index):
                barrier.wait(timeout=10)
                with app.database() as db:
                    return app.insert_message(db, rid, "user", "text", str(index))

            with ThreadPoolExecutor(max_workers=4) as pool:
                ids = set(pool.map(append, range(4)))
            self.assertEqual(len(before.messages(rid)), count)
        app.setup()
        with app.database(write=False) as db:
            rows = db.messages(rid)[count:]
            self.assertEqual({m["id"] for m in rows}, ids)
            self.assertEqual(len({m["seq"] for m in rows}), 4)

    def test_one_time_migration_handles_older_rooms_and_deleted_forks(self):
        try:
            import sqlite3
        except ImportError:
            self.skipTest("legacy SQLite module unavailable")
        from contextlib import closing
        old = self.folder / "lunaria.sqlite3"
        with closing(sqlite3.connect(old)) as conn, conn:
            conn.executescript("""
                CREATE TABLE rooms(id TEXT PRIMARY KEY, profile TEXT, art TEXT, updated TEXT);
                CREATE TABLE messages(seq INTEGER PRIMARY KEY, id TEXT, room TEXT, role TEXT, kind TEXT,
                    content TEXT, status TEXT, detail TEXT, meta TEXT, created TEXT);
                CREATE TABLE room_forks(number INTEGER PRIMARY KEY AUTOINCREMENT, room TEXT, source TEXT);
                CREATE TABLE affinities(room TEXT, speaker TEXT, score INTEGER, learned TEXT);
                CREATE TABLE preferences(id INTEGER PRIMARY KEY, value TEXT);
                INSERT INTO preferences VALUES(1,'{"model":"old"}');
                INSERT INTO room_forks(room,source) VALUES('fork','source'),('deleted','source');
                DELETE FROM room_forks WHERE room='deleted';
                INSERT INTO affinities VALUES('fork','lead',61,'{"約束":65}');
                INSERT INTO messages VALUES(3,'ask','fork','user','text','おはよう','done','','{}','time');
                INSERT INTO messages VALUES(7,'reply','fork','assistant','text','朝だね','done','',
                    '{"reply_to":"ask","speaker_id":"lead"}','time');
            """)
            conn.execute("INSERT INTO rooms VALUES('fork',?,'stars','time')", (json.dumps(app.SAMPLE),))
        original = old.read_bytes()
        app.setup()
        with app.database() as db:
            self.assertEqual(list(db.rooms), ["fork"])
            room = db.rooms["fork"]
            self.assertEqual((room["room_name"], room["source"], room["fork_number"]), ("", "source", 1))
            self.assertEqual(room["affinities"]["lead"], {"score": 61, "learned": {"約束": 65}})
            self.assertEqual((db.last_fork, db.last_seq), (2, 7))
            self.assertEqual(db.message("fork", "reply")["meta"]["reply_to"], "ask")
            self.assertEqual(db.preferences["model"], "old")
            db.preferences["model"] = "new"
        with patch("legacy_storage.read_legacy", side_effect=AssertionError("repeated migration")):
            app.setup()
        with app.database(write=False) as db:
            self.assertEqual(db.preferences["model"], "new")
        self.assertEqual(old.read_bytes(), original)
