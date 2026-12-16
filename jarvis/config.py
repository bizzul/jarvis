from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="JARVIS_", extra="ignore")

    # Home Assistant
    ha_url: str = "http://homeassistant.local:8123"
    ha_token: str = ""

    # Bearer token che l'integrazione HA usa per parlare con questo server
    api_token: str = ""

    # Claude: la chiave si legge da ANTHROPIC_API_KEY (ambiente o .env)
    anthropic_api_key: str = Field(default="", validation_alias="ANTHROPIC_API_KEY")
    model: str = "claude-sonnet-5-5"  # chi conversa
    advisor_model: str = "claude-opus-5-5"  # consultato da solo quando il ragionamento si fa complesso; vuoto = mai
    effort: str = "low"  # voce: latenza bassa. medium/high per ragionamenti più profondi
    bg_model: str = "claude-haiku-5-5"  # riassunti, estrazione ricordi, abitudini, proattività
    bg_effort: str = "medium"
    portrait_model: str = ""  # chi riscrive ogni notte il ritratto di lui e i fili aperti; vuoto = lo stesso che conversa
    web_search: bool = True
    # Browser di Jarvis (Chromium sul server): PDF, azioni sui siti dentro un compito, accessi salvati nel profilo.
    browser_locale: str = "it-CH"
    browser_blocked: str = "mail.google.com,web.whatsapp.com"  # siti che non si aprono dal browser: posta e messaggi hanno le loro regole
    local_url: str = "http://192.168.2.137:8765"  # indirizzo di Jarvis in casa: Home Assistant viene qui a prendere l'audio da far suonare
    public_url: str = ""  # indirizzo https da fuori casa (tunnel): serve a chi si collega senza la pagina, es. l'orologio

    # Voce (ElevenLabs). Senza chiave l'interfaccia usa la voce del browser.
    elevenlabs_api_key: str = Field(default="", validation_alias="ELEVENLABS_API_KEY")
    tts_voice_id: str = "JBFqnCBsd6RMkjVDRZzb"  # scegli una voce italiana: GET /v1/tts/voices
    tts_model: str = "eleven_v4_turbo"  # tempo reale, capisce le indicazioni [tra quadre]
    tts_fallback_model: str = "eleven_v4"  # usato se l'endpoint rifiuta il modello sopra
    tts_stability: float = 0.4  # più basso = più espressivo, più alto = più uniforme
    tts_format: str = "mp3_44100_128"
    tts_api_url: str = "https://api.elevenlabs.io/v1"
    stt_model: str = "scribe_v3"
    stt_language: str = "it"
    stt_keyterms: str = ""  # altri nomi che la trascrizione deve riconoscere, separati da virgola (stanze, persone e gatto li prende da soli)
    # Posta in sola lettura. Gmail: accesso Google, `python -m jarvis.google_auth` crea data/google.json
    # (ha la precedenza). In alternativa IMAP con utente e password qui sotto.
    mail_host: str = "imap.gmail.com"
    mail_user: str = ""
    mail_password: str = ""

    # Paperclip (azienda di agenti sul Mac mini), raggiunto dal tunnel jarvis-paperclip-tunnel.
    # La chiave è una "board API key" creata in Paperclip. Vuota = Paperclip spento.
    paperclip_url: str = "http://127.0.0.1:3100"
    paperclip_key: str = ""
    paperclip_company: str = ""  # vuoto = la prima azienda visibile

    speaker_audio_tags: bool = False
    follow_up: bool = True  # dopo ogni risposta lo speaker resta in ascolto qualche secondo, senza parola di attivazione  # true solo se il TTS della pipeline HA capisce le indicazioni
    addressed_check: bool = True  # a microfono aperto (dopo una risposta, senza parola di attivazione) si controlla se la frase è per Jarvis
    addressed_window: float = 20.0  # secondi dopo la fine della risposta in cui una frase conta come «a microfono aperto»
    addressed_timeout: float = 4.0  # oltre, si risponde senza controllo

    # Persona
    user_name: str = "Omar"
    language: str = "italiano"
    timezone: str = "Europe/Zurich"

    # Memoria
    data_dir: str = "./data"
    embed_model: str = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
    embed_cache_dir: str = ""  # vuoto = <data_dir>/models
    session_gap_minutes: int = 20  # oltre questa pausa la conversazione viene archiviata

    # Proattività
    proactive: bool = True
    proactive_interval_minutes: int = 0  # controllo periodico "a vuoto": spento, parla solo per un motivo
    calendar_lead_minutes: int = 30  # preavviso per gli impegni in calendario
    open_alert_minutes: int = 30  # porta o finestra aperta da troppo
    proactive_max_per_day: int = 4
    proactive_min_gap_minutes: int = 60
    quiet_start_hour: int = 22
    quiet_end_hour: int = 8
    default_satellite: str = "assist_satellite.home_assistant_voice_09cae1_assist_satellite"

    # Sottovoce: Jarvis sussurra se glielo chiedi, se sussurri tu, e in questi casi di casa
    whisper_states: str = "input_select.omar_status=sleeping,input_boolean.bedtime=on"  # entità=stato, separati da virgola
    music_default: str = "Everywhere"  # speaker o gruppo Spotify usato quando non si dice dove
    whisper_dark: bool = True  # di notte (ore di silenzio) con tutte le luci spente
    # pezzi di entity_id delle "luci" che non illuminano la casa: LED di stato, esterno, garage, forno…
    whisper_ignore_lights: str = (
        "status_led,mmwave_led,esp32_led,zwa_2_led,led_ring,switch_status,indicator,_screen,outdoor,esterna,patio,"
        "garage,floodlight,oven,exaust,magnete_porta,offuscamento,switch_porta"
    )

    # Apprendimento abitudini
    habits_hour: int = 3
    habits_days: int = 21
    tracked_domains: str = "light,switch,climate,cover,media_player,person,lock,vacuum,fan,scene,script"

    # Sensori guasti che segnano sempre "aperto": ignorati in panoramica, avvisi e routine.
    stuck_open: str = "cover.garage_1,binary_sensor.garage_1,binary_sensor.unknown_sensore_porta_omar_20"

    # Routine della giornata (partenze, coach, uscita, buonanotte): le entità di questa casa. Vuoto = spento.
    person_entity: str = "person.omar"
    outdoor_temp_entity: str = "sensor.outdoor_outdoor_temperature"  # modulo esterno Netatmo: sotto la data sugli schermi
    weather_entity: str = "weather.forecast_casa"  # da qui solo l'icona (sole, nuvole, pioggia...)
    notify_service: str = "mobile_app_omars_iphone_17_pro_max"  # notify.<questo>: dove scrivere quando non è in casa
    bed_presence_entity: str = "binary_sensor.bedroom_omar_s_eight_sleep_side_bed_presence"
    sleep_score_entity: str = "sensor.omar_s_eight_sleep_side_sleep_fitness_score"
    exercise_time_entity: str = "sensor.omars_iphone_17_pro_max_exercise_time"
    exercise_goal_entity: str = "sensor.omars_iphone_17_pro_max_exercise_goal"
    coach_hour: int = 18  # da quest'ora chiede degli esercizi, se l'obiettivo non è raggiunto
    departure_notice_minutes: int = 20  # primo avviso: quanto prima dell'ora di partenza
    departure_margin_minutes: int = 5  # margine oltre il tragitto (scarpe, parcheggio)

    # Auto: clima acceso poco prima di partire, avviso la sera se l'autonomia non basta per domani.
    car_climate_entity: str = "climate.the_dark_side_of_the_road_climate"
    # La pagina /car, per lo schermo dell'auto: pochi bottoni grandi. Apre e chiude solo questo basculante.
    car_garage_entity: str = "cover.garage_omar"
    car_entry_light: str = "light.atrio"
    car_indoor_temp_entity: str = "climate.hmip_wth_1_003922699412df"  # soggiorno
    car_location_entity: str = "device_tracker.the_dark_side_of_the_road_location"
    car_range_entity: str = "sensor.the_dark_side_of_the_road_battery_range"
    car_cable_entity: str = "binary_sensor.the_dark_side_of_the_road_charge_cable"
    car_preheat_minutes: int = 10
    # L'auto dorme: da addormentata non riceve comandi e i suoi valori sono vecchi. Prima di ogni comando la si sveglia.
    car_status_entity: str = "binary_sensor.the_dark_side_of_the_road_status"  # on = sveglia e in linea
    car_wake_script: str = "script.jarvis_auto_sveglia"  # vive in Home Assistant: sveglia e aspetta che sia in linea
    car_port_entity: str = "cover.the_dark_side_of_the_road_charge_port_door"  # aperto per forza quando il cavo è inserito
    # Cucina e casa
    fridge_doors: dict[str, str] = {
        "binary_sensor.family_hub_fridge_door": "Il frigorifero",
        "binary_sensor.family_hub_freezer_door": "Il congelatore",
        "binary_sensor.family_hub_coolselect_door": "Lo sportello CoolSelect del frigo",
    }
    fridge_minutes: int = 3
    oven_state_entity: str = "sensor.oven_job_state"
    # Consumi, calcolati come nella scheda Energia di Casa Hub: totale = contatore del quadro + colonnina
    # dell'auto (che sta a monte del quadro); il "resto" è il quadro meno gli apparecchi misurati.
    main_power_entity: str = "sensor.shellypro3em_mainpower_total_active_power"
    extra_power_entities: dict[str, str] = {"Tesla in carica": "sensor.wall_connector_power"}
    power_parts: dict[str, str] = {
        "Pompa di calore": "sensor.central_hvac_power",
        "Climatizzatore": "sensor.air_conditioner_power",
        "Frigorifero": "sensor.family_hub_power",
        "Forno": "sensor.oven_power",
    }
    tariff_entity: str = "sensor.tariffa_dinamica_amb"  # "alta" o "bassa"
    tariff_prices: dict[str, str] = {"alta": "input_number.tariffa_amb_alta", "bassa": "input_number.tariffa_amb_bassa"}
    litter_entity: str = "sensor.litter_robot_4_waste_drawer"
    # Modalità di casa: due interruttori in Home Assistant, che si accendono anche chiedendolo a Jarvis.
    vacation_entity: str = "input_boolean.modalita_vacanza"  # casa vuota per giorni: tutto arriva sul telefono
    guests_entity: str = "input_boolean.modalita_ospiti"  # ospiti in casa: niente cose personali ad alta voce
    # Elettrodomestici: avviso a voce e segno sugli schermi quando finiscono; alla partenza, consiglio sulla tariffa.
    # "state" = sensore run/stop, "progress" = percentuale (chi non ha lo stato). Chi ha stati suoi li dice in "running" e "done";
    # "remaining" = minuti che mancano; "quiet" = [da, a]: ore in cui la fine non si segnala (parte di notte).
    appliances: dict[str, dict] = {
        "La lavatrice": {"state": "sensor.washer_machine_state", "icon": "washer"},
        "L'asciugatrice": {"state": "sensor.dryer_machine_state", "icon": "washer"},
        "La lavastoviglie": {"progress": "sensor.dishwasher_progress", "icon": "dish"},
        "La compostiera": {"state": "select.kitchen_food_waste_disposer_sf25_wifi_program", "running": ["cycle", "extra"], "done": ["idle"],
                           "remaining": "sensor.kitchen_food_waste_disposer_sf25_wifi_remaining_time", "icon": "leaf", "quiet": [22, 9]},
    }
    tariff_change_entity: str = "sensor.time_until_next_tariff_change"  # "3 hours and 9 minutes"
    # Da comprare: se la foto del prodotto non si lascia scaricare, la prima immagine di una ricerca su questi siti fa da foto indicativa ({q} = parole cercate)
    shopping_photo_search: list[str] = ["https://www.obi.ch/search/{q}/"]
    tariff_next_entity: str = "sensor.amb_electricity_next_change"  # data e ora del prossimo cambio
    tariff_list_entity: str = "sensor.amb_list_of_tarifs"  # attributo "changes": i cambi di oggi
    tariff_wait_minutes: int = 120  # se la tariffa bassa parte entro così, conviene aspettare
    car_charging_entity: str = "sensor.the_dark_side_of_the_road_charging"
    propose_day: int = 6  # proposta di una routine da automatizzare: 6 = domenica, alle 11; -1 = mai
    # Gatto: avviso se non mangia da troppo o se la lettiera è usata molto meno o molto più del solito.
    cat_name: str = "Smoky"
    cat_last_meal_entity: str = "sensor.living_room_smoky_last_meal_date"  # "2026-12-04 05:12:24"
    cat_meals_entity: str = "sensor.living_room_smoky_meals_today"
    # La mangiatoia con telecamera: lo stato è l'ora (di casa) dell'ultima volta. Conta più dei due sensori sopra, che ne perdono molte.
    cat_eat_entity: str = "image.living_room_yumshare_solo_2_last_eat_event"
    cat_feed_entity: str = "image.living_room_yumshare_solo_2_last_feed_event"  # le porzioni date dalla macchina
    cat_litter_visits_entity: str = "sensor.smoky_visits_today"  # il profilo di Smoky nella lettiera Whisker
    cat_litter_seen_entity: str = ""  # un sensore "ultimo contatto" della lettiera; quello di Whisker resta fermo anche quando funziona
    cat_weight_entity: str = "sensor.smoky_weight"  # pesato dalla lettiera a ogni visita
    cat_weight_alert_kg: float = 0.4  # differenza in un mese che merita una nota
    cat_food_low_entity: str = "binary_sensor.living_room_yumshare_solo_2_food_level"  # on = crocchette quasi finite
    # Arrivo e uscita: dentro questo raggio "sta arrivando"; dopo queste ore di casa vuota il riscaldamento scende di poco (0 = mai)
    arrival_km: float = 6.0
    away_setback_hours: float = 3.0
    away_setback_degrees: float = 0.0  # Omar non vuole che il riscaldamento venga toccato (4.12.2026)
    thermostats: list[str] = [
        "climate.hmip_wth_1_003922699412c4", "climate.hmip_wth_1_003922699412df", "climate.hmip_wth_1_00392269941373",
        "climate.hmip_wth_1_00392269941b18", "climate.thermostat_bedroom", "climate.thermostat_studio",
    ]
    # Ricarica dell'auto: in tariffa alta aspetta la bassa, se la batteria basta già per gli impegni in calendario
    charge_shift: bool = True
    charge_km_entity: str = "input_number.jarvis_auto_km_necessari"  # qui Jarvis scrive i km per gli impegni in calendario
    hammam_time_entity: str = "input_datetime.hammam_pronta_per"  # l'ora a cui l'hammam deve essere pronta: la accende un'automazione di Home Assistant
    hammam_lead_entity: str = "input_number.hammam_anticipo_minuti"
    car_leave_entity: str = "input_datetime.jarvis_auto_partenza"  # l'ora a cui partire per il prossimo impegno: la usa l'automazione del clima dell'auto
    heartbeat_entity: str = "input_datetime.jarvis_battito"  # Jarvis ci scrive l'ora ogni 5 minuti: se si ferma, Home Assistant avvisa
    energy_meters: dict[str, list[str]] = {  # contatori mensili divisi per tariffa: [alta, bassa]
        "Casa in tutto": ["sensor.atrio_shellypro3em_mainpower_quadro_1_consumption_alta", "sensor.atrio_shellypro3em_mainpower_quadro_1_consumption_bassa"],
        "Pompa di calore": ["sensor.hvac_consumption_alta", "sensor.hvac_consumption_bassa"],
        "Auto": ["sensor.wall_connector_tesla_carica_mensile_alta", "sensor.wall_connector_tesla_carica_mensile_bassa"],
    }
    energy_price_entities: list[str] = ["input_number.tariffa_amb_alta", "input_number.tariffa_amb_bassa"]
    charge_min_percent: int = 50
    car_charge_switch: str = "switch.the_dark_side_of_the_road_charge"
    car_battery_entity: str = "sensor.the_dark_side_of_the_road_battery_level"
    # Regola di Omar (4.12.2026): quello che si può fare in Home Assistant vive lì (automazioni jarvis_*), così funziona anche
    # a Jarvis spento. Con True, griglia, caffè, umidità, luce all'arrivo, ricarica e avvisi del gatto NON scattano da qui:
    # le impostazioni qui sotto servono solo a Jarvis per leggere gli stati e rispondere.
    rules_in_ha: bool = True
    # Griglia (Traeger): temperatura raggiunta, sonda, timer, pellet
    grill_climate_entity: str = "climate.803428741896_climate"
    grill_state_entity: str = "sensor.803428741896_grill_state"
    grill_pellet_entity: str = "sensor.803428741896_pellet_level"
    grill_timer_entity: str = "binary_sensor.803428741896_cook_timer_complete"
    grill_probe_alarms: list[str] = ["binary_sensor.803428741896_probe_alarm_fired"]
    grill_probes: list[str] = ["climate.the_smokinator_probe_probe0", "climate.the_smokinator_probe_8c4b14bae616"]
    # Caffè: la macchina si scalda poco prima della sveglia, o quando ci si alza (tra le 5 e le 10, una volta al giorno)
    coffee_auto: bool = True
    coffee_switch: str = "switch.gaggimate_machine_active"
    coffee_mode_entity: str = "sensor.gaggimate_mode"
    coffee_lead_minutes: int = 10
    coffee_off_minutes: int = 60  # se resta accesa senza far niente, si spegne
    alarm_entity: str = "sensor.omar_s_eight_sleep_side_next_alarm"
    # Aria: la ventilazione la regola Node-RED (flusso "VMC + HUM"); l'umidificatore della sala (Smartmi) lo regola
    # l'automazione HA automation.umidificatore_sala_controllo (dall'8.12.2026, prima stava in Node-RED).
    # Logica: lavora solo con input_boolean.auto_humidifier acceso; riferimento umidità Homematic sala;
    # target input_number.target_humidity_normal (o _boost con input_boolean.humidity_boost); si accende sotto
    # target-3 e si spegne al target; si spegne anche con serbatoio vuoto, fuori stagione di riscaldamento (ott-apr,
    # salvo boost) o con la VMC oltre il livello 2 (>66%); modalità Sleep quando omar_status = sleeping.
    # Jarvis non lo comanda da solo: lo legge e avvisa solo se una stanza resta troppo umida.
    humidity_sensors: dict[str, str] = {}  # stanza -> sensore; vuoto = quelli che la casa ha, uno per stanza
    humidity_high: float = 68.0
    humidity_minutes: int = 40
    ventilation_entity: str = "fan.comfoairq"
    humidifier_entity: str = "humidifier.zhimi_ca6_e36e_humidifier"
    humidifier_auto_entity: str = "input_boolean.auto_humidifier"
    humidifier_water_entity: str = "sensor.zhimi_ca6_e36e_water_level"
    humidifier_automation: str = "automation.umidificatore_sala_controllo"
    # Dollari per milione di gettoni: [ingresso, uscita, lettura dalla cache]. Per il riepilogo dei costi, da aggiornare se cambiano.
    model_prices: dict[str, list[float]] = {
        "claude-sonnet-5-5": [2.0, 10.0, 0.10], "claude-opus-5-5": [4.0, 20.0, 0.20], "claude-haiku-5-5": [0.10, 0.50, 0.01],
    }
    cat_meal_hours: int = 20  # mangia anche di notte: sotto le venti ore è normale
    # Guardia notturna: una persona fuori mentre dormi (o a casa vuota, col buio) accende queste luci e scrive sul telefono.
    night_guard: bool = True
    night_lights: list[str] = ["light.luce_esterna_1", "light.up_floodlight"]
    night_light_minutes: int = 4
    # Telecamere che Jarvis può guardare quando glielo chiedi (camera_look).
    cameras: dict[str, str] = {
        "ingresso": "camera.casa_omar_entry_high_resolution_channel",
        "portone": "camera.g4_doorbell_pro_medium_resolution_channel",
        "pacchi": "camera.g4_doorbell_pro_package_camera",
        "esterno torretta": "camera.g6_turret_high_resolution_channel",
        "esterno bullet": "camera.g6_pro_bullet_high_resolution_channel",
        "sala": "camera.g5_dome_ultra_medium_resolution_channel",  # è DENTRO casa: mai tra le esterne
        "mangiatoia del gatto": "camera.living_room_yumshare_solo_2",
    }
    # Sonno: ogni mattina si segnano i dati della notte, la domenica alle 10 il riepilogo della settimana.
    sleep_entities: dict[str, str] = {
        "punteggio": "sensor.omar_s_eight_sleep_side_sleep_fitness_score",
        "hrv_ms": "sensor.omar_s_eight_sleep_side_hrv",
        "battito": "sensor.omar_s_eight_sleep_side_heart_rate",
        "debito_sonno_s": "sensor.bedroom_omar_s_eight_sleep_side_daily_sleep_debt",
        "per_addormentarsi_s": "sensor.bedroom_omar_s_eight_sleep_side_time_to_fall_asleep",
        "russare_pct": "sensor.bedroom_omar_s_eight_sleep_side_snore_percent",
        "a_letto_dalle": "sensor.omar_s_eight_sleep_side_presence_start",
        "alzato_alle": "sensor.omar_s_eight_sleep_side_presence_end",
    }
    sleep_bedtime_entity: str = "sensor.bedroom_omar_s_eight_sleep_side_recommended_bedtime"
    # Cucina
    meal_plan_entity: str = "calendar.cookidoo_meal_plan"
    shopping_lists: dict[str, str] = {"Lista Cookidoo": "todo.cookidoo_shopping_list", "Altri acquisti": "todo.cookidoo_additional_purchases"}
    evening_hour: int = 21  # riassunto della sera (a voce se sei in casa, sul telefono se no); -1 = spento
    weekly_day: int = 5  # riepilogo manutenzione: 0 = lunedì ... 5 = sabato, alle 10
    # Telecamere esterne: a ogni persona o veicolo, di giorno, una foto va a Claude per capire se è il postino.
    postman_watch: bool = True
    # Come sta ultimamente: i sensori da cui si calcolano IN CASA le tendenze (chiave → [entità, max|last|morning]).
    # max = valore che si accumula nel giorno (passi); last = l'ultimo letto oggi (peso). Fuori escono solo frasi senza numeri.
    body_entities: dict[str, list[str]] = {
        "steps": ["sensor.omars_iphone_17_pro_max_health_steps", "max"],
        "active_kcal": ["sensor.omars_iphone_17_pro_max_active_energy", "max"],
        "rhr": ["sensor.omars_iphone_17_pro_max_resting_heart_rate", "last"],
        "hrv": ["sensor.omar_s_eight_sleep_side_hrv", "morning"],  # i sensori della notte valgono al mattino: la sera ripartono
        "slept_s": ["sensor.omar_s_eight_sleep_side_time_slept", "morning"],
        "sleep_score": ["sensor.omar_s_eight_sleep_side_sleep_fitness_score", "morning"],
        "weight": ["sensor.omar_weight", "last"],
        "body_fat": ["sensor.omar_body_fat", "last"],
    }
    places_learn: bool = True  # tiene i posti dove torna (solo quelli, mai il percorso), per capire le abitudini fuori casa
    # Pacco lasciato fuori: dopo ogni passaggio al portone il modello di casa guarda la telecamera dei pacchi.
    parcel_camera: str = "pacchi"  # nome in `cameras`; vuoto = spento
    parcel_door: str = "Campanello di sotto"  # nome in `outdoor_cameras` della telecamera che vede chi arriva lì
    outside_photo_days: int = 4  # per quanti giorni restano le foto dei passaggi (solo persone e pacchi)
    # Modello di visione in casa (Ollama sul Mac mini): guarda i fotogrammi senza farli uscire. Vuoto = spento.
    # Le telecamere interne passano SOLO di qui, mai da Claude; per le esterne fa da primo filtro e riduce la spesa.
    vision_url: str = "http://192.168.2.243:11434"
    vision_model: str = "gemma4"
    indoor_cameras: list[str] = ["sala"]  # nomi in `cameras` che stanno dentro casa
    outdoor_cameras: list[dict] = [
        {"name": "G6 Turret", "event": "event.g6_turret_smart_detection", "camera": "camera.g6_turret_high_resolution_channel"},
        {"name": "G6 Pro Bullet", "event": "event.g6_pro_bullet_smart_detection", "camera": "camera.g6_pro_bullet_high_resolution_channel"},
        {"name": "Campanello di sotto", "event": "event.g4_doorbell_pro_smart_detection", "camera": "camera.g4_doorbell_pro_medium_resolution_channel"},
    ]

    # Campanelli: quali entità squillano, da quale telecamera prendere la foto, quale serratura si può
    # aprire dopo lo squillo (vuoto = nessuna). In .env come JSON: JARVIS_DOORBELLS='[{...}]', '[]' per spegnere.
    doorbells: list[dict] = [
        {
            "name": "Ingresso", "spoken": "alla porta d'ingresso",
            "ring": ["event.casa_omar_doorbell_press", "binary_sensor.casa_omar_doorbell"],
            "camera": "camera.casa_omar_entry_high_resolution_channel", "image": "image.casa_omar_thumbnail",
            "lock": "lock.casa_omar",
        },
        {
            "name": "Portone", "spoken": "al campanello di sotto",
            "ring": ["event.g4_doorbell_pro_doorbell", "binary_sensor.g4_doorbell_pro_doorbell"],
            "camera": "camera.g4_doorbell_pro_medium_resolution_channel", "image": "", "lock": "",
        },
    ]
    # Dove si può parlare a chi è fuori: telecamera (nome in cameras) → il suo altoparlante.
    door_speakers: dict[str, str] = {"portone": "media_player.g4_doorbell_pro_speaker", "ingresso": "media_player.casa_omar_entry_speaker"}
    ring_satellite: str = "assist_satellite.shelly_wall_display_xl_cdff_living"  # lo squillo si annuncia dallo schermo dove compare il video (vuoto = come gli altri annunci)
    ring_live: bool = True  # quando suonano, il video di quella porta si apre da solo sugli schermi
    visitor_describe: bool = True  # chi non è riconosciuto: la foto va a Claude per una descrizione a voce

    # Servizi che Jarvis non può mai chiamare da solo
    # Le serrature che Jarvis può aprire quando Omar lo chiede (deciso da lui il 4.12.2026), anche senza uno squillo.
    # Solo queste e solo con door_open: per tutto il resto (comandi generici, azioni programmate, routine) aprire resta bloccato.
    openable_locks: dict[str, str] = {
        "Ingresso": "lock.casa_omar",  # UniFi Access
        "Patio": "lock.atrio_smart_lock_ultra_patio_door",  # Nuki
    }
    blocked_services: str = (
        "lock.unlock,lock.open,alarm_control_panel.alarm_disarm,"
        "homeassistant.restart,homeassistant.stop,hassio.host_shutdown,hassio.host_reboot"
    )

    @property
    def tracked(self) -> set[str]:
        return {d.strip() for d in self.tracked_domains.split(",") if d.strip()}

    @property
    def stuck(self) -> set[str]:
        return {s.strip() for s in self.stuck_open.split(",") if s.strip()}

    @property
    def blocked(self) -> set[str]:
        return {s.strip() for s in self.blocked_services.split(",") if s.strip()}
