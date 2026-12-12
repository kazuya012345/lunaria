"""Read one model response as an ordered set of individually attributed replies."""
import json
import re

import affinity
import engine
import model_log
import parameters
from persona import NARRATOR_LABELS, PLAYER_CUE, clean_reply, reply_parts, without_speaker_label


END_REPLY = "[/reply]"
END_TURN = "[/turn]"
NAME_LABEL = re.compile(r"^([^：:「」『』*\[\]`\r\n]{1,80})[：:]")
# Unquoted prose may begin like a name. Wait for a boundary before publishing that prefix.
POSSIBLE_NAME = re.compile(r"[^：:「」『』【】*\[\]`。！？!?、，,\r\n]{1,80}")
WRAPPED_LABEL = re.compile(r"^(?:【([^【】\n]{1,80})】|\*\*([^*\n]{1,80})\*\*)[ \t　]*(?:[：:][ \t　]*|(?=[「『]|$))")
CLOSED_SPEECH = re.compile(r"(?:「[^「」\r\n]+」|『[^『』\r\n]+』)")
FORMAT = """【複数人での一回の応答】
全員の設定と直前の発言を読み、一つの場面として発言順を決めてください。同じ話者は一度までです。各本文はその話者の視点から書き、前の人の台詞や地の文を繰り返さずに場面を続けます。
今回の出力は一人だけが返事をする場合も、必ず [ から始めます。話者は先頭のJSONで指定し、JSONの後には小説本文と区切りだけを書きます。
物語の最初に主人公が話す場合も、まず会話相手だけのJSONを出し、次の行に 【主人公】「台詞」 と書いてから相手の反応に続けます。主人公には話者番号・好感度判定・専用の [/reply] はありません。
最初の1行に、実際に返事をする順のJSON配列を書きます。各要素の speaker は人物番号（整数）です。好感度が有効な話者には delta、reason、actions も記入します。続く行に、その順で一人分ずつ本文を書き、各本文の直後に独立した行で [/reply] と書きます。最後の人にも必要です。先頭のJSONと [/reply] は本文の行数に含めません。名前の見出し、コードフェンス、解説は付けません。
"""


