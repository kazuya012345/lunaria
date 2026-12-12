#!/usr/bin/env python3
import argparse
from copy import deepcopy
import hashlib
import ipaddress
import json
import logging
import mimetypes
import os
import re
import signal
import socket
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
from persona import CONTINUE_SCENE, MAX_CHAT_PARTNERS, NARRATION, PLAYER_CUE, clean_reply, opening_script, player_segments, protagonist_profile, reply_parts
import settings
import storage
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
FORMER_SPEAKER = "過去の登場人物"


def cast(profile):
    lead = {k: profile.get(k, "") for k in PERSONAL}
    return [{"id": "lead", **lead, "affinity": profile.get("affinity")}, *profile.get("companions", [])]


def scripted_opening(text, profile):
    people = cast(profile)
    parts = opening_script(text, [p["name"] for p in people])
    ids = {p["name"]: p["id"] for p in people}
    speakers = {name: {"speaker": name, "speaker_id": ident} for name, ident in ids.items()}
    speakers[None] = {"narrator": True, "speaker": "ナレーション"}
    speakers[PLAYER_CUE] = {"protagonist": True, "speaker": profile.get("protagonist", {}).get("name") or "主人公"}
    return [(body, speakers[name]) for name, body in parts]


def greeting_key(text, meta):
    text = clean_reply(text, meta.get("speaker", "")).strip()
    if text.startswith("「") and text.endswith("」"):
        text = text[1:-1].strip()
    return meta.get("speaker_id"), text


def add_opening(db, rid, profile):
    introduction = profile.get("introduction", "")
    script = scripted_opening(introduction, profile)
    spoken = {greeting_key(text, meta) for text, meta in script if "speaker_id" in meta}
    if introduction:
        for text, meta in script or [(introduction, {"narrator": True})]:
            insert_message(db, rid, "assistant", "text", text, meta=meta)
    for person in cast(profile):
        meta = {"speaker": person["name"], "speaker_id": person["id"]}
        if person["greeting"] and greeting_key(person["greeting"], meta) not in spoken:
            insert_message(db, rid, "assistant", "text", person["greeting"], meta=meta)


def migrate_opening(db, rid, script):
    rows = db.messages(rid)
    original = rows[0]
    expanded = []
    spoken = {}
    for text, meta in script:
        row = {**original, "id": uuid.uuid4().hex if expanded else original["id"], "content": text, "meta": meta}
        expanded.append(row)
        if "speaker_id" in meta:
            spoken.setdefault(greeting_key(text, meta), row)
    remaining = []
    aliases = {}
    pos = 1
    while pos < len(rows):
        row = rows[pos]
        if row["role"] != "assistant" or row["kind"] != "text" or row["meta"].get("reply_to"):
            break
        match = spoken.pop(greeting_key(row["content"], row["meta"]), None)
        if match is None:
            remaining.append(row)
        elif match is expanded[0]:
            aliases[row["id"]] = match["id"]
        else:
            match["id"] = row["id"]
        pos += 1
    for row in rows[pos:]:
        meta = row["meta"]
        if aliases and "scene_message_ids" in meta:
            meta["scene_message_ids"] = list(dict.fromkeys(aliases.get(mid, mid) for mid in meta["scene_message_ids"]))
    rows[:] = expanded + remaining + rows[pos:]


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


_store = None


def database(*, write=True):
    return _store.transaction(write=write)


def setup():
    global _store
    (DATA / "refs").mkdir(parents=True, exist_ok=True)
    (DATA / "images").mkdir(parents=True, exist_ok=True)
    _store = storage.Store(DATA)
    with database(write=False) as snapshot:
        unfinished = [(rid, m["id"]) for rid, room in snapshot.rooms.items() for m in room["messages"]
                      if m["status"] in ("pending", "streaming")]
        scripts = {rid: script for rid, room in snapshot.rooms.items() if room["messages"]
                   and room["messages"][0]["meta"].get("narrator") and not room["messages"][0]["meta"].get("speaker")
                   and (script := scripted_opening(room["messages"][0]["content"], room["profile"]))}
    if unfinished or scripts or not _store.path.exists():
        with database() as db:
            if scripts:
                for rid, script in scripts.items():
                    migrate_opening(db, rid, script)
                # Expanded rows share the old introduction's sequence until all rooms are in order.
                seq = 0
                all_rows = (row for room in db.rooms.values() for row in room["messages"])
                for row in sorted(all_rows, key=lambda m: m["seq"]):
                    seq = row["seq"] = max(seq + 1, row["seq"])
                db.last_seq = max(db.last_seq, seq)
            for rid, mid in unfinished:
                message = db.message(rid, mid)
                if message["status"] == "pending":
                    message.update(status="failed", detail="アプリが再起動したため処理が中断されました。もう一度お試しください。")
                else:
                    message["status"] = "interrupted"
            if _store.first_run:
                create_room(db, SAMPLE, "observatory")
    clean_deleted_images()


def new_message(role, kind, content, status, meta, mid=None):
    return {"id": mid or uuid.uuid4().hex, "role": role, "kind": kind, "content": content, "status": status,
            "detail": "", "meta": deepcopy(meta or {}), "created": now()}


def insert_message(db, room, role, kind, content, status="done", meta=None):
    message = new_message(role, kind, content, status, meta)
    db.append(room, message)
    return message["id"]


def checked_room_name(value):
    if not isinstance(value, str) or len(value.strip()) > 80 or len(value.strip().splitlines()) > 1:
        raise Problem(400, "部屋名は1行、80文字以内で入力してください。")
    return value.strip()


def create_room(db, profile, art, room_name=""):
    rid = uuid.uuid4().hex
    db.rooms[rid] = storage.new_room(deepcopy(profile), art, now(), checked_room_name(room_name))
    add_opening(db, rid, profile)
    return rid


