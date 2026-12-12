"""Local ComfyUI workflows for dialogue and scene illustration."""

import json
import affinity
import generation
import model_log
import os
import re
import secrets
import time
import uuid
from http.client import IncompleteRead
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from persona import ANIMA_CHAT, IMAGE_DIRECTIONS_RULE, MINIMAX_CHAT, MINIMAX_DIRECTOR, MOSS_CHAT, NARRATION, NARRATION_RULE, NARRATOR_LABELS, PROTAGONIST_FIELDS, SCENE_RULE, SUGGEST_FORMAT, marked_narration, system_message

ROOT = Path(__file__).resolve().parent
DATA = Path(os.getenv("LUNARIA_DATA", ROOT / "data")).resolve()
COMFY_URL = os.getenv("COMFYUI_URL", "http://127.0.0.1:8188").rstrip("/")
CHAT_MODEL = os.getenv("LUNARIA_CHAT_MODEL", "qwen3vl_4b_fp8_scaled.safetensors")
WORKFLOW = Path(os.getenv("LUNARIA_WORKFLOW", ROOT / "workflows/minimax-image.json"))
TIMEOUT = int(os.getenv("LUNARIA_JOB_TIMEOUT", "1800"))
CHAT_TIMEOUT = 15 * 60
MAX_TIMEOUT_SECONDS = (2**31 - 1) // 1000  # poll() accepts a signed 32-bit timeout in milliseconds.
REASONING_DEFAULTS = {
    "abyss_reply_effort": "medium", "abyss_aux_effort": "none",
    "compatible_reply_effort": "server", "compatible_aux_effort": "server",
}


class EngineError(Exception):
    pass


class EngineTimeout(EngineError):
    pass


class ReplyInterrupted(EngineError):
    """The provider stopped mid-reply without rejecting the completed speakers."""


class ModelDecodeError(EngineError):
    """A model response could not be read as a chat reply."""


