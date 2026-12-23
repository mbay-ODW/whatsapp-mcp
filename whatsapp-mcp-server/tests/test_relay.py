"""Tests für die File-Relay-Anbindung gegen einen lokalen Fake-Server."""

import json
import os
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

import relay

TOKEN = "test-token-123"


class FakeRelay(BaseHTTPRequestHandler):
    """Antwortet wie der File-Relay: /intern/ablegen und /f/<token>/<name>."""

    abgelegt: list = []
    downloads: dict = {}

    def log_message(self, *args):  # still
        pass

    def do_POST(self):
        teile = urlsplit(self.path)
        # Erst lesen, dann antworten: sonst bricht die Verbindung gelegentlich ab (RST).
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if teile.path != "/intern/ablegen":
            self.send_response(404)
            self.end_headers()
            return
        if self.headers.get("Authorization") != f"Bearer {TOKEN}":
            self.send_response(401)
            self.end_headers()
            return
        q = parse_qs(teile.query)
        if q["filename"][0].endswith(".exe"):
            self.send_response(415)
            self.end_headers()
            return
        FakeRelay.abgelegt.append({
            "filename": q["filename"][0],
            "quelle": q["quelle"][0],
            "content_type": self.headers.get("Content-Type"),
            "body": body,
        })
        antwort = json.dumps({
            "upload_id": "u1",
            "download_url": f"https://relay.example.test/f/tok/{q['filename'][0]}",
            "filename": q["filename"][0],
            "mime_type": self.headers.get("Content-Type"),
            "size_bytes": len(body),
            "sha256": "x",
            "expires_in_seconds": 3600,
            "max_downloads": 1,
        }).encode()
        self.send_response(201)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(antwort)))
        self.end_headers()
        self.wfile.write(antwort)

    def do_GET(self):
        eintrag = FakeRelay.downloads.get(urlsplit(self.path).path)
        if eintrag is None:
            self.send_response(410)
            self.end_headers()
            return
        status, headers, body = eintrag
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        if "Content-Length" not in headers and status == 200 and not headers.get("_ohne_laenge"):
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def fake_relay(monkeypatch):
    FakeRelay.abgelegt = []
    FakeRelay.downloads = {}
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeRelay)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    monkeypatch.setenv("RELAY_INTERN_URL", url)
    monkeypatch.setenv("RELAY_PUBLIC_HOST", "relay.example.test")
    monkeypatch.setenv("RELAY_INTERN_TOKEN", TOKEN)
    monkeypatch.delenv("WHATSAPP_MEDIA_MAX_MB", raising=False)
    yield FakeRelay
    server.shutdown()
    server.server_close()


# ----------------------------------------------------------------------
# URL-Prüfung, SSRF, Umschreibung
# ----------------------------------------------------------------------

def _dns(monkeypatch, adressen):
    def fake_getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET6 if ":" in a else socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port))
                for a in adressen]
    monkeypatch.setattr(relay.socket, "getaddrinfo", fake_getaddrinfo)


def test_relay_host_wird_auf_intern_umgeschrieben(monkeypatch):
    monkeypatch.setenv("RELAY_PUBLIC_HOST", "relay.bay-ram.de")
    monkeypatch.setenv("RELAY_INTERN_URL", "http://file-relay:8000/")
    assert relay.ziel_url("https://relay.bay-ram.de/f/abc/Rechnung.pdf?x=1") == \
        "http://file-relay:8000/f/abc/Rechnung.pdf?x=1"
    # auch Großschreibung und http
    assert relay.ziel_url("http://RELAY.bay-ram.de/f/abc/a.jpg") == "http://file-relay:8000/f/abc/a.jpg"


def test_standardwerte(monkeypatch):
    monkeypatch.delenv("RELAY_PUBLIC_HOST", raising=False)
    monkeypatch.delenv("RELAY_INTERN_URL", raising=False)
    assert relay.relay_public_host() == "relay.bay-ram.de"
    assert relay.relay_intern_url() == "http://file-relay:8000"


@pytest.mark.parametrize("url", [
    "http://example.com/a.pdf",
    "ftp://example.com/a.pdf",
    "file:///etc/passwd",
    "https://user:pw@example.com/a.pdf",
    "https:///a.pdf",
])
def test_nur_https_ohne_zugangsdaten(monkeypatch, url):
    _dns(monkeypatch, ["93.184.216.34"])
    with pytest.raises(relay.RelayError):
        relay.ziel_url(url)