def fork_room(db, source, rid):
    if not isinstance(rid, str) or not re.fullmatch(r"[0-9a-f]{32}", rid) or rid == source:
        raise Problem(400, "分岐先の識別子が無効です。")
    existing = db.rooms.get(rid)
    if existing and existing["source"] == source:
        return room_record(db, rid)
    if existing:
        raise Problem(409, "この分岐先はすでに使用されています。")
    original = db.rooms.get(source)
    if original is None:
        raise Problem(404, "分岐元のチャットが見つかりません。")
    room = storage.new_room(deepcopy(original["profile"]), original["art"], now(), original["room_name"])
    db.last_fork += 1
    room.update(source=source, fork_number=db.last_fork, affinities=deepcopy(original["affinities"]))
    db.rooms[rid] = room
    ids = {m["id"]: uuid.uuid4().hex for m in original["messages"]}
    for row in original["messages"]:
        meta = deepcopy(row["meta"])
        if meta.get("replaces_image") in ids:
            meta["replaces_image"] = ids[meta["replaces_image"]]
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
        db.append(rid, {**row, "id": ids[row["id"]], "meta": meta, "status": status, "detail": detail})
    return room_record(db, rid)


def clean_deleted_images():
    # Retry file removal after a crash or temporary filesystem error.
    with database(write=False) as db:
        if not db.deleted_images:
            return
    with database() as db:
        for name in db.deleted_images.copy():
            if not re.fullmatch(r"[0-9a-f]{32}\.png", name):
                raise ValueError("削除対象の画像ファイル名が無効です。")
            try:
                (DATA / "images" / name).unlink(missing_ok=True)
            except OSError:
                logging.exception("Could not remove deleted chat image %s", name)
                continue
            db.deleted_images.remove(name)


def mark_unused_images(db, urls):
    if urls:
        used = {m["meta"].get("url") for _, m in db.images()}
        for url in set(urls) - used:
            if isinstance(url, str) and re.fullmatch(r"/images/[0-9a-f]{32}\.png", url):
                name = url.removeprefix("/images/")
                if name not in db.deleted_images:
                    db.deleted_images.append(name)


def delete_room(rid):
    with database() as db:
        room_record(db, rid)
        messages = db.messages(rid)
        if any(m["status"] == "pending" for m in messages):
            raise Problem(409, "生成が終わってから、このチャットを削除してください。")
        images = ["/images/" + m["id"] + ".png" for m in messages if m["kind"] == "request"]
        images.extend(m["meta"].get("url") for m in messages if m["kind"] == "image")
        del db.rooms[rid]
        mark_unused_images(db, images)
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
    row = db.rooms.get(rid)
    if row is None:
        raise Problem(404, "チャットが見つかりません。")
    scores = {ident: a["score"] for ident, a in row["affinities"].items()}
    profile = deepcopy(row["profile"])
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
            if p["id"] in db.rooms[rid]["affinities"]:
                db.rooms[rid]["affinities"][p["id"]]["score"] = cfg["initial"]
    for ident in previous:
        db.rooms[rid]["affinities"].pop(ident, None)


def update_room(db, rid, body):
    room = db.rooms.get(rid)
    if room is None:
        raise Problem(404, "チャットが見つかりません。")
    if "room_name" in body:
        room.update(room_name=checked_room_name(body["room_name"]), updated=now())
        if "profile" not in body and "character_id" not in body:
            return
    previous = room["profile"]
    if "character_id" in body:
        profile = edit_character(previous, body["character_id"], body.get("character"))
    else:
        profile = profile_from(body.get("profile"), previous)
    if any(m["role"] == "user" for m in db.messages(rid)):
        profile["introduction"] = previous.get("introduction", "")
    else:
        room["messages"] = [m for m in db.messages(rid) if m["role"] != "assistant"]
        add_opening(db, rid, profile)
    sync_affinities(db, rid, previous, profile)
    room.update(profile=profile, updated=now(), art=room["art"] if previous["name"] == profile["name"] else "stars")


def get_settings(db):
    stored = db.preferences.copy()
    # Saving connection settings also persisted the old default that forbade player dialogue.
    if "system" in stored and hashlib.sha256(stored["system"].encode()).hexdigest() == settings.OLD_STORY_PROMPT_HASH:
        del stored["system"]
    stored.setdefault("anima_lora_enabled", bool(stored.get("anima_lora")))
    return {**settings.defaults(), **stored}


def entries(db, rid, starting_at=None):
    rows = db.messages(rid)
    if starting_at:
        offset = next((i for i in range(len(rows) - 1, -1, -1) if rows[i]["id"] == starting_at), len(rows))
        rows = rows[offset:]
    messages = []
    legacy_names = None
    for row in rows:
        # Omit the private scene snapshot before copying potentially long histories.
        public_meta = {k: v for k, v in row["meta"].items()
                       if k not in ("_affinity_before", "_image_context", "_image_prompt")}
        message = {**row, "meta": deepcopy(public_meta)}
        del message["seq"]
        if message["kind"] == "text" and message["role"] == "assistant" and not message["meta"].get("narrator"):
            partial = message["status"] in ("streaming", "interrupted")
            speaker = message["meta"].get("speaker")
            if not speaker:
                if legacy_names is None:
                    profile = db.rooms[rid]["profile"]
                    legacy_names = {person["id"]: person["name"] for person in cast(profile)}
                speaker = legacy_names.get(message["meta"].get("speaker_id") or "lead", FORMER_SPEAKER)
                message["meta"]["speaker"] = speaker
            message["content"] = clean_reply(message["content"], speaker, partial=partial)
            tagged = (PLAYER_CUE if message["meta"].get("protagonist") else "") + message["content"]
            sections = player_segments(tagged, partial=partial)
            if sections is not None:
                message["segments"] = sections
            else:
                parts = reply_parts(message["content"], partial=partial)
                if len(parts) > 1:
                    message["parts"] = parts
        elif message["kind"] == "text" and "*" in message["content"]:
            message["parts"] = NARRATION.split(message["content"])
        messages.append(message)
    return messages


