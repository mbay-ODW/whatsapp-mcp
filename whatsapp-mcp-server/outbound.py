"""Internal send access for a separate sending service.

The service decides *whether* a message may go out, this module resolves *who*
would receive it and sends only when that address was approved:

* ``POST /internal/outbound`` with ``approved: []`` returns ``not_approved`` and the
  resolved recipient with ``known`` (no side effect),
* the same request with the address in ``approved`` sends.

It needs its own token (``WHATSAPP_INTERNAL_TOKEN``) and refuses anything that came
through a reverse proxy. With ``WHATSAPP_SEND_TOOLS=false`` the MCP tools that send
disappear, so nothing leaves past the sending service.
"""

import base64
import binascii
import hmac
import os
import re
import shutil
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import requests

import whatsapp

SEND_TOOLS = ("send_message", "send_file", "send_audio_message")
MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_TEXT = 10_000
MIN_TOKEN = 32

# Automatic replies (WhatsApp Business greeting or away message) are stored as own
# messages. They must not make a stranger "known".
AUTO_REPLY_SECONDS = 10
SERIAL_MIN_CHATS = 3
SERIAL_MIN_LENGTH = 40

_PERSON = re.compile(r"^(\d{6,20})@(s\.whatsapp\.net|lid)$")
_GROUP = re.compile(r"^\d{6,25}(-\d{6,15})?@g\.us$")
_PROXY_HEADERS = ("x-forwarded-for", "x-forwarded-host", "x-real-ip", "forwarded")


class OutboundError(Exception):
    """Nothing was sent."""


class OutboundUnclear(Exception):
    """The connection broke while sending."""


def send_tools_enabled() -> bool:
    return os.getenv("WHATSAPP_SEND_TOOLS", "true").strip().lower() not in ("0", "false", "no", "off")


def internal_token() -> str:
    token = os.getenv("WHATSAPP_INTERNAL_TOKEN", "").strip()
    if token and len(token) < MIN_TOKEN:
        raise SystemExit(f"[outbound] WHATSAPP_INTERNAL_TOKEN needs at least {MIN_TOKEN} characters")
    return token


def request_allowed(headers: Any, token: str) -> bool:
    if not token or any(headers.get(h) for h in _PROXY_HEADERS):
        return False
    return hmac.compare_digest(headers.get("authorization", "").encode(), f"Bearer {token}".encode())


# ----------------------------------------------------------------------
# Recipient
# ----------------------------------------------------------------------
def _db(path: str) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)


def _session_db() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(whatsapp.MESSAGES_DB_PATH)), "whatsapp.db")


def _lid_partner(column: str, value: str) -> Optional[str]:
    """whatsmeow maps phone numbers (pn) to anonymous ids (lid); a chat may use either."""
    other = "lid" if column == "pn" else "pn"
    try:
        with closing(_db(_session_db())) as conn:
            row = conn.execute(
                f"SELECT {other} FROM whatsmeow_lid_map WHERE {column} = ?", (value,)
            ).fetchone()
    except sqlite3.Error:
        return None
    return str(row[0]) if row and row[0] else None


def resolve(recipient: str) -> Dict[str, Any]:
    """Return target JID, display address and all chat JIDs of the same recipient."""
    r = (recipient or "").strip()
    if _GROUP.match(r):
        return {"jid": r, "address": r, "chats": [r], "group": True}
    if "@" not in r:
        digits = re.sub(r"[\s()/.\-]", "", r)
        digits = digits[1:] if digits.startswith("+") else digits[2:] if digits.startswith("00") else digits
        if not re.fullmatch(r"[1-9]\d{6,14}", digits):
            raise OutboundError("Recipient must be a phone number with country code or a chat JID")
        r = f"{digits}@s.whatsapp.net"
    m = _PERSON.match(r)
    if not m:
        # Also keeps out status@broadcast (would be a public status) and newsletters.
        raise OutboundError("Recipient must be a phone number with country code or a chat JID")
    user, server = m.groups()
    if server == "lid":
        lid, pn = user, _lid_partner("lid", user)
    else:
        lid, pn = _lid_partner("pn", user), user
    chats = [f"{pn}@s.whatsapp.net"] if pn else []
    chats += [f"{lid}@lid"] if lid else []
    return {"jid": r, "address": f"+{pn}" if pn else r, "chats": chats, "group": False}


def _parse(ts: Any) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(ts))
    except ValueError:
        return None


