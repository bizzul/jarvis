"""I file che Jarvis prepara: un documento in PDF o Word, un foglio di calcolo.

Il contenuto arriva a blocchi (testo e tabelle), gli stessi dei rapporti: qui diventa un file vero,
che resta in data/files e si scarica dalla pagina «Compiti»."""

import html
import io
import logging
import re
import sqlite3
import threading
import time
import unicodedata
from pathlib import Path

log = logging.getLogger("jarvis.files")

KINDS = {"pdf": ("pdf", "application/pdf"), "word": ("docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
         "sheet": ("xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")}
SCHEMA = "CREATE TABLE IF NOT EXISTS files (id INTEGER PRIMARY KEY, at REAL NOT NULL, title TEXT NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL, size INTEGER NOT NULL)"
NUMBER = re.compile(r"^-?\d{1,3}(?:['’ ]?\d{3})*(?:[.,]\d+)?$|^-?\d+(?:[.,]\d+)?$")
STYLE = """
@page { size: A4; }
body { font: 11pt/1.5 -apple-system, "Helvetica Neue", "Liberation Sans", Arial, sans-serif; color: #1a1a1a; margin: 0; }
h1 { font-size: 22pt; line-height: 1.2; margin: 0 0 4mm; }
.when { color: #777; font-size: 9pt; margin-bottom: 8mm; }
h2 { font-size: 13pt; margin: 8mm 0 2mm; break-after: avoid; }
p { margin: 0 0 3mm; }
table { border-collapse: collapse; width: 100%; margin: 2mm 0 5mm; font-size: 9.5pt; }
th, td { border: 0.3pt solid #bbb; padding: 1.6mm 2mm; text-align: left; vertical-align: top; }
th { background: #f0f0f0; }
tr { break-inside: avoid; }
a { color: #1a1a1a; }
"""


def slug(title: str) -> str:
    plain = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()
    return re.sub(r"[^A-Za-z0-9]+", "-", plain).strip("-")[:60] or "file"


def flat(blocks: list[dict]) -> list[dict]:
    """Solo testo e tabelle: le schede prodotto dei rapporti diventano una tabella."""
    out = []
    for b in blocks or []:
        if not isinstance(b, dict):
            continue
        head = str(b.get("heading") or "").strip()
        if b.get("kind") == "table" and b.get("columns"):
            cols = [str(c) for c in b["columns"]]
            rows = [[str(c) for c in r][:len(cols)] + [""] * (len(cols) - len(r)) for r in b.get("rows") or [] if isinstance(r, list)]
            out.append({"kind": "table", "heading": head, "columns": cols, "rows": rows})
        elif b.get("kind") == "products" and b.get("items"):
            rows = [[str(i.get("name") or ""), str(i.get("price") or ""), "; ".join(i.get("pros") or []), "; ".join(i.get("cons") or []),
                     str(i.get("note") or ""), str(i.get("link") or "")] for i in b["items"] if isinstance(i, dict)]
            out.append({"kind": "table", "heading": head, "columns": ["Nome", "Prezzo", "Pro", "Contro", "Per chi", "Link"], "rows": rows})
        elif str(b.get("body") or "").strip() or head:
            out.append({"kind": "text", "heading": head, "body": str(b.get("body") or "").strip()})
    return out


def _value(cell: str):
    """Un numero scritto come testo torna numero, così nel foglio si può sommare."""
    text = cell.strip()
    if not NUMBER.match(text) or re.match(r"-?0\d", text):  # un codice con lo zero davanti (CAP, numero d'ordine) resta testo
        return cell
    digits = re.sub(r"['’ ]", "", text)
    if "," in digits and "." in digits:
        digits = digits.replace(".", "").replace(",", ".") if digits.rfind(",") > digits.rfind(".") else digits.replace(",", "")
    else:
        digits = digits.replace(",", ".")
    try:
        number = float(digits)
    except ValueError:
        return cell
    return int(number) if number.is_integer() and "." not in digits else number


def as_html(title: str, blocks: list[dict], when: str) -> str:
    e = html.escape
    parts = [f"<!doctype html><html lang='it'><head><meta charset='utf-8'><title>{e(title)}</title><style>{STYLE}</style></head><body>",
             f"<h1>{e(title)}</h1><div class='when'>{e(when)}</div>"]
    for b in blocks:
        if b["heading"]:
            parts.append(f"<h2>{e(b['heading'])}</h2>")
        if b["kind"] == "text":
            parts += [f"<p>{e(p).replace(chr(10), '<br>')}</p>" for p in re.split(r"\n\s*\n", b["body"]) if p.strip()]
        else:
            parts.append("<table><thead><tr>" + "".join(f"<th>{e(c)}</th>" for c in b["columns"]) + "</tr></thead><tbody>"
                         + "".join("<tr>" + "".join(f"<td>{e(c)}</td>" for c in r) + "</tr>" for r in b["rows"]) + "</tbody></table>")
    return "".join(parts) + "</body></html>"


def as_word(title: str, blocks: list[dict], when: str) -> bytes:
    from docx import Document
    doc = Document()
    doc.add_heading(title, 0)
    doc.add_paragraph(when)
    for b in blocks:
        if b["heading"]:
            doc.add_heading(b["heading"], 1)
        if b["kind"] == "text":
            for p in re.split(r"\n\s*\n", b["body"]):
                if p.strip():
                    doc.add_paragraph(p.strip())
        else:
            table = doc.add_table(rows=1, cols=len(b["columns"]))
            table.style = "Table Grid"
            for cell, name in zip(table.rows[0].cells, b["columns"]):
                cell.text = name
                for run in cell.paragraphs[0].runs:
                    run.bold = True
            for row in b["rows"]:
                for cell, text in zip(table.add_row().cells, row):
                    cell.text = text
            doc.add_paragraph()
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


def as_sheet(title: str, blocks: list[dict]) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter
    book = Workbook()
    book.remove(book.active)
    used: set[str] = set()

    def sheet(name: str):
        base = re.sub(r"[\[\]:*?/\\]", " ", name).strip()[:28] or "Foglio"
        name, n = base, 2
        while name.lower() in used:
            name, n = f"{base} {n}", n + 1
        used.add(name.lower())
        return book.create_sheet(name)

    notes = [b for b in blocks if b["kind"] == "text"]
    for b in blocks:
        if b["kind"] != "table":
            continue
        ws = sheet(b["heading"] or title)
        ws.append(b["columns"])
        for cell in ws[1]:
            cell.font = Font(bold=True)
        for row in b["rows"]:
            ws.append([_value(c) for c in row])
        ws.freeze_panes = "A2"
        for i, col in enumerate(b["columns"], 1):
            widest = max([len(col), *(len(r[i - 1]) for r in b["rows"] if len(r) >= i)])
            ws.column_dimensions[get_column_letter(i)].width = min(max(widest + 2, 8), 60)
    if notes:
        ws = sheet("Note")
        ws.column_dimensions["A"].width = 100
        for b in notes:
            if b["heading"]:
                ws.append([b["heading"]])
                ws.cell(ws.max_row, 1).font = Font(bold=True)
            for p in re.split(r"\n\s*\n", b["body"]):
                if p.strip():
                    ws.append([p.strip()])
            ws.append([])
    if not book.sheetnames:
        raise ValueError("per un foglio serve almeno una tabella o un testo")
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


class Files:
    def __init__(self, settings, browser) -> None:
        self.s, self.browser = settings, browser
        self.dir = Path(settings.data_dir) / "files"
        self.dir.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(Path(settings.data_dir) / "files.db", check_same_thread=False)
        self._db.execute(SCHEMA)
        self._db.commit()
        self._lock = threading.Lock()

    def _q(self, sql: str, args: tuple = ()) -> list[tuple]:
        with self._lock:
            cur = self._db.execute(sql, args)
            rows = cur.fetchall()
            self._db.commit()
            self._last = cur.lastrowid
            return rows

    async def make(self, title: str, kind: str, blocks: list[dict], when: str) -> dict:
        title = title.strip()[:120] or "Documento"
        ext, _ = KINDS[kind]
        clean = flat(blocks)
        if not clean:
            raise ValueError("il file sarebbe vuoto: servono blocchi di testo o tabelle")
        if kind == "pdf" and self.browser is None:
            raise ValueError("il PDF non è disponibile (manca il browser sul server): proponi Word")
        if kind == "pdf":
            data = await self.browser.pdf(as_html(title, clean, when))
        elif kind == "word":
            data = as_word(title, clean, when)
        else:
            data = as_sheet(title, clean)
        self._q("INSERT INTO files(at, title, kind, name, size) VALUES (?,?,?,?,?)", (time.time(), title, kind, "", len(data)))
        fid = self._last
        name = f"{slug(title)}.{ext}"
        (self.dir / f"{fid}.{ext}").write_bytes(data)
        self._q("UPDATE files SET name=? WHERE id=?", (name, fid))
        log.info("file %d pronto: %s (%d byte)", fid, name, len(data))
        return {"id": fid, "name": name, "size": len(data)}

    def listing(self) -> list[dict]:
        return [dict(zip(("id", "at", "title", "kind", "name", "size"), r)) for r in self._q("SELECT id, at, title, kind, name, size FROM files ORDER BY id DESC LIMIT 100")]

    def get(self, fid: int) -> tuple[Path, str, str] | None:
        rows = self._q("SELECT kind, name FROM files WHERE id=?", (fid,))
        if not rows or rows[0][0] not in KINDS:
            return None
        ext, mime = KINDS[rows[0][0]]
        path = self.dir / f"{fid}.{ext}"
        return (path, rows[0][1], mime) if path.exists() else None

    def remove(self, fid: int) -> bool:
        found = self.get(fid)
        self._q("DELETE FROM files WHERE id=?", (fid,))
        if found:
            found[0].unlink(missing_ok=True)
        return bool(found)
