"""Build an editable room draft from existing notes or a story idea."""
import json
import re

import engine
import affinity
import parameters
from persona import MAX_CHAT_PARTNERS, NARRATOR_LABELS, PLAYER_RULE, STORY_LENGTH_RULE, opening_labels, protagonist_profile


MAX_SOURCE_CHARS = 64000
SCHEMA = """次の形式の JSON オブジェクトだけを日本語で返してください。
{"protagonist":{"name":"","role":"","basics":"","personality":"","style":"","appearance":""},"characters":[{"name":"","role":"","basics":"","personality":"","style":"","relationship":"","appearance":"","greeting":"","affinity":{"initial":50,"rules":{}}}],"other_characters":[],"title":"","location":"","world":"","scenario":"","memory":"","introduction":"","parameters":[]}
protagonist はユーザーが演じる主人公です。「私」「僕」「あなた」の設定はこちらに入れます。characters には会話相手だけを1〜%d人入れ、主人公を人数に数えません。relationship は各会話相手から見た主人公との関係です。
affinity.rules は、ユーザーが行動に必要な最低好感度を明示した場合だけ記入します。例：「秘密を打ち明けるには好感度70以上」なら {"秘密を打ち明ける":70}。値は0〜100の整数で、好感度の増減量はここには含めません。出会いの場面だけが指定された場合など、最低好感度の指定がなければ必ず {} を返してください。""" % MAX_CHAT_PARTNERS

INSTRUCTIONS = """あなたは日本語のキャラクター設定資料を整理する編集者です。""" + SCHEMA + """
資料で好感度以外に追跡したい数値が指定されている場合だけ、parameters に {"name":"警戒心","meaning":"相手にどれほど身構えているか","initial":40} の形式で記入します。意味は資料に沿って簡潔に書き、共通の初期値は指定された0〜100の整数、指定がなければ50です。
人数の指定やプロフィール見出しがなくても、話しかける・一緒に何かをする等の描写から、会話に参加する人物を一人ずつ識別してください。資料で会話相手として紹介された人物も全員数え、上限以内なら全員を characters にまとめます。会話の中心となる相手から順に並べます。名前のない会話相手は「幼馴染の部長」など資料中の呼び名を使います。同一人物の名前と愛称はまとめます。ユーザー自身、回想にしか出ない人、背景の観客や部員は数えません。上限を超える場合は、ユーザーとのやり取りが中心の人物を上限まで選び、選外の候補名は other_characters という文字列配列に返してください。
name は名前、role は肩書き・所属、basics は年齢・学年・身長などのプロフィール。personality は性格、style は話し方、relationship はユーザーとの関係、appearance は体格・髪・目・衣装・小物。数値・固有名詞・色を残し、人物を取り違えずに振り分けます。greeting は独立した「最初の台詞」が明記された場合だけ原文を転記します。
affinity.initial はその人物のユーザーへの初期好感度（0〜100の整数）。明示値を優先し、なければその人の関係と性格から個別に見積もり、材料がなければ50。affinity.rules には明記された行動名と最低好感度の対応だけを入れます。
location は施設やその中での位置、world は時期・世界観・情景、scenario は開始時の状況や誰から誰に働きかけるか、memory はその他の固定事項。title は資料にタイトルがある場合だけ。名前・肩書き・タイトルは各80文字まで。他の設定項目は各2000文字までです。
introduction は会話の最初に一度だけ表示する物語本文。具体的な導入があれば段落、視点、台詞、*地の文* を含めて原文をそのまま転記します。空欄や「導入文章を記載」のような記入例なら、舞台・関係・シチュエーションに沿う日本語の導入を書きます。ユーザーが応じられるところで止め、導入の台詞を greeting に重複させません。導入以外の欄で資料にない事実を創作せず、不明な欄は空文字にします。"""

ROOM_FIELDS = ("title", "location", "world", "scenario", "memory", "introduction")

