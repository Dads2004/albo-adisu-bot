#!/usr/bin/env python3
"""
Bot Telegram per l'Albo Pretorio di ADISU Puglia (piattaforma URBI di PA Digitale).

Ad ogni esecuzione (pensato per girare ogni 15 minuti, es. con GitHub Actions):
  1. legge i comandi ricevuti dal bot (/start, /stop, /ultimo, /stato);
  2. scarica l'elenco delle pubblicazioni in corso;
  3. per ogni nuova pubblicazione invia un messaggio con le informazioni
     essenziali, i link e i file (atto + allegati, i .p7m già estratti in PDF);
  4. segnala le pubblicazioni annullate;
  5. salva lo stato in state.json.

Variabili d'ambiente:
  TELEGRAM_TOKEN     token del bot (da @BotFather)              [obbligatoria]
  TELEGRAM_CHAT_ID   uno o più chat id separati da virgola       [facoltativa]
                     se assente, riceve le notifiche chi scrive /start al bot
  URBI_BASE          default https://cloud.urbi.it/urbi/progs/urp/
  URBI_DB            default wt00036464 (ADISU Puglia)
  STATE_FILE         default state.json
  MAX_NEW_PER_RUN    default 25 (le altre vengono inviate al giro successivo)
  MAX_FILES          default 30 file per pubblicazione
  SEND_FILES         default 1 (0 = solo messaggio con link, senza file)
  LISTEN_SECONDS     default 0; se > 0 dopo il controllo resta in ascolto dei comandi
                     per questi secondi, ricontrollando l'albo ogni RECHECK_SECONDS
"""
from __future__ import annotations

import html
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

URBI_BASE = os.environ.get("URBI_BASE", "https://cloud.urbi.it/urbi/progs/urp/")
URBI_DB = os.environ.get("URBI_DB", "wt00036464")
ALBO_URL = f"{URBI_BASE}ur1ME002.sto?DB_NAME={URBI_DB}&w3cbt=S"
PAGE_SIZE = 500
STATE_FILE = Path(os.environ.get("STATE_FILE", "state.json"))
TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
TG_API = os.environ.get("TELEGRAM_API", "https://api.telegram.org")
FIXED_CHATS = [c.strip() for c in os.environ.get("TELEGRAM_CHAT_ID", "").split(",") if c.strip()]
MAX_NEW_PER_RUN = int(os.environ.get("MAX_NEW_PER_RUN", "25"))
MAX_FILES = int(os.environ.get("MAX_FILES", "30"))
SEND_FILES = os.environ.get("SEND_FILES", "1") != "0"
LISTEN_SECONDS = int(os.environ.get("LISTEN_SECONDS", "0"))
RECHECK_SECONDS = int(os.environ.get("RECHECK_SECONDS", "300"))
START_TIME = time.time()
TG_MAX_UPLOAD = 49 * 1024 * 1024  # limite Bot API: 50 MB
MAX_SEEN = 5000
# allegati elencati nel messaggio ma non inviati come file (poco utili)
SKIP_FILES = re.compile(r"^(CERTIFICATO DI PUBBLICAZIONE|VISTO( DI)? REGOLARIT)", re.I)
SEDI = ("BARI", "FOGGIA", "LECCE", "TARANTO")
UA = "Mozilla/5.0 (compatible; AlboAdisuBot/1.0)"

session = requests.Session()
session.headers["User-Agent"] = UA


def log(*a):
    print(time.strftime("[%H:%M:%S]"), *a, flush=True)


# --------------------------------------------------------------------------- #
# Parsing dell'albo
# --------------------------------------------------------------------------- #
@dataclass
class Atto:
    id: int                 # IdMePubblica: univoco e crescente
    reg_numero: str
    reg_anno: str
    tipologia: str
    oggetto: str
    riferimento: str        # es. DETERMINE/2026/1363/30-11-2026
    inizio: str
    fine: str
    stato: str
    annullato: bool = False
    allegati: list[tuple[str, str]] = field(default_factory=list)  # (descrizione, url)
    dettaglio_letto: bool = False

    @property
    def key(self) -> str:
        return str(self.id)

    @property
    def detail_url(self) -> str:
        return (f"{URBI_BASE}ur1ME001.sto?StwEvent=91000302&IdMePubblica={self.id}&curArchivio="
                f"&Modale_DaControllare=idModale1&SOLCollegamentoAtti=&DB_NAME={URBI_DB}&w3cbt=S")

    @property
    def url_atto(self) -> str | None:
        for nome, url in self.allegati:
            if nome.upper() == "ATTO":
                return url
        return self.allegati[0][1] if self.allegati else None


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").replace("\xa0", " ")).strip()


