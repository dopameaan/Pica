#!/usr/bin/env python3
"""Pica: local PDF text editor.

Click any line of text in a PDF, retype it, download the result.
The replacement is drawn in the font the PDF already uses:

  1. the PDF's own font object, written with its original character codes
     (works even for subset fonts that cannot be re-embedded),
  2. the same font, if the PDF also embeds a full copy of it,
  3. the same font installed on this computer (or its metric-identical twin,
     e.g. Carlito = Calibri, Liberation Serif = Times New Roman),
  4. the closest standard PDF font, as a last resort.

Every character is checked, so a subset that lacks one glyph only hands that
one character to the next font in line.

Run:  python server.py        (opens http://localhost:8765)
Needs: pip install pymupdf
"""
import base64
import json
import os
import re
import sys
import threading
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlparse

import fitz  # PyMuPDF

import tools

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("PORT", "8765"))
ZOOM = 2.0
DOCS = {}

DATE_RE = re.compile(
    r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?,?\s+\d{1,4}"
    r"|\b\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4}\b"
    r"|\b\d{4}[/.\-]\d{1,2}[/.\-]\d{1,2}\b"
    r"|\b(19|20)\d{2}\b",
    re.I,
)

# ----------------------------------------------------------------- font names


def strip_subset(name):
    return re.sub(r"^[A-Z]{6}\+", "", name or "")


def norm(name):
    """Comparable key: 'ABCDEF+TimesNewRomanPS-BoldMT' -> 'timesnewromanbold'."""
    n = strip_subset(name)
    n = re.sub(r"PS(?=[-,]|MT$|$)", "", n)
    n = re.sub(r"MT$", "", n)
    n = re.sub(r"[^a-z0-9]", "", n.lower())
    return n.replace("regular", "").replace("oblique", "italic")


STANDARD_EXACT = {
    "helvetica": "helv", "helveticabold": "hebo", "helveticaitalic": "heit",
    "helveticabolditalic": "hebi", "timesroman": "tiro", "times": "tiro",
    "timesbold": "tibo", "timesitalic": "tiit", "timesbolditalic": "tibi",
    "courier": "cour", "courierbold": "cobo", "courieritalic": "coit",
    "courierbolditalic": "cobi", "symbol": "symb", "zapfdingbats": "zadb",
}
STANDARD_LABEL = {
    "helv": "Helvetica", "hebo": "Helvetica-Bold", "heit": "Helvetica-Oblique",
    "hebi": "Helvetica-BoldOblique", "tiro": "Times-Roman", "tibo": "Times-Bold",
    "tiit": "Times-Italic", "tibi": "Times-BoldItalic", "cour": "Courier",
    "cobo": "Courier-Bold", "coit": "Courier-Oblique", "cobi": "Courier-BoldOblique",
    "symb": "Symbol", "zadb": "ZapfDingbats",
}

# ------------------------------------------------------- installed font index

FONT_DIRS = [
    r"C:\Windows\Fonts",
    os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\Windows\Fonts"),
    "/Library/Fonts", "/System/Library/Fonts", os.path.expanduser("~/Library/Fonts"),
    "/usr/share/fonts", "/usr/local/share/fonts", os.path.expanduser("~/.fonts"),
]
_SYS = {}
_SYS_READY = threading.Event()


def _index_system_fonts():
    for root_dir in FONT_DIRS:
        if not os.path.isdir(root_dir):
            continue
        for root, _, files in os.walk(root_dir):
            for f in files:
                if not f.lower().endswith((".ttf", ".otf")):
                    continue
                path = os.path.join(root, f)
                try:
                    name = fitz.Font(fontfile=path).name
                except Exception:
                    continue
                for key in {norm(name), norm(os.path.splitext(f)[0])}:
                    _SYS.setdefault(key, (path, name))
    _SYS_READY.set()


threading.Thread(target=_index_system_fonts, daemon=True).start()

# Metric-compatible twins: identical widths, so they are a faithful stand-in.
ALIASES = {
    "carlito": "calibri", "caladea": "cambria",
    "liberationsans": "arial", "liberationserif": "timesnewroman",
    "liberationmono": "couriernew", "arimo": "arial", "tinos": "timesnewroman",
    "cousine": "couriernew", "helvetica": "arial", "helveticaneue": "arial",
}


def system_font(pdf_name):
    _SYS_READY.wait(timeout=20)
    key = norm(pdf_name)
    if key in _SYS:
        return _SYS[key], True
    for a, b in ALIASES.items():
        if key.startswith(a):
            alt = b + key[len(a):]
            if alt in _SYS:
                return _SYS[alt], False
    return None, False

# ---------------------------------------------------------------- text spans


def extract_spans(doc):
    per_page, need = [], []
    for pno, page in enumerate(doc):
        raw = page.get_text("rawdict")
        page_spans = []
        for b in raw["blocks"]:
            if b.get("type") != 0:
                continue
            for line in b["lines"]:
                horizontal = abs(line["dir"][0] - 1) < 1e-3 and abs(line["dir"][1]) < 1e-3
                for s in line["spans"]:
                    chars = s["chars"]
                    text = "".join(c["c"] for c in chars)
                    if not text.strip():
                        continue
                    ink = [c for c in chars if not c["c"].isspace()]
                    f, l = ink[0]["bbox"], ink[-1]["bbox"]
                    fw, lw = f[2] - f[0], l[2] - l[0]
                    oy, size = s["origin"][1], s["size"]
                    page_spans.append({
                        "page": pno,
                        "text": text,
                        "font": s["font"],
                        "size": round(size, 2),
                        "flags": s["flags"],
                        "color": s["color"],
                        "bbox": [round(v, 2) for v in s["bbox"]],
                        "origin": [round(v, 2) for v in s["origin"]],
                        # A thin band through the glyph centres of this span only,
                        # so redaction cannot catch neighbours or other lines.
                        "redact": [f[0] + fw * 0.3, oy - size * 0.6, l[2] - lw * 0.3, oy - size * 0.1],
                        "editable": horizontal and page.rotation == 0,
                        "date": bool(DATE_RE.search(text)),
                    })
        kind = page_kind(page, page_spans)
        if kind != "text":
            page_spans = []
            if kind in ("outline", "scan", "garbled"):
                need.append((pno, kind))
        per_page.append(page_spans)
    if need:
        # Pages without real text are read together (in parallel, cached by content).
        try:
            import ocr
            got = ocr.spans_for_pages([(doc[pno], kind != "scan") for pno, kind in need])
        except Exception as ex:  # OCR is Windows-only; say why instead of failing
            print(f"OCR failed: {ex}", flush=True)
            got = [[] for _ in need]
        for (pno, _), page_spans in zip(need, got):
            for sp in page_spans:
                sp["date"] = bool(DATE_RE.search(sp["text"]))
            per_page[pno] = page_spans
    spans = []
    for pno, page_spans in enumerate(per_page):
        page = doc[pno]
        # Spans sharing a right edge with others (and sitting right of centre)
        # are right-aligned: keep their right edge when the text changes width.
        mid = page.rect.width / 2
        for sp in page_spans:
            peers = [o for o in page_spans if o is not sp
                     and abs(o["bbox"][2] - sp["bbox"][2]) < 1.5
                     and abs(o["bbox"][0] - sp["bbox"][0]) > 1.5]
            sp["align"] = "right" if (peers and sp["bbox"][0] > mid) else "left"
        spans.extend(page_spans)
    for i, sp in enumerate(spans):
        sp["id"] = i
    return spans


def page_kind(page, text_spans):
    """text | garbled (text layer is junk) | outline (text drawn as shapes) | scan | empty"""
    if text_spans:
        chars = "".join(s["text"] for s in text_spans)
        bad = sum(1 for c in chars if c == "�" or 0xE000 <= ord(c) <= 0xF8FF)
        return "garbled" if bad > 0.3 * len(chars) else "text"
    area = page.rect.width * page.rect.height
    if any(r.width * r.height > 0.5 * area
           for img in page.get_images(full=True) for r in page.get_image_rects(img[0])):
        return "scan"
    if sum(1 for d in page.get_drawings() if d.get("fill") is not None) > 30:
        return "outline"
    return "empty"


