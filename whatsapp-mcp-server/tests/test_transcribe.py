"""Tests der Whisper-Anbindung (whisper-service und Bridge gemockt)."""

import sqlite3
from datetime import datetime, timezone

import pytest

import main
import transcribe
import whatsapp


class Antwort:
    def __init__(self, status_code, daten):
        self.status_code = status_code
        self._daten = daten
        self.text = str(daten)

    def json(self):
        return self._daten


@pytest.fixture
def umgebung(tmp_path, monkeypatch):
    db = tmp_path / "messages.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE messages (id TEXT, chat_jid TEXT, sender TEXT, content TEXT, timestamp TIMESTAMP, "
        "is_from_me BOOLEAN, media_type TEXT, filename TEXT, PRIMARY KEY (id, chat_jid))"
    )
    conn.execute("CREATE TABLE chats (jid TEXT PRIMARY KEY, name TEXT, last_message_time TIMESTAMP)")
    jetzt = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "INSERT INTO messages VALUES ('a1', '1@lid', '1', '', ?, 0, 'audio', 'audio_1.ogg')", (jetzt,)
    )
    conn.execute(
        "INSERT INTO messages VALUES ('t1', '1@lid', '1', 'hallo', ?, 0, '', '')", (jetzt,)
    )
    conn.execute("INSERT INTO chats VALUES ('1@lid', 'Test', ?)", (jetzt,))
    conn.commit()
    conn.close()

    monkeypatch.setattr(whatsapp, "MESSAGES_DB_PATH", str(db))
    monkeypatch.delenv("WHATSAPP_TRANSCRIPTS_DB_PATH", raising=False)
    monkeypatch.setenv("WHISPER_URL", "http://whisper.test:5000")
    monkeypatch.setenv("WHISPER_BEARER", "geheim")
    monkeypatch.setattr(transcribe, "POLL_INTERVAL", 0)

    audio = tmp_path / "audio_1.ogg"
    audio.write_bytes(b"OggS")
    aufrufe = {"post": [], "get": 0, "download": 0}

    def download(message_id, chat_jid):
        aufrufe["download"] += 1
        return str(audio), None

    def fake_post(url, headers=None, files=None, data=None, timeout=None):
        aufrufe["post"].append({"url": url, "headers": headers, "data": data, "name": files["file"][0]})
        return Antwort(202, {"job_id": "job-1", "status": "queued"})

    def fake_get(url, headers=None, timeout=None):
        aufrufe["get"] += 1
        if aufrufe["get"] < 2:
            return Antwort(200, {"status": "processing", "progress": 40})
        return Antwort(200, {"status": "done", "full_text": " Bin gleich da. ", "language": "de",
                             "duration": 3.2, "model": "large-v3"})

    monkeypatch.setattr(transcribe.requests, "post", fake_post)
    monkeypatch.setattr(transcribe.requests, "get", fake_get)
    return {"download": download, "aufrufe": aufrufe, "tmp": tmp_path}


def test_transkript_wird_erzeugt_und_gespeichert(umgebung):
    r = transcribe.transcribe_message("a1", "1@lid", umgebung["download"])
    assert r["status"] == "done"
    assert r["transcript"] == "Bin gleich da."
    assert r["cached"] is False
    post = umgebung["aufrufe"]["post"][0]
    assert post["url"] == "http://whisper.test:5000/api/transcribe"
    assert post["headers"]["Authorization"] == "Bearer geheim"
    assert post["name"] == "audio_1.ogg"
    assert (umgebung["tmp"] / "transcripts.db").exists()

    # zweiter Aufruf kommt aus der Ablage, ohne Download und ohne Whisper
    r2 = transcribe.transcribe_message("a1", "1@lid", umgebung["download"])
    assert r2["cached"] is True and r2["transcript"] == "Bin gleich da."
    assert umgebung["aufrufe"]["download"] == 1
    assert len(umgebung["aufrufe"]["post"]) == 1


