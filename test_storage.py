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
import generation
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

    def test_partial_replies_only_write_their_message_and_recover_after_restart(self):
        app.setup()
        person = app.cast(app.SAMPLE)[0]
        with app.database() as db:
            rid, = db.rooms
            other = app.create_room(db, app.SAMPLE, "stars")
            app.insert_message(db, other, "user", "text", "長い履歴" * 100_000)
            anchor = app.insert_message(db, rid, "user", "text", "続けて", "pending")
            other_anchor = app.insert_message(db, other, "user", "text", "次は？", "pending")
        first = app.ReplyWriter(rid, anchor, person, None, None, [], {})
        second = app.ReplyWriter(other, other_anchor, person, None, None, [], {})
        path = self.folder / "lunaria.json"
        original = path.read_bytes()
        with app.database(write=False) as before, patch.object(app.time, "monotonic", side_effect=[1, 2, 3, 4]):
            first.publish("途中")
            with app.database(write=False) as partial:
                self.assertIs(before.rooms[other], partial.rooms[other])
                first.publish("途中までの文章")
                second.publish("別の部屋")
                with patch.object(storage.os, "replace", side_effect=OSError("disk full")), self.assertRaises(OSError):
                    first.publish("保存に失敗した本文")
                self.assertEqual(partial.message(rid, first.reply_id)["content"], "途中")
            self.assertIsNone(before.message(rid, first.reply_id))
        self.assertEqual(path.read_bytes(), original)
        checkpoints = list(self.folder.glob("lunaria-reply-*.json"))
        self.assertEqual(len(checkpoints), 2)
        self.assertLess(sum(p.stat().st_size for p in checkpoints), 2000)
        app.setup()
        with app.database(write=False) as db:
            for room, request, writer, content in [(rid, anchor, first, "途中までの文章"),
                                                   (other, other_anchor, second, "別の部屋")]:
                row = db.message(room, writer.reply_id)
                self.assertEqual((row["content"], row["status"]), (content, "interrupted"))
                self.assertEqual(db.message(room, request)["status"], "failed")
            self.assertGreater(db.message(other, second.reply_id)["seq"], db.message(rid, first.reply_id)["seq"])
        self.assertFalse(list(self.folder.glob("lunaria-reply-*.json")))

    def test_full_commit_supersedes_checkpoints_even_if_cleanup_was_interrupted(self):
        app.setup()
        with app.database() as db:
            rid, = db.rooms
            anchor = app.insert_message(db, rid, "user", "text", "続きを", "pending")
        writer = app.ReplyWriter(rid, anchor, app.cast(app.SAMPLE)[0], None, None, [], {})
        with patch.object(app.time, "monotonic", side_effect=[1, 2, 3, 4]):
            writer.publish("最初")
            with app.database() as db:
                db.preferences["model"] = "changed"
            writer.publish("新しい途中の本文")
            checkpoint, = self.folder.glob("lunaria-reply-*.json")
            stale = checkpoint.read_bytes()
            writer.publish("確定した本文", "done")
            self.assertFalse(checkpoint.exists())
            checkpoint.write_bytes(stale)  # Crash after replacing the main file, before unlinking the partial.
            app.setup()
            with app.database(write=False) as db:
                row = db.message(rid, writer.reply_id)
                self.assertEqual((row["status"], row["content"]), ("done", "確定した本文"))
                self.assertEqual(db.preferences["model"], "changed")
            self.assertFalse(checkpoint.exists())
            with self.assertRaises(generation.Cancelled):
                writer.publish("遅れて届いた本文")
            self.assertFalse(list(self.folder.glob("lunaria-reply-*.json")))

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

    def test_retry_refuses_replaced_addressee_before_starting_a_worker(self):
        app.setup()
        profile = app.profile_from({**app.SAMPLE, "greeting": "", "companions": [{"name": "カイ"}]})
        target = profile["companions"][0]["id"]
        for content, plan_saved in [("こんにちは", False), ("", True)]:
            with self.subTest(content=content):
                with app.database() as db:
                    rid = app.create_room(db, profile, "stars")
                with patch.object(threading.Thread, "start"):
                    mid = app.enqueue(rid, {"kind": "text", "content": content, "target": target})["id"]
                with app.database() as db:
                    row = db.message(rid, mid)
                    row.update(status="failed", detail="中断")
                    if plan_saved:
                        row["meta"]["group_speakers"] = [target]
                    # Even another character of the same name is a different addressee.
                    app.update_room(db, rid, {"profile": {**profile, "companions": [{"name": "カイ"}]}})
                    before = app.entries(db, rid)
                with patch.object(threading.Thread, "start") as start, self.assertRaises(app.Problem) as raised:
                    app.enqueue(rid, {"retry": mid, "target": "lead"})
                self.assertEqual(raised.exception.code, 409)
                self.assertIn("宛先を選び直して", str(raised.exception))
                start.assert_not_called()
                with app.database(write=False) as db:
                    self.assertEqual(app.entries(db, rid), before)

    def test_legacy_missing_speaker_id_and_removed_speaker_have_distinct_histories(self):
        app.setup()
        for companions in ([], [{"name": "現在の同行者"}]):
            with self.subTest(companions=companions), app.database() as db:
                profile = app.profile_from({**app.SAMPLE, "greeting": "", "companions": companions})
                rid = app.create_room(db, profile, "stars")
                removed = {"speaker_id": "a" * 32}
                for meta in (removed, {**removed, "speaker": "当時の名前"}, {}):
                    app.insert_message(db, rid, "assistant", "text", "「また会おう」", meta=meta)
                entries = app.entries(db, rid)
                labels = [app.FORMER_SPEAKER, "当時の名前", profile["name"]]
                self.assertEqual([m["meta"]["speaker"] for m in entries], labels)
                history = app.recent_history(db, rid, profile)
                self.assertEqual([s for _, s in history], [label + "：「また会おう」" for label in labels])
                story = app.recent_history(db, rid, profile, for_story=True)
                for (_, text), label in zip(story[:2], labels[:2]):
                    self.assertEqual(json.loads(text.splitlines()[0]), [{"former_speaker": label}])
                if companions:
                    self.assertEqual(json.loads(story[-1][1].splitlines()[0]), [{"speaker": 1}])
                else:
                    self.assertEqual(story[-1], ("assistant", "「また会おう」"))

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
