"""Fotos und Dokumente aus WhatsApp-Nachrichten mit der Claude-API auswerten.

Fotos: über die Bridge herunterladen (``download_media``), mit ``bilder.rendern``
verkleinern, als Bild an die Claude-API schicken. Ergebnis: Kurzbeschreibung plus erkannter
Text.

Dokumente: PDF geht direkt an die API (lange PDFs gekürzt auf die ersten Seiten), Word,
Excel, PowerPoint, OpenDocument und Textdateien werden lokal zu Text ausgelesen, als Datei
geschickte Bilder laufen wie Fotos. Ergebnis: Art, Zusammenfassung und Kerndaten
(Beträge, Fristen, Nummern).

Die Antworten liegen in einer eigenen SQLite-Datei (``descriptions.db`` neben
``messages.db``). ``list_messages`` & Co. hängen sie an Bild- und Dokument-Nachrichten an
(Feld ``description``), so wie das Transkript an Sprachnachrichten.

Optional wertet ein Hintergrund-Thread neue Fotos und Dokumente von selbst aus
(``DESCRIBE_AUTO=true``), damit Abrufe wie der Memory-Sync den Inhalt direkt sehen.

Konfiguration (Umgebung, bei jedem Aufruf gelesen):

- ``ANTHROPIC_API_KEY``: API-Key (oder ``ANTHROPIC_API_KEY_FILE=/run/secrets/…``)
- ``DESCRIBE_MODEL``: Modell (Standard ``claude-opus-5-5``)
- ``DESCRIBE_EFFORT``: optional ``low``/``medium``/``high``, sonst Modell-Standard
- ``DESCRIBE_MAX_PX``: längste Bildkante, die an die API geht (Standard 1568)
- ``DESCRIBE_AUTO``: ``true`` schaltet die automatische Beschreibung ein
- ``DESCRIBE_AUTO_INTERVAL``: Sekunden zwischen zwei Durchläufen (Standard 60)
- ``DESCRIBE_AUTO_MAX_AGE_HOURS``: nur Nachrichten, die jünger sind (Standard 72)
- ``DESCRIBE_AUTO_MAX_ATTEMPTS``: Versuche je Nachricht, bevor aufgegeben wird (Standard 3)
- ``DESCRIBE_AUTO_SKIP_STATUS``: Status-Meldungen auslassen (Standard ``true``)
- ``DESCRIBE_DOCUMENTS``: Dokumente mit auswerten (Standard ``true``)
- ``DESCRIBE_DOC_MAX_PAGES``: PDF-Seiten, die an die API gehen (Standard 30, Rest entfällt)
- ``DESCRIBE_DOC_MAX_MB``: größte Datei, die ausgewertet wird (Standard 40)
- ``DESCRIBE_DOC_MAX_CHARS``: Zeichen ausgelesenen Texts, die an die API gehen (Standard 100000)
"""

import base64
import html
import io
import logging
import os
import re
import sqlite3
import threading
import time
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Optional, Tuple

import bilder

log = logging.getLogger("whatsapp-mcp.describe")

DEFAULT_MODEL = "claude-opus-5-5"
STATUS_JID = "status@broadcast"
BRIDGE_NICHT_ERREICHBAR = "Bridge nicht erreichbar"

SYSTEM_PROMPT = (
    "Du beschreibst Fotos aus WhatsApp-Chats für ein persönliches Gedächtnis, das später "
    "durchsucht wird. Der Nutzer ist Energieberater, baut ein Ferienhaus und hat Familie; "
    "Fotos zeigen oft Rechnungen, Angebote, Pläne, Typenschilder, Zählerstände, Baustellen, "
    "Heizungen, Screenshots oder private Szenen.\n\n"
    "Antworte auf Deutsch, ohne Einleitung, in genau dieser Form:\n"
    "1. Ein bis drei Sätze, was zu sehen ist und wozu das Bild vermutlich dient.\n"
    "2. Falls lesbarer Text vorhanden ist: eine Zeile 'Text:' und danach die wichtigen Inhalte "
    "wörtlich (Firmen, Namen, Adressen, Beträge, Daten, Nummern, Modellbezeichnungen, "
    "Messwerte). Bei langen Dokumenten nur das Wesentliche, keine Fließtexte abschreiben.\n"
    "Erfinde nichts. Was unleserlich ist, als unleserlich bezeichnen. Personen nicht anhand "
    "des Aussehens identifizieren."
)