class EmptyModelResponse(EngineError):
    """The model completed a request without returning any answer text."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request(base, path, body=None, *, timeout=15, binary=False, key="", service="ComfyUI", mime="application/json", reader=None,
            transcript=None):
    data = json.dumps(body, ensure_ascii=False).encode() if body is not None and not isinstance(body, bytes) else None
    if isinstance(body, bytes):
        data = body
    headers = {"Content-Type": mime}
    if key:
        headers["Authorization"] = "Bearer " + key
    req = Request(base + path, data=data, headers=headers)
    if transcript:
        transcript.section(f"送信 JSON {path}", body)
    try:
        with build_opener(NoRedirect(), *generation.handlers()).open(req, timeout=timeout) as response:
            if transcript:
                transcript.section(f"生の応答 HTTP {response.status} · {response.headers.get_content_type()}")
                response = model_log.LoggedResponse(response, transcript)
            if reader is not None:
                return reader(response)
            return response.read() if binary else json.load(response)
    except HTTPError as exc:
        with exc:
            raw_error = exc.read() if transcript else exc.read(8000)
        if transcript:
            transcript.section(f"生のエラー応答 HTTP {exc.code}")
            transcript.write(raw_error)
        detail = raw_error[:8000].decode(errors="replace")
        try:
            info = json.loads(detail)
            errors = info.get("node_errors", {})
            parts = [err.get("details") or err.get("message", "") for node in errors.values()
                     for err in node.get("errors", [])]
            detail = " / ".join(parts) or str(info.get("error", detail))
        except (AttributeError, ValueError):
            pass
        if key:
            detail = detail.replace(key, "••••")
        raise EngineError(f"{service} がリクエストを受け付けませんでした（{exc.code}）。{detail[:550]}") from exc
    except (URLError, TimeoutError, ConnectionError, IncompleteRead, ValueError) as exc:
        if transcript:
            transcript.section("受信エラー", f"{type(exc).__name__}: {exc}")
        if isinstance(getattr(exc, "reason", exc), TimeoutError):
            raise EngineTimeout(f"{service} の応答を{timeout:g}秒待ちましたが、タイムアウトしました。") from exc
        raise EngineError(f"{service} に接続できません。{base} とサーバーの起動状況を確認してください。") from exc
    finally:
        generation.check()


def online(base=COMFY_URL):
    try:
        return "system" in request(base, "/system_stats", timeout=3)
    except EngineError:
        return False


def connection_status(conf):
    image = online(conf["image_url"])
    provider, base = conf["provider"], conf["chat_url"]
    try:
        if provider == "comfy":
            chat = image if base == conf["image_url"] else online(base)
        elif provider == "ollama":
            chat = "models" in request(base, "/api/tags", timeout=4, service="Ollama")
        else:
            chat = "data" in request(base, "/models", timeout=4, key=conf["api_key"], service="会話 API")
    except EngineError:
        chat = False
    return {"online": chat, "chat": chat, "image": image}


def model_names(conf):
    base, provider = conf["chat_url"], conf["provider"]
    if provider == "comfy":
        obj = request(base, "/object_info/CLIPLoader", timeout=5)
        items = obj.get("CLIPLoader", {}).get("input", {}).get("required", {}).get("clip_name", [[]])[0]
        return [s for s in items if isinstance(s, str)]
    if provider == "ollama":
        items = request(base, "/api/tags", timeout=5, service="Ollama").get("models", [])
        return [x["name"] for x in items if x.get("name")]
    result = request(base, "/models", timeout=5, key=conf["api_key"], service="会話 API")
    items = result.get("data") if isinstance(result, dict) else None
    if not isinstance(items, list):
        raise EngineError("会話 API のモデル一覧を読み取れませんでした。")
    return [item["id"] for item in items if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]]


def node(kind, **inputs):
    return {"class_type": kind, "inputs": inputs}


def chat_graph(messages, model, max_length):
    # Preserve model role boundaries while serializing the multi-turn Qwen template.
    def escape(s):
        return s.replace("<|", "＜|").replace("|>", "|＞")
    prompt = "".join(f"<|im_start|>{role}\n{escape(content)}<|im_end|>\n"
                     for role, content in messages) + "<|im_start|>assistant\n"
    return {
        "1": node("CLIPLoader", clip_name=model, type="stable_diffusion", device="default"),
        "2": node("TextGenerateV2", clip=["1", 0], prompt=prompt, max_length=max_length,
                  sampling_mode="on", thinking=False, use_default_template=False,
                  **{"sampling_mode.temperature": 0.72, "sampling_mode.top_k": 40,
                     "sampling_mode.top_p": 0.93, "sampling_mode.min_p": 0.02,
                     "sampling_mode.repetition_penalty": 1.05, "sampling_mode.presence_penalty": 0.0,
                     "sampling_mode.seed": secrets.randbits(48)}),
        "3": node("PreviewAny", source=["2", 0]),
    }


def run(base, graph, *, timeout=None):
    job_timeout = TIMEOUT if timeout is None else timeout
    request_timeout = 15 if timeout is None else timeout
    result = request(base, "/prompt", {"prompt": graph, "client_id": str(uuid.uuid4())}, timeout=request_timeout)
    job = result.get("prompt_id")
    if not job:
        raise EngineError("ComfyUI から受付番号が返りませんでした。")
    end = time.monotonic() + job_timeout
    while (remaining := end - time.monotonic()) > 0:
        record = request(base, f"/history/{job}", timeout=min(request_timeout, remaining)).get(job)
        if record:
            status = record.get("status", {})
            for event, info in status.get("messages", []):
                if event == "execution_interrupted":
                    raise EngineError("ComfyUI で生成が中断されました。")
                if event == "execution_error":
                    raise EngineError(f"ComfyUI の生成エラー（{info.get('node_type', '')}）: {str(info.get('exception_message', ''))[:450]}")
            if status.get("status_str") == "error":
                raise EngineError("ComfyUI で生成に失敗しました。")
            if status.get("completed") or record.get("outputs"):
                return record.get("outputs", {})
        time.sleep(min(0.65, max(0, end - time.monotonic())))
    raise EngineTimeout(f"ComfyUI のジョブ完了を{job_timeout}秒待ちましたが、タイムアウトしました。キューを確認してください。")


def sse_data(response):
    lines = []
    for line in response:
        line = line.rstrip(b"\r\n")
        if line.startswith(b"data:"):
            lines.append(line[5:].lstrip(b" "))
        elif not line and lines:
            yield b"\n".join(lines)
            lines.clear()
    if lines:
        yield b"\n".join(lines)


def read_chat_json(response):
    try:
        return json.load(response)
    except (json.JSONDecodeError, UnicodeError) as exc:
        raise ModelDecodeError("会話モデルの JSON 応答を読み取れませんでした。") from exc


def read_chat_stream(response, ollama, on_text):
    mime = response.headers.get_content_type()
    if mime == "application/json" and not ollama:
        return read_chat_json(response)  # Some compatible servers only return a complete message.
    log = model_log.current.get()
    last_text = ""
    parse_error = None

    def publish(text):
        nonlocal last_text, parse_error
        last_text = text
        if parse_error is None:
            try:
                on_text(text)
            except EngineError as exc:
                if log is None:
                    raise
                # Keep reading this same reply so the log includes what followed the rejected line.
                parse_error = exc

    try:
        result = parse_stream_events(response, ollama, publish)
        if parse_error:
            raise parse_error
        return result
    except Exception as exc:
        if log:
            log.section("応答本文（受信分）", last_text)
        if parse_error and exc is not parse_error:
            log.section("受信エラー", str(exc))
            raise parse_error from exc
        raise


def parse_stream_events(response, ollama, on_text):
    text = ""
    finished = False
    finish_reason = None
    events = iter(response) if ollama else sse_data(response)
    for raw in events:
        generation.check()
        if not raw.strip():
            continue
        if not ollama and raw.strip() == b"[DONE]":
            finished = True
            break
        try:
            event = json.loads(raw)
            if event.get("error"):
                raise EngineError("会話モデルが返信の生成中にエラーを返しました。")
            if ollama:
                finished = event.get("done") is True
                delta = event.get("message")
                if finished:
                    finish_reason = event.get("done_reason")
            else:
                choices = event["choices"]
                if not isinstance(choices, list):
                    raise ValueError
                if not choices:
                    continue  # Optional token-usage frame.
                finish_reason = choices[0].get("finish_reason")
                finished = finish_reason is not None
                delta = choices[0].get("delta")
            if finished and delta is None:
                delta = {}  # Some providers send only a finish reason.
            if delta.get("refusal"):
                raise EngineError("会話モデルが応答を拒否しました。")
            if delta.get("tool_calls") or delta.get("function_call"):
                raise EngineError("会話モデルがツール呼び出しを返しました。テキストで応答するモデル設定を確認してください。")
            part = delta.get("content")
            if part is not None and not isinstance(part, str):
                raise ValueError
        except (ValueError, AttributeError, TypeError, KeyError, IndexError) as exc:
            raise ModelDecodeError("会話モデルのストリームを読み取れませんでした。") from exc
        if part:
            text += part
            on_text(text)
        if finished:
            if not ollama and isinstance(response, model_log.LoggedResponse):
                # The usage frame and [DONE] may follow a choice's finish_reason.
                try:
                    for trailer in events:
                        if trailer.strip() == b"[DONE]":
                            break
                except (OSError, IncompleteRead) as exc:
                    response.log.section("終端通知の受信エラー", str(exc))
            break
    if not finished:
        raise ReplyInterrupted("返信の途中で会話モデルとの接続が終了しました。")
    message = {"content": text}
    return {"message": message, "done_reason": finish_reason} if ollama else {"choices": [{"message": message, "finish_reason": finish_reason}]}


def configured_effort(conf, purpose):
    if purpose == "profile":
        purpose = "aux"
    key = f"{conf['provider']}_{purpose}_effort"
    return conf.get(key, REASONING_DEFAULTS.get(key, "server"))


def apply_deepseek_reply_penalty(conf, payload):
    penalty = conf.get("deepseek_reply_repetition_penalty")
    if penalty is None:
        return
    model = conf["model"]
    if not model:
        try:
            names = model_names(conf)
        except EngineError:
            return
        if len(names) != 1:
            return
        model = names[0]
    name = model.rsplit("/", 1)[-1].casefold()
    if name != "deepseek-flash" and not re.fullmatch(r"deepseek-v4\.1-flash(?:[-.:_].+)?", name):
        return
    payload["model"] = model
    payload["repetition_penalty"] = penalty
    if penalty > 1:
        # Abyss's native DeepSeek pack accepts the field but can ignore it during sampling.
        payload["messages"][0]["content"] += (
            f"\n\n反復を避ける強さの指定は {penalty} 倍です（1 が基準で、大きいほど強く抑えます）。"
            "同じ台詞・仕草・情景を言い換えて重ねず、直前の会話から一歩進む反応を描いてください。"
            "各話者はその反応を描き終えたら次の話者やユーザーに手番を渡してください。"
        )


def generate_text(conf, messages, *, reasoning_effort=None, purpose="aux", on_text=None, on_finish=None):
    provider, base, model = conf["provider"], conf["chat_url"], conf["model"]
    timeout = conf.get("chat_timeout_seconds")
    log = model_log.current.get()
    turns = [{"role": r, "content": c} for r, c in messages]
    stream = on_text is not None
    finish_reason = None
    message = None
    reader = (lambda response: read_chat_stream(response, provider == "ollama", on_text)) if stream else read_chat_json
    if provider == "comfy":
        # TextGenerateV2 requires a positive max_length. Use the connected node's maximum.
        info = request(base, "/object_info/TextGenerateV2", timeout=timeout or 15)
        try:
            max_length = info["TextGenerateV2"]["input"]["required"]["max_length"][1]["max"]
            if type(max_length) is not int or max_length < 1:
                raise ValueError
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise EngineError("ComfyUI の TextGenerateV2 から max_length の上限を取得できませんでした。") from exc
        graph = chat_graph(messages, model, max_length)
        if log:
            log.section("送信ワークフロー", graph)
        outputs = run(base, graph, timeout=timeout)
        if log:
            log.section("ComfyUI 会話モデルの出力", outputs)
        preview = outputs.get("3") if isinstance(outputs, dict) else None
        result = preview.get("text") if isinstance(preview, dict) else None
        if not isinstance(result, list) or not result or not isinstance(result[0], str):
            raise ModelDecodeError("ComfyUI の PreviewAny から会話モデルのテキスト出力を取得できませんでした。")
        text = result[0]
    elif provider == "ollama":
        payload = {"model": model, "messages": turns, "stream": stream}
        result = request(base, "/api/chat", payload, timeout=timeout or CHAT_TIMEOUT,
                         service="Ollama", reader=reader, transcript=log)
        message = result.get("message") if isinstance(result, dict) else None
        finish_reason = result.get("done_reason") if isinstance(result, dict) else None
    else:
        payload = {"messages": turns, "stream": stream}
        if model:
            payload["model"] = model
        effort = reasoning_effort if reasoning_effort is not None else configured_effort(conf, purpose)
        if effort != "server":
            payload["reasoning_effort"] = effort
        if provider == "abyss":
            if purpose == "profile":
                # A classified draft is saved by Lunaria. Strata can skip making a KV checkpoint.
                payload["strata_checkpoint"] = False
            if purpose == "reply":
                apply_deepseek_reply_penalty(conf, payload)
        result = request(base, "/chat/completions", payload, timeout=timeout or CHAT_TIMEOUT,
                         key=conf["api_key"], service="会話 API", reader=reader, transcript=log)
        choices = result.get("choices") if isinstance(result, dict) else None
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ModelDecodeError("会話 API の応答から返信候補（choices）を取得できませんでした。")
        message = choices[0].get("message")
        finish_reason = choices[0].get("finish_reason")
    if provider != "comfy":
        if finish_reason == "content_filter":
            raise EngineError("会話モデルのコンテンツフィルターで応答が停止しました。")
        if not isinstance(message, dict):
            raise ModelDecodeError("会話モデルの応答にメッセージがありませんでした。")
        if message.get("refusal"):
            raise EngineError("会話モデルが応答を拒否しました。")
        if message.get("tool_calls") or finish_reason in ("tool_calls", "function_call"):
            raise EngineError("会話モデルがツール呼び出しを返しました。テキストで応答するモデル設定を確認してください。")
        text = message.get("content")
        if isinstance(text, list):
            if any(isinstance(part, dict) and part.get("type") == "refusal" for part in text):
                raise EngineError("会話モデルが応答を拒否しました。")
            text = "".join(part["text"] for part in text if isinstance(part, dict)
                           and part.get("type") in ("text", "output_text") and isinstance(part.get("text"), str))
        if text is not None and not isinstance(text, str):
            raise ModelDecodeError("会話モデルの返信本文の形式を読み取れませんでした。")
    if log:
        log.section("応答本文", text)
        if finish_reason is not None:
            log.section("終了理由", finish_reason)
    if stream and finish_reason == "length" and (on_finish is None or not text):
        if isinstance(text, str) and text.strip():
            on_text(text)  # JSON-only servers may not have delivered any partial text.
        raise ReplyInterrupted("会話モデルの出力上限に達し、返信が途中で終了しました。")
    text = text.strip() if isinstance(text, str) else ""
    if not text:
        if finish_reason == "length":
            raise EmptyModelResponse("会話モデルが回答本文を返す前に、接続先の出力上限に達しました。")
        if finish_reason not in (None, "stop"):
            raise EngineError(f"会話モデルが本文を返さず終了しました（終了理由: {finish_reason}）。")
        if message and (message.get("reasoning_content") or message.get("thinking") or message.get("reasoning")):
            raise EmptyModelResponse("会話モデルが思考だけを返し、回答本文は空でした。")
        raise EmptyModelResponse("会話モデルの応答に回答本文がありませんでした。")
    if on_finish is not None:
        on_finish(finish_reason)
    return text


def protagonist_context(player):
    return "\n".join(f"{label}：{player[key]}" for key, label in PROTAGONIST_FIELDS.items() if player.get(key))


def character_context(p):
    text = "\n".join(f"{label}：{p[key]}" for key, label in [
        ("name", "名前"), ("role", "肩書き"), ("basics", "基本プロフィール"), ("personality", "性格"), ("style", "話し方"),
        ("world", "世界観"), ("appearance", "外見"), ("title", "舞台の名前"),
        ("relationship", "相手との関係"), ("location", "舞台の場所"), ("scenario", "物語開始時の状況"),
        ("memory", "固定メモ")
    ] if p.get(key))
    for member in p.get("companions", []):
        text += "\n\n同席する人物：\n" + character_context(member)
    protagonist = p.get("protagonist")
    if protagonist:
        text += "\n\n【主人公（ユーザーが演じる人物）】\n" + protagonist_context(protagonist)
    return text


def assess_affinity(conf, profile, history, person, score, learned):
    cfg = person["affinity"]
    names = list(dict.fromkeys([*cfg["rules"], *list(learned)[-60:]]))
    source = (character_context(profile) + "\n部屋の追加設定：" + profile.get("room_system", "") +
              "\n今回判断する人物：\n" + character_context(person) +
              "\n登録済みの行動番号と名前：" + json.dumps(dict(enumerate(names, 1)), ensure_ascii=False) +
              "\nこれまでの会話：\n" + transcript(history))
    try:
        raw = generate_text(conf, [("system", affinity.JUDGE), ("user", source)])
        return affinity.evaluate(raw, cfg, score, learned, names)
    except EngineTimeout as exc:
        return {"before": score, "score": score, "actions": {}, "unavailable": True,
                "reason": f"{exc} 好感度は据え置きます。"}
    except (EngineError, ValueError):
        return {"before": score, "score": score, "actions": {}, "unavailable": True,
                "reason": "判定を取得できなかったため据え置き"}


def story_instruction(conf, profile):
    participants = character_context(profile)
    instruction = system_message(conf["system"], participants)
    if profile.get("room_system"):
        instruction += "\n\n【このチャットの追加ルール】\n" + profile["room_system"]
    if profile.get("protagonist"):
        instruction += "\nユーザーの入力は主人公の発言と行動です。主人公との関係を、呼び方や反応に反映してください。"
    image_help = {"anima": ANIMA_CHAT, "minimax": MINIMAX_CHAT, "moss": MOSS_CHAT}[conf["image_engine"]]
    return instruction + "\n\n" + NARRATION_RULE + "\n\n" + image_help


def story_turns(instruction, history):
    turns = [("system", instruction)]
    turns.extend((role, NARRATION.sub(r"*\1*", content)) for role, content in history)
    if history and history[-1][0] == "assistant":
        turns.append(("user", "直前の続きから、まだ書かれていない返事を書いてください。"))
    return turns


def reply(conf, profile, history, person, on_text=None, judgment=None):
    instruction = story_instruction(conf, profile)
    instruction += ("\n\n【今回の話者】\n" + character_context(person) +
                    "\nこの人物の立場から一度だけ応答する。"
                    "この会話相手と主人公以外の人物の台詞は書かない。")
    if judgment is not None:
        instruction += "\n\n" + affinity.reply_instruction(judgment, person["affinity"])
        if judgment.get("unavailable"):
            instruction += "\n今回の新しい誘いや関係を進める提案への承諾は保留する。"
    return generate_text(conf, story_turns(instruction, history),
                         purpose="reply", on_text=on_text)


def transcript(history):
    return "\n".join(("" if role == "assistant" else "ユーザー：") + marked_narration(content)
                     for role, content in history)


def suggestion_text(item, player_name, speaker_label):
    if isinstance(item, dict):
        if item.get("speaker", "user") not in ("user", "主人公", "ユーザー", player_name):
            return None
        situation, reply = item.get("situation"), item.get("reply")
    elif isinstance(item, str):
        item = item.strip()
        narration = NARRATION.match(item)
        if not narration:
            return None
        situation, reply = narration[1], item[narration.end():]
    else:
        return None
    if not isinstance(situation, str) or not isinstance(reply, str):
        return None
    if speaker_label.search(situation) or speaker_label.search(reply):
        return None
    situation = " ".join(situation.splitlines()).strip().strip("*").strip()
    reply = " ".join(reply.splitlines()).strip()
    if reply.startswith("「") and reply.endswith("」"):
        # Strip a dialogue wrapper, keeping quoted words such as 「急行」と「各停」 intact.
        depth = 0
        for i, char in enumerate(reply):
            if char == "「":
                depth += 1
            elif char == "」":
                depth -= 1
                if depth == 0:
                    if i == len(reply) - 1:
                        reply = reply[1:-1].strip()
                    break
    if situation and reply and "*" not in situation and "*" not in reply and not speaker_label.match(reply):
        text = f"*{situation}*\n{reply}"
        if len(text) <= 300:
            return text
    return None


def suggestions(conf, profile, history, target, *, directions=""):
    instruction = conf["suggest_system"] + "\n\n" + SUGGEST_FORMAT
    scene = profile.copy()
    player = scene.pop("protagonist", {}) or {}
    player_name = player.get("name") or "主人公"
    past = [{"側": "主人公" if role == "user" else "会話相手・物語", "本文": marked_narration(content)}
            for role, content in history]
    source = ("【候補の話者：ユーザーが演じる主人公】\n" + (protagonist_context(player) or "人物設定は未入力です。") +
              "\n\n【会話相手と舞台の資料】\n" + character_context(scene) +
              "\n部屋の設定：" + profile.get("room_system", "") +
              "\n\n【これまでの会話】\n" + json.dumps(past, ensure_ascii=False) +
              "\n\n次に発言する人：" + player_name + "（ユーザー）\n宛先：" + target)
    if directions:
        instruction += ("\n入力欄の下書きは主人公がこれから取る行動や台詞の希望です。"
                        "3案すべてにその意図を反映し、状況に合う仕草や言い回しに違いをつけてください。"
                        "下書きの内容がすでに起きたものとして物語を進めず、主人公の次の手番の候補にしてください。")
        source += "\n\n【返信候補の方向性（未送信の下書き）】\n" + json.dumps(directions, ensure_ascii=False)
    names = [profile["name"], *(p["name"] for p in profile.get("companions", [])), player_name,
             "主人公", "ユーザー", "会話相手", "アシスタント", "assistant", *NARRATOR_LABELS]
    # Reject script-style speaker headings, while allowing the player to address a character by name.
    speaker_label = re.compile(r"^[^\S\n]*(?:" + "|".join(re.escape(n) for n in names if n) + r")[^\S\n]*[：:「]", re.M)
    turns = [("system", instruction), ("user", source)]
    for _ in range(2):
        raw = generate_text(conf, turns)
        try:
            items, _ = json.JSONDecoder().raw_decode(raw[raw.index("["):])
            if not isinstance(items, list):
                items = []
        except ValueError:
            items = [re.sub(r"^\s*(?:[-・]\s*|\*\s+|[1-3][.、)）]\s*)", "", line) for line in raw.splitlines()]
        result = [text for item in items if (text := suggestion_text(item, player_name, speaker_label))]
        if len(result) == 3 and len({text.split("\n", 1)[1] for text in result}) == 3:
            return result
        turns = [("system", instruction), ("user", source + "\n3案とも主人公が今から相手に送れる文章に書き直してください。"
                  "各案の speaker は user とし、短い状況補足と、話者名を付けない主人公の台詞をそろえてください。")]
    raise EngineError("状況補足と主人公の台詞を含む返信候補が3件そろいませんでした。もう一度お試しください。")


def upload_ref(base, ident, *, subfolder="Lunaria"):
    boundary = "lunaria" + uuid.uuid4().hex
    header = (f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="lunaria-{ident}.png"'
              '\r\nContent-Type: image/png\r\n\r\n').encode()
    folder = f'\r\n--{boundary}\r\nContent-Disposition: form-data; name="subfolder"\r\n\r\n{subfolder}'.encode()
    overwrite = f'\r\n--{boundary}\r\nContent-Disposition: form-data; name="overwrite"\r\n\r\ntrue'.encode()
    body = header + (DATA / "refs" / (ident + ".png")).read_bytes() + folder + overwrite + f"\r\n--{boundary}--\r\n".encode()
    saved = request(base, "/upload/image", body, mime="multipart/form-data; boundary=" + boundary, timeout=90)
    if not saved.get("name"):
        raise EngineError("ComfyUI が参照画像を受け取れませんでした。")
    return "/".join(filter(None, (saved.get("subfolder"), saved["name"])))


def comfy_output_images(record):
    images = []
    for output in record.get("outputs", {}).values():
        for img in output.get("images", []):
            name = img.get("filename", "")
            if (img.get("type") == "output" and isinstance(name, str)
                    and name.lower().endswith((".png", ".jpg", ".jpeg", ".webp"))):
                images.append({"filename": name, "subfolder": img.get("subfolder", ""), "type": "output"})
    return images


def recent_comfy_images(base):
    history = request(base, "/history?max_items=32")
    return [{"job": job, "index": index, "name": "/".join(filter(None, (img["subfolder"], img["filename"])))}
            for job, record in reversed(history.items()) for index, img in enumerate(comfy_output_images(record))]


def image_graph(prompt, width, height, refs):
    try:
        graph = json.loads(WORKFLOW.read_text(encoding="utf-8"))
        conditioning, = [v["inputs"] for v in graph.values() if v["class_type"] == "MiniMaxH3ImageConditioning"]
        conditioning.update(prompt=prompt, width=width, height=height)
        for key in list(conditioning):
            if key.startswith("images.image_"):
                del conditioning[key]
        for i, filename in enumerate(refs, 1):
            key = f"ref_{i}"
            graph[key] = node("LoadImage", image=filename)
            conditioning[f"images.image_{i}"] = [key, 0]
        for item in graph.values():
            if item["class_type"] == "KSampler":
                item["inputs"]["seed"] = secrets.randbits(48)
        return graph
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise EngineError(f"MiniMaxImage ワークフローを読み込めません。{exc}") from exc


def image_refs(profile, image_engine="minimax", *, person_id="all"):
    if image_engine == "anima":
        return []
    people = [("lead", profile), *((p.get("id"), p) for p in profile.get("companions", []))]
    refs = [(p["name"], p["reference"]) for ident, p in people if person_id in ("all", ident) and p.get("reference")]
    player = profile.get("protagonist", {})
    if person_id in ("all", "protagonist") and player.get("reference"):
        refs.append(("主人公（" + (player.get("name") or "あなた") + "）", player["reference"]))
    return refs


def anima_graph(conf, prompt, width, height):
    graph = {
        "model": node("UNETLoader", unet_name=conf["anima_model"], weight_dtype="default"),
        "clip": node("CLIPLoader", clip_name=conf["anima_text_encoder"], type="stable_diffusion", device="default"),
        "vae": node("VAELoader", vae_name=conf["anima_vae"]),
        "latent": node("EmptyLatentImage", width=width, height=height, batch_size=1),
    }
    model, clip = ["model", 0], ["clip", 0]
    if conf["anima_lora_enabled"]:
        graph["lora"] = node("LoraLoader", model=model, clip=clip, lora_name=conf["anima_lora"],
                             strength_model=conf["anima_strength"], strength_clip=conf["anima_strength"])
        model, clip = ["lora", 0], ["lora", 1]
    graph.update({
        "positive": node("CLIPTextEncode", clip=clip, text=prompt),
        "negative": node("CLIPTextEncode", clip=clip, text="worst quality, low quality, blurry, jpeg artifacts"),
        "sample": node("KSampler", model=model, seed=secrets.randbits(48), steps=30, cfg=4, sampler_name="er_sde",
                       scheduler="simple", positive=["positive", 0], negative=["negative", 0], latent_image=["latent", 0], denoise=1),
        "decode": node("VAEDecode", samples=["sample", 0], vae=["vae", 0]),
        "save": node("SaveImage", images=["decode", 0], filename_prefix="Lunaria/Anima"),
    })
    return graph


def render_image(conf, prompt, width, height, filenames, *, has_directions=False, final_prompt=False):
    if conf["image_engine"] == "moss":
        graph = json.loads((ROOT / "workflows/snapref-moss.json").read_text(encoding="utf-8"))
        graph["4"]["inputs"]["text"] = prompt
        graph["6"]["inputs"].update(width=width, height=height)
        graph["8"]["inputs"]["seed"] = secrets.randbits(48)
        if filenames:
            for i, filename in enumerate(filenames, 1):
                graph["11"]["inputs"][f"reference_{i}"] = filename
        else:
            # A character without a first portrait can still get one from the base MOSS model.
            graph["7"]["inputs"]["model"] = graph.pop("11")["inputs"]["model"]
    elif conf["image_engine"] == "anima":
        if not final_prompt and conf["anima_lora_enabled"] and conf["anima_trigger"]:
            trigger = conf["anima_trigger"]
            prompt = (prompt + ", " + trigger) if has_directions else (trigger + ", " + prompt)
        graph = anima_graph(conf, prompt, width, height)
    else:
        graph = image_graph(prompt, width, height, filenames)
    base = conf["image_url"]
    outputs = run(base, graph)
    images = [img for output in outputs.values() for img in output.get("images", []) if img.get("type") == "output"]
    if not images:
        raise EngineError("ワークフローの SaveImage から画像を取得できませんでした。")
    query = {k: images[0][k] for k in ("filename", "subfolder", "type")}
    return request(base, "/view?" + urlencode(query), binary=True, timeout=90), prompt


def compose_image_prompt(conf, instruction, source, directions):
    if directions:
        instruction += "\n\n" + IMAGE_DIRECTIONS_RULE
        source += "\n\nこの画像への追加指示：\n" + directions
    turns = [("system", instruction), ("user", source)]
    retried_empty = False
    for attempt in range(2):
        try:
            raw = generate_text(conf, turns)
        except EmptyModelResponse:
            if retried_empty:
                raise
            retried_empty = True
            retry_instruction = turns[0][1] + "\nReturn the finished image prompt in the final answer, using the requested format."
            raw = generate_text(conf, [("system", retry_instruction), turns[1]])
        if not directions:
            return raw
        try:
            # Some models echo their input after their answer. Only the first object's prompt goes to ComfyUI.
            result, _ = json.JSONDecoder().raw_decode(raw[raw.index("{"):])
            prompt = result.get("prompt")
            if isinstance(prompt, str) and prompt.strip() and source not in prompt:
                # GLM sometimes puts the discarded outfit back into the positive conditioning
                # as "instead of her navy coat". Keep literal lettering requested for the image.
                description = re.sub(r'"[^"]*"|“[^”]*”|「[^」]*」', "", prompt)
                comparison = re.search(r"\b(instead of|rather than|in place of|replacing (?:her|his|their|the) "
                                       r"(?:usual|previous|original|former))\b", description, re.I)
                if not comparison or attempt:
                    return prompt.strip()
                turns = [("system", "Rewrite the supplied draft as a standalone English positive image prompt. "
                          "Remove comparisons and every detail of the superseded appearance or scene. "
                          "Lead with the requested result. Keep visible details, requested lettering and any <Picture N> tokens. "
                          'Return only JSON: {"prompt":"..."}.'),
                         ("user", json.dumps({"directions":directions, "draft":prompt}, ensure_ascii=False))]
                continue
        except ValueError:
            pass
        if attempt == 0:
            turns[-1] = ("user", source + '\n\n{"prompt":"..."} の形式で、今回の画像の完成した描写だけを返してください。')
    raise EngineError("追加指示を反映した画像プロンプトを読み取れませんでした。")


def draw_portrait(conf, person, world, directions="", *, moss_refs=()):
    instruction = ("Write one English text-to-image prompt for a single character portrait based on the supplied profile. "
                   "Use the profile and setting as a baseline. Apply the user's visual directions for this image, including "
                   "requested changes to the outfit, expression, pose, framing, style, or background. Preserve the stated "
                   "age and all unspecified character traits. Default to a clear face and upper body on a simple background. "
                   "Include lettering only when requested. Depict only the selected character. "
                   "Do not use picture tokens or mention reference images. Output only the prompt.")
    if not moss_refs:
        instruction += " This is a new portrait from text alone."
    if moss_refs:
        instruction += "\n" + conf["moss_system"]
    elif conf["image_engine"] == "moss":
        instruction += " This first portrait has no reference image. Describe the character's appearance in words."
    elif conf["image_engine"] == "anima":
        instruction += "\n" + conf["anima_system"]
    elif conf["image_system"] != MINIMAX_DIRECTOR:
        instruction += "\nUse these style preferences where compatible with the directions for this image:\n" + conf["image_system"]
    source = character_context(person)
    if world:
        source += "\n舞台の世界観：" + world
    prompt = compose_image_prompt(conf, instruction, source, directions)
    filenames = [upload_ref(conf["image_url"], ident, subfolder="") for _, ident in moss_refs]
    image, _ = render_image(conf, prompt, 1024, 1024, filenames, has_directions=bool(directions))
    return image


def draw(conf, profile, history, description, size, *, scene=(), directions="", references=None, moss_refs=()):
    refs = references
    if refs is None:
        refs = moss_refs if conf["image_engine"] == "moss" else image_refs(profile, conf["image_engine"])
    prompt = scene_prompt(conf, profile, history, description, scene, directions, refs)
    return render_scene_image(conf, prompt, size, refs, has_directions=bool(directions))


def scene_prompt(conf, profile, history, description, scene, directions, refs, *, draft=""):
    moss = conf["image_engine"] == "moss"
    if conf["image_engine"] in ("minimax", "moss") and not refs:
        raise EngineError("キャラクター設定に参照画像を登録してください。")
    manifest = "\n".join(f"<Picture {i}> = {name}" for i, (name, _) in enumerate(refs, 1))
    source = [character_context(profile)]
    if moss:
        source.insert(0, "同じ人物を描いた参照画像の選択：" + "、".join(name for name, _ in refs))
    elif refs:
        source.insert(0, f"参照画像と人物の対応：\n{manifest}")
    if history:
        source.append("場面の状態を読み取るための会話履歴（古い順）：\n" + transcript(history))
    if scene:
        source.append("描きたい場面として選ばれた会話：\n" + transcript(scene))
    if description:
        source.append(("追加の演出指定：" if scene else "描きたい場面：") + marked_narration(description))
    if draft:
        source.append("現在の画像プロンプト案：\n" + draft)
    system_key = {"minimax": "image_system", "anima": "anima_system", "moss": "moss_system"}[conf["image_engine"]]
    instruction = conf[system_key] + "\n\n" + SCENE_RULE
    if draft:
        instruction += "\nRewrite the current draft for this scene. Preserve its requested details and style. Output the revised scene description only."
    try:
        text = compose_image_prompt(conf, instruction, "\n\n".join(source), directions)
    except EngineError as exc:
        raise EngineError(f"会話モデルで画像プロンプトを作成できませんでした。{exc}") from exc
    prompt = text
    if refs and not moss:
        used = [int(x) for x in re.findall(r"<Picture (\d+)>", text)]
        if any(i < 1 or i > len(refs) for i in used):
            raise EngineError("画像プロンプトに未登録の参照番号が含まれています。登録済みの人物を指定してください。")
        reference_map = "Character identity references:\n" + manifest
        if directions:
            prompt = text + "\n" + reference_map + "\nUse the references for character traits left unspecified in the scene."
        else:
            prompt = reference_map + "\nKeep the depicted characters recognizable from their own references.\nScene: " + text
    return prompt


def render_scene_image(conf, prompt, size, refs, *, has_directions=False, final_prompt=False):
    width, height = {"square": (1024, 1024), "wide": (1216, 832), "tall": (832, 1216)}[size]
    subfolder = "" if conf["image_engine"] == "moss" else "Lunaria"
    filenames = [upload_ref(conf["image_url"], ident, subfolder=subfolder) for _, ident in refs]
    return render_image(conf, prompt, width, height, filenames, has_directions=has_directions, final_prompt=final_prompt)
