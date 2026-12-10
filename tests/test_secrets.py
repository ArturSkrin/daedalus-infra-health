"""Project files for a move: what the agent takes and never takes, the sealing, and the password door on the hub."""
from __future__ import annotations

import io
import json
import os

import pytest
from cryptography.exceptions import InvalidTag
from fastapi.testclient import TestClient

from adapter import docker_source, sealbox, secrets_source
from backend import vault
from backend.main import app

PASSWORD = "correct horse battery"
client = TestClient(app)


@pytest.fixture(scope="module")
def keys() -> tuple[str, str]:
    return sealbox.make_vault(PASSWORD)


@pytest.fixture(autouse=True)
def clean(monkeypatch, tmp_path):
    secrets_source.reset()
    vault.reset()
    monkeypatch.setenv("TRACKER_DATA_DIR", str(tmp_path / "data"))
    (tmp_path / "data").mkdir()
    monkeypatch.setenv("AGENTS", "web-1=http://10.77.0.9:9000")
    yield
    secrets_source.reset()
    vault.reset()


def write(root, rel: str, text: str = "x") -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.mark.parametrize("rel, nginx, keep", [
    (".env", False, True),
    ("backend/.env.production", False, True),
    ("prod.env", False, True),
    (".env.example", False, False),
    (".env.sample", False, False),
    ("nginx/default.conf", False, True),
    ("nginx/templates/site.conf.template", False, True),
    ("docker/nginx.conf", False, True),
    ("nginx/ssl/privkey.pem", False, False),
    ("nginx/ssl/site.key", False, False),
    ("certbot/conf/renewal/example.com.conf", False, True),
    ("certbot/conf/live/example.com/privkey.pem", False, False),
    ("certbot/conf/live/example.com/README.conf", False, False),
    ("certbot/conf/archive/example.com/cert1.pem", False, False),
    ("certbot/conf/accounts/acme/regr.json", False, False),
    ("certbot/conf/options-ssl-nginx.conf", False, True),
    ("certbot/conf/ssl-dhparams.pem", False, True),
    ("postgres/postgresql.conf", False, False),
    ("node_modules/x/.env", False, False),
    ("sites-enabled/example.com", True, True),
    ("mime.types", True, False),
])
def test_wanted_files(rel, nginx, keep):
    assert secrets_source.wanted(rel, nginx) is keep


def test_read_tree_never_opens_keys_and_keeps_symlinks_as_pointers(tmp_path):
    write(tmp_path, ".env", "DB_PASSWORD=hunter2\n")
    write(tmp_path, "certbot/conf/live/example.com/privkey.pem", "PRIVATE KEY")
    write(tmp_path, "certbot/conf/keys/0000_key-certbot.pem", "PRIVATE KEY")
    write(tmp_path, "certbot/conf/renewal/example.com.conf", "authenticator = webroot\n")
    write(tmp_path, "nginx/sites-available/example.com", "server { listen 80; }\n")
    os.symlink("/etc/nginx/sites-available/example.com", tmp_path / "nginx" / "example.com.conf")
    found = secrets_source.read_tree(tmp_path)
    assert found[".env"] == "DB_PASSWORD=hunter2\n"
    assert found["nginx/example.com.conf"] == "# symlink -> /etc/nginx/sites-available/example.com\n"
    assert set(found) == {".env", "certbot/conf/renewal/example.com.conf", "nginx/sites-available/example.com", "nginx/example.com.conf"}
    assert not any("PRIVATE KEY" in text for text in found.values())


def fake_docker(monkeypatch, working_dirs: dict[str, str]) -> None:
    containers = [{"Labels": {"com.docker.compose.project": name, "com.docker.compose.project.working_dir": d}}
                  for name, d in working_dirs.items()] + [{"Labels": {}}]
    monkeypatch.setattr(docker_source, "_get", lambda url, path, timeout: containers)


def test_collect_lists_projects_host_nginx_and_the_ones_it_cannot_see(monkeypatch, tmp_path):
    write(tmp_path, "opt/shop/.env", "KEY=1\n")
    write(tmp_path, "etc/nginx/conf.d/shop.conf", "server {}\n")
    fake_docker(monkeypatch, {"shop": "/opt/shop", "blog": "/home/deploy/blog"})
    found = {p["name"]: p for p in secrets_source.collect("http://proxy:2375", 1, hostfs=str(tmp_path))}
    assert found["shop"]["files"] == {".env": "KEY=1\n"}
    assert found["blog"]["files"] == {} and "cannot see" in found["blog"]["note"]
    assert found["host /etc/nginx"]["files"] == {"conf.d/shop.conf": "server {}\n"}


def test_agent_is_off_without_a_public_key(monkeypatch):
    monkeypatch.delenv("SECRETS_PUBKEY", raising=False)
    assert secrets_source.answer("http://proxy:2375", 1) == {"enabled": False}


