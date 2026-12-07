"""Read one model response as an ordered set of individually attributed replies."""
import json
import re

import affinity
import engine
import model_log
import parameters
from persona import NARRATOR_LABELS, clean_reply, without_speaker_label


END_REPLY = "[/reply]"
NAME_LABEL = re.compile(r"^([^：:「」『』*\[\]`\r\n]{1,80})[：:]")
FORMAT = """【複数人での一回の応答】
全員の設定と直前の発言を読み、一つの場面として発言順を決めてください。同じ話者は一度までです。各本文はその話者の視点から書き、前の人の台詞や地の文を繰り返さずに場面を続けます。
今回の出力は一人だけが返事をする場合も、必ず [ から始めます。話者は先頭のJSONで指定し、JSONの後には小説本文と区切りだけを書きます。
最初の1行に、実際に返事をする順のJSON配列を書きます。各要素の speaker は人物番号（整数）です。好感度が有効な話者には delta、reason、actions も記入します。続く行に、その順で一人分ずつ本文を書き、各本文の直後に独立した行で [/reply] と書きます。最後の人にも必要です。本文は何段落でも構いません。名前の見出し、コードフェンス、解説は付けません。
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
        self.finish_reason = None
        self.named = False
        self.solo_name = cast[0]["name"] if len(cast) == 1 else None
        self.speaker_numbers = {}
        for number, person in enumerate(cast, 1):
            name = person["name"]
            self.speaker_numbers[name] = None if name in self.speaker_numbers else number

    def record_finish(self, reason):
        self.finish_reason = reason

    def read_plan(self, plan, *, named=False):
        try:
            if not isinstance(plan, list) or not 1 <= len(plan) <= len(self.writers):
                raise ValueError
            order = []
            for item in plan:
                number = item["speaker"]
                if type(number) is not int or number not in self.writers or number in order:
                    raise ValueError
                writer = self.writers[number]
                if writer.tracks_affinity and named:
                    writer.judgment = {"before": writer.score, "score": writer.score, "actions": {},
                                       "unavailable": True, "reason": "返信に好感度と行動の判定がなかったため据え置き"}
                elif writer.tracks_affinity:
                    writer.judgment = affinity.evaluate(item, writer.cfg, writer.score, writer.learned, writer.registered)
                if writer.parameters:
                    writer.parameter_changes = parameters.evaluate(writer.parameters, writer.values, item.get("parameters"))
                order.append(number)
            if self.selection != "auto" and set(order) != set(self.writers):
                raise ValueError
            if self.selection == "resume" and order != list(self.writers):
                raise ValueError
        except (ValueError, TypeError, KeyError) as exc:
            raise engine.EngineError("会話モデルの話者一覧または好感度判定を読み取れませんでした。") from exc
        self.on_plan([self.writers[number].person["id"] for number in order])
        self.order = order

    def line(self, line):
        if self.named:
            return  # Validate all labels together once the provider confirms completion.
        clean = line.strip()
        if self.order is None:
            if not clean:
                return
            if not self.plan_lines and clean in ("```", "```json"):
                self.plan_fenced = True
                return
            if not self.plan_lines and not clean.startswith("["):
                label = NAME_LABEL.match(clean)
                if not self.plan_fenced and label and (self.speaker_numbers.get(label[1].strip()) in self.writers
                                                       or label[1].strip() in NARRATOR_LABELS):
                    self.named = True
                    return
                if self.solo_name and not self.plan_fenced and clean.startswith(("「", "『", "*")):
                    self.named = True
                    return
                raise engine.EngineError("会話モデルの応答に話者一覧がありません。")
            self.plan_lines.append(clean)
            if clean.endswith("]"):
                try:
                    plan = json.loads("\n".join(self.plan_lines))
                except json.JSONDecodeError:
                    return  # A pretty-printed inner actions array can also end a line.
                self.read_plan(plan)
                self.plan_lines.clear()
        elif self.plan_fenced and clean == "```":
            self.plan_fenced = False
        elif self.index == len(self.order):
            if clean and clean != "```":
                raise engine.EngineError("話者一覧より多くの返信が返されました。")
        elif clean == END_REPLY:
            text = "\n".join(self.lines).strip()
            if not text:
                raise engine.EngineError("会話モデルから空の返信が返されました。")
            self.writers[self.order[self.index]].publish(text, "done")
            self.index += 1
            self.lines.clear()
        else:
            if clean:
                self.plan_fenced = False
            self.lines.append(line.rstrip("\r"))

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
            text = "\n".join([*self.lines, tail]).strip()
            if text:
                self.writers[self.order[self.index]].publish(text)

    def finish_named(self, answer):
        if self.finish_reason == "length":
            raise engine.EngineError("会話モデルの出力上限に達し、返信が途中で終了しました。")
        if self.finish_reason != "stop":
            raise engine.EngineError("話者名付きの返信の完了を確認できませんでした。")
        plain = self.solo_name and answer.lstrip().startswith(("「", "『", "*"))
        if plain:
            answer = self.solo_name + "：" + answer.lstrip()
        replies = []
        lines = []
        after_narrator = False
        for line in answer.strip().splitlines():
            clean = line.strip()
            body_line = clean
            label = NAME_LABEL.match(clean)
            if label:
                name = label[1].strip()
                if name in NARRATOR_LABELS and name not in self.speaker_numbers:
                    lines.append(line)
                    after_narrator = True
                    continue
                number = self.speaker_numbers.get(name)
                if number not in self.writers:
                    raise engine.EngineError("返信の話者名を候補の一人に特定できませんでした。")
                body_line = without_speaker_label(clean, name)
                if NAME_LABEL.match(body_line):
                    raise engine.EngineError("同じ行に複数の話者名があります。")
                if not (replies and after_narrator and replies[-1][0] == number):
                    if replies:
                        lines = []
                    replies.append((number, lines))
                after_narrator = False
            if (not replies and not after_narrator) or body_line.startswith(("[", "```")):
                raise engine.EngineError("話者名付きの返信の区切りを読み取れませんでした。")
            lines.append(line)
        bodies = [clean_reply("\n".join(lines), self.writers[number].person["name"]).strip() for number, lines in replies]
        if not all(bodies):
            raise engine.EngineError("会話モデルから空の返信が返されました。")
        self.read_plan([{"speaker": number} for number, _ in replies], named=True)
        log = model_log.current.get()
        if log:
            log.section("単独話者の本文から復元" if plain else "話者名から復元", {"話者番号": self.order,
                        "好感度判定なし": [n for n in self.order if self.writers[n].tracks_affinity]})
        for number, body in zip(self.order, bodies):
            self.writers[number].publish(body, "done")

    def finish(self, answer):
        if not self.offset:  # ComfyUI and non-streaming compatible servers.
            self.feed(answer)
        self.line(self.tail)
        if self.named:
            self.finish_named(answer)
            return
        # Some models stop naturally after their final paragraph without the final separator.
        if self.finish_reason == "stop" and self.order and self.index == len(self.order) - 1:
            body = "\n".join(self.lines).strip()
            last_line = body.split("\n")[-1].strip()
            if body and not END_REPLY.startswith(last_line):
                self.line(END_REPLY)
        if not self.order or self.index != len(self.order):
            if self.finish_reason == "length":
                raise engine.EngineError("会話モデルの出力上限に達し、返信が途中で終了しました。")
            raise engine.EngineError("複数人の返信が途中で終了しました。もう一度お試しください。")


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
    stream = GroupStream(writers, selection, on_plan, [profile, *profile.get("companions", [])])
    answer = engine.generate_text(conf, engine.story_turns(instruction, history), max_tokens=None,
                                  purpose="reply", on_text=stream.feed,
                                  on_finish=stream.record_finish)
    stream.finish(answer)
