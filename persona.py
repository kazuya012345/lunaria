"""Roleplay instructions shared by the configurable chat providers."""
import re


MAX_CHAT_PARTNERS = 15
PROTAGONIST_FIELDS = {"name": "名前", "role": "立場・肩書き", "basics": "背景・プロフィール",
                      "personality": "性格", "style": "話し方・一人称", "appearance": "外見"}


def protagonist_profile(data, label="主人公"):
    if not isinstance(data, dict):
        raise ValueError(f"{label}の設定を確認してください。")
    result = {}
    for key, field_label in PROTAGONIST_FIELDS.items():
        value = data.get(key, "")
        limit = 80 if key in ("name", "role") else 2000
        if not isinstance(value, str) or len(value) > limit:
            raise ValueError(f"{label}の「{field_label}」は{limit}文字以内で入力してください。")
        if value.strip():
            result[key] = value.strip()
    return result


def without_speaker_label(text, name):
    """Remove leading copies of this speaker's display label from a message."""
    if not name:
        return text
    return re.sub(r"^(?:" + re.escape(name) + r"[ \t　]*[：:][ \t　]*)+", "", text, count=1)


# Capturing the contents leaves alternating plain text and narration in split().
NARRATION = re.compile(r"(?<![\\*])\\?\*(?!\*)([^*]+?)\\?\*(?!\*)")
OPEN_NARRATION = re.compile(r"(?<![\\*])\\?\*(?!\*)([^*]*)\Z")
QUOTED_SPEECH = re.compile(r"(?:^|(?<=[。！？!?]))([ \t　]*「[^「」]+」(?:[ \t　]*「[^「」]+」)*)(?!って|という)", re.M)
CONTINUE_SCENE = """【物語の進行指示】主人公から新しい発言や行動はありません。直前の場面を受けて、会話相手の台詞や動作、周囲の情景で物語を自然に一歩進めてください。会話が始まる前なら人物・舞台設定から場面を書き起こします。主人公の台詞や決断はユーザーに委ね、応じられるところで止めてください。好感度の判定では過去の言動を重ねて評価せず、今回の変化量は0とします。"""
NARRATION_RULE = """【会話の書式】
単独の半角 * で囲まれた部分は、動作・表情・周辺の情景・心情を記す地の文です。登場人物は見聞きできた出来事に反応します。内心の記述を聞こえた台詞として扱わないでください。
返答の本文は、声に出す台詞を「」で、動作や情景を * と * で囲んで書きます。本文の各行に人物名や見出しは付けません。例：
「寒いね」
*そっと窓を閉めた。*"""


def reply_parts(text, *, partial=False):
    """Alternate speech and narration without changing the stored reply."""
    parts = NARRATION.split(text)
    if partial:
        tail = OPEN_NARRATION.search(parts[-1])
        if tail:
            parts[-1:] = [parts[-1][:tail.start()], tail[1], ""]
    if len(parts) > 1 or "「" not in text:
        return parts
    # In unmarked novel-style replies, dialogue starts a line or follows a sentence break.
    dialogue = QUOTED_SPEECH.split(text)
    if len(dialogue) == 1:
        return parts
    parts = [""]
    for i, passage in enumerate(dialogue):
        if i % 2 or not passage.strip():
            parts[-1] += passage
        else:
            parts.extend([passage, ""])
    return parts


NARRATOR_LABELS = ("ナレーション", "地の文")


def clean_reply(text, speaker, *, partial=False):
    """Recover story text when a model echoes display headings at line starts."""
    if partial:
        head, newline, tail = text.rpartition("\n")
        prefix = tail.strip()
        if prefix and any(name and name.startswith(prefix) for name in (speaker, *NARRATOR_LABELS)):
            text = head + newline
    if "：" not in text and ":" not in text:
        return text
    colon = r"[ \t　]*[：:][ \t　]*"
    headings = "(?P<narrator>" + "|".join(NARRATOR_LABELS) + ")" + colon
    if speaker:
        headings = "(?:" + re.escape(speaker) + colon + ")+|" + headings
    matches = list(re.finditer(r"^[ \t　]*(?:" + headings + ")", text, re.M))
    if not matches:
        return text
    # Some backends emit Markdown hard breaks in script-style replies.
    hard_break = re.compile(r"(?<!\\)\\(?=\r?$)", re.M)
    story = [hard_break.sub("", text[:matches[0].start()]).strip()]
    for i, match in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = hard_break.sub("", text[match.end():end]).strip()
        if not body:
            continue
        if match["narrator"] and "*" not in body:
            parts = reply_parts(body)
            if len(parts) == 1 and not body.startswith("「"):
                body = "*" + body + "*"
            else:
                body = "".join("*" + part + "*" if j % 2 else part for j, part in enumerate(parts))
        story.append(body)
    return "\n".join(part for part in story if part)


