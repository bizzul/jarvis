"""Abbinamento di un dispositivo nuovo senza scrivere il token (auto, TV, browser di un altro).

Il dispositivo nuovo chiede un codice e lo mostra come QR; chi è già dentro lo inquadra e conferma;
il dispositivo riceve un token tutto suo, che resta salvato nel suo browser e si può revocare da solo.

- `start` e `poll` sono aperti (li chiama chi non ha ancora il token): per questo i codici scadono in
  pochi minuti, sono pochi per volta, e il token viene consegnato solo a chi conosce il `secret` della
  richiesta, una volta sola.
- Dei token dei dispositivi su disco resta solo l'impronta (data/devices.json).
"""

import hashlib
import json
import secrets
import time
from pathlib import Path

TTL = 10 * 60  # secondi di vita di un codice
MAX_PENDING = 20
ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # niente 0/O, 1/I


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def device_name(user_agent: str) -> str:
    ua = user_agent or ""
    for mark, name in (("Tesla", "Tesla"), ("CrKey", "Display Google"), ("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"),
                       ("Macintosh", "Mac"), ("Windows", "PC Windows"), ("Linux", "Linux")):
        if mark in ua:
            return name
    return "Dispositivo"


class Pairing:
    def __init__(self, data_dir: str) -> None:
        self.path = Path(data_dir) / "devices.json"
        self.pending: dict[str, dict] = {}  # codice -> {"secret", "expires", "name", "token"}
        try:
            self.devices: dict[str, dict] = json.loads(self.path.read_text())  # impronta -> {"name", "created", "seen"}
        except (OSError, ValueError):
            self.devices = {}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.devices, indent=1))
        self.path.chmod(0o600)

    def _prune(self) -> None:
        now = time.time()
        for code in [c for c, p in self.pending.items() if p["expires"] < now]:
            del self.pending[code]

    # ---------- Dispositivo nuovo ----------

    def start(self, user_agent: str) -> dict | None:
        """Apre una richiesta. None se ce ne sono già troppe in attesa."""
        self._prune()
        if len(self.pending) >= MAX_PENDING:
            return None
        code = "".join(secrets.choice(ALPHABET) for _ in range(6))
        secret = secrets.token_urlsafe(24)
        self.pending[code] = {"secret": secret, "expires": time.time() + TTL, "name": device_name(user_agent), "token": None}
        return {"code": code, "secret": secret, "expires_in": TTL}

    def poll(self, secret: str) -> dict:
        self._prune()
        for code, p in self.pending.items():
            if secrets.compare_digest(p["secret"], secret):
                if p["token"]:
                    del self.pending[code]  # consegnato una volta sola
                    return {"status": "approved", "token": p["token"]}
                return {"status": "pending"}
        return {"status": "expired"}

    # ---------- Chi è già dentro ----------

    def info(self, code: str) -> dict | None:
        self._prune()
        p = self.pending.get(code.strip().upper().replace("-", ""))
        return {"name": p["name"], "approved": bool(p["token"])} if p else None

    def approve(self, code: str) -> str | None:
        """Conferma: crea il token del dispositivo. Ritorna il suo nome, None se il codice non c'è più."""
        self._prune()
        p = self.pending.get(code.strip().upper().replace("-", ""))
        if not p:
            return None
        if not p["token"]:
            p["token"] = "dev_" + secrets.token_urlsafe(32)
            p["expires"] = time.time() + 120  # il dispositivo lo ritira subito
            self.devices[_hash(p["token"])] = {"name": p["name"], "created": int(time.time()), "seen": 0}
            self._save()
        return p["name"]

    def mint(self, name: str) -> str:
        """Una chiave per chi non può inquadrare il QR (un comando rapido sull'orologio). Si vede una volta sola."""
        token = "dev_" + secrets.token_urlsafe(32)
        self.devices[_hash(token)] = {"name": name.strip()[:40] or "Comando rapido", "created": int(time.time()), "seen": 0}
        self._save()
        return token

    # ---------- Accesso ----------

    def valid(self, token: str) -> bool:
        d = self.devices.get(_hash(token)) if token.startswith("dev_") else None
        if not d:
            return False
        if time.time() - d.get("seen", 0) > 3600:  # ultimo uso, senza scrivere a ogni richiesta
            d["seen"] = int(time.time())
            self._save()
        return True

    def list(self, token: str = "") -> list[dict]:
        """I dispositivi abbinati; `current` segna quello che sta chiedendo l'elenco."""
        mine = _hash(token) if token.startswith("dev_") else ""
        return [{"id": h[:12], **d, "current": h == mine} for h, d in self.devices.items()]

    def rename(self, device_id: str, name: str) -> bool:
        name = " ".join(name.split())[:40]
        hits = [h for h in self.devices if h.startswith(device_id)] if len(device_id) >= 8 and name else []
        for h in hits:
            self.devices[h]["name"] = name
        if hits:
            self._save()
        return bool(hits)

    def revoke(self, device_id: str) -> bool:
        hits = [h for h in self.devices if h.startswith(device_id)] if len(device_id) >= 8 else []
        for h in hits:
            del self.devices[h]
        if hits:
            self._save()
        return bool(hits)