def _decode(r: requests.Response) -> str:
    if not r.encoding or r.encoding.lower() in ("iso-8859-1", "latin-1"):
        r.encoding = "windows-1252"
    return r.text


def parse_lista(page_html: str) -> tuple[list[Atto], int]:
    """Restituisce le pubblicazioni e il numero dell'ultima pagina."""
    soup = BeautifulSoup(page_html, "html.parser")
    atti: list[Atto] = []
    for btn in soup.select("[data-w3cbt-button-modale-url*=IdMePubblica]"):
        m = re.search(r"IdMePubblica=(\d+)", btn["data-w3cbt-button-modale-url"])
        tr = btn.find_parent("tr")
        if not m or tr is None:
            continue
        tds = tr.find_all("td", recursive=False)
        if len(tds) < 2:
            continue
        badge = tds[0].find(class_="badge")
        stato = _clean(badge.get_text()) if badge else _clean(tds[0].get_text())
        cella = tds[1]
        strongs = [_clean(s.get_text()) for s in cella.find_all("strong")]
        testo = _clean(cella.get_text(" "))
        tipologia = ""
        for s in cella.find_all("strong"):
            prev = _clean(s.previous_sibling if isinstance(s.previous_sibling, str) else "")
            if prev.endswith("Tipologia Atto"):
                tipologia = _clean(s.get_text())
        oggetto = strongs[-1] if strongs else ""
        if tipologia and oggetto == tipologia:
            oggetto = ""
        riferimento = ""
        m_rif = re.search(r"\(([A-Z][A-Z ]*/\d{4}/\d+/[\d-]+)\)\s*$", oggetto)
        if m_rif:
            riferimento = m_rif.group(1)
            oggetto = oggetto[: m_rif.start()].strip()
        m_per = re.search(r"dal (\d{2}-\d{2}-\d{4}) al (\d{2}-\d{2}-\d{4})", testo)
        m_reg = re.search(r"reg\.\s*(\d+)\s*/\s*(\d{4})", testo)
        classi = " ".join(badge.get("class", [])) if badge else ""
        resto = testo.replace(strongs[-1], " ") if strongs else testo  # senza l'oggetto
        annullato = "ANNULL" in (stato + " " + resto).upper() or "bg-danger" in classi
        atti.append(Atto(
            id=int(m.group(1)),
            reg_numero=m_reg.group(1) if m_reg else "",
            reg_anno=m_reg.group(2) if m_reg else "",
            tipologia=re.sub(r"^Catalogo Documenti/", "", tipologia),
            oggetto=oggetto,
            riferimento=riferimento,
            inizio=m_per.group(1) if m_per else "",
            fine=m_per.group(2) if m_per else "",
            stato=stato,
            annullato=annullato,
        ))
    ultima = 1
    for li in soup.select("[data-w3cbt-pagination-item-idx]"):
        try:
            ultima = max(ultima, int(li["data-w3cbt-pagination-item-idx"]))
        except ValueError:
            pass
    return atti, ultima


def parse_dettaglio(page_html: str) -> list[tuple[str, str]]:
    """Allegati del dettaglio: per ogni riga sceglie il link migliore (PDF estratto)."""
    soup = BeautifulSoup(page_html, "html.parser")
    out: list[tuple[str, str]] = []
    for fs in soup.find_all("fieldset"):
        for tr in fs.find_all("tr"):
            tds = tr.find_all("td")
            if len(tds) < 2:
                continue
            nome = _clean(tds[0].get_text())
            links = {_clean(a.get_text()).upper(): a["href"] for a in tds[1].find_all("a", href=True)}
            href = None
            for etichetta in ("FILE", "PDF", "P7M"):
                if etichetta in links:
                    href = links[etichetta]
                    break
            if href is None:
                href = next((h_ for t, h_ in links.items() if t != "FIRMA"), None)
            if href:
                out.append((nome or "allegato", urljoin(URBI_BASE, href)))
    return out