def diagnose(doc, spans):
    """A note for PDFs that are not plain text, shown above the pages."""
    kinds = {s.get("ocr") for s in spans}
    if not spans:
        return ("No text could be found in this PDF. If it is a scan, the text may be too faint "
                "or too small to read.")
    if "scan" in kinds:
        return ("This is a scanned page, so the text was read with OCR and each font was identified by its "
                "letter shapes. Check the text in each box before you change it; edits are drawn in the "
                "closest installed font on a patch of the page's background colour.")
    if "outline" in kinds:
        return ("The text in this PDF is drawn as shapes, not stored as text, so there are no fonts inside "
                "it. The text was read with OCR and each font was identified by its letter shapes. "
                "Check the text in each box before you change it.")
    return None


def font_table(doc, spans=()):
    ocr_spans = [s for s in spans if s.get("ocr")]
    if ocr_spans:
        weight = {}
        for s in ocr_spans:
            weight[s["font"]] = weight.get(s["font"], 0) + len(s["text"])
        return [{"name": name, "type": "identified by shape", "embedded": False, "subset": False,
                 "installed": name, "installed_exact": True, "ocr": True,
                 "share": round(100 * w / sum(weight.values()))}
                for name, w in sorted(weight.items(), key=lambda kv: -kv[1])]
    seen, out = set(), []
    for page in doc:
        for xref, ext, ftype, basefont, *_ in page.get_fonts(full=True):
            if xref in seen:
                continue
            seen.add(xref)
            name = strip_subset(basefont)
            match, exact = system_font(name)
            out.append({
                "name": name,
                "type": ftype,
                "embedded": ext != "n/a",
                "subset": name != basefont,
                "installed": match[1] if match else None,
                "installed_exact": exact,
            })
    return out

# --------------------------------------------------------------------- fonts


def _flag_style(span):
    name = span["font"].lower()
    bold = bool(span["flags"] & 16) or "bold" in name or "black" in name or "heavy" in name
    italic = bool(span["flags"] & 2) or "italic" in name or "oblique" in name
    return bold, italic, bool(span["flags"] & 4), bool(span["flags"] & 8)


