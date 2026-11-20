"""AES-256-GCM per-organization credential vault."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import uuid

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from backend.app.config import get_settings


def _derive_org_key(org_id: uuid.UUID, master_key: str | None = None) -> bytes:
    secret = (master_key or get_settings().vault_master_key).encode("utf-8")
    hkdf = HKDF(
        algorithm=SHA256(),
        length=32,
        salt=org_id.bytes,
        info=b"crowdlens-credential-vault-v1",
    )
    return hkdf.derive(secret)


def encrypt_secret(org_id: uuid.UUID, plaintext: str, master_key: str | None = None) -> str:
    """Encrypt secret string with AES-256-GCM bound to org_id AAD."""
    key = _derive_org_key(org_id, master_key)
    nonce = os.urandom(12)
    aes = AESGCM(key)
    ct = aes.encrypt(nonce, plaintext.encode("utf-8"), org_id.bytes)
    payload = base64.urlsafe_b64encode(nonce + ct).decode("ascii")
    return f"v1:{payload}"


def decrypt_secret(org_id: uuid.UUID, token: str, master_key: str | None = None) -> str:
    """Decrypt secret string; raises InvalidTag if org_id mismatches."""
    if not token.startswith("v1:"):
        raise ValueError("Unsupported ciphertext version")
    raw = base64.urlsafe_b64decode(token[3:].encode("ascii"))
    nonce, ct = raw[:12], raw[12:]
    key = _derive_org_key(org_id, master_key)
    aes = AESGCM(key)
    pt = aes.decrypt(nonce, ct, org_id.bytes)
    return pt.decode("utf-8")


def compute_auth_context_hash(alias: str | None, username: str | None = None) -> str:
    """Stable hash isolating state caches across anonymous and distinct authenticated roles."""
    if not alias:
        return "anonymous"
    key = get_settings().session_secret.encode("utf-8")
    msg = f"{alias}:{username or ''}".encode()
    return hmac.new(key, msg, hashlib.sha256).hexdigest()[:24]


def encrypt_extra_fields(org_id: uuid.UUID, fields: dict[str, str]) -> str:
    return encrypt_secret(org_id, json.dumps(fields, sort_keys=True))


def decrypt_extra_fields(org_id: uuid.UUID, token: str | None) -> dict[str, str]:
    if not token:
        return {}
    return json.loads(decrypt_secret(org_id, token))
