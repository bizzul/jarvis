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

## Deploy

Il server gira in un container su Proxmox (`/opt/jarvis`, servizio systemd `jarvis`).
`git push prod main` aggiorna i file nel container e riavvia il servizio.