class GroupStream:
    def __init__(self, writers, selection, on_plan, cast):
        self.writers = writers
        self.selection = selection
        self.on_plan = on_plan
        self.order = None
        self.index = 0
        self.offset = 0
        self.tail = ""
        self.lines = []
        self.plan_lines = []
        self.plan_fenced = False
        self.leading = []
        self.player_plan = None
        self.finish_reason = None
        self.named = False
        self.single_partner = len(writers) == 1
        self.speaker_numbers = {}
        self.cast_names = [person["name"] for person in cast]
        for number, name in enumerate(self.cast_names, 1):
            self.speaker_numbers[name] = None if name in self.speaker_numbers else number
        player = cast[0].get("protagonist", {}).get("name")
        self.player_names = {"主人公", "ユーザー", "user", "player", "protagonist"}
        if player:
            self.player_names.update((player, player + "（主人公）"))
        self.player_names.difference_update(self.speaker_numbers, NARRATOR_LABELS)

    def record_finish(self, reason):
        self.finish_reason = reason

    def speaker_number(self, item):
        value = item.get("speaker") if isinstance(item, dict) else None
        if type(value) is int:
            return value
        if isinstance(value, str):
            value = value.strip()
            if value in self.player_names or value == PLAYER_CUE:
                return 0
            if re.fullmatch(r"[0-9０-９]{1,2}", value):
                return int(value)
            return self.speaker_numbers.get(value)
        return None

    def player_line(self, line):
        clean = line.strip()
        if clean.startswith(PLAYER_CUE):
            return PLAYER_CUE + clean[len(PLAYER_CUE):].lstrip(" \t　：:")
        label = NAME_LABEL.match(clean)
        if label and label[1].strip() in self.player_names:
            return PLAYER_CUE + clean[label.end():].strip()
        return None

    def normalize_heading(self, line, *, partial=False):
        clean = line.strip()
        if not clean.startswith(("【", "**")) or clean.startswith(PLAYER_CUE):
            return line
        match = WRAPPED_LABEL.match(clean)
        if match:
            return (match[1] or match[2]) + "：" + clean[match.end():]
        closing = "】" if clean.startswith("【") else "**"
        if partial and closing not in clean[len(closing):]:
            return ""
        return line

    def body_heading(self, text):
        label = NAME_LABEL.match(text)
        if not label:
            return None
        name = label[1].strip()
        if name in self.speaker_numbers:
            return label
        # An unquoted time such as 12:30 can occur at the start of a line.
        rest = text[label.end():]
        if name[-1:].isdigit() and (not rest or rest[0].isdigit()):
            return None
        return label if POSSIBLE_NAME.fullmatch(name) else None

    def check_nested_heading(self, body):
        if self.body_heading(self.normalize_heading(body)):
            raise engine.ModelDecodeError("同じ行に複数の話者名があります。返信を再試行してください。")

    def read_plan(self, plan, *, named=False):
        if not isinstance(plan, list) or not plan:
            raise engine.ModelDecodeError("話者一覧に返事をする会話相手がいません。")
        order = [self.speaker_number(item) for item in plan]
        for number in order:
            if number not in self.writers:
                allowed = "、".join(writer.person["name"] for writer in self.writers.values())
                if number is not None and 1 <= number <= len(self.cast_names):
                    raise engine.ModelDecodeError(f"今回返信できるのは「{allowed}」です。モデルが宛先外の「{self.cast_names[number - 1]}」を"
                                             "話者に指定しました。返信を再試行してください。")
                raise engine.ModelDecodeError(f"モデルの話者一覧に人物を特定できない指定があります。今回返信できるのは「{allowed}」です。"
                                         "返信を再試行してください。")
        if len(set(order)) != len(order):
            raise engine.ModelDecodeError("話者一覧に同じ会話相手が複数回含まれています。")
        if self.selection != "auto" and set(order) != set(self.writers):
            raise engine.ModelDecodeError("話者一覧に指定した会話相手がそろっていません。")
        if self.selection == "resume" and order != list(self.writers):
            raise engine.ModelDecodeError("話者一覧の順番が再試行する返信の順番と一致しません。")
        for item, number in zip(plan, order):
            writer = self.writers[number]
            if writer.tracks_affinity:
                try:
                    writer.judgment = affinity.evaluate(item, writer.cfg, writer.score, writer.learned, writer.registered)
                except ValueError as exc:
                    reason = "返信に好感度と行動の判定がなかったため据え置き" if named else f"{exc} 今回の好感度は据え置きます。"
                    writer.judgment = {"before": writer.score, "score": writer.score, "actions": {},
                                       "unavailable": True, "reason": reason}
            if writer.parameters:
                writer.parameter_changes = parameters.evaluate(writer.parameters, writer.values, item.get("parameters"))
        self.on_plan([self.writers[number].person["id"] for number in order])
        self.order = order

    def body_line(self, line, *, partial=False):
        """Check explicit attribution before a planned reply reaches its writer."""
        clean = line.strip()
        if partial and (POSSIBLE_NAME.fullmatch(clean) or PLAYER_CUE.startswith(clean)):
            return ""
        player = self.player_line(line)
        label = self.body_heading(clean)
        if player is not None:
            body = player.removeprefix(PLAYER_CUE).lstrip()
        elif label:
            name = label[1].strip()
            number = self.order[self.index]
            if name in NARRATOR_LABELS and name not in self.speaker_numbers:
                body = clean[label.end():].lstrip()
            elif self.speaker_numbers.get(name) == number:
                body = without_speaker_label(clean, name).lstrip()
            else:
                expected = self.writers[number].person["name"]
                raise engine.ModelDecodeError(f"「{expected}」の返信に別の話者名が含まれています。返信を再試行してください。")
        else:
            return line
        self.check_nested_heading(body)
        return player if player is not None else line

    def line(self, line):
        if self.named:
            return  # Validate all labels together once the provider confirms completion.
        line = self.normalize_heading(line)
        clean = line.strip()
        if self.player_plan is not None:
            if self.plan_fenced and clean == "```":
                self.plan_fenced = False
            else:
                self.lines.append(line)
            return
        if self.order is None:
            if not clean:
                return
            if not self.plan_lines and clean in ("```", "```json"):
                self.plan_fenced = True
                return
            if not self.plan_lines and not clean.startswith("["):
                player = self.player_line(line)
                if player is not None:
                    self.leading.append(player)
                    return
                if self.leading and clean.startswith("*") and clean.endswith("*"):
                    self.leading.append(clean)
                    return
                label = NAME_LABEL.match(clean)
                if not self.plan_fenced and label and (self.speaker_numbers.get(label[1].strip()) in self.writers
                                                       or label[1].strip() in NARRATOR_LABELS):
                    self.named = True
                    return
                if not self.plan_fenced and (self.leading or self.single_partner and clean.startswith(("「", "『", "*"))):
                    self.named = True
                    return
                raise engine.ModelDecodeError("会話モデルの応答に話者一覧がありません。")
            self.plan_lines.append(clean)
            if clean.endswith("]"):
                try:
                    plan = json.loads("\n".join(self.plan_lines))
                except json.JSONDecodeError:
                    return  # A pretty-printed inner actions array can also end a line.
                self.plan_lines.clear()
                if isinstance(plan, list):
                    plan = [item if isinstance(item, dict) else {"speaker": item} for item in plan]
                    if any(self.speaker_number(item) == 0 for item in plan):
                        # Distinguish inline player speech from a separate body once the delimiters are known.
                        self.player_plan = plan
                        return
                self.read_plan(plan)
                self.lines.extend(self.leading)
        elif self.plan_fenced and clean == "```":
            self.plan_fenced = False
        elif self.index == len(self.order):
            if clean and clean != "```":
                raise engine.ModelDecodeError("話者一覧より多くの返信が返されました。")
        elif clean == END_REPLY:
            text = "\n".join(self.lines).strip()
            if not text:
                raise engine.ModelDecodeError("会話モデルから空の返信が返されました。")
            self.writers[self.order[self.index]].publish(text, "done")
            self.index += 1
            self.lines.clear()
        else:
            if clean:
                self.plan_fenced = False
            self.lines.append(self.body_line(line.rstrip("\r")))

    def feed(self, cumulative):
        if self.named:
            return
        lines = (self.tail + cumulative[self.offset:]).split("\n")
        self.offset = len(cumulative)
        self.tail = lines.pop()
        for line in lines:
            self.line(line)
        if self.order and self.index < len(self.order):
            # A delimiter can cross several tokens. Keep its prefix out of the story.
            tail = "" if END_REPLY.startswith(self.tail.strip()) else self.tail
            if self.plan_fenced and "```".startswith(tail.strip()):
                tail = ""
            tail = self.normalize_heading(tail, partial=True)
            text = "\n".join([*self.lines, self.body_line(tail, partial=True)]).strip()
            if text:
                self.writers[self.order[self.index]].publish(text)

    def check_player_plan_block(self, block, number, *, folded_partners=0):
        """Check explicit labels before any writer can commit a reply or a score."""
        named_speech = quoted_speech = has_player = False
        for line in block.splitlines():
            line = line.strip()
            player = self.player_line(line)
            if player is not None:
                self.check_nested_heading(player.removeprefix(PLAYER_CUE).lstrip())
                has_player = True
                continue
            label = NAME_LABEL.match(line)
            if label:
                name = label[1].strip()
                if name in NARRATOR_LABELS and name not in self.speaker_numbers:
                    self.check_nested_heading(line[label.end():].lstrip())
                    continue
                if self.speaker_numbers.get(name) != number:
                    raise engine.ModelDecodeError("話者一覧と本文の話者名が一致しません。")
                labeled_text = without_speaker_label(line, name).strip()
                self.check_nested_heading(labeled_text)
                if labeled_text:
                    named_speech = True
            elif CLOSED_SPEECH.fullmatch(line):
                quoted_speech = True
        if number and (folded_partners or has_player) and not (named_speech or quoted_speech):
            raise engine.ModelDecodeError("主人公に応じる会話相手の本文がありません。")
        if has_player and folded_partners > 1 and not named_speech:
            raise engine.ModelDecodeError("主人公と会話相手の本文の区切りを特定できませんでした。")

    def finish_player_plan(self, *, turn_marker):
        """Bind explicit player blocks to the adjacent partner without creating a user turn."""
        if self.finish_reason == "length":
            raise engine.ReplyInterrupted("会話モデルの出力上限に達し、返信が途中で終了しました。")
        blocks = [block.strip() for block in re.split(r"(?m)^[ \t]*\[/reply\][ \t]*\r?$", "\n".join(self.lines))]
        if not blocks[-1]:
            blocks.pop()
        elif (not turn_marker and self.finish_reason != "stop") or END_REPLY.startswith(blocks[-1].splitlines()[-1].strip()):
            raise engine.ModelDecodeError("主人公を含む返信が途中で終了しました。もう一度お試しください。")
        plan = self.player_plan
        partners = [item for item in plan if self.speaker_number(item) != 0]
        if not partners or not blocks or not all(blocks):
            raise engine.ModelDecodeError("主人公に応じる会話相手の本文がありません。")
        bodies = []
        prefix = list(self.leading)
        if len(blocks) == len(plan):
            for item, block in zip(plan, blocks):
                number = self.speaker_number(item)
                self.check_player_plan_block(block, number)
                if number == 0:
                    lines = [(self.player_line(line) or line).removeprefix(PLAYER_CUE) for line in block.splitlines()]
                    for i, part in enumerate(reply_parts("\n".join(lines))):
                        if i % 2:
                            prefix.append("*" + part + "*")
                        else:
                            prefix.extend(PLAYER_CUE + line.strip() for line in part.splitlines() if line.strip())
                else:
                    bodies.append("\n".join([*prefix, block]))
                    prefix.clear()
            if prefix:
                bodies[-1] += "\n" + "\n".join(prefix)
        elif len(blocks) == len(partners) and (prefix or any(self.player_line(line) for line in self.lines)):
            for item, block in zip(partners, blocks):
                self.check_player_plan_block(block, self.speaker_number(item), folded_partners=len(partners))
            bodies = blocks
            bodies[0] = "\n".join([*prefix, bodies[0]])
        else:
            raise engine.ModelDecodeError("主人公と会話相手の本文の区切りを特定できませんでした。もう一度お試しください。")
        self.read_plan(partners)
        for number, body in zip(self.order, bodies):
            body = "\n".join(self.player_line(line) or line for line in body.splitlines())
            self.writers[number].publish(body, "done")

    def finish_named(self, answer, *, comfy, turn_marker):
        if self.finish_reason == "length":
            raise engine.ReplyInterrupted("会話モデルの出力上限に達し、返信が途中で終了しました。")
        if self.finish_reason != "stop" and not (comfy and self.finish_reason is None):
            raise engine.ModelDecodeError("話者名付きの返信の完了を確認できませんでした。")
        source = [self.normalize_heading(line) for line in answer.strip().splitlines()]
        plain = self.single_partner and not any(
            (label := NAME_LABEL.match(line.strip())) and label[1].strip() in self.speaker_numbers for line in source)
        lines = []
        replies = [(next(iter(self.writers)), lines)] if plain else []
        after_aside = False
        for line in source:
            clean = line.strip()
            player = self.player_line(line)
            if player is not None:
                self.check_nested_heading(player.removeprefix(PLAYER_CUE).lstrip())
                lines.append(player)
                after_aside = True
                continue
            if clean == END_REPLY and replies:
                lines.append(clean)
                continue
            body_line = clean
            label = NAME_LABEL.match(clean)
            if label:
                name = label[1].strip()
                if name in NARRATOR_LABELS and name not in self.speaker_numbers:
                    self.check_nested_heading(clean[label.end():].lstrip())
                    lines.append(line)
                    after_aside = True
                    continue
                number = self.speaker_numbers.get(name)
                if number not in self.writers:
                    raise engine.ModelDecodeError("返信の話者名を候補の一人に特定できませんでした。")
                body_line = without_speaker_label(clean, name)
                self.check_nested_heading(body_line)
                if not (replies and after_aside and replies[-1][0] == number):
                    if replies:
                        lines = []
                    replies.append((number, lines))
                after_aside = False
            if (not replies and not after_aside) or body_line.startswith(("[", "```")):
                raise engine.ModelDecodeError("話者名付きの返信の区切りを読み取れませんでした。")
            lines.append(line)
        bodies = []
        # TextGenerateV2 returns decoded text and no finish_reason. Without a turn
        # marker, only accept a self-contained script covering every eligible partner.
        check_comfy_script = self.finish_reason is None and not turn_marker
        if check_comfy_script and (plain or {number for number, _ in replies} != set(self.writers)):
            raise engine.ModelDecodeError("話者名付きの返信の完了を確認できませんでした。")
        for number, lines in replies:
            lines = "\n".join(lines).strip().splitlines()
            closed = bool(lines and lines[-1].strip() == END_REPLY)
            if closed:
                lines.pop()
            if any(line.strip() == END_REPLY for line in lines):
                raise engine.ModelDecodeError("話者名付きの返信の区切りを読み取れませんでした。")
            text = "\n".join(lines)
            if PLAYER_CUE in text:
                self.check_player_plan_block(text, number)
            body = clean_reply(text, self.writers[number].person["name"]).strip()
            if not body:
                raise engine.ModelDecodeError("会話モデルから空の返信が返されました。")
            if check_comfy_script and not (closed or CLOSED_SPEECH.fullmatch(body)):
                raise engine.ModelDecodeError("話者名付きの返信の完了を確認できませんでした。")
            bodies.append(body)
        self.read_plan([{"speaker": number} for number, _ in replies], named=True)
        log = model_log.current.get()
        if log:
            log.section("単独話者の本文から復元" if plain else "話者名から復元", {"話者番号": self.order,
                        "好感度判定なし": [n for n in self.order if self.writers[n].tracks_affinity]})
        for number, body in zip(self.order, bodies):
            self.writers[number].publish(body, "done")

    def finish(self, answer, *, comfy=False):
        turn_marker = False
        if comfy:
            body, _, last_line = answer.rstrip().rpartition("\n")
            if last_line.strip() == END_TURN:
                answer = body
                turn_marker = True
        if not self.offset:  # ComfyUI and non-streaming compatible servers.
            self.feed(answer)
        self.line(self.tail)
        if self.player_plan is not None:
            self.finish_player_plan(turn_marker=turn_marker)
            return
        if self.named or (self.leading and self.order is None):
            self.finish_named(answer, comfy=comfy, turn_marker=turn_marker)
            return
        # Some models stop naturally after their final paragraph without the final separator.
        if (self.finish_reason == "stop" or turn_marker) and self.order and self.index == len(self.order) - 1:
            body = "\n".join(self.lines).strip()
            last_line = body.split("\n")[-1].strip()
            if body and not END_REPLY.startswith(last_line):
                self.line(END_REPLY)
        if not self.order or self.index != len(self.order):
            if self.finish_reason == "length":
                raise engine.ReplyInterrupted("会話モデルの出力上限に達し、返信が途中で終了しました。")
            raise engine.ModelDecodeError("複数人の返信が途中で終了しました。もう一度お試しください。")