DOC_SYSTEM_PROMPT = (
    "Du fasst Dokumente aus WhatsApp-Chats für ein persönliches Gedächtnis zusammen, das "
    "später durchsucht wird. Der Nutzer ist Energieberater, baut ein Ferienhaus und hat "
    "Familie; Dokumente sind oft Angebote, Rechnungen, Förderbescheide und -anträge, Pläne, "
    "Energieausweise, Verträge, Datenblätter, Formulare oder Tabellen.\n\n"
    "Antworte auf Deutsch, ohne Einleitung, in genau dieser Form:\n"
    "Art: Dokumentart, Aussteller bzw. Absender und Datum, soweit erkennbar.\n"
    "Danach zwei bis fünf Sätze: worum es geht, für wen bzw. welches Objekt, was angeboten, "
    "gefordert, bewilligt oder vereinbart wird.\n"
    "Kerndaten: die wichtigen Angaben als kurze Stichpunkte – Beträge (netto/brutto), Fristen "
    "und Termine, Nummern (Rechnungs-, Angebots-, Akten-, Vorgangsnummern), Adressen und "
    "Objekte, Produkte und Mengen, technische Kennwerte.\n"
    "Nur was im Dokument steht. Erfinde nichts; Unleserliches als unleserlich bezeichnen. "
    "Keine Volltexte abschreiben."
)

PDF_ENDUNG = ".pdf"
OFFICE_ENDUNGEN = (".docx", ".xlsx", ".xlsm", ".pptx", ".odt", ".ods", ".odp")
TEXT_ENDUNGEN = (".txt", ".csv", ".tsv", ".md", ".json", ".xml", ".html", ".htm", ".eml",
                 ".ics", ".vcf", ".log")
# Rohgröße, die als PDF höchstens an die API geht (base64 macht daraus ein Drittel mehr,
# die API nimmt Anfragen bis 32 MB).
PDF_MAX_BYTES = 22 * 1024 * 1024


class DescribeError(Exception):
    """Verständliche Fehlermeldung für das Modell."""


# ----------------------------------------------------------------------
# Konfiguration
# ----------------------------------------------------------------------

