"""Le skill: le cose che Jarvis fa da solo, una per una, da accendere e spegnere nella pagina «Skill».

Due tipi, anche insieme nella stessa skill:
- `flag`: una funzione che vive in Jarvis. Lo stato sta nella memoria (`skill:<id>`), e chi la esegue chiede `on(id)`.
- `automations`: regole che vivono in Home Assistant (`jarvis_*`) e funzionano anche a Jarvis spento: l'interruttore le accende e spegne lì.

Per aggiungerne una: una riga in SKILLS e, se vive in Jarvis, un `if not skills.on("id"): return` dove parte.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Param:
    key: str
    label: str
    default: int
    low: int
    high: int
    unit: str = ""


@dataclass(frozen=True)
class Skill:
    id: str
    group: str
    name: str
    about: str
    flag: bool = False
    automations: tuple[str, ...] = ()
    params: tuple[Param, ...] = ()
    needs: str = ""  # "mail": serve una casella collegata
    default: bool = True
    soon: bool = False  # in arrivo: si vede, non si accende


SKILLS: tuple[Skill, ...] = (
    Skill("waiting", "Posta", "Chi aspetta una tua risposta",
          "Guarda la posta in arrivo e trova le persone a cui scrivi di solito che aspettano una risposta da qualche giorno. "
          "Te lo dice nel buongiorno e quando glielo chiedi. Le mail le legge solo il modello di casa.",
          flag=True, needs="mail", params=(Param("days", "Dopo quanti giorni senza risposta", 2, 1, 14, "giorni"),)),
    Skill("parcels", "Posta", "Pacchi e scadenze",
          "Dalla posta: i pacchi in arrivo e le fatture da pagare, con la data. Nel buongiorno ti dice cosa arriva oggi e cosa scade a breve. "
          "Le mail le legge solo il modello di casa.",
          flag=True, needs="mail", params=(Param("days", "Avvisa quanti giorni prima della scadenza", 5, 1, 14, "giorni"),)),
    Skill("meetings", "Posta", "Appunti delle riunioni",
          "Dalle registrazioni di Plaud: cosa si è deciso e cosa devi fare tu. Plaud manda il riassunto per mail (si attiva nella sua app), "
          "lo legge solo il modello di casa. Nel buongiorno ti ricorda le cose da fare uscite ieri.",
          flag=True, needs="mail"),
    Skill("leave", "Giornata", "È ora di partire",
          "Guarda l'agenda e il traffico e ti avvisa quando è ora di uscire per arrivare puntuale.", flag=True),
    Skill("evening", "Giornata", "Riassunto della sera", "La sera, in poche frasi: cosa è successo in casa oggi e il primo impegno di domani.", flag=True),
    Skill("coach", "Giornata", "Movimento", "Nel pomeriggio ti ricorda di muoverti se l'anello dell'esercizio è ancora indietro.", flag=True),
    Skill("sleep", "Giornata", "Sonno della settimana", "La domenica mattina ti dice com'è andato il sonno della settimana.", flag=True),
    Skill("ideas", "Giornata", "Proposte di routine", "Una volta a settimana propone una routine nuova, da ciò che ripeti spesso.", flag=True),
    Skill("shopping", "Giornata", "Da comprare",
          "«Mi servono le viti per cartongesso»: Jarvis cerca il nome giusto e la foto e le mette in lista, divise per tipo di negozio. "
          "Quando passi vicino a un negozio di quel tipo ti arriva la lista con le foto, da spuntare. Si vede nella pagina Da comprare.", flag=True),
    Skill("learn", "Autonomia", "Impara come si fa",
          "Quando per riuscire in una cosa servono più tentativi, o lo correggi, Jarvis si scrive la strada giusta e la volta dopo la segue. "
          "Le procedure imparate stanno nella pagina Memoria, tipo «Come si fa»: lì le puoi leggere, correggere e togliere.", flag=True),
    Skill("tasks", "Autonomia", "Compiti lunghi",
          "«Cerca, confronta, scrivimi un rapporto»: ci lavora in sottofondo con la ricerca in rete, ti dice l'esito a voce e lascia il rapporto "
          "nella pagina Compiti. Non tocca la casa e non legge la posta.", flag=True),
    Skill("watches", "Autonomia", "Controlli ricorrenti",
          "«Ogni due ore controlla…», «ogni mattina dimmi…»: guarda da solo a intervalli, in sola lettura, e parla solo se c'è qualcosa da dire. "
          "Se bastano i sensori di casa lo fa il modello sul Mac mini, senza costi; Claude serve solo per ciò che sta in rete. "
          "Si vedono e si tolgono nella pagina Compiti.", flag=True),
    Skill("health", "Casa", "Salute della casa",
          "Il sabato mattina: batterie scariche, dispositivi e sensori che non rispondono o sono fermi da giorni, aggiornamenti da installare, "
          "lettiera piena, manutenzioni da fare.",
          flag=True, automations=("jarvis_manutenzioni",),
          params=(Param("battery", "Batteria scarica sotto il", 15, 5, 40, "%"), Param("days", "Fermo o muto da più di", 3, 1, 14, "giorni"))),
    Skill("guard", "Casa", "Guardia", "Avvisa se c'è una persona fuori di notte, o in sala quando la casa è vuota.",
          automations=("jarvis_guardia_notturna", "jarvis_sala_persona_casa_vuota")),
    Skill("arrival", "Casa", "Rientro a casa", "Quando rientri accende la luce dell'ingresso e rimanda l'aspirapolvere alla base.",
          automations=("jarvis_arrivo_luce_ingresso", "jarvis_aspirapolvere_rientro")),
    Skill("air", "Casa", "Aria", "Avvisa quando una stanza è troppo umida.", automations=("jarvis_umidita_alta",)),
    Skill("laundry", "Casa", "Bucato", "Ricorda la lavatrice finita da due ore, e gli elettrodomestici partiti poco prima della tariffa bassa.",
          automations=("jarvis_bucato_dimenticato", "jarvis_tariffa_elettrodomestici")),
    Skill("hammam", "Casa", "Hammam a un'ora", "Fa trovare l'hammam pronta all'ora che gli dici.", automations=("jarvis_hammam_per_ora",)),
    Skill("cat", "Casa", "Smoky",
          "Avvisa quando le crocchette stanno finendo, se Smoky non mangia da troppo, e se la mangiatoia salta una porzione, dà un errore o si scollega.",
          automations=("jarvis_smoky_avvisi", "jarvis_smoky_porzioni")),
    Skill("coffee", "Cucina", "Caffè del mattino", "Scalda la macchina del caffè al mattino, prima che ti alzi.", automations=("jarvis_caffe_mattino",)),
    Skill("fridge", "Cucina", "Frigo aperto", "Avvisa se il frigo o il congelatore restano aperti.", automations=("jarvis_frigo_aperto",)),
    Skill("oven", "Cucina", "Forno", "Dice quando il forno è a temperatura e quando ha finito.", automations=("jarvis_forno",)),
    Skill("grill", "Cucina", "Griglia", "Griglia a temperatura, carne pronta, temperatura in calo o pellet quasi finito.",
          automations=("jarvis_griglia_a_temperatura", "jarvis_griglia_carne_pronta", "jarvis_griglia_problema")),
    Skill("car", "Auto", "Auto pronta", "Prima di partire accende il clima dell'auto.", automations=("jarvis_auto_clima_partenza",)),
    Skill("charging", "Auto", "Ricarica con la tariffa", "Mette in pausa la ricarica con la tariffa alta e la fa ripartire con quella bassa.",
          automations=("jarvis_ricarica_pausa_tariffa_alta", "jarvis_ricarica_riparte_tariffa_bassa")),
)
_BY = {s.id: s for s in SKILLS}


class Skills:
    def __init__(self, memory, ha, mail=None) -> None:
        self.memory, self.ha, self.mail = memory, ha, mail
        self.status: dict[str, str] = {}  # una riga per skill, scritta da chi la esegue: «3 in attesa»

    def _flag(self, skill: Skill) -> bool:
        return (self.memory.get(f"skill:{skill.id}") or ("1" if skill.default else "0")) == "1"

    def _entities(self, skill: Skill) -> dict[str, str]:
        """Le sue automazioni che esistono in Home Assistant: id → entità."""
        found = {st["attributes"].get("id"): e for e, st in self.ha.states.items() if e.startswith("automation.")}
        return {a: found[a] for a in skill.automations if a in found}

    def on(self, skill_id: str) -> bool:
        """Per chi esegue una funzione di Jarvis: è accesa? Una skill sconosciuta non blocca niente."""
        skill = _BY.get(skill_id)
        return True if not skill else not skill.soon and self._flag(skill)

    def param(self, skill_id: str, key: str) -> int:
        p = next(p for p in _BY[skill_id].params if p.key == key)
        try:
            return max(p.low, min(p.high, int(self.memory.get(f"skill:{skill_id}:{key}") or p.default)))
        except ValueError:
            return p.default

    def listing(self) -> list[dict]:
        out = []
        for s in SKILLS:
            ents = self._entities(s)
            lit = [self.ha.states[e].get("state") == "on" for e in ents.values()] + ([self._flag(s)] if s.flag else [])
            missing = "" if s.soon else (
                "Serve una casella di posta collegata." if s.needs == "mail" and not (self.mail and self.mail.enabled)
                else "In Home Assistant non c'è ancora." if not s.flag and not ents else "")
            out.append({
                "id": s.id, "group": s.group, "name": s.name, "about": s.about, "soon": s.soon,
                "on": bool(lit) and all(lit) and not s.soon, "partial": any(lit) and not all(lit),
                "where": "Jarvis e Home Assistant" if s.flag and ents else "Jarvis" if s.flag else "Home Assistant",
                "missing": missing, "status": self.status.get(s.id, "") if s.flag and self._flag(s) else "",
                "params": [{"key": p.key, "label": p.label, "value": self.param(s.id, p.key), "min": p.low, "max": p.high, "unit": p.unit} for p in s.params],
            })
        return out

    async def set(self, skill_id: str, on: bool | None = None, params: dict | None = None) -> bool:
        skill = _BY.get(skill_id)
        if not skill or skill.soon:
            return False
        for key, value in (params or {}).items():
            p = next((p for p in skill.params if p.key == key), None)
            if p is None:
                return False
            self.memory.set(f"skill:{skill.id}:{key}", str(max(p.low, min(p.high, int(value)))))
        if on is not None:
            if skill.flag:
                self.memory.set(f"skill:{skill.id}", "1" if on else "0")
            for entity_id in self._entities(skill).values():
                await self.ha.call_service("automation", "turn_on" if on else "turn_off", {"entity_id": entity_id})
        return True
