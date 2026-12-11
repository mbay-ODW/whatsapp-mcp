"""Tests der Bildbeschreibung (Claude-API und Bridge gemockt)."""

import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from PIL import Image as PILImage

import describe
import main
import whatsapp

ECHTER_CLIENT = describe._anthropic_client


def _antwort(text="Rechnung der Firma Muster, 1.234,56 €", stop_reason="end_turn",
             model="claude-opus-5-5"):
    return SimpleNamespace(
        stop_reason=stop_reason,
        model=model,
        content=[SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=text)],
    )


class FakeMessages:
    def __init__(self, antworten):
        self.antworten = list(antworten)
        self.aufrufe = []

    def create(self, **params):
        self.aufrufe.append(params)
        antwort = self.antworten.pop(0)
        if isinstance(antwort, Exception):
            raise antwort
        return antwort


@pytest.fixture
def umgebung(tmp_path, monkeypatch):
    db = tmp_path / "messages.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE messages (id TEXT, chat_jid TEXT, sender TEXT, content TEXT, timestamp TIMESTAMP, "
        "is_from_me BOOLEAN, media_type TEXT, filename TEXT, file_length INTEGER, "
        "PRIMARY KEY (id, chat_jid))"
    )
    conn.execute("CREATE TABLE chats (jid TEXT PRIMARY KEY, name TEXT, last_message_time TIMESTAMP)")
    jetzt = datetime.now(timezone.utc)
    alt = jetzt - timedelta(days=10)
    zeilen = [
        ("i1", "1@lid", "1", "Rechnung Heizung", jetzt.isoformat(), 0, "image", "image_1.jpg", 10),
        ("i2", "status@broadcast", "2", "", jetzt.isoformat(), 0, "image", "image_2.jpg", 10),
        ("i3", "1@lid", "1", "", alt.isoformat(), 0, "image", "image_3.jpg", 10),
        ("a1", "1@lid", "1", "", jetzt.isoformat(), 0, "audio", "audio_1.ogg", 10),
    ]
    conn.executemany("INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", zeilen)
    conn.execute("INSERT INTO chats VALUES ('1@lid', 'Test', ?)", (jetzt.isoformat(),))
    conn.commit()
    conn.close()

    monkeypatch.setattr(whatsapp, "MESSAGES_DB_PATH", str(db))
    monkeypatch.delenv("WHATSAPP_DESCRIPTIONS_DB_PATH", raising=False)
    monkeypatch.delenv("DESCRIBE_MODEL", raising=False)
    monkeypatch.delenv("DESCRIBE_EFFORT", raising=False)
    monkeypatch.delenv("DESCRIBE_AUTO_SKIP_STATUS", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")

    foto = tmp_path / "image_1.jpg"
    PILImage.new("RGB", (3000, 2000), (200, 100, 50)).save(foto, "JPEG")
    aufrufe = {"download": 0}

    def download(message_id, chat_jid):
        aufrufe["download"] += 1
        return str(foto), None

    fake = FakeMessages([_antwort()])
    client = SimpleNamespace(beta=SimpleNamespace(messages=fake))
    monkeypatch.setattr(describe, "_anthropic_client", lambda: client)
    monkeypatch.setattr(describe, "_laufend", set())
    return SimpleNamespace(db=db, download=download, aufrufe=aufrufe, fake=fake, tmp=tmp_path)


def test_beschreibt_und_speichert(umgebung):
    erg = describe.describe_message("i1", "1@lid", umgebung.download, caption="Rechnung Heizung")
    assert erg["status"] == "done"
    assert erg["cached"] is False
    assert "Muster" in erg["description"]

    params = umgebung.fake.aufrufe[0]
    assert params["model"] == "claude-opus-5-5"
    assert params["fallbacks"] == "default"
    assert "server-side-fallback-2026-07-01" in params["betas"]
    assert "output_config" not in params
    inhalt = params["messages"][0]["content"]
    assert inhalt[0]["type"] == "image"
    assert inhalt[0]["source"]["media_type"] == "image/jpeg"
    assert "Rechnung Heizung" in inhalt[1]["text"]

    # Bild wurde verkleinert verschickt
    import base64
    import io
    gesendet = PILImage.open(io.BytesIO(base64.b64decode(inhalt[0]["source"]["data"])))
    assert max(gesendet.size) <= 1568

    gespeichert = describe.get_description("i1", "1@lid")
    assert gespeichert["status"] == "done"
    assert gespeichert["attempts"] == 1
    assert (umgebung.tmp / "descriptions.db").exists()


def test_zweiter_aufruf_aus_ablage(umgebung):
    describe.describe_message("i1", "1@lid", umgebung.download)
    erg = describe.describe_message("i1", "1@lid", umgebung.download)
    assert erg["status"] == "done"
    assert erg["cached"] is True
    assert umgebung.aufrufe["download"] == 1
    assert len(umgebung.fake.aufrufe) == 1


def test_force_beschreibt_neu(umgebung):
    umgebung.fake.antworten.append(_antwort("Neue Beschreibung"))
    describe.describe_message("i1", "1@lid", umgebung.download)
    erg = describe.describe_message("i1", "1@lid", umgebung.download, force=True)
    assert erg["description"] == "Neue Beschreibung"
    assert describe.get_description("i1", "1@lid")["attempts"] == 2


def test_effort_und_modell_aus_umgebung(umgebung, monkeypatch):
    monkeypatch.setenv("DESCRIBE_MODEL", "claude-sonnet-5-5")
    monkeypatch.setenv("DESCRIBE_EFFORT", "low")
    describe.describe_message("i1", "1@lid", umgebung.download)
    params = umgebung.fake.aufrufe[0]
    assert params["model"] == "claude-sonnet-5-5"
    assert params["output_config"] == {"effort": "low"}


def test_message_to_dict_haengt_beschreibung_an(umgebung):
    nachrichten = whatsapp.list_messages(chat_jid="1@lid", include_context=False)
    foto = next(m for m in nachrichten if m["id"] == "i1")
    assert foto["description"] is None
    assert "description" not in next(m for m in nachrichten if m["id"] == "a1")

    describe.describe_message("i1", "1@lid", umgebung.download)
    nachrichten = whatsapp.list_messages(chat_jid="1@lid", include_context=False)
    foto = next(m for m in nachrichten if m["id"] == "i1")
    assert "Muster" in foto["description"]


def test_ablehnung_wird_als_fehler_gespeichert(umgebung):
    umgebung.fake.antworten[:] = [_antwort("", stop_reason="refusal")]
    erg = describe.describe_message("i1", "1@lid", umgebung.download)
    assert erg["status"] == "error"
    assert "abgelehnt" in erg["error"]
    assert describe.get_description("i1", "1@lid")["status"] == "error"
    assert describe.description_text("i1", "1@lid") is None


def test_api_fehler_wird_gespeichert(umgebung, monkeypatch):
    def kaputt(jpeg, caption=None):
        raise describe.DescribeError("Claude-API nicht erreichbar: weg")

    monkeypatch.setattr(describe, "ask_claude", kaputt)
    erg = describe.describe_message("i1", "1@lid", umgebung.download)
    assert erg == {"status": "error", "error": "Claude-API nicht erreichbar: weg"}
    assert describe.get_description("i1", "1@lid")["attempts"] == 1


def test_download_fehler(umgebung):
    erg = describe.describe_message("i1", "1@lid", lambda m, c: (None, "Medium abgelaufen"))
    assert erg["status"] == "error"
    assert erg["error"] == "Download: Medium abgelaufen"
    assert describe.get_description("i1", "1@lid")["status"] == "error"
    assert umgebung.fake.aufrufe == []


def test_bridge_nicht_erreichbar_zaehlt_nicht(umgebung):
    erg = describe.describe_message(
        "i1", "1@lid", lambda m, c: (None, "Bridge nicht erreichbar: Connection refused")
    )
    assert erg["status"] == "error"
    assert describe.get_description("i1", "1@lid") is None


def test_kaputte_bilddatei(umgebung):
    kaputt = umgebung.tmp / "kaputt.jpg"
    kaputt.write_bytes(b"kein bild")
    erg = describe.describe_message("i1", "1@lid", lambda m, c: (str(kaputt), None))
    assert erg["status"] == "error"
    assert erg["error"].startswith("Bild:")
    assert umgebung.fake.aufrufe == []


def test_ohne_api_key(umgebung, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    monkeypatch.setattr(describe, "_anthropic_client", ECHTER_CLIENT)
    erg = describe.describe_message("i1", "1@lid", umgebung.download)
    assert erg["status"] == "error"
    assert "ANTHROPIC_API_KEY" in erg["error"]
    assert umgebung.aufrufe["download"] == 0
    assert describe.get_description("i1", "1@lid") is None


def test_auto_waehlt_neue_fotos_ohne_status(umgebung):
    offen = describe.pending_image_messages(max_age_hours=72, max_attempts=3)
    assert offen == [("i1", "1@lid", "Rechnung Heizung")]


def test_auto_mit_status(umgebung, monkeypatch):
    monkeypatch.setenv("DESCRIBE_AUTO_SKIP_STATUS", "false")
    ids = {m for m, _, _ in describe.pending_image_messages(max_age_hours=72, max_attempts=3)}
    assert ids == {"i1", "i2"}


def test_auto_durchlauf_und_max_versuche(umgebung, monkeypatch):
    assert describe.run_auto_once(umgebung.download) == 1
    assert describe.pending_image_messages(72, 3) == []

    # Fehlgeschlagene Fotos werden nach max_attempts nicht mehr versucht
    monkeypatch.setattr(describe, "ask_claude", lambda j, c=None: (_ for _ in ()).throw(
        describe.DescribeError("kaputt")))
    describe.describe_message("i1", "1@lid", umgebung.download, force=True)
    # 'done' wurde durch 'error' ersetzt, 2 Versuche: mit Grenze 3 noch offen, mit 2 nicht mehr
    assert describe.pending_image_messages(72, 3) == [("i1", "1@lid", "Rechnung Heizung")]
    assert describe.pending_image_messages(72, 2) == []


def test_worker_startet_nur_mit_schalter_und_key(umgebung, monkeypatch):
    monkeypatch.setattr(describe, "_auto_thread", None)
    monkeypatch.delenv("DESCRIBE_AUTO", raising=False)
    assert describe.start_auto_worker(umgebung.download) is False
    monkeypatch.setenv("DESCRIBE_AUTO", "true")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    assert describe.start_auto_worker(umgebung.download) is False


def test_tool_describe_image(umgebung, monkeypatch):
    monkeypatch.setattr(main, "whatsapp_download_media_detail", umgebung.download)
    erg = main.describe_image("i1", "1@lid")
    assert erg["status"] == "done"
    assert "Rechnung Heizung" in umgebung.fake.aufrufe[0]["messages"][0]["content"][1]["text"]


def test_tool_describe_image_kein_foto(umgebung):
    erg = main.describe_image("a1", "1@lid")
    assert erg["status"] == "error"
    assert "kein Foto" in erg["error"]


def test_tool_describe_image_unbekannt(umgebung):
    erg = main.describe_image("gibtsnicht", "1@lid")
    assert erg["status"] == "error"
    assert "nicht gefunden" in erg["error"]
