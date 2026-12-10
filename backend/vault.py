"""The files agents collect for a move (nginx configs, .env, certbot renewal settings), kept sealed and opened by a password.

The hub stores what each agent sends as it comes: a box sealed with the hub's public key (adapter/sealbox.py), one
file per host in <TRACKER_DATA_DIR>/secrets/. The private key is in SECRETS_VAULT, locked under a password that is
not the Cloudflare Access login. unlock() opens it into memory for SESSION_S and hands out a token; read() opens the
stored boxes with it. Nothing opened is written anywhere or logged. Wrong passwords are counted for the whole hub
(behind the front every request comes from one address): MAX_FAILURES within LOCKOUT_S and the door stays shut until
the oldest of them is LOCKOUT_S old.
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import threading
import time
import urllib.parse
import urllib.request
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

_lock = threading.Lock()
_sessions: dict[str, tuple[float, object]] = {}     # token -> (expires at, private key)
_failures: list[float] = []


class Locked(Exception):
    """Too many wrong passwords: the message says for how long."""


class NoSession(Exception):
    pass


def configured() -> bool:
    return bool(os.environ.get("SECRETS_VAULT", "").strip())


def _dir() -> Path:
    return Path(os.environ.get("TRACKER_DATA_DIR", "/data")) / "secrets"


def _stored(host: str) -> dict | None:
    try:
        return json.loads((_dir() / f"{host}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _store(host: str, record: dict) -> None:
    folder = _dir()
    folder.mkdir(mode=0o700, exist_ok=True)
    temporary = folder / f"{host}.tmp"
    temporary.write_text(json.dumps(record), encoding="utf-8")
    temporary.replace(folder / f"{host}.json")


def pull_one(host: str, base: str, now: float | None = None) -> bool:
    """Ask one agent for its box; True when a new one was stored. A silent agent keeps the box it sent last."""
    known = _stored(host) or {}
    url = f"{base}/v2/agent/secrets" + (f"?since={urllib.parse.quote(known['version'])}" if known.get("version") else "")
    try:
        with urllib.request.urlopen(urllib.request.Request(url), timeout=TIMEOUT_S) as response:  # noqa: S310 - our own AGENTS
            answer = json.loads(response.read().decode("utf-8"))
    except Exception as error:
        log.warning("secrets: %s did not answer: %s", host, type(error).__name__)
        return False
    if not answer.get("enabled") or not answer.get("box"):
        return False
    _store(host, {"version": answer.get("version"), "changedAt": answer.get("changedAt"), "box": answer["box"],
                  "receivedAt": time.time() if now is None else now})
    return True


def watch(stop: threading.Event) -> None:
    while not stop.is_set():
        for host, base in live.agents().items():
            try:
                pull_one(host, base)
            except OSError:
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


def read(token: str, now: float | None = None) -> dict:
    """Every host's projects and files, opened. Raises NoSession for a missing, wrong or expired token."""
    now = time.time() if now is None else now
    with _lock:
        expires, private = _sessions.get(token, (0.0, None))
        if expires <= now:
            _sessions.pop(token, None)
            raise NoSession
    hosts = []
    for host in live.agents():
        record = _stored(host)
        if not record:
            hosts.append({"host": host, "receivedAt": None, "changedAt": None, "projects": [], "error": "nothing received yet"})
            continue
        try:
            projects = json.loads(sealbox.unseal(private, record["box"]))
            error = None
        except (InvalidTag, ValueError, KeyError):
            projects, error = [], "sealed for another key: the agent has an old SECRETS_PUBKEY"
        hosts.append({"host": host, "receivedAt": record.get("receivedAt"), "changedAt": record.get("changedAt"),
                      "projects": projects, "error": error})
    return {"expiresAt": expires, "hosts": hosts}


def reset() -> None:
    """Tests only."""
    with _lock:
        _sessions.clear()
        _failures.clear()
