"""Autorizzazione Google: dà a Jarvis la sola lettura di Gmail.

Di solito si fa dalla pagina delle impostazioni (bottone «Collega Gmail», classe Link qui sotto).
In alternativa, a mano:

    python -m jarvis.google_auth [client_secret.json] [--out data/google.json]

Va lanciato su un computer con un browser. Senza argomenti prende l'ultimo
client_secret*.json in ~/Downloads (il file scaricato dalla Google Cloud Console, client
OAuth di tipo "App desktop"). Scrive il file che `jarvis/mail.py` usa per leggere la posta.
"""

import argparse
import base64
import hashlib
import html
import json
import os
import re
import secrets
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
PROFILE_URL = "https://gmail.googleapis.com/gmail/v1/users/me/profile"
SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
SEND = "https://www.googleapis.com/auth/gmail.send"  # inviare, e nient'altro: non cancella né modifica


def _ssl() -> ssl.SSLContext:
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def token_files(data_dir: str | Path) -> dict[str, Path]:
    """Le caselle collegate: indirizzo -> file del permesso. Una per file in data/google/, più quella
    fatta a mano con questo comando (data/google.json)."""
    out: dict[str, Path] = {}
    root = Path(data_dir)
    for path in [root / "google.json", *sorted((root / "google").glob("*.json"))]:
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if data.get("refresh_token"):
            out[(data.get("address") or path.stem if path.parent.name == "google" else data.get("address") or "gmail").lower()] = path
    return out


class Link:
    """Il collegamento fatto dalla pagina delle impostazioni: un client OAuth di tipo "Applicazione web",
    Google riporta il browser sull'indirizzo pubblico di Jarvis. Qui stanno il client e le richieste in corso."""

    def __init__(self, data_dir: str, public_url: str) -> None:
        self.client_path = Path(data_dir) / "google_client.json"
        self.data_dir = Path(data_dir)
        # Google accetta solo ritorni in https su un nome vero: l'indirizzo di casa (http, numero IP) non va
        self.redirect = public_url.rstrip("/") + "/v1/google/callback" if public_url.startswith("https://") else ""
        self._pending: dict[str, tuple[str, str, float]] = {}  # state -> (verifier, pagina da cui è partito, scadenza)

    def client(self) -> dict | None:
        try:
            data = json.loads(self.client_path.read_text())
            return data if data.get("client_id") and data.get("client_secret") else None
        except (OSError, ValueError):
            return None

    def set_client(self, client_id: str, client_secret: str) -> None:
        client_id, client_secret = client_id.strip(), client_secret.strip()
        if not client_id.endswith(".apps.googleusercontent.com"):
            raise ValueError("L'ID client non sembra quello di Google: finisce con .apps.googleusercontent.com")
        if len(client_secret) < 10 or " " in client_secret:
            raise ValueError("Il segreto client non sembra completo.")
        _write(self.client_path, {"client_id": client_id, "client_secret": client_secret})

    def start(self, back: str) -> str:
        """L'indirizzo di Google a cui mandare il browser."""
        client = self.client()
        if not client:
            raise ValueError("Prima vanno messi ID e segreto del client Google.")
        if not self.redirect:
            raise ValueError("Serve l'indirizzo pubblico https di Jarvis (JARVIS_PUBLIC_URL): Google non torna su un indirizzo di casa.")
        now = time.time()
        self._pending = {k: v for k, v in self._pending.items() if v[2] > now}
        if len(self._pending) >= 5:
            raise ValueError("Troppi tentativi aperti: riprova tra qualche minuto.")
        state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(64)
        self._pending[state] = (verifier, back, now + 600)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        return AUTH_URL + "?" + urllib.parse.urlencode({
            "client_id": client["client_id"],
            "redirect_uri": self.redirect,
            "response_type": "code",
            "scope": f"{SCOPE} {SEND}",
            "access_type": "offline",
            "prompt": "consent select_account",  # sceglie ogni volta quale casella: se ne collegano più d'una
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        })

    def take(self, state: str) -> tuple[str, str] | None:
        """La richiesta a cui appartiene questo ritorno, una volta sola: (verifier, pagina di partenza)."""
        verifier, back, expires = self._pending.pop(state, ("", "", 0.0))
        return (verifier, back) if verifier and expires > time.time() else None

    def finish(self, code: str, verifier: str) -> str:
        """Scambia il codice con il permesso duraturo e lo mette da parte; restituisce la casella collegata.
        Blocca: va chiamata fuori dal ciclo."""
        client = self.client()
        if not client:
            raise RuntimeError("manca il client Google")
        form = urllib.parse.urlencode({
            "code": code,
            "client_id": client["client_id"],
            "client_secret": client["client_secret"],
            "redirect_uri": self.redirect,
            "grant_type": "authorization_code",
            "code_verifier": verifier,
        }).encode()
        try:
            with urllib.request.urlopen(urllib.request.Request(TOKEN_URL, data=form), timeout=30, context=_ssl()) as resp:
                token = json.load(resp)
        except urllib.error.HTTPError as err:
            try:
                why = " ".join(html.unescape(json.load(err).get("error_description") or "").split())
            except ValueError:
                why = ""
            raise RuntimeError(f"Google non ha accettato il codice ({err.code}){': ' + why[:160] if why else ''}") from None
        if SCOPE not in (token.get("scope") or SCOPE).split():
            raise RuntimeError("Non è stato dato il permesso di leggere la posta.")
        if not token.get("refresh_token"):
            raise RuntimeError("Google non ha dato il permesso duraturo: riprova.")
        try:  # di chi è la casella: serve a tenerne più d'una
            req = urllib.request.Request(PROFILE_URL, headers={"Authorization": f"Bearer {token['access_token']}"})
            with urllib.request.urlopen(req, timeout=20, context=_ssl()) as resp:
                address = str(json.load(resp)["emailAddress"]).lower()
        except (urllib.error.URLError, OSError, KeyError, ValueError):
            raise RuntimeError("Permesso dato, ma Gmail non risponde: riprova tra poco.") from None
        name = re.sub(r"[^a-z0-9@._-]", "_", address)[:120]
        _write(self.data_dir / "google" / f"{name}.json", {**client, "refresh_token": token["refresh_token"], "address": address,
                                                               "scopes": token.get("scope") or ""})
        return address

    def unlink(self, address: str) -> bool:
        """Toglie il permesso di una casella, anche da Google. Il client resta: per ricollegare basta il bottone."""
        path = token_files(self.data_dir).get(address.lower())
        if not path:
            return False
        try:
            token = json.loads(path.read_text()).get("refresh_token", "")
        except (OSError, ValueError):
            token = ""
        if token:
            try:
                req = urllib.request.Request(REVOKE_URL, data=urllib.parse.urlencode({"token": token}).encode())
                urllib.request.urlopen(req, timeout=15, context=_ssl()).close()
            except (urllib.error.URLError, OSError):
                pass  # da Google si toglie anche a mano, dalla pagina dell'account
        path.unlink(missing_ok=True)
        return True


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(data, handle)
    os.chmod(path, 0o600)


