"""Fotos aus WhatsApp-Nachrichten mit der Claude-API beschreiben.

Ablauf: Foto über die Bridge herunterladen (``download_media``), mit ``bilder.rendern``
verkleinern, als Bild an die Claude-API schicken und die Antwort (Kurzbeschreibung plus
erkannter Text) in einer eigenen SQLite-Datei ablegen (``descriptions.db`` neben
``messages.db``). ``list_messages`` & Co. hängen die Beschreibung an Bild-Nachrichten an
(Feld ``description``), so wie das Transkript an Sprachnachrichten.

Optional beschreibt ein Hintergrund-Thread neue Fotos von selbst (``DESCRIBE_AUTO=true``),
damit Abrufe wie der Memory-Sync den Inhalt direkt sehen.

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
"""

import base64
import logging
import os
import sqlite3
import threading
import time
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
        _client = anthropic.Anthropic(api_key=key, timeout=120.0, max_retries=2)
        _client_key = key
    return _client


def ask_claude(jpeg: bytes, caption: Optional[str] = None) -> Tuple[str, str]:
    """Ein JPEG beschreiben lassen. Gibt (Text, Modell, das geantwortet hat) zurück."""
    import anthropic

    hinweis = "Beschreibe dieses Foto."
    if caption:
        hinweis += f"\nBildunterschrift im Chat: {caption}"
    params: Dict[str, Any] = {
        "model": model(),
        "max_tokens": 2000,
        "system": SYSTEM_PROMPT,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "image", "source": {
                    "type": "base64", "media_type": "image/jpeg",
                    "data": base64.standard_b64encode(jpeg).decode("ascii"),
                }},
                {"type": "text", "text": hinweis},
            ],
        }],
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
        raise DescribeError("Claude hat die Beschreibung dieses Fotos abgelehnt.")
    text = "\n".join(b.text for b in antwort.content if b.type == "text").strip()
    if not text:
        raise DescribeError("Claude hat keine Beschreibung geliefert.")
    return text, antwort.model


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
) -> Dict[str, Any]:
    """Beschreibung eines Fotos liefern – aus der Ablage oder frisch erzeugt.

    ``download(message_id, chat_jid)`` liefert (Pfad, Fehlertext).
    Ergebnis: ``status`` ist ``done``, ``pending`` (läuft gerade schon) oder ``error``.
    """
    if not force:
        vorhanden = get_description(message_id, chat_jid)
        if vorhanden and vorhanden["status"] == "done":
            return {"status": "done", "cached": True, "description": vorhanden["text"] or "",
                    "model": vorhanden["model"]}

    schluessel = (message_id, chat_jid)
    with _laufend_lock:
        if schluessel in _laufend:
            return {"status": "pending", "message": "Wird gerade beschrieben, gleich erneut fragen."}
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
            jpeg = bilder.rendern(pfad, max_px=_int_env("DESCRIBE_MAX_PX", 1568)).daten
            text, modell = ask_claude(jpeg, caption)
        except bilder.BildFehler as e:
            _save(message_id, chat_jid, status="error", error=f"Bild: {e}")
            return {"status": "error", "error": f"Bild: {e}"}
        except DescribeError as e:
            _save(message_id, chat_jid, status="error", error=str(e))
            return {"status": "error", "error": str(e)}

        _save(message_id, chat_jid, status="done", text=text, model=modell)
        return {"status": "done", "cached": False, "description": text, "model": modell}
    finally:
        with _laufend_lock:
            _laufend.discard(schluessel)


# ----------------------------------------------------------------------
# Automatische Beschreibung neuer Fotos
# ----------------------------------------------------------------------

def pending_image_messages(max_age_hours: int, max_attempts: int, limit: int = 20) -> list:
    """Foto-Nachrichten ohne fertige Beschreibung, neueste zuerst: (id, chat_jid, Bildunterschrift)."""
    import whatsapp
    seit = datetime.now(timezone.utc) - timedelta(hours=max_age_hours)
    ohne_status = _bool_env("DESCRIBE_AUTO_SKIP_STATUS", True)
    conn = sqlite3.connect(whatsapp.MESSAGES_DB_PATH, timeout=30)
    try:
        kandidaten = conn.execute(
            "SELECT id, chat_jid, timestamp, content FROM messages WHERE media_type = 'image' "
            "ORDER BY timestamp DESC LIMIT 500"
        ).fetchall()
    finally:
        conn.close()
    offen = []
    for message_id, chat_jid, ts, content in kandidaten:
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
        d = get_description(message_id, chat_jid)
        if d and (d["status"] == "done" or d["attempts"] >= max_attempts):
            continue
        offen.append((message_id, chat_jid, content or None))
        if len(offen) >= limit:
            break
    return offen


def run_auto_once(download: DownloadFn) -> int:
    """Ein Durchlauf; gibt die Zahl fertiger Beschreibungen zurück."""
    fertig = 0
    for message_id, chat_jid, caption in pending_image_messages(
        _int_env("DESCRIBE_AUTO_MAX_AGE_HOURS", 72), _int_env("DESCRIBE_AUTO_MAX_ATTEMPTS", 3)
    ):
        ergebnis = describe_message(message_id, chat_jid, download, caption=caption)
        if ergebnis["status"] == "done":
            fertig += 1
            log.info("Foto %s beschrieben (%d Zeichen)", message_id, len(ergebnis["description"]))
        else:
            log.warning("Foto %s: %s", message_id, ergebnis.get("error") or ergebnis.get("message"))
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
        log.info("Automatische Bildbeschreibung aktiv (alle %ss, Modell %s)", intervall, model())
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