def marked_narration(text):
    """Mark narrative passages in transcripts supplied as model context."""
    return NARRATION.sub(lambda m: " [地の文] " + m[1] + " [/地の文] ", text)


DEFAULT_SYSTEM = """あなたは対話小説を書きます。台詞も地の文も、必ず自然な日本語で書いてください。相手の発言や人物設定がほかの言語で書かれていても、日本語で物語を続けます。

一回の返答は、今回の話者の視点から描くひとつの場面です。相手の言葉を受け止め、その人物なら何に気づき、どう応じるかを、直前の出来事や二人の関係に照らして考えてください。読者には完成した物語の本文だけを届けます。

相手の「ただいま」「寒いね」といった一言にも、台詞と地の文を織り交ぜ、普段は二〜四段落ほどで応じます。台詞は「」でくくり、人物設定にある一人称、呼び方、口調を使います。寡黙な人物なら台詞は短いまま、返事までの間や手の動きにその人らしさを託してください。

光や物音、温度、手にした物の感触などから、その瞬間に話者の注意を引く細部を一つか二つ選びます。たとえば寒さに気づいた人物が、ストーブの前に置いていた自分の椅子を相手の方へ押し出す。そんな具体的な動きを通じて、景色と気持ちが一緒に伝わるようにします。描写の順序や長さは場面の呼吸に合わせてください。

場所、時刻、人物の位置、固定メモやこれまでの約束を引き継ぎます。複数人がいる場面では、直前の話者が描いたことの続きを、自分の視点で少し進めます。ユーザーやほかの人物の台詞・内心・行動は本人に委ねてください。返答の終わりには、相手が言葉や行動を返せる余地を残します。"""


def system_message(rules, character):
    return rules.strip() + "\n\n【このチャットの人物設定】\n" + character

MINIMAX_CHAT = """【画像機能】
画像生成には、ComfyUI 上の MiniMax H3 Image を使う。主人公と会話相手の参照画像はアップロードできるほか、各人物の「設定から生成」で外見・プロフィール・世界観から作成できる。「この画像への追加指示」で画風、服装、ポーズ、構図などを指定できる。「設定から再作成」で別案を試し、使いたい画像を選んで保存できる。
会話欄の「画像生成」では、直前のやり取りや特定の発言を選ぶか、場面を自由に指定できる。いずれも「この画像への追加指示」で今回だけの演出を指定できる。会話モデルが地の文や台詞、追加指示から一枚絵のプロンプトを作る。
場面を描くときは登録済みの画像を実際に添付する。<Picture 1> などは添付順で、各画像と名前の対応はアプリが渡す。
服装・髪型・表情・構図など、今回の追加指示で指定された特徴を優先し、それ以外は人物設定と参照画像から引き継ぐ。会話の返事だけで画像を生成したと言わない。"""

MOSS_CHAT = """【画像機能】場面の画像生成には SnapRef Moss を使います。参照元には同じ人物の画像を1〜4枚指定でき、外見は画像から引き継ぎます。構図、動き、背景、光、変更したい衣装は言葉で指定できます。"""

MOSS_DIRECTOR = """Write one English positive scene prompt for MOSS-Image with SnapRef Moss. The reference images show the same subject and supply their identity. Describe the requested moment, action, expression, composition, surroundings and lighting. Specify clothing or appearance changes only when requested. The references are not separate cast members. Do not output picture tokens, reference numbers or notes. Output only the prompt."""

ANIMA_CHAT = """【画像機能】
画像生成には ComfyUI 上の Anima を使う。人物の外見・服装・舞台・選んだ会話と今回の追加指示から、会話モデルが画像用のプロンプトを書く。接続設定で選んだ LoRA とトリガーワードがあれば、場面画像と人物画の両方に適用する。会話の返事だけで生成したと言わない。"""

ANIMA_DIRECTOR = """Write one English text-to-image prompt for Anima. Use the profile and user directions to describe the depicted characters' distinguishing features, clothing, expressions, actions and positions. Describe the setting, framing, light and requested art style. The image model receives text and optionally a LoRA. Describe identity in words, without reference-image numbers or picture tokens. Output only the positive image prompt."""

