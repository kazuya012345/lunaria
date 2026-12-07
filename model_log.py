"""Local, human-readable transcripts of individual model operations."""
import json
import logging
import os
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from http.client import IncompleteRead


current = ContextVar("model_log", default=None)


class Transcript:
    def __init__(self, file, key):
        self.file = file
        self.key = key
        self.failed = False

    def write(self, text):
        if self.failed:
            return
        if isinstance(text, bytes):
            text = text.decode("utf-8", errors="backslashreplace")
        if self.key:
            text = text.replace(json.dumps(self.key)[1:-1], "[REDACTED]").replace(self.key, "[REDACTED]")
        try:
            self.file.write(text)
            self.file.flush()
        except (OSError, UnicodeError):
            self.failed = True
            logging.exception("Model log write failed")

    def section(self, label, value=""):
        if not isinstance(value, str):
            value = json.dumps(value, ensure_ascii=False, indent=2)
        self.write(f"\n--- {label} ---\n{value}\n")

    @property
    def hint(self):
        return f"\nログ: {self.file.name}"


class LoggedResponse:
    """Tee the HTTP body before either the JSON or streaming parser reads it."""
    def __init__(self, response, log):
        self.response = response
        self.headers = response.headers
        self.log = log

    def read(self):
        try:
            raw = self.response.read()
        except IncompleteRead as exc:
            self.log.write(exc.partial)
            raise
        self.log.write(raw)
        return raw

    def __iter__(self):
        try:
            for line in self.response:
                self.log.write(line)
                yield line
        except IncompleteRead as exc:
            self.log.write(exc.partial)
            raise


@contextmanager
def operation(data_dir, kind, conf, *, room=None, message=None):
    if not conf.get("log_mode", False):
        yield None
        return
    started = datetime.now().astimezone()
    folder = data_dir / "logs"
    path = folder / f"{started:%Y%m%d-%H%M%S-%f}_{kind}_{uuid.uuid4().hex[:12]}.log"
    log = None
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        file = open(path, "x", encoding="utf-8", errors="backslashreplace",
                    opener=lambda name, flags: os.open(name, flags, 0o600))
        log = Transcript(file, conf.get("api_key"))
    except OSError:
        logging.exception("Could not open model log %s", path)
    token = current.set(log)
    try:
        if log:
            log.section("開始", {"time": started.isoformat(), "operation": kind, "provider": conf["provider"],
                               "model": conf["model"], "room": room, "message": message})
        yield log
    except Exception as exc:
        if log:
            detail = f"{type(exc).__name__}: {exc}"
            if exc.__cause__ is not None:
                cause = exc.__cause__
                detail += f"\n原因: {type(cause).__name__}: {cause}"
            log.section("エラー", detail)
        raise
    else:
        if log:
            log.section("完了", datetime.now().astimezone().isoformat())
    finally:
        current.reset(token)
        if log:
            try:
                log.file.close()
            except OSError:
                logging.exception("Could not close model log %s", path)