def _int_env(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default


def _bool_env(name: str, default: bool) -> bool:
    wert = os.getenv(name, "").strip().lower()
    if not wert:
        return default
    return wert in ("1", "true", "yes", "on")


def api_key() -> str:
    return os.getenv("ANTHROPIC_API_KEY", "").strip()


def model() -> str:
    return os.getenv("DESCRIBE_MODEL", "").strip() or DEFAULT_MODEL


def auto_enabled() -> bool:
    return _bool_env("DESCRIBE_AUTO", False)


def documents_enabled() -> bool:
    return _bool_env("DESCRIBE_DOCUMENTS", True)


def _endung(filename: Optional[str]) -> str:
    return os.path.splitext(filename or "")[1].lower()


def art(media_type: Optional[str], filename: Optional[str]) -> Optional[str]:
    """Was mit einer Nachricht geht: ``bild``, ``pdf``, ``text`` oder None (nichts)."""
    if media_type == "image":
        return "bild"
    if media_type != "document":
        return None
    if bilder.ist_bild(media_type, filename):
        return "bild"
    endung = _endung(filename)
    if endung == PDF_ENDUNG:
        return "pdf"
    if endung in OFFICE_ENDUNGEN or endung in TEXT_ENDUNGEN:
        return "text"
    return None


def descriptions_db_path() -> str:
    explizit = os.getenv("WHATSAPP_DESCRIPTIONS_DB_PATH")
    if explizit:
        return explizit
    import whatsapp  # spät importieren, whatsapp importiert dieses Modul
    return os.path.join(os.path.dirname(os.path.abspath(whatsapp.MESSAGES_DB_PATH)), "descriptions.db")


# ----------------------------------------------------------------------
# Ablage
# ----------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS descriptions (
    message_id TEXT NOT NULL,
    chat_jid TEXT NOT NULL,
    status TEXT NOT NULL,          -- done | error
    text TEXT,
    model TEXT,
    error TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (message_id, chat_jid)
)
"""

_FELDER = ("status", "text", "model", "error", "attempts", "updated_at")


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(descriptions_db_path(), timeout=30)
    conn.execute(_SCHEMA)
    return conn


def get_description(message_id: str, chat_jid: str) -> Optional[Dict[str, Any]]:
    """Gespeichertes Ergebnis (auch Fehler) oder None."""
    try:
        conn = _connect()
    except sqlite3.Error as e:
        log.warning("Beschreibungs-DB nicht lesbar: %s", e)
        return None
    try:
        row = conn.execute(
            f"SELECT {', '.join(_FELDER)} FROM descriptions WHERE message_id = ? AND chat_jid = ?",
            (message_id, chat_jid),
        ).fetchone()
    finally:
        conn.close()
    return dict(zip(_FELDER, row)) if row else None


def description_text(message_id: str, chat_jid: str) -> Optional[str]:
    """Nur der Text einer fertigen Beschreibung, sonst None."""
    d = get_description(message_id, chat_jid)
    if d and d["status"] == "done":
        return d["text"] or ""
    return None


def _save(message_id: str, chat_jid: str, **felder: Any) -> None:
    conn = _connect()
    try:
        alt = conn.execute(
            "SELECT attempts FROM descriptions WHERE message_id = ? AND chat_jid = ?",
            (message_id, chat_jid),
        ).fetchone()
        conn.execute(
            "INSERT OR REPLACE INTO descriptions "
            "(message_id, chat_jid, status, text, model, error, attempts, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                message_id, chat_jid, felder.get("status"), felder.get("text"), felder.get("model"),
                felder.get("error"), (alt[0] if alt else 0) + 1,
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
            ),
        )
        conn.commit()
    finally:
        conn.close()


# ----------------------------------------------------------------------
# Claude-API
# ----------------------------------------------------------------------

_client = None
_client_key = None


def _anthropic_client():
    """Client einmal je API-Key anlegen (der Key kann sich per Umgebung ändern)."""
    global _client, _client_key
    key = api_key()
    if not key:
        raise DescribeError(
            "ANTHROPIC_API_KEY ist nicht gesetzt (oder ANTHROPIC_API_KEY_FILE=/run/secrets/…). "
            "Ohne API-Key kann kein Foto beschrieben werden."
        )
    if _client is None or _client_key != key:
        import anthropic
        _client = anthropic.Anthropic(api_key=key, timeout=300.0, max_retries=2)
        _client_key = key
    return _client


def _frage(inhalt: list, system: str, max_tokens: int = 2000) -> Tuple[str, str]:
    """Inhaltsblöcke an Claude schicken. Gibt (Text, Modell, das geantwortet hat) zurück."""
    import anthropic

    params: Dict[str, Any] = {
        "model": model(),
        "max_tokens": max_tokens,
        "system": system,
        "messages": [{"role": "user", "content": inhalt}],
        # Lehnt das Modell ab, springt serverseitig ein anderes Modell ein.
        "betas": ["server-side-fallback-2026-07-01"],
        "fallbacks": "default",
    }
    effort = os.getenv("DESCRIBE_EFFORT", "").strip()
    if effort:
        params["output_config"] = {"effort": effort}
    try:
        antwort = _anthropic_client().beta.messages.create(**params)
    except anthropic.AuthenticationError as e:
        raise DescribeError("Claude-API lehnt den API-Key ab (401). ANTHROPIC_API_KEY prüfen.") from e
    except anthropic.PermissionDeniedError as e:
        raise DescribeError(f"Claude-API verweigert den Zugriff (403): {e.message}") from e
    except anthropic.RateLimitError as e:
        raise DescribeError("Claude-API: Ratenlimit erreicht, später erneut versuchen.") from e
    except anthropic.BadRequestError as e:
        raise DescribeError(f"Claude-API lehnt die Anfrage ab (400): {e.message}") from e
    except anthropic.APIStatusError as e:
        raise DescribeError(f"Claude-API antwortet {e.status_code}: {e.message}") from e
    except anthropic.APIConnectionError as e:
        raise DescribeError(f"Claude-API nicht erreichbar: {e}") from e

    if antwort.stop_reason == "refusal":
        raise DescribeError("Claude hat die Auswertung abgelehnt.")
    text = "\n".join(b.text for b in antwort.content if b.type == "text").strip()
    if not text:
        raise DescribeError("Claude hat keine Antwort geliefert.")
    return text, antwort.model


def ask_claude(jpeg: bytes, caption: Optional[str] = None) -> Tuple[str, str]:
    """Ein JPEG beschreiben lassen. Gibt (Text, Modell, das geantwortet hat) zurück."""
    hinweis = "Beschreibe dieses Foto."
    if caption:
        hinweis += f"\nBildunterschrift im Chat: {caption}"
    return _frage([
        {"type": "image", "source": {
            "type": "base64", "media_type": "image/jpeg",
            "data": base64.standard_b64encode(jpeg).decode("ascii"),
        }},
        {"type": "text", "text": hinweis},
    ], SYSTEM_PROMPT)


# ----------------------------------------------------------------------
# Dokumente vorbereiten
# ----------------------------------------------------------------------

def _pdf_vorbereiten(pfad: str) -> Tuple[bytes, Optional[str]]:
    """PDF lesen, lange PDFs auf die ersten Seiten kürzen. Gibt (Bytes, Hinweis) zurück."""
    with open(pfad, "rb") as f:
        daten = f.read()
    max_seiten = max(1, _int_env("DESCRIBE_DOC_MAX_PAGES", 30))
    hinweis = None
    try:
        from pypdf import PdfReader, PdfWriter
        leser = PdfReader(io.BytesIO(daten))
        seiten = len(leser.pages)
        if seiten > max_seiten:
            schreiber = PdfWriter()
            for i in range(max_seiten):
                schreiber.add_page(leser.pages[i])
            puffer = io.BytesIO()
            schreiber.write(puffer)
            daten = puffer.getvalue()
            hinweis = f"Nur die ersten {max_seiten} von {seiten} Seiten wurden ausgewertet."
    except Exception as e:  # verschlüsselt oder beschädigt: unverändert versuchen
        log.info("PDF %s nicht kürzbar (%s), wird unverändert geschickt", os.path.basename(pfad), e)
    if len(daten) > PDF_MAX_BYTES:
        raise DescribeError(
            f"PDF zu groß für die Auswertung ({len(daten) // (1024 * 1024)} MB, "
            f"höchstens {PDF_MAX_BYTES // (1024 * 1024)} MB nach dem Kürzen)."
        )
    return daten, hinweis


def _lokal(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _absaetze(wurzel: ET.Element, absatz: str = "p", text: str = "t") -> list:
    """Text je Absatz aus Office-XML (Word ``w:p``/``w:t``, PowerPoint ``a:p``/``a:t``)."""
    zeilen = []
    for el in wurzel.iter():
        if _lokal(el.tag) != absatz:
            continue
        teile = []
        for kind in el.iter():
            name = _lokal(kind.tag)
            if name == text and kind.text:
                teile.append(kind.text)
            elif name == "tab":
                teile.append("\t")
            elif name in ("br", "cr"):
                teile.append("\n")
        zeile = "".join(teile).strip()
        if zeile:
            zeilen.append(zeile)
    return zeilen


def _zip_xml(z: zipfile.ZipFile, name: str) -> ET.Element:
    info = z.getinfo(name)
    if info.file_size > 50 * 1024 * 1024:
        raise DescribeError(f"Datei enthält einen zu großen Teil ({name}).")
    return ET.fromstring(z.read(name))


def _nummer(name: str) -> int:
    treffer = re.search(r"(\d+)\.xml$", name)
    return int(treffer.group(1)) if treffer else 0


def _xlsx_text(z: zipfile.ZipFile) -> str:
    geteilt = []
    if "xl/sharedStrings.xml" in z.namelist():
        for si in _zip_xml(z, "xl/sharedStrings.xml"):
            geteilt.append("".join(t.text or "" for t in si.iter() if _lokal(t.tag) == "t"))
    blaetter = sorted((n for n in z.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml$", n)), key=_nummer)
    teile = []
    for nr, name in enumerate(blaetter, 1):
        zeilen = []
        for zeile in _zip_xml(z, name).iter():
            if _lokal(zeile.tag) != "row":
                continue
            werte = []
            for zelle in zeile:
                if _lokal(zelle.tag) != "c":
                    continue
                typ = zelle.get("t")
                wert = ""
                if typ == "inlineStr":
                    wert = "".join(t.text or "" for t in zelle.iter() if _lokal(t.tag) == "t")
                else:
                    v = next((k.text for k in zelle if _lokal(k.tag) == "v"), None) or ""
                    if typ == "s" and v.isdigit() and int(v) < len(geteilt):
                        wert = geteilt[int(v)]
                    else:
                        wert = v
                werte.append(wert.strip())
            if any(werte):
                zeilen.append("\t".join(werte).rstrip("\t"))
        if zeilen:
            teile.append(f"[Tabellenblatt {nr}]\n" + "\n".join(zeilen))
    return "\n\n".join(teile)


def _ods_text(wurzel: ET.Element) -> str:
    zeilen = []
    for zeile in wurzel.iter():
        if _lokal(zeile.tag) != "table-row":
            continue
        werte = ["".join(z.itertext()).strip() for z in zeile if _lokal(z.tag) == "table-cell"]
        if any(werte):
            zeilen.append("\t".join(werte).rstrip("\t"))
    return "\n".join(zeilen)


def _office_text(pfad: str, endung: str) -> str:
    try:
        z = zipfile.ZipFile(pfad)
    except zipfile.BadZipFile as e:
        raise DescribeError(f"Datei lässt sich nicht öffnen (kein gültiges {endung}-Format).") from e
    with z:
        namen = z.namelist()
        if endung == ".docx":
            teile = ["word/document.xml"] + sorted(
                n for n in namen if re.match(r"word/(header|footer|footnotes)\d*\.xml$", n))
            return "\n".join(z_ for n in teile if n in namen for z_ in _absaetze(_zip_xml(z, n)))
        if endung == ".pptx":
            folien = sorted((n for n in namen if re.match(r"ppt/slides/slide\d+\.xml$", n)), key=_nummer)
            return "\n\n".join(
                f"[Folie {i}]\n" + "\n".join(_absaetze(_zip_xml(z, n)))
                for i, n in enumerate(folien, 1))
        if endung in (".xlsx", ".xlsm"):
            return _xlsx_text(z)
        if "content.xml" not in namen:
            raise DescribeError("OpenDocument ohne content.xml.")
        wurzel = _zip_xml(z, "content.xml")
        if endung == ".ods":
            return _ods_text(wurzel)
        zeilen = []
        for el in wurzel.iter():
            if _lokal(el.tag) in ("p", "h"):
                zeile = "".join(el.itertext()).strip()
                if zeile:
                    zeilen.append(zeile)
        return "\n".join(zeilen)


def _klartext(pfad: str, endung: str) -> str:
    with open(pfad, "rb") as f:
        roh = f.read()
    for kodierung in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = roh.decode(kodierung)
            break
        except UnicodeDecodeError:
            continue
    if endung in (".html", ".htm"):
        text = re.sub(r"(?is)<(script|style).*?</\1>", " ", text)
        text = re.sub(r"(?s)<br\s*/?>|</p>|</div>|</tr>|</h\d>", "\n", text)
        text = html.unescape(re.sub(r"(?s)<[^>]+>", " ", text))
        text = re.sub(r"[ \t]+", " ", text)
        text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip()


def dokument_text(pfad: str, filename: Optional[str]) -> Tuple[str, Optional[str]]:
    """Text aus Office- und Textdateien, gekürzt. Gibt (Text, Hinweis) zurück."""
    endung = _endung(filename) or _endung(pfad)
    try:
        if endung in OFFICE_ENDUNGEN:
            text = _office_text(pfad, endung)
        else:
            text = _klartext(pfad, endung)
    except ET.ParseError as e:
        raise DescribeError(f"Datei lässt sich nicht lesen: {e}") from e
    text = text.strip()
    if not text:
        raise DescribeError("Die Datei enthält keinen auslesbaren Text.")
    grenze = max(1000, _int_env("DESCRIBE_DOC_MAX_CHARS", 100000))
    if len(text) > grenze:
        return text[:grenze], f"Nur die ersten {grenze} von {len(text)} Zeichen wurden ausgewertet."
    return text, None


def ask_claude_dokument(pfad: str, filename: Optional[str], caption: Optional[str] = None) -> Tuple[str, str]:
    """PDF, Office- oder Textdatei zusammenfassen lassen. Gibt (Text, Modell) zurück.

    Ein Hinweis auf gekürzte Dokumente wird an die Antwort angehängt.
    """
    groesse = os.path.getsize(pfad)
    grenze_mb = max(1, _int_env("DESCRIBE_DOC_MAX_MB", 40))
    if groesse > grenze_mb * 1024 * 1024:
        raise DescribeError(f"Datei zu groß ({groesse // (1024 * 1024)} MB, höchstens {grenze_mb} MB).")

    hinweis = f"Fasse dieses Dokument zusammen. Dateiname: {filename or os.path.basename(pfad)}"
    if caption and caption != filename:
        hinweis += f"\nText zur Datei im Chat: {caption}"

    if art("document", filename or pfad) == "pdf":
        daten, gekuerzt = _pdf_vorbereiten(pfad)
        inhalt = [{"type": "document", "source": {
            "type": "base64", "media_type": "application/pdf",
            "data": base64.standard_b64encode(daten).decode("ascii"),
        }}]
    else:
        text, gekuerzt = dokument_text(pfad, filename)
        inhalt = [{"type": "text", "text": f"<dokument>\n{text}\n</dokument>"}]
    if gekuerzt:
        hinweis += f"\n{gekuerzt}"
    inhalt.append({"type": "text", "text": hinweis})

    text, modell = _frage(inhalt, DOC_SYSTEM_PROMPT, max_tokens=3000)
    if gekuerzt:
        text += f"\n\n({gekuerzt})"
    return text, modell


# ----------------------------------------------------------------------
# Eine Nachricht beschreiben
# ----------------------------------------------------------------------

DownloadFn = Callable[[str, str], Tuple[Optional[str], Optional[str]]]

# Laufende Beschreibungen, damit Tool und Hintergrund-Thread nicht dasselbe Foto doppelt
# an die API schicken.
_laufend: set = set()
_laufend_lock = threading.Lock()


def describe_message(
    message_id: str,
    chat_jid: str,
    download: DownloadFn,
    caption: Optional[str] = None,
    force: bool = False,
    media_type: Optional[str] = "image",
    filename: Optional[str] = None,
) -> Dict[str, Any]:
    """Beschreibung eines Fotos oder Dokuments liefern – aus der Ablage oder frisch erzeugt.

    ``download(message_id, chat_jid)`` liefert (Pfad, Fehlertext).
    Ergebnis: ``status`` ist ``done``, ``pending`` (läuft gerade schon) oder ``error``.
    """
    sorte = art(media_type, filename)
    if sorte is None:
        return {"status": "error",
                "error": f"Dateiformat wird nicht ausgewertet ({_endung(filename) or media_type or 'unbekannt'})."}

    if not force:
        vorhanden = get_description(message_id, chat_jid)
        if vorhanden and vorhanden["status"] == "done":
            return {"status": "done", "cached": True, "description": vorhanden["text"] or "",
                    "model": vorhanden["model"]}

    schluessel = (message_id, chat_jid)
    with _laufend_lock:
        if schluessel in _laufend:
            return {"status": "pending", "message": "Wird gerade ausgewertet, gleich erneut fragen."}
        _laufend.add(schluessel)
    try:
        try:
            _anthropic_client()  # fehlender Key: Fehler ohne Download
        except DescribeError as e:
            return {"status": "error", "error": str(e)}

        pfad, fehler = download(message_id, chat_jid)
        if not pfad:
            fehler = f"Download: {fehler or 'fehlgeschlagen'}"
            if not fehler.startswith(f"Download: {BRIDGE_NICHT_ERREICHBAR}"):
                _save(message_id, chat_jid, status="error", error=fehler)
            return {"status": "error", "error": fehler}

        try:
            if sorte == "bild":
                jpeg = bilder.rendern(pfad, max_px=_int_env("DESCRIBE_MAX_PX", 1568)).daten
                text, modell = ask_claude(jpeg, caption)
            else:
                text, modell = ask_claude_dokument(pfad, filename, caption)
        except bilder.BildFehler as e:
            _save(message_id, chat_jid, status="error", error=f"Bild: {e}")
            return {"status": "error", "error": f"Bild: {e}"}
        except DescribeError as e:
            _save(message_id, chat_jid, status="error", error=str(e))
            return {"status": "error", "error": str(e)}
        except OSError as e:
            _save(message_id, chat_jid, status="error", error=f"Datei: {e}")
            return {"status": "error", "error": f"Datei: {e}"}

        _save(message_id, chat_jid, status="done", text=text, model=modell)
        return {"status": "done", "cached": False, "description": text, "model": modell}
    finally:
        with _laufend_lock:
            _laufend.discard(schluessel)


# ----------------------------------------------------------------------
# Automatische Beschreibung neuer Fotos
# ----------------------------------------------------------------------

def pending_messages(max_age_hours: int, max_attempts: int, limit: int = 20) -> list:
    """Fotos und Dokumente ohne fertige Auswertung, neueste zuerst.

    Einträge: (id, chat_jid, Bildunterschrift, media_type, filename).
    """
    import whatsapp
    seit = datetime.now(timezone.utc) - timedelta(hours=max_age_hours)
    ohne_status = _bool_env("DESCRIBE_AUTO_SKIP_STATUS", True)
    typen = ("image", "document") if documents_enabled() else ("image",)
    conn = sqlite3.connect(whatsapp.MESSAGES_DB_PATH, timeout=30)
    try:
        kandidaten = conn.execute(
            f"SELECT id, chat_jid, timestamp, content, media_type, filename FROM messages "
            f"WHERE media_type IN ({', '.join('?' for _ in typen)}) "
            "ORDER BY timestamp DESC LIMIT 500",
            typen,
        ).fetchall()
    finally:
        conn.close()
    offen = []
    for message_id, chat_jid, ts, content, media_type, filename in kandidaten:
        try:
            zeit = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            if zeit.tzinfo is None:
                zeit = zeit.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if zeit < seit:
            break
        if ohne_status and chat_jid == STATUS_JID:
            continue
        if art(media_type, filename) is None:
            continue
        d = get_description(message_id, chat_jid)
        if d and (d["status"] == "done" or d["attempts"] >= max_attempts):
            continue
        offen.append((message_id, chat_jid, content or None, media_type, filename))
        if len(offen) >= limit:
            break
    return offen


def pending_image_messages(max_age_hours: int, max_attempts: int, limit: int = 20) -> list:
    """Nur die Fotos aus ``pending_messages``: (id, chat_jid, Bildunterschrift)."""
    return [(m, c, t) for m, c, t, typ, _ in pending_messages(max_age_hours, max_attempts, 500)
            if typ == "image"][:limit]


def run_auto_once(download: DownloadFn) -> int:
    """Ein Durchlauf; gibt die Zahl fertiger Auswertungen zurück."""
    fertig = 0
    for message_id, chat_jid, caption, media_type, filename in pending_messages(
        _int_env("DESCRIBE_AUTO_MAX_AGE_HOURS", 72), _int_env("DESCRIBE_AUTO_MAX_ATTEMPTS", 3)
    ):
        was = "Foto" if media_type == "image" else f"Dokument {filename or ''}".strip()
        ergebnis = describe_message(message_id, chat_jid, download, caption=caption,
                                    media_type=media_type, filename=filename)
        if ergebnis["status"] == "done":
            fertig += 1
            log.info("%s %s ausgewertet (%d Zeichen)", was, message_id, len(ergebnis["description"]))
        else:
            log.warning("%s %s: %s", was, message_id, ergebnis.get("error") or ergebnis.get("message"))
    return fertig


_auto_thread: Optional[threading.Thread] = None


def start_auto_worker(download: DownloadFn) -> bool:
    """Startet den Hintergrund-Thread, wenn DESCRIBE_AUTO gesetzt ist."""
    global _auto_thread
    if not auto_enabled() or _auto_thread is not None:
        return False
    if not api_key():
        log.warning("DESCRIBE_AUTO ist an, aber ANTHROPIC_API_KEY fehlt – automatische Bildbeschreibung aus.")
        return False

    def schleife() -> None:
        intervall = max(10, _int_env("DESCRIBE_AUTO_INTERVAL", 60))
        log.info("Automatische Bildbeschreibung aktiv (alle %ss, Modell %s, Dokumente %s)", intervall, model(),
                 "an" if documents_enabled() else "aus")
        # Beim Start der Bridge Zeit lassen, sich mit WhatsApp zu verbinden.
        time.sleep(intervall)
        while True:
            try:
                run_auto_once(download)
            except Exception:
                log.exception("Automatische Bildbeschreibung: Durchlauf fehlgeschlagen")
            time.sleep(intervall)

    _auto_thread = threading.Thread(target=schleife, name="describe-auto", daemon=True)
    _auto_thread.start()
    return True
