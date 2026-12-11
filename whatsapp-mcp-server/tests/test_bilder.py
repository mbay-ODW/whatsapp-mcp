"""Tests für get_image und contact_sheet (echte SQLite-DB im Bridge-Schema, Bridge gemockt)."""

import io
import sqlite3

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.utilities.types import Image
from PIL import Image as PILImage

import bilder
import main
import whatsapp

CHAT = "4915100000000@s.whatsapp.net"


def _jpeg(pfad, groesse=(4000, 3000), farbe=(200, 30, 30), orientation=None):
    bild = PILImage.new("RGB", groesse, farbe)
    exif = PILImage.Exif()
    exif[306] = "2026:11:16 12:09:42"
    if orientation:
        exif[274] = orientation
    bild.save(pfad, "JPEG", exif=exif.tobytes())
    return str(pfad)


@pytest.fixture
def db(tmp_path, monkeypatch):
    pfad = tmp_path / "messages.db"
    conn = sqlite3.connect(pfad)
    conn.executescript(
        """
        CREATE TABLE chats (jid TEXT PRIMARY KEY, name TEXT, last_message_time TIMESTAMP);
        CREATE TABLE messages (id TEXT, chat_jid TEXT, sender TEXT, content TEXT, timestamp TIMESTAMP,
            is_from_me BOOLEAN, media_type TEXT, filename TEXT, url TEXT, media_key BLOB,
            file_sha256 BLOB, file_enc_sha256 BLOB, file_length INTEGER, PRIMARY KEY (id, chat_jid));
        """
    )
    conn.execute("INSERT INTO chats VALUES (?, ?, ?)", (CHAT, "Kunde Müller", "2026-12-01 10:00:00"))
    zeilen = [
        ("t1", CHAT, "4915100000000", "Hallo", "2026-12-01 09:00:00+01:00", 0, None, None),
        ("b1", CHAT, "4915100000000", "Typenschild", "2026-12-01 10:00:00+01:00", 0, "image", "image_1.jpg"),
        ("v1", CHAT, "4915100000000", "", "2026-12-01 10:01:00+01:00", 0, "video", "video_1.mp4"),
        ("d1", CHAT, "4915100000000", "", "2026-12-01 10:02:00+01:00", 0, "document", "Scan.HEIC"),
        ("d2", CHAT, "4915100000000", "", "2026-12-01 10:03:00+01:00", 0, "document", "Angebot.pdf"),
        ("b2", CHAT, "", "Keller", "2026-12-02 10:00:00+01:00", 1, "image", "image_2.jpg"),
    ]
    for z in zeilen:
        conn.execute(
            "INSERT INTO messages (id, chat_jid, sender, content, timestamp, is_from_me, media_type, filename)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)", z)
    conn.commit()
    conn.close()
    monkeypatch.setattr(whatsapp, "MESSAGES_DB_PATH", str(pfad))
    return pfad


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    dateien = {}

    def fake_download(message_id, chat_jid):
        return dateien.get(message_id)

    monkeypatch.setattr(main, "whatsapp_download_media", fake_download)
    return dateien


def _bild_aus(antwort):
    text, bild = antwort
    assert isinstance(text, str) and isinstance(bild, Image)
    assert bild._mime_type == "image/jpeg"
    return text, PILImage.open(io.BytesIO(bild.data))


def test_get_image_verkleinert(db, bridge, tmp_path):
    bridge["b1"] = _jpeg(tmp_path / "b1.jpg")
    text, bild = _bild_aus(main.get_image("b1", CHAT))
    assert bild.size == (1600, 1200)
    assert "Original 4000×3000 px, geliefert 1600×1200 px" in text
    assert "Aufnahme (EXIF): 2026-11-16 12:09:42" in text
    assert "Bildunterschrift: Typenschild" in text
    assert "Datei: b1.jpg" in text


def test_get_image_crop_und_drehen(db, bridge, tmp_path):
    bridge["b1"] = _jpeg(tmp_path / "b1.jpg", groesse=(1000, 500))
    _, bild = _bild_aus(main.get_image("b1", CHAT, max_px=2400, crop=[0, 0, 50, 100]))
    assert bild.size == (500, 500)
    _, bild = _bild_aus(main.get_image("b1", CHAT, max_px=2400, rotate="90"))
    assert bild.size == (500, 1000)


def test_get_image_exif_orientierung(db, bridge, tmp_path):
    # Orientation 6 = Kamera um 90° gedreht: Hochformat nach Auto-Drehung
    bridge["b1"] = _jpeg(tmp_path / "b1.jpg", groesse=(800, 600), orientation=6)
    _, bild = _bild_aus(main.get_image("b1", CHAT, max_px=2400))
    assert bild.size == (600, 800)


