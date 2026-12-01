"""Shared plumbing for the CLI and the resident daemon: paths, index store, socket client."""
from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import sys
import time
from urllib.parse import urlsplit

from .index import Index, build_from_dir

INDEX_DIR = os.environ.get("M4_INDEX_DIR", "/app/index")
SOCK = os.environ.get("M4_SOCK", "/tmp/m4_agent.sock")
DEFAULT_CORPUS = os.environ.get("M4_CORPUS", "/app/corpus")


def _key(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:14]


def dir_index_path(corpus: str) -> str:
    return os.path.join(INDEX_DIR, f"dir_{_key(os.path.abspath(corpus))}.json")


def web_index_path(url: str) -> str:
    return os.path.join(INDEX_DIR, f"web_{_key(urlsplit(url).netloc.lower())}.json")


def ensure_dirs():
    try:
        os.makedirs(INDEX_DIR, exist_ok=True)
    except OSError:
        pass


def log_line(name: str, msg: str):
    try:
        with open(os.path.join(INDEX_DIR, name), "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
    except OSError:
        pass


def set_current(source: str, mode: str):
    try:
        tmp = os.path.join(INDEX_DIR, "current.json.tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"source": source, "mode": mode}, fh)
        os.replace(tmp, os.path.join(INDEX_DIR, "current.json"))
    except OSError:
        pass


def get_current() -> dict:
    try:
        with open(os.path.join(INDEX_DIR, "current.json"), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def has_files(path: str) -> bool:
    try:
        for _, _, files in os.walk(path):
            if files:
                return True
    except OSError:
        pass
    return False


def build_dir_index(corpus: str) -> Index:
    idx = build_from_dir(corpus)
    ensure_dirs()
    try:
        idx.save(dir_index_path(corpus))
    except OSError:
        pass
    return idx


def load_dir_index(corpus: str) -> Index:
    path = dir_index_path(corpus)
    if os.path.exists(path):
        try:
            return Index.load(path)
        except Exception:
            pass
    return build_dir_index(corpus)


# -- socket client -----------------------------------------------------------

def request(payload: dict, timeout: float = 25.0, connect_timeout: float = 1.0) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(connect_timeout)
        s.connect(SOCK)
        s.settimeout(timeout)
        s.sendall(json.dumps(payload).encode("utf-8") + b"\n")
        buf = b""
        while not buf.endswith(b"\n"):
            part = s.recv(65536)
            if not part:
                break
            buf += part
    return json.loads(buf.decode("utf-8"))


def ping(timeout: float = 2.0) -> dict | None:
    try:
        return request({"op": "ping"}, timeout=timeout)
    except Exception:
        return None


def spawn_daemon():
    """Start the resident model service, detached, so it outlives this exec."""
    ensure_dirs()
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    try:
        log = open(os.path.join(INDEX_DIR, "daemon.log"), "ab")
    except OSError:
        log = subprocess.DEVNULL
    return subprocess.Popen([sys.executable, os.path.join(here, "m4", "daemon.py")], stdin=subprocess.DEVNULL,
                            stdout=log, stderr=log, start_new_session=True, close_fds=True, cwd=here,
                            env=dict(os.environ, PYTHONUNBUFFERED="1"))


def wait_ready(max_wait: float, proc=None) -> dict | None:
    """Wait until the daemon answers and has finished (or given up on) loading the model.
    Stops early if the daemon process we started has died."""
    t_end = time.time() + max_wait
    state = None
    while time.time() < t_end:
        state = ping()
        if state and state.get("llm") != "loading":
            return state
        if proc is not None and proc.poll() is not None and not state:
            time.sleep(0.5)
            return ping()
        time.sleep(1.0)
    return state