def fetch_albo() -> list[Atto]:
    last_err = None
    for tentativo in range(3):
        try:
            atti: list[Atto] = []
            pagina, ultima = 1, 1
            while pagina <= ultima and pagina <= 20:
                url = (f"{URBI_BASE}ur1ME001.sto?DB_NAME={URBI_DB}&w3cbt=S&StwEvent=9100030"
                       f"&ElencoPubblicazioni_DimensionePagina={PAGE_SIZE}"
                       f"&ElencoPubblicazioni_PaginaCorrente={pagina}")
                # OpenTreeSel=1 = radice "Catalogo Documenti" (tutte le tipologie in corso)
                r = session.post(url, files={"OpenTreeSel": (None, "1")}, timeout=60)
                r.raise_for_status()
                nuovi, ultima = parse_lista(_decode(r))
                atti.extend(nuovi)
                pagina += 1
            if not atti:
                raise RuntimeError("nessuna pubblicazione trovata: la struttura della pagina è cambiata?")
            unici = {a.id: a for a in atti}
            return sorted(unici.values(), key=lambda x: x.id)
        except Exception as e:  # noqa: BLE001
            last_err = e
            log(f"errore lettura albo (tentativo {tentativo + 1}/3): {e}")
            time.sleep(5 * (tentativo + 1))
    raise RuntimeError(f"Albo non raggiungibile: {last_err}")


def load_dettaglio(a: Atto) -> None:
    if a.dettaglio_letto:
        return
    for tentativo in range(3):
        try:
            r = session.get(a.detail_url, timeout=60)
            r.raise_for_status()
            a.allegati = parse_dettaglio(_decode(r))
            a.dettaglio_letto = True
            return
        except Exception as e:  # noqa: BLE001
            log(f"dettaglio {a.id} (tentativo {tentativo + 1}/3): {e}")
            time.sleep(3 * (tentativo + 1))


# --------------------------------------------------------------------------- #
# Stato
# --------------------------------------------------------------------------- #
def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            log(f"state.json illeggibile ({e}), riparto da zero")
    return {"initialized": False, "seen": {}, "subscribers": [], "update_offset": 0}


def save_state(state: dict) -> None:
    seen = state.get("seen", {})
    if len(seen) > MAX_SEEN:  # tiene solo gli id più recenti
        tenuti = sorted(seen, key=int)[-MAX_SEEN:]
        state["seen"] = {k: seen[k] for k in tenuti}
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------- #
# Telegram
# --------------------------------------------------------------------------- #
class TelegramError(Exception):
    pass


def tg(method: str, data: dict | None = None, files: dict | None = None, timeout: int = 180):
    url = f"{TG_API}/bot{TOKEN}/{method}"
    for tentativo in range(5):
        try:
            r = session.post(url, data=data, files=files, timeout=timeout)
        except requests.RequestException as e:
            log(f"telegram {method}: errore di rete {e}")
            time.sleep(3 * (tentativo + 1))
            continue
        try:
            j = r.json()
        except ValueError:
            j = {"ok": False, "description": r.text[:200]}
        if j.get("ok"):
            return j.get("result")
        params = j.get("parameters") or {}
        if r.status_code == 429 and params.get("retry_after"):
            time.sleep(int(params["retry_after"]) + 1)
            continue
        if params.get("migrate_to_chat_id"):
            raise TelegramError(f"MIGRATE:{params['migrate_to_chat_id']}")
        if r.status_code >= 500:
            time.sleep(3 * (tentativo + 1))
            continue
        raise TelegramError(f"{method}: {r.status_code} {j.get('description')}")
    raise TelegramError(f"{method}: troppi tentativi falliti")


def chats(state: dict) -> list[str]:
    return FIXED_CHATS or [str(c) for c in state.get("subscribers", [])]


def h(s: str) -> str:
    return html.escape(s or "", quote=False)


def hashtags(a: Atto) -> str:
    testo = a.oggetto.upper()
    tag = []
    tipo = a.tipologia.split()[0].capitalize() if a.tipologia else ""
    if tipo:
        tag.append("#" + re.sub(r"\W", "", tipo))
    for sede in SEDI:
        if re.search(rf"\b{sede}\b", testo):
            tag.append("#" + sede.capitalize())
    if re.search(r"GRADUATORI", testo):
        tag.append("#Graduatorie")
    if re.search(r"BORS[AE] DI STUDIO", testo):
        tag.append("#BorsaDiStudio")
    return " ".join(dict.fromkeys(tag))


