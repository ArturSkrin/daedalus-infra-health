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


class FakeAgent:
    """One agent as the hub sees it: projects to send, or down. A new version on every change, like the real one."""

    def __init__(self, monkeypatch, public: str):
        self.public, self.projects, self.down, self.version, self.asked = public, None, False, 0, []
        monkeypatch.setattr(vault.urllib.request, "urlopen", self.urlopen)

    def send(self, files: dict[str, dict[str, str]], at: str):
        self.projects = [{"name": path.rsplit("/", 1)[-1], "path": path, "files": f, "note": None} for path, f in files.items()]
        self.version, self.at = self.version + 1, at

    def urlopen(self, request, timeout):
        self.asked.append(request.full_url)
        if self.down:
            raise OSError("no route to host")
        answer = {"enabled": True, "version": f"v{self.version}", "changedAt": self.at}
        if not request.full_url.endswith(f"since=v{self.version}"):
            answer["box"] = sealbox.seal(self.public, json.dumps(self.projects).encode())
        return FakeResponse(json.dumps(answer).encode())


def opened(keys) -> str:
    return vault.unlock(PASSWORD)[0]


def files_of(view: dict, host: str = "web-1") -> dict:
    out = {}
    for p in next(h for h in view["hosts"] if h["host"] == host)["projects"]:
        out[p["path"]] = {"goneAt": p["goneAt"], **{f["path"]: (f["text"], f["goneAt"]) for f in p["files"]}}
    return out


def test_hub_pulls_stores_only_ciphertext_and_asks_with_since(monkeypatch, tmp_path, keys):
    agent = FakeAgent(monkeypatch, keys[1])
    agent.send({"/opt/shop": {".env": "KEY=1\n"}}, "2026-12-10T18:00:00+00:00")
    assert vault.pull_one("web-1", "http://10.77.0.9:9000")
    assert not vault.pull_one("web-1", "http://10.77.0.9:9000")
    assert agent.asked == ["http://10.77.0.9:9000/v2/agent/secrets", "http://10.77.0.9:9000/v2/agent/secrets?since=v1"]
    stored = " ".join(p.read_text() for p in (tmp_path / "data" / "secrets" / "web-1").iterdir())
    assert "KEY=1" not in stored


def test_nothing_disappears_by_itself_agent_down_hub_restart_files_gone(monkeypatch, keys):
    monkeypatch.setenv("SECRETS_VAULT", keys[0])
    agent = FakeAgent(monkeypatch, keys[1])
    shop = {".env": "KEY=1\n", "nginx/site.conf": "server {}\n"}
    agent.send({"/opt/shop": shop, "/opt/blog": {".env": "B=1\n"}}, "2026-12-01T10:00:00+00:00")
    vault.pull_one("web-1", "http://agent")

    agent.down = True                                   # a day and more of silence
    for _ in range(200):
        vault.pull_one("web-1", "http://agent")
    vault.reset()                                       # the hub restarts
    assert files_of(vault.read(opened(keys)))["/opt/shop"][".env"] == ("KEY=1\n", None)

    agent.down = False                                  # back, with blog gone and one file changed, one removed
    agent.send({"/opt/shop": {".env": "KEY=2\n"}}, "2026-12-03T09:00:00+00:00")
    vault.pull_one("web-1", "http://agent")
    seen = files_of(vault.read(opened(keys)))
    assert seen["/opt/shop"][".env"] == ("KEY=2\n", None)
    assert seen["/opt/shop"]["nginx/site.conf"] == ("server {}\n", "2026-12-03T09:00:00+00:00")
    assert seen["/opt/blog"] == {"goneAt": "2026-12-03T09:00:00+00:00", ".env": ("B=1\n", None)}

    monkeypatch.setenv("AGENTS", "")                     # the host taken out of the fleet keeps what it sent
    host = vault.read(opened(keys))["hosts"][0]
    assert host["host"] == "web-1" and host["watched"] is False and len(host["projects"]) == 2


