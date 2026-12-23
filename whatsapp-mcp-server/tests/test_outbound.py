"""Interner Sendezugang: Empfänger auflösen, "bekannt" prüfen, nur nach Freigabe senden."""

import base64
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

import main
import outbound
import whatsapp

ROOT = Path(__file__).resolve().parent.parent
TOKEN = "t" * 40
GRUSS = "Vielen Dank für deine Nachricht! Wir melden uns so schnell wie möglich zurück."


@pytest.fixture
def welt(tmp_path, monkeypatch):
    con = sqlite3.connect(tmp_path / "messages.db")
    con.execute("CREATE TABLE chats (jid TEXT PRIMARY KEY, name TEXT, last_message_time TIMESTAMP)")
    con.execute("CREATE TABLE messages (id TEXT, chat_jid TEXT, sender TEXT, content TEXT, timestamp TIMESTAMP, is_from_me BOOLEAN)")
    zeilen = [
        ("491701111111@s.whatsapp.net", "2026-12-01 10:00:00+01:00", 1, "Hallo"),
        ("900100200300@lid", "2026-12-01 10:00:00+01:00", 1, "Hallo per lid"),
        ("491703333333@s.whatsapp.net", "2026-12-01 10:00:00+01:00", 0, "Hi, ich bin neu"),
        # nur automatische Antwort nach 2 s
        ("491704444444@s.whatsapp.net", "2026-12-01 10:00:00+01:00", 0, "Hi"),
        ("491704444444@s.whatsapp.net", "2026-12-01 10:00:02+01:00", 1, "Bin gerade weg"),
        # automatische Antwort, danach echte
        ("491705555555@s.whatsapp.net", "2026-12-01 10:00:00+01:00", 0, "Hi"),
        ("491705555555@s.whatsapp.net", "2026-12-01 10:00:02+01:00", 1, GRUSS),
        ("491705555555@s.whatsapp.net", "2026-12-01 10:05:00+01:00", 1, "Gern!"),
        ("491706666666@s.whatsapp.net", "2026-12-01 10:00:00+01:00", 1, GRUSS),
        ("491707777777@s.whatsapp.net", "2026-12-01 10:00:00+01:00", 1, GRUSS),
        ("123456789012345678@g.us", "2026-12-01 10:00:00+01:00", 1, "An alle"),
        ("223456789012345678@g.us", "2026-12-01 10:00:00+01:00", 0, "Fremde Gruppe"),
    ]
    for i, (chat, ts, own, text) in enumerate(zeilen):
        con.execute("INSERT INTO messages VALUES (?,?,?,?,?,?)", (str(i), chat, "x", text, ts, own))
        con.execute("INSERT OR IGNORE INTO chats VALUES (?,?,?)", (chat, f"Name {chat[:6]}", ts))
    con.commit()
    con.close()
    con = sqlite3.connect(tmp_path / "whatsapp.db")
    con.execute("CREATE TABLE whatsmeow_lid_map (lid TEXT PRIMARY KEY, pn TEXT)")
    con.execute("INSERT INTO whatsmeow_lid_map VALUES ('900100200300', '491702222222')")
    con.commit()
    con.close()
    monkeypatch.setattr(whatsapp, "MESSAGES_DB_PATH", str(tmp_path / "messages.db"))
    monkeypatch.setattr(whatsapp, "MEDIA_TMP_DIR", str(tmp_path / "relay-tmp"))
    gesendet = []

    class Antwort:
        status_code = 200

        def json(self):
            return {"success": True, "message": "Message sent"}

    def fake_post(url, json=None, **kw):
        eintrag = dict(json)
        if "media_path" in eintrag:
            eintrag["bytes"] = Path(eintrag["media_path"]).read_bytes()
        gesendet.append(eintrag)
        return Antwort()

    monkeypatch.setattr(outbound.requests, "post", fake_post)
    return gesendet


def vorab(an):
    r = outbound.outbound({"recipient": an, "message": "x", "approved": []})
    assert r["status"] == "not_approved"
    return r["recipients"][0]


@pytest.mark.parametrize("an,adresse,bekannt", [
    ("+49 170 1111111", "+491701111111", True),
    ("00491701111111", "+491701111111", True),
    ("491701111111@s.whatsapp.net", "+491701111111", True),
    ("491702222222", "+491702222222", True),       # Chat läuft unter der lid
    ("900100200300@lid", "+491702222222", True),
    ("491703333333", "+491703333333", False),      # hat nur selbst geschrieben
    ("491704444444", "+491704444444", False),      # nur automatische Antwort
    ("491705555555", "+491705555555", True),
    ("491706666666", "+491706666666", False),      # nur Serientext (3 Chats)
    ("491709999999", "+491709999999", False),
    ("8888888@lid", "8888888@lid", False),
    ("123456789012345678@g.us", "123456789012345678@g.us", True),
    ("223456789012345678@g.us", "223456789012345678@g.us", False),
])  # fmt: skip
def test_bekannt(welt, an, adresse, bekannt):
    r = vorab(an)
    assert (r["address"], r["known"]) == (adresse, bekannt)
    assert welt == []


@pytest.mark.parametrize("an", [
    "", "status@broadcast", "123@newsletter", "0170 1111111", "491701111111:3@s.whatsapp.net",
    "491701111111.1@s.whatsapp.net", "Oma", "491701111111@s.whatsapp.net\n", "%@s.whatsapp.net",
])  # fmt: skip
def test_ungueltige_empfaenger(welt, an):
    with pytest.raises(outbound.OutboundError):
        outbound.resolve(an if an.strip() == an else an + "x")