def require_pending(db, rid, mid):
    if not db.pending(rid, mid):
        raise generation.Cancelled("この生成は終了しています。")


def restore_affinity(db, rid, start, meta, cfg):
    speaker, change = meta["speaker_id"], meta["affinity"]
    row = db.rooms[rid]["affinities"].get(speaker)
    if row is None:  # The character may have been removed since this reply.
        return
    before = meta.get("_affinity_before")
    keep_score = row["score"] != change["score"]
    learned = row["learned"]
    if before is not None:
        keep_score = keep_score or cfg.get("initial") != before["initial"]
        if not before["existed"] and not keep_score:
            del db.rooms[rid]["affinities"][speaker]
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
            for message in reversed(db.messages(rid)):
                earlier = message["meta"]
                if message["seq"] >= start or earlier.get("speaker_id") != speaker:
                    continue
                previous = earlier.get("affinity", {}).get("actions", {})
                for action in touched.intersection(previous):
                    learned[action] = previous[action]
                    touched.remove(action)
                if not touched:
                    break
            for action in touched:
                del learned[action]
    score = row["score"] if keep_score else change["before"]
    row.update(score=score, learned=learned)


def actionable_turn(db, rid, mid):
    turn = db.message(rid, mid)
    if turn and turn["role"] == "user":
        if turn["kind"] == "request":
            return turn
        latest = next((m for m in reversed(db.messages(rid)) if m["role"] == "user" and m["kind"] != "request"), None)
        if turn is latest:
            return turn
    raise Problem(409, "最新の会話か、操作したい画像生成を選んでください。")


def rewind_turn(rid, mid, cancelling):
    with database() as db:
        profile = room_record(db, rid)["profile"]
        messages = db.messages(rid)
        last = actionable_turn(db, rid, mid)
        if cancelling != (last["status"] == "pending"):
            raise Problem(409, "生成状態が変わりました。最新の会話を確認してください。")
        configs = {p["id"]: p.get("affinity") or {} for p in cast(profile)}
        image_turn = last["kind"] == "request"
        images = ["/images/" + mid + ".png"] if image_turn else []
        owned = []
        # Older replies without reply_to belong to the preceding request of their kind.
        owner = mid
        for row in messages[messages.index(last) + 1:]:
            if (row["kind"] in ("request", "image")) != image_turn:
                continue
            if row["role"] == "user":
                owner = row["id"]
            elif row["meta"].get("reply_to", owner) == mid:
                owned.append(row)
        for row in reversed(owned):
            meta = row["meta"]
            if row["kind"] == "image":
                images.append(meta.get("url"))
            if meta.get("affinity") and meta.get("speaker_id") in configs:
                restore_affinity(db, rid, last["seq"], meta, configs[meta["speaker_id"]])
        removed = {mid, *(row["id"] for row in owned)}
        db.rooms[rid]["messages"] = [m for m in messages if m["id"] not in removed]
        mark_unused_images(db, images)
        db.rooms[rid]["updated"] = now()
    if cancelling:
        generation.cancel(mid)
    if images:
        clean_deleted_images()


class ReplyWriter:
    def __init__(self, rid, mid, person, previous, reply_id, definitions, values, staged=None):
        self.rid, self.person = rid, person
        self.meta = {"speaker": person["name"], "speaker_id": person["id"], "reply_to": mid}
        self.reply_id = reply_id
        self.last_write = 0
        self.pending_text = ""
        self.completed = False
        self.staged = staged
        self.cfg = person.get("affinity") or {}
        self.tracks_affinity = bool(self.cfg and self.cfg["mode"] != "off")
        self.score = previous["score"] if previous else self.cfg.get("initial", 50)
        self.learned = deepcopy(previous["learned"]) if previous else {}
        self.existed = previous is not None
        self.registered = list(dict.fromkeys([*self.cfg.get("rules", {}), *list(self.learned)[-60:]]))
        self.judgment = None
        self.parameters = definitions
        self.values = values
        self.parameter_changes = {}

    def publish(self, text, status="streaming"):
        if status == "done":
            cleaned = clean_reply(text, self.person["name"])
            if not cleaned.strip():
                raise engine.ModelDecodeError("会話モデルの返信に本文がありません。もう一度お試しください。")
            self.completed = True
            if self.staged is not None:
                self.pending_text = ""
                self.staged.append((self, cleaned))
                return
            text = cleaned
        self.pending_text = text if status == "streaming" else ""
        if self.staged is not None:
            return
        current = time.monotonic()
        if status == "streaming":
            if self.reply_id and current - self.last_write < 0.12:
                return
            message = new_message("assistant", "text", text, status, self.meta, self.reply_id)
            if not _store.checkpoint_reply(self.rid, message):
                raise generation.Cancelled("この生成は終了しています。")
            self.reply_id = message["id"]
            self.last_write = current
            return
        with database() as db:
            require_pending(db, self.rid, self.meta["reply_to"])
            self.save(db, text, status)
        self.last_write = current

    def save(self, db, text, status="done"):
        if status == "done" and (self.judgment is not None or self.parameters):
            # A settings edit during generation takes effect on the next reply.
            profile = db.rooms[self.rid]["profile"]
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
                db.rooms[self.rid]["affinities"][self.person["id"]] = {
                    "score": self.judgment["score"], "learned": deepcopy(self.learned)}
                self.meta["affinity"] = self.judgment
        if self.reply_id is None:
            self.reply_id = insert_message(db, self.rid, "assistant", "text", text, status, self.meta)
        else:
            db.message(self.rid, self.reply_id).update(content=text, status=status, meta=deepcopy(self.meta))


