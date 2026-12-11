"""Sprachnachrichten über den selbst gehosteten whisper-service transkribieren.

Ablauf: Audio über die Bridge herunterladen (``download_media``), per
``POST {WHISPER_URL}/api/transcribe`` als Job einreichen, ``GET /api/jobs/<id>``
abfragen, bis der Job ``done`` ist. Das Ergebnis landet in einer eigenen
SQLite-Datei (``transcripts.db`` neben ``messages.db``), damit die Datenbank
der Bridge unangetastet bleibt. ``list_messages`` & Co. hängen das Transkript
an Audio-Nachrichten an (Feld ``transcript``).

Optional transkribiert ein Hintergrund-Thread neue Sprachnachrichten von selbst
(``WHISPER_AUTO=true``), damit Abrufe wie der Memory-Sync den Inhalt direkt
sehen, ohne für jede Nachricht ein Tool aufzurufen.

Konfiguration (Umgebung, bei jedem Aufruf gelesen):

- ``WHISPER_URL``: Basis-URL des whisper-service (Standard ``http://whisper-service:5000``)
- ``WHISPER_BEARER``: API-Token (oder ``WHISPER_BEARER_FILE=/run/secrets/…``)
- ``WHISPER_MODEL``: optional, sonst Server-Standard
- ``WHISPER_INITIAL_PROMPT``: optionales Fachvokabular
- ``WHISPER_TIMEOUT``: Sekunden, die ein Tool-Aufruf höchstens wartet (Standard 240)
- ``WHISPER_AUTO``: ``true`` schaltet die automatische Transkription ein
- ``WHISPER_AUTO_INTERVAL``: Sekunden zwischen zwei Durchläufen (Standard 60)
- ``WHISPER_AUTO_MAX_AGE_HOURS``: nur Nachrichten, die jünger sind (Standard 72)
- ``WHISPER_AUTO_MAX_ATTEMPTS``: Versuche je Nachricht, bevor aufgegeben wird (Standard 3)
"""

import logging
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Optional, Tuple

import requests

log = logging.getLogger("whatsapp-mcp.transcribe")

DEFAULT_WHISPER_URL = "http://whisper-service:5000"
POLL_INTERVAL = 2.0
HTTP_TIMEOUT = (10, 120)
# Endungen, die der whisper-service annimmt. WhatsApp-Sprachnachrichten sind .ogg.
ERLAUBTE_ENDUNGEN = {"m4a", "mp3", "wav", "ogg", "flac", "webm", "mp4"}


# Anfang der Fehlermeldung von whatsapp.download_media_detail, wenn die Bridge
# nicht antwortet. Solche Fehler zählen nicht als Fehlversuch der Nachricht.
BRIDGE_NICHT_ERREICHBAR = "Bridge nicht erreichbar"


class TranscribeError(Exception):
    """Verständliche Fehlermeldung für das Modell."""


# ----------------------------------------------------------------------
# Konfiguration
# ----------------------------------------------------------------------

def whisper_url() -> str:
    return (os.getenv("WHISPER_URL") or DEFAULT_WHISPER_URL).rstrip("/")


def whisper_bearer() -> str:
    return os.getenv("WHISPER_BEARER", "").strip()


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default


def auto_enabled() -> bool:
    return os.getenv("WHISPER_AUTO", "").strip().lower() in ("1", "true", "yes", "on")


def transcripts_db_path() -> str:
    explizit = os.getenv("WHATSAPP_TRANSCRIPTS_DB_PATH")
    if explizit:
        return explizit
    import whatsapp  # spät importieren, whatsapp importiert dieses Modul
    return os.path.join(os.path.dirname(os.path.abspath(whatsapp.MESSAGES_DB_PATH)), "transcripts.db")


