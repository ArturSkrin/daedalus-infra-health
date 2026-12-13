"""The files a move to a new server needs and git does not keep: nginx configs, .env files, certbot's renewal settings.

Projects are the host's compose projects, found by the label com.docker.compose.project.working_dir. Their folders,
/etc/nginx and /etc/letsencrypt are read through read-only mounts under /hostfs (roles/daedalus_agent in Ansible-vps
mounts only what it is told to). A project whose folder is not mounted is listed with a note, never left out.

Never read: certificates and private keys (live/, archive/, keys/, accounts/, *.pem but ssl-dhparams.pem, *.key, *.crt).
Everything is sealed with the hub's public key (adapter/sealbox.py) before it leaves this module; the agent keeps
only the box, re-sealed when the files change, and the hub asks with ?since=<version> to get nothing when they did not.
Off unless SECRETS_PUBKEY is set.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

from adapter import docker_source, sealbox

HOSTFS = "/hostfs"
HOST_DIRS = ("/etc/nginx", "/etc/letsencrypt")
EVERY_S = 300
MAX_DEPTH = 5
MAX_BYTES = 256_000
MAX_FILES = 300                 # per project: a folder that matches more than this is not a config folder
SKIP_DIRS = {".git", "node_modules", "vendor", ".venv", "venv", "__pycache__", "site-packages", ".cache", ".next", "dist",
             "live", "archive", "keys", "accounts"}          # the last four are certbot's certificates and keys
NOT_REAL = ("example", "sample", "template", "dist", "defaults")
KEYLIKE = (".pem", ".key", ".crt", ".csr", ".p12", ".pfx", ".der")
NGINX_DIRS = {"conf.d", "sites-available", "sites-enabled", "snippets"}

_lock = threading.Lock()
_state: dict = {"at": float("-inf"), "digest": "", "version": "", "box": "", "changedAt": None}


def wanted(rel: str, nginx: bool = False) -> bool:
    """Is this file, by its path inside a project (or /etc/nginx when nginx is set), one to keep?"""
    parts = rel.lower().split("/")
    name, parents = parts[-1], parts[:-1]
    if any(p in SKIP_DIRS for p in parents):
        return False
    if name in ("options-ssl-nginx.conf", "ssl-dhparams.pem"):
        return True
    if name.endswith(KEYLIKE):
        return False
    if name == ".env" or name.endswith(".env") or name.startswith(".env."):
        return not any(word in name for word in NOT_REAL)
    if parents and parents[-1] == "renewal" and name.endswith(".conf"):
        return True                         # certbot's renewal settings: how to get the same certificates again
    nginx = nginx or name.startswith("nginx") or any("nginx" in p for p in parents)
    return nginx and (name.endswith((".conf", ".template")) or bool(parents and parents[-1] in NGINX_DIRS))


def read_tree(root: Path, nginx: bool = False) -> dict[str, str]:
    """rel path -> text of every wanted file under root. A symlink is kept as where it points (sites-enabled)."""
    found: dict[str, str] = {}
    for directory, dirs, files in os.walk(root, followlinks=False):
        depth = len(Path(directory).relative_to(root).parts)
        dirs[:] = [] if depth >= MAX_DEPTH else sorted(d for d in dirs if d.lower() not in SKIP_DIRS)
        for name in sorted(files):
            path = Path(directory) / name
            rel = path.relative_to(root).as_posix()
            if not wanted(rel, nginx) or len(found) >= MAX_FILES:
                continue
            try:
                if path.is_symlink():
                    found[rel] = f"# symlink -> {os.readlink(path)}\n"
                elif path.stat().st_size <= MAX_BYTES:
                    found[rel] = path.read_bytes().decode("utf-8")
            except (OSError, UnicodeDecodeError):
                continue
    return found


def projects(docker_url: str, timeout: float) -> dict[str, str]:
    """working dir -> compose project name(s), for every compose container on the host, stopped ones too."""
    out: dict[str, str] = {}
    for item in docker_source._get(docker_url, "/containers/json?all=true", timeout):
        labels = item.get("Labels") or {}
        directory, name = labels.get("com.docker.compose.project.working_dir"), labels.get("com.docker.compose.project")
        if directory and name and name not in out.get(directory, "").split(", "):
            out[directory] = ", ".join(n for n in (out.get(directory), name) if n)
    return out


def collect(docker_url: str | None, timeout: float, hostfs: str = HOSTFS) -> list[dict]:
    found = []
    try:
        dirs = projects(docker_url, timeout) if docker_url else {}
    except (OSError, ValueError, KeyError):
        dirs = {}
    for directory, name in sorted(dirs.items()):
        local = Path(hostfs + directory)
        if local.is_dir():
            found.append({"name": name, "path": directory, "files": read_tree(local), "note": None})
        else:
            found.append({"name": name, "path": directory, "files": {},
                          "note": "the agent cannot see this folder: add it to daedalus_agent_secrets_roots"})
    for directory in HOST_DIRS:
        local = Path(hostfs + directory)
        if local.is_dir():
            files = read_tree(local, nginx=directory == "/etc/nginx")
            if files:
                found.append({"name": f"host {directory}", "path": directory, "files": files, "note": None})
    return found


def answer(docker_url: str | None, timeout: float, since: str | None = None, now: float | None = None,
           hostfs: str = HOSTFS) -> dict:
    """What GET /v2/agent/secrets returns: the box, or only its version when the caller has it already."""
    key = os.environ.get("SECRETS_PUBKEY", "").strip()
    if not key:
        return {"enabled": False}
    now = time.time() if now is None else now
    with _lock:
        if now - _state["at"] >= EVERY_S:
            plain = json.dumps(collect(docker_url, timeout, hostfs), sort_keys=True).encode()
            digest = hashlib.sha256(key.encode() + plain).hexdigest()       # kept here, never sent
            if digest != _state["digest"]:
                _state.update(digest=digest, version=os.urandom(8).hex(), box=sealbox.seal(key, plain),
                              changedAt=datetime.fromtimestamp(now, UTC).isoformat(timespec="seconds"))
            _state["at"] = now
        out = {"enabled": True, "version": _state["version"], "changedAt": _state["changedAt"]}
        return out if since == _state["version"] else {**out, "box": _state["box"]}


def reset() -> None:
    """Tests only."""
    with _lock:
        _state.update(at=float("-inf"), digest="", version="", box="", changedAt=None)