def written_before(chats: List[str]) -> bool:
    """True if the user has written in one of these chats, not counting automatic replies."""
    marks = ",".join("?" * len(chats))
    with closing(_db(whatsapp.MESSAGES_DB_PATH)) as conn:
        rows = conn.execute(
            f"SELECT timestamp, is_from_me, content FROM messages WHERE chat_jid IN ({marks})", chats
        ).fetchall()
        foreign = [t for t in (_parse(ts) for ts, own, _ in rows if not own) if t]
        serial: Dict[str, bool] = {}
        for ts, own, content in rows:
            when = _parse(ts)
            if not own or when is None:
                continue
            if any(0 <= (when - f).total_seconds() <= AUTO_REPLY_SECONDS for f in foreign):
                continue
            text = content or ""
            if len(text) >= SERIAL_MIN_LENGTH:
                if text not in serial:
                    n = conn.execute(
                        "SELECT COUNT(DISTINCT chat_jid) FROM messages WHERE is_from_me = 1 AND content = ?",
                        (text,),
                    ).fetchone()[0]
                    serial[text] = n >= SERIAL_MIN_CHATS
                if serial[text]:
                    continue
            return True
    return False


def _chat_name(chats: List[str]) -> Optional[str]:
    marks = ",".join("?" * len(chats))
    with closing(_db(whatsapp.MESSAGES_DB_PATH)) as conn:
        row = conn.execute(
            f"SELECT name FROM chats WHERE jid IN ({marks}) AND name IS NOT NULL AND name != '' LIMIT 1", chats
        ).fetchone()
    return row[0] if row else None


# ----------------------------------------------------------------------
# Sending
# ----------------------------------------------------------------------
def _decode_file(file: Any) -> Optional[Tuple[str, bytes]]:
    if file is None:
        return None
    if not isinstance(file, dict):
        raise OutboundError("file must be an object")
    name = os.path.basename(str(file.get("filename") or "").replace("\\", "/"))
    name = re.sub(r"[\x00-\x1f]", "", name).strip().lstrip(".")[-150:] or "file"
    try:
        data = base64.b64decode(str(file.get("data_base64") or ""), validate=True)
    except (binascii.Error, ValueError) as e:
        raise OutboundError("file.data_base64 is not valid base64") from e
    if not data or len(data) > MAX_FILE_BYTES:
        raise OutboundError(f"file must have 1 to {MAX_FILE_BYTES} bytes")
    return name, data


def _bridge_send(payload: Dict[str, str]) -> None:
    try:
        resp = requests.post(f"{whatsapp.WHATSAPP_API_BASE_URL}/send", json=payload, timeout=(5, 120))
    except requests.ConnectTimeout as e:
        raise OutboundError("WhatsApp bridge not reachable") from e
    except requests.RequestException as e:
        raise OutboundUnclear("Connection to the WhatsApp bridge broke while sending") from e
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if resp.status_code != 200 or body.get("success") is not True:
        raise OutboundError(str(body.get("message") or f"WhatsApp bridge answered HTTP {resp.status_code}"))


def outbound(body: Dict[str, Any]) -> Dict[str, Any]:
    target = resolve(str(body.get("recipient") or ""))
    message = body.get("message") or ""
    if not isinstance(message, str) or len(message) > MAX_TEXT:
        raise OutboundError(f"message must be text with at most {MAX_TEXT} characters")
    file = _decode_file(body.get("file"))
    if not message.strip() and file is None and not body.get("has_file"):
        raise OutboundError("message or file is required")
    approved = body.get("approved")
    if not isinstance(approved, list) or target["address"] not in approved:
        return {
            "status": "not_approved",
            "recipients": [
                {
                    "address": target["address"],
                    "name": _chat_name(target["chats"]),
                    "group": target["group"],
                    "known": written_before(target["chats"]),
                }
            ],
        }
    if file is None:
        if not message.strip():
            raise OutboundError("message or file is required")
        _bridge_send({"recipient": target["jid"], "message": message})
    else:
        name, data = file
        # The bridge reads the file from the shared store volume.
        folder = os.path.join(whatsapp.MEDIA_TMP_DIR, uuid.uuid4().hex)
        try:
            os.makedirs(folder)
            path = os.path.join(folder, name)
            with open(path, "wb") as f:
                f.write(data)
            _bridge_send({"recipient": target["jid"], "message": message, "media_path": path})
        except OSError as e:
            raise OutboundError(f"Could not store the file for the bridge: {e.strerror}") from e
        finally:
            shutil.rmtree(folder, ignore_errors=True)
    return {"status": "sent", "address": target["address"]}