def _nums(s):
    return [float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", s or "")]


def _hex_text(h):
    if len(h) % 2:  # some writers put a bare code point here (e.g. <10783>) instead of UTF-16
        v = int(h, 16)
        return chr(v) if v < 0x110000 else ""
    b = bytes.fromhex(h)
    return b.decode("utf-16-be", errors="ignore") if len(b) % 2 == 0 else ""


def parse_tounicode(cmap):
    """ToUnicode CMap -> {unicode text: code bytes}."""
    out = {}
    for block in re.findall(r"beginbfchar(.*?)endbfchar", cmap, re.S):
        for code, uni in re.findall(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", block):
            if len(code) % 2 == 0:
                out.setdefault(_hex_text(uni), bytes.fromhex(code))
    for block in re.findall(r"beginbfrange(.*?)endbfrange", cmap, re.S):
        for lo, hi, dst in re.findall(
                r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*(<[0-9A-Fa-f]+>|\[[^\]]*\])", block):
            n, a, b = len(lo) // 2, int(lo, 16), int(hi, 16)
            if dst.startswith("["):
                for i, u in enumerate(re.findall(r"<([0-9A-Fa-f]+)>", dst)):
                    out.setdefault(_hex_text(u), (a + i).to_bytes(n, "big"))
            else:
                base = int(dst[1:-1], 16)
                for i in range(b - a + 1):
                    if 0 <= base + i < 0x110000:
                        out.setdefault(chr(base + i), (a + i).to_bytes(n, "big"))
    out.pop("", None)
    return out


def _resolve(doc, xref, key):
    """Value of a dict key, following an indirect reference."""
    t, v = doc.xref_get_key(xref, key)
    if t == "xref":
        ref = int(v.split()[0])
        return ref, doc.xref_object(ref, compressed=True)
    return None, v if t != "null" else ""


def _encoding_map(doc, xref):
    """Simple font without ToUnicode: unicode -> code from /Encoding."""
    import codecs
    base, diffs = "WinAnsiEncoding", ""
    t, v = doc.xref_get_key(xref, "Encoding")
    if t == "name":
        base = v.lstrip("/")
    elif t in ("xref", "dict"):
        obj = doc.xref_object(int(v.split()[0])) if t == "xref" else v
        m = re.search(r"/BaseEncoding\s*/(\w+)", obj)
        base = m.group(1) if m else "StandardEncoding"
        m = re.search(r"/Differences\s*\[(.*?)\]", obj, re.S)
        diffs = m.group(1) if m else ""
    codec = {"WinAnsiEncoding": "cp1252", "MacRomanEncoding": "mac_roman"}.get(base, "latin-1")
    table = {}
    for code in range(32, 256):
        try:
            ch = bytes([code]).decode(codec)
        except Exception:
            continue
        table[code] = ch
    code = None
    for tok in re.findall(r"/[^\s/\[\]]+|\d+", diffs):
        if tok[0] != "/":
            code = int(tok)
            continue
        if code is None:
            continue
        u = fitz.glyph_name_to_unicode(tok[1:])
        if u and u != 0xFFFD:
            table[code] = chr(u)
        else:
            table.pop(code, None)
        code += 1
    out = {}
    for code, ch in table.items():
        out.setdefault(ch, bytes([code]))
    return out


def _parse_w(arr):
    """CID /W array -> {cid: width}."""
    toks = re.findall(r"\[|\]|-?\d+(?:\.\d+)?", arr or "")
    out, i = {}, 0
    while i < len(toks):
        if toks[i] in "[]":
            i += 1
            continue
        first = int(float(toks[i]))
        if i + 1 < len(toks) and toks[i + 1] == "[":
            j, cid = i + 2, first
            while j < len(toks) and toks[j] != "]":
                out[cid] = float(toks[j])
                cid += 1
                j += 1
            i = j + 1
        elif i + 2 < len(toks):
            last, w = int(float(toks[i + 1])), float(toks[i + 2])
            for cid in range(first, min(last, first + 65535) + 1):
                out[cid] = w
            i += 3
        else:
            break
    return out


class CodeFont:
    """The PDF's own font object, written with its original character codes.

    Subset fonts usually have no character map, so they cannot be re-embedded
    and typed into. Instead the new text goes straight into the page using the
    font object the PDF already has: its ToUnicode map (or its /Encoding when
    there is none) gives the codes, its /Widths or /W array the advances.
    Works for simple fonts (TrueType, Type1, incl. non-embedded standard ones)
    and for CID fonts with Identity-H encoding (what browsers and most modern
    generators write).
    """
    kind = "embedded"
    exact = True

    def __init__(self, doc, xref, basefont, embedded=True, ink=None):
        self.doc = doc
        self.ink = ink if ink is not None else {}  # (font xref, letter) -> draws something
        sub = doc.xref_get_key(xref, "Subtype")[1]
        t, v = doc.xref_get_key(xref, "ToUnicode")
        cmap = parse_tounicode(doc.xref_stream(int(v.split()[0])).decode("latin-1")) if t == "xref" else {}
        self.cid = sub == "/Type0"
        if self.cid:
            if doc.xref_get_key(xref, "Encoding")[1] != "/Identity-H":
                raise ValueError("only Identity-H CID fonts")
            if not cmap:
                raise ValueError("CID font without ToUnicode")
            t, v = doc.xref_get_key(xref, "DescendantFonts")
            desc = int(re.findall(r"(\d+) 0 R", v)[0])
            self.w = _parse_w(_resolve(doc, desc, "W")[1])
            dw = _nums(doc.xref_get_key(desc, "DW")[1])
            self.dw = dw[0] if dw else 1000
            self.map = {u: c for u, c in cmap.items() if len(c) == 2}
        elif sub in ("/TrueType", "/Type1", "/MMType1"):
            self.map = cmap or _encoding_map(doc, xref)
            self.map = {u: c for u, c in self.map.items() if len(c) == 1}
            widths = _nums(_resolve(doc, xref, "Widths")[1])
            fc = _nums(doc.xref_get_key(xref, "FirstChar")[1])
            first = int(fc[0]) if fc else 0
            self.w = {first + i: w for i, w in enumerate(widths)}
            self.dw = None
            if not self.w:  # standard 14 fonts may omit /Widths: take the metrics
                code = STANDARD_EXACT.get(norm(basefont))
                if not code:
                    raise ValueError("no widths")
                ref = fitz.Font(code)
                self.w = {c[0]: ref.glyph_advance(ord(u)) * 1000 for u, c in self.map.items()}
        else:
            raise ValueError("unsupported font type")
        if not self.map:
            raise ValueError("no character map")
        self.xref = xref
        name = strip_subset(basefont)
        how = "subset" if name != basefont else ("embedded" if embedded else "not embedded, the viewer supplies it")
        self.label = f"{name} (the PDF's own font, {how})"
        self.longest = max(len(k) for k in self.map)

    def has(self, ch):
        if ch not in self.map:
            return False
        if ch.isspace():
            return True
        if (self.xref, ch) not in self.ink:
            self.prepare(ch)
        return self.ink[(self.xref, ch)]

    def prepare(self, text):
        """Check, in one go, that these letters really draw. Subset fonts often keep a
        letter in their character map after its shape was dropped, so trusting the map
        alone made letters vanish (e.g. W and K in a bold heading)."""
        todo = sorted({c for c in text if c in self.map and not c.isspace() and (self.xref, c) not in self.ink})
        if not todo:
            return
        try:
            res = glyph_ink(self.doc, self.xref, [self.encode(c) for c in todo])
        except Exception as ex:
            print(f"Glyph check failed for font {self.xref}: {ex}", flush=True)
            res = [True] * len(todo)
        for c, ok in zip(todo, res):
            self.ink[(self.xref, c)] = ok

    def encode(self, text):
        out, i = b"", 0
        while i < len(text):
            for n in range(min(self.longest, len(text) - i), 0, -1):
                if text[i:i + n] in self.map:
                    out += self.map[text[i:i + n]]
                    i += n
                    break
            else:
                i += 1
        return out

    def width(self, text, size):
        b = self.encode(text)
        step = 2 if self.cid else 1
        total = 0
        for i in range(0, len(b), step):
            code = int.from_bytes(b[i:i + step], "big")
            total += self.w.get(code, self.dw if self.dw is not None else 500)
        return total * size / 1000


def glyph_ink(doc, font_xref, codes):
    """For each character code, whether drawing it with this font object leaves ink.

    The letters are set on a scratch copy of a page that uses the font, so the font is
    rendered exactly as the PDF defines it (subset, encoding, CID map and all)."""
    pno = next((pg.number for pg in doc for f in pg.get_fonts(full=True) if f[0] == font_xref), None)
    if pno is None:
        return [True] * len(codes)
    basefont = next(f[3] for f in doc[pno].get_fonts(full=True) if f[0] == font_xref)
    tmp = fitz.open()
    tmp.insert_pdf(doc, from_page=pno, to_page=pno, annots=False, widgets=False)
    page = tmp[0]
    txref = next((f[0] for f in page.get_fonts(full=True) if f[3] == basefont), None)
    if txref is None:
        return [True] * len(codes)
    ref = _font_resource(tmp, page, txref)
    cell, cols = 60, 10
    rows = (len(codes) + cols - 1) // cols
    W, H = cols * cell, rows * cell
    for key, val in (("MediaBox", f"[0 0 {W} {H}]"), ("CropBox", "null"), ("Rotate", "0"), ("Annots", "null")):
        tmp.xref_set_key(page.xref, key, val)
    ops = ["BT", f"/{ref} 36 Tf 0 0 0 rg"]
    for i, code in enumerate(codes):
        col, row = i % cols, i // cols
        ops.append(f"1 0 0 1 {col * cell + 12} {H - row * cell - 42} Tm <{code.hex()}> Tj")
    ops.append("ET")
    xr = tmp.get_new_xref()
    tmp.update_object(xr, "<<>>")
    tmp.update_stream(xr, " ".join(ops).encode("latin-1"))
    tmp.xref_set_key(page.xref, "Contents", f"{xr} 0 R")
    pix = tmp[0].get_pixmap(colorspace=fitz.csGRAY, alpha=False)
    sw, buf = pix.width, pix.samples
    out = []
    for i in range(len(codes)):
        col, row = i % cols, i // cols
        x0, y0 = col * cell, row * cell
        dark = sum(1 for y in range(y0, min(y0 + cell, pix.height), 2)
                   for x in range(x0, min(x0 + cell, sw), 2) if buf[y * sw + x] < 140)
        out.append(dark > 2)
    tmp.close()
    return out


class FitzFont:
    def __init__(self, kind, label, exact, font, fontname, buffer=None, file=None):
        self.kind, self.label, self.exact = kind, label, exact
        self.font, self.fontname, self.buffer, self.file = font, fontname, buffer, file

    def has(self, ch):
        if ch == " ":
            return True
        if not self.font.has_glyph(ord(ch)):
            return False
        if ch.isspace():
            return True
        try:  # Word-style subsets keep the cmap entry but empty the outline
            r = self.font.glyph_bbox(ord(ch))
            return not (r.is_empty or r.width <= 0)
        except Exception:
            return True

    def width(self, text, size):
        return self.font.text_length(text, fontsize=size)


def font_candidates(doc, page, span, cache):
    """Fonts to draw this span with, best first."""
    cands = []
    target = norm(span["font"])
    same = [f for f in page.get_fonts(full=True) if norm(f[3]) == target and f[2] != "Type3"]
    # The same font can be embedded more than once (e.g. a subset plus a full copy); all count.
    for xref, ext, _, basefont, *_ in doc_fonts_named(doc, target, same):
        key = ("c", xref)
        if key not in cache:
            try:
                cache[key] = CodeFont(doc, xref, basefont, embedded=ext != "n/a", ink=cache.setdefault("ink", {}))
            except Exception:
                cache[key] = None
        if cache[key]:
            cands.append(cache[key])
    for xref, ext, _, basefont, *_ in doc_fonts_named(doc, target, same):
        key = ("e", xref)
        if ext == "n/a":
            continue
        if key not in cache:
            cache[key] = None
            try:
                _, _, _, buf = doc.extract_font(xref)
                font = fitz.Font(fontbuffer=buf) if buf else None
                if font and sum(font.has_glyph(ord(c)) > 0 for c in "0123456789aeE") >= 8:
                    sub = strip_subset(basefont) != basefont
                    cache[key] = FitzFont("embedded", f"{strip_subset(basefont)} (embedded in this PDF"
                                          + (", re-used from its subset)" if sub else ")"),
                                          True, font, f"E{xref}", buffer=buf)
            except Exception:
                pass
        if cache[key]:
            cands.append(cache[key])

    # An unembedded standard font (Helvetica, Times...) IS the standard font.
    std_code = STANDARD_EXACT.get(target)
    if std_code:
        key = ("b", std_code)
        if key not in cache:
            cache[key] = FitzFont("standard", f"{STANDARD_LABEL[std_code]} (standard PDF font)",
                                  True, fitz.Font(std_code), std_code)
        cands.append(cache[key])

    match, exact = system_font(span["font"])
    if match:
        path, name = match
        key = ("s", path)
        if key not in cache:
            cache[key] = FitzFont(
                "installed",
                f"{name} (installed on this computer" + (")" if exact else ", metric-identical twin)"),
                exact, fitz.Font(fontfile=path),
                "S" + re.sub(r"\W", "", os.path.splitext(os.path.basename(path))[0])[:20], file=path)
        cands.append(cache[key])

    code = STANDARD_EXACT.get(target)
    exact = code is not None
    if not code:
        bold, italic, serif, mono = _flag_style(span)
        base = "co" if mono else ("ti" if serif else "he")
        code = {"he": ["helv", "heit", "hebo", "hebi"], "ti": ["tiro", "tiit", "tibo", "tibi"],
                "co": ["cour", "coit", "cobo", "cobi"]}[base][bold * 2 + italic]
    key = ("b", code)
    if key not in cache:
        cache[key] = FitzFont(
            "standard",
            f"{STANDARD_LABEL[code]} (standard PDF font" + (")" if exact else ", closest look-alike)"),
            exact, fitz.Font(code), code)
    if cache[key] not in cands:
        cands.append(cache[key])
    return cands


def doc_fonts_named(doc, target, on_page):
    """Fonts on this page first, then same-named fonts elsewhere in the file."""
    seen = {f[0] for f in on_page}
    out = list(on_page)
    for page in doc:
        for f in page.get_fonts(full=True):
            if f[0] not in seen and norm(f[3]) == target and f[1] != "n/a" and f[2] != "Type3":
                seen.add(f[0])
                out.append(f)
    return out


def plan_runs(cands, text, mode):
    """Split text into runs, each drawn with the first font that has its glyphs."""
    order = cands if mode == "auto" else ([c for c in cands if c.kind == mode] or cands)
    for c in order:
        if hasattr(c, "prepare"):
            c.prepare(text)
    runs, missing = [], set()
    for ch in text:
        pick = next((c for c in order if c.has(ch)), None)
        if pick is None:
            pick = order[-1]
            missing.add(ch)
        if runs and runs[-1][0] is pick:
            runs[-1][1] += ch
        else:
            runs.append([pick, ch])
    return runs, missing


def describe(span, cands, text, mode):
    runs, missing = plan_runs(cands, text, mode)
    used = []
    for c, _ in runs:
        if all(u[0] is not c for u in used):
            chars = "".join(sorted({ch for cc, t in runs if cc is c for ch in t if not ch.isspace()}))
            used.append((c, chars))
    size = span["size"]
    return {
        "fonts": [{"label": c.label, "kind": c.kind, "exact": c.exact, "chars": ch} for c, ch in used],
        "missing": "".join(sorted(missing)),
        "width_old": round(span["bbox"][2] - span["bbox"][0], 2),
        "width_new": round(sum(c.width(t, size) for c, t in runs), 2),
    }

# --------------------------------------------------------------------- build


def _font_resource(doc, page, font_xref):
    """Name under which the page's /Resources/Font reaches font_xref (adds one if needed)."""
    for xref, _, _, _, refname, *_ in page.get_fonts(full=True):
        if xref == font_xref and refname:
            return refname
    name = f"RE{font_xref}"
    t, v = doc.xref_get_key(page.xref, "Resources")
    if t == "xref":
        holder, prefix = int(v.split()[0]), ""
    else:
        holder, prefix = page.xref, "Resources/"
    t, v = doc.xref_get_key(holder, prefix + "Font")
    if t == "xref":
        doc.xref_set_key(int(v.split()[0]), name, f"{font_xref} 0 R")
    else:
        doc.xref_set_key(holder, prefix + "Font/" + name, f"{font_xref} 0 R")
    return name


def edit_page(state, e):
    """Page an edit is on: its span's page, or the page text was added to."""
    return e["page"] if (e.get("add") or e.get("obj")) else state["spans"][e["span"]]["page"]


def added_span(state, e):
    """A stand-in span for text added on an empty spot: it borrows the look of the
    nearest text (font, size, colour) so the new words match the page."""
    like = state["spans"][e["like"]] if e.get("like") is not None else None
    base = like or {"font": "Helvetica", "size": 11.0, "flags": 0, "color": 0}
    size = base["size"]
    x, y = e["x"], e["y"]
    return {"page": e["page"], "text": "", "font": base["font"], "size": size, "flags": base["flags"],
            "color": base["color"], "bbox": [x, y - size, x, y], "origin": [x, y], "redact": None,
            "editable": True, "align": "left", "ocr": None}


STYLE_WORDS = r"(?:Bold|Italic|Oblique|Regular|Roman|Book|Semibold|SemiBold|Demi|Black|Heavy|Medium|Light)"


def styled(sp, e):
    """The span as the edit wants it drawn: its own size, colour and weight unless overridden."""
    out = dict(sp)
    if e.get("size"):
        out["size"] = float(e["size"])
    if e.get("color") is not None:
        out["color"] = int(e["color"])
    want_b, want_i = e.get("bold"), e.get("italic")
    if want_b is None and want_i is None:
        return out
    bold, italic, _, _ = _flag_style(sp)
    nb = bold if want_b is None else bool(want_b)
    ni = italic if want_i is None else bool(want_i)
    if (nb, ni) == (bold, italic):
        return out
    fam = strip_subset(sp["font"])
    fam = re.sub(r"[-, ]*" + STYLE_WORDS + r"*(?:MT|PS)?$", "", fam)
    fam = re.sub(r"(?:PS)?(?:MT)?$", "", re.sub(r"[-, ]+$", "", fam)) or "Helvetica"
    if fam.lower().startswith("times") and not (nb or ni):
        fam += "-Roman"
    out["font"] = fam + ({(True, False): "-Bold", (False, True): "-Italic", (True, True): "-BoldItalic"}.get((nb, ni), ""))
    flags = sp["flags"] & ~(16 | 2)
    out["flags"] = flags | (16 if nb else 0) | (2 if ni else 0)
    return out


def changed_pages(state):
    """Pages whose edits differ from the last build (only those need a fresh render)."""
    old, new = state.get("built", {}), state["edits"]
    keys = {k for k in set(old) | set(new) if old.get(k) != new.get(k)}
    return sorted({edit_page(state, old.get(k) or new.get(k)) for k in keys})


def build(state):
    """Re-apply every edit to a fresh copy of the original."""
    state["changed"] = changed_pages(state)
    state["built"] = json.loads(json.dumps(state["edits"]))
    cache = state.setdefault("png", {})
    for key in [k for k in cache if k[1] in state["changed"] and not k[3]]:
        del cache[key]
    doc = fitz.open("pdf", state["orig"])
    cache = {"ink": state.setdefault("ink", {})}
    by_page = {}
    for e in state["edits"].values():
        by_page.setdefault(edit_page(state, e), []).append(e)
    boxes = {}
    for pno, edits in by_page.items():
        page = doc[pno]
        objs = [e for e in edits if e.get("obj")]
        edits = [e for e in edits if not e.get("obj")]
        ocr_jobs = [(state["spans"][e["span"]], e) for e in edits
                    if not e.get("add") and state["spans"][e["span"]].get("ocr")]
        if ocr_jobs:
            import ocr
            ocr.apply_edits(doc, page, ocr_jobs)
        edits = [e for e in edits if e.get("add") or not state["spans"][e["span"]].get("ocr")]
        if not edits:
            draw_objects(page, objs, state)
            continue
        jobs, redact = [], False
        for e in edits:
            orig = added_span(state, e) if e.get("add") else state["spans"][e["span"]]
            sp = styled(orig, e)
            dx, dy = float(e.get("dx") or 0), float(e.get("dy") or 0)  # moved by dragging
            sp["origin"] = [orig["origin"][0] + dx, orig["origin"][1] + dy]
            sp["bbox"] = [orig["bbox"][0] + dx, orig["bbox"][1] + dy, orig["bbox"][2] + dx, orig["bbox"][3] + dy]
            cands = font_candidates(doc, page, sp, cache)  # before redaction
            jobs.append((sp, e, plan_runs(cands, e["text"], e.get("font", "auto"))[0]))
            if orig.get("redact"):
                page.add_redact_annot(fitz.Rect(orig["redact"]), fill=False, cross_out=False)
                redact = True
        if redact:
            try:
                page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE,
                                      graphics=fitz.PDF_REDACT_LINE_ART_NONE)
            except TypeError:
                page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE)

        raw_ops = []
        to_pdf = ~page.transformation_matrix

        def flush_raw():
            # Content is read in stream order; writing runs in reading order keeps
            # "202" + "6" from different fonts together as one word for search/copy.
            if not raw_ops:
                return
            page.wrap_contents()
            xref = doc.get_new_xref()
            doc.update_object(xref, "<<>>")
            doc.update_stream(xref, ("q\n" + "\n".join(raw_ops) + "\nQ").encode("latin-1"))
            refs = [f"{x} 0 R" for x in page.get_contents()]
            doc.xref_set_key(page.xref, "Contents", "[" + " ".join(refs + [f"{xref} 0 R"]) + "]")
            raw_ops.clear()

        for sp, e, runs in jobs:
            if not e["text"]:
                continue
            size = sp["size"]
            width = sum(c.width(t, size) for c, t in runs)
            if state.get("fit") and not e.get("add"):
                # Keep the layout: text that would run into its neighbour is set smaller.
                room = span_room(state, state["spans"][e["span"]])
                if width > room > 0:
                    k = max(0.6, room / width)
                    size, width = size * k, width * k
            x0, x1 = sp["origin"][0], sp["bbox"][2]
            align = e.get("align", sp["align"])
            x = x1 - width if align == "right" else ((x0 + x1 - width) / 2 if align == "center" else x0)
            y = sp["origin"][1]
            rgb = sp["color"]
            color = ((rgb >> 16 & 255) / 255, (rgb >> 8 & 255) / 255, (rgb & 255) / 255)
            if e.get("add"):
                boxes[e["key"]] = [round(x, 2), round(y - size * 0.95, 2), round(x + width, 2), round(y + size * 0.25, 2)]
            for c, t in runs:
                if isinstance(c, CodeFont):
                    res = _font_resource(doc, page, c.xref)
                    p = fitz.Point(x, y) * to_pdf
                    raw_ops.append(
                        f"BT /{res} {size:g} Tf {color[0]:.4f} {color[1]:.4f} {color[2]:.4f} rg "
                        f"1 0 0 1 {p.x:.3f} {p.y:.3f} Tm <{c.encode(t).hex()}> Tj ET")
                else:
                    flush_raw()
                    if c.buffer:
                        page.insert_font(fontname=c.fontname, fontbuffer=c.buffer)
                    elif c.file:
                        page.insert_font(fontname=c.fontname, fontfile=c.file)
                    # Word by word: re-embedded fonts often map the space glyph to
                    # U+00A0, so copied text would carry non-breaking spaces.
                    wx = x
                    for word in re.split(r"( +)", t):
                        if word and not word.isspace():
                            page.insert_text((wx, y), word, fontname=c.fontname, fontsize=size, color=color)
                        wx += c.width(word, size)
                x += c.width(t, size)
        flush_raw()
        draw_objects(page, objs, state)
    if state["edits"]:
        # Installed fonts are embedded whole (~1 MB for Arial); keep only the glyphs used.
        try:
            doc.subset_fonts()
        except Exception:
            pass
    data = doc.tobytes(garbage=3, deflate=True)
    doc.close()
    state["boxes"] = boxes
    state["edited"] = data
    if state.get("view"):
        state["view"].close()
    state["view"] = fitz.open("pdf", data)

