"""Reading the files the owner sends July: PDFs go to Gemini as they are, everything else is turned into text first.

Supported: PDF, plain text and code (.txt .md .csv .json .py ...), Word (.docx) and PowerPoint (.pptx). Word and PowerPoint files are plain
zip archives of XML, so their text is pulled out directly without any extra library.
"""
from __future__ import annotations

import html
import io
import re
import zipfile

MAX_FILES = 3                 # files read per message
MAX_PDF_BYTES = 12_000_000    # inline limit for the AI request is about 20 MB in total
MAX_TEXT_BYTES = 800_000
MAX_ZIP_XML = 30_000_000      # uncompressed size of one XML part we will read (guards against zip bombs)
MAX_TEXT_CHARS = 60_000       # of one file given to the AI at once

TEXT_EXT = (".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".xml", ".html", ".htm", ".css", ".js", ".ts", ".py", ".java", ".c", ".cpp", ".cs", ".lua",
            ".luau", ".yaml", ".yml", ".ini", ".log", ".rtf", ".srt", ".toml", ".sql")


def kind_of(filename: str, content_type: str | None) -> str | None:
    """pdf, docx, pptx or text for a file July can read, else None (pictures and audio are handled elsewhere)."""
    name = (filename or "").lower()
    ctype = (content_type or "").split(";")[0].strip().lower()
    if name.endswith(".pdf") or ctype == "application/pdf":
        return "pdf"
    if name.endswith(".docx"):
        return "docx"
    if name.endswith(".pptx"):
        return "pptx"
    if name.endswith(TEXT_EXT) or (ctype.startswith("text/") and not name.endswith((".png", ".jpg"))):
        return "text"
    return None


def size_ok(kind: str, size: int) -> bool:
    return size <= (MAX_PDF_BYTES if kind == "pdf" else MAX_TEXT_BYTES if kind == "text" else MAX_PDF_BYTES)


def decode_text(data: bytes) -> str:
    """Text files from Japanese computers are often Shift-JIS rather than UTF-8, so try both (and UTF-16 with a byte order mark)."""
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        try:
            return data.decode("utf-16")
        except UnicodeDecodeError:
            pass
    for encoding in ("utf-8-sig", "cp932"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _xml_text(xml: str, paragraph_end: str) -> str:
    xml = xml.replace(paragraph_end, "\n").replace("<w:tab/>", "\t").replace("<w:br/>", "\n")
    return html.unescape(re.sub(r"<[^>]+>", "", xml))


def _read_part(archive: zipfile.ZipFile, name: str) -> str:
    info = archive.getinfo(name)
    if info.file_size > MAX_ZIP_XML:
        raise ValueError("file too large")
    return archive.read(name).decode("utf-8", errors="replace")


def extract_text(kind: str, data: bytes) -> str | None:
    """The text of a text, Word or PowerPoint file; None when it can't be read. (PDFs are not turned into text here.)"""
    try:
        if kind == "text":
            return decode_text(data).strip() or None
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if kind == "docx":
                text = _xml_text(_read_part(archive, "word/document.xml"), "</w:p>")
            elif kind == "pptx":
                slides = sorted((n for n in archive.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)), key=lambda n: int(re.findall(r"\d+", n)[0]))
                parts = []
                for number, slide in enumerate(slides, 1):
                    body = _xml_text(re.sub(r"<a:t>", "<a:t>", _read_part(archive, slide)), "</a:p>").strip()
                    if body:
                        parts.append(f"Slide {number}:\n{body}")
                text = "\n\n".join(parts)
            else:
                return None
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        return text or None
    except (zipfile.BadZipFile, KeyError, ValueError, OSError):
        return None
