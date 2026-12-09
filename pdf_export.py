"""
Tiny dependency-free PDF writer for exporting the app's log.

Produces a Letter-size PDF using the built-in Courier font (no font files
needed), with word-wrapping, a header on every page and page numbers.
"""

import time

PAGE_W, PAGE_H = 612, 792          # US Letter, points
MARGIN = 50
FONT_SIZE = 9
LEADING = 12
CHAR_W = FONT_SIZE * 0.6           # Courier is monospaced: 600/1000 em
COLS = int((PAGE_W - 2 * MARGIN) / CHAR_W)
HEADER_SPACE = 34
LINES_PER_PAGE = int((PAGE_H - 2 * MARGIN - HEADER_SPACE) / LEADING)

# Characters outside the PDF's built-in encoding -> readable stand-ins
REPLACE = {"→": "->", "←": "<-", "✓": "[OK]", "✗": "[X]", "↓": "v", "↑": "^",
           "“": '"', "”": '"', "‘": "'", "’": "'", "\t": "    "}


def _clean(s: str) -> str:
    for a, b in REPLACE.items():
        s = s.replace(a, b)
    # Keep what WinAnsi (cp1252) can show (accents, •, …, –, —); replace the rest
    return s.encode("cp1252", "replace").decode("cp1252")


def _esc(s: str) -> bytes:
    b = s.encode("cp1252", "replace")
    return b.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")


def _wrap(line: str) -> list[str]:
    if len(line) <= COLS:
        return [line]
    out, indent = [], "    "
    while len(line) > COLS:
        cut = line.rfind(" ", 0, COLS)
        if cut < COLS // 2:
            cut = COLS
        out.append(line[:cut])
        line = indent + line[cut:].lstrip()
    out.append(line)
    return out


def text_to_pdf(text: str, path: str, title: str = "Log"):
    stamp = time.strftime("%Y-%m-%d %H:%M")
    lines: list[str] = []
    for raw in text.rstrip("\n").split("\n"):
        lines.extend(_wrap(_clean(raw)))
    if not lines:
        lines = ["(the log is empty)"]
    pages = [lines[i:i + LINES_PER_PAGE] for i in range(0, len(lines), LINES_PER_PAGE)]

    objects: list[bytes] = []          # object bodies, numbered from 1

    def add(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    font_id = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier /Encoding /WinAnsiEncoding >>")
    bold_id = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>")
    pages_id = add(b"")                # filled in later
    page_ids = []
    for n, page in enumerate(pages, 1):
        y = PAGE_H - MARGIN
        parts = [b"BT", b"/F2 12 Tf", f"{MARGIN} {y - 12} Td".encode(),
                 b"(" + _esc(_clean(title)) + b") Tj", b"ET",
                 b"BT", f"/F1 8 Tf {PAGE_W - MARGIN - 150} {y - 11} Td".encode(),
                 b"(" + _esc(f"Exported {stamp}") + b") Tj", b"ET",
                 b"0.75 G 0.5 w", f"{MARGIN} {y - 20} m {PAGE_W - MARGIN} {y - 20} l S".encode(),
                 b"0 g", b"BT", f"/F1 {FONT_SIZE} Tf {LEADING} TL".encode(),
                 f"{MARGIN} {y - HEADER_SPACE} Td".encode()]
        for ln in page:
            parts.append(b"(" + _esc(ln) + b") '")
        parts.append(b"ET")
        parts += [b"BT", f"/F1 8 Tf {PAGE_W / 2 - 25:.0f} {MARGIN - 20} Td".encode(),
                  b"(" + _esc(f"Page {n} of {len(pages)}") + b") Tj", b"ET"]
        stream = b"\n".join(parts)
        content_id = add(b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" +
                         stream + b"\nendstream")
        page_ids.append(add(
            f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 {PAGE_W} {PAGE_H}] "
            f"/Resources << /Font << /F1 {font_id} 0 R /F2 {bold_id} 0 R >> >> "
            f"/Contents {content_id} 0 R >>".encode()))
    kids = " ".join(f"{i} 0 R" for i in page_ids)
    objects[pages_id - 1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode()
    info_id = add(b"<< /Title (" + _esc(_clean(title)) + b") /Producer (Video Downloader) >>")
    catalog_id = add(f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode())

    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for i, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += (f"trailer\n<< /Size {len(objects) + 1} /Root {catalog_id} 0 R /Info {info_id} 0 R >>\n"
            f"startxref\n{xref}\n%%EOF\n").encode()
    with open(path, "wb") as f:
        f.write(out)
    return len(pages)