def span_room(state, sp):
    """How wide a line may get before it runs into the next text on the same line
    (or past the right edge of the text on the page)."""
    cache = state.setdefault("room", {})
    if sp["id"] in cache:
        return cache[sp["id"]]
    x0, y = sp["bbox"][0], sp["origin"][1]
    same = [o for o in state["spans"] if o["page"] == sp["page"]]
    nxt = [o["bbox"][0] for o in same if o is not sp and abs(o["origin"][1] - y) < 2 and o["bbox"][0] > sp["bbox"][2] - 1]
    if nxt:
        room = min(nxt) - x0 - 3
    else:
        right = max((o["bbox"][2] for o in same), default=sp["bbox"][2])
        room = max(sp["bbox"][2], right) - x0
    cache[sp["id"]] = room
    return room


def draw_objects(page, objs, state):
    """Signatures, images and text blocks placed on the page; they stay movable until
    a tool bakes the file."""
    for e in objs:
        r = fitz.Rect(e["rect"])
        if e["obj"] == "image":
            data = state.get("images", {}).get(e.get("img"))
            if data:
                page.insert_image(r, stream=data, overlay=True, keep_proportion=True)
        elif e["obj"] == "text":
            c = e.get("color", 0x0A0A0A)
            tools.draw_text_block(page, r, e.get("lines") or [], e.get("size", 11),
                                  ((c >> 16 & 255) / 255, (c >> 8 & 255) / 255, (c & 255) / 255),
                                  e.get("bold_first", True), e.get("align", "left"))


