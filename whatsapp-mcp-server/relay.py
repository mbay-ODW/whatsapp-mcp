"""Anbindung an den zentralen File-Relay (relay.bay-ram.de).

Zwei Richtungen:

- ``ablegen``: eine lokale Datei über ``POST {RELAY_INTERN_URL}/intern/ablegen``
  im Relay ablegen und eine kurzlebige ``download_url`` zurückbekommen.
- ``abholen``: eine Datei von einer URL holen (z. B. ein Relay-Link eines
  anderen MCP) und in ein Verzeichnis schreiben, das die Bridge lesen kann.

Regeln für ``abholen`` (Vertrag aus dem file-relay-README):

- nur ``https://``; Ausnahme: Host = ``RELAY_PUBLIC_HOST``, dann wird die URL auf
  ``{RELAY_INTERN_URL}{pfad}`` umgeschrieben (http im Docker-Netz)
- für alle anderen Hosts: DNS auflösen und private/interne Adressen ablehnen
- Größenlimit beim Streamen prüfen (``WHATSAPP_MEDIA_MAX_MB``, Standard 100)
- Dateiname aus ``Content-Disposition`` (``filename*`` zuerst), sonst aus dem
  letzten Pfadsegment; fehlt die Endung, wird sie aus dem Content-Type abgeleitet
"""

import ipaddress
import mimetypes
import os
import re
import socket
import uuid
from typing import Any, Dict, Optional, Tuple
from urllib.parse import unquote, urljoin, urlsplit

import requests

QUELLE = "whatsapp-mcp"
DEFAULT_RELAY_INTERN_URL = "http://file-relay:8000"
DEFAULT_RELAY_PUBLIC_HOST = "relay.bay-ram.de"
DEFAULT_MAX_MB = 100
MAX_REDIRECTS = 5
CHUNK_SIZE = 64 * 1024
TIMEOUT = (10, 120)  # (connect, read) in Sekunden

WEITERGABE_HINWEIS = (
    "download_url ist kurzlebig (meist einmal abrufbar). Direkt an den Ziel-MCP weitergeben, "
    "nicht selbst öffnen: Paperless post_document(url=...), Nextcloud upload_from_url(url=...), "
    "Mail attach_from (url=...), HERO hero_upload_document(source_url=...), "
    "WhatsApp send_file(media_url=...)."
)

# Endungen, die WhatsApp/die Bridge sinnvoll zuordnet. mimetypes liefert für
# manche Typen exotische Varianten (z. B. .jpe), daher eine feste Tabelle zuerst.
_ENDUNG_FUER_MIME = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/heic": ".heic",
    "image/tiff": ".tif",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "video/x-msvideo": ".avi",
    "video/webm": ".webm",
    "audio/ogg": ".ogg",
    "audio/opus": ".ogg",
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "application/pdf": ".pdf",
    "text/plain": ".txt",
    "text/csv": ".csv",
    "application/json": ".json",
    "application/zip": ".zip",
}


class RelayError(Exception):
    """Verständliche Fehlermeldung für das Modell."""


# ----------------------------------------------------------------------
# Konfiguration (bei jedem Aufruf gelesen, damit Tests sie setzen können)
# ----------------------------------------------------------------------

def relay_intern_url() -> str:
    return (os.getenv("RELAY_INTERN_URL") or DEFAULT_RELAY_INTERN_URL).rstrip("/")


def relay_public_host() -> str:
    return (os.getenv("RELAY_PUBLIC_HOST") or DEFAULT_RELAY_PUBLIC_HOST).strip().lower()


def relay_token() -> str:
    """RELAY_INTERN_TOKEN, sonst Inhalt von RELAY_INTERN_TOKEN_FILE.

    Im Container lädt env-secrets.sh *_FILE unter /run/secrets/ bereits beim
    Start; das Lesen hier deckt andere Pfade und den Betrieb ohne Docker ab."""
    token = os.getenv("RELAY_INTERN_TOKEN", "").strip()
    if token:
        return token
    datei = os.getenv("RELAY_INTERN_TOKEN_FILE", "")
    if datei:
        try:
            with open(datei, "r", encoding="utf-8") as f:
                return f.read().strip()
        except OSError:
            return ""
    return ""


def max_bytes() -> int:
    try:
        mb = float(os.getenv("WHATSAPP_MEDIA_MAX_MB", str(DEFAULT_MAX_MB)))
    except ValueError:
        mb = DEFAULT_MAX_MB
    if mb <= 0:
        mb = DEFAULT_MAX_MB
    return int(mb * 1024 * 1024)


# ----------------------------------------------------------------------
# Ablegen
# ----------------------------------------------------------------------

