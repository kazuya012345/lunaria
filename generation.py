"""Cancel only the HTTP connection and worker for the selected chat turn."""
import socket
import threading
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from urllib.request import HTTPHandler, HTTPSHandler


class Cancelled(Exception):
    pass


class Job:
    def __init__(self):
        self.cancelled = threading.Event()
        self.socket = None

    def check(self):
        if self.cancelled.is_set():
            raise Cancelled("生成をキャンセルしました。")


_current = ContextVar("generation_job", default=None)
_lock = threading.Lock()
_jobs = {}


@contextmanager
def active(message):
    job = Job()
    with _lock:
        _jobs[message] = job
    token = _current.set(job)
    try:
        yield
    finally:
        _current.reset(token)
        with _lock:
            if _jobs.get(message) is job:
                del _jobs[message]


def cancel(message):
    with _lock:
        job = _jobs.get(message)
        if job:
            job.cancelled.set()
            if job.socket is not None:
                with suppress(OSError):
                    job.socket.shutdown(socket.SHUT_RDWR)


class _WatchConnection:
    def do_open(self, connection, req, **kwargs):
        job = _current.get()

        class Connection(connection):
            def connect(self):
                super().connect()
                with _lock:
                    job.check()
                    job.socket = self.sock

        return super().do_open(Connection, req, **kwargs)


class _HTTP(_WatchConnection, HTTPHandler):
    pass


class _HTTPS(_WatchConnection, HTTPSHandler):
    pass


def handlers():
    job = _current.get()
    if job is None:
        return ()
    job.check()
    return _HTTP(), _HTTPS()


def check():
    job = _current.get()
    if job is not None:
        job.check()
