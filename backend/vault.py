"""The files agents collect for a move (nginx configs, .env, certbot renewal settings), kept sealed and opened by a password.

The hub stores what each agent sends as it comes: boxes sealed with the hub's public key (adapter/sealbox.py), in
<TRACKER_DATA_DIR>/secrets/<host>/. Nothing is ever dropped by itself: a silent agent, a host taken out of AGENTS, a
project or a file gone from the server all stay, marked with when they were last there. Only a person deletes, with
the password open. The hub cannot read the boxes without the password, so it keeps every new box (one per change on
the server) and merges them when someone opens the tab; that merge is sealed again as one box and replaces them.

The private key is in SECRETS_VAULT, locked under a password that is not the Cloudflare Access login. unlock() opens
it into memory for SESSION_S and hands out a token; read() and delete() need it. Nothing opened is written in the
clear or logged. Wrong passwords are counted for the whole hub (behind the front every request comes from one
address): MAX_FAILURES within LOCKOUT_S and the door stays shut until the oldest of them is LOCKOUT_S old.
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import shutil
import threading
import time
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

from cryptography.exceptions import InvalidTag

from adapter import sealbox
from backend import live

log = logging.getLogger("daedalus.vault")

SESSION_S = 600
PULL_EVERY_S = 600
MAX_FAILURES = 5
LOCKOUT_S = 900
TIMEOUT_S = 15

_lock = threading.Lock()            # sessions and failures
_files = threading.RLock()          # the folder: the puller and a person must not rewrite it at the same time
_sessions: dict[str, tuple[float, object]] = {}     # token -> (expires at, private key)
_failures: list[float] = []


class Locked(Exception):
    """Too many wrong passwords: the message says for how long."""


class NoSession(Exception):
    pass


class NotFound(Exception):
    pass


def configured() -> bool:
    return bool(os.environ.get("SECRETS_VAULT", "").strip())


def _root() -> Path:
    return Path(os.environ.get("TRACKER_DATA_DIR", "/data")) / "secrets"


def _iso(unix: float) -> str:
    return datetime.fromtimestamp(unix, UTC).isoformat(timespec="seconds")


def _host_dir(host: str) -> Path:
    if not host or "/" in host or host.startswith(".") or "\0" in host:
        raise NotFound
    return _root() / host


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data), encoding="utf-8")
    temporary.replace(path)


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _boxes(folder: Path) -> list[Path]:
    """base.json (the last merge) first, then what came after it, oldest first."""
    found = sorted(folder.glob("box-*.json"))
    return ([folder / "base.json"] if (folder / "base.json").exists() else []) + found


def pull_one(host: str, base: str, now: float | None = None) -> bool:
    """Ask one agent for its box; True when a new one was stored. Silence changes nothing that is stored."""
    now = time.time() if now is None else now
    folder = _host_dir(host)
    with _files:
        state = _read_json(folder / "state.json")
    url = f"{base}/v2/agent/secrets" + (f"?since={urllib.parse.quote(state['version'])}" if state.get("version") else "")
    try:
        with urllib.request.urlopen(urllib.request.Request(url), timeout=TIMEOUT_S) as response:  # noqa: S310 - our own AGENTS
            answer = json.loads(response.read().decode("utf-8"))
    except Exception as error:
        log.warning("secrets: %s did not answer: %s", host, type(error).__name__)
        return False
    if not answer.get("enabled"):
        return False
    with _files:
        state = _read_json(folder / "state.json") | {"lastContact": now}
        fresh = bool(answer.get("box")) and answer.get("version") != state.get("version")
        if fresh:
            stamp = int(now * 1000)
            while (folder / f"box-{stamp:015d}.json").exists():
                stamp += 1          # two boxes in one millisecond: the second must not overwrite the first
            _write(folder / f"box-{stamp:015d}.json",
                   {"box": answer["box"], "changedAt": answer.get("changedAt") or _iso(now), "receivedAt": now})
            state |= {"version": answer.get("version"), "changedAt": answer.get("changedAt")}
        _write(folder / "state.json", state)
    return fresh


def watch(stop: threading.Event) -> None:
    while not stop.is_set():
        for host, base in live.agents().items():
            try:
                pull_one(host, base)
            except (OSError, NotFound):
                log.exception("secrets: could not store %s", host)
        stop.wait(PULL_EVERY_S)


def unlock(password: str, now: float | None = None) -> tuple[str, float]:
    """(token, expires at). Raises sealbox.WrongPassword or Locked."""
    now = time.time() if now is None else now
    with _lock:
        _failures[:] = [t for t in _failures if now - t < LOCKOUT_S]
        if len(_failures) >= MAX_FAILURES:
            raise Locked(f"too many wrong passwords: try again in {int(LOCKOUT_S - (now - _failures[0])) // 60 + 1} min")
    try:
        private = sealbox.open_vault(os.environ.get("SECRETS_VAULT", ""), password)
    except sealbox.WrongPassword:
        with _lock:
            _failures.append(now)
        raise
    token = secrets.token_urlsafe(32)
    with _lock:
        for old in [t for t, (expires, _) in _sessions.items() if expires <= now]:
            del _sessions[old]
        _sessions[token] = (now + SESSION_S, private)
    return token, now + SESSION_S


def lock(token: str) -> None:
    with _lock:
        _sessions.pop(token, None)


def _session(token: str, now: float) -> tuple[float, object]:
    with _lock:
        expires, private = _sessions.get(token, (0.0, None))
        if expires <= now:
            _sessions.pop(token, None)
            raise NoSession
    return expires, private


def merge(projects: dict, box: list[dict], at: str) -> dict:
    """One more box from the agent on top of what is known: new text replaces old, and whatever the box no longer
    has is kept and marked gone since `at`. A project the agent cannot see says nothing about its files."""
    present = set()
    for item in box:
        present.add(item["path"])
        known = projects.setdefault(item["path"], {"name": item["name"], "path": item["path"], "files": {}})
        known.update(name=item["name"], note=item.get("note"), goneAt=None)
        if item.get("note"):
            continue
        for rel, text in item.get("files", {}).items():
            old = known["files"].get(rel)
            if not old or old["text"] != text:
                known["files"][rel] = {"text": text, "since": at, "goneAt": None}
            else:
                old["goneAt"] = None
        for rel, old in known["files"].items():
            if rel not in item.get("files", {}) and not old.get("goneAt"):
                old["goneAt"] = at
    for path, known in projects.items():
        if path not in present and not known.get("goneAt"):
            known["goneAt"] = at
    return projects


def _load(folder: Path, private) -> tuple[dict, str | None]:
    """The host's merged projects, folding every stored box in, and compacting them into base.json."""
    projects: dict = {}
    error = None
    boxes = _boxes(folder)
    for path in boxes:
        record = _read_json(path)
        try:
            plain = json.loads(sealbox.unseal(private, record["box"]))
        except (InvalidTag, ValueError, KeyError):
            error = "a box sealed for another key was skipped: an agent has an old SECRETS_PUBKEY"
            continue
        if path.name == "base.json":
            projects = plain
        else:
            merge(projects, plain, record.get("changedAt") or _iso(record.get("receivedAt", 0)))
    if len(boxes) > 1 or (boxes and boxes[0].name != "base.json"):
        _save(folder, projects, private)
    return projects, error


