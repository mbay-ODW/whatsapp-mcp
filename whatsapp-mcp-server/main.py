import logging
from typing import List, Dict, Any, Optional, Union
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from whatsapp import (
    search_contacts as whatsapp_search_contacts,
    list_messages as whatsapp_list_messages,
    list_chats as whatsapp_list_chats,
    get_chat as whatsapp_get_chat,
    get_direct_chat_by_contact as whatsapp_get_direct_chat_by_contact,
    get_contact_chats as whatsapp_get_contact_chats,
    get_last_interaction as whatsapp_get_last_interaction,
    get_message_context as whatsapp_get_message_context,
    send_message as whatsapp_send_message,
    send_file as whatsapp_send_file,
    send_file_from_url as whatsapp_send_file_from_url,
    send_audio_message as whatsapp_audio_voice_message,
    download_media as whatsapp_download_media,
    download_media_detail as whatsapp_download_media_detail,
    get_media_info as whatsapp_get_media_info,
    list_image_messages as whatsapp_list_image_messages,
    get_sender_name as whatsapp_get_sender_name,
)
import os
from concurrent.futures import ThreadPoolExecutor
from mcp.server.mcpserver.utilities.types import Image
import bilder
import describe
from oidc_guard import (
    allowed_client_ids,
    check_introspection,
    looks_like_non_access_token,
)
import outbound
import relay
import transcribe

# Initialize MCP server
class KlartextServer(MCPServer):
    """mcp 2.x verbirgt den Text unerwarteter Exceptions vor dem Client ("Error executing tool X").
    Die Tools hier melden ihre Fehler so ans Modell, daher bleibt der Text wie in mcp 1.x erhalten."""

    async def call_tool(self, name, arguments, context=None):  # type: ignore[no-untyped-def]
        if name in outbound.SEND_TOOLS and not outbound.send_tools_enabled():
            raise ToolError(f"{name} ist hier abgeschaltet – gesendet wird über den Connector Versand.")
        try:
            return await super().call_tool(name, arguments, context)
        except UnexpectedToolError as exc:
            logging.getLogger("mcp.server.mcpserver").exception("Tool %r raised an unexpected exception", name)
            raise ToolError(f"{exc}: {exc.__cause__}") from exc.__cause__


mcp = KlartextServer("whatsapp")


def _send_tool(fn):
    """Register a tool that sends, unless a separate service does the sending."""
    return mcp.tool()(fn) if outbound.send_tools_enabled() else fn


@mcp.tool()
def search_contacts(query: str) -> List[Dict[str, Any]]:
    """Search WhatsApp contacts by name or phone number.
    
    Args:
        query: Search term to match against contact names or phone numbers
    """
    contacts = whatsapp_search_contacts(query)
    return contacts

@mcp.tool()
def list_messages(
    after: Optional[str] = None,
    before: Optional[str] = None,
    sender_phone_number: Optional[str] = None,
    chat_jid: Optional[str] = None,
    query: Optional[str] = None,
    limit: int = 20,
    page: int = 0,
    include_context: bool = True,
    context_before: int = 1,
    context_after: int = 1
) -> List[Dict[str, Any]]:
    """Get WhatsApp messages matching specified criteria with optional context.
    
    Args:
        after: Optional ISO-8601 formatted string to only return messages after this date
        before: Optional ISO-8601 formatted string to only return messages before this date
        sender_phone_number: Optional phone number to filter messages by sender
        chat_jid: Optional chat JID to filter messages by chat
        query: Optional search term to filter messages by content
        limit: Maximum number of messages to return (default 20)
        page: Page number for pagination (default 0)
        include_context: Whether to include messages before and after matches (default True)
        context_before: Number of messages to include before each match (default 1)
        context_after: Number of messages to include after each match (default 1)

    Voice messages (media_type "audio") carry a "transcript" field: the Whisper transcript,
    or null if there is none yet. Use transcribe_audio to create one.
    Photos (media_type "image") carry a "description" field: a short description plus the
    legible text, or null if there is none yet. Use describe_image to create one, or
    get_image to look at the photo yourself.
    Documents (media_type "document": PDF, Word, Excel, PowerPoint, OpenDocument, text, images
    sent as files) carry a "description" field too: document type, summary and key data
    (amounts, deadlines, reference numbers), or null if there is none yet. Use
    describe_document to create one.
    """
    messages = whatsapp_list_messages(
        after=after,
        before=before,
        sender_phone_number=sender_phone_number,
        chat_jid=chat_jid,
        query=query,
        limit=limit,
        page=page,
        include_context=include_context,
        context_before=context_before,
        context_after=context_after
    )
    return messages

