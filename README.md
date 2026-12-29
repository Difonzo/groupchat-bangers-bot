# Telegram Awards Bot

Bot Telegram per un gruppo privato di amici: reaction → candidati banger con
voto segreto nel canale privato, archivio con contesto, classifica e sondaggio
mensile, torneo annuale a eliminazione, sondaggi manuali e comandi admin.
Python + SQLite, solo Bot API ufficiale, long polling.

## Funzioni

- **Voto banger automatico**: quando un messaggio raggiunge `AUTO_FORWARD_REACTIONS` reaction totali (default 5) viene inoltrato una sola volta nel canale privato con il contesto e parte un sondaggio segreto `È un banger?` (`Sì` / `No`) di `BANGER_VOTE_HOURS`. Appena arrivano `BANGER_APPROVAL_VOTES` `Sì` (default 5) il banger viene confermato subito e il sondaggio viene eliminato dal canale. Appena arrivano `BANGER_REJECTION_VOTES` `No` (default 5) il sondaggio viene chiuso subito e il blocco viene eliminato. Se non viene deciso in anticipo, alla scadenza vince `Sì` con più voti di `No`; con `No` o parità il blocco e il sondaggio vengono eliminati dal canale e il messaggio resta escluso da classifiche e sondaggi. All'avvio i messaggi già oltre soglia vengono messi in coda.
- **Contesto**: fino a `CONTEXT_MESSAGES_BEFORE`/`AFTER` messaggi vicini nello stesso topic entro `CONTEXT_WINDOW_MINUTES`, più la catena dei reply (max `MAX_REPLY_CHAIN_DEPTH`), in ordine cronologico.
- **Formato nel canale**: la linea di apertura ha i trattini spezzati a metà da un link solo sulla scritta `🔗 Apri nel gruppo` (`---------------- <a>🔗 Apri nel gruppo</a> ----------------`) che apre il messaggio originale nel gruppo; sotto ci sono i messaggi del contesto. Non c’è linea di chiusura. Se un messaggio non è inoltraibile compare `Contesto incompleto`. Il link funziona solo per chi è membro del gruppo.
- **Nomina manuale**: `/nomina` come risposta a un messaggio lo manda nel canale con il contesto anche sotto soglia e lo sottopone allo stesso voto segreto banger; se respinto viene eliminato. Ogni utente può usare `/nomina` al massimo `MONTHLY_NOMINATION_LIMIT` volte per mese di calendario (default 5); il conteggio salva solo un HMAC dell'utente, non l'ID Telegram.
- **Classifica mensile**: per mese di calendario; ordina per reaction ↓, risposte dirette ↓, data e `message_id` ↑. Shortlist fino a `MONTHLY_SHORTLIST_SIZE` (max 10) usando solo i messaggi `archived`, cioè approvati con voto banger (o già archiviati prima del voto) e presenti nel canale. Con meno di 2 candidati nessun sondaggio.
- **Sondaggio mensile**: anonimo, scelta singola, revoto consentito, durata `MONTHLY_VOTE_DURATION_HOURS`. Parità → spareggio anonimo; se persiste, avviso agli admin e `/risolvi`.
- **Sondaggio manuale** (admin): `/sondaggio [N] [durata]` prende gli ultimi N messaggi archiviati (default 5, max 10) e pubblica **un solo post** con il sondaggio anonimo. Le opzioni mostrano etichetta, data e un'anteprima breve del testo (max 100 caratteri) presa da una cache volatile in memoria; sotto il sondaggio ci sono pulsanti link al messaggio originale nel gruppo. Poi salva esito e annuncia il vincitore.
- **Torneo annuale**: dopo dicembre, fino a 12 vincitori mensili + finalisti aggiuntivi (`TOURNAMENT_EXTRA_FINALISTS`); tabellone a 2/4/8/16 con passaggi diretti; turni in parallelo; sfide con link agli archivi e sondaggi anonimi; spareggi e campione.
- **Comandi admin**: `/stato`, `/votazioni`, `/risolvi`, `/sondaggio`, solo per `ADMIN_USER_IDS`.

## Struttura