def test_a_file_that_comes_back_is_no_longer_gone(monkeypatch, keys):
    monkeypatch.setenv("SECRETS_VAULT", keys[0])
    agent = FakeAgent(monkeypatch, keys[1])
    agent.send({"/opt/shop": {".env": "A\n"}}, "2026-12-01T10:00:00+00:00")
    vault.pull_one("web-1", "http://agent")
    agent.send({"/opt/shop": {}}, "2026-12-02T10:00:00+00:00")
    vault.pull_one("web-1", "http://agent")
    assert files_of(vault.read(opened(keys)))["/opt/shop"][".env"][1] == "2026-12-02T10:00:00+00:00"
    agent.send({"/opt/shop": {".env": "A\n"}}, "2026-12-03T10:00:00+00:00")
    vault.pull_one("web-1", "http://agent")
    assert files_of(vault.read(opened(keys)))["/opt/shop"][".env"] == ("A\n", None)


def test_two_boxes_in_one_millisecond_both_stay(monkeypatch, keys):
    monkeypatch.setenv("SECRETS_VAULT", keys[0])
    agent = FakeAgent(monkeypatch, keys[1])
    agent.send({"/opt/shop": {".env": "A\n"}}, "2026-12-01T10:00:00+00:00")
    vault.pull_one("web-1", "http://agent", now=1000.0)
    agent.send({"/opt/shop": {}}, "2026-12-02T10:00:00+00:00")
    vault.pull_one("web-1", "http://agent", now=1000.0)
    assert files_of(vault.read(opened(keys)))["/opt/shop"][".env"] == ("A\n", "2026-12-02T10:00:00+00:00")


def test_delete_file_project_host_needs_the_password(monkeypatch, keys, caplog):
    monkeypatch.setenv("SECRETS_VAULT", keys[0])
    agent = FakeAgent(monkeypatch, keys[1])
    shop = {".env": "KEY=1\n", "nginx/a.conf": "server {}\n"}
    agent.send({"/opt/shop": shop, "/opt/blog": {".env": "B=1\n"}}, "2026-12-01T10:00:00+00:00")
    vault.pull_one("web-1", "http://agent")

    def delete(token, **body):
        return client.post("/api/secrets/delete", json={"host": "web-1", **body}, headers={"X-Secrets-Token": token})

    assert delete("", project="/opt/shop").status_code == 401
    assert delete("made-up").status_code == 401
    token = opened(keys)
    with caplog.at_level("INFO", logger="daedalus.vault"):
        assert delete(token, project="/opt/shop", file=".env").status_code == 204
    assert "KEY=1" not in caplog.text and "file=.env" in caplog.text
    assert set(files_of(vault.read(token))["/opt/shop"]) == {"goneAt", "nginx/a.conf"}

    assert delete(token, project="/opt/blog").status_code == 204
    assert set(files_of(vault.read(token))) == {"/opt/shop"}
    assert delete(token, project="/opt/nope").status_code == 404
    assert delete(token, project="/opt/shop", file="nope").status_code == 404
    assert client.post("/api/secrets/delete", json={"host": "../etc"}, headers={"X-Secrets-Token": token}).status_code == 404

    monkeypatch.setenv("AGENTS", "")
    assert delete(token).status_code == 204
    assert vault.read(token)["hosts"] == []


def test_password_door(monkeypatch, tmp_path, keys):
    monkeypatch.delenv("SECRETS_VAULT", raising=False)
    assert client.post("/api/secrets/unlock", json={"password": PASSWORD}).status_code == 503
    monkeypatch.setenv("SECRETS_VAULT", keys[0])
    assert client.get("/api/secrets/state").json() == {"configured": True}
    agent = FakeAgent(monkeypatch, keys[1])
    agent.send({"/opt/shop": {".env": "KEY=1\n"}}, "2026-12-01T10:00:00+00:00")
    vault.pull_one("web-1", "http://agent")

    assert client.get("/api/secrets").status_code == 401
    wrong = client.post("/api/secrets/unlock", json={"password": "nope"})
    assert wrong.status_code == 401 and "nope" not in wrong.text
    opened = client.post("/api/secrets/unlock", json={"password": PASSWORD})
    assert opened.status_code == 200 and opened.headers["cache-control"] == "no-store"
    token = opened.json()["token"]
    shown = client.get("/api/secrets", headers={"X-Secrets-Token": token})
    assert shown.headers["cache-control"] == "no-store"
    assert shown.json()["hosts"][0]["projects"][0]["files"][0]["text"] == "KEY=1\n"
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