@mcp.tool()
def list_chats(
    query: Optional[str] = None,
    limit: int = 20,
    page: int = 0,
    include_last_message: bool = True,
    sort_by: str = "last_active"
) -> List[Dict[str, Any]]:
    """Get WhatsApp chats matching specified criteria.
    
    Args:
        query: Optional search term to filter chats by name or JID
        limit: Maximum number of chats to return (default 20)
        page: Page number for pagination (default 0)
        include_last_message: Whether to include the last message in each chat (default True)
        sort_by: Field to sort results by, either "last_active" or "name" (default "last_active")
    """
    chats = whatsapp_list_chats(
        query=query,
        limit=limit,
        page=page,
        include_last_message=include_last_message,
        sort_by=sort_by
    )
    return chats

@mcp.tool()
def get_chat(chat_jid: str, include_last_message: bool = True) -> Dict[str, Any]:
    """Get WhatsApp chat metadata by JID.
    
    Args:
        chat_jid: The JID of the chat to retrieve
        include_last_message: Whether to include the last message (default True)
    """
    chat = whatsapp_get_chat(chat_jid, include_last_message)
    return chat

@mcp.tool()
def get_direct_chat_by_contact(sender_phone_number: str) -> Dict[str, Any]:
    """Get WhatsApp chat metadata by sender phone number.
    
    Args:
        sender_phone_number: The phone number to search for
    """
    chat = whatsapp_get_direct_chat_by_contact(sender_phone_number)
    return chat

@mcp.tool()
def get_contact_chats(jid: str, limit: int = 20, page: int = 0) -> List[Dict[str, Any]]:
    """Get all WhatsApp chats involving the contact.
    
    Args:
        jid: The contact's JID to search for
        limit: Maximum number of chats to return (default 20)
        page: Page number for pagination (default 0)
    """
    chats = whatsapp_get_contact_chats(jid, limit, page)
    return chats

@mcp.tool()
def get_last_interaction(jid: str) -> Optional[Dict[str, Any]]:
    """Get most recent WhatsApp message involving the contact.
    
    Args:
        jid: The JID of the contact to search for
    """
    message = whatsapp_get_last_interaction(jid)
    return message

@mcp.tool()
def get_message_context(
    message_id: str,
    before: int = 5,
    after: int = 5
) -> Dict[str, Any]:
    """Get context around a specific WhatsApp message.
    
    Args:
        message_id: The ID of the message to get context for
        before: Number of messages to include before the target message (default 5)
        after: Number of messages to include after the target message (default 5)
    """
    context = whatsapp_get_message_context(message_id, before, after)
    return context

@_send_tool
def send_message(
    recipient: str,
    message: str
) -> Dict[str, Any]:
    """Send a WhatsApp message to a person or group. For group chats use the JID.

    Args:
        recipient: The recipient - either a phone number with country code but no + or other symbols,
                 or a JID (e.g., "123456789@s.whatsapp.net" or a group JID like "123456789@g.us")
        message: The message text to send
    
    Returns:
        A dictionary containing success status and a status message
    """
    # Validate input
    if not recipient:
        return {
            "success": False,
            "message": "Recipient must be provided"
        }
    
    # Call the whatsapp_send_message function with the unified recipient parameter
    success, status_message = whatsapp_send_message(recipient, message)
    return {
        "success": success,
        "message": status_message
    }

@_send_tool
def send_file(
    recipient: str,
    media_path: Optional[str] = None,
    media_url: Optional[str] = None
) -> Dict[str, Any]:
    """Send a file such as a picture, raw audio, video or document via WhatsApp to the specified recipient. For group messages use the JID.

    Give either media_path or media_url. Use media_url for files from other systems, e.g. a
    download_url from the file relay (Paperless, Nextcloud, Mail, HERO, another WhatsApp instance):
    the server fetches the file itself, sends it and deletes it afterwards.

    Args:
        recipient: The recipient - either a phone number with country code but no + or other symbols,
                 or a JID (e.g., "123456789@s.whatsapp.net" or a group JID like "123456789@g.us")
        media_path: The absolute path to the media file to send (image, video, document), readable by the bridge
        media_url: Alternatively an https URL (or relay link) to fetch the file from. The file extension
                 (from the file name or Content-Type) decides whether it is sent as image, video, audio or document.

    Returns:
        A dictionary containing success status and a status message
    """
    if media_path and media_url:
        return {
            "success": False,
            "message": "Give either media_path or media_url, not both"
        }
    if media_url:
        success, status_message = whatsapp_send_file_from_url(recipient, media_url)
    else:
        # Call the whatsapp_send_file function
        success, status_message = whatsapp_send_file(recipient, media_path or "")
    return {
        "success": success,
        "message": status_message
    }