GENERATE = """あなたは対話小説の企画者です。短いアイデアを、すぐ遊べるチャット設定に仕上げてください。""" + SCHEMA + """
入力された名前・立場・人数・関係・時代・雰囲気・禁止事項や、未設定にしてほしい項目を尊重し、足りない要素を矛盾なく創作します。入力がない場合はジャンルと舞台から自由に一案を考えます。質問や候補の列挙はせず、一つの設定を完成させます。
主人公にはその場にいる理由を、会話相手には名前、性格、声の特徴、主人公との関係、今話したいことを持たせます。会話相手の名前や人数が指定されていれば入力に合わせ、すべておまかせなら場面に必要な1〜3人にします。
title は舞台のタイトル、location は場所、world は時代と世界観、scenario は二人以上が出会い会話が始まる具体的な状況です。
introduction に日本語で導入を書きます。地の文は * で囲み、主人公が自分で返答や行動を選べるところで止めます。greeting と導入で台詞を重ねません。
affinity.initial は各会話相手の初期好感度（整数0〜100）です。任意パラメータの指定があれば parameters に {"name":"緊張","meaning":"人前で身構える程度","initial":50} の形式で含めます。"""


def needs_opening(text):
    label = text.strip(" \t\r\n.。・…⋯（）()[]【】")
    return not label or re.fullmatch(r"未(?:定|入力|記入)|(?:ここに)?(?:導入(?:文章|文)?|本文)を?"
                                     r"(?:記載|記入|入力|書く)(?:してください)?", label) is not None


def written_opening(source, names=()):
    """Preserve the original prose of a labelled introduction, including line breaks."""
    lines = source.splitlines()
    speakers = {*opening_labels(names), *NARRATOR_LABELS}
    for i, line in enumerate(lines):
        heading = re.fullmatch(r"\s*(?:#{1,6}\s*)?(?:\*\*)?【?(?:導入(?:文章|文)?|プロローグ)】?(?:\*\*)?"
                               r"[ \t]*(?:[：:](?:\*\*)?[ \t]*(.*))?", line)
        if not heading:
            continue
        body = [heading[1] or ""]
        for line in lines[i + 1:]:
            label = line.strip().lstrip("#").strip().rstrip("：:").strip("*【】 \t")
            if label not in speakers and (re.fullmatch(r"\s*(?:#{1,6}\s+.+|\*\*[^*]+\*\*|【[^】]+】)\s*", line) or label in {
                "基本プロフィール", "人物設定", "主人公", "主人公設定", "性格", "外見", "舞台設定", "世界観", "シチュエーション", "最初の台詞", "固定メモ"
            }):
                break
            body.append(line)
        text = "\n".join(body).strip()
        if not needs_opening(text):
            return text
    return ""


def draft_fields(data, keys, limits, path):
    if not isinstance(data, dict):
        raise ValueError(f"{path} をオブジェクトにしてください。")
    values = {k: data.get(k, "") for k in keys}
    for k, v in values.items():
        if not isinstance(v, str) or len(v) > limits[k]:
            raise ValueError(f"{path}.{k} を{limits[k]}文字以内の文字列にしてください。")
    return {k: v.strip() for k, v in values.items()}


def draft_affinity(person, index, issues):
    raw = person.get("affinity", {})
    path = f"characters[{index}].affinity"
    try:
        return affinity.config(raw)
    except ValueError as exc:
        if not isinstance(raw, dict):
            raise ValueError(f"{path} をオブジェクトにしてください。") from exc
    # Validate the non-rule fields separately. Only optional action rules can be omitted in a draft.
    try:
        cfg = affinity.config({**raw, "rules": {}})
    except ValueError as exc:
        raise ValueError(f"{path} の initial は0〜100の整数、mode は auto・fixed・off のいずれかです。") from exc
    rules = raw.get("rules")
    if isinstance(rules, dict):
        for action, minimum in rules.items():
            if len(cfg["rules"]) == 20:
                break
            try:
                affinity.add_rule(cfg["rules"], action, minimum)
            except ValueError:
                continue
    issues.append((path + ".rules", person.get("name") or f"会話相手{index + 1}"))
    return cfg