@pytest.mark.parametrize("adresse", [
    "127.0.0.1", "10.0.0.5", "172.17.0.2", "192.168.1.10", "169.254.169.254",
    "100.64.0.1", "0.0.0.0", "::1", "fd00::1", "fe80::1", "::ffff:127.0.0.1", "224.0.0.1",
])
def test_private_adressen_abgelehnt(monkeypatch, adresse):
    _dns(monkeypatch, [adresse])
    with pytest.raises(relay.RelayError, match="interne Adresse"):
        relay.ziel_url("https://evil.example/a.pdf")


def test_eine_private_unter_mehreren_reicht_zur_ablehnung(monkeypatch):
    _dns(monkeypatch, ["93.184.216.34", "10.1.2.3"])
    with pytest.raises(relay.RelayError):
        relay.ziel_url("https://evil.example/a.pdf")


def test_oeffentliche_adresse_erlaubt(monkeypatch):
    _dns(monkeypatch, ["93.184.216.34"])
    assert relay.ziel_url("https://example.com/a.pdf") == "https://example.com/a.pdf"


def test_ip_literal_privat_abgelehnt():
    with pytest.raises(relay.RelayError):
        relay.ziel_url("https://127.0.0.1/a.pdf")


def test_weiterleitung_auf_interne_adresse_abgelehnt(fake_relay, monkeypatch):
    # Relay-Link leitet auf http://127.0.0.1 um → nicht https, abgelehnt
    fake_relay.downloads["/f/t/weiter"] = (302, {"Location": "http://127.0.0.1:1/geheim"}, b"")
    with pytest.raises(relay.RelayError, match="https"):
        relay.abholen("https://relay.example.test/f/t/weiter", "/nicht/benutzt")


# ----------------------------------------------------------------------
# Dateiname und Endung
# ----------------------------------------------------------------------

@pytest.mark.parametrize("cd,url,ct,erwartet", [
    ("attachment; filename=\"alt.pdf\"; filename*=UTF-8''Rechnung%20M%C3%A4rz.pdf",
     "https://x/f/t/egal", "", "Rechnung März.pdf"),
    ('attachment; filename="Foto 1.jpg"', "https://x/f/t/egal", "", "Foto 1.jpg"),
    ("attachment; filename=plan.png", "https://x/f/t/egal", "", "plan.png"),
    ("", "https://x/f/t/Angebot%202026.pdf", "application/pdf", "Angebot 2026.pdf"),
    ("", "https://x/f/t/bild", "image/jpeg", "bild.jpg"),
    ("", "https://x/f/t/video", "video/mp4; charset=binary", "video.mp4"),
    ("", "https://x/", "image/png", "datei.png"),
    ("", "https://x/f/t/ohne", "application/octet-stream", "ohne"),
    ('attachment; filename="../../etc/passwd"', "https://x/a", "", "passwd"),
    ("attachment; filename*=UTF-8''..%2F..%2Fboese.jpg", "https://x/a", "", "boese.jpg"),
])
def test_dateiname(cd, url, ct, erwartet):
    assert relay.dateiname(url, cd, ct) == erwartet


# ----------------------------------------------------------------------
# Abholen gegen Fake-Relay
# ----------------------------------------------------------------------

def test_abholen_relay_link(fake_relay, tmp_path):
    inhalt = b"\xff\xd8\xff" + b"x" * 1000
    fake_relay.downloads["/f/tok/abc"] = (
        200,
        {"Content-Type": "image/jpeg", "Content-Disposition": "attachment; filename*=UTF-8''Foto%20Baustelle"},
        inhalt,
    )
    pfad, mime, groesse = relay.abholen("https://relay.example.test/f/tok/abc", str(tmp_path))
    assert os.path.basename(pfad) == "Foto Baustelle.jpg"
    assert mime == "image/jpeg"
    assert groesse == len(inhalt)
    with open(pfad, "rb") as f:
        assert f.read() == inhalt
    assert os.path.dirname(os.path.dirname(pfad)) == str(tmp_path)
    relay.aufraeumen(pfad)
    assert not os.path.exists(os.path.dirname(pfad))
    assert os.listdir(tmp_path) == []


