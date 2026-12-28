# Checklist privacy e sicurezza prima di pubblicare il repository

Usare questa lista prima di ogni `git push` su un repository pubblico (e in
ogni caso prima di rendere pubblico un repository esistente). Tutti gli
esempi usano dati sintetici.

## 1. File che non devono mai essere versionati

Verificare che siano ignorati e assenti dalla working tree:

- [ ] `.env`, `/etc/telegram-awards-bot.env` o altri file con credenziali
- [ ] `*.db`, `*.sqlite`, `*.sqlite3`, file `-wal`/`-shm`
- [ ] cartelle `database/`, `data/`, `backups/`, `logs/`
- [ ] chiavi private (`*.pem`, `*.key`), certificati, file di credenziali
- [ ] ambienti virtuali (`.venv/`, `venv/`) e cache (`__pycache__/`, `.pytest_cache/`)

Comandi utili:

```bash
git status --ignored --short
git ls-files | grep -Ei '(\.env$|\.db$|\.sqlite|\.sqlite3|\.pem$|\.key$|backup|credential|secret)'
```

## 2. Ricerca di segreti e dati reali nella working tree e nella history

Cercare token BotFather, ID reali di gruppo/canale, username, nomi di
persone, testi di messaggi e chiavi:

```bash
# Token Telegram tipico (numero:stringa) e nomi di variabili sensibili
git grep -nEI '([0-9]{6,}:[A-Za-z0-9_-]{20,}|TELEGRAM_BOT_TOKEN|REMINDER_ENCRYPTION_KEY|OWNER_HMAC_KEY)'

# ID Telegram realistici (es. -100 seguiti da molte cifre) fuori dai segnaposto.
# I test usano ID sintetici che iniziano con -100: verificare che siano solo quelli.
git grep -nE '\-100[0-9]{9,}'

# Chiavi Fernet/base64 sospette in file versionati
git grep -nE '[A-Za-z0-9_-]{43}=' -- ':!*.lock'

# Controllo anche su tutta la history locale (sostituire con la history reale)
git log -p --all | grep -nEI '([0-9]{6,}:[A-Za-z0-9_-]{20,}|TELEGRAM_BOT_TOKEN=|REMINDER_ENCRYPTION_KEY=|OWNER_HMAC_KEY=|\-100[0-9]{9,})'
```

Se un segreto è già finito in un commit (anche rimosso in seguito):

- [ ] considerarlo compromesso e **revocarlo subito** (vedi sotto);
- [ ] non basta cancellarlo con un nuovo commit: va riscritta la history o
      eliminato il repository remoto e ricreato da una copia pulita;
- [ ] ruotare anche le altre chiavi eventualmente esposte (Fernet, HMAC).

## 3. Revisione del codice e dei test

- [ ] Nessun token, ID reale, username o contenuto reale in codice, test,
      documentazione, `.env.example` o messaggi di esempio.
- [ ] `.env.example` contiene solo segnaposto fittizi.
- [ ] I test usano esclusivamente dati sintetici e un gateway finto: non
      contattano Telegram.
- [ ] I log non stampano payload Telegram, testi, caption, nomi o username.
      I logger di `python-telegram-bot`, `httpx` e `httpcore` sono forzati a
      `CRITICAL`; il filtro di redazione sostituisce i segreti noti.
- [ ] La configurazione non mostra mai token/chiavi nei messaggi d'errore
      (solo il nome della variabile).
- [ ] Il database contiene solo i metadati previsti (nessun testo dei
      messaggi del gruppo, nessun ID autore reaction/votante, nessun ID
      Telegram del creatore dei promemoria in chiaro).
- [ ] I backup sono fuori dal repository e con permessi privati.

## 4. Dati e stanza di produzione

- [ ] Database in `/var/lib/telegram-awards-bot/` (fuori dal repository),
      permessi `600`, cartella `700`, proprietario l'utente di sistema.
- [ ] File ambiente `/etc/telegram-awards-bot.env` con permessi `600`,
      proprietario `root:root`.
- [ ] Backup del solo database SQLite in directory privata, con permessi
      `600`; le chiavi (`REMINDER_ENCRYPTION_KEY`, `OWNER_HMAC_KEY`) sono
      custodite separatamente dai backup.
- [ ] Il bot è amministratore del gruppo con i soli permessi necessari e
      amministratore del canale privato con pubblicazione messaggi/sondaggi.
- [ ] Il canale privato è accessibile solo alle persone autorizzate.
- [ ] I membri del gruppo sono stati informati che il bot osserva i messaggi
      mentre è attivo e inoltra quelli selezionati con il contesto.

## 5. Se il token del bot viene esposto: revoca con BotFather

1. Aprire una chat privata con [@BotFather](https://t.me/BotFather).
2. Inviare `/mybots`, scegliere il bot.
3. Aprire **API Token** → **Revoke current token** (oppure inviare `/revoke`
   e selezionare il bot).
4. BotFather genera un nuovo token e invalida immediatamente il precedente.
5. Aggiornare `TELEGRAM_BOT_TOKEN` solo nel file ambiente locale/di
   produzione, riavviare il servizio e verificare i log.
6. Se sono state esposte anche `REMINDER_ENCRYPTION_KEY` o `OWNER_HMAC_KEY`,
   ruotarle: per l'HMAC basta una nuova chiave (i vecchi promemoria non
   saranno più annullabili dal creatore); per la cifratura i promemoria
   pendenti cifrati con la vecchia chiave non saranno più decifrabili, quindi
   ruotare preferibilmente quando non ci sono promemoria in attesa.
7. Se il token è finito nella history Git, considerarlo compromesso anche
   dopo la revoca e ripulire la history prima di pubblicare.

## 6. Comandi di verifica finale suggeriti

```bash
python -m pytest -q
git status --short
git diff --cached
```