def classify(conf, source, personal_fields, limits, *, mode="classify"):
    opening = written_opening(source)
    if len(opening) > limits["introduction"]:
        raise ValueError("導入文は6000文字以内で入力してください。")
    generating = mode == "generate"
    instruction = GENERATE if generating else INSTRUCTIONS
    if opening:
        instruction += "\n導入の本文はアプリ側で原文を転記します。introduction は空文字にしてください。"
    else:
        instruction += ("\n導入を新しく書く場合の introduction 欄の書式：\n" + STORY_LENGTH_RULE + "\n" + PLAYER_RULE +
                        "\n会話相手の台詞は人物名を独立した行に書き、その次の段落に置きます。台詞のあとの地の文は空行で区切ります。")
    turns = [("system", instruction), ("user", source if source.strip() else "設定をすべておまかせで一案作ってください。")]
    fallback = None
    for attempt in range(2):
        try:
            raw = engine.generate_text(conf, turns, purpose="profile")
        except engine.EngineError:
            if fallback is not None:
                return fallback
            raise
        fenced = re.fullmatch(r"\s*\x60{3}(?:json)?\s*(.*?)\s*\x60{3}\s*", raw, re.I | re.S)
        try:
            result = json.loads(fenced[1] if fenced else raw)
            if not isinstance(result, dict):
                raise ValueError("設定全体を1つの JSON オブジェクトにしてください。")
            people = result.get("characters")
            if not isinstance(people, list) or not people:
                raise ValueError("characters に会話相手を配列で入れてください。")
            others = result.get("other_characters", [])
            if not isinstance(others, list) or any(not isinstance(name, str) for name in others):
                raise ValueError("other_characters は名前の配列、該当者がいなければ [] にしてください。")
            others = [*others, *(p["name"] for p in people[MAX_CHAT_PARTNERS:] if isinstance(p, dict) and isinstance(p.get("name"), str))]
            members = [draft_fields(person, personal_fields, limits, f"characters[{i}]")
                       for i, person in enumerate(people[:MAX_CHAT_PARTNERS])]
            if any(not any(member.values()) for member in members):
                raise ValueError("characters の各人物に名前か説明を入れてください。")
            rule_issues = []
            for i, member in enumerate(members):
                member["affinity"] = draft_affinity(people[i], i, rule_issues)
                member["affinity"]["mode"] = "auto"
            original = written_opening(source, [member["name"] for member in members])
            if original:
                result["introduction"] = original
            room = draft_fields(result, ROOM_FIELDS, limits, "設定")
            room["protagonist"] = protagonist_profile(result.get("protagonist", {}))
            room["parameters"] = parameters.definitions(result.get("parameters", []))
            if needs_opening(room["introduction"]):
                raise ValueError("introduction に導入の本文を入れてください。")
            if generating:
                if "protagonist" not in result or (not source.strip() and not room["protagonist"]):
                    raise ValueError("protagonist に主人公の設定を入れてください。")
                if not all(p["name"] for p in members) or not room["scenario"] or not (room["location"] or room["world"]):
                    raise ValueError("characters の各 name、scenario、および location または world を記入してください。")
            selected = {p["name"] for p in members}
            omitted = dict.fromkeys(name.strip() for name in others if name.strip() and name.strip() not in selected)
            draft = {**members[0], **room, "companions": members[1:], "other_characters": list(omitted)}
            if not rule_issues:
                return draft
            if generating and fallback is None:
                fallback = {**draft, "rule_warnings": [name for _, name in rule_issues]}
            fields = "、".join(path for path, _ in rule_issues)
            raise ValueError(f"{fields} の形式を確認してください。"
                             "行動名と最低好感度（0〜100の整数）を対応させ、入力に指定がなければ {} にしてください。")
        except ValueError as exc:
            detail = (f"JSON の{exc.lineno}行{exc.colno}列目の構文を確認してください。"
                      if isinstance(exc, json.JSONDecodeError) else str(exc))
            if attempt:
                if fallback is not None:
                    return fallback
                label = "生成した設定" if generating else "分類結果"
                raise engine.EngineError(f"{label}を読み取れませんでした。{detail}") from exc
            if len(raw) <= 16000:
                turns.append(("assistant", raw))
            turns.append(("user", f"前の設定に修正が必要です。{detail}\n元の入力と正しい項目を保ち、修正後の設定全体を有効なJSONで返してください。"))
