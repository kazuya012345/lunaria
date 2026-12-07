"""Room-defined character parameters. Completed replies are the source of their values."""
import json
import re
import uuid


def definitions(items):
    if not isinstance(items, list) or len(items) > 12:
        raise ValueError("会話パラメータは12件まで設定できます。")
    result, names, ids = [], set(), set()
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("会話パラメータの設定を確認してください。")
        name, meaning, initial = item.get("name"), item.get("meaning"), item.get("initial")
        ident = item.get("id", uuid.uuid4().hex)
        if not isinstance(ident, str) or not re.fullmatch(r"[a-f0-9]{32}", ident) or ident in ids:
            raise ValueError("会話パラメータの識別子が無効です。")
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 40 or name.strip() in names:
            raise ValueError("各パラメータに重複しない名前を40文字以内で入力してください。")
        if not isinstance(meaning, str) or not 1 <= len(meaning.strip()) <= 500:
            raise ValueError("パラメータの意味を1〜500文字で入力してください。")
        if type(initial) is not int or not 0 <= initial <= 100:
            raise ValueError("パラメータの初期値は0〜100の整数で入力してください。")
        result.append({"id": ident, "name": name.strip(), "meaning": meaning.strip(), "initial": initial})
        names.add(name.strip())
        ids.add(ident)
    return result


def current(db, room, definitions, speakers):
    if not definitions:
        return {}
    values = {s: {p["id"]: p["initial"] for p in definitions} for s in speakers}
    missing = {(s, key) for s, params in values.items() for key in params}
    rows = db.execute("""SELECT json_extract(meta,'$.speaker_id'),json_extract(meta,'$.parameters')
                         FROM messages WHERE room=? AND status='done' AND json_type(meta,'$.parameters')='object'
                         ORDER BY seq DESC""", (room,))
    for speaker, changes in rows:
        for key, change in json.loads(changes).items():
            if (speaker, key) in missing:
                values[speaker][key] = change["value"]
                missing.remove((speaker, key))
        if not missing:
            break
    return values


def evaluate(definitions, current, proposed):
    changes = {}
    if not isinstance(proposed, dict):
        return changes
    for p in definitions:
        item = proposed.get(p["name"])
        if not isinstance(item, dict):
            continue
        value, reason = item.get("value"), item.get("reason")
        before = current[p["id"]]
        if type(value) is int and 0 <= value <= 100 and value != before and isinstance(reason, str) and reason.strip():
            changes[p["id"]] = {"name": p["name"], "before": before, "value": value, "reason": reason.strip()[:200]}
    return changes