def _save(folder: Path, projects: dict, private) -> None:
    """Seal the merged state again as base.json and drop the boxes it came from."""
    public = sealbox.public_of(os.environ.get("SECRETS_VAULT", ""))
    _write(folder / "base.json", {"box": sealbox.seal(public, json.dumps(projects).encode())})
    for path in folder.glob("box-*.json"):
        path.unlink(missing_ok=True)


def _public_project(project: dict) -> dict:
    files = [{"path": rel, **f} for rel, f in sorted(project.get("files", {}).items())]
    return {"name": project["name"], "path": project["path"], "note": project.get("note"), "goneAt": project.get("goneAt"),
            "files": files}


def read(token: str, now: float | None = None) -> dict:
    """Every host ever stored, with its projects and files opened. Raises NoSession for a missing, wrong or old token."""
    now = time.time() if now is None else now
    expires, private = _session(token, now)
    agents = live.agents()
    hosts = []
    with _files:
        stored = sorted(p.name for p in _root().iterdir() if p.is_dir()) if _root().is_dir() else []
        for host in list(dict.fromkeys([*agents, *stored])):
            folder = _root() / host
            state = _read_json(folder / "state.json")
            projects, error = _load(folder, private) if folder.is_dir() else ({}, None)
            if not folder.is_dir():
                error = "nothing received yet"
            hosts.append({"host": host, "watched": host in agents, "lastContact": state.get("lastContact"),
                          "changedAt": state.get("changedAt"), "error": error,
                          "projects": [_public_project(p) for _, p in sorted(projects.items())]})
    return {"expiresAt": expires, "hosts": hosts}


def delete(token: str, host: str, project: str | None = None, file: str | None = None, now: float | None = None) -> None:
    """Forget a whole host, one project of it (by its path) or one file. The fact is logged, never the content.
    What still exists on the server comes back with the agent's next change there."""
    now = time.time() if now is None else now
    _, private = _session(token, now)
    folder = _host_dir(host)
    with _files:
        if not folder.is_dir():
            raise NotFound
        if project is None:
            shutil.rmtree(folder)
        else:
            projects, _ = _load(folder, private)
            if project not in projects or (file is not None and file not in projects[project]["files"]):
                raise NotFound
            if file is None:
                del projects[project]
            else:
                del projects[project]["files"][file]
            _save(folder, projects, private)
    log.info("secrets: deleted host=%s project=%s file=%s", host, project or "*", file or "*")


def reset() -> None:
    """Tests only."""
    with _lock:
        _sessions.clear()
        _failures.clear()
