"""Validate local connection settings and expose only non-secret values to the UI."""
from urllib.parse import urlsplit
import os
import sys
from pathlib import PureWindowsPath
import engine
from persona import ANIMA_DIRECTOR, DEFAULT_SYSTEM, MINIMAX_DIRECTOR, MOSS_DIRECTOR, SUGGEST_SYSTEM

EFFORT_LEVELS = ("server", "none", "low", "medium", "high")
DEFAULT_CHAT_DECODE_RETRIES = 5
MAX_CHAT_DECODE_RETRIES = 2**53 - 1
OLD_STORY_PROMPT_HASH = "a821add87bf6558302e58e19fd718c4681fe94a0f07d1f0376fba2dadbe09da1"


def defaults():
    return {**engine.REASONING_DEFAULTS, "provider": "abyss", "chat_url": os.getenv("ABYSS_URL", "http://127.0.0.1:8082/v1").rstrip("/"), "model": "",
            "deepseek_reply_repetition_penalty": None, "chat_timeout_seconds": None, "chat_decode_retries": None,
            "image_url": engine.COMFY_URL, "image_engine": "minimax", "anima_model": "hakushimixanima_v100.safetensors",
            "anima_text_encoder": "qwen_3_06b_base.safetensors", "anima_vae": "qwen_image_vae.safetensors",
            "anima_lora": "", "anima_lora_enabled": False, "anima_strength": 1.0, "anima_trigger": "", "anima_system": ANIMA_DIRECTOR,
            "api_key": "", "log_mode": False, "system": DEFAULT_SYSTEM, "image_system": MINIMAX_DIRECTOR,
            "moss_system": MOSS_DIRECTOR, "suggest_system": SUGGEST_SYSTEM}


def address(raw):
    if not isinstance(raw, str) or not raw.strip() or len(raw) > 2048:
        raise ValueError("接続先 URL を入力してください。")
    value = raw.strip().rstrip("/")
    parsed = urlsplit(value)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment
            or any(c.isspace() or ord(c) < 32 for c in value)):
        raise ValueError("接続先は http または https のベース URL で指定してください。")
    if parsed.port == 0:
        raise ValueError("ポート番号を確認してください。")
    return value


