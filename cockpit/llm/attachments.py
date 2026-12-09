"""Anhänge im Analysten-Chat: Bilder (Screenshots), PDF, Excel und CSV prüfen, speichern, fürs Modell aufbereiten.

Das Panel schickt Anhänge als Base64 mit der Frage (Bilder vorher im Browser verkleinert). Hier wird der Typ an den
Dateibytes geprüft, nicht am Dateinamen, dazu Größe und Anzahl. Ablage unter data/chat-uploads/<thread>/.

Ans Modell gehen die Anhänge nur mit der Frage, zu der sie gehören:
- Bilder als Bild-Blöcke,
- PDF als Dokument-Block (das Modell sieht Text und Seitenbild),
- Excel und CSV als Text (Blatt für Blatt, tabulatorgetrennt, gekürzt auf MAX_TABLE_CHARS).
Im späteren Verlauf steht nur ein Hinweis „[Datei „…“ (Kennung …)]“. Braucht der Analyst eine Datei erneut, liest er
sie mit dem Werkzeug read_chat_file, statt dass jede Folgefrage alle Dateien wieder mitschickt.
"""
from __future__ import annotations

import base64
import csv
import datetime as dt
import io
import re
import uuid
import zipfile
from pathlib import Path
from typing import Any

from ..config import BASE_DIR

UPLOAD_DIR = BASE_DIR / "data" / "chat-uploads"
MAX_FILES = 4
MAX_BYTES = {"image": 4_500_000, "pdf": 20_000_000, "excel": 10_000_000, "csv": 5_000_000}  # Anthropic: Bild 5 MB, PDF 32 MB je Anfrage
MAX_TABLE_CHARS = 60_000
MAX_ROWS_PER_SHEET = 400
MAX_COLS = 40
_EXT = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif", "application/pdf": "pdf", "excel": "xlsx", "csv": "csv"}
_FILE = re.compile(r"^[0-9a-f]{32}\.(png|jpg|webp|gif|pdf|xlsx|csv)$")
IMAGE_TYPES = {"image/png", "image/jpeg", "image/webp", "image/gif"}


class AttachmentError(ValueError):
    pass


def _sniff(raw: bytes, name: str) -> tuple[str, str] | None:
    """(kind, media_type) aus den Dateibytes; CSV zusätzlich nur bei passender Endung."""
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image", "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image", "image/jpeg"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image", "image/webp"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image", "image/gif"
    if raw.startswith(b"%PDF-"):
        return "pdf", "application/pdf"
    if raw.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                if "xl/workbook.xml" in z.namelist():
                    return "excel", "excel"
        except zipfile.BadZipFile:
            return None
        return None
    if raw.startswith(b"\xd0\xcf\x11\xe0"):
        raise AttachmentError("Alte Excel-Datei (.xls): bitte als .xlsx speichern")
    if name.lower().endswith((".csv", ".txt", ".tsv")) and b"\x00" not in raw[:4096]:
        return "csv", "csv"
    return None