def test_agent_seals_and_reseals_only_on_change(monkeypatch, tmp_path, keys):
    vault_line, public = keys
    monkeypatch.setenv("SECRETS_PUBKEY", public)
    write(tmp_path, "opt/shop/.env", "KEY=1\n")
    fake_docker(monkeypatch, {"shop": "/opt/shop"})
    every = secrets_source.EVERY_S
    first = secrets_source.answer("http://proxy:2375", 1, now=1000, hostfs=str(tmp_path))
    assert "KEY=1" not in json.dumps(first)
    private = sealbox.open_vault(vault_line, PASSWORD)
    assert json.loads(sealbox.unseal(private, first["box"]))[0]["files"] == {".env": "KEY=1\n"}

    same = secrets_source.answer("http://proxy:2375", 1, since=first["version"], now=1000 + every, hostfs=str(tmp_path))
    assert same["version"] == first["version"] and "box" not in same

    write(tmp_path, "opt/shop/.env", "KEY=2\n")
    cached = secrets_source.answer("http://proxy:2375", 1, since=first["version"], now=1001 + every, hostfs=str(tmp_path))
    assert cached["version"] == first["version"]            # not looked at again before EVERY_S
    changed = secrets_source.answer("http://proxy:2375", 1, since=first["version"], now=1000 + 2 * every, hostfs=str(tmp_path))
    assert changed["version"] != first["version"]
    assert json.loads(sealbox.unseal(private, changed["box"]))[0]["files"] == {".env": "KEY=2\n"}


def test_a_box_for_another_key_does_not_open(keys):
    other, _ = sealbox.make_vault(PASSWORD)
    box = sealbox.seal(keys[1], b"secret")
    with pytest.raises(InvalidTag):
        sealbox.unseal(sealbox.open_vault(other, PASSWORD), box)


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def test_hub_pulls_stores_only_ciphertext_and_asks_with_since(monkeypatch, tmp_path, keys):
    asked = []
    box = sealbox.seal(keys[1], json.dumps([{"name": "shop", "path": "/opt/shop", "files": {".env": "KEY=1\n"}, "note": None}]).encode())

    def urlopen(request, timeout):
        asked.append(request.full_url)
        return FakeResponse(json.dumps({"enabled": True, "version": "v1", "changedAt": "2026-12-10T18:00:00+00:00", "box": box}).encode())

    monkeypatch.setattr(vault.urllib.request, "urlopen", urlopen)
    assert vault.pull_one("web-1", "http://10.77.0.9:9000")
    vault.pull_one("web-1", "http://10.77.0.9:9000")
    assert asked == ["http://10.77.0.9:9000/v2/agent/secrets", "http://10.77.0.9:9000/v2/agent/secrets?since=v1"]
    stored = (tmp_path / "data" / "secrets" / "web-1.json").read_text()
    assert "KEY=1" not in stored and box in stored


def test_password_door(monkeypatch, tmp_path, keys):
    monkeypatch.delenv("SECRETS_VAULT", raising=False)
    assert client.post("/api/secrets/unlock", json={"password": PASSWORD}).status_code == 503
    monkeypatch.setenv("SECRETS_VAULT", keys[0])
    assert client.get("/api/secrets/state").json() == {"configured": True}
    (tmp_path / "data" / "secrets").mkdir()
    box = sealbox.seal(keys[1], json.dumps([{"name": "shop", "path": "/opt/shop", "files": {".env": "KEY=1\n"}, "note": None}]).encode())
    (tmp_path / "data" / "secrets" / "web-1.json").write_text(json.dumps({"version": "v1", "box": box, "receivedAt": 1.0}))

    assert client.get("/api/secrets").status_code == 401
    wrong = client.post("/api/secrets/unlock", json={"password": "nope"})
    assert wrong.status_code == 401 and "nope" not in wrong.text
    opened = client.post("/api/secrets/unlock", json={"password": PASSWORD})
    assert opened.status_code == 200 and opened.headers["cache-control"] == "no-store"
    token = opened.json()["token"]
    shown = client.get("/api/secrets", headers={"X-Secrets-Token": token})
    assert shown.headers["cache-control"] == "no-store"
    assert shown.json()["hosts"][0]["projects"][0]["files"] == {".env": "KEY=1\n"}
    assert client.post("/api/secrets/lock", headers={"X-Secrets-Token": token}).status_code == 204
    assert client.get("/api/secrets", headers={"X-Secrets-Token": token}).status_code == 401


def test_session_ends_after_ten_minutes(monkeypatch, keys):
    monkeypatch.setenv("SECRETS_VAULT", keys[0])
    token, expires = vault.unlock(PASSWORD, now=1000)
    assert expires == 1000 + vault.SESSION_S
    vault.read(token, now=expires - 1)
    with pytest.raises(vault.NoSession):
        vault.read(token, now=expires)


def test_five_wrong_passwords_shut_the_door_even_for_the_right_one(monkeypatch, keys):
    monkeypatch.setenv("SECRETS_VAULT", keys[0])
    for n in range(vault.MAX_FAILURES):
        with pytest.raises(sealbox.WrongPassword):
            vault.unlock("guess", now=1000 + n)
    with pytest.raises(vault.Locked):
        vault.unlock(PASSWORD, now=1010)
    assert vault.unlock(PASSWORD, now=1000 + vault.LOCKOUT_S)[0]