def update(current, body):
    conf = {**current}
    if "log_mode" in body:
        if not isinstance(body["log_mode"], bool):
            raise ValueError("通信ログの設定を確認してください。")
        conf["log_mode"] = body["log_mode"]
    conf["provider"] = body.get("provider", current["provider"])
    if conf["provider"] not in ("abyss", "comfy", "compatible", "ollama"):
        raise ValueError("会話エンジンを選択してください。")
    if "chat_timeout_seconds" in body:
        seconds = body["chat_timeout_seconds"]
        if seconds is not None and (type(seconds) is not int or not 1 <= seconds <= engine.MAX_TIMEOUT_SECONDS):
            raise ValueError(f"会話モデルのタイムアウトは 1〜{engine.MAX_TIMEOUT_SECONDS} 秒の整数で指定してください。")
        conf["chat_timeout_seconds"] = seconds
    if "chat_decode_retries" in body:
        retries = body["chat_decode_retries"]
        if retries is not None and (type(retries) is not int or not 0 <= retries <= MAX_CHAT_DECODE_RETRIES):
            raise ValueError("応答の自動リトライ回数は0以上の整数で指定してください。")
        conf["chat_decode_retries"] = retries
    if "deepseek_reply_repetition_penalty" in body:
        penalty = body["deepseek_reply_repetition_penalty"]
        if penalty is not None and (type(penalty) not in (int, float) or not 0 < penalty <= sys.float_info.max):
            raise ValueError("リピートペナルティは 0 より大きい有限の数値で指定してください。")
        conf["deepseek_reply_repetition_penalty"] = penalty
    for key in ("reasoning_effort", *engine.REASONING_DEFAULTS):
        if key in body and body[key] not in EFFORT_LEVELS:
            raise ValueError("思考強度はサーバーに任せる・オフ・低・中・高から選んでください。")
    for key in engine.REASONING_DEFAULTS:
        if key in body:
            conf[key] = body[key]
        elif "reasoning_effort" in body:
            conf[key] = body["reasoning_effort"]
    for k in ("chat_url", "image_url"):
        conf[k] = address(body.get(k, current[k]))
    if "image_engine" in body:
        if body["image_engine"] not in ("minimax", "anima", "moss"):
            raise ValueError("画像モデルを選択してください。")
        conf["image_engine"] = body["image_engine"]
    for key in ("anima_model", "anima_text_encoder", "anima_vae", "anima_lora"):
        if key not in body:
            continue
        value = body[key]
        if not isinstance(value, str) or len(value) > 512 or any(ord(c) < 32 for c in value):
            raise ValueError("Anima の各ファイルは ComfyUI 上のファイル名で指定してください。")
        value = value.strip()
        parts = value.replace("\\", "/").split("/")
        if (key != "anima_lora" or value) and (PureWindowsPath(value).drive or any(part in ("", ".", "..") for part in parts)):
            raise ValueError("Anima の各ファイルは ComfyUI 上の相対ファイル名で指定してください。")
        conf[key] = value
    if "anima_lora_enabled" in body:
        if not isinstance(body["anima_lora_enabled"], bool):
            raise ValueError("LoRA を使用するか選んでください。")
        conf["anima_lora_enabled"] = body["anima_lora_enabled"]
    elif "anima_lora" in body:
        conf["anima_lora_enabled"] = bool(conf["anima_lora"])
    if conf["anima_lora_enabled"] and not conf["anima_lora"]:
        raise ValueError("使用する LoRA のファイル名を指定してください。")
    if "anima_strength" in body:
        strength = body["anima_strength"]
        if type(strength) not in (int, float) or not -100 <= strength <= 100:
            raise ValueError("LoRA の強度は −100〜100 の数値で指定してください。")
        conf["anima_strength"] = strength
    if "anima_trigger" in body:
        trigger = body["anima_trigger"]
        if not isinstance(trigger, str) or len(trigger) > 500:
            raise ValueError("トリガーワードは500文字以内で入力してください。")
        conf["anima_trigger"] = trigger.strip()
    for k, label, limit in [("model", "モデル名", 250), ("system", "会話ルール", 8000),
                            ("image_system", "画像生成ルール", 8000), ("anima_system", "Anima の画像生成ルール", 8000),
                            ("moss_system", "SnapRef Moss の画像生成ルール", 8000),
                            ("suggest_system", "返信候補ルール", 8000)]:
        value = body.get(k, current[k])
        if k == "model" and conf["provider"] == "abyss" and value == "":
            conf[k] = ""
            continue
        if not isinstance(value, str) or not value.strip() or len(value) > limit:
            raise ValueError(f"{label}を1〜{limit}文字で入力してください。")
        conf[k] = value.strip()
    if conf["chat_url"] != current["chat_url"] or conf["provider"] != current["provider"] or body.get("clear_key"):
        conf["api_key"] = ""
    if body.get("api_key") and conf["provider"] in ("abyss", "compatible"):
        key = body["api_key"]
        if not isinstance(key, str) or len(key) > 4096 or not key.strip().isascii() or any(ord(c) < 33 or ord(c) > 126 for c in key.strip()):
            raise ValueError("API キーの形式を確認してください。")
        conf["api_key"] = key.strip()
    return conf


def public(conf):
    return {**{k: v for k, v in conf.items() if k != "api_key"}, "has_key": bool(conf["api_key"]),
            "default_chat_timeout_seconds": engine.CHAT_TIMEOUT, "default_comfy_timeout_seconds": engine.TIMEOUT,
            "max_timeout_seconds": engine.MAX_TIMEOUT_SECONDS,
            "default_chat_decode_retries": DEFAULT_CHAT_DECODE_RETRIES,
            "max_chat_decode_retries": MAX_CHAT_DECODE_RETRIES,
            "default_system": DEFAULT_SYSTEM, "default_image_system": MINIMAX_DIRECTOR,
            "default_anima_system": ANIMA_DIRECTOR, "default_moss_system": MOSS_DIRECTOR,
            "default_suggest_system": SUGGEST_SYSTEM, "default_model": engine.CHAT_MODEL, "workflow": engine.WORKFLOW.name}