def mime_fuer_datei(pfad: str) -> str:
    mime, _ = mimetypes.guess_type(pfad)
    return mime or "application/octet-stream"


def ablegen(pfad: str, filename: Optional[str] = None, quelle: str = QUELLE) -> Dict[str, Any]:
    """Legt die Datei im Relay ab. Gibt die Antwort des Relays (201) zurück.

    Wirft RelayError mit verständlichem Text, wenn kein Token gesetzt ist, die
    Datei fehlt oder der Relay ablehnt."""
    token = relay_token()
    if not token:
        raise RelayError(
            "Kein RELAY_INTERN_TOKEN gesetzt – Datei wurde nicht im File-Relay abgelegt, "
            "es gibt nur den lokalen Pfad im Container."
        )
    if not os.path.isfile(pfad):
        raise RelayError(
            f"Datei {pfad} ist für den MCP-Container nicht lesbar "
            "(gemeinsames Volume mit der Bridge unter /app/store fehlt?)."
        )
    name = filename or os.path.basename(pfad)
    mime = mime_fuer_datei(name)
    url = f"{relay_intern_url()}/intern/ablegen"
    try:
        with open(pfad, "rb") as f:
            resp = requests.post(
                url,
                params={"filename": name, "quelle": quelle},
                data=f,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": mime,
                    "Content-Length": str(os.path.getsize(pfad)),
                },
                timeout=TIMEOUT,
            )
    except requests.RequestException as e:
        raise RelayError(f"File-Relay nicht erreichbar ({relay_intern_url()}): {e}") from e

    if resp.status_code == 201:
        try:
            return resp.json()
        except ValueError as e:
            raise RelayError("File-Relay hat keine gültige JSON-Antwort geliefert") from e
    gruende = {
        401: "Token falsch (RELAY_INTERN_TOKEN prüfen)",
        413: "Datei zu groß für den Relay",
        415: "Dateityp vom Relay nicht erlaubt",
        503: "Relay voll, später erneut versuchen",
    }
    grund = gruende.get(resp.status_code, resp.text[:200])
    raise RelayError(f"File-Relay lehnt ab: HTTP {resp.status_code} – {grund}")


# ----------------------------------------------------------------------
# Abholen
# ----------------------------------------------------------------------

def _ist_oeffentlich(adresse: str) -> bool:
    ip = ipaddress.ip_address(adresse.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_loopback
                                 or ip.is_link_local or ip.is_private or ip.is_unspecified)


def _pruefe_host(host: str, port: int) -> None:
    """DNS auflösen und ablehnen, wenn eine Adresse privat/intern ist."""
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as e:
        raise RelayError(f"Host {host} lässt sich nicht auflösen: {e}") from e
    adressen = {info[4][0] for info in infos}
    if not adressen:
        raise RelayError(f"Host {host} lässt sich nicht auflösen")
    for adresse in adressen:
        if not _ist_oeffentlich(adresse):
            raise RelayError(f"URL abgelehnt: {host} zeigt auf eine interne Adresse ({adresse})")


def ziel_url(url: str) -> str:
    """Prüft eine URL und gibt die tatsächlich abzurufende URL zurück.

    Relay-Links (Host = RELAY_PUBLIC_HOST) werden auf RELAY_INTERN_URL
    umgeschrieben; alle anderen müssen https sein und auf öffentliche
    Adressen zeigen."""
    try:
        teile = urlsplit(url.strip())
        host = (teile.hostname or "").lower()
        port = teile.port
    except ValueError as e:
        raise RelayError(f"Ungültige URL: {url}") from e
    if teile.scheme not in ("http", "https") or not host:
        raise RelayError("Nur http(s)-URLs mit Host sind erlaubt")
    if teile.username or teile.password:
        raise RelayError("URLs mit Zugangsdaten sind nicht erlaubt")

    if host == relay_public_host():
        pfad = teile.path or "/"
        if teile.query:
            pfad += "?" + teile.query
        return relay_intern_url() + pfad

    if teile.scheme != "https":
        raise RelayError(f"Nur https-URLs sind erlaubt (außer Relay-Links auf {relay_public_host()})")
    _pruefe_host(host, port or 443)
    return url.strip()


def _dateiname_aus_content_disposition(cd: str) -> Optional[str]:
    if not cd:
        return None
    # filename*=UTF-8''name%20mit%20Leerzeichen.pdf (RFC 5987/6266) zuerst
    m = re.search(r"filename\*\s*=\s*([^;]+)", cd, re.IGNORECASE)
    if m:
        wert = m.group(1).strip().strip('"')
        if "''" in wert:
            charset, _, kodiert = wert.partition("''")
            try:
                return unquote(kodiert, encoding=charset or "utf-8", errors="strict")
            except (LookupError, UnicodeDecodeError):
                return unquote(kodiert)
        return unquote(wert)
    m = re.search(r'filename\s*=\s*"((?:[^"\\]|\\.)*)"', cd, re.IGNORECASE)
    if m:
        return re.sub(r"\\(.)", r"\1", m.group(1))
    m = re.search(r"filename\s*=\s*([^;]+)", cd, re.IGNORECASE)
    if m:
        return m.group(1).strip()
    return None