def test_list_messages_zeigt_transkript(umgebung):
    vorher = {m["id"]: m for m in whatsapp.list_messages(include_context=False)}
    assert vorher["a1"]["transcript"] is None
    assert "transcript" not in vorher["t1"]

    transcribe.transcribe_message("a1", "1@lid", umgebung["download"])
    nachher = {m["id"]: m for m in whatsapp.list_messages(include_context=False)}
    assert nachher["a1"]["transcript"] == "Bin gleich da."


def test_pending_bei_zeitablauf(umgebung, monkeypatch):
    monkeypatch.setattr(transcribe.requests, "get",
                        lambda *a, **k: Antwort(200, {"status": "processing", "progress": 10}))
    r = transcribe.transcribe_message("a1", "1@lid", umgebung["download"], timeout=0)
    assert r["status"] == "pending" and r["job_id"] == "job-1"

    # nächster Aufruf reicht nicht neu ein, sondern fragt denselben Job ab
    monkeypatch.setattr(transcribe.requests, "get",
                        lambda *a, **k: Antwort(200, {"status": "done", "full_text": "fertig"}))
    r2 = transcribe.transcribe_message("a1", "1@lid", umgebung["download"])
    assert r2["status"] == "done" and r2["transcript"] == "fertig"
    assert len(umgebung["aufrufe"]["post"]) == 1
    assert umgebung["aufrufe"]["download"] == 1


def test_download_fehler_wird_gemeldet(umgebung):
    r = transcribe.transcribe_message("a1", "1@lid", lambda m, c: (None, "download failed with status code 403"))
    assert r["status"] == "error"
    assert "403" in r["error"]
    assert transcribe.get_transcript("a1", "1@lid")["attempts"] == 1


def test_ohne_token(umgebung, monkeypatch):
    monkeypatch.delenv("WHISPER_BEARER")
    r = transcribe.transcribe_message("a1", "1@lid", umgebung["download"])
    assert r["status"] == "error" and "WHISPER_BEARER" in r["error"]


def test_automatik_verarbeitet_offene_und_gibt_nach_fehlversuchen_auf(umgebung, monkeypatch):
    monkeypatch.setenv("WHISPER_AUTO_MAX_ATTEMPTS", "2")
    kaputt = lambda m, c: (None, "403")  # noqa: E731
    assert transcribe.run_auto_once(kaputt) == 0
    assert transcribe.run_auto_once(kaputt) == 0
    # nach zwei Fehlversuchen keine Kandidaten mehr
    assert transcribe.pending_audio_messages(72, 2) == []

    monkeypatch.setenv("WHISPER_AUTO_MAX_ATTEMPTS", "3")
    assert transcribe.run_auto_once(umgebung["download"]) == 1
    assert transcribe.pending_audio_messages(72, 3) == []


def test_tool_transcribe_audio(umgebung, monkeypatch):
    monkeypatch.setattr(main, "whatsapp_download_media_detail", umgebung["download"])
    r = main.transcribe_audio("a1", "1@lid", initial_prompt="Wärmepumpe")
    assert r["status"] == "done"
    assert umgebung["aufrufe"]["post"][0]["data"]["initial_prompt"] == "Wärmepumpe"


def test_download_media_meldet_bridge_fehler(monkeypatch):
    monkeypatch.setattr(
        whatsapp.requests, "post",
        lambda *a, **k: Antwort(500, {"success": False, "message": "Failed to download media: status code 403"}),
    )
    pfad, fehler = whatsapp.download_media_detail("m1", "1@lid")
    assert pfad is None and "403" in fehler
    r = main.download_media("m1", "1@lid")
    assert r["success"] is False and "403" in r["message"]


def test_bridge_nicht_erreichbar_zaehlt_nicht(umgebung):
    r = transcribe.transcribe_message(
        "a1", "1@lid", lambda m, c: (None, "Bridge nicht erreichbar: Connection refused"))
    assert r["status"] == "error"
    assert transcribe.get_transcript("a1", "1@lid") is None
    assert transcribe.pending_audio_messages(72, 1) == [("a1", "1@lid")]