def test_get_image_heic_als_dokument(db, bridge, tmp_path):
    pfad = tmp_path / "Scan.heic"
    PILImage.new("RGB", (640, 480), (10, 120, 10)).save(pfad, "HEIF")
    bridge["d1"] = str(pfad)
    _, bild = _bild_aus(main.get_image("d1", CHAT))
    assert bild.size == (640, 480)


def test_get_image_fehler(db, bridge, tmp_path):
    with pytest.raises(ToolError, match="nicht gefunden"):
        main.get_image("gibtsnicht", CHAT)
    with pytest.raises(ToolError, match="kein Foto"):
        main.get_image("v1", CHAT)
    with pytest.raises(ToolError, match="kein Foto"):
        main.get_image("d2", CHAT)
    with pytest.raises(ToolError, match="nicht von WhatsApp geladen"):
        main.get_image("b1", CHAT)
    bridge["b1"] = _jpeg(tmp_path / "b1.jpg", groesse=(300, 300))
    with pytest.raises(ToolError, match="max_px"):
        main.get_image("b1", CHAT, max_px=100)
    with pytest.raises(ToolError, match="crop"):
        main.get_image("b1", CHAT, crop=[50, 0, 10, 100])
    with pytest.raises(ToolError, match="rotate"):
        main.get_image("b1", CHAT, rotate="45")
    kaputt = tmp_path / "kaputt.jpg"
    kaputt.write_bytes(b"kein bild")
    bridge["b1"] = str(kaputt)
    with pytest.raises(ToolError, match="kein lesbares Bild"):
        main.get_image("b1", CHAT)


def test_get_image_antwort_begrenzt(db, bridge, tmp_path):
    # Rauschen lässt sich schlecht komprimieren
    pfad = tmp_path / "rauschen.png"
    PILImage.effect_noise((2400, 2400), 120).convert("RGB").save(pfad)
    bridge["b1"] = str(pfad)
    _, bild = main.get_image("b1", CHAT, max_px=2400)
    assert len(bild.data) <= bilder.MAX_ANTWORT_BYTES


def test_contact_sheet(db, bridge, tmp_path):
    bridge["b1"] = _jpeg(tmp_path / "b1.jpg")
    bridge["d1"] = _jpeg(tmp_path / "d1.jpg", groesse=(600, 800))
    # b2 fehlt: nicht ladbar
    text, bogen = _bild_aus(main.contact_sheet(CHAT))
    assert "Blatt 1 von 1 · Fotos 1–3 von 3" in text
    zeilen = [z for z in text.splitlines() if z.startswith("| ") and "message_id" not in z]
    assert [z.split(" | ")[1] for z in zeilen] == ["b1", "d1", "b2"]
    assert "Kunde Müller" in zeilen[0]
    assert "| Ich |" in zeilen[2] and "(nicht ladbar)" in zeilen[2]
    assert "1 Foto(s) nicht ladbar" in text
    assert bogen.size == (3 * bilder.BOGEN_ZELLE, bilder.BOGEN_ZELLE)


def test_contact_sheet_zeitraum_und_seiten(db, bridge, tmp_path, monkeypatch):
    text, _ = _bild_aus(main.contact_sheet(CHAT, after="2026-12-02"))
    assert "Fotos 1–1 von 1" in text and "| b2 |" in text
    assert main.contact_sheet(CHAT, before="2026-11-01") == ["Keine Fotos in diesem Chat (im gewählten Zeitraum)."]
    with pytest.raises(ToolError, match="Blatt 1 gibt es nicht"):
        main.contact_sheet(CHAT, page=1)
    with pytest.raises(ToolError, match="ISO-8601"):
        main.contact_sheet(CHAT, after="gestern")

    monkeypatch.setattr(bilder, "BOGEN_PRO_BLATT", 2)
    text, _ = _bild_aus(main.contact_sheet(CHAT))
    assert "Blatt 1 von 2" in text and "Weiter mit page=1." in text
    text, _ = _bild_aus(main.contact_sheet(CHAT, page=1))
    assert "Fotos 3–3 von 3" in text and "| 3 | b2 |" in text


@pytest.mark.anyio
async def test_werkzeuge_liefern_bildinhalt(db, bridge, tmp_path):
    bridge["b1"] = _jpeg(tmp_path / "b1.jpg", groesse=(400, 300))
    ergebnis = await main.mcp.call_tool("get_image", {"message_id": "b1", "chat_jid": CHAT})
    inhalte = ergebnis.content if hasattr(ergebnis, "content") else ergebnis
    if isinstance(inhalte, tuple):
        inhalte = inhalte[0]
    typen = [c.type for c in inhalte]
    assert typen == ["text", "image"]
    assert inhalte[1].mime_type == "image/jpeg"
