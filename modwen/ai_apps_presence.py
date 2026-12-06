"""Which AI apps are connected right now: a tiny presence file per running MCP helper.

The helper (``modwen mcp``) writes ``<data folder>/ai_apps/<pid>.json`` while it runs and refreshes it every few
seconds; the app lists the files that are still fresh. A file holds only what the client calls itself (name, title,
version), when it connected, when it last called a tool, and how many calls it made. Never a tool name, an argument,
a query or anything from a meeting. Every failure here is swallowed: presence must never change a reply.

Nothing heavy is imported here, because the helper must start fast.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from modwen.mcp_server import clean

log = logging.getLogger("modwen.mcp")

BEAT = 20  # seconds between refreshes of the file's modified time
TTL = 60  # a file older than this is a helper that is gone
STALE = 3600  # a file older than this is deleted by the reader (a killed helper left it)
MAX_FILES = 50
MAX_BYTES = 4096
MAX_TEXT = 60
MAX_STAMP = 40
FOLDER = "ai_apps"
KNOWN = {"claude-ai": "Claude Desktop", "claude-code": "Claude Code"}


def text(value: Any) -> str:
    """A client-supplied string made safe to store and show: invisible and control characters gone, whitespace
    collapsed, at most ``MAX_TEXT`` characters. Anything that is not a string becomes ""."""
    return text_any(value)[:MAX_TEXT].strip()


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Presence:
    """The helper's presence file. ``folder`` is the data folder, or a function that returns it."""

    def __init__(self, folder: Path | Callable[[], Path]):
        self._folder = folder
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._pid = os.getpid()
        self._info = {"client": "", "title": "", "version": ""}
        self._connected = _now()
        self._last: str | None = None
        self._calls = 0
        self._written = False
        self._closed = False
        self._resolved: Path | None = None

    # --- paths
    def _dir(self) -> Path:
        """The ``ai_apps`` folder, worked out once: the heartbeat must not re-read the config every few seconds."""
        if self._resolved is None:
            base = self._folder() if callable(self._folder) else self._folder
            self._resolved = Path(base) / FOLDER
        return self._resolved

    def _path(self) -> Path:
        return self._dir() / f"{self._pid}.json"

    # --- writing
    def _write(self) -> None:
        """Write the file atomically. Never creates the data folder, only the ``ai_apps`` folder inside it."""
        try:
            d = self._dir()
            if not d.parent.is_dir() or self._closed:
                return
            d.mkdir(exist_ok=True)
            body = {**self._info, "connected_at": self._connected, "last_call_at": self._last,
                    "calls": self._calls, "pid": self._pid}
            tmp = d / f"{self._pid}.json.tmp"
            tmp.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, d / f"{self._pid}.json")
            self._written = True
        except Exception as exc:
            log.debug("presence not written (%s)", type(exc).__name__)

    def hello(self, client_info: Any) -> None:
        """The client introduced itself (``initialize``)."""
        try:
            info = client_info if isinstance(client_info, dict) else {}
            with self._lock:
                self._info = {"client": text(info.get("name")), "title": text(info.get("title")),
                              "version": text(info.get("version"))}
                self._write()
        except Exception as exc:
            log.debug("presence hello failed (%s)", type(exc).__name__)

    def ensure(self) -> None:
        """A request arrived: make sure a file exists, for a client that never sent ``initialize``."""
        try:
            with self._lock:
                if not self._written:
                    self._write()
        except Exception as exc:
            log.debug("presence ensure failed (%s)", type(exc).__name__)

    def called(self) -> None:
        """One ``tools/call`` arrived, whatever came of it. Only the count and the time are kept."""
        try:
            with self._lock:
                self._calls += 1
                self._last = _now()
                self._write()
        except Exception as exc:
            log.debug("presence called failed (%s)", type(exc).__name__)

    # --- heartbeat
    def _beat(self) -> None:
        try:
            with self._lock:
                if not self._written:
                    return
                path = self._path()
                if path.is_file():
                    os.utime(path)
                else:
                    self._write()
        except Exception as exc:
            log.debug("presence beat failed (%s)", type(exc).__name__)

    def _run(self) -> None:
        while not self._stop.wait(BEAT):
            self._beat()

    def start(self) -> None:
        try:
            if self._thread is None and not self._closed:
                self._thread = threading.Thread(target=self._run, name="modwen-presence", daemon=True)
                self._thread.start()
        except Exception as exc:
            log.debug("presence start failed (%s)", type(exc).__name__)

    def close(self) -> None:
        """Stop the heartbeat and delete the file. Safe to call twice."""
        try:
            self._stop.set()
            with self._lock:
                self._closed = True
                path = self._path()
                path.unlink(missing_ok=True)
                (path.parent / f"{self._pid}.json.tmp").unlink(missing_ok=True)
        except Exception as exc:
            log.debug("presence close failed (%s)", type(exc).__name__)


# ----------------------------------------------------------------------------------------------- reader
def _stamp(value: Any) -> str:
    s = text_any(value)
    return s if len(s) <= MAX_STAMP else ""


def text_any(value: Any) -> str:
    """Like ``text`` but without the 60-character cut (timestamps are checked against their own limit)."""
    if not isinstance(value, str):
        return ""
    s = "".join(c for c in clean(value) if c.isspace() or c.isprintable())
    return " ".join(s.split())


def live_clients(data_folder: Any, now: float | None = None) -> list[dict]:
    """The AI apps whose helper is running: one entry per fresh presence file. Trusts nothing in the folder and
    never raises."""
    try:
        now = time.time() if now is None else now
        d = Path(data_folder) / FOLDER
        if not d.is_dir():
            return []
        out: list[dict] = []
        with os.scandir(d) as it:
            entries = [e for _, e in zip(range(MAX_FILES), (e for e in it if e.name.endswith(".json")))]
        for e in entries:
            try:
                st = e.stat()
                age = now - st.st_mtime
                if age > STALE:
                    Path(e.path).unlink(missing_ok=True)
                    continue
                if age > TTL or not e.is_file() or st.st_size > MAX_BYTES:
                    continue
                obj = json.loads(Path(e.path).read_text(encoding="utf-8"))
                if not isinstance(obj, dict):
                    continue
                client, title = text(obj.get("client")), text(obj.get("title"))
                calls = obj.get("calls")
                last = _stamp(obj.get("last_call_at"))
                out.append({"name": title or KNOWN.get(client, client),
                            "connected_at": _stamp(obj.get("connected_at")),
                            "last_call_at": last or None,
                            "calls": calls if isinstance(calls, int) and not isinstance(calls, bool)
                            and calls >= 0 else 0})
            except Exception as exc:
                log.debug("presence file skipped (%s)", type(exc).__name__)
        return sorted(out, key=lambda c: c["connected_at"])
    except Exception as exc:
        log.debug("presence listing failed (%s)", type(exc).__name__)
        return []
