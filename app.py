#!/usr/bin/env python3
import argparse
import contextlib
import fcntl
import ipaddress
import json
import logging
import mimetypes
import os
import re
import signal
import socket
import sqlite3
import struct
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import engine
import generation
import group_chat
import parameters
import model_log
import affinity
import profile_import
from persona import CONTINUE_SCENE, MAX_CHAT_PARTNERS, NARRATION, clean_reply, protagonist_profile, reply_parts
import settings
import references

ROOT = engine.ROOT
DATA = engine.DATA
STATIC = ROOT / "static"
SAMPLE = {
    "name": "星乃 澪", "role": "天文台の星図師", "title": "星降る天文台",
    "personality": "穏やかで好奇心旺盛。星の話になると、少しだけおしゃべりになる。",
    "style": "やわらかな口調で話す。一人称は「私」。",
    "world": "街の灯りから遠く離れた、山の上の小さな天文台。夜になると、星図師が訪問者を迎える。",
    "room_system": "", "basics": "", "scenario": "", "introduction": "",
    "location": "星降る天文台の観測テラス", "relationship": "今夜、初めて天文台を訪れたあなたと出会う。", "memory": "",
    "appearance": "短い藍色の髪、すみれ色の瞳。星のブローチがついた紺のケープを羽織っている。",
    "greeting": "こんばんは。こんなに星がきれいな夜に、誰かが来てくれてうれしい。\n望遠鏡、のぞいてみる？　今なら、はくちょう座がよく見えるよ。",
}
FIELDS = {k: (80 if k in ("name", "role", "title") else 2000) for k in SAMPLE}
FIELDS["introduction"] = 6000


PERSONAL = ("name", "role", "basics", "personality", "style", "relationship", "appearance", "greeting")
SELECTED_SCENE_CAPTION = "選んだ会話の場面"


def cast(profile):
    lead = {k: profile.get(k, "") for k in PERSONAL}
    return [{"id": "lead", **lead, "affinity": profile.get("affinity")}, *profile.get("companions", [])]


def add_opening(db, rid, profile):
    if profile.get("introduction"):
        insert_message(db, rid, "assistant", "text", profile["introduction"], meta={"narrator": True})
    for person in cast(profile):
        if person["greeting"]:
            insert_message(db, rid, "assistant", "text", person["greeting"],
                           meta={"speaker": person["name"], "speaker_id": person["id"]})


class Problem(Exception):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def image_directions(body):
    value = body.get("directions", "")
    if not isinstance(value, str) or len(value) > 4000:
        raise Problem(400, "この画像への追加指示は4000文字以内で入力してください。")
    return value.strip()


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


