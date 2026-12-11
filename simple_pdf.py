# a small text-only pdf writer for the memo export and the demo CIM, so no extra pdf library is needed

import textwrap

PAGE_WIDTH, PAGE_HEIGHT = 612, 792
MARGIN = 64
REPLACEMENTS = {"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-", "→": "->", " ": " "}


def _escape(text):
    for old, new in REPLACEMENTS.items():
        text = text.replace(old, new)
    text = text.encode("latin-1", "replace").decode("latin-1")
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def build_pdf(blocks):
    """blocks: list of (style, text) where style is 'title', 'heading', 'text' or 'bullet'."""
    sizes = {"title": 20, "heading": 13, "text": 10.5, "bullet": 10.5}
    pages, lines, y = [], [], PAGE_HEIGHT - MARGIN

    def new_page():
        nonlocal lines, y
        if lines:
            pages.append(lines)
        lines, y = [], PAGE_HEIGHT - MARGIN

    for style, text in blocks:
        size = sizes[style]
        font = "F2" if style in ("title", "heading") else "F1"
        width = int((PAGE_WIDTH - 2 * MARGIN) / (size * 0.5))
        prefix = "- " if style == "bullet" else ""
        wrapped = textwrap.wrap(text, width - len(prefix)) or [""]
        if style in ("title", "heading"):
            y -= size * 0.6
        for index, line in enumerate(wrapped):
            if y < MARGIN + size:
                new_page()
            indent = 0 if index == 0 or not prefix else 10
            lines.append(f"BT /{font} {size} Tf {MARGIN + indent} {y:.1f} Td ({_escape((prefix if index == 0 else '') + line)}) Tj ET")
            y -= size * 1.45
        y -= size * 0.5
    new_page()

    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        None,  # pages, filled in below
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>",
    ]
    kids = []
    for page_lines in pages:
        stream = "\n".join(page_lines).encode("latin-1")
        objects.append(f"<< /Length {len(stream)} >>\nstream\n{stream.decode('latin-1')}\nendstream")
        content_id = len(objects)
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {PAGE_WIDTH} {PAGE_HEIGHT}] "
            f"/Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> /Contents {content_id} 0 R >>"
        )
        kids.append(f"{len(objects)} 0 R")
    objects[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>"

    output = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(output))
        output += f"{number} 0 obj\n{body}\nendobj\n".encode("latin-1")
    xref = len(output)
    output += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for offset in offsets:
        output += f"{offset:010d} 00000 n \n".encode()
    output += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(output)
