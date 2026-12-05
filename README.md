# Jarvis

Assistente di casa personale: conversa a voce dagli speaker di Home Assistant e da una pagina web,
controlla la casa, ricorda nel tempo e prende l'iniziativa quando c'è un motivo (calendario, porte
aperte, rientri, allarmi).

- `jarvis/` — server FastAPI: cervello (Claude API), memoria locale (SQLite + embedding), voce (ElevenLabs), interfaccia web in `jarvis/ui/index.html`
- `ha_integration/custom_components/jarvis/` — integrazione Home Assistant (agente di conversazione + voce)
- `deploy/` — script per il container Proxmox
- `tests/smoke.py` — prova offline con Home Assistant e Claude finti

## Configurazione

Copia `.env.example` in `.env` e compila le chiavi. `.env` e `data/` non vanno mai nel repository.

## Avvio

```bash
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python .
.venv/bin/uvicorn jarvis.server:app --host 0.0.0.0 --port 8765
```

## Posta (Gmail, sola lettura)

Jarvis legge la posta con l'accesso Google (OAuth, permesso `gmail.readonly`): non può inviare,
cancellare né segnare come letto.

Si collega dalla pagina **Impostazioni → Posta**, bottone «Collega Gmail». La prima volta la pagina
chiede ID e segreto di un client OAuth di tipo "Applicazione web" (Google Cloud, con "Gmail API"
attiva) e mostra l'indirizzo di ritorno da autorizzare: `JARVIS_PUBLIC_URL` + `/v1/google/callback`.
Serve l'indirizzo pubblico https, perché Google non torna su un indirizzo di casa.

In alternativa, a mano con un client "App desktop": `python -m jarvis.google_auth` su un computer
con browser, poi si copia `data/google.json` nella cartella `data/` del server.

## Server MCP

Il modo più semplice è la pagina `/settings` (icona nella barra): collega, scollega e spegne i singoli strumenti.
In alternativa, da riga di comando:

Gli strumenti di server MCP remoti diventano strumenti di Jarvis. Ogni server è un file
`data/mcp/<nome>.json`, creato da (su un computer con browser, se il server chiede l'accesso):

    python -m jarvis.mcp_client add <nome> <url>            # libero, oppure OAuth nel browser
    python -m jarvis.mcp_client add <nome> <url> --bearer   # chiede un token
    python -m jarvis.mcp_client add <nome> <url> --basic    # chiede utente e token API

`--only a,b,c` tiene solo alcuni strumenti. Poi copia il file in `data/mcp/` sul server e riavvia.

## Deploy

Il server gira in un container su Proxmox (`/opt/jarvis`, servizio systemd `jarvis`).
`git push prod main` aggiorna i file nel container e riavvia il servizio.
