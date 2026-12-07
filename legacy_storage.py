"""One-time, read-only import from earlier Lunaria installations."""
from contextlib import closing
import json

from storage import State, new_room


def read_legacy(path):
    try:
        import sqlite3
    except ImportError as exc:
        raise RuntimeError("旧履歴の移行時だけ sqlite3 対応の Python が必要です。"
                           "旧環境で一度起動して変換した data フォルダーをコピーしてください。") from exc
    state = State()
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"rooms", "messages"} <= tables:
            raise ValueError("旧履歴のテーブルを読み取れません。")
        if "preferences" in tables:
            prefs = db.execute("SELECT value FROM preferences WHERE id=1").fetchone()
            if prefs:
                state.preferences = json.loads(prefs[0])
        for r in db.execute("SELECT * FROM rooms ORDER BY rowid"):
            state.rooms[r["id"]] = new_room(json.loads(r["profile"]), r["art"], r["updated"],
                                            r["room_name"] if "room_name" in r.keys() else "")
        for r in db.execute("SELECT * FROM messages ORDER BY seq"):
            message = dict(r)
            rid = message.pop("room")
            message["meta"] = json.loads(message["meta"])
            state.rooms[rid]["messages"].append(message)
            state.last_seq = r["seq"]
        if "affinities" in tables:
            for r in db.execute("SELECT * FROM affinities"):
                state.rooms[r["room"]]["affinities"][r["speaker"]] = {
                    "score": r["score"], "learned": json.loads(r["learned"])}
        if "room_forks" in tables:
            for r in db.execute("SELECT * FROM room_forks ORDER BY number"):
                state.rooms[r["room"]].update(source=r["source"], fork_number=r["number"])
                state.last_fork = r["number"]
            if "sqlite_sequence" in tables:
                seq = db.execute("SELECT seq FROM sqlite_sequence WHERE name='room_forks'").fetchone()
                if seq:
                    state.last_fork = max(state.last_fork, seq[0])
        if "deleted_images" in tables:
            state.deleted_images = [r[0] for r in db.execute("SELECT filename FROM deleted_images")]
    return state