def save_replies(db, anchor, plan, staged):
    if plan is not None:
        anchor["meta"].setdefault("group_speakers", plan)
    for writer, text in staged:
        writer.save(db, text)


def discard_live_replies(db, rid, mid, writers, interrupted):
    # Live mode may have checkpointed text and completed earlier speakers before
    # the provider rejected the response. Keep replies from prior attempts intact.
    configs = {p["id"]: p.get("affinity") or {} for p in cast(db.rooms[rid]["profile"])}
    rows = db.messages(rid)
    for writer in writers.values():
        if writer.reply_id is None:
            continue
        row = db.message(rid, writer.reply_id)
        speaker = writer.person["id"]
        if row["meta"].get("affinity") and speaker in configs:
            restore_affinity(db, rid, db.message(rid, mid)["seq"], row["meta"], configs[speaker])
        if speaker in interrupted:
            row.update(interrupted[speaker])
        else:
            rows.remove(row)


def write_turn(rid, mid, conf, profile, history, speakers, selection):
    retries = conf.get("chat_decode_retries")
    if retries is None:
        retries = settings.DEFAULT_CHAT_DECODE_RETRIES
    for attempt in range(retries + 1):
        generation.check()
        if attempt:
            with database() as db:
                require_pending(db, rid, mid)
                db.message(rid, mid)["meta"]["auto_retry"] = attempt
        try:
            return write_turn_attempt(rid, mid, conf, profile, history, speakers, selection,
                                      buffer_reply=retries > 0, retrying=attempt > 0)
        except engine.ModelDecodeError as exc:
            if attempt == retries:
                raise
            log = model_log.current.get()
            if log:
                log.section(f"返信の自動リトライ {attempt + 1}/{retries}", str(exc))


