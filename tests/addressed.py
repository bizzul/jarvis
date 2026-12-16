"""Filtro «a chi parla» e flirt mode, offline. Esegui con: .venv/bin/python tests/addressed.py"""

import asyncio
import os
import sys
import time
from types import SimpleNamespace as NS

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from jarvis.addressed import Addressed  # noqa: E402
from jarvis.tts import FILLERS, WAITS_FIRST, WAITS_MORE  # noqa: E402


class FakeBrain:
    def __init__(self, answer):
        self.answer, self.asked = answer, []

    async def ask_json(self, prompt, schema, model="", effort=""):
        self.asked.append(prompt)
        if isinstance(self.answer, Exception):
            raise self.answer
        if self.answer == "slow":
            await asyncio.sleep(5)
        return {"per_jarvis": self.answer}


async def main():
    s = NS(addressed_check=True, addressed_window=20.0, addressed_timeout=0.2)
    # senza una risposta appena data, la frase passa senza chiedere a nessuno
    b = FakeBrain(False); a = Addressed(b, s)
    assert await a.check("stanza:sala", "accendi la luce") and not b.asked
    # dopo una risposta il microfono è aperto: decide il modello
    a.opened("stanza:sala", "che tempo fa", "Domani piove.")
    assert a.pending("stanza:sala") and not a.pending("stanza:cucina")
    assert not await a.check("stanza:sala", "allora Marco ci vediamo sabato") and len(b.asked) == 1
    assert "Domani piove." in b.asked[0] and "Marco" in b.asked[0]
    # chi la chiama per nome passa sempre, senza chiedere al modello
    assert await a.check("stanza:sala", "Jarvis, spegni tutto") and len(b.asked) == 1
    # un'altra stanza non è toccata
    assert await a.check("stanza:cucina", "allora Marco ci vediamo sabato") and len(b.asked) == 1
    # chiuso il discorso si torna a rispondere a tutto
    a.closed("stanza:sala")
    assert await a.check("stanza:sala", "allora Marco ci vediamo sabato")
    # finestra scaduta
    a._open["stanza:sala"] = (time.time() - 1, "x", "y")
    assert await a.check("stanza:sala", "qualcosa") and len(b.asked) == 1
    # pagina in conversazione continua: decide il modello anche senza finestra
    b2 = FakeBrain(True); a2 = Addressed(b2, s)
    assert await a2.check("pagina1", "e domani?", open_mic=True) and len(b2.asked) == 1
    # errore o risposta lenta: Jarvis risponde come prima
    for bad in (RuntimeError("giù"), "slow"):
        a3 = Addressed(FakeBrain(bad), s)
        assert await a3.check("p", "ciao", open_mic=True)
    # spento da configurazione
    a4 = Addressed(FakeBrain(False), NS(addressed_check=False, addressed_window=20.0, addressed_timeout=0.2))
    assert await a4.check("p", "ciao", open_mic=True)
    # niente versi nei riempitivi
    for line in [*FILLERS, *WAITS_FIRST, *[w for ws in WAITS_MORE.values() for w in ws]]:
        low = line.lower()
        assert not any(x in low for x in ("mmh", "mmm", "hmm", "[inhales]", "[exhales]", "[sighs]", "sì…")), line
    print("ADDRESSED OK")


asyncio.run(main())