# ----------------------------------------------------------------------
# Ablage
# ----------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS transcripts (
    message_id TEXT NOT NULL,
    chat_jid TEXT NOT NULL,
    status TEXT NOT NULL,          -- done | error
    text TEXT,
    language TEXT,
    duration REAL,
    model TEXT,
    job_id TEXT,
    error TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (message_id, chat_jid)
)
"""


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(transcripts_db_path(), timeout=30)
    conn.execute(_SCHEMA)
    return conn


def get_transcript(message_id: str, chat_jid: str) -> Optional[Dict[str, Any]]:
    """Gespeichertes Ergebnis (auch Fehler) oder None."""
    try:
        conn = _connect()
    except sqlite3.Error as e:
        log.warning("Transkript-DB nicht lesbar: %s", e)
        return None
    try:
        row = conn.execute(
            "SELECT status, text, language, duration, model, job_id, error, attempts, updated_at "
            "FROM transcripts WHERE message_id = ? AND chat_jid = ?",
            (message_id, chat_jid),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    keys = ("status", "text", "language", "duration", "model", "job_id", "error", "attempts", "updated_at")
    return dict(zip(keys, row))


def transcript_text(message_id: str, chat_jid: str) -> Optional[str]:
    """Nur der Text eines fertigen Transkripts, sonst None."""
    t = get_transcript(message_id, chat_jid)
    if t and t["status"] == "done":
        return t["text"] or ""
    return None


def _save(message_id: str, chat_jid: str, **felder: Any) -> None:
    conn = _connect()
    try:
        alt = conn.execute(
            "SELECT attempts FROM transcripts WHERE message_id = ? AND chat_jid = ?",
            (message_id, chat_jid),
        ).fetchone()
        attempts = (alt[0] if alt else 0) + 1
        conn.execute(
            "INSERT OR REPLACE INTO transcripts "
            "(message_id, chat_jid, status, text, language, duration, model, job_id, error, attempts, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                message_id, chat_jid, felder.get("status"), felder.get("text"), felder.get("language"),
                felder.get("duration"), felder.get("model"), felder.get("job_id"), felder.get("error"),
                attempts, datetime.now(timezone.utc).isoformat(timespec="seconds"),
            ),
        )
        conn.commit()
    finally:
        conn.close()


# ----------------------------------------------------------------------
# whisper-service
# ----------------------------------------------------------------------

def _headers() -> Dict[str, str]:
    token = whisper_bearer()
    if not token:
        raise TranscribeError(
            "WHISPER_BEARER ist nicht gesetzt (oder WHISPER_BEARER_FILE=/run/secrets/…). "
            "Ohne API-Token nimmt der whisper-service keine Aufträge an."
        )
    return {"Authorization": f"Bearer {token}"}


def submit(file_path: str, initial_prompt: Optional[str] = None, model: Optional[str] = None) -> str:
    """Audiodatei beim whisper-service einreichen, gibt die Job-ID zurück."""
    endung = file_path.rsplit(".", 1)[-1].lower() if "." in os.path.basename(file_path) else ""
    if endung not in ERLAUBTE_ENDUNGEN:
        raise TranscribeError(f"Dateityp .{endung or '?'} wird vom whisper-service nicht angenommen.")
    data: Dict[str, str] = {}
    prompt = initial_prompt or os.getenv("WHISPER_INITIAL_PROMPT")
    if prompt:
        data["initial_prompt"] = prompt
    model = model or os.getenv("WHISPER_MODEL")
    if model:
        data["model"] = model
    try:
        with open(file_path, "rb") as fh:
            r = requests.post(
                f"{whisper_url()}/api/transcribe",
                headers=_headers(),
                files={"file": (os.path.basename(file_path), fh)},
                data=data,
                timeout=HTTP_TIMEOUT,
            )
    except OSError as e:
        raise TranscribeError(f"Audiodatei nicht lesbar: {e}") from e
    except requests.RequestException as e:
        raise TranscribeError(f"whisper-service nicht erreichbar ({whisper_url()}): {e}") from e
    if r.status_code == 401:
        raise TranscribeError("whisper-service lehnt das Token ab (401). WHISPER_BEARER prüfen.")
    if r.status_code != 202:
        raise TranscribeError(f"whisper-service antwortet {r.status_code}: {r.text[:300]}")
    job_id = (r.json() or {}).get("job_id")
    if not job_id:
        raise TranscribeError("whisper-service hat keine Job-ID geliefert.")
    return job_id


def get_job(job_id: str) -> Dict[str, Any]:
    try:
        r = requests.get(f"{whisper_url()}/api/jobs/{job_id}", headers=_headers(), timeout=HTTP_TIMEOUT)
    except requests.RequestException as e:
        raise TranscribeError(f"whisper-service nicht erreichbar ({whisper_url()}): {e}") from e
    if r.status_code != 200:
        raise TranscribeError(f"Job {job_id}: whisper-service antwortet {r.status_code}: {r.text[:300]}")
    return r.json()


def wait_for_job(job_id: str, timeout: float, sleep: Callable[[float], None] = time.sleep) -> Dict[str, Any]:
    """Bis ``done``/``error``/``cancelled`` warten. Gibt bei Zeitablauf den letzten Stand zurück."""
    frist = time.monotonic() + timeout
    while True:
        job = get_job(job_id)
        if job.get("status") in ("done", "error", "cancelled"):
            return job
        if time.monotonic() >= frist:
            return job
        sleep(POLL_INTERVAL)


# ----------------------------------------------------------------------
# Eine Nachricht transkribieren
# ----------------------------------------------------------------------

DownloadFn = Callable[[str, str], Tuple[Optional[str], Optional[str]]]

# Laufende Aufträge, damit Tool und Hintergrund-Thread nicht dieselbe Nachricht
# doppelt einreichen. message-key -> job_id (None, solange noch heruntergeladen wird)
_laufend: Dict[Tuple[str, str], Optional[str]] = {}
_laufend_lock = threading.Lock()


def transcribe_message(
    message_id: str,
    chat_jid: str,
    download: DownloadFn,
    initial_prompt: Optional[str] = None,
    force: bool = False,
    timeout: Optional[float] = None,
) -> Dict[str, Any]:
    """Transkript einer Sprachnachricht liefern – aus der Ablage oder frisch erzeugt.

    ``download(message_id, chat_jid)`` liefert (Pfad, Fehlertext).
    Ergebnis: ``status`` ist ``done``, ``pending`` (läuft noch, später erneut
    fragen) oder ``error``.
    """
    if timeout is None:
        timeout = float(_int_env("WHISPER_TIMEOUT", 240))
    schluessel = (message_id, chat_jid)

    if not force:
        vorhanden = get_transcript(message_id, chat_jid)
        if vorhanden and vorhanden["status"] == "done":
            return {"status": "done", "cached": True, "transcript": vorhanden["text"] or "",
                    "language": vorhanden["language"], "duration": vorhanden["duration"],
                    "job_id": vorhanden["job_id"]}

    with _laufend_lock:
        job_id = _laufend.get(schluessel, "")
        if schluessel in _laufend and not job_id:
            return {"status": "pending", "message": "Wird gerade heruntergeladen/eingereicht, gleich erneut fragen."}
        if not job_id:
            _laufend[schluessel] = None

    try:
        if not job_id:
            pfad, fehler = download(message_id, chat_jid)
            if not pfad:
                fehler = fehler or "Download fehlgeschlagen"
                with _laufend_lock:
                    _laufend.pop(schluessel, None)
                if fehler.startswith(BRIDGE_NICHT_ERREICHBAR):
                    # Bridge startet noch/ist kurz weg: kein Fehlversuch für die Nachricht.
                    return {"status": "error", "error": f"Download: {fehler}"}
                _save(message_id, chat_jid, status="error", error=f"Download: {fehler}")
                with _laufend_lock:
                    _laufend.pop(schluessel, None)
                return {"status": "error", "error": f"Download: {fehler}"}
            job_id = submit(pfad, initial_prompt=initial_prompt)
            with _laufend_lock:
                _laufend[schluessel] = job_id

        job = wait_for_job(job_id, timeout)
        status = job.get("status")
        if status == "done":
            text = (job.get("full_text") or "").strip()
            _save(message_id, chat_jid, status="done", text=text, language=job.get("language"),
                  duration=job.get("duration"), model=job.get("model"), job_id=job_id)
            with _laufend_lock:
                _laufend.pop(schluessel, None)
            return {"status": "done", "cached": False, "transcript": text,
                    "language": job.get("language"), "duration": job.get("duration"), "job_id": job_id}
        if status in ("error", "cancelled"):
            fehler = job.get("error") or status
            _save(message_id, chat_jid, status="error", error=f"Whisper: {fehler}", job_id=job_id)
            with _laufend_lock:
                _laufend.pop(schluessel, None)
            return {"status": "error", "error": f"Whisper: {fehler}", "job_id": job_id}
        # Zeit abgelaufen, Job läuft weiter; der nächste Aufruf holt das Ergebnis ab.
        return {"status": "pending", "job_id": job_id, "progress": job.get("progress"),
                "message": "Transkription läuft noch, in einer Minute erneut aufrufen."}
    except TranscribeError as e:
        _save(message_id, chat_jid, status="error", error=str(e), job_id=job_id or None)
        with _laufend_lock:
            _laufend.pop(schluessel, None)
        return {"status": "error", "error": str(e)}
    except Exception:
        with _laufend_lock:
            _laufend.pop(schluessel, None)
        raise


# ----------------------------------------------------------------------
# Automatische Transkription neuer Sprachnachrichten
# ----------------------------------------------------------------------

def pending_audio_messages(max_age_hours: int, max_attempts: int, limit: int = 20) -> list:
    """Audio-Nachrichten ohne fertiges Transkript, neueste zuerst."""
    import whatsapp
    seit = datetime.now(timezone.utc) - timedelta(hours=max_age_hours)
    conn = sqlite3.connect(whatsapp.MESSAGES_DB_PATH, timeout=30)
    try:
        kandidaten = conn.execute(
            "SELECT id, chat_jid, timestamp FROM messages WHERE media_type = 'audio' "
            "ORDER BY timestamp DESC LIMIT 500"
        ).fetchall()
    finally:
        conn.close()
    offen = []
    for message_id, chat_jid, ts in kandidaten:
        try:
            zeit = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            if zeit.tzinfo is None:
                zeit = zeit.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if zeit < seit:
            break
        t = get_transcript(message_id, chat_jid)
        if t and (t["status"] == "done" or t["attempts"] >= max_attempts):
            continue
        offen.append((message_id, chat_jid))
        if len(offen) >= limit:
            break
    return offen


def run_auto_once(download: DownloadFn) -> int:
    """Ein Durchlauf; gibt die Zahl fertiger Transkripte zurück."""
    fertig = 0
    for message_id, chat_jid in pending_audio_messages(
        _int_env("WHISPER_AUTO_MAX_AGE_HOURS", 72), _int_env("WHISPER_AUTO_MAX_ATTEMPTS", 3)
    ):
        # Im Hintergrund darf es dauern: großzügiges Zeitlimit je Nachricht.
        ergebnis = transcribe_message(message_id, chat_jid, download, timeout=900)
        if ergebnis["status"] == "done":
            fertig += 1
            log.info("Sprachnachricht %s transkribiert (%d Zeichen)", message_id, len(ergebnis["transcript"]))
        else:
            log.warning("Sprachnachricht %s: %s", message_id, ergebnis.get("error") or ergebnis.get("message"))
    return fertig


_auto_thread: Optional[threading.Thread] = None


def start_auto_worker(download: DownloadFn) -> bool:
    """Startet den Hintergrund-Thread, wenn WHISPER_AUTO gesetzt ist."""
    global _auto_thread
    if not auto_enabled() or _auto_thread is not None:
        return False
    if not whisper_bearer():
        log.warning("WHISPER_AUTO ist an, aber WHISPER_BEARER fehlt – automatische Transkription aus.")
        return False

    def schleife() -> None:
        intervall = max(10, _int_env("WHISPER_AUTO_INTERVAL", 60))
        log.info("Automatische Transkription aktiv (alle %ss, %s)", intervall, whisper_url())
        # Beim Start der Bridge Zeit lassen, sich mit WhatsApp zu verbinden.
        time.sleep(intervall)
        while True:
            try:
                run_auto_once(download)
            except Exception:
                log.exception("Automatische Transkription: Durchlauf fehlgeschlagen")
            time.sleep(intervall)

    _auto_thread = threading.Thread(target=schleife, name="whisper-auto", daemon=True)
    _auto_thread.start()
    return True