def _bereinigen(name: str) -> str:
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip().strip(".")
    if len(name) > 150:
        stamm, endung = os.path.splitext(name)
        name = stamm[: 150 - len(endung)] + endung
    return name


def endung_fuer_mime(content_type: str) -> str:
    mime = (content_type or "").split(";", 1)[0].strip().lower()
    if not mime or mime == "application/octet-stream":
        return ""
    return _ENDUNG_FUER_MIME.get(mime) or mimetypes.guess_extension(mime) or ""


def dateiname(url: str, content_disposition: str = "", content_type: str = "") -> str:
    """Dateiname aus Content-Disposition (filename* zuerst), sonst aus dem
    letzten Pfadsegment. Fehlt die Endung, wird sie aus dem Content-Type
    abgeleitet – die Bridge entscheidet anhand der Endung zwischen Bild,
    Video, Audio und Dokument."""
    name = _dateiname_aus_content_disposition(content_disposition)
    if name:
        name = _bereinigen(name)
    if not name:
        name = _bereinigen(unquote(urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]))
    if not name:
        name = "datei"
    if not os.path.splitext(name)[1]:
        name += endung_fuer_mime(content_type)
    return name


def abholen(url: str, zielverzeichnis: str) -> Tuple[str, str, int]:
    """Holt die Datei von ``url`` und schreibt sie in ein neues Unterverzeichnis
    von ``zielverzeichnis``. Gibt (pfad, mime_type, groesse) zurück.

    Der Aufrufer löscht das Unterverzeichnis (``os.path.dirname(pfad)``) nach
    dem Senden."""
    limit = max_bytes()
    aktuell = url
    resp = None
    try:
        for _ in range(MAX_REDIRECTS + 1):
            abruf = ziel_url(aktuell)
            resp = requests.get(abruf, stream=True, allow_redirects=False, timeout=TIMEOUT)
            if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("Location"):
                aktuell = urljoin(aktuell, resp.headers["Location"])
                resp.close()
                resp = None
                continue
            break
        else:
            raise RelayError("Zu viele Weiterleitungen")
    except requests.RequestException as e:
        raise RelayError(f"Abruf fehlgeschlagen: {e}") from e

    try:
        if resp is None:
            raise RelayError("Zu viele Weiterleitungen")
        if resp.status_code != 200:
            hinweis = " (Link abgelaufen oder schon abgerufen?)" if resp.status_code in (404, 410) else ""
            raise RelayError(f"Abruf fehlgeschlagen: HTTP {resp.status_code}{hinweis}")
        laenge = resp.headers.get("Content-Length")
        if laenge and laenge.isdigit() and int(laenge) > limit:
            raise RelayError(f"Datei zu groß ({int(laenge)} Bytes, Limit {limit} Bytes)")

        content_type = resp.headers.get("Content-Type", "")
        name = dateiname(aktuell, resp.headers.get("Content-Disposition", ""), content_type)
        verzeichnis = os.path.join(zielverzeichnis, uuid.uuid4().hex)
        os.makedirs(verzeichnis, exist_ok=True)
        pfad = os.path.join(verzeichnis, name)
        groesse = 0
        try:
            with open(pfad, "wb") as f:
                for block in resp.iter_content(CHUNK_SIZE):
                    groesse += len(block)
                    if groesse > limit:
                        raise RelayError(f"Datei zu groß (mehr als {limit} Bytes)")
                    f.write(block)
        except BaseException:
            aufraeumen(pfad)
            raise
        mime = content_type.split(";", 1)[0].strip() or mime_fuer_datei(name)
        return pfad, mime, groesse
    except requests.RequestException as e:
        raise RelayError(f"Abruf fehlgeschlagen: {e}") from e
    finally:
        if resp is not None:
            resp.close()


def aufraeumen(pfad: str) -> None:
    """Löscht die abgeholte Datei und ihr Unterverzeichnis."""
    try:
        if os.path.isfile(pfad):
            os.remove(pfad)
        verzeichnis = os.path.dirname(pfad)
        if verzeichnis and os.path.isdir(verzeichnis) and not os.listdir(verzeichnis):
            os.rmdir(verzeichnis)
    except OSError:
        pass
