"""A chi sta parlando: dopo una risposta il microfono resta aperto senza parola di attivazione, e se nella
stanza c'è altra gente Jarvis finisce per rispondere a frasi che non erano per lei.

Qui, per le sole frasi arrivate a microfono aperto, il modello economico legge l'ultimo scambio e la frase
nuova e dice se è rivolta a Jarvis. Se non lo è, Jarvis tace e lo speaker torna alla parola di attivazione.
Una frase detta dopo la parola di attivazione, o che la nomina, passa sempre.
"""

import asyncio
import logging
import re
import time

log = logging.getLogger("jarvis.addressed")

_NAME = re.compile(r"\bjarvis\b", re.IGNORECASE)
_SCHEMA = {
    "type": "object",
    "properties": {"per_jarvis": {"type": "boolean"}},
    "required": ["per_jarvis"],
    "additionalProperties": False,
}
PROMPT = """Sei il filtro di un assistente vocale di casa che si chiama Jarvis. Dopo aver risposto, Jarvis lascia il \
microfono aperto qualche secondo senza parola di attivazione. Nella stanza possono esserci altre persone che parlano \
tra loro, o una TV accesa: devi dire se l'ultima frase sentita è rivolta a Jarvis oppure no.

{guests}{body}Ultimo scambio:
{history}

Frase sentita adesso a microfono aperto: «{text}»

È per Jarvis quando: risponde a ciò che Jarvis ha appena detto o chiesto; è una richiesta o una domanda che ha senso \
fare a un assistente di casa (luci, musica, clima, auto, impegni, informazioni); le parla dandole del tu, anche \
solo per chiacchierare, scherzare o chiederle di fare qualcosa lei («salutami», «dimmi», «fammi vedere», «balla»); \
prosegue il discorso che stava facendo con Jarvis; oppure chiude il discorso («grazie», «basta così»).
Non è per Jarvis quando: è rivolta a un'altra persona (la chiama per nome, le dà del tu su cose loro, è un pezzo di \
chiacchierata, un commento, una risata); parla di Jarvis in terza persona («hai visto che ha capito?»); è un \
frammento senza senso o l'audio di un film, della TV o di una canzone.
Se Jarvis aveva appena fatto una domanda e la frase può esserne la risposta, è per Jarvis. {doubt}"""

_DOUBT_ROOM = "Negli altri casi dubbi non lo è: chi vuole parlarle può sempre chiamarla per nome."
_DOUBT_OWN = ("La frase arriva dal suo telefono o computer, dove il microfono l'ha aperto lui apposta per parlare con Jarvis: "
              "nel dubbio è per Jarvis. Scarta solo ciò che è chiaramente rivolto ad altri o è rumore di fondo.")
_BODY = ("Jarvis in questo momento ha anche un personaggio animato sullo schermo: chiederle di salutare, muoversi, girarsi, "
         "ballare o mostrare qualcosa di sé è una richiesta per lei.\n\n")


class Addressed:
    def __init__(self, brain, settings) -> None:
        self.brain, self.s = brain, settings
        self._open: dict[str, tuple[float, str, str]] = {}  # da dove → (fino a quando il microfono è aperto, cosa aveva chiesto lui, cosa ha risposto Jarvis)

    def opened(self, key: str, said: str, reply: str) -> None:
        """Jarvis ha risposto e lo speaker riapre il microfono: le frasi che arrivano nei prossimi secondi vanno pesate."""
        speaking = len(reply) / 14  # il tempo che ci mette a dirla
        self._open[key] = (time.time() + speaking + self.s.addressed_window, said, reply)

    def closed(self, key: str) -> None:
        self._open.pop(key, None)

    def pending(self, key: str) -> bool:
        return time.time() < self._open.get(key, (0, "", ""))[0]

    async def check(self, key: str, text: str, open_mic: bool = False, guests: bool = False, own: bool = False, body: bool = False) -> bool:
        """La frase è per Jarvis? In caso di errore o di attesa lunga si risponde come prima: sì."""
        until, said, reply = self._open.get(key, (0, "", ""))
        if not self.s.addressed_check or not (open_mic or time.time() < until):
            return True
        if _NAME.search(text):
            return True
        history = f"- Lui: «{said[:300]}»\n- Jarvis: «{reply[-500:]}»" if reply else "(nessuno: la conversazione è appena cominciata)"
        prompt = PROMPT.format(history=history, text=text[:600], doubt=_DOUBT_OWN if own else _DOUBT_ROOM, body=_BODY if body else "",
                               guests="In casa ci sono ospiti (modalità ospiti accesa): è probabile che si parlino tra loro.\n\n" if guests else "")
        started = time.monotonic()
        try:
            out = await asyncio.wait_for(self.brain.ask_json(prompt, _SCHEMA, effort="low"), self.s.addressed_timeout)
        except Exception as err:  # noqa: BLE001 - nel dubbio Jarvis risponde
            log.warning("filtro «a chi parla» non disponibile (%s): rispondo", type(err).__name__)
            return True
        mine = bool(out.get("per_jarvis", True))
        log.info("a microfono aperto (%s, %.1fs): %s", key or "speaker", time.monotonic() - started, "per Jarvis" if mine else "non per Jarvis, taccio")
        return mine
