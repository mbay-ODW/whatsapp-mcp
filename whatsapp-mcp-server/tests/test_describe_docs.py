"""Tests der Dokument-Auswertung (Claude-API und Bridge gemockt)."""

import io
import sqlite3
import zipfile
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from pypdf import PdfReader, PdfWriter

import describe
import main
import whatsapp


def _antwort(text="Art: Angebot Firma Muster, 01.12.2026\nKerndaten: 12.345,00 € brutto"):
    return SimpleNamespace(stop_reason="end_turn", model="claude-opus-5-5",
                           content=[SimpleNamespace(type="text", text=text)])


class FakeMessages:
    def __init__(self):
        self.aufrufe = []

    def create(self, **params):
        self.aufrufe.append(params)
        return _antwort()


def _pdf(pfad, seiten):
    w = PdfWriter()
    for _ in range(seiten):
        w.add_blank_page(width=200, height=200)
    with open(pfad, "wb") as f:
        w.write(f)


def _docx(pfad):
    ns = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    xml = (f'<w:document {ns}><w:body>'
           '<w:p><w:r><w:t>Angebot Nr. A-4711</w:t></w:r></w:p>'
           '<w:p><w:r><w:t>Summe</w:t></w:r><w:r><w:tab/><w:t>12.345,00 €</w:t></w:r></w:p>'
           '</w:body></w:document>')
    with zipfile.ZipFile(pfad, "w") as z:
        z.writestr("word/document.xml", xml)


def _xlsx(pfad):
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    with zipfile.ZipFile(pfad, "w") as z:
        z.writestr("xl/sharedStrings.xml", f'<sst {ns}><si><t>Position</t></si><si><t>Dämmung</t></si></sst>')
        z.writestr("xl/worksheets/sheet1.xml",
                   f'<worksheet {ns}><sheetData>'
                   '<row><c t="s"><v>0</v></c><c><v>42.5</v></c></row>'
                   '<row><c t="s"><v>1</v></c><c t="inlineStr"><is><t>WDVS 16 cm</t></is></c></row>'
                   '</sheetData></worksheet>')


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
    jetzt = datetime.now(timezone.utc).isoformat()
    zeilen = [
        ("d1", "1@lid", "1", "Angebot.pdf", jetzt, 0, "document", "Angebot.pdf", 10),
        ("d2", "1@lid", "1", "", jetzt, 0, "document", "Liste.xlsx", 10),
        ("d3", "1@lid", "1", "", jetzt, 0, "document", "alt.doc", 10),
        ("d4", "1@lid", "1", "", jetzt, 0, "document", "Foto.heic", 10),
        ("i1", "1@lid", "1", "", jetzt, 0, "image", "image.jpg", 10),
        ("a1", "1@lid", "1", "", jetzt, 0, "audio", "a.ogg", 10),
    ]
    conn.executemany("INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", zeilen)
    conn.execute("INSERT INTO chats VALUES ('1@lid', 'Test', ?)", (jetzt,))
    conn.commit()
    conn.close()

    monkeypatch.setattr(whatsapp, "MESSAGES_DB_PATH", str(db))
    for name in ("WHATSAPP_DESCRIPTIONS_DB_PATH", "DESCRIBE_DOCUMENTS", "DESCRIBE_DOC_MAX_PAGES",
                 "DESCRIBE_DOC_MAX_MB", "DESCRIBE_DOC_MAX_CHARS", "DESCRIBE_AUTO_SKIP_STATUS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")

    dateien = {"d1": tmp_path / "Angebot.pdf", "d2": tmp_path / "Liste.xlsx"}
    _pdf(dateien["d1"], 3)
    _xlsx(dateien["d2"])

    def download(message_id, chat_jid):
        return str(dateien[message_id]), None

    fake = FakeMessages()
    client = SimpleNamespace(beta=SimpleNamespace(messages=fake))
    monkeypatch.setattr(describe, "_anthropic_client", lambda: client)
    monkeypatch.setattr(describe, "_laufend", set())
    return SimpleNamespace(download=download, fake=fake, tmp=tmp_path, dateien=dateien)


def test_art():
    assert describe.art("image", None) == "bild"
    assert describe.art("document", "x.PDF") == "pdf"
    assert describe.art("document", "x.docx") == "text"
    assert describe.art("document", "x.heic") == "bild"
    assert describe.art("document", "x.doc") is None
    assert describe.art("audio", "x.pdf") is None


def test_pdf_geht_als_dokument_an_die_api(umgebung):
    erg = describe.describe_message("d1", "1@lid", umgebung.download, caption="Angebot.pdf",
                                    media_type="document", filename="Angebot.pdf")
    assert erg["status"] == "done"
    params = umgebung.fake.aufrufe[0]
    assert params["system"] == describe.DOC_SYSTEM_PROMPT
    block = params["messages"][0]["content"][0]
    assert block["type"] == "document" and block["source"]["media_type"] == "application/pdf"
    assert "Dateiname: Angebot.pdf" in params["messages"][0]["content"][1]["text"]
    # Bildunterschrift = Dateiname wird nicht doppelt genannt
    assert "Text zur Datei" not in params["messages"][0]["content"][1]["text"]
    assert describe.description_text("d1", "1@lid").startswith("Art: Angebot")


