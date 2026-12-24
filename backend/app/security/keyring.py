"""Versioned encrypted records and evidence signatures with explicit legacy reads."""
from __future__ import annotations

import json
import re
from typing import Literal

_KEY_ID = re.compile(r"[A-Za-z0-9_-]{1,32}")


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError()
    return obj


def select_key(settings, purpose: Literal["vault", "manifest"], version: str | None = None) -> tuple[str, bytes]:
    """No trial decryption. Missing IDs, duplicate IDs and purpose reuse are errors."""
    legacy = {"vault": settings.vault_master_key, "manifest": settings.manifest_signing_key}
    if not settings.rotation_keys_json:
        if version not in (None, "legacy"):
            raise ValueError("Unavailable cryptographic key version.")
        return "legacy", legacy[purpose].encode()
    try:
        bundle = json.loads(settings.rotation_keys_json, object_pairs_hook=_unique)
        if set(bundle) != {"active", "keys"} or not 1 <= len(bundle["keys"]) <= 16:
            raise ValueError()
        keys = {"legacy": legacy}
        used = set(legacy.values())
        for key_id, pair in bundle["keys"].items():
            if not _KEY_ID.fullmatch(key_id) or key_id == "legacy" or set(pair) != {"vault", "manifest"}:
                raise ValueError()
            for value in pair.values():
                if not isinstance(value, str) or len(value.encode()) < 32 or value in used:
                    raise ValueError()
                used.add(value)
            keys[key_id] = pair
        if bundle["active"] not in keys:
            raise ValueError()
        selected = version if version is not None else bundle["active"]
        return selected, keys[selected][purpose].encode()
    except (TypeError, KeyError, ValueError, AttributeError):
        raise ValueError("Invalid or unavailable cryptographic key set.") from None


def envelope(key_id: str) -> str:
    return "" if key_id == "legacy" else f"v2:{key_id}:"


def unpack(record: str) -> tuple[str, str]:
    if not record.startswith("v2:"):
        return "legacy", record
    _, key_id, payload = record.split(":", 2)
    if not _KEY_ID.fullmatch(key_id) or key_id == "legacy" or not payload:
        raise ValueError("Invalid cryptographic envelope.")
    return key_id, payload
