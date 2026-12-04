"""Accesso a tempo per gli ospiti: un indirizzo con una chiave che vale per una stanza sola e scade da sé.

Con quella chiave si vedono e si comandano soltanto le luci e la musica di quella stanza: niente porte,
niente resto della casa, niente conversazione con Jarvis.
"""

import hashlib
import json
import secrets
import time
from pathlib import Path


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class GuestKeys:
    def __init__(self, data_dir: str) -> None:
        self._path = Path(data_dir) / "guests.json"
        try:
            self.keys: dict[str, dict] = json.loads(self._path.read_text())
        except (OSError, ValueError):
            self.keys = {}

    def _save(self) -> None:
        self.keys = {h: k for h, k in self.keys.items() if k["expires"] > time.time()}
        self._path.write_text(json.dumps(self.keys))
        self._path.chmod(0o600)

    def create(self, room: str, hours: float, name: str = "") -> tuple[str, dict]:
        token = "gst_" + secrets.token_urlsafe(18)
        key = {"room": room, "name": name.strip()[:40], "created": int(time.time()), "expires": int(time.time() + max(1.0, min(hours, 24 * 14)) * 3600)}
        self.keys[_hash(token)] = key
        self._save()
        return token, key

    def valid(self, token: str) -> dict | None:
        key = self.keys.get(_hash(token)) if token.startswith("gst_") else None
        return key if key and key["expires"] > time.time() else None

    def list(self) -> list[dict]:
        return [{"id": h[:12], **k} for h, k in self.keys.items() if k["expires"] > time.time()]

    def revoke(self, key_id: str) -> bool:
        found = [h for h in self.keys if h.startswith(key_id)] if len(key_id) >= 8 else []
        for h in found:
            del self.keys[h]
        if found:
            self._save()
        return bool(found)