def test_senden_nur_mit_passender_freigabe(welt):
    auftrag = {"recipient": "491701111111", "message": "Hallo"}
    for falsch in ([], None, "+491701111111", ["+491702222222"], ["491701111111"]):
        assert outbound.outbound({**auftrag, "approved": falsch})["status"] == "not_approved"
    assert welt == []
    assert outbound.outbound({**auftrag, "approved": ["+491701111111"]})["status"] == "sent"
    assert welt == [{"recipient": "491701111111@s.whatsapp.net", "message": "Hallo"}]


def test_datei(welt, tmp_path):
    datei = {"filename": "../../etc/Plan.pdf", "data_base64": base64.b64encode(b"%PDF").decode()}
    outbound.outbound({"recipient": "491701111111", "message": "Plan", "file": datei, "approved": ["+491701111111"]})
    (g,) = welt
    pfad = Path(g["media_path"])
    assert pfad.name == "Plan.pdf" and pfad.parent.parent == tmp_path / "relay-tmp"
    assert g["bytes"] == b"%PDF" and g["message"] == "Plan" and not pfad.exists()


@pytest.mark.parametrize("extra", [
    {"message": " "}, {"message": 3}, {"message": "x" * 10_001}, {"file": "a"},
    {"file": {"filename": "a", "data_base64": "###"}}, {"file": {"filename": "a", "data_base64": ""}},
    {"message": "", "has_file": True},
])  # fmt: skip
def test_ungueltiger_inhalt(welt, extra):
    with pytest.raises(outbound.OutboundError):
        outbound.outbound({"recipient": "491701111111", "approved": ["+491701111111"], **extra})
    assert welt == []


def test_bridge_fehler(welt, monkeypatch):
    auftrag = {"recipient": "491701111111", "message": "x", "approved": ["+491701111111"]}

    def kaputt(fehler):
        def post(*a, **k):
            raise fehler
        return post

    monkeypatch.setattr(outbound.requests, "post", kaputt(outbound.requests.ConnectTimeout()))
    with pytest.raises(outbound.OutboundError):
        outbound.outbound(auftrag)
    monkeypatch.setattr(outbound.requests, "post", kaputt(outbound.requests.ReadTimeout()))
    with pytest.raises(outbound.OutboundUnclear):
        outbound.outbound(auftrag)


def test_token_und_proxy():
    ok = {"authorization": f"Bearer {TOKEN}"}
    assert outbound.request_allowed(ok, TOKEN)
    assert not outbound.request_allowed({}, TOKEN)
    assert not outbound.request_allowed({"authorization": "Bearer "}, "")
    assert not outbound.request_allowed({"authorization": "Bearer ü"}, TOKEN)
    for kopf in ("x-forwarded-for", "x-forwarded-host", "x-real-ip"):
        assert not outbound.request_allowed({**ok, kopf: "1.2.3.4"}, TOKEN)


def test_kurzes_token(monkeypatch):
    monkeypatch.setenv("WHATSAPP_INTERNAL_TOKEN", "kurz")
    with pytest.raises(SystemExit):
        outbound.internal_token()


@pytest.mark.parametrize("wert,da", [("true", True), ("false", False)])
def test_sendetools_schalter(tmp_path, wert, da):
    code = "import asyncio, main; print(*sorted(t.name for t in asyncio.run(main.mcp.list_tools())))"
    aus = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True,
        env={**os.environ, "WHATSAPP_SEND_TOOLS": wert, "WHATSAPP_DB_PATH": str(tmp_path / "m.db")},
    ).stdout.split()
    assert "list_messages" in aus
    for name in outbound.SEND_TOOLS:
        assert (name in aus) is da


async def _ruf(name):
    return await main.mcp.call_tool(name, {"recipient": "491701111111", "message": "x", "media_path": "/x"})


@pytest.mark.parametrize("name", outbound.SEND_TOOLS)
def test_abgeschaltet_lehnt_ab(welt, monkeypatch, name):
    import asyncio

    monkeypatch.setenv("WHATSAPP_SEND_TOOLS", "false")
    with pytest.raises(main.ToolError, match="Versand"):
        asyncio.run(_ruf(name))
    assert welt == []


def test_http_weg(welt, tmp_path):
    """Echter Serverstart: Route, Token, Proxy-Sperre und Fehlerantworten."""
    import json
    import time
    import urllib.error
    import urllib.request

    from test_auth_fail_closed import KEY, _free_port, _spawn

    port = _free_port()
    proc = _spawn(
        tmp_path, port, MCP_API_KEY=KEY, WHATSAPP_INTERNAL_TOKEN=TOKEN, WHATSAPP_BRIDGE_URL="http://127.0.0.1:9"
    )

    def ruf(daten, **kopf):
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/internal/outbound", json.dumps(daten).encode(),
            {"Content-Type": "application/json", **{k.replace("_", "-"): v for k, v in kopf.items()}},
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    try:
        for _ in range(100):
            try:
                ruf({})
                break
            except urllib.error.URLError:
                time.sleep(0.2)
        gut = {"Authorization": f"Bearer {TOKEN}"}
        auftrag = {"recipient": "491701111111", "message": "x"}
        assert ruf(auftrag)[0] == 401
        assert ruf(auftrag, Authorization=f"Bearer {KEY}")[0] == 401
        assert ruf(auftrag, **gut, X_Forwarded_For="1.2.3.4")[0] == 401
        status, antwort = ruf(auftrag, **gut)
        assert status == 200 and antwort["recipients"][0]["known"] is True
        assert ruf([], **gut)[0] == 400
        assert ruf({**auftrag, "recipient": "status@broadcast"}, **gut)[0] == 422
        assert ruf({**auftrag, "approved": ["+491701111111"]}, **gut)[0] == 502  # Bridge aus
    finally:
        proc.terminate()
        proc.wait(10)