@_send_tool
def send_audio_message(recipient: str, media_path: str) -> Dict[str, Any]:
    """Send any audio file as a WhatsApp audio message to the specified recipient. For group messages use the JID. If it errors due to ffmpeg not being installed, use send_file instead.
    
    Args:
        recipient: The recipient - either a phone number with country code but no + or other symbols,
                 or a JID (e.g., "123456789@s.whatsapp.net" or a group JID like "123456789@g.us")
        media_path: The absolute path to the audio file to send (will be converted to Opus .ogg if it's not a .ogg file)
    
    Returns:
        A dictionary containing success status and a status message
    """
    success, status_message = whatsapp_audio_voice_message(recipient, media_path)
    return {
        "success": success,
        "message": status_message
    }

@mcp.tool()
def download_media(message_id: str, chat_jid: str, as_link: bool = True) -> Dict[str, Any]:
    """Download media from a WhatsApp message. By default the file is also placed in the file relay
    and a short-lived download_url is returned that other MCP servers can fetch.

    Pass download_url on unchanged (do not open it yourself, it usually works only once):
    Paperless post_document(url=...), Nextcloud upload_from_url(url=...),
    Mail attach_from (url=...), HERO hero_upload_document(source_url=...),
    WhatsApp send_file(media_url=...).

    Args:
        message_id: The ID of the message containing the media
        chat_jid: The JID of the chat containing the message
        as_link: Also place the file in the file relay and return download_url (default True)

    Returns:
        A dictionary containing success status, a status message, the file path (inside the
        containers) and, with as_link, download_url, expires_in_seconds, mime_type and size
    """
    file_path, error = whatsapp_download_media_detail(message_id, chat_jid)

    if not file_path:
        return {
            "success": False,
            "message": f"Failed to download media: {error}" if error else "Failed to download media"
        }

    result: Dict[str, Any] = {
        "success": True,
        "message": "Media downloaded successfully",
        "file_path": file_path
    }
    if not as_link:
        return result

    try:
        abgelegt = relay.ablegen(file_path)
    except relay.RelayError as e:
        result["link_error"] = str(e)
        result["hinweis"] = (
            "Kein Link erzeugt. file_path gilt nur innerhalb der WhatsApp-Container "
            "und ist für andere Systeme nicht erreichbar."
        )
        return result

    result.update({
        "message": "Media downloaded and placed in the file relay",
        "download_url": abgelegt.get("download_url"),
        "expires_in_seconds": abgelegt.get("expires_in_seconds"),
        "mime_type": abgelegt.get("mime_type"),
        "size": abgelegt.get("size_bytes"),
        "filename": abgelegt.get("filename"),
        "max_downloads": abgelegt.get("max_downloads"),
        "hinweis": relay.WEITERGABE_HINWEIS,
    })
    return result