def _client(path: Path) -> tuple[str, str]:
    data = json.loads(path.read_text())
    if "installed" not in data:
        sys.exit('Il file non è di un client "App desktop": ricrea il client OAuth scegliendo quel tipo.')
    return data["installed"]["client_id"], data["installed"]["client_secret"]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("client", nargs="?", help="client_secret*.json scaricato da Google Cloud")
    parser.add_argument("--out", default="data/google.json")
    args = parser.parse_args()

    if args.client:
        source = Path(args.client).expanduser()
    else:
        found = sorted((Path.home() / "Downloads").glob("client_secret*.json"), key=lambda p: p.stat().st_mtime)
        if not found:
            sys.exit("Nessun client_secret*.json in ~/Downloads: indica il percorso del file.")
        source = found[-1]
    client_id, client_secret = _client(source)

    result: dict[str, str] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if "code" in query or "error" in query:
                result.update({k: v[0] for k, v in query.items()})
                page = "Fatto: puoi chiudere questa scheda e tornare al terminale."
            else:
                page = "In attesa dell'autorizzazione."
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(f"<body style='font:18px system-ui;margin:3em'>{page}</body>".encode())

        def log_message(self, *_: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    redirect = f"http://127.0.0.1:{server.server_port}"
    state = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    url = AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": client_id,
        "redirect_uri": redirect,
        "response_type": "code",
        "scope": SCOPE,
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })
    print("Apro il browser per l'accesso Google. Se non si apre, copia questo indirizzo:\n" + url + "\n")
    webbrowser.open(url)
    deadline = time.monotonic() + 300
    while not result:
        if time.monotonic() > deadline:
            sys.exit("Nessuna risposta entro 5 minuti: rilancia il comando.")
        server.timeout = 5
        server.handle_request()
    server.server_close()

    if result.get("error"):
        sys.exit(f"Google ha rifiutato l'accesso: {result['error']}")
    if result.get("state") != state:
        sys.exit("Risposta non valida (state diverso): rilancia il comando.")

    form = urllib.parse.urlencode({
        "code": result["code"],
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": redirect,
        "grant_type": "authorization_code",
        "code_verifier": verifier,
    }).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(TOKEN_URL, data=form), timeout=30, context=_ssl()) as resp:
            token = json.load(resp)
    except urllib.error.HTTPError as err:
        sys.exit(f"Scambio del codice fallito ({err.code}): {err.read()[:300].decode('utf-8', 'replace')}")
    if not token.get("refresh_token"):
        sys.exit("Google non ha dato il token di aggiornamento: rilancia il comando.")

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump({"client_id": client_id, "client_secret": client_secret, "refresh_token": token["refresh_token"]}, handle)
    os.chmod(out, 0o600)
    print(f"Autorizzazione salvata in {out} (sola lettura di Gmail).")


if __name__ == "__main__":
    main()
