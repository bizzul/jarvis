#!/bin/bash
# Crea in Paperclip (sul Mac mini) una chiave "board" per Jarvis e la mette nel .env del server.
# La chiave non viene mai mostrata. Da lanciare sul proprio Mac: bash deploy/paperclip_key.sh
set -euo pipefail
MINI="${MINI:-obmd@100.70.5.60}"
JARVIS="${JARVIS:-root@192.168.2.137}"
PC='export PATH=/opt/homebrew/bin:$PATH; pc() { node "$HOME/.paperclip/cli/current/node_modules/paperclipai/dist/index.js" "$@"; }'

if ! ssh "$MINI" "$PC; pc whoami >/dev/null 2>&1"; then
  echo "Paperclip chiede l'accesso: segui le istruzioni qui sotto (approvazione nel browser)."
  ssh -t "$MINI" "$PC; pc connect --persona board"
fi

echo "Creo la chiave per Jarvis…"
KEY=$(ssh "$MINI" "$PC; pc token board create --name jarvis --never-expires --json" | python3 -c '
import json, re, sys
found = []
def walk(o, key=""):
    if isinstance(o, dict):
        for k, v in o.items(): walk(v, k)
    elif isinstance(o, list):
        for v in o: walk(v, key)
    elif isinstance(o, str) and re.search("token|key|secret|plaintext", key, re.I) and not re.search("id$|name|prefix|hash|label", key, re.I) and len(o) >= 24:
        found.append(o)
walk(json.load(sys.stdin))
print(max(found, key=len) if found else "")
')
[ -n "$KEY" ] || { echo "Non ho trovato la chiave nella risposta di Paperclip: dillo a Claude."; exit 1; }

printf '%s\n' "$KEY" | ssh "$JARVIS" '
  read -r K
  cd /opt/jarvis && umask 077
  grep -v "^JARVIS_PAPERCLIP_KEY=" .env > .env.new || true
  printf "JARVIS_PAPERCLIP_KEY=%s\n" "$K" >> .env.new
  mv .env.new .env
  code=$(curl -s -m 8 -o /dev/null -w "%{http_code}" -H "Authorization: Bearer $K" http://127.0.0.1:3100/api/companies)
  echo "Paperclip risponde a Jarvis: $code"
  systemctl restart jarvis
'
echo fatto
