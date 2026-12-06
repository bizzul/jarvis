"""Scelte sullo schermo: quando ci sono più possibilità, Jarvis le mostra come schede numerate.

Si sceglie toccandone una oppure a voce. Toccare una scheda equivale a dire la sua frase (`say`): la pagina la manda
come una richiesta normale, quindi non serve un'azione apposta per ogni tipo di scelta.

Evento sul canale live (come «video»: `for` = la pagina che ha chiesto, vuoto = i display a parete):
    {"type": "pick", "for": "...", "room": "...", "title": "...", "shape": "" | "poster", "items": [{"title", "sub", "say", "image"}]}
    {"type": "pick", "for": "...", "close": true}
`image` è solo un percorso di Jarvis (/v1/...): mai un indirizzo esterno.
"""

from .events import Bus

MAX = 30


class Picks:
    def __init__(self, bus: Bus, video) -> None:
        self.bus, self.video = bus, video  # video sa a chi va: la pagina che ha chiesto o il display della stanza

    def show(self, title: str, items: list[dict], shape: str = "") -> str:
        rows = []
        for it in items[:MAX]:
            name = str(it.get("title") or "").strip()[:90]
            if not name:
                continue
            image = str(it.get("image") or "")
            rows.append({"title": name, "sub": str(it.get("sub") or "").strip()[:90], "say": (str(it.get("say") or "").strip() or name)[:240],
                         "image": image if image.startswith("/v1/") else ""})
        if len(rows) < 2:
            return "per una scelta sullo schermo servono almeno due possibilità"
        self.bus.publish({"type": "pick", **self.video._to(), "title": str(title or "").strip()[:80], "shape": shape, "items": rows})  # noqa: SLF001
        more = f" Ce ne sono altre {len(items) - MAX} che non stanno nello schermo." if len(items) > MAX else ""
        return ("Le scelte sono sullo schermo, numerate: può toccarne una o dirla a voce (anche col numero). Non leggergliele tutte: "
                "di' in una frase quante sono e chiedi quale vuole." + more + "\n" + "\n".join(f"{n}. {r['title']}" + (f" | {r['sub']}" if r["sub"] else "") for n, r in enumerate(rows, 1)))

    def close(self) -> None:
        self.bus.publish({"type": "pick", **self.video._to(), "close": True})  # noqa: SLF001
