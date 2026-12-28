# Telegram Awards Bot

Bot Telegram per un gruppo privato di amici (Python + SQLite, long polling).
Rileva le reaction ai messaggi, archivia nel canale privato i messaggi che
raggiungono la soglia configurata insieme al loro contesto, organizza la
classifica mensile con votazione, il torneo annuale a eliminazione e gestisce
promemoria temporizzati nel gruppo.

Il progetto è pensato per essere pubblicabile su GitHub: **nessun segreto,
nessun ID reale, nessun contenuto reale** è presente nel codice, nei test o
negli esempi. Tutti i test usano dati sintetici e un gateway Telegram finto.

---

## 1. Funzionalità

| Funzione | Comportamento |
|---|---|
| Raccolta reaction | Salva solo conteggi aggregati per emoji (reaction individuali applicate come differenza `old_reaction`/`new_reaction`; aggiornamenti aggregati sostituiti in blocco). |
| Archiviazione automatica | Quando il totale corrente raggiunge `AUTO_FORWARD_REACTIONS` (default 5), il messaggio viene inoltrato **una sola volta** nel canale privato con intestazione e contesto. Se il totale scende sotto soglia l'archivio non viene rimosso. |
| Contesto | Fino a N messaggi precedenti/successivi nello stesso topic ed entro la finestra temporale, più la catena dei reply fino alla profondità massima; duplicati rimossi e ordine cronologico. |
| Nomina manuale | `/nomina` come risposta a un messaggio lo archivia anche sotto soglia e lo rende eleggibile per la classifica mensile. |
| Classifica mensile | Calcolata sul mese di calendario in `Europe/Rome`; ordinamento reaction ↓, risposte dirette ↓, data e `message_id` come spareggio deterministico. |
| Shortlist | Dimensione configurabile (default 10, massimo 10 opzioni sondaggio). Se gli archiviati non bastano, completa con i non archiviati: prima 4 reaction, poi 3, 2, 1. Zero reaction esclusi salvo nomina manuale. |
| Votazione mensile | Sondaggio nativo Telegram anonimo, scelta singola, revoto consentito; durata configurabile (default 24h). Spareggio anonimo in caso di parità; parità persistente → nessun vincitore automatico e avviso agli amministratori. |
| Sondaggio manuale | `/sondaggio [N] [durata]` (admin): prende gli ultimi N messaggi archiviati (default 5, max 10), pubblica elenco con link e sondaggio anonimo nel canale; alla scadenza salva conteggi aggregati e vincitore, con eventuale spareggio. |
| Torneo annuale | A fine anno (dopo l'ultima votazione mensile di dicembre) tabellone a eliminazione fra i vincitori mensili e finalisti aggiuntivi configurabili; sfide testa a testa con sondaggio anonimo; turni in parallelo; spareggi; campione. |
| Promemoria | `/ricorda <durata> <testo>` (m=minuti, h=ore, g/d=giorni, durate composte), `/promemoria`, `/annulla <id>`. Testo cifrato nel DB con Fernet e cancellato subito dopo invio/annullamento. |
| Amministrazione | `/stato`, `/votazioni`, `/risolvi` riservati agli ID in `ADMIN_USER_IDS`. `/risolvi` mostra le parità in attesa e risolve manualmente le parità persistenti mensili e del torneo. Notifiche di intervento richiesto via messaggio privato agli amministratori configurati (fallback nel canale privato). |
| Privacy e retention | Nessun testo/media dei messaggi del gruppo nel DB; pulizia automatica dei metadati oltre `METADATA_RETENTION_MONTHS` preservando candidati di votazioni/tornei aperti. |

---

## 2. Architettura e struttura del progetto

```
.
├── awards_bot/
│   ├── __main__.py        # entry point: python -m awards_bot
│   ├── bot.py             # wiring python-telegram-bot (long polling, handler)
│   ├── gateway.py         # protocollo Gateway + adattatore PTB (errori sintetici)
│   ├── app_core.py        # composizione servizi, scheduler periodico, notifiche admin
│   ├── config.py          # variabili d'ambiente, validazione, messaggi d'errore sicuri
│   ├── db.py              # connessione SQLite, schema, transazioni
│   ├── store.py           # metadati messaggi, reaction, risposte, archivio
│   ├── context.py         # selezione contesto (finestra, topic, catena reply)
│   ├── archive.py         # intestazione, marcatore, inoltri, note contesto incompleto
│   ├── ranking.py         # ordinamento classifica e fallback shortlist
│   ├── monthly.py         # job mensile, sondaggio, spareggio, vincitore
│   ├── manual_polls.py    # sondaggio manuale admin sugli ultimi archiviati
│   ├── tournament.py      # torneo annuale, tabellone, turni, spareggi
│   ├── polls.py           # persistenza sondaggi e conteggi aggregati
│   ├── reminders.py       # parsing durate, cifratura, invio singolo promemoria
│   ├── processor.py       # elaborazione update, deduplica update_id, comandi
│   ├── retention.py       # pulizia automatica metadati scaduti
│   ├── security.py        # Fernet e HMAC del creatore
│   ├── logging_setup.py   # log sicuri e filtro di redazione segreti
│   ├── links.py           # link ai post del canale privato
│   ├── models.py          # DTO minimali (nessun testo dei messaggi)
│   └── timeutil.py        # UTC, Europe/Rome, confini mese, mesi di calendario
├── tests/                 # test automatici con gateway finto, nessuna rete
├── deploy/telegram-awards-bot.service
├── docs/SECURITY_CHECKLIST.md
├── requirements.txt / requirements-dev.txt
├── pyproject.toml          # configurazione pytest
├── .env.example            # solo segnaposto fittizi
├── .gitignore
└── README.md
```

Scelte principali:

- **Core indipendente da Telegram**: il processore e i servizi parlano con il
  protocollo `Gateway`; in produzione `TelegramBotGateway` usa
  `python-telegram-bot`, nei test `FakeGateway` è in memoria.
- **Un solo processo, SQLite con transazioni esplicite** (`BEGIN IMMEDIATE`):
  ogni update viene elaborato con `update_id` registrato nella stessa
  transazione delle modifiche ai contatori, così un update duplicato non
  altera due volte i dati.
- **Side effect di rete fuori dalla transazione**: prima si calcola e committa
  lo stato, poi si chiama Telegram, poi si registra l'esito. I passi già
  registrati non vengono ripetuti in caso di errore temporaneo o riavvio.
- **Scheduler asincrono** ogni `SCHEDULER_INTERVAL_SECONDS` (default 5s):
  promemoria, archiviazioni in attesa, job mensili, torneo, pulizia retention
  giornaliera.
- **Log sintetici**: solo codici e conteggi; nessun payload Telegram, testo,
  caption, nome, username, token o chiave. I logger di `python-telegram-bot`,
  `httpx`, `httpcore` sono forzati a `CRITICAL`; un filtro di redazione
  sostituisce comunque eventuali segreti noti.

---

## 3. Limiti ufficiali della Telegram Bot API

Il bot usa **solo la Bot API ufficiale** con long polling: nessun account
personale automatizzato, nessuna libreria che aggira i limiti, nessuna porta
HTTP pubblica, nessun webhook.

Limiti da conoscere e accettare:

1. **Nessuna cronologia passata**: la Bot API non permette di scaricare o
   scorrere la cronologia di gruppo o canale. La raccolta inizia quando il bot
   è attivo. Messaggi scritti prima dell'avvio non hanno contesto ricostruibile
   in modo affidabile.
2. **Il bot deve restare attivo**: Telegram conserva gli aggiornamenti non
   letti solo per un tempo limitato. Se il bot resta spento a lungo può
   perdere messaggi e reaction; inoltre solo mentre è attivo può inviare i
   promemoria all'orario previsto e chiudere i sondaggi alla scadenza.
3. **Reaction**: per ricevere `message_reaction` e `message_reaction_count` il
   bot deve essere **amministratore** del gruppo e gli aggiornamenti devono
   essere richiesti esplicitamente (il bot lo fa già con `allowed_updates`).
   Le reaction si contano come somma dei conteggi per emoji; non si deduce il
   numero di persone distinte (vietato anche salvare l'ID di chi reagisce).
   Le reaction personalizzate e a pagamento sono conteggiate in categorie
   aggregate (`custom`, `paid`).
4. **Messaggi del gruppo**: per ricevere tutti i messaggi e costruire il
   contesto, il bot deve essere amministratore senza altri permessi superflui
   (niente gestione membri, cancellazione messaggi, ecc.).
5. **Risposte dirette**: sono contate solo le risposte Telegram esplicite
   (`reply_to_message.message_id`). Una citazione copiata o scritta senza
   collegamento non è attribuibile. Il conteggio parte dall'avvio del bot.
6. **Inoltro**: si usa `forwardMessage` per conservare provenienza e contenuto
   originali. Un messaggio cancellato, privato o non inoltabile genera un
   errore sintetico; il contesto viene segnalato come incompleto. Il contenuto
   non viene salvato in SQLite per compensare.
7. **Canale privato**: l'inoltro include messaggi di altri membri del gruppo e
   il contesto scelto. Il canale deve essere privato e accessibile solo a
   persone autorizzate; i link `https://t.me/c/...` funzionano solo per i
   membri del canale.
8. **Sondaggi nativi**: anonimi, a scelta singola, con revoto consentito
   (`allows_revoting=True`). La Bot API accetta al massimo 10 opzioni (il bot
   valida `MONTHLY_SHORTLIST_SIZE` tra 2 e 10). La chiusura alla scadenza è
   fatta dal bot con `stopPoll`; non esiste un `getPoll` e i conteggi aggregati
   arrivano anche con gli aggiornamenti `poll`. Per i sondaggi anonimi non
   vengono raccolti né salvati ID dei votanti.
9. **Idempotenza lato Telegram**: `forwardMessage`, `sendMessage`,
   `sendPoll` non hanno chiave di idempotenza. Il bot evita duplicati
   registrando ogni passo e riprendendo da lì, ma resta un caso ambiguo se il
   processo muore esattamente tra l'invio a Telegram e la registrazione
   dell'ID restituito (vedi §12).
10. **Limiti di dimensione**: intestazioni, domande e opzioni dei sondaggi
    sono generate con etichette brevi e date; i testi dei promemoria sono
    limitati a 3000 caratteri.
11. **Sondaggio manuale**: anche `/sondaggio` non legge la cronologia del
    canale (impossibile con la Bot API): sceglie gli ultimi N messaggi
    **archiviati** di cui il bot ha metadati e riferimenti ai post, ordinati
    per data di archiviazione nel canale (poi data messaggio e `message_id`
    decrescenti). Non include post arbitrari pubblicati manualmente nel canale.

---

## 4. Dati letti, inoltrati, memorizzati e conservati

### Dati letti (in memoria, durante l'elaborazione dell'update)

- metadati di messaggi del gruppo sorgente: `chat_id`, `message_id`, data,
  topic/thread, `reply_to_message_id`, autore solo per capire se è un bot e
  per l'HMAC del promemoria;
- testo **solo** se il messaggio è un comando (`/ricorda`, `/nomina`, …),
  usato in memoria e mai scritto su disco o nei log;
- reaction: elenco delle emoji presenti prima/dopo per l'utente, oppure
  conteggi aggregati; l'ID dell'autore della reaction viene ignorato;
- payload dei messaggi a cui si risponde con `/nomina` limitatamente a data,
  topic e riferimento al padre.

### Dati inoltrati nel canale privato

- il messaggio candidato e i messaggi di contesto tramite inoltro Telegram
  (contenuto originale conservato da Telegram nel canale);
- un'intestazione sintetica (data, reaction totali, risposte dirette, motivo,
  numero messaggi di contesto, indicazione del candidato);
- un marcatore `👉 Messaggio candidato` prima del candidato;
- eventuale nota `⚠️ Contesto incompleto`;
- classifiche sintetiche con etichette e link ai post di archivio, domande e
  opzioni dei sondaggi, annunci di vincitore/campione.

### Dati salvati in SQLite

| Tabella | Contenuto | Conservazione |
|---|---|---|
| `messages` | `chat_id`, `message_id`, data UTC, `topic_id`, `reply_to_message_id`, conteggio risposte, flag osservato, stato archivio e riferimenti ai post del canale, piano di contesto (solo ID/data) | 13 mesi, salvo candidati di votazioni/tornei aperti |
| `reaction_counts` | chiave emoji (o `custom`/`paid`) e conteggio aggregato | come il messaggio (cascade) |
| `processed_updates` | `update_id` e timestamp di elaborazione | 7 giorni |
| `reminders` | `chat_id`, `topic_id`, HMAC del creatore, testo cifrato Fernet, scadenza UTC, stato; **nessun ID Telegram del creatore** | testo cancellato subito dopo invio/annullamento/scadenza; riga di metadati fino a 13 mesi dalla conclusione |
| `monthly_runs` | anno/mese, stato, shortlist (ID, date, conteggi), ID post/sondaggi, risultati aggregati, vincitore | 13 mesi, salvo torneo dell'anno ancora in corso |
| `polls` | `poll_id`, `message_id`, tipo (`monthly`, `tournament`, `manual`, relativi spareggi), domanda, opzioni/etichette, conteggi aggregati, totali | 13 mesi dalla chiusura |
| `manual_polls` | stato, domanda, durata, candidati (ID, date, conteggi, riferimenti archivio), ID post elenco/sondaggio/spareggio/risultato, conteggi aggregati e vincitore | 13 mesi dalla conclusione (sondaggi non conclusi preservati) |
| `tournaments`, `tournament_participants`, `tournament_rounds`, `tournament_matches` | anno, stato, seed, coppie, ID sondaggi, conteggi aggregati, vincitori, campione | 13 mesi dalla conclusione (tornei aperti preservati) |

### Dati mai salvati

- testo, caption, media, nome visualizzato, username, profilo dei membri;
- payload Telegram completi;
- ID dell'autore delle reaction, ID dei votanti, associazione voto↔persona;
- token, chiavi Fernet/HMAC o configurazione nel database;
- backup o log dentro il repository.

### Pseudonimizzazione e cifratura

- Il creatore di un promemoria è riconosciuto con
  `HMAC-SHA256(OWNER_HMAC_KEY, "<chat_id>:<user_id>")`. È un dato
  **pseudonimizzato, non anonimo**: chi possiede la chiave può verificare
  l'associazione provando gli ID; senza chiave non è reversibile.
- Il testo del promemoria è cifrato con Fernet: la chiave sta solo
  nell'ambiente/di servizio, mai nel database o nel repository.

### Retention automatica

`RetentionService.cleanup` gira all'avvio e poi ogni 24 ore:

- elimina i messaggi con data (o primo avvistamento) oltre
  `METADATA_RETENTION_MONTHS` (default 13), **tranne** i candidati di
  `monthly_runs` non concluse/in attesa amministratore, i partecipanti a
  tornei `active`/`awaiting_admin` e i candidati di sondaggi aperti;
- elimina `processed_updates` più vecchi di 7 giorni;
- elimina righe promemoria concluse (`sent`, `cancelled`, `expired`, `failed`)
  più vecchie della retention;
- elimina sondaggi chiusi/errore e run mensili concluse oltre la retention,
  preservando i risultati necessari a tornei aperti;
- elimina tornei `completed`/`not_held` oltre la retention.

### Avviso da pubblicare nel gruppo

> Questo gruppo usa un bot che, mentre è attivo, legge i metadati dei messaggi
> (data, risposte, reaction) per creare classifiche e archiviare i messaggi
> più apprezzati. I messaggi che raggiungono la soglia di reaction o che
> vengono nominati con `/nomina` vengono inoltrati, con un contesto, nel
> canale privato accessibile solo alle persone autorizzate. I testi dei
> messaggi non vengono salvati nel database; fanno eccezione i testi dei
> promemoria `/ricorda`, cifrati e cancellati dopo l'invio o l'annullamento.
> Ricorda che `/ricorda` e il suo testo sono visibili al gruppo come qualsiasi
> altro messaggio.

---

## 5. Configurazione

Tutte le impostazioni sono variabili d'ambiente; in locale `python-dotenv`
carica automaticamente un file `.env` nella directory di lavoro. Su Linux in
produzione si usa un `EnvironmentFile` di systemd. Copiare `.env.example` e
sostituire solo i segnaposto.

### Variabili obbligatorie

| Variabile | Descrizione |
|---|---|
| `TELEGRAM_BOT_TOKEN` | Token di @BotFather. Segreto. |
| `SOURCE_GROUP_ID` | ID negativo del gruppo sorgente. |
| `PRIVATE_CHANNEL_ID` | ID negativo del canale privato. |
| `REMINDER_ENCRYPTION_KEY` | Chiave Fernet (32 byte url-safe base64) per cifrare i promemoria. Segreto. |
| `OWNER_HMAC_KEY` | Chiave segreta (≥16 caratteri, diversa dalla precedente) per l'HMAC del creatore. Segreto. |

Generazione chiavi:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

### Variabili con valore predefinito

| Variabile | Default | Note |
|---|---|---|
| `TIMEZONE` | `Europe/Rome` | Fuso per visualizzazione, confini mese e scadenze; in DB sempre UTC. |
| `AUTO_FORWARD_REACTIONS` | `5` | Soglia reaction totali; configurabile in un solo punto. |
| `MONTHLY_SHORTLIST_SIZE` | `10` | Finalisti mensili; validato tra 2 e 10 (limite opzioni poll). |
| `CONTEXT_MESSAGES_BEFORE` | `3` | Messaggi precedenti inclusi nel contesto. |
| `CONTEXT_MESSAGES_AFTER` | `3` | Messaggi successivi inclusi nel contesto. |
| `CONTEXT_WINDOW_MINUTES` | `5` | Finestra temporale per i vicini. |
| `MAX_REPLY_CHAIN_DEPTH` | `10` | Profondità massima catena reply. |
| `MONTHLY_VOTE_DURATION_HOURS` | `24` | Durata sondaggio mensile. |
| `TOURNAMENT_ROUND_HOURS` | `24` | Durata di un turno del torneo. |
| `TIEBREAK_VOTE_HOURS` | `12` | Durata spareggi. |
| `REMINDER_MIN_MINUTES` | `1` | Durata minima promemoria. |
| `REMINDER_MAX_DAYS` | `365` | Durata massima promemoria. |
| `REMINDER_MAX_LATE_DAYS` | `7` | Oltre questo ritardo il promemoria scade senza essere inviato. |
| `METADATA_RETENTION_MONTHS` | `13` | Retention metadati. |
| `DATABASE_PATH` | `data/awards_bot.sqlite3` | In produzione: `/var/lib/telegram-awards-bot/awards_bot.sqlite3`. |
| `ADMIN_USER_IDS` | vuoto | ID numerici separati da virgola; abilitano `/stato`, `/votazioni` e notifiche private. |
| `TOURNAMENT_EXTRA_FINALISTS` | `runner_up` | `runner_up` (migliori secondi classificati mensili), `none`, `top_ranked` (migliori archiviati dell'anno per reaction/risposte). |
| `TOURNAMENT_SEEDING` | `standard` | `standard` (teste di serie 1..N con bye ai migliori) oppure `random` (mescolamento cifrato, salvato nel DB). |
| `LOG_LEVEL` | `INFO` | Livello del logger applicativo. I logger PTB/httpx restano `CRITICAL`. |
| `SCHEDULER_INTERVAL_SECONDS` | `5` | Frequenza ciclo scheduler. |

Validazione all'avvio: se manca o non è valida una variabile obbligatoria, il
bot si ferma con un messaggio che cita **solo il nome della variabile** (mai
il valore di token o chiavi).

---

## 6. Configurazione manuale su Telegram

### 6.1 Creazione del bot con BotFather

1. Aprire [@BotFather](https://t.me/BotFather), inviare `/newbot`, scegliere
   nome e username.
2. Copiare il token ricevuto **solo** nel file `.env`/ambiente locale.
3. Opzionale: `/setcommands` per mostrare il menu dei comandi ai membri del
   gruppo:
   ```
   nomina - Archivia il messaggio a cui rispondi
   ricorda - Crea un promemoria: /ricorda <durata> <testo>
   promemoria - Elenca i tuoi promemoria attivi
   annulla - Annulla un tuo promemoria: /annulla <id>
   aiuto - Mostra i comandi
   ```
   I comandi `/stato` e `/votazioni` possono essere aggiunti solo se si vuole;
   restano comunque riservati a `ADMIN_USER_IDS`.

### 6.2 Gruppo sorgente

1. Aggiungere il bot al gruppo e promuoverlo **amministratore**.
2. Permessi consigliati: **solo** quelli necessari a essere amministratore e
   ricevere i messaggi; non concedere gestione membri, cancellazione messaggi
   o altri privilegi superflui. Non serve il permesso di inviare messaggi in
   generale (il bot pubblica solo risposte a comandi e promemoria); se
   preferisci, abilita la scrittura per i promemoria.
3. Il bot deve essere amministratore anche per ricevere gli aggiornamenti
   sulle reaction; essendo amministratore riceve tutti i messaggi del gruppo e
   può costruire il contesto.
4. Il bot registra come gruppo sorgente solo `SOURCE_GROUP_ID` e ignora altre
   chat. Se rinomini il gruppo o cambi tipo, l'ID può cambiare: aggiornalo.
5. Comunica ai membri l'avviso privacy del §4.

### 6.3 Canale privato

1. Creare un canale **privato** e aggiungere il bot come amministratore con i
   permessi di **pubblicare messaggi** (necessario per messaggi, inoltri e
   sondaggi). Non servono permessi di cancellazione o gestione membri.
2. Aggiungere al canale solo le persone autorizzate.
3. Impostare `PRIVATE_CHANNEL_ID` con l'ID negativo del canale (può essere
   letto inoltrando un messaggio del canale a un bot di debug **solo in
   locale**, oppure tramite API; non inserirlo mai nel repository).

### 6.4 Aggiornamenti richiesti

Il codice imposta già `allowed_updates = ["message", "message_reaction",
"message_reaction_count", "poll"]` e usa `drop_pending_updates=False`, così
gli update in sospeso non vengono scartati al riavvio.

---

## 7. Installazione locale (sviluppo e test)

Requisiti: Python 3.11+ (testato con 3.11; serve `tzdata` su Windows), Git
opzionale.

```powershell
# Windows PowerShell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt -r requirements-dev.txt
Copy-Item .env.example .env
# compilare .env con valori locali reali (solo in locale, mai versionato)
python -m pytest -q
python -m awards_bot
```

```bash
# Linux / macOS
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
cp .env.example .env
# compilare .env con valori locali reali
pytest -q
python -m awards_bot
```

Avvio: `python -m awards_bot` dalla cartella del progetto (legge `.env` e
resta in attesa con long polling; `Ctrl+C` per arresto pulito).

---

## 8. Installazione su VPS Linux (Debian/Ubuntu LTS) con systemd

Procedura di riferimento per Debian 12/13 o Ubuntu 22.04/24.04 LTS. Usare un
utente di sistema non-root e tenere il database **fuori** dalla cartella del
repository.

```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip sqlite3 rsync

# Utente di sistema non privilegiato
sudo useradd --system --home-dir /var/lib/telegram-awards-bot \
     --shell /usr/sbin/nologin telegram-awards-bot

# Directory dati e backup (private)
sudo install -d -m 700 -o telegram-awards-bot -g telegram-awards-bot /var/lib/telegram-awards-bot
sudo install -d -m 700 -o telegram-awards-bot -g telegram-awards-bot /var/lib/telegram-awards-bot/backups

# Codice applicativo (copia senza .env, data/ e altri file ignorati)
sudo install -d -m 755 /opt/telegram-awards-bot
sudo rsync -a --delete --exclude '.env' --exclude '.venv' --exclude 'data' \
     --exclude '*.db*' --exclude '*.sqlite*' --exclude '__pycache__' \
     ./ /opt/telegram-awards-bot/

# Ambiente virtuale
cd /opt/telegram-awards-bot
sudo python3 -m venv .venv
sudo .venv/bin/pip install --upgrade pip
sudo .venv/bin/pip install -r requirements.txt
sudo chown -R root:root /opt/telegram-awards-bot

# File ambiente di servizio (permessi 600 root:root)
sudo install -m 600 -o root -g root /percorso/del/tuo/env /etc/telegram-awards-bot.env
sudo nano /etc/telegram-awards-bot.env
# Impostare almeno:
#   DATABASE_PATH=/var/lib/telegram-awards-bot/awards_bot.sqlite3
#   e tutti i segreti/ID reali

# Servizio systemd
sudo cp deploy/telegram-awards-bot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now telegram-awards-bot
sudo systemctl status telegram-awards-bot
sudo journalctl -u telegram-awards-bot -f
```

Il file unit fornito (`deploy/telegram-awards-bot.service`) esegue il processo
come utente `telegram-awards-bot`, con riavvio automatico su crash
(`Restart=on-failure`), arresto pulito su `SIGTERM`, `ProtectSystem=strict`,
`NoNewPrivileges`, `PrivateTmp`, `UMask=0077` e scrittura consentita solo in
`/var/lib/telegram-awards-bot`.

Aggiornamento del codice:

```bash
sudo systemctl stop telegram-awards-bot
sudo rsync -a --delete --exclude '.env' --exclude '.venv' --exclude 'data' \
     --exclude '*.db*' --exclude '*.sqlite*' --exclude '__pycache__' \
     ./ /opt/telegram-awards-bot/
sudo chown -R root:root /opt/telegram-awards-bot
sudo systemctl start telegram-awards-bot
```

### Backup e ripristino del database

Il database contiene metadati sensibili (ID chat/messaggi, conteggi, stato) e
testi di promemoria cifrati: mantenere backup privati (`600`) fuori dal
repository. Le chiavi (`REMINDER_ENCRYPTION_KEY`, `OWNER_HMAC_KEY`) vanno
custodite **separatamente** dal backup del database: senza la chiave Fernet i
promemoria pendenti non sono recuperabili, senza chiave HMAC i creatori non
sono più riconoscibili.

Backup online consistente con SQLite (anche con servizio attivo):

```bash
sudo -u telegram-awards-bot sqlite3 /var/lib/telegram-awards-bot/awards_bot.sqlite3 \
  ".backup '/var/lib/telegram-awards-bot/backups/awards_bot_$(date +%Y%m%d_%H%M%S).sqlite3'"
sudo chmod 600 /var/lib/telegram-awards-bot/backups/*.sqlite3
```

Copiare poi il file di backup in una destinazione separata e cifrata. Non
copiare `-wal`/`-shm` a mano: usare `.backup`.

Ripristino:

```bash
sudo systemctl stop telegram-awards-bot
sudo cp /var/lib/telegram-awards-bot/backups/awards_bot_AAAAMMGG_HHMMSS.sqlite3 \
        /var/lib/telegram-awards-bot/awards_bot.sqlite3
sudo chown telegram-awards-bot:telegram-awards-bot /var/lib/telegram-awards-bot/awards_bot.sqlite3
sudo chmod 600 /var/lib/telegram-awards-bot/awards_bot.sqlite3
sudo rm -f /var/lib/telegram-awards-bot/awards_bot.sqlite3-wal /var/lib/telegram-awards-bot/awards_bot.sqlite3-shm
sudo systemctl start telegram-awards-bot
```

---

## 9. Comandi

### Gruppo

| Comando | Uso |
|---|---|
| `/nomina` | Come **risposta** a un messaggio: lo archivia nel canale (anche sotto soglia) e lo rende eleggibile per la classifica mensile. Se è già archiviato risponde con una conferma sintetica senza duplicare. Se il messaggio è antecedente all'attivazione, viene archiviato quando possibile segnalando il contesto parziale. |
| `/ricorda <durata> <testo>` | Crea un promemoria. Esempi: `/ricorda 24h ricordati la partita`, `/ricorda 2h30m spegni il forno`, `/ricorda 3g 4h prenota il ristorante`. Unità: `m` minuti, `h` ore, `g` o `d` giorni; durate composte. Durata dall'ora di ricezione del comando (data Telegram del messaggio). |
| `/promemoria` | Elenca i propri promemoria attivi (ID, scadenza locale, testo). |
| `/annulla <id>` | Annulla un proprio promemoria, oppure uno qualsiasi se si è amministratore configurato o amministratore del gruppo. |
| `/aiuto` | Elenco comandi e nota privacy. |

Nota: `/ricorda` e il suo testo sono visibili al gruppo come qualsiasi altro
messaggio; il testo non viene ripetuto nei log né nella conferma, è salvato
solo cifrato e viene cancellato subito dopo invio o annullamento. Il bot deve
essere attivo all'orario previsto. Se riparte e trova promemoria scaduti da
non oltre `REMINDER_MAX_LATE_DAYS`, li invia una sola volta con la dicitura
`(in ritardo)`; quelli scaduti da più tempo vengono marcati `expired` senza
invio massivo.

### Amministrazione (solo `ADMIN_USER_IDS`)

| Comando | Uso |
|---|---|
| `/stato` | Stato sintetico: messaggi osservati/archiviati/in attesa/falliti, sondaggi aperti, procedure mensili in corso, promemoria in attesa, tornei recenti, ora locale. Funziona in gruppo o in chat privata con il bot. |
| `/votazioni` | Elenco dei sondaggi aperti con scadenza e conteggi aggregati per etichetta, più gli ultimi chiusi. |
| `/risolvi` | Senza argomenti elenca le parità persistenti in attesa con i candidati e il comando pronto. Per risolvere: `/risolvi mensile <AAAA-MM> <ETICHETTA>` (es. `/risolvi mensile 2026-11 B`), `/risolvi torneo <AAAA> <TURNO> <SFIDA> <ETICHETTA>` (es. `/risolvi torneo 2026 2 1 A`) oppure `/risolvi sondaggio <ID> <ETICHETTA>` (es. `/risolvi sondaggio 1 B`). Funziona in gruppo o in chat privata con il bot. |
| `/sondaggio [N] [durata]` | Avvia un sondaggio manuale nel canale prendendo gli ultimi N messaggi archiviati (default 5, tra 2 e 10). Esempi: `/sondaggio`, `/sondaggio 8`, `/sondaggio 8 24h`, `/sondaggio 5 2h30m`. Durata predefinita: `MONTHLY_VOTE_DURATION_HOURS` (24h). Unità durata: `m`, `h`, `g`/`d`; limiti minimo/massimo pari a `REMINDER_MIN_MINUTES`/`REMINDER_MAX_DAYS`. Funziona in gruppo o in chat privata con il bot. |

Le notifiche che richiedono intervento umano (parità persistente, errori di
creazione/chiusura sondaggio, candidati non archiviabili) vengono inviate in
privato a ciascun ID in `ADMIN_USER_IDS`; se nessun invio riesce, vengono
pubblicate nel canale privato. Ricorda che Telegram consente a un bot di
scrivere in privato a un utente solo se questi ha avviato il bot.

---

## 10. Regole di classifica, votazione e torneo

### 10.1 Archiviazione e contesto

- Un messaggio viene archiviato automaticamente quando il totale reaction
  corrente è `>= AUTO_FORWARD_REACTIONS`; una sola volta. Se il totale scende
  sotto soglia l'archivio resta. Gli aggiornamenti successivi aggiornano i
  metadati.
- Il blocco contestuale usa solo messaggi con metadati già osservati dal bot:
  - fino a `CONTEXT_MESSAGES_BEFORE` precedenti e `CONTEXT_MESSAGES_AFTER`
    successivi, nello stesso topic, entro `CONTEXT_WINDOW_MINUTES` minuti dal
    candidato, esclusi i messaggi del bot;
  - catena dei reply del candidato risalendo fino a `MAX_REPLY_CHAIN_DEPTH`
    livelli (senza attraversare topic diversi);
  - unione senza duplicati, ordine cronologico.
- Nel canale: intestazione sintetica (data locale, reaction totali, risposte
  dirette, motivo, numero messaggi di contesto, indicazione del candidato),
  poi messaggi in ordine cronologico con `👉 Messaggio candidato` subito prima
  del candidato. Se un contesto non è inoltraibile si prosegue con gli altri e
  si invia `⚠️ Contesto incompleto`; alcuni casi (finestra/reply catena troncata
  o messaggio pre-avvio) sono segnalati come contesto parziale.

### 10.2 Classifica mensile

- Mese di calendario in `Europe/Rome`; ordinamento: reaction totali ↓,
  risposte dirette ↓, data ↑, `message_id` ↑.
- Eleggibili: tutti i messaggi archiviati nel mese (automatici o nominati
  manualmente) più i non archiviati con almeno 1 reaction per completare la
  shortlist.
- Selezione: prima gli archiviati ordinati; se non bastano a raggiungere
  `MONTHLY_SHORTLIST_SIZE`, si aggiungono i migliori non archiviati con 4
  reaction, poi 3, 2 e infine 1 (zero reaction mai, salvo nomina manuale). I
  finalisti sono poi mostrati in ordine di classifica ed etichettati `A`, `B`,
  …
- I candidati non ancora archiviati vengono archiviati con lo stesso sistema
  (intestazione + contesto + inoltro); i già archiviati non vengono
  ripubblicati e si usano i loro riferimenti esistenti.
- Viene pubblicata nel canale la classifica sintetica con link ai post di
  archivio. Con meno di 2 candidati la classifica viene pubblicata ma **non**
  si crea un sondaggio.
- Sondaggio nativo anonimo a scelta singola con opzioni `A · gg/mm`, durata
  `MONTHLY_VOTE_DURATION_HOURS`, revoto consentito. Alla chiusura si salvano
  solo ID sondaggio, candidati associati, conteggi aggregati e vincitore.
- Parità al primo posto → spareggio anonimo tra i pari merito con durata
  `TIEBREAK_VOTE_HOURS`. Se anche lo spareggio è in parità, il processo si
  ferma (`awaiting_admin`), nessun vincitore viene scelto e gli amministratori
  vengono avvisati con il comando pronto: `/risolvi mensile <AAAA-MM> <ETICHETTA>`
  registra il vincitore scelto, riordina i risultati e pubblica l'annuncio nel
  canale.
- Il job di fine mese è idempotente: un riavvio non duplica classifica,
  finalisti, sondaggi o annuncio del vincitore. Per evitare classifiche vuote
  al primo avvio, il job del mese precedente viene creato automaticamente solo
  se il mese corrente è entro i primi 10 giorni (altrimenti non viene
  recuperato; vedi §12).

### 10.3 Torneo annuale

- Viene creato dopo che l'ultima votazione mensile di dicembre dell'anno è
  conclusa (run `resolved`/`no_poll`/`awaiting_admin`/`failed`).
- Partecipanti iniziali: fino a 12 vincitori mensili (mesi in ordine) più
  finalisti aggiuntivi secondo `TOURNAMENT_EXTRA_FINALISTS`:
  - `runner_up` (default): i migliori secondi classificati delle votazioni
    mensili, ordinati per voti dello spareggio/sondaggio finale ↓, mese ↑;
  - `none`: nessun aggiuntivo;
  - `top_ranked`: i migliori messaggi archiviati dell'anno non già scelti, per
    reaction ↓, risposte ↓, data ↑, `message_id` ↑.
- Nessun candidato viene inventato o duplicato: al massimo 16 partecipanti
  distinti. Con meno di 2 candidati il torneo non si tiene e il canale spiega
  l'esito.
- Tabellone: dimensione = potenza di 2 immediatamente superiore al numero di
  partecipanti (2, 4, 8 o 16). I posti vuoti sono **passaggi diretti** (bye)
  assegnati ai migliori teste di serie con seeding standard
  (`TOURNAMENT_SEEDING=random` mescola i partecipanti prima di assegnare i
  seed e salva tutto nel DB). Partecipanti e abbinamenti sono salvati: un
  riavvio non li cambia.
- Turni con 16 partecipanti: Ottavi di finale → Quarti di finale → Semifinali
  → Finale. Tutte le sfide dello stesso turno partono insieme con la stessa
  scadenza (`TOURNAMENT_ROUND_HOURS`); il turno successivo si crea solo quando
  tutte le sfide del precedente sono concluse.
- Ogni sfida pubblica una scheda con i due candidati, data/reaction/risposte e
  link ai rispettivi blocchi di contesto già archiviati nel canale (non
  vengono rinviate copie dei messaggi), poi un sondaggio nativo anonimo a
  scelta singola con due opzioni `A · gg/mm` e `B · gg/mm`.
- Parità → spareggio anonimo tra i due con durata `TIEBREAK_VOTE_HOURS`; se
  persiste, la sfida e il torneo passano in `awaiting_admin` con avviso agli
  amministratori, senza vincitore casuale e senza turni successivi. Un
  amministratore risolve con `/risolvi torneo <AAAA> <TURNO> <SFIDA> <ETICHETTA>`;
  quando non restano altre sfide in attesa il torneo riparte automaticamente
  (turno successivo o proclamazione del campione). Alla fine il canale
  annuncia il campione.

### 10.4 Sondaggio manuale

- Comando admin: `/sondaggio [N] [durata]`; `N` è il numero di candidati
  (default 5, validato tra 2 e 10, limite opzioni Telegram). Se `N` è omesso
  si usano 5 candidati; se la durata è omessa si usa
  `MONTHLY_VOTE_DURATION_HOURS` (default 24h).
- Candidati: gli ultimi `N` messaggi **archiviati** nel canale (ordinati per
  data di archiviazione ↓, data messaggio ↓, `message_id` ↓). Non vengono
  letti post arbitrari del canale perché la Bot API non espone la cronologia.
  Servono almeno 2 messaggi archiviati, altrimenti il comando risponde con un
  errore e non crea nulla.
- Nel canale viene pubblicato prima un elenco numerato con etichette `A`, `B`,
  …, data locale, reaction, risposte dirette e link al post di archivio; poi
  il sondaggio nativo anonimo a scelta singola con opzioni `A · gg/mm`, ecc.
  (revoto consentito).
- Alla scadenza il bot chiude il sondaggio con `stopPoll`, salva in
  `manual_polls` e `polls` solo ID sondaggio, candidati associati, conteggi
  aggregati, totali e vincitore, e annuncia il vincitore nel canale (con link
  all'archivio). In caso di parità crea uno spareggio anonimo tra i pari
  merito con durata `TIEBREAK_VOTE_HOURS`; se persiste, il sondaggio passa in
  `awaiting_admin` e gli amministratori vengono avvisati con il comando
  `/risolvi sondaggio <ID> <ETICHETTA>`.
- Un riavvio non duplica elenco, sondaggio, spareggio o annuncio: gli stati
  `creating_poll`/`creating_tiebreak` senza ID dopo un riavvio non vengono
  reinviati e richiedono verifica manuale, come per gli altri sondaggi.
- `/votazioni` elenca anche i sondaggi manuali aperti/chiusi con i conteggi.

---

## 11. Test automatici

I test non richiedono un bot reale né rete: usano un `FakeGateway` in memoria
e dati sintetici. Esecuzione:

```bash
pytest -q
```

Copertura prevista (114 test):

- configurazione mancante/invalida e segreti assenti dai messaggi d'errore;
- cifratura/chiave errata, HMAC, filtro redazione log e logger PTB;
- parsing durate promemoria (`24h`, `2h30m`, `3g 4h`), limiti, formati ambigui;
- creazione promemoria, scadenza da data messaggio, invio singolo, ritardo,
  scadenza oltre il massimo, annullamento creatore/admin/non autorizzato,
  lista, retry, recovery di invii interrotti, testo non presente nel file DB;
- reaction individuali (aggiunta/rimozione/cambio), emoji multiple, conteggi
  aggregati sostituiti, `update_id` duplicati e transazioni, soglia 5 e
  mancata duplicazione degli inoltri, placeholder per messaggi pre-avvio;
- conteggio solo risposte Telegram esplicite, esclusione bot e comandi;
- contesto: finestra temporale, topic, limiti prima/dopo, catena reply,
  profondità massima, deduplicazione, ordine cronologico, errori di inoltro,
  ripresa dopo errore temporaneo senza duplicare l'intestazione;
- nomina manuale sotto soglia, già archiviato, messaggio pre-avvio parziale,
  `/nomina` senza risposta;
- classifica e spareggi reaction/risposte/data/ID, fallback 4→3→2→1, esclusione
  zero reaction, nomina manuale, shortlist troncata;
- job mensile: creazione classifica, archiviazione fallback, sondaggio,
  idempotenza, chiusura con vincitore, riavvio, meno di 2 candidati, nessun
  candidato, spareggio, parità persistente, retry errore temporaneo,
  risoluzione admin con `/risolvi mensile`;
- torneo: 16 partecipanti (12 vincitori + 4 secondi), tabellone a 4 turni,
  sfide parallele, avanzamento solo a turno concluso, riavvio senza duplicati,
  tabellone ridotto con bye, meno di 2 candidati, deduplicazione candidati,
  spareggio e parità persistente, campione, `top_ranked`, risoluzione admin
  con `/risolvi torneo` (anche con più sfide in attesa nello stesso turno);
- sondaggio manuale: selezione ultimi N archiviati, etichette/date/link,
  durata personalizzata e validazione, salvataggio esito e vincitore dopo
  riavvio, spareggio con vincitore, parità persistente con `/risolvi
  sondaggio`, retry errore temporaneo senza duplicare l'elenco;
- retention: vecchi metadati eliminati, candidati di tornei/run aperti
  preservati, `processed_updates`, promemoria e tornei conclusi puliti;
- privacy: nessun testo segreto né ID utente nel dump del DB e nei log;
- wiring PTB: handler registrati, `allowed_updates`, estrazione eventi minimi.

---

## 12. Limiti non risolti e decisioni da confermare

1. **Finestra di backfill mensile (10 giorni)**: il job del mese precedente
   parte in automatico solo se il bot gira entro i primi 10 giorni del mese
   nuovo; se il bot è spento più a lungo, quel mese non viene recuperato (per
   evitare classifiche vuote al primo avvio). Se preferisci il recupero
   sempre, è una modifica di una costante in `monthly.py`.
2. **Crash nella finestra invio→registrazione**: Telegram non offre
   idempotenza per `forwardMessage`/`sendMessage`/`sendPoll`. Il bot riprende
   dai passi registrati (intestazione, marcatore, singoli inoltri; piano
   salvato) e, se trova uno stato `creating_poll`/`creating_tiebreak` senza ID
   sondaggio dopo un riavvio, **non** reinvia: avvisa gli amministratori e
   mette in `awaiting_admin`. Per i promemoria uno stato `sending` dopo un
   riavvio viene marcato `failed` senza reinvio (preferita la consegna al più
   una volta). Resta un caso teorico di duplicato se il processo muore
   esattamente dopo che Telegram ha accettato la richiesta ma prima della
   registrazione in SQLite: non eliminabile con la Bot API ufficiale.
3. **Parità persistenti**: risolte dagli amministratori configurati con
   `/risolvi`. Il comando agisce solo sugli stati di parità persistente
   (`tiebreak_tie`): per un mese registra il vincitore scelto e pubblica
   l'annuncio; per una sfida del torneo completa la sfida e fa ripartire il
   torneo solo quando non restano altre sfide in attesa; per un sondaggio
   manuale registra il vincitore e pubblica l'annuncio. Gli altri casi
   `awaiting_admin` (es. creazione sondaggio interrotta da un riavvio o errore
   di chiusura) restano da verificare manualmente sul database.
4. **Torneo: schede con link**: per rispettare "non ripubblicare messaggi già
   archiviati", ogni sfida mostra i candidati con i metadati e i link ai post
   di archivio già presenti nel canale, senza reinoltrare i messaggi. Se
   preferisci che ogni sfida ripubblichi i blocchi contestuali, è un cambio
   nella composizione della scheda sfida.
5. **Spareggio del secondo posto per il torneo**: con più candidati a pari
   merito per il secondo posto, l'ordine è deterministico per voti, poi mese,
   poi etichetta; non viene creato un ulteriore spareggio solo per il secondo
   posto.
6. **Amministratori**: `/stato` e `/votazioni` richiedono `ADMIN_USER_IDS`
   (se vuoto sono sempre negati). La cancellazione di un promemoria è
   consentita anche agli amministratori del gruppo verificati via
   `getChatMember`. Le notifiche private richiedono che l'admin abbia avviato
   il bot; altrimenti il messaggio finisce nel canale privato.
7. **Retry e rate limit**: lo scheduler ritenta le operazioni temporaneamente
   fallite al giro successivo (default 5s) e `python-telegram-bot` gestisce i
   limiti del long polling; non c'è un backoff esponenziale persistente per
   singole chiamate API, per non rischiare duplicati su timeout ambigui.
8. **Chiave Fernet**: se viene cambiata, i promemoria pendenti cifrati con la
   vecchia chiave non sono decifrabili e vengono marcati `failed` con testo
   eliminato. Ruotare solo senza promemoria pendenti.
9. **Inoltri e canale**: messaggi non inoltabili (cancellati, privati,
   protezione contenuti) producono contesto incompleto; un candidato non
   inoltabile viene marcato `failed` e non ritentato automaticamente, ma può
   essere ritentato con `/nomina`.
10. **Dati pre-avvio**: le reaction a messaggi mai osservati possono creare un
    segnaposto; il messaggio viene archiviato come candidato quando
    inoltabile, con data ricavata dall'inoltro e contesto segnalato parziale.

---

## 13. Checklist privacy e sicurezza prima di pubblicare

La checklist completa e i comandi di scansione sono in
[`docs/SECURITY_CHECKLIST.md`](docs/SECURITY_CHECKLIST.md). In sintesi, prima
di un push pubblico verificare che:

- [ ] `.env`, database, backup e log non siano versionati né presenti nella
      history;
- [ ] nessun token, ID reale, username, nome o contenuto reale compaia in
      codice, test, documentazione o history;
- [ ] `.env.example` contenga solo segnaposto;
- [ ] i test passino senza rete (`pytest -q`);
- [ ] in caso di token esposto sia stato revocato con BotFather (`/revoke`) e
      sostituito solo nel file ambiente locale/di produzione;
- [ ] database e backup siano privati (`600`), fuori dal repository, con le
      chiavi custodite separatamente.

Non sono presenti telemetria, analytics o servizi terzi.

---

## 14. Licenza

Distribuito con licenza [MIT](LICENSE) — Copyright (c) 2026 Difonzo.
