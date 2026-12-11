"""Bilder aus WhatsApp-Nachrichten so aufbereiten, dass das Modell sie ansehen kann.

get_image liefert ein einzelnes Foto verkleinert als JPEG (wahlweise Ausschnitt und
gedreht), contact_sheet einen nummerierten Übersichtsbogen. Gleiches Verhalten wie die
gleichnamigen Werkzeuge im Nextcloud-MCP.
"""

from __future__ import annotations

import io
import math
import os
from collections.abc import Sequence
from dataclasses import dataclass

from PIL import Image as PILImage
from PIL import ImageDraw, ImageFont, ImageOps

try:  # HEIC von iPhones
    import pillow_heif

    pillow_heif.register_heif_opener()
except Exception:  # pragma: no cover - ohne HEIC weiter nutzbar
    pass

MAX_PX_MIN = 200
MAX_PX_MAX = 2400
MAX_PX_STANDARD = 1600
MAX_DATEI_MB = int(os.getenv("WHATSAPP_IMAGE_MAX_MB", "20"))
# Bildantworten bleiben unter ca. 1,5 MB, sonst lehnt der Client sie ab
MAX_ANTWORT_BYTES = 1_500_000

BOGEN_SPALTEN = 6
BOGEN_ZEILEN = 6
BOGEN_PRO_BLATT = BOGEN_SPALTEN * BOGEN_ZEILEN
BOGEN_ZELLE = 260