def reply(conf, profile, history, writers, selection, on_plan):
    roster = []
    for number, writer in writers.items():
        person = {"speaker": number, "名前": writer.person["name"], "好感度": "無効"}
        if writer.tracks_affinity:
            person["好感度"] = {"現在": writer.score, "方式": writer.cfg["mode"],
                            "登録済み行動": [{"existing_id": i, "action": name, "minimum": writer.cfg["rules"].get(name, writer.learned.get(name))}
                                        for i, name in enumerate(writer.registered, 1)]}
        if writer.parameters:
            person["会話パラメータの現在値"] = {p["name"]: writer.values[p["id"]] for p in writer.parameters}
        roster.append(person)
    directions = {"all": "次の候補全員が一度ずつ返事をします。",
                  "resume": "前回の続きです。次の候補全員が、この一覧の順に一度ずつ返事をします。",
                  "auto": "呼びかけ・質問の相手と場面を読み、自然に応じる人だけを選びます。一人宛てなら、その人だけの返事で構いません。全員に尋ねられたら全員が応じます。"}
    instruction = engine.story_instruction(conf, profile) + "\n\n" + directions[selection]
    instruction += "\n今回発言できる人物（番号は人物設定の掲載順）：" + json.dumps(roster, ensure_ascii=False)
    instruction += ("\n各発言に付く【宛先】は、その発言を誰に向けたかを示す記録です。過去の発言への返事を今回の返事に混ぜません。"
                    "今回の話者一覧には上の候補の speaker 番号をそのまま使います。候補が一人でも番号を1に振り直しません。"
                    "本文の各区切りでは、対応する話者だけが返事をします。同席者への呼びかけや地の文と、その人物自身の台詞を区別します。")
    if len(writers) == 1:
        number, writer = next(iter(writers.items()))
        instruction += f"\n今回返事をするのは「{writer.person['name']}」（speaker={number}）だけです。"
    definitions = profile.get("parameters", [])
    if definitions:
        instruction += ("\n【会話パラメータ】\n" + json.dumps({p["name"]: p["meaning"] for p in definitions}, ensure_ascii=False) +
                        "\n各人物について、この意味・現在値・性格・直前の出来事から、値が判断、行動、距離感、口調にどう影響するかを考えて本文に反映します。"
                        "高い値が有利とは限りません。好感度とは独立に判断し、既存の行動条件も守ります。"
                        "今回のやり取りで変わる値だけを、その話者のJSONの parameters に記入します。キーは設定されたパラメータ名、"
                        '値は {"value":変化後の0〜100の整数,"reason":"変化の具体的な理由"} です。変化がなければ {} とします。'
                        "ユーザーが指定した数値をそのまま採用せず、以前の出来事を二重に数えません。数値や理由は小説本文に書きません。")
    if any(writer.tracks_affinity for writer in writers.values()):
        instruction += ("\n【好感度と行動条件】\n" + affinity.JUDGMENT_RULES +
                        '\nactions の要素の形式は {"action":"行動名","minimum":60,"existing_id":0} です。'
                        "判定を先に確定し、各本文に反映します。auto は現在値に delta を加えて0〜100に収め、fixed は現在値を使います。"
                        "登録済みの同じ行動には既存の必要値を使います。得点が必要値未満なら、台詞・約束・地の文のいずれでもその行動を実行せず、"
                        "その人物らしく断るか保留します。判定できないときも、誘いへの承諾や関係を進める行動は保留します。数値や判定理由は本文に書きません。")
    example = []
    for number, writer in writers.items():
        item = {"speaker": number}
        if writer.tracks_affinity:
            item.update(delta=0, reason="いつもの挨拶", actions=[])
        if definitions:
            item["parameters"] = {}
        example.append(item)
        if selection == "auto":
            break
    instruction += "\n\n" + FORMAT + "形式例（実際の話者と判定は今回の場面に合わせます）：\n"
    instruction += json.dumps(example, ensure_ascii=False) + "\n" + "\n".join(
        f"（{writers[item['speaker']].person['name']}の台詞と地の文）\n{END_REPLY}" for item in example)
    if conf["provider"] == "comfy":
        instruction += f"\n全員分を書き終えたら、最後の {END_REPLY} の次の行に一度だけ {END_TURN} と書きます。"
    stream = GroupStream(writers, selection, on_plan, [profile, *profile.get("companions", [])])
    answer = engine.generate_text(conf, engine.story_turns(instruction, history),
                                  purpose="reply", on_text=stream.feed,
                                  on_finish=stream.record_finish)
    stream.finish(answer, comfy=conf["provider"] == "comfy")
