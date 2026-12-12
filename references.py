"""Validate generated images and normalize user-provided character portraits."""
import base64
import binascii
import hashlib
import io
import os
import re
import tempfile
from pathlib import Path
from PIL import Image, ImageOps, UnidentifiedImageError

ID = re.compile(r"[0-9a-f]{64}")
MAX_BYTES = 12 * 1024 * 1024


def validate_generated_png(raw):
    # verify() checks chunk CRCs but stops at IEND and does not decode pixels.
    try:
        if not raw.endswith(b"\x00\x00\x00\x00IEND\xaeB\x60\x82"):
            raise ValueError
        with Image.open(io.BytesIO(raw), formats=("PNG",)) as image:
            image.verify()
        with Image.open(io.BytesIO(raw), formats=("PNG",)) as image:
            image.load()
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
        raise ValueError("生成画像を PNG として読み取れません。SaveImage ノードを確認してください。") from exc


def normalized_png(raw, *, preserve_alpha=False):
    if len(raw) > MAX_BYTES:
        raise ValueError("画像は12 MB以内で選んでください。")
    try:
        with Image.open(io.BytesIO(raw)) as original:
            if original.format not in ("PNG", "JPEG", "WEBP") or original.width * original.height > 32_000_000:
                raise ValueError("3200万画素以内の PNG・JPEG・WebP を選んでください。")
            src = ImageOps.exif_transpose(original)
            src.thumbnail((1536, 1536), Image.Resampling.LANCZOS)
            img = src.convert("RGBA")
            if not preserve_alpha or img.getchannel("A").getextrema()[0] == 255:
                flat = Image.new("RGB", img.size, "white")
                flat.paste(img, mask=img.getchannel("A"))
                img = flat
            out = io.BytesIO()
            img.save(out, "PNG")
    except (OSError, UnidentifiedImageError, Image.DecompressionBombError) as exc:
        raise ValueError("画像を読み取れません。PNG・JPEG・WebP を選んでください。") from exc
    return out.getvalue()


def store(folder, encoded, *, preserve_alpha=False):
    if not isinstance(encoded, str) or len(encoded) > 4 * ((MAX_BYTES + 2) // 3):
        raise ValueError("画像は12 MB以内で選んでください。")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("画像データを読み取れません。") from exc
    return store_png(folder, normalized_png(raw, preserve_alpha=preserve_alpha))


def store_png(folder, data):
    ident = hashlib.sha256(data).hexdigest()
    path = folder / (ident + ".png")
    if not path.exists():
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(dir=folder, delete=False) as f:
                tmp = Path(f.name)
                f.write(data)
            os.replace(tmp, path)
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
    return ident


def validate(folder, ident):
    if ident == "":
        return ""
    if not isinstance(ident, str) or not ID.fullmatch(ident) or not (folder / (ident + ".png")).is_file():
        raise ValueError("参照画像が見つかりません。画像を登録し直してください。")
    return ident
