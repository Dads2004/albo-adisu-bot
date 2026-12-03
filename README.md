# Bot Telegram – Albo Pretorio ADISU Puglia

Controlla ogni 15 minuti l'[Albo Pretorio di ADISU Puglia](https://cloud.urbi.it/urbi/progs/urp/ur1ME002.sto?DB_NAME=wt00036464&w3cbt=S) (piattaforma URBI) e per ogni nuova pubblicazione manda su Telegram:

- numero di registro, tipologia, estremi dell'atto (es. *Determina n. 1363/2026 del 30/11/2026*), periodo di pubblicazione e oggetto;
- **l'atto e gli allegati come file PDF scaricabili**, raccolti in album (i `.p7m` firmati vengono estratti);
- i link all'atto, agli allegati e all'albo (anche come pulsanti);
- hashtag per orientarsi: tipologia, sede (#Bari, #Foggia, #Lecce, #Taranto), #Graduatorie, #BorsaDiStudio;
- un avviso quando una pubblicazione viene **annullata**.

Comandi: `/start` (attiva le notifiche), `/ultimo` (ultima pubblicazione), `/stato`, `/stop`.

Gira gratis su **GitHub Actions** (repo pubblico): non serve un server né il PC acceso.

## Come funziona
L'albo è una pagina dinamica. Il bot chiede direttamente l'elenco completo delle pubblicazioni in corso
(`ur1ME001.sto?StwEvent=9100030`, `OpenTreeSel=1`, pagina da 500) e, per le sole novità, il dettaglio
(`StwEvent=91000302&IdMePubblica=…`) con gli allegati. La chiave univoca è `IdMePubblica`, che cresce a ogni nuova pubblicazione.
Il certificato di pubblicazione e il visto contabile sono elencati come link ma non inviati come file.

## Installazione
1. Crea il bot con [@BotFather](https://t.me/BotFather) (`/newbot`) e copia il token.
2. Repository → **Settings → Secrets and variables → Actions → New repository secret**: `TELEGRAM_TOKEN` = token.
3. **Actions → Albo ADISU bot → Run workflow**. Alla prima esecuzione il bot segna come già viste le pubblicazioni presenti; da lì invia solo le novità.

## Note
- **Privato:** aggiungi il secret `TELEGRAM_CHAT_ID` (uno o più chat id separati da virgola). Senza, riceve le notifiche chiunque scriva `/start`.
- **Opzioni** (variabili d'ambiente nel workflow): `SEND_FILES=0` solo link; `MAX_FILES` (30) file per pubblicazione; `MAX_NEW_PER_RUN` (25).
- **Limiti:** il cron di GitHub può ritardare; Telegram non accetta file oltre 50 MB (resta il link).
- **Prova in locale:** `pip install -r requirements.txt && python bot.py` (senza token stampa le ultime 3 pubblicazioni).
- **Se il push dello stato fallisce:** Settings → Actions → General → *Workflow permissions* → **Read and write permissions**.
