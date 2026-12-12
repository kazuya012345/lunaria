"""Cancel only the HTTP connection and worker for the selected chat turn."""
import io
import os
import socket
import threading
import time
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from http.client import HTTPResponse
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


class _CancellableReader(io.RawIOBase):
    """Bound Windows recv waits without shortening the configured idle timeout."""

    def __init__(self, sock, stream, job):
        self.sock = sock
        self.stream = stream  # Keep the socket alive after urllib closes its connection.
        self.job = job

    def readable(self):
        return True

    def readinto(self, buffer):
        # A timeout on socket.makefile() would permanently disable further reads.
        # Poll the socket directly, including during header and chunked body reads.
        timeout = self.sock.gettimeout()
        deadline = None if timeout is None else time.monotonic() + timeout
        try:
            while True:
                self.job.check()
                remaining = 0.1 if deadline is None else deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("timed out")
                self.sock.settimeout(min(0.1, remaining))
                try:
                    return self.sock.recv_into(buffer)
                except TimeoutError:
                    continue
        finally:
            self.sock.settimeout(timeout)

    def close(self):
        self.stream.close()
        super().close()


class _WatchConnection:
    def do_open(self, connection, req, **kwargs):
        job = _current.get()

        class Response(HTTPResponse):
            def __init__(self, sock, *args, **kwargs):
                super().__init__(sock, *args, **kwargs)
                self.fp = io.BufferedReader(_CancellableReader(sock, self.fp, job))

        class Connection(connection):
            # Winsock shutdown() alone does not reliably wake a waiting reader.
            if os.name == "nt":
                response_class = Response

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