def write_turn_attempt(rid, mid, conf, profile, history, speakers, selection, *, buffer_reply, retrying):
    if not speakers:
        return None, []  # All planned replies were saved before the previous attempt stopped.
    with database(write=False) as db:
        previous = db.rooms[rid]["affinities"]
        definitions = profile.get("parameters", [])
        values = parameters.current(db, rid, definitions, [p["id"] for _, p in speakers])
        interrupted = {m["meta"].get("speaker_id"): m for m in db.messages(rid)
                       if m["status"] == "interrupted" and m["meta"].get("reply_to") == mid}

    staged = [] if buffer_reply else None
    plan = None

    def remember_plan(ids):
        nonlocal plan
        plan = ids

    writers = {number: ReplyWriter(rid, mid, person, previous.get(person["id"]),
                                   interrupted.get(person["id"], {}).get("id"), definitions,
                                   values.get(person["id"], {}), staged)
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
    except engine.EngineError as exc:
        # A genuine interruption may be resumed only if a speaker is still missing.
        # A rejected response must never look complete on a subsequent manual retry.
        partial = not plan or sum(w.completed for w in writers.values()) < len(plan)
        resumable = isinstance(exc, engine.ReplyInterrupted) or (
            not buffer_reply and isinstance(exc, engine.ModelDecodeError))
        if not retrying and partial and resumable:
            with database() as db:
                require_pending(db, rid, mid)
                save_replies(db, db.message(rid, mid), plan, staged or [])
                for writer in writers.values():
                    if writer.pending_text:
                        writer.save(db, writer.pending_text, "interrupted")
        elif not buffer_reply:
            with database() as db:
                require_pending(db, rid, mid)
                discard_live_replies(db, rid, mid, writers, interrupted)
        raise
    return plan, staged or []


def process(rid, mid, conf, profile, history, kind, content, size, speakers, selection, scene, directions, image_refs=()):
    log = None
    operation = "image" if kind == "request" else "chat"
    try:
        with generation.active(mid), model_log.operation(DATA, operation, conf, room=rid, message=mid) as log:
            with database(write=False) as db:
                require_pending(db, rid, mid)
                saved_prompt = db.message(rid, mid)["meta"].get("_image_prompt")
            image_meta = None
            if operation == "chat":
                plan, staged = write_turn(rid, mid, conf, profile, history, speakers, selection)
            else:
                description = "" if scene and content == SELECTED_SCENE_CAPTION else content
                if saved_prompt is not None:
                    image, prompt = engine.render_scene_image(conf, saved_prompt, size, image_refs, final_prompt=True)
                else:
                    image, prompt = engine.draw(conf, profile, history, description, size, scene=scene,
                                                directions=directions, references=image_refs)
                try:
                    references.validate_generated_png(image)
                except ValueError as exc:
                    raise engine.EngineError(str(exc)) from exc
                image_meta = {"url": "/images/" + mid + ".png", "reply_to": mid, "prompt": prompt,
                              "image_engine": conf["image_engine"], "references": image_refs, "size": size}
                if conf["image_engine"] == "anima" and conf["anima_lora_enabled"]:
                    image_meta.update(lora=conf["anima_lora"], lora_strength=conf["anima_strength"])
            with database() as db:
                require_pending(db, rid, mid)
                anchor = db.message(rid, mid)
                if operation == "chat":
                    save_replies(db, anchor, plan, staged)
                anchor["status"] = "done"
                # A speaker may have been removed since the failed attempt.
                db.rooms[rid]["messages"] = [m for m in db.messages(rid) if not (
                    m["status"] == "interrupted" and m["meta"].get("reply_to") == mid)]
                if image_meta:
                    replaced_id = anchor["meta"].get("replaces_image")
                    replaced = db.message(rid, replaced_id) if replaced_id else None
                    if replaced_id and not replaced:
                        raise engine.EngineError("元の画像はすでに削除されています。")
                    anchor["meta"].pop("_image_prompt", None)
                    if replaced:
                        parent = db.message(rid, replaced["meta"].get("reply_to"))
                        anchor["meta"]["_image_context"] = image_context(db, rid, profile, replaced, parent)
                    elif directions:
                        anchor["meta"]["_image_context"]["directions"] = anchor["meta"].pop("directions")
                    path = DATA / "images" / (mid + ".png")
                    tmp = path.with_suffix(".tmp")
                    try:
                        tmp.write_bytes(image)
                        tmp.replace(path)
                    finally:
                        tmp.unlink(missing_ok=True)
                    caption = anchor["meta"].get("scene_excerpt", content) if content == SELECTED_SCENE_CAPTION else content
                    insert_message(db, rid, "assistant", "image", caption, meta=image_meta)
                    if replaced:
                        rows = db.messages(rid)
                        rows.remove(replaced)
                        if parent and parent["kind"] == "request" and not any(
                                row["meta"].get("reply_to") == parent["id"] for row in rows):
                            rows.remove(parent)
                        rows[:] = [m for m in rows if not (
                            m["kind"] == "request" and m["status"] == "failed"
                            and m["meta"].get("replaces_image") == replaced_id)]
                        mark_unused_images(db, [replaced["meta"].get("url")])
                db.rooms[rid]["updated"] = now()
            if image_meta and replaced:
                clean_deleted_images()
    except generation.Cancelled:
        return
    except Exception as exc:
        if not isinstance(exc, engine.EngineError):
            logging.exception("Generation failed")
        detail = str(exc) if isinstance(exc, engine.EngineError) else "生成結果を保存できませんでした。サーバーのログを確認してください。"
        if log:
            detail += log.hint
        with database() as db:
            for m in db.messages(rid):
                if m["status"] == "streaming" and m["meta"].get("reply_to") == mid:
                    m["status"] = "interrupted"
            anchor = db.message(rid, mid)
            if anchor and anchor["status"] == "pending":
                anchor.update(status="failed", detail=detail)


def addressed_story_input(message, target, profile):
    if not target or target == "auto" or (not profile.get("companions") and target in ("lead", "all")):
        return message
    if target == "all":
        recipient = "全員"
    else:
        recipient = next((f"{p['name']}（人物番号{i}）" for i, p in enumerate(cast(profile), 1)
                          if p["id"] == target), "当時の登場人物（現在の話者候補外）")
    return f"【宛先】{recipient}\n{message}"


def named_turn(row, profile, *, for_story=False):
    message = row["content"]
    if for_story and row["role"] == "user":
        return "user", addressed_story_input(message, row["meta"].get("target"), profile)
    if row["role"] == "assistant":
        meta = row["meta"]
        opening = meta.get("narrator")
        ident = meta.get("speaker_id")
        speaker = meta.get("speaker") or ("物語の導入" if opening else "")
        if not speaker:
            speaker = next((p["name"] for p in cast(profile) if p["id"] == (ident or "lead")), FORMER_SPEAKER)
        message = clean_reply(message, speaker)
        player = profile.get("protagonist", {}).get("name")
        player_label = player + "（主人公）" if player else "主人公"
        if meta.get("protagonist"):
            return "assistant", (PLAYER_CUE if for_story else player_label + "：") + message
        if message and not for_story:
            sections = player_segments(message)
            if sections is None:
                message = speaker + "：" + message
            else:
                labels = {"speaker": speaker, "narrator": "ナレーション", "protagonist": player_label}
                message = "\n".join(labels[s["kind"]] + "：" + s["text"] for s in sections)
        elif message and opening and meta.get("speaker") and "*" not in message:
            message = "*" + message + "*"
        elif message and not opening and (profile.get("companions") or profile.get("parameters")
                                         or ident not in (None, "", "lead")):
            # A former companion keeps their own attribution even if only the lead remains.
            number = next((i for i, p in enumerate(cast(profile), 1)
                           if (ident and p["id"] == ident) or (not ident and p["name"] == speaker)), None)
            entry = {"speaker": number} if number else {"former_speaker": speaker}
            message = json.dumps([entry], ensure_ascii=False) + "\n" + message + "\n" + group_chat.END_REPLY
    return row["role"], message


def recent_history(db, rid, profile, before=None, *, for_story=False):
    # A visible reply can precede completion of its parent group turn.
    turns = []
    answered_users = set()
    for row in reversed(db.messages(rid)):
        if before is not None and row["seq"] >= before:
            continue
        answered = row["id"] in answered_users
        answered_users.discard(row["id"])
        if row["kind"] != "text":
            continue
        done = row["status"] == "done"
        if done and row["role"] == "assistant" and row["meta"].get("reply_to"):
            answered_users.add(row["meta"]["reply_to"])
        if done or answered:
            turn = named_turn(row, profile, for_story=for_story)
            if turn[1].strip():
                turns.append(turn)
    return turns[::-1]


def resolve_moss_refs(db, sources, characters=(), *, required=True):
    folder = DATA / "refs"
    names = {}
    for name, ident in characters:
        names.setdefault(ident, name)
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
            file = DATA / source.lstrip("/")
            if not any(m["meta"].get("url") == source for _, m in db.images()):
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


def scene_reference_person(rows, people):
    candidates = set()
    for row in rows:
        meta = row["meta"]
        if row["role"] == "user":
            ident = meta.get("target")
        elif meta.get("protagonist"):
            ident = "protagonist"
        elif meta.get("narrator"):
            continue
        else:
            ident = meta.get("speaker_id")
            if not ident:
                name = meta.get("speaker")
                matches = [p["id"] for p in people if p["name"] == name]
                if len(matches) == 1:
                    ident = matches[0]
                elif not name and len(people) == 1:
                    ident = "lead"
        if ident and ident not in ("auto", "all"):
            candidates.add(ident)
    if len(candidates) == 1:
        return candidates.pop()
    return "all" if candidates else None


def scene_references(db, profile, rows, body, image_engine):
    if "moss_references" in body and image_engine != "moss":
        raise Problem(409, "画像モデルが変更されました。画像生成画面を開き直してください。")
    if image_engine == "anima":
        return []
    people = cast(profile)
    names = {p["id"]: p["name"] for p in people}
    names["protagonist"] = profile.get("protagonist", {}).get("name") or "主人公"
    if "reference_person_id" in body:
        person = body["reference_person_id"]
        if not isinstance(person, str) or (person != "all" and person not in names):
            raise Problem(400, "このチャットに登録された参照人物を選んでください。")
    else:
        person = scene_reference_person(rows, people)
        if person in (None, "all") and body.get("target") in names:
            person = body["target"]
        elif person is None:
            person = "lead" if len(people) == 1 else "all"
    refs = engine.image_refs(profile, person_id=person)
    if image_engine == "moss" and body.get("moss_references") is not None:
        # Shared image hashes take the selected character's name. Other explicit sources
        # keep their own names even when they differ from the participant in the scene.
        return resolve_moss_refs(db, body["moss_references"], [*refs, *engine.image_refs(profile)])
    if not refs and person != "all":
        name = names.get(person, FORMER_SPEAKER)
        remedy = "参照元の画像を選んでください。" if image_engine == "moss" else "参照人物を選び直すか、人物設定に画像を登録してください。"
        raise Problem(400, f"「{name}」の参照画像がありません。" + remedy)
    if image_engine == "moss":
        return resolve_moss_refs(db, None, refs)
    if not refs:
        raise Problem(400, "画像を生成する前に、人物設定に参照画像を登録してください。")
    return refs


def image_context(db, rid, profile, image, parent):
    meta = parent["meta"] if parent else {}
    if "_image_context" in meta:
        return meta["_image_context"]
    # Older images lack a snapshot. Never let later messages change the scene.
    rows = [m for m in db.messages(rid) if m["kind"] == "text" and m["status"] == "done"
            and m["id"] in meta.get("scene_message_ids", [])]
    before = rows[-1]["seq"] + 1 if rows else (parent or image)["seq"]
    return {"history": recent_history(db, rid, profile, before),
            "scene": [named_turn(m, profile) for m in rows], "directions": meta.get("directions", "")}


def remake_image_prompt(rid, body):
    with database(write=False) as db:
        profile = room_record(db, rid)["profile"]
        image = db.message(rid, body.get("image"))
        if not image or image["kind"] != "image" or image["status"] != "done":
            raise Problem(400, "このチャットの生成画像を選んでください。")
        source = image["meta"]
        draft = body.get("prompt", source.get("prompt", ""))
        if not isinstance(draft, str):
            raise Problem(400, "画像プロンプトを確認してください。")
        parent = db.message(rid, source.get("reply_to"))
        meta = parent["meta"] if parent else {}
        context = image_context(db, rid, profile, image, parent)
        description = (parent or image)["content"]
        if description == SELECTED_SCENE_CAPTION:
            description = "" if context["scene"] else image["content"]
        conf = get_settings(db)
        conf["image_engine"] = source.get("image_engine", meta.get("image_engine", conf["image_engine"]))
        key = "moss_references" if conf["image_engine"] == "moss" else "references"
        refs = source.get("references", meta.get(key, []))
    with model_log.operation(DATA, "image-prompt", conf, room=rid) as log:
        try:
            return engine.scene_prompt(conf, profile, context["history"], description, context["scene"],
                                       context.get("directions", ""), refs, draft=draft)
        except engine.EngineError as exc:
            raise Problem(502, str(exc) + (log.hint if log else "")) from exc


def enqueue(rid, body):
    with database() as db:
        profile = room_record(db, rid)["profile"]
        messages = db.messages(rid)
        conf = get_settings(db)
        target = body.get("target", "auto")
        retry = body.get("retry")
        regenerate = body.get("regenerate")
        last = actionable_turn(db, rid, retry) if retry else None
        kind = "request" if regenerate else last["kind"] if last else body.get("kind")
        if kind != "request" and any(m["status"] == "pending" and m["kind"] != "request" for m in messages):
            raise Problem(409, "このチャットでは返信を生成中です。")
        before = None
        completed = []
        if regenerate:
            image = db.message(rid, regenerate) if isinstance(regenerate, str) else None
            if not image or image["kind"] != "image" or image["status"] != "done":
                raise Problem(400, "このチャットの生成画像を選んでください。")
            source = image["meta"]
            saved_prompt = source.get("prompt")
            if not isinstance(saved_prompt, str) or not saved_prompt.strip():
                raise Problem(409, "この画像の生成プロンプトが保存されていません。")
            prompt = body.get("prompt", saved_prompt)
            if not isinstance(prompt, str) or not prompt.strip():
                raise Problem(400, "画像プロンプトを入力してください。")
            original = db.message(rid, source.get("reply_to"))
            original = original if original and original["kind"] == "request" else None
            original_meta = original["meta"] if original else {}
            image_engine = source.get("image_engine", original_meta.get("image_engine", conf["image_engine"]))
            conf["image_engine"] = image_engine
            size = source.get("size", original_meta.get("size", "square"))
            scene_ids = original_meta.get("scene_message_ids", [])
            content = original["content"] if original else image["content"]
            key = "moss_references" if image_engine == "moss" else "references"
            meta = {key: source.get("references", original_meta.get(key, [])), "_image_prompt": prompt,
                    "image_engine": image_engine, "size": size, "target": "auto", "replaces_image": regenerate}
            if scene_ids:
                meta["scene_message_ids"] = scene_ids
            if "scene_excerpt" in original_meta:
                meta["scene_excerpt"] = original_meta["scene_excerpt"]
            mid = insert_message(db, rid, "user", kind, content, "pending", meta)
            meta = db.message(rid, mid)["meta"]
        elif retry:
            if last["status"] != "failed":
                raise Problem(409, "失敗したリクエストを選んでください。")
            mid, kind, content = last["id"], last["kind"], last["content"]
            meta = last["meta"]
            if "image_engine" in meta:
                conf["image_engine"] = meta["image_engine"]
            elif "moss_references" in meta:
                conf["image_engine"] = "moss"
            scene_ids = meta.get("scene_message_ids", [])
            size = meta.get("size", "square")
            target = meta.get("target", "all")
            if target not in ("auto", "all") and target not in [p["id"] for p in cast(profile)]:
                if kind in ("text", "continue"):
                    raise Problem(409, "前回指定した返答相手がこのチャットから外れています。宛先を選び直して送信してください。")
                target = "auto"
            before = last["seq"]
            completed = [m for m in messages if m["seq"] > before and m["status"] == "done"
                         and m["meta"].get("reply_to") == mid]
            last.update(status="pending", detail="")
            meta.pop("auto_retry", None)
            meta["retried"] = 1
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
            if kind != "request" and "reference_person_id" in body:
                raise Problem(400, "参照人物は画像生成で指定してください。")
            meta = {"size": size, "target": target}
            if kind == "request":
                directions = image_directions(body)
                if directions:
                    meta["directions"] = directions
            if scene_ids:
                meta["scene_message_ids"] = scene_ids
            mid = insert_message(db, rid, "user", kind, content, "pending", meta)
            meta = db.message(rid, mid)["meta"]
        replacement = meta.get("replaces_image")
        if replacement:
            if not db.message(rid, replacement):
                raise Problem(409, "元の画像はすでに削除されています。")
            if any(m["id"] != mid and m["status"] == "pending" and m["meta"].get("replaces_image") == replacement for m in messages):
                raise Problem(409, "この画像はすでに再生成中です。")
        scene = []
        rows = []
        saved_scene = meta.get("_image_context")
        if scene_ids and not saved_scene and "_image_prompt" not in meta:
            rows = [m for m in messages if m["kind"] == "text" and m["status"] == "done" and m["id"] in scene_ids]
            if len(rows) != len(scene_ids):
                raise Problem(400, "選んだ会話が見つかりません。場面を選び直してください。")
            scene = [named_turn(row, profile) for row in rows]
            # Include intervening turns and the final selected message in the chronological record.
            before = rows[-1]["seq"] + 1
            excerpt = " ".join(scene[-1][1].split())
            meta["scene_excerpt"] = excerpt[:80] + ("…" if len(excerpt) > 80 else "")
        image_refs = []
        if kind == "request":
            image_engine = conf["image_engine"]
            key = "moss_references" if image_engine == "moss" else "references"
            if key not in meta:
                meta[key] = scene_references(db, profile, rows, {} if retry else body, image_engine)
            image_refs = meta[key]
            meta["image_engine"] = image_engine
        for_story = kind in ("text", "continue")
        if "_image_prompt" in meta:
            history = []
        elif saved_scene:
            history, scene = saved_scene["history"], saved_scene["scene"]
        else:
            history = recent_history(db, rid, profile, before, for_story=for_story)
            if kind == "request":
                meta["_image_context"] = {"history": history, "scene": scene}
        if for_story:
            history.append(("user", addressed_story_input(CONTINUE_SCENE if kind == "continue" else content, target, profile)))
            history.extend(named_turn(row, profile, for_story=True) for row in completed)
        finished_ids = {row["meta"]["speaker_id"] for row in completed}
        planned = meta.get("group_speakers")
        speakers = [(number, p) for number, p in enumerate(cast(profile), 1)
                    if p["id"] not in finished_ids and target in ("auto", "all", p["id"])
                    and (planned is None or p["id"] in planned)]
        selection = "auto" if target == "auto" else "all"
        if planned is not None:
            speakers.sort(key=lambda item: planned.index(item[1]["id"]))
            selection = "resume"
        db.rooms[rid]["updated"] = now()
    args = (rid, mid, conf, profile, history, kind, content, size, speakers, selection, scene,
            meta.get("directions", ""), image_refs)
    threading.Thread(target=process, args=args, daemon=True).start()
    return {"id": mid}


LAN_NETWORKS = tuple(ipaddress.IPv4Network(block) for block in
                     ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16"))
HOSTNAME = socket.gethostname().lower().rstrip(".")


def lan_address(address):
    ip = ipaddress.IPv4Address(address)
    return any(ip in network for network in LAN_NETWORKS)


def lan_urls(port):
    if sys.platform.startswith("linux"):
        import fcntl
        import struct
        addresses = set()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            for _, name in socket.if_nameindex():
                try:
                    info = fcntl.ioctl(sock, 0x8915, struct.pack("256s", os.fsencode(name)))
                    addresses.add(socket.inet_ntoa(info[20:24]))
                except OSError:
                    continue
    else:
        addresses = {entry[4][0] for entry in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)}
    return [f"http://{address}:{port}/" for address in sorted(addresses) if lan_address(address)]


def lock_data_file(handle):
    if os.name == "nt":
        import msvcrt
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)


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
            with database(write=False) as db:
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
            with database(write=False) as db:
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
            with database(write=False) as db:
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
            saving = self.command == "PUT" and path == "/api/settings"
            with database(write=saving) as db:
                current = get_settings(db)
                if write:
                    try:
                        conf = settings.update(current, body)
                    except ValueError as exc:
                        raise Problem(400, str(exc)) from exc
                    if saving:
                        db.preferences = conf
            if not write and path == "/api/status":
                return self.send(200, {**engine.connection_status(current), "provider": current["provider"]})
            if path == "/api/settings" and (not write or saving):
                return self.send(200, settings.public(conf if saving else current))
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
            with database(write=False) as db:
                conf = get_settings(db)
            with model_log.operation(DATA, "profile", conf) as log:
                try:
                    draft = profile_import.classify(conf, source, PERSONAL, FIELDS, mode=mode)
                except (engine.EngineError, ValueError) as exc:
                    raise Problem(502 if isinstance(exc, engine.EngineError) else 400,
                                  str(exc) + (log.hint if log else "")) from exc
            return self.send(200, {"profile": draft})
        if path == "/api/rooms":
            if self.command == "POST":
                p = profile_from(body.get("profile"))
                with database() as db:
                    rid = create_room(db, p, "stars", body.get("room_name", ""))
                return self.send(200, {"id": rid})
            if not write:
                with database(write=False) as db:
                    ids = sorted(reversed(db.rooms), key=lambda rid: db.rooms[rid]["updated"], reverse=True)
                    return self.send(200, [room_record(db, rid) for rid in ids])
        progress = re.fullmatch(r"/api/rooms/([0-9a-f]{32})/progress/([0-9a-f]{32})", path)
        if progress and not write:
            with database(write=False) as db:
                return self.send(200, entries(db, *progress.groups()))
        m = re.fullmatch(r"/api/rooms/([0-9a-f]{32})(/messages|/image-prompt|/suggestions|/fork|/cancel|/undo)?", path)
        if m:
            rid, suffix = m.groups()
            if self.command == "POST" and suffix == "/image-prompt":
                return self.send(200, {"prompt": remake_image_prompt(rid, body)})
            if self.command == "POST" and suffix in ("/cancel", "/undo"):
                rewind_turn(rid, body.get("message"), suffix == "/cancel")
                return self.send(200, {"id": rid})
            if self.command == "POST" and suffix == "/fork":
                with database() as db:
                    fork = fork_room(db, rid, body.get("fork_id", uuid.uuid4().hex))
                return self.send(200, fork)
            if not suffix and self.command == "DELETE":
                delete_room(rid)
                return self.send(200, {"id": rid})
            if self.command == "POST" and suffix == "/suggestions":
                directions = body.get("directions", "")
                if not isinstance(directions, str) or len(directions.strip()) > 4000:
                    raise Problem(400, "返信候補の方向性は4000文字以内で入力してください。")
                with database(write=False) as db:
                    profile = room_record(db, rid)["profile"]
                    conf = get_settings(db)
                    history = recent_history(db, rid, profile)
                names = {p["id"]: p["name"] for p in cast(profile)}
                target = body.get("target", "auto")
                if target not in ("auto", "all") and target not in names:
                    raise Problem(400, "宛先を選んでください。")
                addressee = names.get(target, "会話の流れで選ぶ" if target == "auto" else "全員")
                with model_log.operation(DATA, "suggestions", conf, room=rid) as log:
                    try:
                        ideas = engine.suggestions(conf, profile, history, addressee, directions=directions.strip())
                    except engine.EngineError as exc:
                        raise Problem(502, str(exc) + (log.hint if log else "")) from exc
                return self.send(200, {"suggestions": ideas})
            if self.command == "POST" and suffix == "/messages":
                return self.send(202, enqueue(rid, body))
            if not suffix and not write:
                with database(write=False) as db:
                    return self.send(200, {**room_record(db, rid), "messages": entries(db, rid)})
            if not suffix and self.command == "PUT":
                with database() as db:
                    update_room(db, rid, body)
                return self.send(200, {"id": rid})
        if path == "/api/gallery" and not write:
            with database(write=False) as db:
                rows = sorted(db.images(), key=lambda item: item[1]["seq"], reverse=True)
                return self.send(200, [{"caption": m["content"], "name": db.rooms[rid]["profile"]["name"],
                                        "room": rid, "created": m["created"], **m["meta"]} for rid, m in rows])
        if not write:
            if re.fullmatch(r"/refs/[0-9a-f]{64}\.png", path):
                file = DATA / path.lstrip("/")
            elif re.fullmatch(r"/images/[0-9a-f]{32}\.png", path):
                file = DATA / path.lstrip("/")
                with database(write=False) as db:
                    if file.name in db.deleted_images:
                        raise Problem(404, "画像が見つかりません。")
            else:
                file = (STATIC / ("index.html" if path == "/" else path.lstrip("/"))).resolve()
                if not file.is_relative_to(STATIC):
                    raise Problem(404, "見つかりません。")
            if file.is_file():
                return self.send(200, file.read_bytes(), mimetypes.guess_type(file.name)[0] or "application/octet-stream")
        raise Problem(404, "見つかりません。")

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
        with (DATA / "app.lock").open("a+b") as lock:
            try:
                lock_data_file(lock)
            except OSError as exc:
                sys.exit(f"保存先をロックできません。この保存先で Lunaria がすでに起動しているか、"
                         f"フォルダーのアクセス権を確認してください。({exc})")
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
                    print("LAN 用の IPv4 アドレスは、この PC のネットワーク設定で確認できます。", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass


if __name__ == "__main__":
    main()