def clean_obj(st, e):
    """A placed signature / image / text block from the client."""
    kind = e.get("obj")
    if kind not in ("image", "text"):
        raise tools.ToolError("Unknown kind of object.")
    pno = int(e["page"])
    if not 0 <= pno < len(st["check_doc"]):
        raise tools.ToolError("No such page.")
    x0, y0, x1, y1 = (float(v) for v in e["rect"])
    rec = {"key": "o" + re.sub(r"\W", "", str(e.get("oid") or e.get("key", "")))[:24], "obj": kind, "page": pno,
           "rect": [min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)], "text": "", "label": str(e.get("label") or "")[:40]}
    rec["oid"] = rec["key"][1:]
    if kind == "image":
        if e.get("img") not in st.get("images", {}):
            raise tools.ToolError("That image is no longer here. Place it again.")
        rec["img"] = e["img"]
    else:
        rec["lines"] = [str(l)[:200] for l in (e.get("lines") or [])][:12]
        rec["bold_first"] = bool(e.get("bold_first", True))
        rec["align"] = e.get("align") if e.get("align") in ("left", "center", "right") else "left"
        try:
            rec["size"] = min(72.0, max(4.0, float(e.get("size") or 11)))
        except (TypeError, ValueError):
            rec["size"] = 11.0
        st_ = clean_style({"color": e.get("color")})
        if "color" in st_:
            rec["color"] = st_["color"]
    return rec


def clean_style(e):
    """Size / colour / bold / italic overrides from the editor (missing = keep the original)."""
    out = {}
    try:
        if e.get("size") not in (None, ""):
            out["size"] = min(400.0, max(2.0, float(e["size"])))
    except (TypeError, ValueError):
        pass
    c = e.get("color")
    if isinstance(c, str) and re.fullmatch(r"#?[0-9a-fA-F]{6}", c):
        out["color"] = int(c.lstrip("#"), 16)
    elif isinstance(c, int) and 0 <= c <= 0xFFFFFF:
        out["color"] = c
    for k in ("bold", "italic"):
        if isinstance(e.get(k), bool):
            out[k] = e[k]
    return out


def clean_add(st, e):
    """Text added on an empty spot: page, baseline point and the span whose look it borrows."""
    pno = int(e["page"])
    if not 0 <= pno < len(st["check_doc"]):
        raise tools.ToolError("No such page.")
    like = e.get("like")
    like = int(like) if like is not None and 0 <= int(like) < len(st["spans"]) else None
    key = "a" + re.sub(r"\W", "", str(e["add"]))[:24]
    return {"key": key, "add": key, "page": pno, "x": float(e["x"]), "y": float(e["y"]), "like": like}


def check_ocr(sp, text, font):
    """Editor info for a span read by OCR: the shape matches are the font choices."""
    i = int(font[1:]) if re.fullmatch(r"m\d+", font or "") else 0
    m = sp["matches"][min(i, len(sp["matches"]) - 1)]
    f = fitz.Font(fontfile=m["path"])
    pct = round(100 * m["score"])
    return {
        "fonts": [{"label": f"{m['label']}, {m['size']}pt ({pct}% shape match, installed on this computer)",
                   "kind": "match", "exact": pct >= 90, "chars": ""}],
        "missing": "".join(sorted({c for c in text if not c.isspace() and not f.has_glyph(ord(c))})),
        "width_old": round(f.text_length(sp["text"], fontsize=m["size"]), 2),
        "width_new": round(f.text_length(text, fontsize=m["size"]), 2),
        "choices": [{"value": f"m{k}", "label": f"{x['label']} · {round(100 * x['score'])}%"}
                    for k, x in enumerate(sp["matches"])],
        "ocr": True,
    }

# ---------------------------------------------------------------------- http


DOWNLOADS = {}
HISTORY_LIMIT = 15


class NeedPassword(Exception):
    pass


