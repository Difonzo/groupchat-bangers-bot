# Telegram Awards Bot

Bot Telegram per un gruppo privato di amici: reaction → archivio nel canale
privato con contesto, classifica e sondaggio mensile, torneo annuale a
eliminazione, sondaggi manuali e comandi admin. Python + SQLite, solo Bot API
ufficiale, long polling.

## Funzioni

- **Archivio automatico**: quando un messaggio raggiunge `AUTO_FORWARD_REACTIONS` reaction totali viene inoltrato una sola volta nel canale privato. Se scende sotto soglia resta archiviato. All'avvio i messaggi già oltre soglia vengono messi in coda.
- **Contesto**: fino a `CONTEXT_MESSAGES_BEFORE`/`AFTER` messaggi vicini nello stesso topic entro `CONTEXT_WINDOW_MINUTES`, più la catena dei reply (max `MAX_REPLY_CHAIN_DEPTH`), in ordine cronologico.
- **Formato nel canale**: ogni archivio è un blocco delimitato da due linee di trattini. La linea di apertura ha i trattini spezzati al centro da un link solo sulla scritta `🔗 Apri nel gruppo` (`---------------- <a>🔗 Apri nel gruppo</a> ----------------`) che apre il messaggio originale nel gruppo; la chiusura è `--------------------------------`. Se un messaggio non è inoltraibile compare `⚠️ Contesto incompleto`. Il link funziona solo per chi è membro del gruppo.
- **Nomina manuale**: `/nomina` come risposta a un messaggio lo archivia anche sotto soglia. Ogni utente può usare `/nomina` al massimo `MONTHLY_NOMINATION_LIMIT` volte per mese di calendario (default 5); il conteggio salva solo un HMAC dell'utente, non l'ID Telegram.
- **Classifica mensile**: mese di calendario in `Europe/Rome`; ordina per reaction ↓, risposte dirette ↓, data e `message_id` ↑. Shortlist fino a `MONTHLY_SHORTLIST_SIZE` (max 10): prima gli archiviati, poi i migliori non archiviati con 4, 3, 2 e infine 1 reaction (zero reaction esclusi salvo nomina manuale). Con meno di 2 candidati nessun sondaggio.
- **Sondaggio mensile**: anonimo, scelta singola, revoto consentito, durata `MONTHLY_VOTE_DURATION_HOURS`. Parità → spareggio anonimo; se persiste, avviso agli admin e `/risolvi`.
- **Sondaggio manuale** (admin): `/sondaggio [N] [durata]` prende gli ultimi N messaggi archiviati (default 5, max 10), pubblica elenco con link e sondaggio anonimo, poi salva esito e annuncia il vincitore.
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
  ranking.py / monthly.py  # classifica e sondaggio mensile
  manual_polls.py / tournament.py / polls.py  # sondaggi manuali e torneo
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
| `AUTO_FORWARD_REACTIONS` | Soglia reaction, default 5. |
| `ADMIN_USER_IDS` | ID Telegram admin separati da virgola. |
| `DATABASE_PATH` | Database SQLite, in produzione fuori dal repo. |

Le modifiche al `.env` richiedono il riavvio del bot. Se manca una variabile obbligatoria il bot si ferma citando solo il nome della variabile, mai il valore del token.

## Configurazione Telegram

1. **BotFather**: `/newbot`, copia il token solo nel `.env`.
2. **Gruppo**: meglio supergruppo; aggiungi il bot come **amministratore** e togli tutte le spunte disponibili (basta lo stato admin per ricevere messaggi e reaction; nessuna gestione membri/cancellazione).
3. **Canale privato**: aggiungi il bot come admin con il solo permesso **Pubblica messaggi**; accesso limitato alle persone autorizzate.
4. **Menu comandi**: il bot lo configura all'avvio via Bot API. Pubblici (in inglese): `nomina`, `help`. Agli admin compaiono anche `stato`, `votazioni`, `risolvi`, `sondaggio` in privato e nel gruppo.
5. **Aggiornamenti**: il codice richiede già `message`, `message_reaction`, `message_reaction_count`, `poll`.

Avviso da pubblicare nel gruppo:

> Questo gruppo usa un bot che, mentre è attivo, legge i metadati dei messaggi (data, risposte, reaction) per classifiche e archivio. I messaggi che raggiungono la soglia di reaction o nominati con `/nomina` vengono inoltrati con il contesto nel canale privato. I testi dei messaggi non vengono salvati nel database.

## Comandi

| Comando | Chi | Uso |
|---|---|---|
| `/nomina` | Tutti | Come risposta a un messaggio: lo archivia nel canale. Massimo `MONTHLY_NOMINATION_LIMIT` (default 5) al mese per utente. |
| `/help` / `/aiuto` | Tutti | Elenco comandi e nota privacy. |
| `/stato` | Admin | Stato sintetico del bot. |
| `/votazioni` | Admin | Sondaggi aperti e ultimi chiusi con conteggi. |
| `/risolvi` | Admin | Elenca le parità in attesa; risolve con `/risolvi mensile AAAA-MM A`, `/risolvi torneo AAAA TURNO SFIDA A` o `/risolvi sondaggio ID A`. |
| `/sondaggio [N] [durata]` | Admin | Sondaggio manuale sugli ultimi N archiviati (es. `/sondaggio 5 24h`). |

## Dati e privacy

- **Non salvati**: testo, caption, media, nomi, username, payload Telegram, ID autore reaction, ID votanti.
- **Salvati in SQLite**: chat/message ID, date, topic, reply, conteggi reaction/risposte, stato archivio e link ai post, candidati/risultati dei sondaggi, stato tornei.
- **Retention**: metadati eliminati dopo `METADATA_RETENTION_MONTHS` (default 13), preservando candidati di votazioni, tornei e sondaggi aperti; `update_id` processati per 7 giorni.
- **Log**: solo codici sintetici, conteggi e nomi di classe; nessun ID, contenuto o segreto. I logger di `python-telegram-bot`/`httpx` sono disattivati.
- Checklist pre-pubblicazione: [`docs/SECURITY_CHECKLIST.md`](docs/SECURITY_CHECKLIST.md).

## Test

```bash
pytest -q
```

I test usano dati sintetici e un gateway finto, senza rete, e coprono reaction, contesto, archivio, classifica, sondaggi manuali/mensili, torneo, retention, privacy, configurazione, errori Telegram, menu comandi e quota mensile `/nomina` (123 test).

## Limiti principali

- La Bot API non dà accesso alla cronologia: il contesto esiste solo per i messaggi osservati mentre il bot è attivo; il bot deve restare attivo per reaction, chiusura sondaggi e job periodici.
- I link `t.me/c/...` funzionano solo per i membri del gruppo/canale.
- `forwardMessage`/`sendMessage`/`sendPoll` non hanno idempotenza: il bot riprende dai passi salvati, ma un crash tra invio e registrazione può lasciare casi ambigui (`awaiting_admin` con avviso agli admin).
- Il job mensile recupera il mese precedente solo entro i primi 10 giorni del mese nuovo.
- Gli stati `awaiting_admin` diversi dalle parità (`tiebreak_tie`) richiedono verifica manuale sul database.

## Licenza

[MIT](LICENSE) — Copyright (c) 2026 Difonzo.