def descrivi_rif(rif: str) -> str:
    m = re.match(r"([A-Z ]+)/(\d{4})/(\d+)/([\d-]+)$", rif)
    if not m:
        return rif
    tipo = {"DETERMINE": "Determina", "DECRETI": "Decreto", "DELIBERE": "Delibera",
            "DELIBERAZIONI": "Delibera"}.get(m.group(1).strip(), m.group(1).strip().capitalize())
    return f"{tipo} n. {m.group(3)}/{m.group(2)} del {m.group(4).replace('-', '/')}"


def format_atto(a: Atto) -> str:
    oggetto = a.oggetto
    while len(h(oggetto)) > 1500:  # limite sul testo già convertito in HTML
        oggetto = oggetto[:len(oggetto) - 100].rsplit(" ", 1)[0] + "…"
    righe = [
        f"🆕 <b>Albo ADISU · reg. {h(a.reg_numero)}/{h(a.reg_anno)}</b>",
        "",
        f"📂 <b>{h(a.tipologia.capitalize())}</b>" + (f" · {h(descrivi_rif(a.riferimento))}" if a.riferimento else ""),
        (f"❌ {h(a.stato)}" if a.annullato
         else f"📅 In pubblicazione dal {h(a.inizio.replace('-', '/'))} al {h(a.fine.replace('-', '/'))}"),
        "",
        f"📝 {h(oggetto)}",
    ]
    allegati = [x for x in a.allegati
                if x[0].upper() != "ATTO" and not x[0].upper().startswith("CERTIFICATO DI PUBBLICAZIONE")]
    coda = [""]
    link = [f"<a href=\"{h(a.url_atto)}\">Atto</a>"] if a.url_atto else []
    link.append(f"<a href=\"{h(ALBO_URL)}\">Albo</a>")
    coda.append("🔗 " + " · ".join(link))
    tag = hashtags(a)
    if tag:
        coda.append(tag)
    if allegati:
        # aggiunge i link agli allegati finché il messaggio resta sotto il limite di Telegram,
        # senza mai tagliare un tag HTML a metà (altrimenti Telegram rifiuta il messaggio)
        righe += ["", f"📎 <b>Allegati ({len(allegati)})</b>"]
        mostrati = 0
        for nome, url in allegati:
            riga = f"• <a href=\"{h(url)}\">{h(nome)}</a>"
            resto = len(allegati) - mostrati - 1
            riserva = len(f"• … e altri {resto} sull'albo") + 1 if resto else 0
            if len("\n".join(righe + [riga] + coda)) + riserva > 4000:
                break
            righe.append(riga)
            mostrati += 1
        if mostrati < len(allegati):
            righe.append(f"• … e altri {len(allegati) - mostrati} sull'albo")
    return "\n".join(righe + coda)


def keyboard(a: Atto) -> str:
    row = []
    if a.url_atto:
        row.append({"text": "📄 Apri atto", "url": a.url_atto})
    row.append({"text": "🏛 Albo ADISU", "url": ALBO_URL})
    return json.dumps({"inline_keyboard": [row]})


def send_text(chat: str, text: str, reply_markup: str | None = None, reply_to: int | None = None) -> dict:
    data = {"chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": "true"}
    if reply_markup:
        data["reply_markup"] = reply_markup
    if reply_to:
        data["reply_to_message_id"] = str(reply_to)
        data["allow_sending_without_reply"] = "true"
    return tg("sendMessage", data)


