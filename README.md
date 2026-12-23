# WhatsApp MCP Server

This is a Model Context Protocol (MCP) server for WhatsApp.

With this you can search and read your personal Whatsapp messages (including images, videos, documents, and audio messages), search your contacts and send messages to either individuals or groups. You can also send media files including images, videos, documents, and audio messages.

It connects to your **personal WhatsApp account** directly via the Whatsapp web multidevice API (using the [whatsmeow](https://github.com/tulir/whatsmeow) library). All your messages are stored locally in a SQLite database and only sent to an LLM (such as Claude) when the agent accesses them through tools (which you control).

Here's an example of what you can do when it's connected to Claude.

![WhatsApp MCP](./example-use.png)

> To get updates on this and other projects I work on [enter your email here](https://docs.google.com/forms/d/1rTF9wMBTN0vPfzWuQa2BjfGKdKIpTbyeKxhPMcEzgyI/preview)

> *Caution:* as with many MCP servers, the WhatsApp MCP is subject to [the lethal trifecta](https://simonwillison.net/2025/Jun/16/the-lethal-trifecta/). This means that project injection could lead to private data exfiltration.

## Installation

### Prerequisites

- Go
- Python 3.6+
- Anthropic Claude Desktop app (or Cursor)
- UV (Python package manager), install with `curl -LsSf https://astral.sh/uv/install.sh | sh`
- FFmpeg (_optional_) - Only needed for audio messages. If you want to send audio files as playable WhatsApp voice messages, they must be in `.ogg` Opus format. With FFmpeg installed, the MCP server will automatically convert non-Opus audio files. Without FFmpeg, you can still send raw audio files using the `send_file` tool.

### Steps

1. **Clone this repository**

   ```bash
   git clone https://github.com/lharries/whatsapp-mcp.git
   cd whatsapp-mcp
   ```

2. **Run the WhatsApp bridge**

   Navigate to the whatsapp-bridge directory and run the Go application:

   ```bash
   cd whatsapp-bridge
   go run main.go
   ```

   The first time you run it, you will be prompted to scan a QR code. Scan the QR code with your WhatsApp mobile app to authenticate.

   After approximately 20 days, you will might need to re-authenticate.

3. **Connect to the MCP server**

   Copy the below json with the appropriate {{PATH}} values:

   ```json
   {
     "mcpServers": {
       "whatsapp": {
         "command": "{{PATH_TO_UV}}", // Run `which uv` and place the output here
         "args": [
           "--directory",
           "{{PATH_TO_SRC}}/whatsapp-mcp/whatsapp-mcp-server", // cd into the repo, run `pwd` and enter the output here + "/whatsapp-mcp-server"
           "run",
           "main.py"
         ]
       }
     }
   }
   ```

   For **Claude**, save this as `claude_desktop_config.json` in your Claude Desktop configuration directory at:

   ```
   ~/Library/Application Support/Claude/claude_desktop_config.json
   ```

   For **Cursor**, save this as `mcp.json` in your Cursor configuration directory at:

   ```
   ~/.cursor/mcp.json
   ```

4. **Restart Claude Desktop / Cursor**

   Open Claude Desktop and you should now see WhatsApp as an available integration.

   Or restart Cursor.

### Windows Compatibility

If you're running this project on Windows, be aware that `go-sqlite3` requires **CGO to be enabled** in order to compile and work properly. By default, **CGO is disabled on Windows**, so you need to explicitly enable it and have a C compiler installed.

#### Steps to get it working:

1. **Install a C compiler**  
   We recommend using [MSYS2](https://www.msys2.org/) to install a C compiler for Windows. After installing MSYS2, make sure to add the `ucrt64\bin` folder to your `PATH`.  
   → A step-by-step guide is available [here](https://code.visualstudio.com/docs/cpp/config-mingw).

2. **Enable CGO and run the app**

   ```bash
   cd whatsapp-bridge
   go env -w CGO_ENABLED=1
   go run main.go
   ```

Without this setup, you'll likely run into errors like:

> `Binary was compiled with 'CGO_ENABLED=0', go-sqlite3 requires cgo to work.`

## Authentifizierung (HTTP-Transport)

Zugang gibt es mit dem statischen Bearer-Token (`MCP_API_KEY`) oder mit einem OIDC-Token, das per
Introspection geprüft wird. Ein OIDC-Token gilt nur, wenn die Introspection es als aktiv meldet **und** es
für den eigenen Client (`OIDC_CLIENT_ID`) ausgestellt wurde. Tokens anderer Clients desselben Ausstellers
werden mit 401 abgelehnt, ebenso Refresh-Tokens. Mit `OIDC_ALLOWED_CLIENT_IDS` (kommagetrennt) lässt sich
eine eigene Liste angenommener Clients setzen; sie ersetzt den Standard.

## Architecture Overview

This application consists of two main components:

1. **Go WhatsApp Bridge** (`whatsapp-bridge/`): A Go application that connects to WhatsApp's web API, handles authentication via QR code, and stores message history in SQLite. It serves as the bridge between WhatsApp and the MCP server.

2. **Python MCP Server** (`whatsapp-mcp-server/`): A Python server implementing the Model Context Protocol (MCP), which provides standardized tools for Claude to interact with WhatsApp data and send/receive messages.

### Data Storage

- All message history is stored in a SQLite database within the `whatsapp-bridge/store/` directory
- Downloaded media is stored per message in `whatsapp-bridge/store/<chat>/<message id>/<file name>` and reused only if its SHA-256 matches the message
- The database maintains tables for chats and messages
- Messages are indexed for efficient searching and retrieval

## Usage

Once connected, you can interact with your WhatsApp contacts through Claude, leveraging Claude's AI capabilities in your WhatsApp conversations.

### MCP Tools

Claude can access the following tools to interact with WhatsApp:

- **search_contacts**: Search for contacts by name or phone number
- **list_messages**: Retrieve messages with optional filters and context
- **list_chats**: List available chats with metadata
- **get_chat**: Get information about a specific chat
- **get_direct_chat_by_contact**: Find a direct chat with a specific contact
- **get_contact_chats**: List all chats involving a specific contact
- **get_last_interaction**: Get the most recent message with a contact
- **get_message_context**: Retrieve context around a specific message
- **send_message**: Send a WhatsApp message to a specified phone number or group JID
- **send_file**: Send a file (image, video, raw audio, document) to a specified recipient – from a path (`media_path`) or a URL such as a file-relay link (`media_url`)
- **send_audio_message**: Send an audio file as a WhatsApp voice message (requires the file to be an .ogg opus file or ffmpeg must be installed)
- **download_media**: Download media from a WhatsApp message; returns the local file path and (with a relay token) a short-lived `download_url`
- **transcribe_audio**: Transcribe a voice message with the self-hosted whisper-service; the transcript is stored and shown as `transcript` on audio messages
- **describe_image**: Describe a photo in German with the Claude API (what it shows plus legible text); the description is stored and shown as `description` on image messages
- **describe_document**: Summarize a document (PDF, Word, Excel, PowerPoint, OpenDocument, text) in German with the Claude API (type, summary, key data); stored and shown as `description` on document messages
- **get_image**: Look at a photo from a message as an image (scaled JPEG, optional `crop` in percent and `rotate`), e.g. to read type plates
- **contact_sheet**: Numbered overview sheet of the photos in a chat (36 per sheet) with a table of `message_id`s for `get_image`

### Media Handling Features

The MCP server supports both sending and receiving various media types:

#### Media Sending

You can send various media types to your WhatsApp contacts:

- **Images, Videos, Documents**: Use the `send_file` tool to share any supported media type.
- **Voice Messages**: Use the `send_audio_message` tool to send audio files as playable WhatsApp voice messages.
  - For optimal compatibility, audio files should be in `.ogg` Opus format.
  - With FFmpeg installed, the system will automatically convert other audio formats (MP3, WAV, etc.) to the required format.
  - Without FFmpeg, you can still send raw audio files using the `send_file` tool, but they won't appear as playable voice messages.

#### Media Downloading

By default, just the metadata of the media is stored in the local database. The message will indicate that media was sent. To access this media you need to use the download_media tool which takes the `message_id` and `chat_jid` (which are shown when printing messages containing the meda), this downloads the media and then returns the file path which can be then opened or passed to another tool.

#### Medien über den File-Relay weitergeben

Lokale Pfade nützen außerhalb der WhatsApp-Container nichts. Deshalb arbeiten
`download_media` und `send_file` mit dem zentralen File-Relay (Repo `file-relay`):

- **`download_media(message_id, chat_jid, as_link=True)`** lädt das Medium über die
  Bridge herunter, legt es im Relay ab (`quelle=whatsapp-mcp`) und liefert zusätzlich
  `download_url`, `expires_in_seconds`, `mime_type`, `size` und einen Hinweis zur
  Weitergabe: Paperless `post_document(url=…)`, Nextcloud `upload_from_url(url=…)`,
  Mail `attach_from` (url), HERO `hero_upload_document(source_url=…)`. Ohne Token oder
  mit `as_link=False` kommt wie bisher nur `file_path` (plus `link_error`).
- **`send_file(recipient, media_path=None, media_url=None)`**: entweder ein Pfad, den
  die Bridge lesen kann, oder eine URL. Die Datei wird abgeholt, nach
  `/app/store/relay-tmp/<id>/` geschrieben, gesendet und danach gelöscht.
  - nur `https://`; Links auf `RELAY_PUBLIC_HOST` werden intern über
    `RELAY_INTERN_URL` (http im Docker-Netz) geholt
  - andere Hosts werden per DNS aufgelöst, private/interne Adressen abgelehnt;
    Weiterleitungen werden einzeln geprüft (höchstens 5)
  - Größenlimit `WHATSAPP_MEDIA_MAX_MB` (Standard 100) beim Streamen
  - Dateiname aus `Content-Disposition` (`filename*` zuerst), sonst aus dem letzten
    Pfadsegment; fehlt die Endung, wird sie aus dem `Content-Type` abgeleitet. Die
    Endung entscheidet, ob WhatsApp ein Bild, Video, Audio oder Dokument bekommt.

MCP-Container und Bridge teilen sich das Volume `whatsapp-store`, beide unter
`/app/store`. Pfade der Bridge sind deshalb im MCP-Container gültig und umgekehrt.

| Variable | Standard | Zweck |
|---|---|---|
| `RELAY_INTERN_URL` | `http://file-relay:8000` | Relay im gemeinsamen Docker-Netz |
| `RELAY_INTERN_TOKEN` (oder `RELAY_INTERN_TOKEN_FILE`) | – | Token für `/intern/ablegen`; ohne Token keine Links |
| `RELAY_PUBLIC_HOST` | `relay.bay-ram.de` | URLs auf diesen Host werden intern geholt |
| `WHATSAPP_MEDIA_MAX_MB` | `100` | Größenlimit für `send_file(media_url=…)` |
| `WHATSAPP_IMAGE_MAX_MB` | `20` | Größenlimit für `get_image` und `contact_sheet` |
| `WHATSAPP_MEDIA_TMP_DIR` | `<Verzeichnis von WHATSAPP_DB_PATH>/relay-tmp` | Zwischenablage für abgeholte Dateien; muss für die Bridge unter demselben Pfad lesbar sein |

`RELAY_INTERN_TOKEN_FILE=/run/secrets/…` wird beim Start von `env-secrets.sh`
geladen (Entrypoint von `Dockerfile.mcp`). Der MCP-Container muss im selben
Docker-Netz wie `file-relay` hängen.

#### Sprachnachrichten transkribieren (Whisper)

Sprachnachrichten (`media_type: "audio"`) bekommen in `list_messages`,
`get_message_context` und `get_last_interaction` ein Feld `transcript`: der Text
aus dem whisper-service oder `null`, solange es keinen gibt.

- **`transcribe_audio(message_id, chat_jid, initial_prompt=None, force=False)`** lädt
  die Sprachnachricht über die Bridge, reicht sie bei `POST {WHISPER_URL}/api/transcribe`
  ein und wartet auf `GET /api/jobs/<id>`. Ergebnis `status`: `done` (mit
  `transcript`, `language`, `duration`), `pending` (Whisper rechnet noch, später mit
  denselben Argumenten erneut aufrufen; es wird nichts doppelt eingereicht) oder
  `error` (mit Grund, z. B. Download-Fehler der Bridge).
- Mit **`WHISPER_AUTO=true`** transkribiert ein Hintergrund-Thread neue
  Sprachnachrichten selbst. Abrufe wie der Memory-Sync sehen den Inhalt dann direkt
  in `list_messages`, ohne Extra-Aufruf. Pro Nachricht höchstens
  `WHISPER_AUTO_MAX_ATTEMPTS` Versuche.
- Transkripte liegen in `transcripts.db` neben `messages.db` (eigene Datei, die
  Datenbank der Bridge bleibt unverändert).

| Variable | Standard | Zweck |
|---|---|---|
| `WHISPER_URL` | `http://whisper-service:5000` | whisper-service im gemeinsamen Docker-Netz |
| `WHISPER_BEARER` (oder `WHISPER_BEARER_FILE`) | – | API-Token des whisper-service (Seite `/tokens`); ohne Token keine Transkription |
| `WHISPER_MODEL` | Server-Standard | z. B. `large-v3`, `medium` |
| `WHISPER_INITIAL_PROMPT` | – | Fachvokabular für alle Aufträge |
| `WHISPER_TIMEOUT` | `240` | Sekunden, die `transcribe_audio` höchstens wartet |
| `WHISPER_AUTO` | `false` | neue Sprachnachrichten automatisch transkribieren |
| `WHISPER_AUTO_INTERVAL` | `60` | Sekunden zwischen zwei Durchläufen |
| `WHISPER_AUTO_MAX_AGE_HOURS` | `72` | nur Nachrichten aus diesem Zeitraum |
| `WHISPER_AUTO_MAX_ATTEMPTS` | `3` | Versuche je Nachricht |

Der MCP-Container muss im selben Docker-Netz wie `whisper-service` hängen.

#### Fotos beschreiben und Dokumente zusammenfassen (Claude-API)

Fotos (`media_type: "image"`) bekommen in `list_messages`, `get_message_context`
und `get_last_interaction` ein Feld `description`: ein bis drei Sätze, was zu sehen
ist, und darunter `Text:` mit dem lesbaren Inhalt (Firmen, Beträge, Daten, Nummern,
Typenschilder), oder `null`, solange es keine gibt.

- **`describe_image(message_id, chat_jid, force=False)`** lädt das Foto über die
  Bridge, verkleinert es (längste Kante `DESCRIBE_MAX_PX`) und schickt es an die
  Claude-API. Eine Bildunterschrift aus dem Chat geht als Kontext mit. Ergebnis
  `status`: `done` (mit `description`, `model`), `pending` (wird gerade beschrieben)
  oder `error` (mit Grund). Lehnt das Modell ab, springt serverseitig ein anderes
  ein (`fallbacks: "default"`); lehnen alle ab, wird das als Fehler gespeichert.
- Mit **`DESCRIBE_AUTO=true`** beschreibt ein Hintergrund-Thread neue Fotos selbst.
  Status-Meldungen (`status@broadcast`) bleiben außen vor
  (`DESCRIBE_AUTO_SKIP_STATUS=false` schaltet das ab). Pro Foto höchstens
  `DESCRIBE_AUTO_MAX_ATTEMPTS` Versuche.
- **Dokumente** (`media_type: "document"`) bekommen dasselbe Feld `description`:
  eine Zeile `Art:` (Dokumentart, Aussteller, Datum), zwei bis fünf Sätze
  Zusammenfassung und `Kerndaten:` (Beträge, Fristen, Nummern, Objekte, Produkte,
  Kennwerte). **`describe_document(message_id, chat_jid, force=False)`** erzeugt sie
  einzeln; mit `DESCRIBE_AUTO=true` laufen neue Dokumente automatisch mit
  (`DESCRIBE_DOCUMENTS=false` schaltet das ab).
  - PDF geht direkt an die API (auch Scans); längere PDFs nur mit den ersten
    `DESCRIBE_DOC_MAX_PAGES` Seiten, das steht dann in der Zusammenfassung.
  - Word (`.docx`), Excel (`.xlsx`), PowerPoint (`.pptx`), OpenDocument
    (`.odt/.ods/.odp`) und Textdateien (`.txt`, `.csv`, `.html`, …) werden lokal zu
    Text ausgelesen; davon gehen höchstens `DESCRIBE_DOC_MAX_CHARS` Zeichen an die API.
  - Als Datei geschickte Bilder (`.jpg`, `.heic`, …) laufen wie Fotos.
  - Nicht ausgewertet: alte Binärformate (`.doc`, `.xls`), Archive, Videos, Audio.
- Beschreibungen liegen in `descriptions.db` neben `messages.db`.
- Die Fotos und Dokumente gehen dabei an die Claude-API von Anthropic.

| Variable | Standard | Zweck |
|---|---|---|
| `ANTHROPIC_API_KEY` (oder `ANTHROPIC_API_KEY_FILE`) | – | API-Key; ohne Key keine Beschreibung |
| `DESCRIBE_MODEL` | `claude-opus-5-5` | Modell |
| `DESCRIBE_EFFORT` | Modell-Standard | `low`, `medium` oder `high` |
| `DESCRIBE_MAX_PX` | `1568` | längste Bildkante, die an die API geht |
| `DESCRIBE_AUTO` | `false` | neue Fotos automatisch beschreiben |
| `DESCRIBE_AUTO_INTERVAL` | `60` | Sekunden zwischen zwei Durchläufen |
| `DESCRIBE_AUTO_MAX_AGE_HOURS` | `72` | nur Nachrichten aus diesem Zeitraum |
| `DESCRIBE_AUTO_MAX_ATTEMPTS` | `3` | Versuche je Foto |
| `DESCRIBE_AUTO_SKIP_STATUS` | `true` | Status-Meldungen auslassen |
| `DESCRIBE_DOCUMENTS` | `true` | Dokumente automatisch mit auswerten |
| `DESCRIBE_DOC_MAX_PAGES` | `30` | PDF-Seiten, die an die API gehen |
| `DESCRIBE_DOC_MAX_MB` | `40` | größte Datei, die ausgewertet wird |
| `DESCRIBE_DOC_MAX_CHARS` | `100000` | Zeichen ausgelesenen Texts, die an die API gehen |

#### Kopplung per Telefonnummer (Bridge)

Statt den QR-Code aus dem Log abzufotografieren, kann die Bridge einen
8-stelligen Kopplungscode anfordern (whatsmeow `PairPhone`). Dafür
`WHATSAPP_PAIR_PHONE` setzen, internationale Nummer ohne `+` oder `00`,
z. B. `WHATSAPP_PAIR_PHONE=491512345678` (Leerzeichen, `+` und Bindestriche
werden entfernt). Die Variable wirkt nur, solange im Volume noch kein Gerät
gekoppelt ist; bei einem gekoppelten Gerät verbindet sich die Bridge wie bisher.

1. Variable setzen und die Bridge neu starten (bei einer abgemeldeten Sitzung
   vorher `whatsapp.db` im Store sichern und entfernen).
2. Code holen, entweder aus dem Log (`docker logs whatsapp-bridge`, Block
   `WHATSAPP PAIRING CODE: ABCD-1234`) oder über den Endpunkt:
   `docker exec whatsapp-bridge wget -qO- 'http://localhost:8080/api/pairing?format=text'`
3. In der WhatsApp-(Business-)App auf dem Handy mit dieser Nummer:
   Android ⋮ → **Verknüpfte Geräte**, iPhone **Einstellungen** →
   **Verknüpfte Geräte** → **Gerät verknüpfen** → unten **Stattdessen mit Telefonnummer verknüpfen** →
   Code eingeben. Meist kommt zusätzlich eine Benachrichtigung
   „Code eingeben“, die direkt zu diesem Feld führt.

Der Code gilt, solange die Bridge auf die Kopplung wartet (etwa 2 bis 3 Minuten).
Danach beendet sie sich mit „Timeout waiting for pairing“, Docker startet sie
neu (`restart: unless-stopped`) und sie fordert einen neuen Code an. Schlägt die
Anforderung fehl (z. B. falsche Nummer), zeigt die Bridge wie bisher den QR-Code.

`GET /api/pairing` (Port 8080, kein Traefik-Router, nur im Docker-Netz) liefert JSON:

| Feld | Bedeutung |
|------|-----------|
| `status` | `starting`, `waiting`, `paired`, `timeout`, `error`, `logged_out` |
| `method` | `phone` oder `qr` |
| `pair_code` | Kopplungscode `XXXX-XXXX` (nur bei `phone`) |
| `qr` | aktueller QR-Inhalt als Rohtext, z. B. für `qrencode -t ansiutf8` |
| `qr_expires_at` | wann der QR-Inhalt wechselt |
| `error` | letzter Fehler |

Mit `?format=text` kommt nur der Code (ohne Telefonnummer: der QR-Rohtext) als
Klartext. Der REST-Server startet dafür schon vor der Anmeldung; `/api/send`
und `/api/download` antworten bis zur Kopplung mit Fehlern.

#### Medien-Download (Bridge)

Die Bridge speichert zu jedem Medium den `direct_path`, den WhatsApp mitschickt,
und lädt darüber herunter. Für ältere Nachrichten ohne gespeicherten Pfad wird er
aus der URL abgeleitet, **mit** Query-String (`oh`/`oe`-Signatur): ohne ihn
antwortet das WhatsApp-CDN mit 403. Medien, die WhatsApp nicht mehr vorhält
(nach einigen Wochen), lassen sich weiterhin nicht laden. Fehlertexte der Bridge
gibt `download_media` jetzt im Feld `message` weiter.

Tests: `cd whatsapp-mcp-server && uv run --group dev pytest -q`, Bridge: `cd whatsapp-bridge && go test ./...`

## Technical Details

1. Claude sends requests to the Python MCP server
2. The MCP server queries the Go bridge for WhatsApp data or directly to the SQLite database
3. The Go accesses the WhatsApp API and keeps the SQLite database up to date
4. Data flows back through the chain to Claude
5. When sending messages, the request flows from Claude through the MCP server to the Go bridge and to WhatsApp

## Troubleshooting

- If you encounter permission issues when running uv, you may need to add it to your PATH or use the full path to the executable.
- Make sure both the Go application and the Python server are running for the integration to work properly.

### Authentication Issues

- **QR Code Not Displaying**: If the QR code doesn't appear, try restarting the authentication script. If issues persist, check if your terminal supports displaying QR codes, read the raw QR string from `GET /api/pairing`, or pair by phone number with `WHATSAPP_PAIR_PHONE` (see „Kopplung per Telefonnummer“).
- **WhatsApp Already Logged In**: If your session is already active, the Go bridge will automatically reconnect without showing a QR code.
- **Device Limit Reached**: WhatsApp limits the number of linked devices. If you reach this limit, you'll need to remove an existing device from WhatsApp on your phone (Settings > Linked Devices).
- **No Messages Loading**: After initial authentication, it can take several minutes for your message history to load, especially if you have many chats.
- **WhatsApp Out of Sync**: If your WhatsApp messages get out of sync with the bridge, delete both database files (`whatsapp-bridge/store/messages.db` and `whatsapp-bridge/store/whatsapp.db`) and restart the bridge to re-authenticate.

For additional Claude Desktop integration troubleshooting, see the [MCP documentation](https://modelcontextprotocol.io/quickstart/server#claude-for-desktop-integration-issues). The documentation includes helpful tips for checking logs and resolving common issues.