def _safe_thread(thread: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", thread)[:64] or "x"


def _clean_name(name: Any, fallback: str) -> str:
    name = re.sub(r"[\x00-\x1f/\\\\]", "", str(name or "")).strip()[:120]
    return name or fallback


def decode(items: Any) -> list[dict[str, Any]]:
    """Body-Feld files/images = [{"data": "<base64 oder data:-URL>", "name": "Datei.xlsx"}, …] prüfen.
    Liefert [{"kind", "media_type", "raw", "name"}]."""
    if not items:
        return []
    if not isinstance(items, list):
        raise AttachmentError("Anhänge als Liste erwartet")
    if len(items) > MAX_FILES:
        raise AttachmentError(f"Höchstens {MAX_FILES} Anhänge je Nachricht")
    out = []
    for it in items:
        data = it.get("data") if isinstance(it, dict) else None
        if not isinstance(data, str) or not data:
            raise AttachmentError("Anhang ohne Inhalt")
        if data.startswith("data:"):
            data = data.split(",", 1)[-1]
        try:
            raw = base64.b64decode(data, validate=True)
        except Exception:
            raise AttachmentError("Anhang ist nicht lesbar") from None
        name = it.get("name") if isinstance(it, dict) else None
        found = _sniff(raw, str(name or ""))
        if found is None:
            raise AttachmentError("Unterstützt sind Bilder (PNG, JPEG, WebP, GIF), PDF, Excel (.xlsx) und CSV")
        kind, media_type = found
        if len(raw) > MAX_BYTES[kind]:
            raise AttachmentError(f"Datei zu groß (max. {MAX_BYTES[kind] // 1_000_000} MB für {kind.upper() if kind != 'image' else 'Bilder'})")
        default = {"image": "Screenshot", "pdf": "Dokument.pdf", "excel": "Tabelle.xlsx", "csv": "Tabelle.csv"}[kind]
        out.append({"kind": kind, "media_type": media_type, "raw": raw, "name": _clean_name(name, default)})
    return out


def store(thread: str, items: list[dict[str, Any]]) -> list[dict[str, str]]:
    folder = UPLOAD_DIR / _safe_thread(thread)
    folder.mkdir(parents=True, exist_ok=True)
    stored = []
    for it in items:
        file = f"{uuid.uuid4().hex}.{_EXT[it['media_type']]}"
        (folder / file).write_bytes(it["raw"])
        stored.append({"file": file, "name": it["name"], "kind": it["kind"]})
    return stored


def entries(attachments: Any) -> list[dict[str, str]]:
    """Gespeicherte Einträge einer Nachricht vereinheitlichen (ältere Nachrichten: nur Dateinamen von Bildern)."""
    out = []
    for a in attachments or []:
        if isinstance(a, str):
            out.append({"file": a, "name": "Screenshot", "kind": "image"})
        elif isinstance(a, dict) and a.get("file"):
            out.append({"file": a["file"], "name": a.get("name") or a["file"], "kind": a.get("kind") or "image"})
    return out


def path_for(thread: str, file: str) -> Path | None:
    if not _FILE.match(file or ""):
        return None
    p = UPLOAD_DIR / _safe_thread(thread) / file
    return p if p.is_file() else None


# --- Text aus Tabellen und PDFs -------------------------------------------------------------------------------------

def _cell(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, dt.datetime):
        return v.strftime("%Y-%m-%d %H:%M") if (v.hour or v.minute) else v.strftime("%Y-%m-%d")
    if isinstance(v, dt.date):
        return v.isoformat()
    if isinstance(v, float):
        return f"{v:.6g}" if abs(v) < 1e15 else str(v)
    return re.sub(r"\s+", " ", str(v)).strip()[:200]


def _rows_text(rows, budget: int) -> tuple[list[str], int, bool]:
    lines, n_rows, cut = [], 0, False
    for row in rows:
        vals = [_cell(v) for v in list(row)[:MAX_COLS]]
        while vals and vals[-1] == "":
            vals.pop()
        if not vals:
            continue
        n_rows += 1
        if n_rows > MAX_ROWS_PER_SHEET or budget <= 0:
            cut = True
            continue
        line = "\t".join(vals)
        budget -= len(line) + 1
        lines.append(line)
    return lines, n_rows, cut


def excel_text(raw: bytes, name: str) -> str:
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    parts = [f"Excel-Datei „{name}“ (Werte, Formeln bereits berechnet; tabulatorgetrennt; leere Zeilen weggelassen):"]
    budget = MAX_TABLE_CHARS
    for ws in wb.worksheets:
        lines, n_rows, cut = _rows_text(ws.iter_rows(values_only=True), budget)
        budget -= sum(len(x) + 1 for x in lines)
        parts.append(f"\n## Blatt „{ws.title}“ ({n_rows} Zeilen mit Inhalt)")
        parts.extend(lines)
        if cut:
            parts.append(f"[… gekürzt: {n_rows - len(lines)} weitere Zeilen nicht übertragen]")
    wb.close()
    return "\n".join(parts)


def csv_text(raw: bytes, name: str) -> str:
    for enc in ("utf-8-sig", "cp1252"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=";,\t|")
    except csv.Error:
        dialect = csv.excel
    lines, n_rows, cut = _rows_text(csv.reader(io.StringIO(text), dialect), MAX_TABLE_CHARS)
    out = [f"CSV-Datei „{name}“ ({n_rows} Zeilen mit Inhalt, tabulatorgetrennt):", *lines]
    if cut:
        out.append(f"[… gekürzt: {n_rows - len(lines)} weitere Zeilen nicht übertragen]")
    return "\n".join(out)


def pdf_text(raw: bytes, name: str) -> str:
    try:
        from pypdf import PdfReader
    except ImportError:
        return f"PDF „{name}“: Textauszug nicht möglich (pypdf fehlt)."
    reader = PdfReader(io.BytesIO(raw))
    parts, budget = [f"PDF „{name}“ ({len(reader.pages)} Seiten), Textauszug:"], MAX_TABLE_CHARS
    for i, page in enumerate(reader.pages, 1):
        t = (page.extract_text() or "").strip()
        if not t:
            continue
        chunk = f"\n--- Seite {i} ---\n{t}"
        if len(chunk) > budget:
            parts.append(chunk[:budget] + "\n[… gekürzt]")
            break
        parts.append(chunk)
        budget -= len(chunk)
    return "\n".join(parts)


def as_text(kind: str, raw: bytes, name: str) -> str:
    if kind == "excel":
        return excel_text(raw, name)
    if kind == "csv":
        return csv_text(raw, name)
    if kind == "pdf":
        return pdf_text(raw, name)
    raise AttachmentError("Für Bilder gibt es keinen Textauszug")


def for_model(items: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Neutrales Format für client.run_with_tools: [{"type": "image"|"pdf"|"text", …}]."""
    out: list[dict[str, str]] = []
    for it in items:
        if it["kind"] == "image":
            out.append({"type": "image", "media_type": it["media_type"], "data": base64.b64encode(it["raw"]).decode()})
        elif it["kind"] == "pdf":
            out.append({"type": "pdf", "name": it["name"], "data": base64.b64encode(it["raw"]).decode()})
        else:
            try:
                out.append({"type": "text", "text": as_text(it["kind"], it["raw"], it["name"])})
            except Exception as exc:
                out.append({"type": "text", "text": f"Datei „{it['name']}“ konnte nicht gelesen werden: {str(exc)[:200]}"})
    return out


def note(entry: dict[str, str]) -> str:
    """Hinweis im Verlauf für ältere Nachrichten."""
    if entry["kind"] == "image":
        return "[Screenshot]"
    return f"[Datei „{entry['name']}“, Kennung {entry['file']}; bei Bedarf mit read_chat_file erneut lesen]"


def read_stored(thread: str, file: str) -> str:
    p = path_for(thread, file)
    if p is None:
        raise AttachmentError("Datei nicht gefunden")
    kind = {"xlsx": "excel", "csv": "csv", "pdf": "pdf"}.get(p.suffix.lstrip("."))
    if kind is None:
        raise AttachmentError("Bilder kann read_chat_file nicht lesen")
    return as_text(kind, p.read_bytes(), file)
