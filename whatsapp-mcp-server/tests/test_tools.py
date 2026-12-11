"""Tests der MCP-Tools download_media und send_file (Bridge gemockt)."""

import os

import pytest

import main
import whatsapp
from test_relay import fake_relay, TOKEN  # noqa: F401  (Fixture)


def test_download_media_mit_link(fake_relay, tmp_path, monkeypatch):  # noqa: F811
    datei = tmp_path / "IMG-1.jpg"
    datei.write_bytes(b"\xff\xd8\xff bild")
    monkeypatch.setattr(main, "whatsapp_download_media_detail", lambda m, c: (str(datei), None))
    r = main.download_media("m1", "123@s.whatsapp.net")
    assert r["success"] is True
    assert r["file_path"] == str(datei)
    assert r["download_url"].endswith("/IMG-1.jpg")
    assert r["expires_in_seconds"] == 3600
    assert r["mime_type"] == "image/jpeg"
    assert r["size"] == len(b"\xff\xd8\xff bild")
    assert "post_document" in r["hinweis"] and "upload_from_url" in r["hinweis"]
    assert fake_relay.abgelegt[0]["quelle"] == "whatsapp-mcp"


def test_download_media_ohne_link(fake_relay, tmp_path, monkeypatch):  # noqa: F811
    datei = tmp_path / "IMG-1.jpg"
    datei.write_bytes(b"x")
    monkeypatch.setattr(main, "whatsapp_download_media_detail", lambda m, c: (str(datei), None))
    r = main.download_media("m1", "123@s.whatsapp.net", as_link=False)
    assert r == {"success": True, "message": "Media downloaded successfully", "file_path": str(datei)}
    assert fake_relay.abgelegt == []


def test_download_media_ohne_token(fake_relay, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.delenv("RELAY_INTERN_TOKEN")
    datei = tmp_path / "IMG-1.jpg"
    datei.write_bytes(b"x")
    monkeypatch.setattr(main, "whatsapp_download_media_detail", lambda m, c: (str(datei), None))
    r = main.download_media("m1", "123@s.whatsapp.net")
    assert r["success"] is True and r["file_path"] == str(datei)
    assert "download_url" not in r
    assert "RELAY_INTERN_TOKEN" in r["link_error"]


def test_send_file_media_url(fake_relay, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(whatsapp, "MEDIA_TMP_DIR", str(tmp_path))
    fake_relay.downloads["/f/tok/x"] = (
        200, {"Content-Type": "application/pdf", "Content-Disposition": 'attachment; filename="Plan.pdf"'}, b"%PDF")
    gesendet = {}

    class Antwort:
        status_code = 200

        def json(self):
            return {"success": True, "message": "Message sent"}

    def fake_post(url, json=None, **kw):
        pfad = json["media_path"]
        gesendet["pfad"] = pfad
        with open(pfad, "rb") as f:
            gesendet["inhalt"] = f.read()
        return Antwort()

    monkeypatch.setattr(whatsapp.requests, "post", fake_post)
    r = main.send_file("4912345", media_url="https://relay.example.test/f/tok/x")
    assert r["success"] is True, r
    assert os.path.basename(gesendet["pfad"]) == "Plan.pdf"
    assert gesendet["inhalt"] == b"%PDF"
    assert not os.path.exists(gesendet["pfad"])
    assert os.listdir(tmp_path) == []


def test_send_file_beide_parameter():
    r = main.send_file("4912345", media_path="/a.jpg", media_url="https://x/a.jpg")
    assert r["success"] is False


def test_send_file_ssrf(tmp_path, monkeypatch):
    monkeypatch.setattr(whatsapp, "MEDIA_TMP_DIR", str(tmp_path))
    r = main.send_file("4912345", media_url="https://127.0.0.1/a.jpg")
    assert r["success"] is False and "interne Adresse" in r["message"]
