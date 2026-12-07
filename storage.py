"""Local JSON storage. One process owns the directory; readers use committed snapshots."""
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
import json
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

    def messages(self, rid):
        room = self.rooms.get(rid)
        return room["messages"] if room else []

    def message(self, rid, mid):
        return next((m for m in reversed(self.messages(rid)) if m["id"] == mid), None)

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

    @contextmanager
    def transaction(self, write=False):
        if not write:
            yield self.state
            return
        with self.lock:
            state = deepcopy(self.state)
            yield state
            self.save(state)
            self.state = state

    def save(self, state):
        tmp = None
        try:
            with NamedTemporaryFile("w", encoding="utf-8", dir=self.path.parent,
                                    prefix=".lunaria-", suffix=".tmp", delete=False) as f:
                tmp = Path(f.name)
                f.write(json.dumps(vars(state), ensure_ascii=False, indent=2))
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
            if os.name == "posix":
                directory = os.open(self.path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
