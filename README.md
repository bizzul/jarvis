# Jarvis

Assistente di casa personale. Si parla con lui a voce dagli speaker di Home Assistant, da una pagina
web, dal telefono, dall'auto o da uno schermo a parete. Controlla la casa, ricorda nel tempo e prende
l'iniziativa quando c'è un motivo (calendario, porte aperte, rientri, allarmi).

![Jarvis mentre parla](docs/img/stato-parla.jpg)

> Tutte le immagini di questa pagina sono fatte con **dati inventati**: una casa finta, una persona
> finta («Luca»), ricordi finti. Nessun dato vero della casa compare qui.

## Indice

- [Com'è fatto](#comè-fatto)
- [Cosa sa fare](#cosa-sa-fare)
- [Le pagine](#le-pagine)
- [Le animazioni](#le-animazioni)
- [La memoria](#la-memoria)
- [Le skill](#le-skill)
- [Privacy e sicurezza](#privacy-e-sicurezza)
- [Installazione e avvio](#installazione-e-avvio)

## Com'è fatto

```mermaid
flowchart LR
    V[Speaker di casa] --> HA[Home Assistant]
    W[Pagina web, telefono,<br>auto, schermo a parete] --> J
    HA <--> J[Jarvis<br>server FastAPI]
    J <--> C[Claude API<br>ragiona e sceglie gli strumenti]
    J <--> E[ElevenLabs<br>voce e ascolto]
    J <--> M[(Memoria locale<br>SQLite + embedding)]
    J <--> L[Modello di casa<br>legge posta, chat, telecamere]
    J <--> X[Servizi collegati<br>MCP, posta, musica, TV]
```

- `jarvis/` — il server (FastAPI). Dentro: il cervello (`brain.py`, Claude API), gli strumenti
  (`tools.py`), la memoria (`memory.py`, `friend.py`), il lavoro di fondo e notturno
  (`background.py`), la voce (ElevenLabs) e le pagine in `jarvis/ui/`.
- `ha_integration/custom_components/jarvis/` — integrazione Home Assistant: Jarvis diventa un agente
  di conversazione e una voce per gli speaker di casa.
- `bridge/whatsapp/` — ponte per leggere le chat di WhatsApp (opzionale).
- `deploy/` — script e servizi per il server di casa.
- `tests/` — prove offline con Home Assistant e Claude finti.

Modelli usati (si cambiano in `.env`, i valori predefiniti sono in `jarvis/config.py`):

| Per cosa | Modello |
|---|---|
| Conversazione | Claude Sonnet |
| Consigliere, per le domande difficili | Claude Opus (al massimo 2 volte per risposta) |
| Lavori di fondo (riassunti, riordino) | Claude Haiku |
| Voce e ascolto | ElevenLabs |
| Ricerca nei ricordi | embedding locale multilingue (gira in casa) |
| Posta, chat, telecamere | modello locale con vista (gira in casa) |

## Cosa sa fare

### Casa
- Cerca, legge e comanda tutto quello che c'è in Home Assistant: luci, clima, tapparelle, prese, scene.
- Timer con nome, azioni programmate («spegni tra un'ora»), controlli a distanza («tra dieci minuti
  guarda se è ancora aperto»).
- Crea e toglie automazioni in Home Assistant. Le regole della casa restano lì: Jarvis le chiama o
  le crea, non le duplica.
- Giro di chiusura la sera: cosa è rimasto aperto o acceso, con il tasto «Sistema tu».
- Riassunto quando esci, «momenti» salvati (un insieme di azioni con un nome), annunci in una stanza.
- Manutenzione e salute della casa, aria, griglia, cucina (ricette, forno, frigo), hammam a un'ora,
  stato del gatto.

### Energia e auto
- Consumi di adesso, della settimana e del mese, tariffa alta o bassa.
- Ricarica dell'auto, tempi di viaggio, sonno della settimana.

### Porta e telecamere
- Chi ha suonato, foto recenti, video dal vivo con audio e risposta al campanello.
- Riconosce i visi a cui hai dato un nome, e li dimentica se lo chiedi.
- Avvisa quando arriva qualcuno o un pacco.
- La porta si apre **solo** su richiesta esplicita.

### Posta, calendario e riunioni
- Legge più caselle (Gmail con accesso Google, le altre con IMAP).
- Dice chi aspetta una tua risposta, pacchi e scadenze.
- Prepara una mail e la manda **solo dopo il tuo sì**, in un messaggio successivo.
- Appunti delle riunioni registrate.

### Musica, film e TV
- Musica in streaming e musica locale sugli speaker di casa o nella pagina.
- YouTube, Apple TV (apre le app e i contenuti), lista di scelte sullo schermo.

### Promemoria e spesa
- Promemoria legati a un posto («quando arrivo in studio…»).
- Lista «Da comprare» per negozio, anche con foto.

### Compiti lunghi e browser
- Compiti che durano: li porta avanti da solo, chiede se serve, consegna un rapporto.
- Crea file (PDF, Word, Excel).
- Controlli che si ripetono («guarda ogni mattina se…»).
- Usa un browser suo: apre pagine, legge, clicca, compila. Si ferma e chiede prima di ogni passo che
  non si può annullare. Non scrive mai password né carte.

### Altro
- Ricerca sul web.
- Accesso per gli ospiti con una chiave a tempo, collegamento del telefono con un codice QR.
- Diario di tutto quello che ha fatto, e quanto è costato.
- Strumenti di server MCP esterni: diventano strumenti di Jarvis (vedi sotto).
- Parla per primo quando serve, con un tetto al giorno e ore di silenzio.

## Le pagine

| Pagina | Cosa mostra |
|---|---|
| `/` | La pagina principale: animazione, voce, testo |
| `/?kiosk&room=…` | Schermo a parete di una stanza |
| `/car` | Versione per l'auto, pulsanti grandi |
| `/guest` | Pagina per gli ospiti |
| `/memory` | I ricordi, da leggere, correggere, togliere |
| `/map` | La mappa dei ricordi |
| `/skills` | Le skill, da accendere e spegnere |
| `/automations` | Le regole create in Home Assistant |
| `/tasks` | Compiti, rapporti, file, controlli |
| `/browser` | Quello che fa sui siti e i sì da dare |
| `/shopping` | Da comprare |
| `/diary` | Diario |
| `/settings` | Impostazioni, posta, servizi collegati |
| `/privacy` | Cosa resta in casa e cosa esce |

| Telefono | Schermo a parete | Auto |
|---|---|---|
| <img src="docs/img/telefono.jpg" width="220" alt="Telefono"> | <img src="docs/img/schermo-a-parete.jpg" width="380" alt="Schermo a parete"> | <img src="docs/img/auto.jpg" width="380" alt="Auto"> |

| Compiti | Browser |
|---|---|
| ![Compiti](docs/img/compiti.png) | ![Browser](docs/img/browser.png) |

| Da comprare | Diario |
|---|---|
| ![Da comprare](docs/img/da-comprare.png) | ![Diario](docs/img/diario.png) |

| Automazioni | Impostazioni |
|---|---|
| ![Automazioni](docs/img/automazioni.png) | ![Impostazioni](docs/img/impostazioni.png) |

Sopra la pagina principale compaiono, quando servono, dei riquadri:

| Scelte | Giro di chiusura |
|---|---|
| ![Scelte](docs/img/scelte.jpg) | ![Giro di chiusura](docs/img/giro-di-chiusura.jpg) |

| Campanello | Musica |
|---|---|
| ![Campanello](docs/img/campanello.jpg) | ![Musica](docs/img/musica.jpg) |

Il viso nel riquadro del campanello è un disegno di prova, non una telecamera.

## Le animazioni

Jarvis non ha una faccia fissa. È uno **sciame di 260 puntini** di luce che cambia forma a seconda di
quello che sta facendo. Tutto il codice è in `jarvis/ui/index.html`, senza librerie.

### Come sono disegnate

| Parte | Tecnica |
|---|---|
| Sciame, bocca, occhi, figure, numeri, onde | **Canvas 2D** (uno solo, `#c`) |
| Cielo e tempo fuori | secondo **Canvas 2D** (`#sky`), dietro |
| Alone colorato | **CSS** (sfumatura che cambia colore) |
| Timer, icone, segnali sotto l'orologio | **SVG** |
| Riquadri (scelte, campanello, musica…) | HTML e CSS |

Come si muovono i puntini:

- Circa tre quarti dei puntini (192) formano la figura del momento. Gli altri restano polvere intorno.
- Ogni puntino ha un posto dove andare e ci arriva con un moto smorzato: parte veloce, rallenta, non
  rimbalza. Il moto non dipende dalla velocità dello schermo.
- La scia è fatta ridipingendo ogni volta un velo scuro quasi trasparente sopra il disegno di prima.
- I puntini sono piccoli timbri già pronti, sommati in luce: dove si sovrappongono brillano di più.
- Con «riduci movimento» attivo nel sistema, le animazioni si calmano.

### I quattro stati

| In attesa | Ti ascolto |
|---|---|
| ![In attesa](docs/img/stato-riposo.jpg) | ![Ti ascolto](docs/img/stato-ascolto.jpg) |
| Lo sciame respira piano. Colore grigio azzurro. | Due anelli verde acqua. Quello dentro si gonfia con il volume della tua voce. |

| Sto pensando | Sto parlando |
|---|---|
| ![Sto pensando](docs/img/stato-pensa.jpg) | ![Sto parlando](docs/img/stato-parla.jpg) |
| Tre orbite viola che girano in versi opposti. | Una bocca fatta di due linee, colore caldo. Sotto scorre il testo, al passo con la voce. |

La bocca si apre in base al **volume vero dell'audio**. Se l'audio non si può misurare, si apre in
base alle vocali del testo: «a» tutta aperta, poi «o», «e», «u», «i» sempre meno. Quando è bene
aperta partono delle onde.

Altre cose che succedono:

| Attesa lunga | Occhi | Popcorn |
|---|---|---|
| ![Attesa lunga](docs/img/stato-attesa.jpg) | ![Occhi](docs/img/stato-occhi.jpg) | ![Popcorn](docs/img/stato-popcorn.jpg) |
| Se pensa per più di 3,5 secondi le orbite diventano tre puntini che pulsano. | A riposo, ogni tanto apre gli occhi: sbattono e seguono il puntatore. Con la musica dondolano. | Quando in casa c'è un film, gli occhi stanno in un secchiello di popcorn. |

In più: una stella cadente ogni tanto, i puntini che scappano dal dito quando tocchi lo schermo,
e lo sciame che entra da sinistra all'apertura della pagina.

### La logica: quale stato si vede

```mermaid
stateDiagram-v2
    [*] --> Attesa
    Attesa --> Ascolto: microfono, barra spazio o tocco
    Attesa --> Pensa: invii un testo
    Ascolto --> Pensa: hai finito di parlare
    Pensa --> AttesaLunga: dopo 3,5 secondi
    AttesaLunga --> Parla: arriva la prima parola
    Pensa --> Parla: arriva la prima parola
    Parla --> Ascolto: lo interrompi
    Parla --> Attesa: ha finito
    Pensa --> Attesa: nessuna risposta per 90 secondi
```

Lo stato lo decidono i fatti, non un timer:

- il microfono aperto porta in **ascolto**;
- l'invio della domanda porta in **pensa**;
- la prima parola della risposta porta in **parla**;
- la fine dell'audio riporta in **attesa**.

Se a parlare è uno speaker di casa, la pagina segue lui: riceve dal server gli stessi passaggi
(ascolta, elabora, risponde, fermo) e mostra la stessa cosa.

Se la risposta finisce con una domanda, resta un punto di domanda: tocca a te.

### Le figure

Le figure sono 18. Sono disegnate a mano come tratti (linee e curve). Ogni tratto viene diviso in
tanti punti quanti sono i puntini, così lo sciame può «diventare» la figura. Ogni figura ha il suo colore.

![Le 18 figure](docs/img/figure-tutte.jpg)

| Figura | Quando compare |
|---|---|
| Punto di domanda | Jarvis chiede qualcosa |
| Punto esclamativo | Avviso, qualcosa non va |
| Spunta | Fatto |
| Cuore | Gli dici grazie |
| Luna, sole, pioggia, neve | Notte, meteo |
| Nota | Musica |
| Lampadina | Luci |
| Termometro | Temperatura, clima |
| Lucchetto | Porte, serrature, allarme |
| Casa | La casa in generale, rientri |
| Orologio | Ore, appuntamenti |
| Tazza | Caffè |
| Campanella | Timer scaduto, campanello |
| Gatto | Il gatto (muove la coda) |
| Popcorn | Film (i chicchi saltano) |

Ci sono anche i **numeri**: cifre, gradi, due punti, percento. Se dice «ventun gradi», lo sciame
scrive 21°.

![Numeri](docs/img/figure-numeri.jpg)

### La logica: quale figura si vede

```mermaid
flowchart TD
    A[Risposta di Jarvis] --> B{Il server manda<br>un segnale?}
    B -- sì --> C[Figura sicura:<br>azione riuscita in casa,<br>timer vero, meteo]
    B -- no --> D{Nel testo c'è una<br>parola chiave o un numero?}
    D -- sì --> E[Figura dalla parola:<br>piove, luce, fatto, 21 gradi…]
    D -- no --> F[Nessuna figura]
    C --> G{Sta parlando?}
    E --> G
    G -- sì --> H[Figura piccola:<br>la bocca si scioglie nella figura<br>e poi torna bocca]
    G -- no --> I[Figura grande<br>per circa 3 secondi]
```

- **Segnale dal server** (`jarvis/ui_events.py`): quando un comando alla casa va a buon fine, il
  server dice alla pagina quale figura mostrare. È il modo più affidabile, perché parte da un fatto.
- **Parole della risposta**: la pagina cerca parole chiave nel testo che sta dicendo.
- **Precedenza**, se ce n'è più di una: prima numeri, domande e avvisi; poi gli oggetti; poi
  campanella e orologio; per ultima la spunta. Tra due figure devono passare almeno 36 caratteri di
  testo, così non si accavallano.
- Se sta ancora pensando, la figura aspetta e parte con la voce.

![Figura mentre parla](docs/img/figura-mentre-parla.jpg)

### Il tono della voce

La voce può ridere, sospirare, parlare sottovoce o con più energia. La bocca la segue: sorride e
trema quando ride, si stringe quando sussurra.

![Toni della voce](docs/img/toni-voce.jpg)

### Timer

Un timer è un anello di 16 puntini (SVG) in un angolo, con nome e tempo. Negli ultimi 10 secondi lo
sciame conta al centro. Alla fine: campanella e tre onde.

| Timer in corso | Timer scaduto |
|---|---|
| ![Timer](docs/img/timer.jpg) | ![Timer scaduto](docs/img/timer-scaduto.jpg) |

### Cielo e alone

Dietro allo sciame c'è il cielo di fuori: sereno, nuvole, nebbia, pioggia, temporale, neve, vento,
in versione alba, giorno, tramonto e notte (stelle, veli di nuvole, righe di pioggia, lampi, fiocchi).
L'alone cambia colore con l'ora, il meteo e la figura. È fatto apposta molto leggero: nelle immagini
ferme si vede poco, dal vivo si nota di più.

![Cieli](docs/img/cieli.jpg)

### Provarle senza la casa

Dalla pagina principale:

- `/?demo` mostra i comandi di prova, `/?demo=auto` li fa scorrere da soli;
- `/?sky=pioggia&tod=notte` forza un cielo;
- dalla console del browser: `jarvis.gesture('bulb')`, `jarvis.timer(45,'pasta')`,
  `jarvis.tone('laugh')`, `jarvis.star()`, `jarvis.eyes()`.

## La memoria

Jarvis ricorda tra una conversazione e l'altra. Tutti i ricordi stanno in un file SQLite **in casa**
(`data/jarvis.db`), mai nel repository.

### Cosa ricorda

| Tipo | Cos'è | Da dove viene |
|---|---|---|
| Su di te | Gusti, lavoro, persone care | Lo hai detto tu, oppure lo ha dedotto |
| Fatti | Cose della casa e della vita | Detti o dedotti |
| Conversazioni | Riassunto di ogni chiacchierata | Scritto da solo a fine conversazione |
| Abitudini | «Di solito la sera…» | Osservate dagli eventi della casa, ogni notte |
| Come fare | Procedure imparate | Da compiti riusciti |
| In sospeso | Fili aperti: cose da riprendere | Dalle conversazioni |
| Momenti nostri | Battute, momenti condivisi | Dalle conversazioni |
| Ritratto | Un testo breve su chi sei | Riscritto ogni notte, lo puoi correggere |

Ogni ricordo porta scritto **da dove viene**: detto da te, dedotto, osservato, dalla posta, dalle
chat. Una cosa detta da te non viene mai sostituita da una deduzione.

### Come li ritrova

```mermaid
flowchart LR
    Q[La tua frase] --> E[Embedding locale]
    E --> S[Confronto con i ricordi<br>per somiglianza]
    S --> T[I 5 più vicini,<br>sopra una soglia]
    T --> C[Dati a Claude come<br>«Ricordi pertinenti»<br>con origine e data]
```

- Ogni ricordo è salvato insieme a un **embedding**: una lista di numeri che ne descrive il senso.
  Lo calcola un modello che gira in casa.
- A ogni frase, Jarvis calcola l'embedding della frase e prende i ricordi più simili (al massimo 5,
  solo se abbastanza vicini).
- All'inizio di una conversazione riceve anche il ritratto, i fili aperti, le abitudini e le ultime
  tre conversazioni.
- Un ricordo quasi uguale a uno che c'è già non viene salvato due volte.
- Con ospiti in casa, o con una voce non riconosciuta, le cose personali non vengono usate.

### Il riordino della notte

Ogni notte Jarvis rimette in ordine:

1. **Unisce i doppioni** e toglie quello che è scaduto.
2. **Sbiadisce**: le conversazioni più vecchie di 30 giorni diventano un solo riassunto per mese.
3. **Impara le abitudini** dagli eventi della casa.
4. **Riscrive il ritratto** e aggiorna i fili aperti.

Quello che toglie non sparisce subito: finisce in **«Messi da parte»** e ci resta due mesi. Da lì si
può riprendere.

| Ricordi | Messi da parte |
|---|---|
| ![Ricordi](docs/img/memoria.png) | ![Messi da parte](docs/img/memoria-messi-da-parte.png) |

Dalla pagina `/memory` puoi leggere, correggere e togliere ogni ricordo. A voce: «ricordati che…»,
«dimentica…», «cosa sai di…».

### La mappa dei ricordi

La pagina `/map` mostra i ricordi come un cielo di stelle in 3D (canvas, si gira e si ingrandisce).

- Ogni **nodo** è un ricordo. Al centro ci sei tu.
- Il **colore** dice il tipo: giallo «Su di te», verde «Fatti», azzurro «Conversazioni», arancio
  «Abitudini», rosa «In sospeso», viola «Momenti nostri», grigio «Come fare».
- Una **linea** unisce due ricordi che si somigliano. Il cursore «Collegamenti» decide quanto devono
  somigliarsi. Ogni nodo tiene sempre almeno il suo legame più forte.
- I nodi si respingono e le linee tirano come molle: i ricordi vicini di senso finiscono vicini.
- Si può cercare e filtrare per tipo.

![Mappa dei ricordi](docs/img/mappa-ricordi.jpg)

Toccando un nodo si apre la scheda: il testo, da dove viene, e i ricordi collegati con la
percentuale di somiglianza.

![Un nodo della mappa](docs/img/mappa-nodo.jpg)

## Le skill

Le skill sono le cose che Jarvis fa da solo. Si accendono e spengono una per una dalla pagina `/skills`.

| Gruppo | Skill |
|---|---|
| Posta | Chi aspetta una tua risposta, Pacchi e scadenze, Appunti delle riunioni |
| Giornata | È ora di partire, Riassunto della sera, Movimento, Sonno della settimana, Proposte di routine, Da comprare |
| Autonomia | Impara come si fa, Compiti lunghi, Controlli ricorrenti |
| Casa | Salute della casa, Guardia, Rientro a casa, Aria, Bucato, Hammam a un'ora, Gatto |
| Cucina | Caffè del mattino, Frigo aperto, Forno, Griglia |
| Auto | Auto pronta, Ricarica con la tariffa |

![Skill](docs/img/skill.png)

## Privacy e sicurezza

**Cosa resta in casa**
- Ricordi, diario, liste, impostazioni: tutto in `data/`, sul server di casa.
- La ricerca nei ricordi (embedding) gira in casa.
- Posta, chat e immagini delle telecamere le legge **solo il modello di casa**. Tra i ricordi
  finiscono poche frasi, segnate come «dedotto dalla posta» o «dalle chat», che puoi togliere.
  Il testo delle chat viene cancellato dopo qualche mese.

**Cosa esce**
- Il testo della conversazione e i ricordi pertinenti vanno a Claude (Anthropic) per rispondere.
- L'audio va a ElevenLabs per la voce e l'ascolto.
- La pagina `/privacy` lo spiega per esteso.

**Conferme**
- Mail: prepara, ti legge il testo, manda solo dopo il tuo sì in un messaggio successivo.
- Browser: si ferma prima di ogni passo che non si annulla (pagare, inviare, prenotare). Mai
  password, mai carte.
- Porta: solo su richiesta esplicita.
- Ospiti e voci non riconosciute: niente cose personali.

**Accesso**
- Ogni richiesta ha bisogno di un token. Le richieste che arrivano da fuori casa ne usano uno diverso.
- Il telefono si collega con un codice QR. Gli ospiti hanno una chiave a tempo.
- `.env` e `data/` non vanno mai nel repository.

## Installazione e avvio

### Configurazione

Copia `.env.example` in `.env` e compila le chiavi:

| Variabile | A cosa serve |
|---|---|
| `ANTHROPIC_API_KEY` | Claude |
| `ELEVENLABS_API_KEY` | Voce (vuota: niente voce) |
| `JARVIS_HA_URL`, `JARVIS_HA_TOKEN` | Home Assistant |
| `JARVIS_API_TOKEN` | Token condiviso con l'integrazione di Home Assistant |
| `JARVIS_MAIL_*` | Solo per una casella IMAP |

Le altre sono opzionali e spiegate nel file.

### Avvio

```bash
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python .
```

```bash
.venv/bin/uvicorn jarvis.server:app --host 0.0.0.0 --port 8765
```

Poi apri `http://localhost:8765`. Ci sono anche un `Dockerfile` e un `docker-compose.yml`.

### Home Assistant

Copia `ha_integration/custom_components/jarvis/` nella cartella `custom_components` di Home
Assistant, riavvia, aggiungi l'integrazione «Jarvis» e scegli Jarvis come agente di conversazione e
come voce dell'assistente.

### Posta

Si collega da **Impostazioni → Posta**.

- **Gmail e Google Workspace**: bottone «Collega Gmail» (accesso Google, OAuth). La prima volta la
  pagina chiede ID e segreto di un client OAuth di tipo «Applicazione web» (Google Cloud, con «Gmail
  API» attiva) e mostra l'indirizzo di ritorno da autorizzare: `JARVIS_PUBLIC_URL` +
  `/v1/google/callback`. Serve un indirizzo pubblico https. Da queste caselle Jarvis può anche
  inviare, sempre dopo il tuo sì.
- **Altre caselle**: indirizzo e password (IMAP), solo lettura.

Jarvis non cancella la posta e non la segna come letta.

In alternativa, a mano con un client «App desktop»: `python -m jarvis.google_auth` su un computer
con browser, poi si copia `data/google.json` nella cartella `data/` del server.

### Server MCP

Gli strumenti di server MCP remoti diventano strumenti di Jarvis. Il modo più semplice è la pagina
`/settings`: collega, scollega e spegne i singoli strumenti. In alternativa, da riga di comando (su
un computer con browser, se il server chiede l'accesso):

    python -m jarvis.mcp_client add <nome> <url>            # libero, oppure OAuth nel browser
    python -m jarvis.mcp_client add <nome> <url> --bearer   # chiede un token
    python -m jarvis.mcp_client add <nome> <url> --basic    # chiede utente e token API

`--only a,b,c` tiene solo alcuni strumenti. Ogni server è un file `data/mcp/<nome>.json`: copialo in
`data/mcp/` sul server e riavvia.

### Prove

```bash
.venv/bin/python tests/smoke.py
```

```bash
node tests/page_check.mjs
```

La prima prova il server con Home Assistant e Claude finti. La seconda apre le pagine in un browser
e controlla che non ci siano errori.

Il `pre-push` in `deploy/` ferma il push se un file Python non compila o, quando sono cambiate le
pagine, se una pagina dà errore. Si installa con
`cp deploy/pre-push .git/hooks/pre-push && chmod +x .git/hooks/pre-push`.

### Deploy

Il server gira in un container su Proxmox (`/opt/jarvis`, servizio systemd `jarvis`).
`git push prod main` aggiorna i file nel container e riavvia il servizio.