```
awards_bot/
  bot.py          # long polling, handler, menu comandi con scope
  gateway.py      # adattatore Telegram + errori sintetici
  app_core.py     # servizi e scheduler
  config.py       # variabili d'ambiente e validazione
  db.py / store.py# SQLite, transazioni, metadati
  context.py / archive.py  # contesto, blocchi archivio, inoltri
  banger_votes.py     # voto segreto Sì/No e pulizia dei candidati bocciati
  ranking.py / monthly.py  # classifica e sondaggio mensile
  manual_polls.py / tournament.py / polls.py  # sondaggi manuali e torneo
  preview_cache.py    # anteprime brevi solo in RAM (mai su disco/DB)
  processor.py    # update, deduplica update_id, comandi
  retention.py    # pulizia metadati
  logging_setup.py, links.py, durations.py, models.py, timeutil.py
tests/            # test con gateway finto, nessuna rete
deploy/telegram-awards-bot.service
docs/SECURITY_CHECKLIST.md
.env.example
```

## Avvio locale

Requisiti: Python 3.11+ (serve `tzdata` su Windows).

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt -r requirements-dev.txt
Copy-Item .env.example .env
# compila .env con token e ID reali
pytest -q
python -m awards_bot
```

Su Linux/macOS: `python3 -m venv .venv`, `source .venv/bin/activate`, stessi comandi. `.env` è ignorato da Git.

Per produzione: copia i file sul server, installa `requirements.txt` in una `.venv`, metti le variabili in `/etc/telegram-awards-bot.env` (`600`) e usa `deploy/telegram-awards-bot.service`; tieni il database fuori dal repository (es. `/var/lib/telegram-awards-bot/awards_bot.sqlite3`). Backup: `sqlite3 /percorso/awards_bot.sqlite3 ".backup /percorso/backup.sqlite3"` in directory privata.

## Configurazione

Tutte le variabili e i default sono descritti in [`.env.example`](.env.example). Le più importanti:

| Variabile | Note |
|---|---|
| `TELEGRAM_BOT_TOKEN` | Obbligatoria, token di @BotFather. |
| `SOURCE_GROUP_ID` | Obbligatoria, supergruppo sorgente (negativo). |
| `PRIVATE_CHANNEL_ID` | Obbligatoria, canale privato (negativo). |
| `AUTO_FORWARD_REACTIONS` | Soglia reaction per candidare un messaggio, default 5. |
| `BANGER_VOTE_HOURS` | Durata del voto segreto banger, default 24 (max 47). |
| `BANGER_APPROVAL_VOTES` | Numero di `Sì` per confermare subito il banger, default 5. |
| `BANGER_REJECTION_VOTES` | Numero di `No` per respingere subito il candidato, default 5. |
| `ADMIN_USER_IDS` | ID Telegram admin separati da virgola. |
| `DATABASE_PATH` | Database SQLite, in produzione fuori dal repo. |

Le modifiche al `.env` richiedono il riavvio del bot. Se manca una variabile obbligatoria il bot si ferma citando solo il nome della variabile, mai il valore del token.

## Configurazione Telegram

1. **BotFather**: `/newbot`, copia il token solo nel `.env`.
2. **Gruppo**: meglio supergruppo; aggiungi il bot come **amministratore** e togli tutte le spunte disponibili (basta lo stato admin per ricevere messaggi e reaction; nessuna gestione membri/cancellazione).
3. **Canale privato**: aggiungi il bot come admin con i permessi **Pubblica messaggi** ed **Elimina messaggi** (serve per rimuovere i candidati bocciati dal voto); accesso limitato alle persone autorizzate.
4. **Menu comandi**: il bot lo configura all'avvio via Bot API. Pubblici (in inglese): `nomina`, `help`. Agli admin compaiono anche `stato`, `votazioni`, `risolvi`, `sondaggio` in privato e nel gruppo.
5. **Aggiornamenti**: il codice richiede già `message`, `message_reaction`, `message_reaction_count`, `poll`.

Avviso da pubblicare nel gruppo:

> Questo gruppo usa un bot che, mentre è attivo, legge i metadati dei messaggi (data, risposte, reaction) per classifiche e archivio. I messaggi che raggiungono la soglia di reaction o vengono nominati con `/nomina` sono inoltrati con il contesto nel canale privato, dove un voto segreto decide se restare. I testi dei messaggi non vengono salvati nel database; brevi anteprime restano solo in memoria per i sondaggi e si perdono al riavvio.

## Comandi

| Comando | Chi | Uso |
|---|---|---|
| `/nomina` | Tutti | Come risposta a un messaggio: lo candida nel canale al voto banger. Massimo `MONTHLY_NOMINATION_LIMIT` (default 5) al mese per utente. |
| `/help` / `/aiuto` | Tutti | Elenco comandi e nota privacy. |
| `/stato` | Admin | Stato sintetico del bot. |
| `/votazioni` | Admin | Sondaggi aperti e ultimi chiusi con conteggi. |
| `/risolvi` | Admin | Elenca le parità in attesa; risolve con `/risolvi mensile AAAA-MM A`, `/risolvi torneo AAAA TURNO SFIDA A` o `/risolvi sondaggio ID A`. |
| `/sondaggio [N] [durata]` | Admin | Sondaggio manuale sugli ultimi N archiviati (es. `/sondaggio 5 24h`), con anteprima testuale nelle opzioni e pulsanti link al gruppo. |

## Dati e privacy

- **Non salvati**: testo, caption, media, nomi, username, payload Telegram, ID autore reaction, ID votanti. Per i sondaggi manuali il bot tiene solo in RAM un'anteprima breve dei messaggi inoltrati (max 120 caratteri, persa al riavvio, mai scritta su disco/DB/log): serve per rendere leggibili le opzioni del sondaggio.
- **Salvati in SQLite**: chat/message ID, date, topic, reply, conteggi reaction/risposte, stato archivio e link ai post, esito dei voti banger, ID dei messaggi inviati dal bot nel gruppo (per ignorare reaction sulle proprie risposte), candidati/risultati dei sondaggi, stato tornei, quota `/nomina` (solo HMAC utente).
- **Retention**: metadati eliminati dopo `METADATA_RETENTION_MONTHS` (default 13), preservando candidati di votazioni, tornei e sondaggi aperti; `update_id` processati per 7 giorni.
- **Log**: solo codici sintetici, conteggi e nomi di classe; nessun ID, contenuto o segreto. I logger di `python-telegram-bot`/`httpx` sono disattivati.
- Checklist pre-pubblicazione: [`docs/SECURITY_CHECKLIST.md`](docs/SECURITY_CHECKLIST.md).

## Test

```bash
pytest -q
```

I test usano dati sintetici e un gateway finto, senza rete, e coprono reaction, voto banger (automatico e `/nomina`, approvazione anticipata a 5 `Sì`, bocciatura anticipata a 5 `No`, eliminazione del poll confermato, bocciatura con eliminazione del blocco, parità, retry), contesto, archivio, classifica, sondaggi manuali/mensili (incluse anteprime solo in RAM e link sotto il poll), torneo, retention, privacy, configurazione, errori Telegram, menu comandi e quota mensile `/nomina` (140 test).

## Limiti principali

- La Bot API non dà accesso alla cronologia: il contesto esiste solo per i messaggi osservati mentre il bot è attivo; il bot deve restare attivo per reaction, chiusura sondaggi e job periodici.
- I link `t.me/c/...` funzionano solo per i membri del gruppo/canale.
- `forwardMessage`/`sendMessage`/`sendPoll` non hanno idempotenza: il bot riprende dai passi salvati, ma un crash tra invio e registrazione può lasciare casi ambigui (`awaiting_admin` con avviso agli admin).
- Il job mensile recupera il mese precedente solo entro i primi 10 giorni del mese nuovo.
- Telegram permette di eliminare messaggi del canale solo entro 48 ore: per questo `BANGER_VOTE_HOURS` è limitato a 47 ore e il bot deve avere il permesso **Elimina messaggi** nel canale.
- Gli stati `awaiting_admin` diversi dalle parità (`tiebreak_tie`) e i voti banger in stato `failed` richiedono verifica manuale sul database.

## Licenza

[MIT](LICENSE) — Copyright (c) 2026 Difonzo.