@mcp.tool()
def transcribe_audio(
    message_id: str,
    chat_jid: str,
    initial_prompt: Optional[str] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """Transcribe a WhatsApp voice message (media_type "audio") with the self-hosted Whisper service.

    The transcript is stored, so later calls and list_messages/get_message_context
    (field "transcript") return it without transcribing again.

    Args:
        message_id: The ID of the voice message
        chat_jid: The JID of the chat containing the message
        initial_prompt: Optional vocabulary hint for Whisper (names, technical terms)
        force: Transcribe again even if a transcript is already stored (default False)

    Returns:
        status "done" with transcript, language and duration; "pending" if Whisper is still
        working (call again in a minute with the same arguments); or "error" with a reason
    """
    return transcribe.transcribe_message(
        message_id, chat_jid, whatsapp_download_media_detail,
        initial_prompt=initial_prompt, force=force,
    )

@mcp.tool()
def describe_image(
    message_id: str,
    chat_jid: str,
    force: bool = False,
) -> Dict[str, Any]:
    """Describe a WhatsApp photo (media_type "image") in German with the Claude API: what it shows
    and the legible text (companies, amounts, dates, numbers, type plates).

    The description is stored, so later calls and list_messages/get_message_context
    (field "description") return it without asking Claude again. To look at the photo
    yourself (details, crops) use get_image.

    Args:
        message_id: The ID of the message containing the photo
        chat_jid: The JID of the chat containing the message
        force: Describe again even if a description is already stored (default False)

    Returns:
        status "done" with description and model; "pending" if it is being described right now
        (call again shortly); or "error" with a reason
    """
    info = whatsapp_get_media_info(message_id, chat_jid)
    if not info:
        return {"status": "error", "error": f"Nachricht {message_id} in {chat_jid} nicht gefunden"}
    if not bilder.ist_bild(info["media_type"], info["filename"]):
        return {"status": "error",
                "error": f"Nachricht enthält kein Foto (media_type={info['media_type'] or 'keiner'})."}
    return describe.describe_message(
        message_id, chat_jid, whatsapp_download_media_detail,
        caption=info.get("content") or None, force=force,
        media_type=info["media_type"], filename=info["filename"],
    )

@mcp.tool()
def describe_document(
    message_id: str,
    chat_jid: str,
    force: bool = False,
) -> Dict[str, Any]:
    """Summarize a document sent via WhatsApp (media_type "document") in German with the Claude
    API: document type, issuer and date, a short summary and key data (amounts net/gross,
    deadlines, invoice/offer/file numbers, addresses, products, technical values).

    Supported: PDF (also scans; long PDFs only the first pages), Word (.docx), Excel
    (.xlsx), PowerPoint (.pptx), OpenDocument (.odt/.ods/.odp), text files (.txt, .csv,
    .html, ...) and images sent as files. Old binary formats (.doc, .xls), archives and
    videos are not supported. The result is stored, so later calls and list_messages
    (field "description") return it without asking Claude again. To pass the file itself to
    another system use download_media.

    Args:
        message_id: The ID of the message containing the document
        chat_jid: The JID of the chat containing the message
        force: Summarize again even if a summary is already stored (default False)

    Returns:
        status "done" with description and model; "pending" if it is being processed right now
        (call again shortly); or "error" with a reason
    """
    info = whatsapp_get_media_info(message_id, chat_jid)
    if not info:
        return {"status": "error", "error": f"Nachricht {message_id} in {chat_jid} nicht gefunden"}
    if info["media_type"] != "document":
        return {"status": "error",
                "error": f"Nachricht enthält kein Dokument (media_type={info['media_type'] or 'keiner'}). "
                         "Für Fotos describe_image nutzen."}
    return describe.describe_message(
        message_id, chat_jid, whatsapp_download_media_detail,
        caption=info.get("content") or None, force=force,
        media_type=info["media_type"], filename=info["filename"],
    )

def _sender_anzeige(sender: Optional[str], is_from_me: bool) -> str:
    if is_from_me:
        return "Ich"
    if not sender:
        return ""
    try:
        return whatsapp_get_sender_name(sender) or sender
    except Exception:
        return sender


@mcp.tool()
def get_image(
    message_id: str,
    chat_jid: str,
    max_px: int = bilder.MAX_PX_STANDARD,
    crop: Optional[List[float]] = None,
    rotate: str = "auto",
) -> List[Union[str, Image]]:
    """Look at a photo from a WhatsApp message as an image (to read type plates, meter readings,
    documents, damage). Returns a scaled JPEG plus file name, capture time and pixel sizes.

    Find the message with list_messages ([image - Message ID: ...]) or contact_sheet.
    To pass the original file on to other systems use download_media instead.

    Args:
        message_id: ID of the message containing the photo
        chat_jid: JID of the chat containing the message
        max_px: Longest edge of the returned image, 200-2400 (default 1600)
        crop: Optional cut-out [x0, y0, x1, y1] in percent of the (rotated) image, e.g. [40, 20, 80, 60]
        rotate: auto (EXIF orientation), 90, 180 or 270 (clockwise)
    """
    info = whatsapp_get_media_info(message_id, chat_jid)
    if not info:
        raise ToolError(f"Nachricht {message_id} in {chat_jid} nicht gefunden")
    if not bilder.ist_bild(info["media_type"], info["filename"]):
        raise ToolError(
            f"Nachricht enthält kein Foto (media_type={info['media_type'] or 'keiner'}). "
            "Für andere Medien download_media verwenden."
        )
    pfad = whatsapp_download_media(message_id, chat_jid)
    if not pfad:
        raise ToolError("Foto konnte nicht von WhatsApp geladen werden (bei alten Nachrichten oft abgelaufen)")
    try:
        g = bilder.rendern(pfad, max_px=max_px, crop=crop, rotate=rotate)
    except bilder.BildFehler as e:
        raise ToolError(str(e)) from e
    zeilen = [
        f"Datei: {os.path.basename(pfad)}",
        f"Nachricht vom {info['timestamp']} von {_sender_anzeige(info['sender'], info['is_from_me'])}",
    ]
    if info.get("content"):
        zeilen.append(f"Bildunterschrift: {info['content']}")
    if g.aufnahme:
        zeilen.append(f"Aufnahme (EXIF): {g.aufnahme}")
    zeilen.append(f"Original {g.orig_breite}×{g.orig_hoehe} px, geliefert {g.breite}×{g.hoehe} px"
                  + (f", Ausschnitt {crop} %" if crop else ""))
    return ["\n".join(zeilen), Image(data=g.daten, format="jpeg")]


@mcp.tool()
def contact_sheet(
    chat_jid: str,
    after: Optional[str] = None,
    before: Optional[str] = None,
    page: int = 0,
) -> List[Union[str, Image]]:
    """Numbered overview sheet of the photos in a WhatsApp chat (36 per sheet, oldest first) with a
    table Nr | message_id | time | sender | caption. Use it to find the right photo, then open it
    with get_image(message_id, chat_jid).

    Args:
        chat_jid: JID of the chat (list_chats / search_contacts)
        after: Only photos after this ISO-8601 date/time
        before: Only photos before this ISO-8601 date/time
        page: Sheet number starting at 0
    """
    if page < 0:
        raise ToolError("page muss >= 0 sein")
    try:
        gesamt, eintraege = whatsapp_list_image_messages(
            chat_jid, after=after, before=before,
            limit=bilder.BOGEN_PRO_BLATT, offset=page * bilder.BOGEN_PRO_BLATT,
        )
    except ValueError as e:
        raise ToolError(str(e)) from e
    if gesamt == 0:
        return ["Keine Fotos in diesem Chat (im gewählten Zeitraum)."]
    blaetter = (gesamt + bilder.BOGEN_PRO_BLATT - 1) // bilder.BOGEN_PRO_BLATT
    if not eintraege:
        raise ToolError(f"Blatt {page} gibt es nicht, es gibt {blaetter} Blätter (page 0 bis {blaetter - 1})")

    start = page * bilder.BOGEN_PRO_BLATT + 1
    with ThreadPoolExecutor(max_workers=4) as pool:
        pfade = list(pool.map(lambda e: whatsapp_download_media(e["message_id"], chat_jid), eintraege))
    try:
        bogen = bilder.kontaktbogen([(start + i, p) for i, p in enumerate(pfade)])
    except bilder.BildFehler as e:
        raise ToolError(str(e)) from e

    namen: Dict[str, str] = {}
    zeilen = [
        f"Blatt {page + 1} von {blaetter} · Fotos {start}–{start + len(eintraege) - 1} von {gesamt}",
        "",
        "| Nr | message_id | Zeit | Absender | Bildunterschrift |",
        "|---|---|---|---|---|",
    ]
    fehlend = 0
    for i, (e, p) in enumerate(zip(eintraege, pfade)):
        schluessel = "me" if e["is_from_me"] else (e["sender"] or "")
        if schluessel not in namen:
            namen[schluessel] = _sender_anzeige(e["sender"], e["is_from_me"])
        text = (e["content"] or "").replace("|", "/").replace("\n", " ")[:80]
        if not p:
            fehlend += 1
            text = (text + " (nicht ladbar)").strip()
        zeilen.append(f"| {start + i} | {e['message_id']} | {e['timestamp']} | {namen[schluessel]} | {text} |")
    if fehlend:
        zeilen.append("")
        zeilen.append(f"{fehlend} Foto(s) nicht ladbar, bei alten Nachrichten liefert WhatsApp das Medium oft nicht mehr.")
    if page + 1 < blaetter:
        zeilen.append(f"Weiter mit page={page + 1}.")
    return ["\n".join(zeilen), Image(data=bogen, format="jpeg")]


def _run_sse() -> None:
    import logging
    import os
    import time

    import httpx as _httpx
    import uvicorn
    from anyio import to_thread
    from mcp.server.sse import SseServerTransport
    from starlette.applications import Starlette
    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.requests import Request
    from starlette.responses import Response
    from starlette.routing import Mount, Route

    # ------------------------------------------------------------------
    # Logging – LOG_LEVEL env var (debug|info|warning|error). Use DEBUG to
    # see every incoming request, the full auth decision path and the
    # SSE connection lifecycle.
    # ------------------------------------------------------------------
    _log_level = os.getenv("LOG_LEVEL", "INFO").upper()
    _level_int = getattr(logging, _log_level, logging.INFO)
    # `force=True` is required because uvicorn / MCPServer install root
    # handlers before we get here, which would make a plain basicConfig()
    # silently a no-op (and DEBUG lines would never show up).
    logging.basicConfig(
        level=_level_int,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        force=True,
    )
    # Belt-and-braces: explicitly set our logger AND the root logger, so
    # logs from inside library callbacks honour the level too.
    logging.getLogger().setLevel(_level_int)
    log = logging.getLogger("whatsapp-mcp")
    log.setLevel(_level_int)
    # Make sure uvicorn's own loggers don't drown out / override us.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logging.getLogger(name).setLevel(_level_int)

    mcp_api_key = os.getenv("MCP_API_KEY", "")
    oidc_introspection_url = os.getenv("OIDC_INTROSPECTION_URL", "")
    oidc_client_id = os.getenv("OIDC_CLIENT_ID", "")
    oidc_client_secret = os.getenv("OIDC_CLIENT_SECRET", "")
    oauth_issuer = os.getenv("OAUTH_ISSUER", "")
    mcp_server_url = os.getenv("MCP_SERVER_URL", "")
    # Tokens are only accepted when they were issued to one of these clients.
    # Default: this server's own client. Without this check every active token
    # of the issuer, whichever client it belongs to, would be let in.
    oidc_allowed_clients = allowed_client_ids(
        oidc_client_id, os.getenv("OIDC_ALLOWED_CLIENT_IDS", "")
    )

    auth_configured = bool(mcp_api_key) or all(
        (oidc_introspection_url, oidc_client_id, oidc_client_secret)
    )

    log.info(
        "[auth] config: MCP_API_KEY=%s OIDC_INTROSPECTION_URL=%s OIDC_CLIENT_ID=%s OIDC_CLIENT_SECRET=%s",
        f"set({len(mcp_api_key)} chars)" if mcp_api_key else "NOT SET",
        oidc_introspection_url or "NOT SET",
        oidc_client_id or "NOT SET",
        f"set({len(oidc_client_secret)} chars)" if oidc_client_secret else "NOT SET",
    )
    # Fail closed: without any credentials configured the server must not start.
    # ALLOW_NO_AUTH=true is only for local development.
    if not auth_configured:
        if os.getenv("ALLOW_NO_AUTH", "").lower() not in ("1", "true", "yes"):
            raise SystemExit(
                "[auth] Neither MCP_API_KEY nor a complete OIDC triple configured - "
                "refusing to start (set ALLOW_NO_AUTH=true for local dev only)."
            )
        log.warning("[auth] ALLOW_NO_AUTH set - ALL requests pass unauthenticated.")

    def _auth_preview(auth: str) -> str:
        if not auth:
            return "(none)"
        # Never log any part of the credential itself.
        scheme = "Bearer" if auth.startswith("Bearer ") else "other"
        return f"{scheme} ({len(auth)} chars)"

    # Auth result: (ok, reason). reason ∈ {None, "no_header", "invalid_token"}.
    # Used by _unauthorized() to build the right WWW-Authenticate hint so
    # Claude.ai can distinguish "refresh your token" from "start over".
    async def _is_authorized(request: Request) -> tuple[bool, str | None]:
        tag = f"{request.method} {request.url.path}"
        auth = request.headers.get("Authorization", "")
        log.debug("[auth] %s – Authorization: %s", tag, _auth_preview(auth))

        if not auth_configured:
            log.debug("[auth] %s – ALLOW_NO_AUTH, passing through", tag)
            return True, None
        if not auth:
            log.warning("[auth] %s – DENY: no Authorization header", tag)
            return False, "no_header"
        if mcp_api_key and auth == f"Bearer {mcp_api_key}":
            log.info("[auth] %s – OK: static MCP_API_KEY matched", tag)
            return True, None
        if not auth.startswith("Bearer "):
            log.warning("[auth] %s – DENY: Authorization is not a Bearer scheme", tag)
            return False, "invalid_token"
        if not (oidc_introspection_url and oidc_client_id and oidc_client_secret):
            log.warning(
                "[auth] %s – DENY: Bearer JWT presented but OIDC introspection not fully configured (url=%s id=%s secret=%s)",
                tag,
                "ok" if oidc_introspection_url else "MISSING",
                "ok" if oidc_client_id else "MISSING",
                "ok" if oidc_client_secret else "MISSING",
            )
            return False, "invalid_token"

        jwt_token = auth[7:]
        if looks_like_non_access_token(jwt_token):
            log.warning("[auth] %s – DENY: not an access token", tag)
            return False, "invalid_token"
        log.debug(
            "[auth] %s – introspecting token (len=%d) against %s",
            tag,
            len(jwt_token),
            oidc_introspection_url,
        )
        started = time.monotonic()
        try:
            async with _httpx.AsyncClient(timeout=5.0) as http:
                resp = await http.post(
                    oidc_introspection_url,
                    data={"token": jwt_token, "token_type_hint": "access_token"},
                    auth=(oidc_client_id, oidc_client_secret),
                )
                elapsed_ms = int((time.monotonic() - started) * 1000)
                body = resp.text
                log.debug(
                    "[auth] %s – introspection HTTP %s in %dms, body: %s",
                    tag,
                    resp.status_code,
                    elapsed_ms,
                    body[:300],
                )
                if resp.status_code != 200:
                    log.warning(
                        "[auth] %s – DENY: introspection returned non-200 (%s)",
                        tag,
                        resp.status_code,
                    )
                    return False, "invalid_token"
                data = resp.json()
                ok, why = check_introspection(data, oidc_allowed_clients)
                if ok:
                    log.info(
                        "[auth] %s – OK: OIDC token active sub=%s scope=%s",
                        tag,
                        data.get("sub", "?"),
                        data.get("scope", "?"),
                    )
                    return True, None
                log.warning("[auth] %s – DENY: %s", tag, why)
                return False, "invalid_token"
        except Exception as e:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            log.error(
                "[auth] %s – introspection exception after %dms: %s",
                tag,
                elapsed_ms,
                e,
            )
            return False, "invalid_token"

    def _unauthorized(reason: str | None) -> Response:
        """Build a 401. With reason="invalid_token" we add an RFC 6750
        WWW-Authenticate hint so the OAuth client runs the silent
        refresh-token flow. With reason="no_header" we deliberately
        omit the header – sending `Bearer realm="..."` would
        short-circuit Claude.ai's OAuth discovery."""
        if reason == "invalid_token":
            www = (
                'Bearer realm="whatsapp-mcp", error="invalid_token", '
                'error_description="The access token expired or is invalid"'
            )
            return Response(
                "Unauthorized",
                status_code=401,
                headers={"WWW-Authenticate": www},
            )
        return Response("Unauthorized", status_code=401)

    class RequestLogMiddleware(BaseHTTPMiddleware):
        """Logs every request that hits the app, even ones that 404 in routing."""

        async def dispatch(self, request, call_next):  # type: ignore[override]
            t0 = time.monotonic()
            log.debug(
                "→ %s %s  ip=%s  ua=%s  auth=%s",
                request.method,
                request.url.path,
                request.client.host if request.client else "?",
                request.headers.get("user-agent", "?")[:60],
                _auth_preview(request.headers.get("Authorization", "")),
            )
            try:
                response = await call_next(request)
            except Exception:
                log.exception(
                    "← %s %s – handler raised", request.method, request.url.path
                )
                raise
            dt_ms = int((time.monotonic() - t0) * 1000)
            log.debug(
                "← %s %s → %d  in %dms",
                request.method,
                request.url.path,
                response.status_code,
                dt_ms,
            )
            return response

    sse = SseServerTransport("/messages/")
    _server = mcp._lowlevel_server

    # Modern Claude.ai connects with Streamable-HTTP semantics – one
    # `initialize` then many tool calls sharing the same Mcp-Session-Id.
    # StreamableHTTPSessionManager owns the long-lived task group and
    # session map; it must be entered exactly once via `async with
    # session_manager.run():` in a Starlette lifespan. Stateless mode
    # would reject every call after the first with "Received request
    # before initialization was complete".
    import contextlib
    from collections.abc import AsyncIterator

    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

    class _AlreadySent(Response):
        """No-op response for handlers that have already streamed their
        full response via the raw ASGI `send` callable. Returning a
        regular Response would make Starlette try to send a second one
        and crash with 'response already completed'."""

        def __init__(self) -> None:
            super().__init__(content=b"", status_code=200)

        async def __call__(self, scope, receive, send):  # noqa: D401
            return

    session_manager = StreamableHTTPSessionManager(
        app=_server,
        json_response=True,
    )

    async def handle_streamable_http(request: Request):
        ok, reason = await _is_authorized(request)
        if not ok:
            log.warning("[/sse POST] denied (unauthenticated) reason=%s", reason)
            return _unauthorized(reason)
        log.debug(
            "[/sse POST] streamable-http request from %s",
            request.client.host if request.client else "?",
        )
        await session_manager.handle_request(
            request.scope, request.receive, request._send
        )
        return _AlreadySent()

    @contextlib.asynccontextmanager
    async def lifespan(_app: "Starlette") -> AsyncIterator[None]:
        async with session_manager.run():
            log.info("StreamableHTTPSessionManager started")
            yield
            log.info("StreamableHTTPSessionManager stopping")

    sessions: dict[str, float] = {}

    async def handle_sse(request: Request):
        client_ip = request.client.host if request.client else "?"
        log.info("[/sse GET] new SSE connection from %s", client_ip)
        ok, reason = await _is_authorized(request)
        if not ok:
            log.warning("[/sse GET] denied (unauthenticated) from %s reason=%s", client_ip, reason)
            return _unauthorized(reason)
        opened = time.monotonic()
        try:
            async with sse.connect_sse(
                request.scope, request.receive, request._send
            ) as streams:
                # Track the live session for visibility.
                session_id = str(id(streams))
                sessions[session_id] = opened
                log.info(
                    "[/sse GET] stream open  session=%s  active_sessions=%d",
                    session_id,
                    len(sessions),
                )
                try:
                    await _server.run(
                        streams[0], streams[1], _server.create_initialization_options()
                    )
                finally:
                    duration = int(time.monotonic() - sessions.pop(session_id, opened))
                    log.info(
                        "[/sse GET] stream closed session=%s after %ds  remaining=%d",
                        session_id,
                        duration,
                        len(sessions),
                    )
        except Exception:
            log.exception("[/sse GET] handler crashed")
            raise
        # Must return Response() – otherwise Starlette calls None() on disconnect
        # and logs "Exception in ASGI application" (MCP SDK >= 1.6 requirement)
        return Response()

    # /messages/{session_id} – authenticate too, so we get logs on those POSTs.
    async def handle_messages(scope, receive, send):  # ASGI app wrapper
        from starlette.requests import Request as _Req

        req = _Req(scope, receive=receive)
        ok, reason = await _is_authorized(req)
        if not ok:
            response = _unauthorized(reason)
            await response(scope, receive, send)
            return
        log.debug(
            "[/messages POST] session_id=%s",
            req.query_params.get("session_id", "?"),
        )
        await sse.handle_post_message(scope, receive, send)

    from starlette.middleware import Middleware

    # Pass the middleware via the constructor (rather than add_middleware
    # afterwards) so it definitely wraps the routing layer – otherwise the
    # debug request log silently misses 4xx responses produced by Starlette
    # itself (e.g. method-not-allowed on POST /sse).
    # ------------------------------------------------------------------
    # OAuth discovery endpoints (RFC 9728 + RFC 8414) – must be public
    # (no auth) so Claude.ai can bootstrap the OAuth flow.
    # ------------------------------------------------------------------
    from starlette.responses import JSONResponse

    async def handle_oauth_protected_resource(request: Request):
        log.info("[discovery] /.well-known/oauth-protected-resource hit")
        return JSONResponse({
            "resource": mcp_server_url or str(request.base_url).rstrip("/"),
            "authorization_servers": [oauth_issuer] if oauth_issuer else [],
            "bearer_methods_supported": ["header"],
            "scopes_supported": ["openid", "profile", "email"],
        })

    async def handle_oauth_authorization_server(request: Request):
        log.info("[discovery] /.well-known/oauth-authorization-server hit")
        if oauth_issuer:
            try:
                async with _httpx.AsyncClient(timeout=5.0) as http:
                    upstream = await http.get(
                        f"{oauth_issuer}/.well-known/oauth-authorization-server"
                    )
                    if upstream.status_code == 200:
                        return JSONResponse(upstream.json())
            except Exception as e:
                log.warning("[discovery] upstream fetch failed: %s", e)
        return JSONResponse({
            "issuer": oauth_issuer,
            "authorization_endpoint": f"{oauth_issuer}/api/oidc/authorization",
            "token_endpoint": f"{oauth_issuer}/api/oidc/token",
            "jwks_uri": f"{oauth_issuer}/jwks.json",
            "introspection_endpoint": f"{oauth_issuer}/api/oidc/introspection",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "scopes_supported": ["openid", "profile", "email"],
        })

    # Send access for a separate sending service (own token, never through a proxy).
    internal_token = outbound.internal_token()

    async def handle_internal_outbound(request: Request):
        if not outbound.request_allowed(request.headers, internal_token):
            log.warning("[/internal] denied")
            return JSONResponse({"error": "unauthorized"}, 401)
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return JSONResponse({"error": "expected a JSON object"}, 400)
        try:
            return JSONResponse(await to_thread.run_sync(outbound.outbound, body))
        except outbound.OutboundError as e:
            return JSONResponse({"error": str(e)}, 422)
        except outbound.OutboundUnclear as e:
            return JSONResponse({"error": str(e), "unclear": True}, 502)

    app = Starlette(
        routes=[
            # Public OAuth discovery – no auth required.
            Route("/.well-known/oauth-protected-resource", endpoint=handle_oauth_protected_resource, methods=["GET"]),
            Route("/.well-known/oauth-authorization-server", endpoint=handle_oauth_authorization_server, methods=["GET"]),
            # Streamable-HTTP (current spec) – Claude.ai uses this first.
            Route("/sse", endpoint=handle_streamable_http, methods=["POST"]),
            Route("/mcp", endpoint=handle_streamable_http, methods=["POST"]),
            # Classic SSE transport – fallback for Claude Desktop / older clients.
            Route("/sse", endpoint=handle_sse, methods=["GET"]),
            Mount("/messages/", app=handle_messages),
            *(
                [Route("/internal/outbound", endpoint=handle_internal_outbound, methods=["POST"])]
                if internal_token
                else []
            ),
        ],
        middleware=[Middleware(RequestLogMiddleware)],
        lifespan=lifespan,
    )

    port = int(os.getenv("PORT", "8000"))
    log.info("whatsapp-mcp listening on :%d (LOG_LEVEL=%s)", port, _log_level)
    uvicorn.run(app, host="0.0.0.0", port=port)


if __name__ == "__main__":
    import os
    # Neue Sprachnachrichten im Hintergrund transkribieren (nur mit WHISPER_AUTO=true).
    transcribe.start_auto_worker(whatsapp_download_media_detail)
    # Neue Fotos im Hintergrund beschreiben (nur mit DESCRIBE_AUTO=true).
    describe.start_auto_worker(whatsapp_download_media_detail)
    if os.getenv("MCP_TRANSPORT", "stdio") == "sse":
        _run_sse()
    else:
        mcp.run(transport='stdio')