def make_state(name, data, password=None, spans=None, edits=None, images=None, fit=False):
    """Open a PDF for editing. Password-protected files are unlocked first.

    A file restored from the library passes its saved spans (so scanned pages
    are not read again) and its saved edits.
    """
    doc = fitz.open("pdf", data)
    unlocked = False
    if doc.needs_pass:
        if not password or not doc.authenticate(password):
            raise NeedPassword("Wrong password." if password else "This PDF is password-protected.")
        data = doc.tobytes(encryption=fitz.PDF_ENCRYPT_NONE, garbage=1)
        doc = fitz.open("pdf", data)
        unlocked = True
    if spans is None:
        spans = extract_spans(doc)
    st = {
        "name": name, "orig": data, "spans": spans, "edits": {}, "lock": threading.Lock(),
        "check_doc": doc, "check_cache": {}, "view": None, "unlocked": unlocked,
        "history": [], "future": [], "images": dict(images or {}), "fit": bool(fit),
    }
    if edits:
        st["edits"] = {str(e.get("key", e.get("span"))): e for e in edits}
    build(st)
    return st


def live(st):
    """What is on the edited pages besides text: form fields and markup (their ids
    change whenever the file is rebuilt, so they are sent again after every edit)."""
    with st["lock"]:
        view = st["view"]
        return {"fields": tools.field_list(view), "annots": tools.annot_list(view)}


def payload(doc_id, st, **extra):
    doc = st["check_doc"]
    meta = dict(doc.metadata or {})
    meta["toc"] = tools.toc_text(st["view"])
    out = {"id": doc_id, "name": st["name"],
           "pages": [{"w": p.rect.width, "h": p.rect.height} for p in doc],
           "spans": st["spans"], "fonts": font_table(doc, st["spans"]),
           "warning": diagnose(doc, st["spans"]), "meta": meta, **live(st),
           "edits": list(st["edits"].values()), "unlocked": st.get("unlocked"),
           "can_undo": bool(st["history"]), "can_redo": bool(st["future"]),
           "size": len(st["edited"]), "boxes": st.get("boxes", {}), "fit": bool(st.get("fit")),
           "steps": [x for h in st["history"] + [st] for x in (h.get("baked"), h.get("step")) if x]}
    out.update(extra)
    return out


def edits_summary(st):
    """What the text edits and placed items before a tool run were (the tool makes them
    part of the page, so they would otherwise vanish from the edits list)."""
    es = list(st["edits"].values())
    if not es:
        return None
    parts = []
    changed = sum(1 for e in es if e.get("span") is not None and e.get("text"))
    removed = sum(1 for e in es if e.get("span") is not None and not e.get("text"))
    added = sum(1 for e in es if e.get("add"))
    placed = [e.get("label") or ("text block" if e.get("obj") == "text" else "image") for e in es if e.get("obj")]
    if changed:
        parts.append(f"{changed} line{'s' if changed > 1 else ''} changed")
    if removed:
        parts.append(f"{removed} removed")
    if added:
        parts.append(f"{added} added")
    if placed:
        parts.append("placed " + ", ".join(placed))
    return {"label": "Text and placed items", "note": "; ".join(parts) + ". Now part of the page."}


def replace_doc(doc_id, st, data, note, label=None):
    """A tool changed the document: the result becomes the open file, the old one is kept for undo."""
    new = make_state(st["name"], data)
    new["step"] = {"label": label or "Change", "note": note or ""}
    new["baked"] = edits_summary(st)
    st.get("png", {}).clear()
    new["history"] = (st["history"] + [st])[-HISTORY_LIMIT:]
    new["last_note"] = note
    DOCS[doc_id] = new
    touched(doc_id)
    return new


# ------------------------------------------------------------------- library
# Every open document is listed (DOCS). "Save" also writes it to a folder outside
# the repo so it survives a restart: the base PDF the edits apply to, the edited
# PDF, and the edits and text spans as JSON (spans saved so scans are not re-read).

LIB_DIR = os.environ.get("PICA_LIBRARY") or os.path.join(
    os.environ.get("LOCALAPPDATA") or os.path.expanduser("~/.local/share"), "Pica", "library")
META = {}                      # doc id -> {"opened": order, "rev": n, "saved_rev": n or None}
LIB_LOCK = threading.Lock()
_ORDER = iter(range(1, 1 << 62))
ID_RE = re.compile(r"[0-9a-f]{32}")


def lib_path(doc_id, *parts):
    if not ID_RE.fullmatch(doc_id or ""):
        raise tools.ToolError("Unknown file.")
    return os.path.join(LIB_DIR, doc_id, *parts)


def lib_saved(doc_id):
    try:
        return os.path.isfile(lib_path(doc_id, "doc.json"))
    except tools.ToolError:
        return False


def lib_read(doc_id):
    with open(lib_path(doc_id, "doc.json"), encoding="utf-8") as f:
        return json.load(f)


def track(doc_id):
    """A document became open (opened, made by a tool, or restored from the library)."""
    META.setdefault(doc_id, {"opened": next(_ORDER), "rev": 0, "saved_rev": None})


def touched(doc_id):
    """The document changed: a saved copy on disk is now out of date."""
    if doc_id in META:
        META[doc_id]["rev"] += 1


def _write(path, data):
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def lib_save(doc_id, st):
    import datetime
    folder = lib_path(doc_id)
    os.makedirs(folder, exist_ok=True)
    with st["lock"]:
        orig, edited = st["orig"], st["edited"]
        spans = json.dumps(st["spans"]).encode("utf-8")
        info = {"name": st["name"], "edits": list(st["edits"].values()),
                "unlocked": bool(st.get("unlocked")), "fit": bool(st.get("fit")), "pages": st["view"].page_count,
                "size": len(edited), "saved": datetime.datetime.now().isoformat(timespec="seconds")}
    _write(os.path.join(folder, "original.pdf"), orig)
    _write(os.path.join(folder, "edited.pdf"), edited)
    _write(os.path.join(folder, "spans.json"), spans)
    used = {e["img"] for e in info["edits"] if e.get("img")}
    if used:
        os.makedirs(os.path.join(folder, "images"), exist_ok=True)
        for h in used:
            if h in st.get("images", {}):
                _write(os.path.join(folder, "images", h), st["images"][h])
    _write(os.path.join(folder, "doc.json"), json.dumps(info).encode("utf-8"))  # last: marks it complete
    track(doc_id)
    META[doc_id]["saved_rev"] = META[doc_id]["rev"]


def lib_restore(doc_id):
    """Open a saved file again (after a restart). Undo history starts fresh."""
    with LIB_LOCK:
        if doc_id in DOCS:
            return DOCS[doc_id]
        info = lib_read(doc_id)
        with open(lib_path(doc_id, "original.pdf"), "rb") as f:
            orig = f.read()
        try:
            with open(lib_path(doc_id, "spans.json"), encoding="utf-8") as f:
                spans = json.load(f)
        except Exception:
            spans = None  # read the text again
        images = {}
        folder = lib_path(doc_id, "images")
        if os.path.isdir(folder):
            for h in os.listdir(folder):
                with open(os.path.join(folder, h), "rb") as f:
                    images[h] = f.read()
        try:
            st = make_state(info["name"], orig, spans=spans, edits=info.get("edits"), images=images, fit=info.get("fit"))
        except Exception as ex:  # edits no longer apply: fall back to the edited PDF as it was saved
            print(f"Library: rebuilding {doc_id} failed ({ex}); opening the saved edited copy.", flush=True)
            with open(lib_path(doc_id, "edited.pdf"), "rb") as f:
                st = make_state(info["name"], f.read())
        st["unlocked"] = info.get("unlocked", False)
        DOCS[doc_id] = st
        track(doc_id)
        META[doc_id]["saved_rev"] = META[doc_id]["rev"]
        return st


def _close_states(st):
    """Close every PyMuPDF document a state and its undo/redo history hold."""
    seen, todo = set(), [st]
    while todo:
        s = todo.pop()
        if id(s) in seen:
            continue
        seen.add(id(s))
        todo += s.get("history", []) + s.get("future", [])
        s.get("png", {}).clear()
        for key in ("check_doc", "view"):
            try:
                if s.get(key):
                    s[key].close()
            except Exception:
                pass