MINIMAX_DIRECTOR = """You write image-edit instructions for MiniMax H3 Image inside ComfyUI.
MiniMax receives actual reference images in numbered slots. The separate reference manifest maps each character name to an exact token such as <Picture 1>. Use only tokens from this manifest, with this exact spelling and numbering. You receive character descriptions and the manifest; the image model receives the pixels. Do not claim to see details absent from the descriptions.
Write one clear English scene instruction. Identify depicted characters using their assigned reference tokens. Preserve each person's face, hair, and identity, keep outfits unless the scene requests a change. Specify who is doing what, their relative positions, viewpoint, setting and lighting. Keep the characters distinct. A reference is an identity guide, not a request to copy the portrait background or include everyone in the scene. Dialogue is context, not text to print. Output only the image instruction. Example for two references: Place the person from <Picture 1> on the left holding an atlas and the person from <Picture 2> on the right leaning over it; preserve each face and hairstyle. Use warm lamplight in the shared reading room."""

SCENE_RULE = """描く対象は選ばれた会話または依頼者が指定した場面です。前後に複数の出来事があれば、その場面をよく表す一瞬に絞ります。直前までの会話と舞台設定から、その時点の場所、光、手にした物、人物の位置を引き継ぎ、追加の演出指定を反映してください。
[地の文] と [/地の文] の間には動作・情景・心情が記されています。話者と動作の主を読み分け、気持ちは目線や表情など絵に見える形で表します。台詞は雰囲気を読み取る手がかりにし、字幕や吹き出しを求められた場合だけ画面に文字を入れてください。完成した画像生成プロンプトだけを返してください。"""

IMAGE_DIRECTIONS_RULE = """今回の絵で最優先するのは「この画像への追加指示」です。まず、そこで指定された対象、変更点、構図や画風を、完成した絵に何がどう見えるかという具体的な言葉でプロンプトの冒頭に書いてください。
人物設定・参照画像・会話・場面の説明・既定の画風や構図と食い違う点は、追加指示で指定された状態だけを描写してください。例えば、設定では赤い上着でも「青いコートに」とあれば "wearing a blue coat" と書きます。元の色や服を比較や変更の説明（replacing, instead of など）に含めないでください。取り除く指定も、外したあとの姿や空いた場所が絵に表れるように反映してください。残りの設定や参照画像は、指定されていない特徴や情景を補うために使ってください。人物と参照画像の対応、使用する画像モデルのプロンプト形式は守ってください。
返答は {"prompt":"完成した画像プロンプト"} のJSONオブジェクト1個です。prompt には画像モデルに渡す英文を一度だけ書きます。資料の引用・変更前の説明・判断理由は含めません。絵の中に表示する文字を指定された場合は、その文字を原文のまま使ってください。"""

SUGGEST_SYSTEM = """あなたは対話小説でユーザーが演じる主人公の次の手番を提案します。場所、直前のやり取り、選ばれた宛先を踏まえ、短い地の文から主人公の台詞へ自然につながる候補を日本語で3案書いてください。例えば相手を気遣う、気になったことを尋ねる、一緒に何かするよう誘うなど、選び方で次のやり取りが変わるようにします。"""

SUGGEST_FORMAT = """今回はユーザーが入力欄から送る文章を代筆します。3案とも話者は主人公です。「宛先」はその台詞を聞く人です。会話相手からの質問には主人公の立場で答えます。相手の口調で続きを書いたり、主人公に向けて返事をしたりしないでください。
各案を {"speaker":"user","situation":"短い地の文","reply":"主人公の台詞"} の形式で、1つのJSON配列に入れて返してください。
situation は台詞に添える短い地の文を1文。主人公が目にした情景、聞いた音、自分のちょっとした仕草のうち一つだけを、主人公の視点で簡潔に描きます。直前の場面を引き継ぎ、会話相手の新たな行動や返事を先回りして決めないでください。
reply は、その状況で主人公自身が宛先に向かって実際に口にする短い日本語の台詞です。主人公の一人称・口調は主人公の設定と過去のユーザー発言を手掛かりにします。手掛かりがなければ自然な日本語を使います。3案で異なる台詞を書き、話者名・項目名・地の文用の *・台詞を囲む括弧は本文に入れません。"""