def test_abholen_limit_content_length(fake_relay, tmp_path, monkeypatch):
    monkeypatch.setenv("WHATSAPP_MEDIA_MAX_MB", "0.001")  # ≈ 1048 Bytes
    fake_relay.downloads["/f/t/gross.pdf"] = (200, {"Content-Type": "application/pdf"}, b"x" * 5000)
    with pytest.raises(relay.RelayError, match="zu groß"):
        relay.abholen("https://relay.example.test/f/t/gross.pdf", str(tmp_path))
    assert os.listdir(tmp_path) == []


def test_abholen_limit_beim_streamen(fake_relay, tmp_path, monkeypatch):
    monkeypatch.setenv("WHATSAPP_MEDIA_MAX_MB", "0.001")
    # Server ohne Content-Length (Verbindung schließt danach)
    fake_relay.downloads["/f/t/strom.pdf"] = (
        200, {"Content-Type": "application/pdf", "Connection": "close", "_ohne_laenge": "1"}, b"x" * 5000)
    with pytest.raises(relay.RelayError, match="zu groß"):
        relay.abholen("https://relay.example.test/f/t/strom.pdf", str(tmp_path))
    # Unterverzeichnis darf leer bleiben/fehlen, Datei nicht
    for wurzel, _dirs, dateien in os.walk(tmp_path):
        assert dateien == []


def test_abholen_abgelaufen(fake_relay, tmp_path):
    with pytest.raises(relay.RelayError, match="HTTP 410"):
        relay.abholen("https://relay.example.test/f/t/weg.pdf", str(tmp_path))


def test_max_bytes_standard(monkeypatch):
    monkeypatch.delenv("WHATSAPP_MEDIA_MAX_MB", raising=False)
    assert relay.max_bytes() == 100 * 1024 * 1024
    monkeypatch.setenv("WHATSAPP_MEDIA_MAX_MB", "quatsch")
    assert relay.max_bytes() == 100 * 1024 * 1024


# ----------------------------------------------------------------------
# Ablegen gegen Fake-Relay
# ----------------------------------------------------------------------

def test_ablegen(fake_relay, tmp_path):
    datei = tmp_path / "Rechnung.pdf"
    datei.write_bytes(b"%PDF-1.4 test")
    antwort = relay.ablegen(str(datei))
    assert antwort["download_url"].endswith("/Rechnung.pdf")
    assert antwort["size_bytes"] == 13
    eintrag = fake_relay.abgelegt[0]
    assert eintrag["quelle"] == "whatsapp-mcp"
    assert eintrag["filename"] == "Rechnung.pdf"
    assert eintrag["content_type"] == "application/pdf"
    assert eintrag["body"] == b"%PDF-1.4 test"


def test_ablegen_ohne_token(fake_relay, tmp_path, monkeypatch):
    monkeypatch.delenv("RELAY_INTERN_TOKEN", raising=False)
    monkeypatch.delenv("RELAY_INTERN_TOKEN_FILE", raising=False)
    datei = tmp_path / "a.jpg"
    datei.write_bytes(b"x")
    with pytest.raises(relay.RelayError, match="RELAY_INTERN_TOKEN"):
        relay.ablegen(str(datei))
    assert fake_relay.abgelegt == []


def test_ablegen_token_aus_datei(fake_relay, tmp_path, monkeypatch):
    monkeypatch.delenv("RELAY_INTERN_TOKEN", raising=False)
    tokendatei = tmp_path / "token"
    tokendatei.write_text(TOKEN + "\n")
    monkeypatch.setenv("RELAY_INTERN_TOKEN_FILE", str(tokendatei))
    datei = tmp_path / "a.jpg"
    datei.write_bytes(b"x")
    assert relay.ablegen(str(datei))["filename"] == "a.jpg"


def test_ablegen_falsches_token(fake_relay, tmp_path, monkeypatch):
    monkeypatch.setenv("RELAY_INTERN_TOKEN", "falsch")
    datei = tmp_path / "a.jpg"
    datei.write_bytes(b"x")
    with pytest.raises(relay.RelayError, match="401"):
        relay.ablegen(str(datei))


def test_ablegen_typ_abgelehnt(fake_relay, tmp_path):
    datei = tmp_path / "a.exe"
    datei.write_bytes(b"MZ")
    with pytest.raises(relay.RelayError, match="415"):
        relay.ablegen(str(datei))


def test_ablegen_datei_fehlt(fake_relay, tmp_path):
    with pytest.raises(relay.RelayError, match="nicht lesbar"):
        relay.ablegen(str(tmp_path / "fehlt.jpg"))