BILD_ENDUNGEN = (".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".gif", ".bmp", ".tif", ".tiff")


class BildFehler(Exception):
    pass


@dataclass
class Gerendert:
    daten: bytes
    breite: int
    hoehe: int
    orig_breite: int
    orig_hoehe: int
    aufnahme: str | None


def ist_bild(media_type: str | None, filename: str | None) -> bool:
    if media_type == "image":
        return True
    return bool(filename) and filename.lower().endswith(BILD_ENDUNGEN)


def _oeffnen(pfad: str) -> PILImage.Image:
    if not os.path.isfile(pfad):
        raise BildFehler(f"Datei nicht gefunden: {pfad}")
    groesse = os.path.getsize(pfad)
    if groesse > MAX_DATEI_MB * 1024 * 1024:
        raise BildFehler(f"Bild ist {groesse / 1048576:.1f} MB groß, erlaubt sind {MAX_DATEI_MB} MB")
    try:
        bild = PILImage.open(pfad)
        bild.load()
    except Exception as e:
        raise BildFehler(f"Datei ist kein lesbares Bild: {e}") from e
    return bild


def _aufnahmezeit(bild: PILImage.Image) -> str | None:
    try:
        exif = bild.getexif()
        wert = exif.get_ifd(0x8769).get(36867) or exif.get(306)  # DateTimeOriginal, DateTime
        if wert:
            datum, _, zeit = str(wert).partition(" ")
            return f"{datum.replace(':', '-')} {zeit}".strip()
    except Exception:
        pass
    return None


def _drehen(bild: PILImage.Image, rotate: str) -> PILImage.Image:
    bild = ImageOps.exif_transpose(bild) or bild
    if rotate in ("auto", "", None):
        return bild
    if rotate not in ("90", "180", "270"):
        raise BildFehler("rotate muss auto, 90, 180 oder 270 sein")
    # im Uhrzeigersinn wie im Nextcloud-MCP
    return bild.rotate(-int(rotate), expand=True)


def _ausschneiden(bild: PILImage.Image, crop: Sequence[float] | None) -> PILImage.Image:
    if not crop:
        return bild
    if len(crop) != 4:
        raise BildFehler("crop braucht vier Werte [x0, y0, x1, y1] in Prozent")
    x0, y0, x1, y1 = (float(v) for v in crop)
    if not (0 <= x0 < x1 <= 100 and 0 <= y0 < y1 <= 100):
        raise BildFehler("crop: 0 <= x0 < x1 <= 100 und 0 <= y0 < y1 <= 100")
    b, h = bild.size
    box = (round(b * x0 / 100), round(h * y0 / 100), round(b * x1 / 100), round(h * y1 / 100))
    if box[2] - box[0] < 8 or box[3] - box[1] < 8:
        raise BildFehler("crop ist zu klein")
    return bild.crop(box)


def _als_jpeg(bild: PILImage.Image) -> bytes:
    if bild.mode not in ("RGB", "L"):
        hintergrund = PILImage.new("RGB", bild.size, "white")
        rgba = bild.convert("RGBA")
        hintergrund.paste(rgba, mask=rgba.getchannel("A"))
        bild = hintergrund
    for qualitaet in (85, 75, 65, 55):
        puffer = io.BytesIO()
        bild.save(puffer, "JPEG", quality=qualitaet, optimize=True)
        if puffer.tell() <= MAX_ANTWORT_BYTES:
            return puffer.getvalue()
    # immer noch zu groß: weiter verkleinern
    bild = bild.resize((max(1, bild.width * 3 // 4), max(1, bild.height * 3 // 4)), PILImage.LANCZOS)
    return _als_jpeg(bild)


def rendern(
    pfad: str,
    max_px: int = MAX_PX_STANDARD,
    crop: Sequence[float] | None = None,
    rotate: str = "auto",
) -> Gerendert:
    if not (MAX_PX_MIN <= int(max_px) <= MAX_PX_MAX):
        raise BildFehler(f"max_px muss zwischen {MAX_PX_MIN} und {MAX_PX_MAX} liegen")
    bild = _oeffnen(pfad)
    aufnahme = _aufnahmezeit(bild)
    bild = _drehen(bild, rotate)
    orig_b, orig_h = bild.size
    bild = _ausschneiden(bild, crop)
    bild.thumbnail((int(max_px), int(max_px)), PILImage.LANCZOS)
    daten = _als_jpeg(bild)
    fertig = PILImage.open(io.BytesIO(daten))
    return Gerendert(daten, fertig.width, fertig.height, orig_b, orig_h, aufnahme)


def _schrift(groesse: int) -> ImageFont.ImageFont:
    for name in ("DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(name, groesse)
        except Exception:
            continue
    try:
        return ImageFont.load_default(size=groesse)
    except TypeError:  # pragma: no cover - altes Pillow
        return ImageFont.load_default()


def kontaktbogen(eintraege: Sequence[tuple[int, str | None]]) -> bytes:
    """eintraege: (Nummer, Pfad oder None, wenn das Bild nicht geladen werden konnte)."""
    if not eintraege:
        raise BildFehler("keine Bilder für den Bogen")
    spalten = min(BOGEN_SPALTEN, len(eintraege))
    zeilen = math.ceil(len(eintraege) / BOGEN_SPALTEN)
    z = BOGEN_ZELLE
    bogen = PILImage.new("RGB", (spalten * z, zeilen * z), (245, 245, 245))
    zeichnen = ImageDraw.Draw(bogen)
    schrift = _schrift(22)
    for i, (nummer, pfad) in enumerate(eintraege):
        x, y = (i % BOGEN_SPALTEN) * z, (i // BOGEN_SPALTEN) * z
        try:
            if not pfad:
                raise BildFehler("fehlt")
            bild = _drehen(_oeffnen(pfad), "auto")
            if bild.mode not in ("RGB", "L"):
                bild = bild.convert("RGB")
            bild.thumbnail((z - 8, z - 8), PILImage.LANCZOS)
            bogen.paste(bild, (x + (z - bild.width) // 2, y + (z - bild.height) // 2))
        except Exception:
            zeichnen.rectangle([x + 4, y + 4, x + z - 5, y + z - 5], outline=(180, 180, 180), width=2)
            zeichnen.text((x + z // 2, y + z // 2), "nicht ladbar", fill=(120, 120, 120),
                          font=_schrift(18), anchor="mm")
        marke = str(nummer)
        l, o, r, u = zeichnen.textbbox((0, 0), marke, font=schrift)
        zeichnen.rectangle([x + 4, y + 4, x + 4 + (r - l) + 12, y + 4 + (u - o) + 10], fill=(0, 0, 0))
        zeichnen.text((x + 10 - l, y + 9 - o), marke, fill=(255, 255, 255), font=schrift)
    return _als_jpeg(bogen)