def lib_remove(doc_id):
    """Close a document (frees it, its history and its renders) and delete its saved copy."""
    import shutil
    st = DOCS.pop(doc_id, None)
    META.pop(doc_id, None)
    if st:
        with st["lock"]:
            _close_states(st)
    if lib_saved(doc_id):
        shutil.rmtree(lib_path(doc_id), ignore_errors=True)


def lib_list():
    rows = []
    for doc_id, st in list(DOCS.items()):
        m = META.get(doc_id) or {}
        saved = lib_saved(doc_id)
        rows.append({"id": doc_id, "name": st["name"], "pages": st["view"].page_count, "size": len(st["edited"]),
                     "open": True, "saved": saved, "stale": saved and m.get("rev") != m.get("saved_rev"),
                     "order": m.get("opened", 0)})
    rows.sort(key=lambda r: r["order"])
    if os.path.isdir(LIB_DIR):
        disk = []
        for doc_id in os.listdir(LIB_DIR):
            if doc_id in DOCS or not lib_saved(doc_id):
                continue
            try:
                info = lib_read(doc_id)
            except Exception:
                continue
            disk.append({"id": doc_id, "name": info.get("name", "document.pdf"), "pages": info.get("pages"),
                         "size": info.get("size"), "open": False, "saved": True, "stale": False,
                         "when": info.get("saved", "")})
        rows += sorted(disk, key=lambda r: r["when"], reverse=True)
    return {"files": rows, "folder": LIB_DIR}


# ------------------------------------------------------------- saved items
# Signatures, initials, text blocks and letterheads, kept on this computer next to
# the library so they survive clearing the browser.

ASSET_DIR = os.environ.get("PICA_ASSETS") or os.path.join(os.path.dirname(LIB_DIR), "assets")
ASSET_KINDS = ("signature", "initials", "text", "letterhead")
ASSET_LOCK = threading.Lock()