# --------------------------------------------------------------------------- #
# File
# --------------------------------------------------------------------------- #
def safe_name(s: str, maxlen: int = 80) -> str:
    s = re.sub(r"[\\/:*?\"<>|\r\n\t]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip(" .")
    return s[:maxlen].strip() or "documento"


def unwrap_p7m(data: bytes) -> bytes | None:
    """Estrae il contenuto da un file firmato .p7m (anche doppia busta)."""
    cur = data
    with tempfile.TemporaryDirectory() as td:
        for _ in range(4):
            if cur[:4] == b"%PDF":
                return cur
            src, dst = Path(td, "in"), Path(td, "out")
            src.write_bytes(cur)
            ok = False
            for inform in ("DER", "PEM"):
                for cmd in ("cms", "smime"):
                    p = subprocess.run(
                        ["openssl", cmd, "-verify", "-noverify", "-inform", inform, "-in", str(src), "-out", str(dst)],
                        capture_output=True,
                    )
                    if p.returncode == 0 and dst.exists() and dst.stat().st_size > 0:
                        ok = True
                        break
                if ok:
                    break
            if not ok:
                try:
                    import base64

                    dec = base64.b64decode(cur, validate=False)
                    if dec[:1] == b"\x30" and dec != cur:
                        cur = dec
                        continue
                except Exception:  # noqa: BLE001
                    pass
                return None
            cur = dst.read_bytes()
    return cur if cur[:4] == b"%PDF" else None


def download(url: str) -> tuple[bytes, str] | None:
    try:
        with session.get(url, timeout=180, stream=True) as r:
            r.raise_for_status()
            chunks, size = [], 0
            for c in r.iter_content(256 * 1024):
                size += len(c)
                if size > 200 * 1024 * 1024:
                    log(f"file troppo grande, salto: {url}")
                    return None
                chunks.append(c)
            cd = r.headers.get("content-disposition", "")
            m = re.search(r'filename="?([^";]+)', cd)
            return b"".join(chunks), (m.group(1) if m else "")
    except Exception as e:  # noqa: BLE001
        log(f"download fallito {url}: {e}")
        return None


def prepare_file(nome: str, url: str) -> tuple[str, bytes, str] | None:
    """Restituisce (nome_file, contenuto, nota) pronto per Telegram."""
    got = download(url)
    if not got:
        return None
    data, server_name = got
    nota = ""
    base = safe_name(re.sub(r"(\.p7m)+$", "", nome, flags=re.I))
    if data[:4] == b"%PDF":
        stem = re.sub(r"\.(pdf|docx?|odt|xlsx?|ods|rtf|txt)$", "", base, flags=re.I)
        filename = f"{stem}.pdf"
    elif data[:1] == b"\x30" or server_name.lower().endswith(".p7m"):
        inner = unwrap_p7m(data)
        if inner:
            stem = re.sub(r"\.(pdf)$", "", base, flags=re.I)
            filename, data, nota = f"{stem}.pdf", inner, "estratto dal file firmato .p7m"
        else:
            filename = base if base.lower().endswith(".p7m") else f"{base}.p7m"
            nota = "file firmato digitalmente (.p7m)"
    else:
        ext = Path(re.sub(r"(\.p7m)+$", "", server_name, flags=re.I)).suffix.lower()
        filename = base if Path(base).suffix else f"{base}{ext or '.bin'}"
    if len(data) > TG_MAX_UPLOAD:
        log(f"{filename}: {len(data) // 1048576} MB, oltre il limite di Telegram")
        return None
    return filename, data, nota


def build_files(a: Atto) -> list[tuple[str, bytes, str, str]]:
    out: list[tuple[str, bytes, str, str]] = []
    if not SEND_FILES:
        return out
    load_dettaglio(a)
    elenco = []
    n = 0
    for nome, url in a.allegati:
        if SKIP_FILES.match(nome):
            continue
        if nome.upper() == "ATTO":
            elenco.append((f"Albo ADISU reg {a.reg_numero}-{a.reg_anno} {descrivi_rif(a.riferimento)}", url, "Atto"))
        else:
            n += 1
            elenco.append((nome, url, f"Allegato {n}"))
    for nome, url, etichetta in elenco[:MAX_FILES]:
        f = prepare_file(nome, url)
        if f:
            out.append((f[0], f[1], f[2], etichetta))
        time.sleep(0.3)
    return out


def send_files(chat: str, files, reply_to: int | None, cache: dict) -> None:
    """Invia i file in album da 10 (sendMediaGroup); se fallisce, uno alla volta."""
    for i in range(0, len(files), 10):
        gruppo = files[i:i + 10]
        if len(gruppo) == 1:
            _send_one(chat, gruppo[0], reply_to, cache)
            continue
        media, upload = [], {}
        for j, (filename, data, nota, etichetta) in enumerate(gruppo):
            caption = etichetta + (f" — {nota}" if nota else "")
            if filename in cache:
                media.append({"type": "document", "media": cache[filename], "caption": caption})
            else:
                media.append({"type": "document", "media": f"attach://f{j}", "caption": caption})
                upload[f"f{j}"] = (filename, data)
        payload = {"chat_id": chat, "media": json.dumps(media)}
        if reply_to:
            payload["reply_to_message_id"] = str(reply_to)
            payload["allow_sending_without_reply"] = "true"
        try:
            res = tg("sendMediaGroup", payload, files=upload or None, timeout=600)
            for (filename, *_), msg in zip(gruppo, res or []):
                doc = (msg or {}).get("document") or {}
                if doc.get("file_id"):
                    cache[filename] = doc["file_id"]
        except TelegramError as e:
            log(f"sendMediaGroup fallito ({e}), invio i file uno alla volta")
            for f in gruppo:
                try:
                    _send_one(chat, f, reply_to, cache)
                except TelegramError as e2:
                    log(f"{f[0]}: {e2}")
        time.sleep(2)


def _send_one(chat: str, f, reply_to: int | None, cache: dict) -> None:
    filename, data, nota, etichetta = f
    payload = {"chat_id": chat, "caption": etichetta + (f" — {nota}" if nota else "")}
    if reply_to:
        payload["reply_to_message_id"] = str(reply_to)
        payload["allow_sending_without_reply"] = "true"
    if filename in cache:
        payload["document"] = cache[filename]
        tg("sendDocument", payload)
    else:
        res = tg("sendDocument", payload, files={"document": (filename, data)})
        doc = (res or {}).get("document") or {}
        if doc.get("file_id"):
            cache[filename] = doc["file_id"]
    time.sleep(1.1)


# --------------------------------------------------------------------------- #
# Comandi del bot
# --------------------------------------------------------------------------- #
WELCOME = (
    "👋 Ciao! Da ora ti avviso di ogni nuova pubblicazione sull'"
    "<a href=\"{albo}\">Albo Pretorio di ADISU Puglia</a>.\n\n"
    "Controllo l'albo ogni 15 minuti circa e ti mando oggetto, tipologia, date, "
    "link e file da scaricare (atto e allegati).\n\n"
    "Comandi: /ultimo (ultima pubblicazione) · /stato · /stop"
)


def handle_updates(state: dict, atti: list[Atto] | None, poll: int = 0) -> None:
    try:
        updates = tg("getUpdates", {"offset": state.get("update_offset", 0), "timeout": poll,
                                    "allowed_updates": json.dumps(["message"])})
    except TelegramError as e:
        log(f"getUpdates: {e}")
        return
    subs = set(str(s) for s in state.get("subscribers", []))
    for u in updates or []:
        state["update_offset"] = u["update_id"] + 1
        msg = u.get("message") or {}
        text = (msg.get("text") or "").strip()
        chat_id = str((msg.get("chat") or {}).get("id", ""))
        if not chat_id or not text.startswith("/"):
            continue
        cmd = text.split()[0].split("@")[0].lower()
        allowed = not FIXED_CHATS or chat_id in FIXED_CHATS
        try:
            if not allowed:
                send_text(chat_id, "Questo bot è privato.")
                continue
            if cmd == "/start":
                subs.add(chat_id)
                send_text(chat_id, WELCOME.format(albo=h(ALBO_URL)))
            elif cmd == "/stop":
                subs.discard(chat_id)
                send_text(chat_id, "🔕 Notifiche disattivate. Scrivi /start per riattivarle.")
            elif cmd == "/stato":
                ultimo = max(atti, key=lambda x: x.id) if atti else None
                send_text(
                    chat_id,
                    f"✅ Bot attivo.\nPubblicazioni in albo: {len(atti or [])}\n"
                    + (f"Ultima: reg. {ultimo.reg_numero}/{ultimo.reg_anno}, dal {ultimo.inizio.replace('-', '/')}\n"
                       if ultimo else "")
                    + f"Ultimo controllo: {time.strftime('%d/%m/%Y %H:%M', time.localtime())}",
                )
            elif cmd == "/ultimo" and atti:
                validi = [x for x in atti if not x.annullato] or atti
                ultimo = max(validi, key=lambda x: x.id)
                load_dettaglio(ultimo)
                m = send_text(chat_id, format_atto(ultimo), keyboard(ultimo))
                send_files(chat_id, build_files(ultimo), m.get("message_id"), {})
        except TelegramError as e:
            log(f"risposta a {chat_id} fallita: {e}")
    state["subscribers"] = sorted(subs)


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main() -> int:
    os.environ.setdefault("TZ", "Europe/Rome")
    try:
        time.tzset()
    except AttributeError:
        pass

    state = load_state()
    atti = fetch_albo()
    log(f"albo letto: {len(atti)} pubblicazioni")

    if not TOKEN:
        log("TELEGRAM_TOKEN mancante: modalità prova, stampo le ultime 3 pubblicazioni")
        for a in atti[-3:]:
            load_dettaglio(a)
            print("-" * 60)
            print(format_atto(a))
        return 0

    handle_updates(state, atti)
    seen: dict = state.setdefault("seen", {})

    if not state.get("initialized"):
        for a in atti:
            seen[a.key] = {"a": a.annullato}
        state["initialized"] = True
        log(f"prima esecuzione: {len(atti)} pubblicazioni segnate come già viste")
        for chat in chats(state):
            try:
                send_text(chat, f"✅ Bot avviato. Monitoro l'albo ADISU ({len(atti)} pubblicazioni in corso): "
                                "da ora ti scrivo a ogni nuova pubblicazione. Usa /ultimo per vedere l'ultima.")
            except TelegramError as e:
                log(f"{chat}: {e}")
        save_state(state)
    else:
        process(state, atti)

    listen(state, atti)
    save_state(state)
    return 0


def process(state: dict, atti: list[Atto]) -> None:
    """Invia le nuove pubblicazioni e gli annullamenti."""
    seen: dict = state.setdefault("seen", {})
    destinatari = chats(state)
    nuovi = [a for a in atti if a.key not in seen]
    if not destinatari:
        log("nessun destinatario: scrivi /start al bot o imposta TELEGRAM_CHAT_ID")
        return

    log(f"nuove pubblicazioni: {len(nuovi)}")
    errori = 0
    for a in nuovi[:MAX_NEW_PER_RUN]:
        load_dettaglio(a)
        files = [] if a.annullato else build_files(a)
        cache: dict = {}
        consegnato = False
        for chat in list(destinatari):
            try:
                m = send_text(chat, format_atto(a), keyboard(a))
                consegnato = True
                send_files(chat, files, m.get("message_id"), cache)
            except TelegramError as e:
                errori += 1
                log(f"invio {a.id} a {chat} fallito: {e}")
                if "blocked" in str(e) or "chat not found" in str(e):
                    state["subscribers"] = [s for s in state.get("subscribers", []) if s != chat]
        if consegnato:
            seen[a.key] = {"a": a.annullato}
        save_state(state)

    for a in atti:
        prev = seen.get(a.key)
        if prev is not None and a.annullato and not prev.get("a"):
            testo = (f"❌ <b>Pubblicazione annullata</b> · reg. {h(a.reg_numero)}/{h(a.reg_anno)}\n"
                     f"{h(a.stato)}\n\n📝 {h(a.oggetto[:600])}")
            for chat in destinatari:
                try:
                    send_text(chat, testo)
                except TelegramError as e:
                    log(f"{chat}: {e}")
            prev["a"] = True

    save_state(state)
    if len(nuovi) > MAX_NEW_PER_RUN:
        log(f"{len(nuovi) - MAX_NEW_PER_RUN} pubblicazioni rimandate al prossimo giro")
    if errori:
        log(f"invii falliti: {errori}")


def listen(state: dict, atti: list[Atto]) -> None:
    """Resta in ascolto dei comandi (long polling) fino a LISTEN_SECONDS dall'avvio."""
    if LISTEN_SECONDS <= 0:
        return
    fine = START_TIME + LISTEN_SECONDS
    prossimo_controllo = time.time() + RECHECK_SECONDS
    log(f"in ascolto dei comandi per {int(fine - time.time())} s")
    while (resto := fine - time.time()) > 5:
        t0 = time.time()
        handle_updates(state, atti, poll=int(min(50, resto - 3)))
        save_state(state)
        if time.time() >= prossimo_controllo:
            try:
                atti[:] = fetch_albo()
                process(state, atti)
            except Exception as e:  # noqa: BLE001
                log(f"ricontrollo albo fallito: {e}")
            prossimo_controllo = time.time() + RECHECK_SECONDS
        if time.time() - t0 < 1:
            time.sleep(1)


if __name__ == "__main__":
    sys.exit(main())