@contextlib.contextmanager
def database():
    conn = sqlite3.connect(DATA / "lunaria.sqlite3", timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def setup():
    (DATA / "refs").mkdir(parents=True, exist_ok=True)
    (DATA / "images").mkdir(parents=True, exist_ok=True)
    with database() as db:
        first_run = not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='rooms'").fetchone()
        db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS preferences(id INTEGER PRIMARY KEY CHECK(id=1), value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS rooms(
            id TEXT PRIMARY KEY, profile TEXT NOT NULL, art TEXT NOT NULL, updated TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS room_forks(
            number INTEGER PRIMARY KEY AUTOINCREMENT, room TEXT NOT NULL UNIQUE, source TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS messages(
            seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, room TEXT NOT NULL,
            role TEXT NOT NULL, kind TEXT NOT NULL, content TEXT NOT NULL,
            status TEXT NOT NULL, detail TEXT NOT NULL, meta TEXT NOT NULL, created TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS by_room ON messages(room,seq);
        CREATE INDEX IF NOT EXISTS parameter_history ON messages(room,seq)
            WHERE status='done' AND json_type(meta,'$.parameters')='object';
        CREATE INDEX IF NOT EXISTS image_by_url ON messages(json_extract(meta,'$.url')) WHERE kind='image';
        CREATE UNIQUE INDEX IF NOT EXISTS one_pending ON messages(room) WHERE status='pending';
        CREATE TABLE IF NOT EXISTS deleted_images(filename TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS affinities(room TEXT NOT NULL,speaker TEXT NOT NULL,score INTEGER NOT NULL,
            learned TEXT NOT NULL,PRIMARY KEY(room,speaker));
        """)
        if "room_name" not in {r["name"] for r in db.execute("PRAGMA table_info(rooms)")}:
            db.execute("ALTER TABLE rooms ADD COLUMN room_name TEXT NOT NULL DEFAULT ''")
        db.execute("UPDATE messages SET status='failed',detail=? WHERE status='pending'",
                   ("アプリが再起動したため処理が中断されました。もう一度お試しください。",))
        db.execute("UPDATE messages SET status='interrupted' WHERE status='streaming'")
        if first_run:
            create_room(db, SAMPLE, "observatory")
    clean_deleted_images()


def insert_message(db, room, role, kind, content, status="done", meta=None):
    mid = uuid.uuid4().hex
    db.execute("INSERT INTO messages(id,room,role,kind,content,status,detail,meta,created) VALUES(?,?,?,?,?,?,'',?,?)",
               (mid, room, role, kind, content, status, json.dumps(meta or {}, ensure_ascii=False), now()))
    return mid


def checked_room_name(value):
    if not isinstance(value, str) or len(value.strip()) > 80 or len(value.strip().splitlines()) > 1:
        raise Problem(400, "部屋名は1行、80文字以内で入力してください。")
    return value.strip()


def create_room(db, profile, art, room_name=""):
    rid = uuid.uuid4().hex
    db.execute("INSERT INTO rooms(id,profile,art,updated,room_name) VALUES(?,?,?,?,?)",
               (rid, json.dumps(profile, ensure_ascii=False), art, now(), checked_room_name(room_name)))
    add_opening(db, rid, profile)
    return rid


def fork_room(db, source, rid):
    if not isinstance(rid, str) or not re.fullmatch(r"[0-9a-f]{32}", rid) or rid == source:
        raise Problem(400, "分岐先の識別子が無効です。")
    db.execute("BEGIN IMMEDIATE")
    existing = db.execute("SELECT source FROM room_forks WHERE room=?", (rid,)).fetchone()
    if existing and existing["source"] == source:
        return room_record(db, rid)
    if db.execute("SELECT 1 FROM rooms WHERE id=?", (rid,)).fetchone():
        raise Problem(409, "この分岐先はすでに使用されています。")

    result = db.execute("INSERT INTO rooms(id,profile,art,updated,room_name) SELECT ?,profile,art,?,room_name FROM rooms WHERE id=?",
                        (rid, now(), source))
    if not result.rowcount:
        raise Problem(404, "分岐元のチャットが見つかりません。")
    db.execute("INSERT INTO room_forks(room,source) VALUES(?,?)", (rid, source))
    db.execute("INSERT INTO affinities(room,speaker,score,learned) SELECT ?,speaker,score,learned FROM affinities WHERE room=?",
               (rid, source))

    ids = {row["id"]: uuid.uuid4().hex for row in db.execute("SELECT id FROM messages WHERE room=?", (source,))}
    for row in db.execute("SELECT * FROM messages WHERE room=? ORDER BY seq", (source,)):
        meta = json.loads(row["meta"])
        reply_to = meta.pop("reply_to", None)
        if reply_to in ids:
            meta["reply_to"] = ids[reply_to]
        if "scene_message_ids" in meta:
            meta["scene_message_ids"] = [ids[mid] for mid in meta["scene_message_ids"] if mid in ids]
        status, detail = row["status"], row["detail"]
        if status == "pending":
            status, detail = "failed", "分岐した時点で生成中でした。このチャットで再試行できます。"
        elif status == "streaming":
            status = "interrupted"
        db.execute("INSERT INTO messages(id,room,role,kind,content,status,detail,meta,created) VALUES(?,?,?,?,?,?,?,?,?)",
                   (ids[row["id"]], rid, row["role"], row["kind"], row["content"], status, detail,
                    json.dumps(meta, ensure_ascii=False), row["created"]))
    return room_record(db, rid)


def clean_deleted_images():
    # Retry file removal after a crash or temporary filesystem error.
    with database() as db:
        for (name,) in db.execute("SELECT filename FROM deleted_images").fetchall():
            try:
                (DATA / "images" / name).unlink(missing_ok=True)
            except OSError:
                logging.exception("Could not remove deleted chat image %s", name)
                continue
            db.execute("DELETE FROM deleted_images WHERE filename=?", (name,))


def mark_unused_images(db, urls):
    for (url,) in urls:
        if isinstance(url, str) and re.fullmatch(r"/images/[0-9a-f]{32}\.png", url):
            db.execute("""INSERT OR IGNORE INTO deleted_images SELECT ? WHERE NOT EXISTS
                          (SELECT 1 FROM messages WHERE kind='image' AND json_extract(meta,'$.url')=?)""",
                       (url.removeprefix("/images/"), url))


def delete_room(rid):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        room_record(db, rid)
        if db.execute("SELECT 1 FROM messages WHERE room=? AND status='pending'", (rid,)).fetchone():
            raise Problem(409, "生成が終わってから、このチャットを削除してください。")
        # Forks share immutable generated PNGs. Include request IDs to clean up interrupted image writes.
        images = db.execute("""SELECT '/images/' || id || '.png' AS url FROM messages WHERE room=? AND kind='request'
                               UNION SELECT json_extract(meta,'$.url') FROM messages WHERE room=? AND kind='image'""",
                            (rid, rid)).fetchall()
        db.execute("DELETE FROM messages WHERE room=?", (rid,))
        mark_unused_images(db, images)
        db.execute("DELETE FROM affinities WHERE room=?", (rid,))
        db.execute("DELETE FROM room_forks WHERE room=?", (rid,))
        db.execute("DELETE FROM rooms WHERE id=?", (rid,))
    clean_deleted_images()


def copy_affinity(source, destination):
    if "affinity" in source:
        try:
            destination["affinity"] = affinity.config(source["affinity"])
        except ValueError as exc:
            raise Problem(400, str(exc)) from exc


def profile_from(data, previous=None):
    if not isinstance(data, dict):
        raise Problem(400, "キャラクター設定を確認してください。")
    result = {}
    for k, limit in FIELDS.items():
        v = data.get(k, "")
        if not isinstance(v, str) or len(v) > limit:
            raise Problem(400, f"入力が長すぎます（上限 {limit} 文字）。")
        result[k] = v.strip()
    if not result["name"]:
        raise Problem(400, "名前を入力してください。")
    result["title"] = result["title"] or result["name"] + "の部屋"
    try:
        result["parameters"] = parameters.definitions(data.get("parameters", (previous or {}).get("parameters", [])))
        player = data.get("protagonist", (previous or {}).get("protagonist", {}))
        result["protagonist"] = protagonist_profile(player)
        if "reference" in player and player["reference"] != "":
            result["protagonist"]["reference"] = references.validate(DATA / "refs", player["reference"])
    except ValueError as exc:
        raise Problem(400, str(exc)) from exc
    members = data.get("companions", [])
    if not isinstance(members, list) or len(members) >= MAX_CHAT_PARTNERS:
        raise Problem(400, f"会話相手は1〜{MAX_CHAT_PARTNERS}人で設定してください。")
    result["reference"] = references.validate(DATA / "refs", data.get("reference", ""))
    prior = {p["id"]: p for p in cast(previous)} if previous else {}
    copy_affinity(data if "affinity" in data else previous or {}, result)
    result["companions"] = []
    ids = {"lead"}
    for member in members:
        if not isinstance(member, dict):
            raise Problem(400, "登場人物の設定を確認してください。")
        ident = member.get("id") or uuid.uuid4().hex
        if not isinstance(ident, str) or not re.fullmatch(r"[a-f0-9]{32}", ident) or ident in ids:
            raise Problem(400, "登場人物の識別子が無効です。")
        ids.add(ident)
        person = {"id": ident, "reference": references.validate(DATA / "refs", member.get("reference", ""))}
        copy_affinity(member if "affinity" in member else prior.get(ident, {}), person)
        for key in PERSONAL:
            v = member.get(key, "")
            if not isinstance(v, str) or len(v) > FIELDS[key]:
                raise Problem(400, "登場人物の設定が長すぎます。")
            person[key] = v.strip()
        if not person["name"]:
            raise Problem(400, "全員の名前を入力してください。")
        result["companions"].append(person)
    return result


def room_record(db, rid):
    row = db.execute("""SELECT r.*,f.number AS fork_number FROM rooms r
                        LEFT JOIN room_forks f ON f.room=r.id WHERE r.id=?""", (rid,)).fetchone()
    if not row:
        raise Problem(404, "チャットが見つかりません。")
    scores = dict(db.execute("SELECT speaker,score FROM affinities WHERE room=?", (rid,)))
    profile = json.loads(row["profile"])
    values = parameters.current(db, rid, profile.get("parameters"), [p["id"] for p in cast(profile)])
    return {"id": rid, "room_name": row["room_name"], "profile": profile, "art": row["art"], "updated": row["updated"],
            "parameter_values": values,
            "scores": scores, "fork_number": row["fork_number"]}


def edit_character(profile, ident, changes):
    fields = (*PERSONAL, "affinity", "reference")
    if not isinstance(changes, dict) or any(key not in fields for key in changes):
        raise Problem(400, "この人物の設定を確認してください。")
    companions = profile.get("companions", [])
    current = profile if ident == "lead" else next((c for c in companions if c["id"] == ident), None)
    if current is None:
        raise Problem(404, "この人物はチャットに見つかりません。")
    personal = {k: current[k] for k in fields if k in current}
    validated = profile_from({**personal, **changes})
    updated = {**current, **{k: validated[k] for k in changes}}
    if ident == "lead":
        return updated
    return {**profile, "companions": [updated if c["id"] == ident else c for c in companions]}


def sync_affinities(db, rid, old, new):
    previous = {p["id"]: p.get("affinity") for p in cast(old)}
    for p in cast(new):
        prior = previous.pop(p["id"], None) or {}
        cfg = p.get("affinity") or {}
        if cfg and cfg["initial"] != prior.get("initial"):
            db.execute("UPDATE affinities SET score=? WHERE room=? AND speaker=?", (cfg["initial"], rid, p["id"]))
    for ident in previous:
        db.execute("DELETE FROM affinities WHERE room=? AND speaker=?", (rid, ident))


def get_settings(db):
    row = db.execute("SELECT value FROM preferences WHERE id=1").fetchone()
    stored = json.loads(row[0]) if row else {}
    stored.setdefault("anima_lora_enabled", bool(stored.get("anima_lora")))
    return {**settings.defaults(), **stored}


def entries(db, rid, starting_at=None):
    query = "SELECT id,role,kind,content,status,detail,meta,created FROM messages WHERE room=?"
    params = [rid]
    if starting_at:
        query += " AND seq >= (SELECT seq FROM messages WHERE room=? AND id=?)"
        params.extend([rid, starting_at])
    rows = db.execute(query + " ORDER BY seq", params)
    messages = []
    legacy_names = None
    for row in rows:
        message = {**dict(row), "meta": json.loads(row["meta"])}
        message["meta"].pop("_affinity_before", None)
        if message["kind"] == "text" and message["role"] == "assistant" and not message["meta"].get("narrator"):
            partial = message["status"] in ("streaming", "interrupted")
            speaker = message["meta"].get("speaker")
            if not speaker:
                if legacy_names is None:
                    profile = json.loads(db.execute("SELECT profile FROM rooms WHERE id=?", (rid,)).fetchone()[0])
                    legacy_names = {person["id"]: person["name"] for person in cast(profile)}
                speaker = legacy_names.get(message["meta"].get("speaker_id", "lead"), "")
                if speaker:
                    message["meta"]["speaker"] = speaker
            message["content"] = clean_reply(message["content"], speaker, partial=partial)
            parts = reply_parts(message["content"], partial=partial)
            if len(parts) > 1:
                message["parts"] = parts
        elif message["kind"] == "text" and "*" in message["content"]:
            message["parts"] = NARRATION.split(message["content"])
        messages.append(message)
    return messages


def require_pending(db, rid, mid):
    if not db.execute("SELECT 1 FROM messages WHERE room=? AND id=? AND status='pending'", (rid, mid)).fetchone():
        raise generation.Cancelled("この生成は終了しています。")


def restore_affinity(db, rid, start, meta, cfg):
    speaker, change = meta["speaker_id"], meta["affinity"]
    row = db.execute("SELECT score,learned FROM affinities WHERE room=? AND speaker=?", (rid, speaker)).fetchone()
    if row is None:  # The character may have been removed since this reply.
        return
    before = meta.get("_affinity_before")
    keep_score = row["score"] != change["score"]
    learned = json.loads(row["learned"])
    if before is not None:
        keep_score = keep_score or cfg.get("initial") != before["initial"]
        if not before["existed"] and not keep_score:
            db.execute("DELETE FROM affinities WHERE room=? AND speaker=?", (rid, speaker))
            return
        # Restore the order too: the last 60 learned actions are shown to the model.
        for name in before["written"]:
            learned.pop(name, None)
        items = list(learned.items())
        for position, name, minimum in before["replaced"]:
            items.insert(position, (name, minimum))
        learned = dict(items)
    else:
        # Older replies have judgments but no snapshot. Recover the last recorded
        # threshold for actions touched by this turn, leaving unrelated actions alone.
        touched = set(change["actions"]).intersection(learned)
        if touched:
            earlier = db.execute("""SELECT json_extract(meta,'$.affinity.actions') FROM messages
                                  WHERE room=? AND seq<? AND json_extract(meta,'$.speaker_id')=?
                                  AND json_type(meta,'$.affinity.actions')='object' ORDER BY seq DESC""", (rid, start, speaker))
            for (actions,) in earlier:
                previous = json.loads(actions)
                for action in touched.intersection(previous):
                    learned[action] = previous[action]
                    touched.remove(action)
                if not touched:
                    break
            for action in touched:
                del learned[action]
    score = row["score"] if keep_score else change["before"]
    db.execute("UPDATE affinities SET score=?,learned=? WHERE room=? AND speaker=?",
               (score, json.dumps(learned, ensure_ascii=False), rid, speaker))


def rewind_turn(rid, mid, cancelling):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        profile = room_record(db, rid)["profile"]
        last = db.execute("SELECT id,seq,status,kind FROM messages WHERE room=? AND role='user' ORDER BY seq DESC LIMIT 1",
                          (rid,)).fetchone()
        if not last or last["id"] != mid:
            raise Problem(409, "最新のやり取りを選んでください。")
        if cancelling != (last["status"] == "pending"):
            raise Problem(409, "生成状態が変わりました。最新の会話を確認してください。")
        configs = {p["id"]: p.get("affinity") or {} for p in cast(profile)}
        images = [("/images/" + mid + ".png",)] if last["kind"] == "request" else []
        for row in db.execute("SELECT kind,meta FROM messages WHERE room=? AND seq>? ORDER BY seq DESC", (rid, last["seq"])):
            meta = json.loads(row["meta"])
            if row["kind"] == "image":
                images.append((meta.get("url"),))
            if meta.get("affinity") and meta.get("speaker_id") in configs:
                restore_affinity(db, rid, last["seq"], meta, configs[meta["speaker_id"]])
        db.execute("DELETE FROM messages WHERE room=? AND seq>=?", (rid, last["seq"]))
        mark_unused_images(db, images)
        db.execute("UPDATE rooms SET updated=? WHERE id=?", (now(), rid))
    if cancelling:
        generation.cancel(mid)
    if images:
        clean_deleted_images()


class ReplyWriter:
    def __init__(self, rid, mid, person, previous, reply_id, definitions, values):
        self.rid, self.person = rid, person
        self.meta = {"speaker": person["name"], "speaker_id": person["id"], "reply_to": mid}
        self.reply_id = reply_id
        self.last_write = 0
        self.pending_text = ""
        self.cfg = person.get("affinity") or {}
        self.tracks_affinity = bool(self.cfg and self.cfg["mode"] != "off")
        self.score = previous["score"] if previous else self.cfg.get("initial", 50)
        self.learned = json.loads(previous["learned"]) if previous else {}
        self.existed = previous is not None
        self.registered = list(dict.fromkeys([*self.cfg.get("rules", {}), *list(self.learned)[-60:]]))
        self.judgment = None
        self.parameters = definitions
        self.values = values
        self.parameter_changes = {}

    def publish(self, text, status="streaming"):
        if status == "done":
            text = clean_reply(text, self.person["name"])
            if not text.strip():
                raise engine.EngineError("会話モデルの返信に本文がありません。もう一度お試しください。")
        self.pending_text = text if status == "streaming" else ""
        current = time.monotonic()
        if status == "streaming" and self.reply_id and current - self.last_write < 0.12:
            return
        with database() as db:
            db.execute("BEGIN IMMEDIATE")
            require_pending(db, self.rid, self.meta["reply_to"])
            if status == "done" and (self.judgment is not None or self.parameters):
                # A settings edit during generation takes effect on the next reply.
                profile = json.loads(db.execute("SELECT profile FROM rooms WHERE id=?", (self.rid,)).fetchone()[0])
                person = next((p for p in cast(profile) if p["id"] == self.person["id"]), None)
                if person and self.parameters and profile.get("parameters") == self.parameters:
                    if self.parameter_changes:
                        self.meta["parameters"] = self.parameter_changes
                    unchanged = [{"name": p["name"], "value": self.values[p["id"]]} for p in self.parameters
                                 if p["id"] not in self.parameter_changes]
                    if unchanged:
                        self.meta["unchanged_parameters"] = unchanged
                if person and self.judgment is not None and person.get("affinity") == self.cfg:
                    written = {k: v for k, v in self.judgment["actions"].items() if k not in self.cfg["rules"]}
                    replaced = [(i, k, v) for i, (k, v) in enumerate(self.learned.items()) if k in written]
                    self.meta["_affinity_before"] = {"existed": self.existed, "initial": self.cfg["initial"],
                                                     "written": list(written), "replaced": replaced}
                    for action, minimum in written.items():
                        self.learned.pop(action, None)
                        self.learned[action] = minimum
                    db.execute("INSERT OR REPLACE INTO affinities VALUES(?,?,?,?)",
                               (self.rid, self.person["id"], self.judgment["score"], json.dumps(self.learned, ensure_ascii=False)))
                    self.meta["affinity"] = self.judgment
            if self.reply_id is None:
                self.reply_id = insert_message(db, self.rid, "assistant", "text", text, status, self.meta)
            else:
                db.execute("UPDATE messages SET content=?,status=?,meta=? WHERE id=?",
                           (text, status, json.dumps(self.meta, ensure_ascii=False), self.reply_id))
        self.last_write = current


def write_turn(rid, mid, conf, profile, history, speakers, selection):
    if not speakers:
        return  # All planned replies were saved before the previous attempt stopped.
    with database() as db:
        previous = {row["speaker"]: row for row in db.execute("SELECT * FROM affinities WHERE room=?", (rid,))}
        definitions = profile.get("parameters", [])
        values = parameters.current(db, rid, definitions, [p["id"] for _, p in speakers])
        interrupted = dict(db.execute("""SELECT json_extract(meta,'$.speaker_id'),id FROM messages
                                         WHERE room=? AND status='interrupted' AND json_extract(meta,'$.reply_to')=?""", (rid, mid)))

    def remember_plan(ids):
        with database() as db:
            db.execute("UPDATE messages SET meta=json_insert(meta,'$.group_speakers',json(?)) WHERE id=?",
                       (json.dumps(ids), mid))

    writers = {number: ReplyWriter(rid, mid, person, previous.get(person["id"]), interrupted.get(person["id"]),
                                   definitions, values.get(person["id"], {}))
               for number, person in speakers}
    try:
        if profile.get("companions") or definitions:
            group_chat.reply(conf, profile, history, writers, selection, remember_plan)
        else:
            writer = writers[1]
            if writer.tracks_affinity:
                writer.judgment = engine.assess_affinity(conf, profile, history, writer.person, writer.score, writer.learned)
            answer = engine.reply(conf, profile, history, writer.person, on_text=writer.publish, judgment=writer.judgment)
            writer.publish(answer, "done")
    except engine.EngineError:
        for writer in writers.values():
            if writer.pending_text:
                writer.publish(writer.pending_text, "interrupted")
        raise


def process(rid, mid, conf, profile, history, kind, content, size, speakers, selection, scene, directions, moss_refs=()):
    log = None
    operation = "image" if kind == "request" else "chat"
    try:
        with generation.active(mid), model_log.operation(DATA, operation, conf, room=rid, message=mid) as log:
            with database() as db:
                require_pending(db, rid, mid)
            image_meta = None
            if operation == "chat":
                write_turn(rid, mid, conf, profile, history, speakers, selection)
            else:
                description = "" if scene and content == SELECTED_SCENE_CAPTION else content
                image, prompt = engine.draw(conf, profile, history, description, size, scene=scene, directions=directions,
                                            moss_refs=moss_refs)
                if not image.startswith(b"\x89PNG\r\n\x1a\n"):
                    raise engine.EngineError("画像が PNG 形式ではありません。SaveImage ノードを確認してください。")
                image_meta = {"url": "/images/" + mid + ".png", "reply_to": mid, "prompt": prompt,
                              "image_engine": conf["image_engine"], "references": moss_refs if conf["image_engine"] == "moss"
                              else engine.image_refs(profile, conf["image_engine"])}
                if conf["image_engine"] == "anima" and conf["anima_lora_enabled"]:
                    image_meta.update(lora=conf["anima_lora"], lora_strength=conf["anima_strength"])
            with database() as db:
                db.execute("BEGIN IMMEDIATE")
                require_pending(db, rid, mid)
                db.execute("UPDATE messages SET status='done',meta=json_remove(meta,'$.directions') WHERE id=?", (mid,))
                # A speaker may have been removed since the failed attempt.
                db.execute("DELETE FROM messages WHERE room=? AND status='interrupted' AND json_extract(meta,'$.reply_to')=?", (rid, mid))
                if image_meta:
                    path = DATA / "images" / (mid + ".png")
                    tmp = path.with_suffix(".tmp")
                    try:
                        tmp.write_bytes(image)
                        tmp.replace(path)
                    finally:
                        tmp.unlink(missing_ok=True)
                    insert_message(db, rid, "assistant", "image", content, meta=image_meta)
                db.execute("UPDATE rooms SET updated=? WHERE id=?", (now(), rid))
    except generation.Cancelled:
        return
    except Exception as exc:
        if not isinstance(exc, engine.EngineError):
            logging.exception("Generation failed")
        detail = str(exc) if isinstance(exc, engine.EngineError) else "生成結果を保存できませんでした。サーバーのログを確認してください。"
        if log:
            detail += log.hint
        with database() as db:
            db.execute("UPDATE messages SET status='interrupted' WHERE room=? AND status='streaming' AND json_extract(meta,'$.reply_to')=?", (rid, mid))
            db.execute("UPDATE messages SET status='failed',detail=? WHERE id=? AND status='pending'", (detail, mid))


def named_turn(row, profile, *, for_story=False):
    message = row["content"]
    if row["role"] == "assistant":
        meta = json.loads(row["meta"])
        opening = meta.get("narrator")
        ident = meta.get("speaker_id")
        speaker = "物語の導入" if opening else meta.get("speaker")
        if not speaker:
            speaker = next((p["name"] for p in cast(profile) if p["id"] == ident), profile["name"])
        message = clean_reply(message, speaker)
        if message and not for_story:
            message = speaker + "：" + message
        elif message and not opening and (profile.get("companions") or profile.get("parameters")):
            # Match the group reply protocol; display headings never enter story text.
            number = next((i for i, p in enumerate(cast(profile), 1)
                           if (ident and p["id"] == ident) or (not ident and p["name"] == speaker)), None)
            entry = {"speaker": number} if number else {"former_speaker": speaker}
            message = json.dumps([entry], ensure_ascii=False) + "\n" + message + "\n" + group_chat.END_REPLY
    return row["role"], message


def recent_history(db, rid, profile, before=None, *, for_story=False):
    # A failed group turn may already have finished, visible replies to this user message.
    query = """SELECT role,content,meta FROM messages AS m WHERE room=? AND kind='text'
               AND (status='done' OR (role='user' AND status='failed' AND id=(
                   SELECT json_extract(a.meta,'$.reply_to') FROM messages AS a
                   WHERE a.room=m.room AND a.seq>m.seq AND a.status='done' ORDER BY a.seq LIMIT 1)))"""
    params = [rid]
    if before is not None:
        query += " AND seq < ?"
        params.append(before)
    turns = (named_turn(row, profile, for_story=for_story) for row in db.execute(query + " ORDER BY seq", params))
    return [turn for turn in turns if turn[1].strip()]


def resolve_moss_refs(db, sources, characters=(), *, required=True):
    folder = DATA / "refs"
    names = {ident: name for name, ident in characters}
    if sources is None:
        sources = list(names)[:1]
    if not isinstance(sources, list) or len(sources) > 4 or (required and not sources):
        raise Problem(400, "SnapRef Moss の参照元に同じ人物の画像を1〜4枚選んでください。" if required
                      else "SnapRef Moss の参照元は4枚まで選べます。")
    resolved = {}
    for source in sources:
        if not isinstance(source, str) or not source:
            raise Problem(400, "参照元の画像を選んでください。")
        if re.fullmatch(r"/images/[0-9a-f]{32}\.png", source):
            row = db.execute("SELECT 1 FROM messages WHERE kind='image' AND json_extract(meta,'$.url')=? LIMIT 1",
                             (source,)).fetchone()
            file = DATA / source.lstrip("/")
            if not row:
                raise Problem(400, "選んだ生成画像が見つかりません。参照元を選び直してください。")
            try:
                png = references.normalized_png(file.read_bytes(), preserve_alpha=True)
            except (FileNotFoundError, ValueError) as exc:
                raise Problem(400, "選んだ生成画像を読み取れません。参照元を選び直してください。") from exc
            ident = references.store_png(folder, png)
            name = "生成画像"
        else:
            from_comfy = source.startswith("comfy:")
            try:
                ident = references.validate(folder, source.removeprefix("comfy:"))
            except ValueError as exc:
                raise Problem(400, str(exc)) from exc
            if not ident:
                raise Problem(400, "参照元の画像を選んでください。")
            name = "ComfyUI の生成画像" if from_comfy else names.get(ident, "アップロード画像")
        if ident in resolved:
            raise Problem(400, "同じ画像が重複しています。別の参照画像を選んでください。")
        resolved[ident] = name
    return [[name, ident] for ident, name in resolved.items()]


def enqueue(rid, body):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        profile = room_record(db, rid)["profile"]
        if db.execute("SELECT 1 FROM messages WHERE room=? AND status='pending'", (rid,)).fetchone():
            raise Problem(409, "このチャットでは生成中です。")
        conf = get_settings(db)
        target = body.get("target", "auto")
        retry = body.get("retry")
        before = None
        completed = []
        if retry:
            last = db.execute("SELECT * FROM messages WHERE room=? AND role='user' ORDER BY seq DESC LIMIT 1", (rid,)).fetchone()
            if not last or last["id"] != retry or last["status"] != "failed":
                raise Problem(409, "最新の失敗したリクエストを選んでください。")
            mid, kind, content = last["id"], last["kind"], last["content"]
            meta = json.loads(last["meta"])
            if "moss_references" in meta:
                conf["image_engine"] = "moss"
            scene_ids = meta.get("scene_message_ids", [])
            size = meta.get("size", "square")
            target = meta.get("target", "all")
            if target not in ("auto", "all") and target not in [p["id"] for p in cast(profile)]:
                target = "auto"
            before = last["seq"]
            completed = db.execute("SELECT role,content,meta FROM messages WHERE room=? AND seq>? AND status='done' "
                                   "AND json_extract(meta,'$.reply_to')=? ORDER BY seq", (rid, before, mid)).fetchall()
            db.execute("""UPDATE messages SET status='pending',detail='',meta=json_set(meta,'$.retried',1)
                          WHERE id=?""", (mid,))
        else:
            kind, content, size = body.get("kind"), body.get("content"), body.get("size", "square")
            scene_ids = body.get("scene_message_ids", [])
            if (not isinstance(scene_ids, list) or len(scene_ids) > 4
                    or any(not isinstance(i, str) or not re.fullmatch(r"[a-f0-9]{32}", i) for i in scene_ids)
                    or (scene_ids and kind != "request")):
                raise Problem(400, "このチャットの場面を選んでください。")
            if scene_ids and (content is None or isinstance(content, str) and not content.strip()):
                content = SELECTED_SCENE_CAPTION
            if kind == "text" and content is None:
                content = ""
            if kind not in ("text", "request") or not isinstance(content, str) or len(content.strip()) > 4000:
                raise Problem(400, "本文は4000文字以内で入力してください。")
            content = content.strip()
            if not content:
                if kind == "request":
                    raise Problem(400, "画像にする場面を指定してください。")
                kind = "continue"
            if size not in ("square", "wide", "tall"):
                raise Problem(400, "画像サイズを選んでください。")
            if target not in ["auto", "all", *(p["id"] for p in cast(profile))]:
                raise Problem(400, "返答するキャラクターを選んでください。")
            if kind == "request" and conf["image_engine"] == "minimax" and not engine.image_refs(profile):
                raise Problem(400, "画像を生成する前に、人物設定に参照画像を登録してください。")
            meta = {"size": size, "target": target}
            if kind == "request":
                if conf["image_engine"] == "moss":
                    meta["moss_references"] = resolve_moss_refs(db, body.get("moss_references"), engine.image_refs(profile))
                elif "moss_references" in body:
                    raise Problem(409, "画像モデルが変更されました。画像生成画面を開き直してください。")
                directions = image_directions(body)
                if directions:
                    meta["directions"] = directions
            if scene_ids:
                meta["scene_message_ids"] = scene_ids
            mid = insert_message(db, rid, "user", kind, content, "pending", meta)
        if retry and kind == "request" and conf["image_engine"] == "moss" and "moss_references" not in meta:
            meta["moss_references"] = resolve_moss_refs(db, None, engine.image_refs(profile))
            db.execute("UPDATE messages SET meta=json_set(meta,'$.moss_references',json(?)) WHERE id=?",
                       (json.dumps(meta["moss_references"], ensure_ascii=False), mid))
        scene = []
        if scene_ids:
            slots = ",".join("?" for _ in scene_ids)
            rows = db.execute(f"SELECT seq,role,content,meta FROM messages WHERE room=? AND kind='text' "
                              f"AND status='done' AND id IN ({slots}) ORDER BY seq", [rid, *scene_ids]).fetchall()
            if len(rows) != len(scene_ids):
                raise Problem(400, "選んだ会話が見つかりません。場面を選び直してください。")
            scene = [named_turn(row, profile) for row in rows]
            before = rows[0]["seq"]
        for_story = kind in ("text", "continue")
        history = recent_history(db, rid, profile, before, for_story=for_story)
        if for_story:
            history.append(("user", CONTINUE_SCENE if kind == "continue" else content))
            history.extend(named_turn(row, profile, for_story=True) for row in completed)
        finished_ids = {json.loads(row["meta"])["speaker_id"] for row in completed}
        planned = meta.get("group_speakers")
        speakers = [(number, p) for number, p in enumerate(cast(profile), 1)
                    if p["id"] not in finished_ids and target in ("auto", "all", p["id"])
                    and (planned is None or p["id"] in planned)]
        selection = "auto" if target == "auto" else "all"
        if planned is not None:
            speakers.sort(key=lambda item: planned.index(item[1]["id"]))
            selection = "resume"
        db.execute("UPDATE rooms SET updated=? WHERE id=?", (now(), rid))
    args = (rid, mid, conf, profile, history, kind, content, size, speakers, selection, scene,
            meta.get("directions", ""), meta.get("moss_references", []))
    threading.Thread(target=process, args=args, daemon=True).start()
    return {"id": mid}


LAN_NETWORKS = tuple(ipaddress.IPv4Network(block) for block in
                     ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16"))
HOSTNAME = socket.gethostname().lower().rstrip(".")


def lan_address(address):
    ip = ipaddress.IPv4Address(address)
    return any(ip in network for network in LAN_NETWORKS)


def lan_urls(port):
    # Linux SIOCGIFADDR returns the interface's IPv4 sockaddr in ifreq.
    addresses = set()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        for _, name in socket.if_nameindex():
            try:
                info = fcntl.ioctl(sock, 0x8915, struct.pack("256s", os.fsencode(name)))
            except OSError:
                continue
            address = socket.inet_ntoa(info[20:24])
            if lan_address(address):
                addresses.add(address)
    return [f"http://{address}:{port}/" for address in sorted(addresses)]


class Handler(BaseHTTPRequestHandler):
    def send(self, code, data, mime="application/json; charset=utf-8"):
        if not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store" if "json" in mime or "html" in mime else "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data: blob:; style-src 'self'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(data)

    def route(self):
        peer = ipaddress.IPv4Address(self.client_address[0])
        local = ipaddress.IPv4Address(self.connection.getsockname()[0])
        if not (peer.is_loopback or lan_address(peer)) or not (local.is_loopback or lan_address(local)):
            raise Problem(403, "同じ LAN またはこの PC からアクセスしてください。")
        names = {str(local), HOSTNAME, HOSTNAME.partition(".")[0], HOSTNAME.partition(".")[0] + ".local"}
        if local.is_loopback:
            names.add("localhost")
        port = self.server.server_port
        authorities = {f"{name}:{port}" for name in names}
        if port == 80:
            authorities.update(names)
        host = self.headers.get("Host", "").lower()
        if len(self.headers.get_all("Host", [])) != 1 or host not in authorities:
            raise Problem(403, "Lunaria を起動した PC のアドレスからアクセスしてください。")
        path = urlsplit(self.path).path
        write = self.command != "GET"
        body = {}
        if write:
            origin_host = host.removesuffix(":80") if port == 80 else host
            origins = self.headers.get_all("Origin", [])
            if (origins and origins != ["http://" + origin_host]) or self.headers.get_content_type() != "application/json":
                raise Problem(403, "アプリから操作してください。")
            n = int(self.headers.get("Content-Length", "0"))
            limit = 256000
            if path == "/api/references":
                limit = 17 * 1024 * 1024
            elif path in ("/api/profile-import", "/api/rooms") or re.fullmatch(r"/api/rooms/[0-9a-f]{32}", path):
                limit = 4 * 1024 * 1024
            if not 0 < n <= limit:
                raise Problem(400, "リクエストのサイズが無効です。")
            body = json.loads(self.rfile.read(n))
            if not isinstance(body, dict):
                raise Problem(400, "無効なリクエストです。")
        if path == "/api/references/comfy-history" and self.command in ("GET", "POST"):
            with database() as db:
                base = get_settings(db)["image_url"]
            try:
                if not write:
                    return self.send(200, {"image_url": base, "images": engine.recent_comfy_images(base)})
                if body.get("image_url") != base:
                    raise Problem(409, "ComfyUI の接続先が変わりました。生成履歴を取得し直してください。")
                job, index = body.get("job"), body.get("index")
                if not isinstance(job, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", job) or type(index) is not int:
                    raise Problem(400, "ComfyUI の生成履歴から画像を選んでください。")
                history = engine.request(base, "/history/" + job)
                images = engine.comfy_output_images(history.get(job, {}))
                if not 0 <= index < len(images):
                    raise Problem(404, "選んだ画像が ComfyUI の生成履歴に見つかりません。")
                data = engine.request(base, "/view?" + urlencode(images[index]), binary=True, timeout=90)
                png = references.normalized_png(data, preserve_alpha=True)
            except (engine.EngineError, ValueError) as exc:
                raise Problem(502, "ComfyUI の生成画像を取得できませんでした。" + str(exc)) from exc
            return self.send(201, {"id": references.store_png(DATA / "refs", png)})
        if path == "/api/references" and self.command == "POST":
            with database() as db:
                preserve_alpha = body.get("preserve_alpha") is True or get_settings(db)["image_engine"] == "moss"
            try:
                ident = references.store(DATA / "refs", body.get("image"), preserve_alpha=preserve_alpha)
            except ValueError as exc:
                raise Problem(400, str(exc)) from exc
            return self.send(201, {"id": ident})
        if path == "/api/references/generate" and self.command == "POST":
            try:
                person = protagonist_profile(body.get("person", {}), label="人物")
            except ValueError as exc:
                raise Problem(400, str(exc)) from exc
            world = body.get("world", "")
            directions = image_directions(body)
            if not person and not directions:
                raise Problem(400, "人物設定か、この画像への追加指示を入力してください。")
            if not isinstance(world, str) or len(world) > FIELDS["world"]:
                raise Problem(400, "世界観の設定を確認してください。")
            with database() as db:
                conf = get_settings(db)
                moss_options = {}
                if conf["image_engine"] == "moss":
                    moss_options["moss_refs"] = resolve_moss_refs(db, body.get("moss_references"), required=False)
                elif "moss_references" in body:
                    raise Problem(409, "画像モデルが変更されました。人物画の生成設定を開き直してください。")
            with model_log.operation(DATA, "portrait", conf) as log:
                try:
                    image = references.normalized_png(engine.draw_portrait(conf, person, world.strip(), directions, **moss_options))
                except (engine.EngineError, ValueError) as exc:
                    raise Problem(502, str(exc) + (log.hint if log else "")) from exc
            return self.send(200, image, "image/png")
        if path in ("/api/settings/diffusion_models", "/api/settings/text_encoders", "/api/settings/vae",
                    "/api/settings/loras") and self.command == "POST":
            folder = path.rsplit("/", 1)[1]
            try:
                base = settings.address(body.get("image_url"))
                names = engine.request(base, "/models/" + folder, timeout=8)
                if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
                    raise engine.EngineError(f"ComfyUI から {folder} のファイル一覧を取得できませんでした。")
            except ValueError as exc:
                raise Problem(400, str(exc)) from exc
            except engine.EngineError as exc:
                raise Problem(502, str(exc)) from exc
            return self.send(200, {folder: names})
        if path in ("/api/status", "/api/settings", "/api/settings/test", "/api/settings/models"):
            with database() as db:
                current = get_settings(db)
                if not write and path == "/api/status":
                    return self.send(200, {**engine.connection_status(current), "provider": current["provider"]})
                if not write and path == "/api/settings":
                    return self.send(200, settings.public(current))
                try:
                    conf = settings.update(current, body)
                except ValueError as exc:
                    raise Problem(400, str(exc)) from exc
                if self.command == "PUT" and path == "/api/settings":
                    db.execute("INSERT OR REPLACE INTO preferences VALUES(1,?)", (json.dumps(conf, ensure_ascii=False),))
                    return self.send_after_commit(db, settings.public(conf))
                if self.command == "POST" and path == "/api/settings/test":
                    return self.send(200, engine.connection_status(conf))
                if self.command == "POST" and path == "/api/settings/models":
                    try:
                        return self.send(200, {"models": engine.model_names(conf)})
                    except engine.EngineError as exc:
                        raise Problem(502, str(exc)) from exc
        if path == "/api/profile-import" and self.command == "POST":
            mode = body.get("mode", "classify")
            if mode not in ("classify", "generate"):
                raise Problem(400, "設定の作り方を選んでください。")
            source = body.get("source", "")
            if not isinstance(source, str) or len(source) > profile_import.MAX_SOURCE_CHARS:
                raise Problem(400, f"設定の入力は{profile_import.MAX_SOURCE_CHARS}文字以内にしてください。")
            if mode == "classify" and not source.strip():
                raise Problem(400, "分類したい設定文を入力してください。")
            with database() as db:
                conf = get_settings(db)
            with model_log.operation(DATA, "profile", conf) as log:
                try:
                    draft = profile_import.classify(conf, source, PERSONAL, FIELDS, mode=mode)
                except (engine.EngineError, ValueError) as exc:
                    raise Problem(502 if isinstance(exc, engine.EngineError) else 400,
                                  str(exc) + (log.hint if log else "")) from exc
            return self.send(200, {"profile": draft})
        if path == "/api/rooms":
            with database() as db:
                if self.command == "POST":
                    p = profile_from(body.get("profile"))
                    return self.send_after_commit(db, {"id": create_room(db, p, "stars", body.get("room_name", ""))})
                if not write:
                    ids = db.execute("SELECT id FROM rooms ORDER BY updated DESC,rowid DESC").fetchall()
                    return self.send(200, [room_record(db, row[0]) for row in ids])
        progress = re.fullmatch(r"/api/rooms/([0-9a-f]{32})/progress/([0-9a-f]{32})", path)
        if progress and not write:
            with database() as db:
                return self.send(200, entries(db, *progress.groups()))
        m = re.fullmatch(r"/api/rooms/([0-9a-f]{32})(/messages|/suggestions|/fork|/cancel|/undo)?", path)
        if m:
            rid, suffix = m.groups()
            if self.command == "POST" and suffix in ("/cancel", "/undo"):
                rewind_turn(rid, body.get("message"), suffix == "/cancel")
                return self.send(200, {"id": rid})
            if self.command == "POST" and suffix == "/fork":
                with database() as db:
                    fork = fork_room(db, rid, body.get("fork_id", uuid.uuid4().hex))
                    return self.send_after_commit(db, fork)
            if not suffix and self.command == "DELETE":
                delete_room(rid)
                return self.send(200, {"id": rid})
            if self.command == "POST" and suffix == "/suggestions":
                with database() as db:
                    profile = room_record(db, rid)["profile"]
                    conf = get_settings(db)
                    history = recent_history(db, rid, profile)
                names = {p["id"]: p["name"] for p in cast(profile)}
                target = body.get("target", "auto")
                if target not in ("auto", "all") and target not in names:
                    raise Problem(400, "宛先を選んでください。")
                with model_log.operation(DATA, "suggestions", conf, room=rid) as log:
                    try:
                        ideas = engine.suggestions(conf, profile, history, names.get(target, "会話の流れで選ぶ" if target == "auto" else "全員"))
                    except engine.EngineError as exc:
                        raise Problem(502, str(exc) + (log.hint if log else "")) from exc
                return self.send(200, {"suggestions": ideas})
            if self.command == "POST" and suffix == "/messages":
                return self.send(202, enqueue(rid, body))
            if not suffix:
                with database() as db:
                    if self.command == "PUT":
                        db.execute("BEGIN IMMEDIATE")
                    room = room_record(db, rid)
                    if not write:
                        return self.send(200, {**room, "messages": entries(db, rid)})
                    if self.command == "PUT":
                        if "room_name" in body:
                            db.execute("UPDATE rooms SET room_name=?,updated=? WHERE id=?",
                                       (checked_room_name(body["room_name"]), now(), rid))
                            if "profile" not in body and "character_id" not in body:
                                return self.send_after_commit(db, {"id": rid})
                        if "character_id" in body:
                            p = edit_character(room["profile"], body["character_id"], body.get("character"))
                        else:
                            p = profile_from(body.get("profile"), room["profile"])
                        if not db.execute("SELECT 1 FROM messages WHERE room=? AND role='user' LIMIT 1", (rid,)).fetchone():
                            db.execute("DELETE FROM messages WHERE room=? AND role='assistant'", (rid,))
                            add_opening(db, rid, p)
                        else:
                            p["introduction"] = room["profile"].get("introduction", "")
                        art = room["art"] if room["profile"]["name"] == p["name"] else "stars"
                        sync_affinities(db, rid, room["profile"], p)
                        db.execute("UPDATE rooms SET profile=?,art=?,updated=? WHERE id=?", (json.dumps(p, ensure_ascii=False), art, now(), rid))
                        return self.send_after_commit(db, {"id": rid})
        if path == "/api/gallery" and not write:
            with database() as db:
                rows = db.execute("SELECT m.content,m.meta,m.created,r.profile,r.id FROM messages m JOIN rooms r ON r.id=m.room WHERE kind='image' ORDER BY seq DESC")
                return self.send(200, [{"caption": r["content"], "name": json.loads(r["profile"])["name"], "room": r["id"],
                                        "created": r["created"], **json.loads(r["meta"])} for r in rows])
        if not write:
            if re.fullmatch(r"/refs/[0-9a-f]{64}\.png", path):
                file = DATA / path.lstrip("/")
            elif re.fullmatch(r"/images/[0-9a-f]{32}\.png", path):
                file = DATA / path.lstrip("/")
                with database() as db:
                    if db.execute("SELECT 1 FROM deleted_images WHERE filename=?", (file.name,)).fetchone():
                        raise Problem(404, "画像が見つかりません。")
            else:
                file = (STATIC / ("index.html" if path == "/" else path.lstrip("/"))).resolve()
                if not file.is_relative_to(STATIC):
                    raise Problem(404, "見つかりません。")
            if file.is_file():
                return self.send(200, file.read_bytes(), mimetypes.guess_type(file.name)[0] or "application/octet-stream")
        raise Problem(404, "見つかりません。")

    def send_after_commit(self, db, result):
        db.commit()
        self.send(200, result)

    def handle_request(self):
        try:
            self.route()
        except Problem as exc:
            self.send(exc.code, {"error": str(exc)})
        except (ValueError, UnicodeError):
            self.send(400, {"error": "入力を確認してください。"})
        except (ConnectionResetError, BrokenPipeError):
            pass
        except Exception:
            logging.exception("Request failed")
            self.send(500, {"error": "サーバーでエラーが発生しました。"})

    do_GET = do_POST = do_PUT = do_DELETE = handle_request

    def log_message(self, fmt, *args):
        if len(args) > 1 and str(args[1]).startswith("5"):
            super().log_message(fmt, *args)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=int(os.getenv("LUNARIA_PORT", "8765")))
    parser.add_argument("--local-only", action="store_true", help="この PC からの接続だけを受け付けます")
    opts = parser.parse_args()
    with ThreadingHTTPServer(("127.0.0.1" if opts.local_only else "0.0.0.0", opts.port), Handler) as server:
        # One owner at a time may recover pending jobs in a given database.
        DATA.mkdir(parents=True, exist_ok=True)
        with (DATA / "app.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                sys.exit("この保存先を使う Lunaria はすでに起動しています。")
            setup()
            def stop(signum, frame):
                raise KeyboardInterrupt
            signal.signal(signal.SIGTERM, stop)
            print(f"Lunaria  http://127.0.0.1:{server.server_port}/", flush=True)
            if not opts.local_only:
                try:
                    for url in lan_urls(server.server_port):
                        print(f"LAN      {url}", flush=True)
                except OSError:
                    print("LAN 用の IPv4 アドレスは hostname -I で確認できます。", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass


if __name__ == "__main__":
    main()
