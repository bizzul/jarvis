"""Autorizzazione Google una tantum: dà a Jarvis la sola lettura di Gmail.

    python -m jarvis.google_auth [client_secret.json] [--out data/google.json]

Va lanciato su un computer con un browser. Senza argomenti prende l'ultimo
client_secret*.json in ~/Downloads (il file scaricato dalla Google Cloud Console, client
OAuth di tipo "App desktop"). Scrive il file che `jarvis/mail.py` usa per leggere la posta.
"""

import argparse
import base64
import hashlib
import json
import os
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
SCOPE = "https://www.googleapis.com/auth/gmail.readonly"


def _ssl() -> ssl.SSLContext:
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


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
