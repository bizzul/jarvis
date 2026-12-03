"""Sottovoce: quando Jarvis deve sussurrare invece di parlare a voce piena.

Quattro motivi, dal più forte al più debole:
- lo ha chiesto la persona («parla piano» … «parla normale»), e resta finché non lo revoca;
- la persona ha appena sussurrato (lo sente l'interfaccia dal microfono e lo dice in /v1/converse);
- uno stato di casa lo richiede (JARVIS_WHISPER_STATES, es. input_select.omar_status=sleeping);
- è notte (ore di silenzio) e in casa non c'è una luce accesa.

Effetti: la sintesi vocale riceve [whispers], Claude sa dal contesto di essere breve, e
l'interfaccia riceve l'evento «ui» {"hush": true|false}.
"""

import re
import time
from collections.abc import Callable
from datetime import datetime

from .config import Settings
from .events import Bus
from .ha import HomeAssistant

_OFF = re.compile(
    r"\b(parla(mi)?|rispondi(mi)?|puoi parlare|torna a parlare)\s+(pure\s+)?(normale|normalmente|forte|più forte|"
    r"a voce (alta|normale|piena)|ad alta voce)\b|\b(smetti|basta|non)\s+(di\s+)?sussurrare\b|\balza la voce\b|\bvoce normale\b",
    re.IGNORECASE,
)
_ON = re.compile(
    r"\b(parla(mi)?|rispondi(mi)?|parliamo|dillo|dimmelo)\s+(più\s+)?(piano|sotto\s?voce|a bassa voce|a voce (più\s+)?bassa)\b|"
    r"\bsussurra(mi)?\b|\babbassa la voce\b|\bfai piano\b|\bnon (urlare|gridare)\b",
    re.IGNORECASE,
)
_WHISPER_TAG = re.compile(r"\[\s*whisper", re.IGNORECASE)
_CLAUSE = re.compile(r"([.!?…;:]\s+)(?=[^\s\[])")

HEARD_SECONDS = 120  # dopo un sussurro resta sottovoce per questo tempo, se non arriva una voce piena
ASKED_SECONDS = 10 * 3600  # «parla piano» vale per la notte, non per sempre
LOUD_SECONDS = 3600  # «parla normale» zittisce anche i motivi di casa per un'ora


class Hush:
    def __init__(self, settings: Settings, ha: HomeAssistant, bus: Bus, now: Callable[[], datetime]) -> None:
        self.s, self.ha, self.bus, self.now = settings, ha, bus, now
        self.asked: tuple[bool, float] | None = None  # (sottovoce sì/no, fino a quando)
        self.heard_until = 0.0
        self.active = False
        self.states = [tuple(p.strip() for p in pair.split("=", 1)) for pair in settings.whisper_states.split(",") if "=" in pair]
        self.ignore = [p.strip() for p in settings.whisper_ignore_lights.split(",") if p.strip()]
        self._watch = {entity_id for entity_id, _ in self.states}
        ha.listeners.append(self._on_state)

    # ---------- Cosa lo accende ----------

    def hear(self, text: str, whisper: bool | None = None) -> None:
        """Una frase della persona. `whisper`: True/False se l'interfaccia l'ha misurato, None se non si sa."""
        if _OFF.search(text):
            self.asked, self.heard_until = (False, time.time() + LOUD_SECONDS), 0.0
        elif _ON.search(text):
            self.asked = (True, time.time() + ASKED_SECONDS)
        elif whisper is not None:
            self.heard_until = time.time() + HEARD_SECONDS if whisper else 0.0
        self.refresh()

    def _night(self) -> bool:
        hour, q0, q1 = self.now().hour, self.s.quiet_start_hour, self.s.quiet_end_hour
        return (hour >= q0 or hour < q1) if q0 > q1 else q0 <= hour < q1

    def _dark(self) -> bool:
        """Nessuna luce accesa, tra quelle che illuminano davvero (LED di stato, esterno e garage non contano)."""
        seen = False
        for entity_id, s in self.ha.states.items():
            if not entity_id.startswith("light.") or any(p in entity_id for p in self.ignore):
                continue
            seen = True
            if s["state"] == "on":
                return False
        return seen

    def reason(self) -> str | None:
        """Perché adesso si parla sottovoce; None se si parla normalmente."""
        if self.asked and self.asked[1] < time.time():
            self.asked = None
        if self.asked:
            return "lo ha chiesto lui" if self.asked[0] else None
        if self.heard_until > time.time():
            return "ti ha parlato sussurrando"
        for entity_id, value in self.states:
            s = self.ha.states.get(entity_id)
            if s and s["state"] == value:
                return f"{s.get('attributes', {}).get('friendly_name') or entity_id}: {value}"
        if self.s.whisper_dark and self._night() and self._dark():
            return "è notte e le luci di casa sono tutte spente"
        return None

    # ---------- Cosa fa ----------

    def refresh(self) -> bool:
        """Ricalcola lo stato e avvisa l'interfaccia se è cambiato."""
        active = self.reason() is not None
        if active != self.active:
            self.active = active
            self.bus.publish({"type": "ui", "hush": active})
        return active

    def context(self) -> str | None:
        """Riga per il <contesto> di Claude."""
        why = self.reason()
        return f"Voce: sottovoce ({why}). La sintesi sussurra già da sola: tu rispondi in poche parole, con tono sommesso." if why else None

    def voice(self, text: str) -> str:
        """Il testo per la sintesi vocale: sussurrato se serve. L'indicazione colora poche parole, quindi va ripetuta a ogni frase."""
        if not self.refresh() or _WHISPER_TAG.search(text):
            return text
        return "[whispers] " + _CLAUSE.sub(r"\1[whispers] ", text)

    async def _on_state(self, entity_id: str, old: dict | None, new: dict | None) -> None:
        if entity_id in self._watch or (entity_id.startswith("light.") and (not old or not new or old["state"] != new["state"])):
            self.refresh()