def test_langes_pdf_wird_gekuerzt(umgebung, monkeypatch):
    import base64
    _pdf(umgebung.dateien["d1"], 5)
    monkeypatch.setenv("DESCRIBE_DOC_MAX_PAGES", "2")
    erg = describe.describe_message("d1", "1@lid", umgebung.download, media_type="document",
                                    filename="Angebot.pdf")
    assert "ersten 2 von 5 Seiten" in erg["description"]
    daten = base64.b64decode(umgebung.fake.aufrufe[0]["messages"][0]["content"][0]["source"]["data"])
    assert len(PdfReader(io.BytesIO(daten)).pages) == 2


def test_zu_grosse_datei(umgebung, monkeypatch):
    monkeypatch.setenv("DESCRIBE_DOC_MAX_MB", "1")
    with open(umgebung.dateien["d1"], "ab") as f:
        f.write(b"0" * (2 * 1024 * 1024))
    erg = describe.describe_message("d1", "1@lid", umgebung.download, media_type="document",
                                    filename="Angebot.pdf")
    assert erg["status"] == "error" and "zu groß" in erg["error"]
    assert umgebung.fake.aufrufe == []


def test_xlsx_als_text(umgebung):
    erg = describe.describe_message("d2", "1@lid", umgebung.download, media_type="document",
                                    filename="Liste.xlsx")
    assert erg["status"] == "done"
    text = umgebung.fake.aufrufe[0]["messages"][0]["content"][0]["text"]
    assert "Position\t42.5" in text and "Dämmung\tWDVS 16 cm" in text


def test_docx_text(tmp_path):
    pfad = tmp_path / "a.docx"
    _docx(pfad)
    text, hinweis = describe.dokument_text(str(pfad), "a.docx")
    assert text == "Angebot Nr. A-4711\nSumme\t12.345,00 €"
    assert hinweis is None


def test_html_und_kuerzen(tmp_path, monkeypatch):
    pfad = tmp_path / "a.html"
    pfad.write_text("<html><style>x{}</style><p>Hallo &amp; Tschüss</p><p>" + "x" * 3000 + "</p></html>")
    monkeypatch.setenv("DESCRIBE_DOC_MAX_CHARS", "1000")
    text, hinweis = describe.dokument_text(str(pfad), "a.html")
    assert text.startswith("Hallo & Tschüss") and "x{}" not in text
    assert len(text) == 1000 and "ersten 1000" in hinweis


def test_leere_oder_kaputte_datei(tmp_path):
    leer = tmp_path / "leer.txt"
    leer.write_text("   ")
    with pytest.raises(describe.DescribeError, match="keinen auslesbaren Text"):
        describe.dokument_text(str(leer), "leer.txt")
    kaputt = tmp_path / "k.docx"
    kaputt.write_bytes(b"kein zip")
    with pytest.raises(describe.DescribeError, match="nicht öffnen"):
        describe.dokument_text(str(kaputt), "k.docx")


def test_nicht_unterstuetztes_format(umgebung):
    erg = describe.describe_message("d3", "1@lid", umgebung.download, media_type="document",
                                    filename="alt.doc")
    assert erg["status"] == "error" and "nicht ausgewertet" in erg["error"]
    assert describe.get_description("d3", "1@lid") is None


def test_auto_nimmt_dokumente_mit(umgebung, monkeypatch):
    ids = {m[0] for m in describe.pending_messages(72, 3)}
    assert ids == {"d1", "d2", "d4", "i1"}
    monkeypatch.setenv("DESCRIBE_DOCUMENTS", "false")
    assert {m[0] for m in describe.pending_messages(72, 3)} == {"i1"}
    assert describe.pending_image_messages(72, 3) == [("i1", "1@lid", None)]


def test_list_messages_feld_fuer_dokumente(umgebung):
    describe.describe_message("d1", "1@lid", umgebung.download, media_type="document",
                              filename="Angebot.pdf")
    msgs = {m["id"]: m for m in whatsapp.list_messages(chat_jid="1@lid", include_context=False, limit=10)}
    assert msgs["d1"]["description"].startswith("Art: Angebot")
    assert msgs["d2"]["description"] is None
    assert "description" not in msgs["a1"]


def test_tool_describe_document(umgebung, monkeypatch):
    monkeypatch.setattr(main, "whatsapp_download_media_detail", umgebung.download)
    assert main.describe_document("d2", "1@lid")["status"] == "done"
    erg = main.describe_document("i1", "1@lid")
    assert erg["status"] == "error" and "kein Dokument" in erg["error"]
    assert "nicht gefunden" in main.describe_document("x", "1@lid")["error"]
