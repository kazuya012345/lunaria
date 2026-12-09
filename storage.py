"""Local JSON storage. One process owns the directory; readers use committed snapshots."""
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field, replace
import json
import logging
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import threading


@dataclass
class State:
    version: int = 1
    preferences: dict = field(default_factory=dict)
    rooms: dict = field(default_factory=dict)
    last_seq: int = 0
    last_fork: int = 0
    deleted_images: list = field(default_factory=list)
    revision: int = 0

    def messages(self, rid):
        room = self.rooms.get(rid)
        return room["messages"] if room else []

    def message(self, rid, mid):
        return next((m for m in reversed(self.messages(rid)) if m["id"] == mid), None)

    def pending(self, rid, mid):
        message = self.message(rid, mid)
        return message is not None and message["status"] == "pending"

    def append(self, rid, message):
        self.last_seq += 1
        self.rooms[rid]["messages"].append({**message, "seq": self.last_seq})

    def images(self):
        for rid, room in self.rooms.items():
            for message in room["messages"]:
                if message["kind"] == "image":
                    yield rid, message


def new_room(profile, art, updated, name=""):
    return {"profile": profile, "art": art, "updated": updated, "room_name": name,
            "fork_number": None, "source": None, "affinities": {}, "messages": []}


class Store:
    def __init__(self, folder):
        self.path = folder / "lunaria.json"
        self.lock = threading.Lock()
        self.checkpoints = set()
        self.first_run = False
        if self.path.exists():
            with self.path.open(encoding="utf-8") as f:
                data = json.load(f)
            if data.get("version") != 1 or not isinstance(data.get("rooms"), dict):
                raise ValueError("lunaria.json の保存形式を読み取れません。")
            self.state = State(**data)
        elif (folder / "lunaria.sqlite3").exists():
            from legacy_storage import read_legacy
            self.state = read_legacy(folder / "lunaria.sqlite3")
        else:
            self.state = State()
            self.first_run = True
        # Sequence numbers in the filenames preserve insertion order across active rooms.
        for path in sorted(folder.glob("lunaria-reply-*-*.json")):
            self.checkpoints.add(path)
            if not path.name.startswith(f"lunaria-reply-{self.state.revision}-"):
                self._remove_checkpoint(path)
                continue
            with path.open(encoding="utf-8") as f:
                checkpoint = json.load(f)
            rid, row = checkpoint["room"], checkpoint["message"]
            if self.state.pending(rid, row["meta"]["reply_to"]):
                self.state = self._with_reply(rid, row)
            else:
                self._remove_checkpoint(path)

    def _with_reply(self, rid, row):
        # Copy only the updated path so readers holding the previous snapshot stay isolated.
        state = self.state
        room = state.rooms[rid]
        rows = room["messages"].copy()
        index = next((i for i in reversed(range(len(rows))) if rows[i]["id"] == row["id"]), None)
        if index is None:
            row.setdefault("seq", state.last_seq + 1)
            rows.append(row)
        else:
            row.update(seq=rows[index]["seq"], created=rows[index]["created"])
            rows[index] = row
        rooms = {**state.rooms, rid: {**room, "messages": rows}}
        return replace(state, rooms=rooms, last_seq=max(row["seq"], state.last_seq))

    def checkpoint_reply(self, rid, row):
        with self.lock:
            if not self.state.pending(rid, row["meta"]["reply_to"]):
                return False
            state = self._with_reply(rid, row)
            path = self.path.with_name(f"lunaria-reply-{state.revision}-{row['seq']:020d}.json")
            write_json(path, {"room": rid, "message": row})
            self.checkpoints.add(path)
            self.state = state
            return True

    def _remove_checkpoint(self, path):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logging.exception("Could not remove reply checkpoint %s", path)
        else:
            self.checkpoints.discard(path)

    @contextmanager
    def transaction(self, write=False):
        if not write:
            yield self.state
            return
        with self.lock:
            state = deepcopy(self.state)
            yield state
            # A crash between committing the full snapshot and unlinking a checkpoint
            # must never restore an older partial reply over a completed or cancelled turn.
            state.revision += 1
            self.save(state)
            self.state = state
            for path in tuple(self.checkpoints):
                self._remove_checkpoint(path)

    def save(self, state):
        write_json(self.path, vars(state))


def write_json(path, data):
    tmp = None
    try:
        with NamedTemporaryFile("w", encoding="utf-8", dir=path.parent,
                                prefix=".lunaria-", suffix=".tmp", delete=False) as f:
            tmp = Path(f.name)
            f.write(json.dumps(data, ensure_ascii=False, indent=2))
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        if os.name == "posix":
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