def assets_read():
    try:
        with open(os.path.join(ASSET_DIR, "index.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


def assets_write(items):
    os.makedirs(ASSET_DIR, exist_ok=True)
    _write(os.path.join(ASSET_DIR, "index.json"), json.dumps(items, indent=1).encode("utf-8"))


def assets_public(items):
    return [dict(a, img=f"/api/asset?id={a['id']}") if a.get("has_img") else a for a in items]


def asset_add(body):
    import datetime
    kind = body.get("kind")
    if kind not in ASSET_KINDS:
        raise tools.ToolError("Unknown kind of item.")
    item = {"id": uuid.uuid4().hex, "kind": kind, "name": (body.get("name") or kind.capitalize()).strip()[:60],
            "created": datetime.datetime.now().isoformat(timespec="seconds")}
    for k in ("lines", "size", "color", "align", "bold_first", "pages", "rule", "margin"):
        if k in body:
            item[k] = body[k]
    if isinstance(item.get("lines"), list):
        item["lines"] = [str(l)[:200] for l in item["lines"]][:12]
    img = body.get("image") or ""
    if img:
        m = re.match(r"data:image/(png|jpeg|webp);base64,(.+)$", img, re.S)
        if not m:
            raise tools.ToolError("Images must be PNG, JPEG or WebP.")
        data = base64.b64decode(m.group(2))
        if len(data) > 8 * 1024 * 1024:
            raise tools.ToolError("That image is too big (8 MB at most).")
        os.makedirs(ASSET_DIR, exist_ok=True)
        _write(os.path.join(ASSET_DIR, item["id"] + ".img"), data)
        item["has_img"], item["mime"] = True, "image/" + m.group(1)
    if kind in ("signature", "initials") and not item.get("has_img"):
        raise tools.ToolError("A signature needs an image.")
    with ASSET_LOCK:
        items = assets_read()
        items.insert(0, item)
        assets_write(items)
    return item


def asset_delete(asset_id):
    if not ID_RE.fullmatch(asset_id or ""):
        raise tools.ToolError("Unknown item.")
    with ASSET_LOCK:
        items = [a for a in assets_read() if a["id"] != asset_id]
        assets_write(items)
    try:
        os.remove(os.path.join(ASSET_DIR, asset_id + ".img"))
    except OSError:
        pass


def tool_context(st):
    if not st:
        return {"name": "document.pdf"}
    ocr_spans = [s for s in st["spans"] if s.get("ocr")]
    ocr_text = {}
    for s in ocr_spans:
        ocr_text.setdefault(s["page"], []).append(s["text"])
    return {"name": st["name"], "title": (st["check_doc"].metadata or {}).get("title"),
            "ocr_spans": ocr_spans, "ocr_text": {k: "\n".join(v) for k, v in ocr_text.items()}}


def reorganize(data, items):
    """Pages view: rebuild the document from a list of {src, rotate} / {blank: true}."""
    src = fitz.open("pdf", data)
    out = fitz.open()
    last = src[0].rect
    for it in items:
        if it.get("blank"):
            out.new_page(width=last.width, height=last.height)
            continue
        i = int(it["src"])
        out.insert_pdf(src, from_page=i, to_page=i)
        page = out[-1]
        last = src[i].rect
        if it.get("rotate"):
            page.set_rotation((page.rotation + int(it["rotate"])) % 360)
    if not out.page_count:
        raise tools.ToolError("A PDF needs at least one page.")
    return out.tobytes(garbage=3, deflate=True)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json", headers=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        return self.rfile.read(int(self.headers.get("Content-Length", 0)))

    def _state(self, doc_id):
        st = DOCS.get(doc_id)
        if not st:
            self._send(404, {"error": "That PDF is no longer open. Load it again."})
        return st

    def _attachment(self, name, data, mime):
        ascii_fn = name.encode("ascii", "replace").decode().replace('"', "")
        disp = 'attachment; filename="' + ascii_fn + "\"; filename*=UTF-8''" + quote(name)
        return self._send(200, data, mime, {"Content-Disposition": disp})

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path in ("/", "/index.html"):
            with open(os.path.join(HERE, "index.html"), "rb") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")
        if u.path in ("/favicon.svg", "/logo.svg"):
            with open(os.path.join(HERE, "logo.svg"), "rb") as f:
                return self._send(200, f.read(), "image/svg+xml")
        if u.path == "/api/tools":
            return self._send(200, tools.catalog())
        if u.path == "/api/library":
            return self._send(200, lib_list())
        if u.path == "/api/assets":
            return self._send(200, assets_public(assets_read()))
        if u.path == "/api/asset":
            a = next((a for a in assets_read() if a["id"] == q.get("id") and a.get("has_img")), None)
            if not a:
                return self._send(404, {"error": "That item is gone."})
            with open(os.path.join(ASSET_DIR, a["id"] + ".img"), "rb") as f:
                return self._send(200, f.read(), a.get("mime", "image/png"))
        if u.path == "/api/doc":
            # Switch to an open file, or reopen one saved in the library.
            doc_id = q.get("id", "")
            st = DOCS.get(doc_id)
            if not st:
                if not lib_saved(doc_id):
                    return self._send(404, {"error": "That file is no longer open or saved."})
                try:
                    st = lib_restore(doc_id)
                except Exception as ex:
                    return self._send(500, {"error": f"Could not reopen it: {type(ex).__name__}: {ex}"})
            return self._send(200, payload(doc_id, st))
        if u.path == "/api/file":
            item = DOWNLOADS.get(q.get("t"))
            if not item:
                return self._send(404, {"error": "That download has expired. Run the tool again."})
            return self._attachment(*item)
        if u.path in ("/api/render", "/api/thumb"):
            st = self._state(q.get("id"))
            if not st:
                return
            with st["lock"]:
                src = st["check_doc"] if q.get("orig") else st["view"]
                n = int(q.get("page", 0))
                if n >= src.page_count:
                    return self._send(404, {"error": "no such page"})
                cache = st.setdefault("png", {})
                key = (u.path, n, q.get("w") or q.get("z") or "", bool(q.get("orig")))
                png = cache.get(key)
                if png is None:
                    page = src[n]
                    if u.path == "/api/thumb":
                        zoom = float(q.get("w", 180)) / page.rect.width
                    else:
                        zoom = min(5.0, max(1.0, float(q.get("z", ZOOM))))
                    png = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False).tobytes("png")
                    if len(cache) > 300:
                        cache.clear()
                    cache[key] = png
            return self._send(200, png, "image/png")
        if u.path == "/api/download":
            st = self._state(q.get("id"))
            if not st:
                return
            base = re.sub(r"\.pdf$", "", st["name"], flags=re.I)
            if q.get("inline"):  # for printing
                return self._send(200, st["edited"], "application/pdf")
            return self._attachment(base + "-edited.pdf", st["edited"], "application/pdf")
        self._send(404, {"error": "not found"})

    def do_POST(self):
        u = urlparse(self.path)
        try:
            if u.path == "/api/open":
                data = self._body()
                name = unquote(self.headers.get("X-Filename", "document.pdf"))
                password = unquote(self.headers.get("X-Password", "")) or None
                try:
                    st = make_state(name, data, password)
                except NeedPassword as ex:
                    return self._send(401, {"error": str(ex), "needs_password": True})
                doc_id = uuid.uuid4().hex
                DOCS[doc_id] = st
                track(doc_id)
                return self._send(200, payload(doc_id, st))
            body = json.loads(self._body() or b"{}")
            if u.path == "/api/tool":
                tool = body.get("tool")
                doc_id = body.get("id")
                st = DOCS.get(doc_id) if doc_id else None
                if doc_id and not st:
                    return self._send(404, {"error": "That PDF is no longer open. Load it again."})
                files = [(f["name"], base64.b64decode(f["data"])) for f in body.get("files", [])]
                with (st["lock"] if st else threading.Lock()):
                    data = st["edited"] if st else None
                    result = tools.run(tool, data, body.get("params"), files, tool_context(st))
                if isinstance(result, tools.Pdf):
                    if st and not result.new_name:
                        new = replace_doc(doc_id, st, result.data, result.note,
                                          (tools.BY_ID.get(tool) or {}).get("title") or tools.INTERNAL_LABEL.get(tool))
                    else:
                        doc_id = uuid.uuid4().hex
                        name = result.new_name or (re.sub(r"\.[^.]+$", "", files[0][0]) + ".pdf" if files else "document.pdf")
                        new = DOCS[doc_id] = make_state(name, result.data)
                        track(doc_id)
                    return self._send(200, payload(doc_id, new, note=result.note, replaced=True))
                if isinstance(result, tools.Download):
                    token = uuid.uuid4().hex
                    DOWNLOADS[token] = (result.name, result.data, result.mime)
                    while len(DOWNLOADS) > 20:
                        DOWNLOADS.pop(next(iter(DOWNLOADS)))
                    return self._send(200, {"download": f"/api/file?t={token}", "name": result.name,
                                            "size": len(result.data), "note": result.note})
                return self._send(200, {"info": {"title": result.title, "rows": result.rows}, "note": result.note})
            if u.path == "/api/assets":
                asset_add(body)
                return self._send(200, assets_public(assets_read()))
            if u.path == "/api/assets/delete":
                asset_delete(body.get("id"))
                return self._send(200, assets_public(assets_read()))
            if u.path == "/api/library/delete":
                for doc_id in body.get("ids", []):
                    lib_remove(doc_id)
                return self._send(200, lib_list())
            if u.path == "/api/library/clear":
                for doc_id in [r["id"] for r in lib_list()["files"]]:
                    lib_remove(doc_id)
                return self._send(200, lib_list())
            st = self._state(body.get("id"))
            if not st:
                return
            if u.path == "/api/image":
                raw = body.get("data") or ""
                m = re.match(r"data:image/[\w.+-]+;base64,(.+)$", raw, re.S)
                data = base64.b64decode(m.group(1) if m else raw)
                if not data or len(data) > 12 * 1024 * 1024:
                    raise tools.ToolError("That image is empty or too big.")
                import hashlib
                h = hashlib.sha1(data).hexdigest()[:20]
                st.setdefault("images", {})[h] = data
                return self._send(200, {"img": h})
            if u.path == "/api/library/save":
                lib_save(body["id"], st)
                return self._send(200, lib_list())
            if u.path == "/api/pages":
                with st["lock"]:
                    data = reorganize(st["edited"], body.get("pages", []))
                new = replace_doc(body["id"], st, data, "Page changes applied.", "Pages")
                return self._send(200, payload(body["id"], new, note=new["last_note"], replaced=True))
            if u.path in ("/api/undo", "/api/redo"):
                if u.path == "/api/undo" and st["history"]:
                    prev = st["history"][-1]
                    prev["future"] = [st] + st["future"]
                    DOCS[body["id"]] = prev
                    touched(body["id"])
                    return self._send(200, payload(body["id"], prev, note="Undone.", replaced=True))
                if u.path == "/api/redo" and st["future"]:
                    nxt = st["future"][0]
                    nxt["future"] = st["future"][1:]
                    DOCS[body["id"]] = nxt
                    touched(body["id"])
                    return self._send(200, payload(body["id"], nxt, note="Redone.", replaced=True))
                return self._send(200, {"nothing": True})
            if u.path == "/api/check":
                style = clean_style(body)
                if body.get("add"):
                    sp = added_span(st, clean_add(st, body))
                else:
                    sp = st["spans"][int(body["span"])]
                if sp.get("ocr"):
                    return self._send(200, check_ocr(sp, body.get("text", ""), body.get("font", "m0")))
                with st["lock"]:
                    doc = st["check_doc"]
                    sp = dict(styled(sp, style), bbox=sp["bbox"])
                    cands = font_candidates(doc, doc[sp["page"]], sp, st["check_cache"])
                    info = describe(sp, cands, body.get("text", ""), body.get("font", "auto"))
                    names = {"embedded": "From the PDF", "installed": "Installed copy", "standard": "Standard font"}
                    kinds = sorted({c.kind for c in cands}, key=list(names).index)
                    info["choices"] = [{"value": "auto", "label": "Best match"}] + \
                                      [{"value": k, "label": names[k]} for k in kinds]
                return self._send(200, info)
            if u.path == "/api/edits":
                edits = {}
                for e in body.get("edits", []):
                    if e.get("obj"):
                        rec = clean_obj(st, e)
                        edits[rec["key"]] = rec
                        continue
                    font = e.get("font", "auto")
                    rec = {"text": e.get("text", ""), "font": font,
                           "match": int(font[1:]) if re.fullmatch(r"m\d+", font) else 0, **clean_style(e)}
                    if e.get("add"):
                        rec.update(clean_add(st, e), align="left")
                        if not rec["text"]:
                            continue
                    else:
                        sp = st["spans"][int(e["span"])]
                        if not sp["editable"]:
                            continue
                        rec.update(key=str(int(e["span"])), span=int(e["span"]), align=e.get("align", sp["align"]))
                        for k in ("dx", "dy"):
                            try:
                                v = max(-3000.0, min(3000.0, float(e.get(k) or 0)))
                            except (TypeError, ValueError):
                                v = 0.0
                            if v:
                                rec[k] = round(v, 2)
                    edits[rec["key"]] = rec
                with st["lock"]:
                    fit = bool(body.get("fit"))
                    if fit != bool(st.get("fit")):
                        st["fit"], st["built"] = fit, {}  # every edited line is laid out again
                    st["edits"] = edits
                    build(st)
                touched(body["id"])
                return self._send(200, {"ok": True, "count": len(edits), "size": len(st["edited"]),
                                        "changed": st.get("changed", []), "boxes": st.get("boxes", {}), **live(st)})
        except tools.ToolError as ex:
            return self._send(400, {"error": str(ex)})
        except Exception as ex:  # surface the reason in the UI
            return self._send(500, {"error": f"{type(ex).__name__}: {ex}"})
        self._send(404, {"error": "not found"})


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    url = f"http://localhost:{PORT}"
    print(f"Pica running at {url}  (Ctrl+C to stop)", flush=True)
    try:
        import ocr
        threading.Thread(target=ocr.warm, daemon=True).start()
    except Exception:
        pass
    if "--no-browser" not in sys.argv:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
