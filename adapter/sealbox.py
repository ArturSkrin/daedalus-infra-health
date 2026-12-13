"""Sealed boxes for the files agents collect for a move (adapter/secrets_source.py).

An agent holds only the hub's public key: whoever takes over an agent, the hub's disk or a backup of it reads nothing.
The hub's private key is kept encrypted under a password (scrypt) in SECRETS_VAULT, and opened in memory only while
a person who typed that password is looking (backend/vault.py).

    box   = ephemeral X25519 public key (32) | nonce (12) | ChaCha20-Poly1305(HKDF(shared secret), plaintext)
    vault = v1:<salt>:<nonce>:<private key under ChaCha20-Poly1305(scrypt(password, salt))>:<public key>

One-time setup, on the hub (prints the two lines for the hub's .env and the inventory):

    docker compose run --rm --no-deps backend python -m adapter.sealbox keygen
"""
from __future__ import annotations

import base64
import getpass
import hashlib
import os
import sys

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

MIN_PASSWORD = 12


class WrongPassword(Exception):
    pass


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


def _raw(key: X25519PublicKey) -> bytes:
    return key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def _box_key(shared: bytes, ephemeral: bytes, recipient: bytes) -> bytes:
    return HKDF(hashes.SHA256(), 32, salt=None, info=b"daedalus-sealbox" + ephemeral + recipient).derive(shared)


def seal(public_key: str, plaintext: bytes) -> str:
    recipient = X25519PublicKey.from_public_bytes(base64.b64decode(public_key))
    ephemeral = X25519PrivateKey.generate()
    mine = _raw(ephemeral.public_key())
    nonce = os.urandom(12)
    body = ChaCha20Poly1305(_box_key(ephemeral.exchange(recipient), mine, _raw(recipient))).encrypt(nonce, plaintext, None)
    return _b64(mine + nonce + body)


def unseal(private: X25519PrivateKey, box: str) -> bytes:
    """Raises InvalidTag when the box was not sealed for this key or was changed on the way."""
    raw = base64.b64decode(box)
    theirs, nonce, body = raw[:32], raw[32:44], raw[44:]
    key = _box_key(private.exchange(X25519PublicKey.from_public_bytes(theirs)), theirs, _raw(private.public_key()))
    return ChaCha20Poly1305(key).decrypt(nonce, body, None)


def _password_key(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=1, maxmem=64 * 1024 * 1024, dklen=32)


def make_vault(password: str) -> tuple[str, str]:
    """(vault, public key) for a new key pair, the private half locked under the password."""
    private = X25519PrivateKey.generate()
    raw = private.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())
    salt, nonce = os.urandom(16), os.urandom(12)
    locked = ChaCha20Poly1305(_password_key(password, salt)).encrypt(nonce, raw, None)
    public = _b64(_raw(private.public_key()))
    return ":".join(["v1", _b64(salt), _b64(nonce), _b64(locked), public]), public


def open_vault(vault: str, password: str) -> X25519PrivateKey:
    version, salt, nonce, locked, _ = vault.strip().split(":")
    if version != "v1":
        raise ValueError(f"unknown vault version {version}")
    box = ChaCha20Poly1305(_password_key(password, base64.b64decode(salt)))
    try:
        raw = box.decrypt(base64.b64decode(nonce), base64.b64decode(locked), None)
    except InvalidTag:
        raise WrongPassword from None
    return X25519PrivateKey.from_private_bytes(raw)


def public_of(vault: str) -> str:
    return vault.strip().split(":")[-1]


def main(argv: list[str]) -> int:
    if argv[1:] != ["keygen"]:
        print("usage: python -m adapter.sealbox keygen", file=sys.stderr)
        return 2
    password = getpass.getpass("password for the secrets screen: ")
    if len(password) < MIN_PASSWORD:
        print(f"at least {MIN_PASSWORD} characters", file=sys.stderr)
        return 1
    if getpass.getpass("again: ") != password:
        print("the two do not match", file=sys.stderr)
        return 1
    vault, public = make_vault(password)
    print("\n# the hub's /opt/daedalus/.env (the private key, locked by the password; the public key for the hub's own agent):")
    print(f"SECRETS_VAULT={vault}")
    print(f"SECRETS_PUBKEY={public}")
    print("\n# ~/ansible-vps/inventory/group_vars/wireguard.yml (public, for every agent):")
    print(f'daedalus_agent_secrets_pubkey: "{public}"')
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
