"""PDF tools: organize, edit, convert, secure, optimize.

Feature set modelled on what BentoPDF and PDFCraft offer, written from scratch
on PyMuPDF (both projects are AGPL; no code is taken from them).

Every tool is `fn(doc, params, files, ctx) -> Result` and is listed in TOOLS
with the form fields the UI should show. A tool returns one of:
  Pdf(bytes, note)                 the result replaces the open document (undoable)
  Download(name, bytes, mime, note) a file to save; the open document is unchanged
  Info(title, rows)                a table to show
"""
import datetime
import io
import math
import re
import zipfile
from dataclasses import dataclass, field

import fitz

PAPER = {"A4": (595.28, 841.89), "Letter": (612, 792), "Legal": (612, 1008), "A3": (841.89, 1190.55),
         "A5": (419.53, 595.28)}


@dataclass
class Pdf:
    data: bytes
    note: str = ""
    new_name: str = None  # set: open as a new file instead of replacing the open one


@dataclass
class Download:
    name: str
    data: bytes
    mime: str = "application/octet-stream"
    note: str = ""


@dataclass
class Info:
    title: str
    rows: list = field(default_factory=list)  # [[col, col, ...], ...], first row = header
    note: str = ""


class ToolError(Exception):
    pass

# ------------------------------------------------------------------ helpers


def pages_from(spec, count):
    """'1-3, 5, 8-' (1-based) -> [0, 1, 2, 4, 7, ...]. Empty = every page."""
    spec = (spec or "").strip()
    if not spec or spec.lower() == "all":
        return list(range(count))
    out = []
    for part in re.split(r"[,\s]+", spec):
        if not part:
            continue
        m = re.fullmatch(r"(\d*)\s*-\s*(\d*)", part)
        if m:
            a = int(m.group(1) or 1)
            b = int(m.group(2) or count)
        elif part.isdigit():
            a = b = int(part)
        elif part.lower() in ("first", "last"):
            a = b = 1 if part.lower() == "first" else count
        elif part.lower() in ("odd", "even"):
            out += [i for i in range(count) if (i % 2 == 0) == (part.lower() == "odd")]
            continue
        else:
            raise ToolError(f"Couldn't read the page range '{part}'. Use e.g. 1-3, 5, 8-")
        if a > b:
            a, b = b, a
        out += [i - 1 for i in range(a, b + 1) if 1 <= i <= count]
    if not out:
        raise ToolError("That page range doesn't match any page.")
    return list(dict.fromkeys(out))


def ranges_list(spec, count):
    """'1-3; 4-6; 7-' -> [[0,1,2],[3,4,5],[6..]]  (semicolon or newline separated groups)."""
    groups = [g for g in re.split(r"[;\n]+", spec or "") if g.strip()]
    if not groups:
        raise ToolError("Give at least one range, e.g. 1-3; 4-6")
    return [pages_from(g, count) for g in groups]


def save(doc, **kw):
    opts = dict(garbage=3, deflate=True)
    opts.update(kw)
    return doc.tobytes(**opts)


def stem(name):
    return re.sub(r"\.pdf$", "", name or "document", flags=re.I)


def color(hexstr, default=(0, 0, 0)):
    m = re.fullmatch(r"#?([0-9a-fA-F]{6})", hexstr or "")
    if not m:
        return default
    v = int(m.group(1), 16)
    return ((v >> 16 & 255) / 255, (v >> 8 & 255) / 255, (v & 255) / 255)


def num(p, key, default, lo=None, hi=None):
    try:
        v = float(p.get(key, default))
    except (TypeError, ValueError):
        v = float(default)
    if lo is not None:
        v = max(lo, v)
    if hi is not None:
        v = min(hi, v)
    return v


def zip_bytes(items):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in items:
            z.writestr(name, data)
    return buf.getvalue()


def open_pdf(name, data):
    try:
        d = fitz.open("pdf", data)
    except Exception:
        raise ToolError(f"{name} is not a readable PDF.")
    if d.needs_pass:
        raise ToolError(f"{name} is password-protected. Open it in the editor first to unlock it.")
    return d


def fmt_tokens(text, n, total, ctx):
    return (text.replace("{n}", str(n)).replace("{total}", str(total))
            .replace("{date}", datetime.date.today().strftime("%b %d, %Y"))
            .replace("{title}", ctx.get("title") or stem(ctx.get("name")))
            .replace("{filename}", ctx.get("name") or ""))


def place(rect, where, w, h, margin):
    """Top-left corner for a w x h box at a named position inside rect."""
    vert, _, horiz = where.partition("-")
    x = {"left": rect.x0 + margin, "center": (rect.x0 + rect.x1 - w) / 2,
         "right": rect.x1 - margin - w}.get(horiz, (rect.x0 + rect.x1 - w) / 2)
    y = {"top": rect.y0 + margin, "middle": (rect.y0 + rect.y1 - h) / 2,
         "bottom": rect.y1 - margin - h}.get(vert, rect.y1 - margin - h)
    return x, y


def text_at(page, text, where, size, rgb, margin, opacity=1.0):
    font = fitz.Font("helv")
    w = font.text_length(text, fontsize=size)
    x, y = place(page.rect, where, w, size, margin)
    page.insert_text((x, y + size * 0.8), text, fontname="helv", fontsize=size, color=rgb,
                     fill_opacity=opacity, overlay=True)


def _blend_overlay(doc, page, mode, rgb):
    """Paint the page with a blend mode (Difference = invert, Saturation = greyscale).
    Text and vectors stay selectable and sharp."""
    gs = doc.get_new_xref()
    doc.update_object(gs, f"<</Type/ExtGState/BM/{mode}>>")
    name = f"GSb{gs}"
    t, v = doc.xref_get_key(page.xref, "Resources")
    holder, prefix = (int(v.split()[0]), "") if t == "xref" else (page.xref, "Resources/")
    t, v = doc.xref_get_key(holder, prefix + "ExtGState")
    if t == "xref":
        doc.xref_set_key(int(v.split()[0]), name, f"{gs} 0 R")
    else:
        doc.xref_set_key(holder, prefix + "ExtGState/" + name, f"{gs} 0 R")
    r = page.mediabox
    # Blend against real white paper: an unpainted page is transparent, and
    # Difference/Saturation over nothing just leaves the overlay colour.
    page.draw_rect(page.rect, color=None, fill=(1, 1, 1), overlay=False)
    page.wrap_contents()
    xref = doc.get_new_xref()
    doc.update_object(xref, "<<>>")
    doc.update_stream(xref, (f"q /{name} gs {rgb[0]} {rgb[1]} {rgb[2]} rg "
                             f"{r.x0} {r.y0} {r.width} {r.height} re f Q").encode())
    refs = [f"{x} 0 R" for x in page.get_contents()]
    doc.xref_set_key(page.xref, "Contents", "[" + " ".join(refs + [f"{xref} 0 R"]) + "]")


def _render_gray(page, dpi=40):
    pix = page.get_pixmap(dpi=dpi, colorspace=fitz.csGRAY, alpha=False)
    return pix

# ================================================================== ORGANIZE


def t_merge(doc, p, files, ctx):
    pdfs = [f for f in files if f[0].lower().endswith(".pdf")]
    if not pdfs:
        raise ToolError("Add at least one PDF to merge.")
    out = fitz.open()
    if doc is not None and p.get("where") == "end":
        out.insert_pdf(doc)
    for name, data in pdfs:
        out.insert_pdf(open_pdf(name, data))
    if doc is not None and p.get("where") == "start":
        out.insert_pdf(doc)
    return Pdf(save(out), f"Merged {len(pdfs)} file(s); {out.page_count} pages now.")


def t_alternate(doc, p, files, ctx):
    if not files:
        raise ToolError("Add the second PDF.")
    other = open_pdf(*files[0])
    b = list(range(other.page_count))
    if p.get("reverse"):
        b.reverse()
    out = fitz.open()
    for i in range(max(doc.page_count, len(b))):
        if i < doc.page_count:
            out.insert_pdf(doc, from_page=i, to_page=i)
        if i < len(b):
            out.insert_pdf(other, from_page=b[i], to_page=b[i])
    return Pdf(save(out), f"Interleaved: {out.page_count} pages.")


def t_split(doc, p, files, ctx):
    n = doc.page_count
    mode = p.get("mode", "each")
    if mode == "each":
        groups = [[i] for i in range(n)]
    elif mode == "every":
        k = int(num(p, "every", 2, 1))
        groups = [list(range(i, min(i + k, n))) for i in range(0, n, k)]
    else:
        groups = ranges_list(p.get("ranges"), n)
    base = stem(ctx.get("name"))
    items = []
    for gi, g in enumerate(groups, 1):
        part = fitz.open()
        for i in g:
            part.insert_pdf(doc, from_page=i, to_page=i)
        label = f"{g[0] + 1}" if len(g) == 1 else f"{g[0] + 1}-{g[-1] + 1}"
        items.append((f"{base}-part{gi:02d}-p{label}.pdf", save(part)))
    return Download(f"{base}-split.zip", zip_bytes(items), "application/zip", f"{len(items)} files in a ZIP.")


def t_extract(doc, p, files, ctx):
    sel = pages_from(p.get("pages"), doc.page_count)
    out = fitz.open()
    for i in sel:
        out.insert_pdf(doc, from_page=i, to_page=i)
    if p.get("replace"):
        return Pdf(save(out), f"Kept {len(sel)} page(s).")
    return Download(f"{stem(ctx.get('name'))}-pages.pdf", save(out), "application/pdf", f"{len(sel)} page(s) extracted.")


def t_delete(doc, p, files, ctx):
    sel = set(pages_from(p.get("pages"), doc.page_count))
    if len(sel) >= doc.page_count:
        raise ToolError("That would delete every page.")
    doc.delete_pages(sorted(sel))
    return Pdf(save(doc), f"Deleted {len(sel)} page(s).")


def t_rotate(doc, p, files, ctx):
    sel = pages_from(p.get("pages"), doc.page_count)
    ang = p.get("angle", "90")
    if ang != "custom":
        a = int(ang)
        for i in sel:
            doc[i].set_rotation((doc[i].rotation + a) % 360)
        return Pdf(save(doc), f"Rotated {len(sel)} page(s) by {a}°.")
    deg = num(p, "degrees", 15, -360, 360)
    out = fitz.open()
    src = fitz.open("pdf", save(doc))
    for i in range(doc.page_count):
        r = src[i].rect
        if i in sel and deg % 360:
            rad = math.radians(deg)
            w = abs(r.width * math.cos(rad)) + abs(r.height * math.sin(rad))
            h = abs(r.width * math.sin(rad)) + abs(r.height * math.cos(rad))
            page = out.new_page(width=w, height=h)
            page.show_pdf_page(page.rect, src, i, rotate=-deg)
        else:
            out.insert_pdf(src, from_page=i, to_page=i)
    return Pdf(save(out), f"Rotated {len(sel)} page(s) by {deg:g}°.")


def t_reverse(doc, p, files, ctx):
    out = fitz.open()
    for i in reversed(range(doc.page_count)):
        out.insert_pdf(doc, from_page=i, to_page=i)
    return Pdf(save(out), "Page order reversed.")


def t_blank(doc, p, files, ctx):
    after = int(num(p, "after", doc.page_count, 0, doc.page_count))
    count = int(num(p, "count", 1, 1, 100))
    ref = doc[max(0, after - 1)].rect
    for k in range(count):
        doc.new_page(pno=after + k, width=ref.width, height=ref.height)
    return Pdf(save(doc), f"Inserted {count} blank page(s) after page {after}.")


def t_nup(doc, p, files, ctx):
    per = int(p.get("per", "2"))
    cols, rows = {2: (2, 1), 4: (2, 2), 6: (3, 2), 9: (3, 3), 16: (4, 4)}[per]
    first = doc[0].rect
    sheet = p.get("sheet", "same")
    W, H = PAPER.get(sheet, (first.width, first.height))
    if (cols > rows) != (W > H):  # landscape sheets for 2-up / 6-up
        W, H = H, W
    gap = 6 if p.get("border") else 0
    out = fitz.open()
    cw, ch = W / cols, H / rows
    for start in range(0, doc.page_count, per):
        sheet_page = out.new_page(width=W, height=H)
        for k in range(per):
            i = start + k
            if i >= doc.page_count:
                break
            c, r = k % cols, k // cols
            cell = fitz.Rect(c * cw + gap, r * ch + gap, (c + 1) * cw - gap, (r + 1) * ch - gap)
            sheet_page.show_pdf_page(cell, doc, i)
            if p.get("border"):
                sheet_page.draw_rect(cell, color=(0.75, 0.75, 0.75), width=0.5)
    return Pdf(save(out), f"{doc.page_count} pages on {out.page_count} sheet(s), {per} per sheet.")


def t_divide(doc, p, files, ctx):
    vertical = p.get("direction", "vertical") == "vertical"
    out = fitz.open()
    for i in range(doc.page_count):
        r = doc[i].rect
        halves = ([fitz.Rect(r.x0, r.y0, r.x0 + r.width / 2, r.y1), fitz.Rect(r.x0 + r.width / 2, r.y0, r.x1, r.y1)]
                  if vertical else
                  [fitz.Rect(r.x0, r.y0, r.x1, r.y0 + r.height / 2), fitz.Rect(r.x0, r.y0 + r.height / 2, r.x1, r.y1)])
        for h in halves:
            page = out.new_page(width=h.width, height=h.height)
            page.show_pdf_page(page.rect, doc, i, clip=h)
    return Pdf(save(out), f"Each page split in two: {out.page_count} pages.")


def t_single(doc, p, files, ctx):
    gap = num(p, "gap", 0, 0, 200)
    width = max(pg.rect.width for pg in doc)
    height = sum(pg.rect.height for pg in doc) + gap * (doc.page_count - 1)
    scale = min(1.0, 14400 / height)  # PDF's largest page size
    out = fitz.open()
    page = out.new_page(width=width * scale, height=height * scale)
    y = 0
    for i, pg in enumerate(doc):
        r = pg.rect
        page.show_pdf_page(fitz.Rect(0, y, r.width * scale, y + r.height * scale), doc, i)
        y += (r.height + gap) * scale
    note = "All pages stitched into one long page." + (" Scaled down to fit PDF's maximum page length." if scale < 1 else "")
    return Pdf(save(out), note)


def t_remove_blank(doc, p, files, ctx):
    tol = num(p, "sensitivity", 99.5, 90, 100)
    blank = []
    for i, page in enumerate(doc):
        if page.get_text().strip():
            continue
        pix = _render_gray(page)
        s = pix.samples
        white = sum(1 for b in s if b > 235) / max(1, len(s)) * 100
        if white >= tol:
            blank.append(i)
    if not blank:
        return Info("Remove blank pages", [["Result"], ["No blank pages found."]])
    if len(blank) == doc.page_count:
        raise ToolError("Every page looks blank. Nothing removed.")
    doc.delete_pages(blank)
    return Pdf(save(doc), f"Removed {len(blank)} blank page(s): {', '.join(str(i + 1) for i in blank)}.")

# ===================================================================== EDIT


def t_page_numbers(doc, p, files, ctx):
    where = p.get("position", "bottom-center")
    fmt = p.get("format") or "{n}"
    start = int(num(p, "start", 1))
    size = num(p, "size", 10, 4, 72)
    rgb = color(p.get("color"), (0.2, 0.2, 0.2))
    skip = 1 if p.get("skip_first") else 0
    total = doc.page_count - skip
    for i, page in enumerate(doc):
        if i < skip:
            continue
        text = fmt.replace("{n}", str(i - skip + start)).replace("{total}", str(total + start - 1))
        text_at(page, text, where, size, rgb, num(p, "margin", 28, 0, 200))
    return Pdf(save(doc), f"Numbered {total} page(s).")


def t_header_footer(doc, p, files, ctx):
    size = num(p, "size", 9, 4, 48)
    rgb = color(p.get("color"), (0.35, 0.35, 0.35))
    margin = num(p, "margin", 24, 0, 200)
    sel = set(pages_from(p.get("pages"), doc.page_count))
    total = doc.page_count
    slots = [("top-left", "hl"), ("top-center", "hc"), ("top-right", "hr"),
             ("bottom-left", "fl"), ("bottom-center", "fc"), ("bottom-right", "fr")]
    if not any((p.get(k) or "").strip() for _, k in slots):
        raise ToolError("Type something in at least one header or footer box.")
    for i, page in enumerate(doc):
        if i not in sel:
            continue
        for where, key in slots:
            t = (p.get(key) or "").strip()
            if t:
                text_at(page, fmt_tokens(t, i + 1, total, ctx), where, size, rgb, margin)
    return Pdf(save(doc), f"Header/footer added to {len(sel)} page(s).")


def t_watermark(doc, p, files, ctx):
    sel = pages_from(p.get("pages"), doc.page_count)
    opacity = num(p, "opacity", 20, 1, 100) / 100
    angle = num(p, "angle", 45, -180, 180)
    imgs = [f for f in files if re.search(r"\.(png|jpe?g|webp|bmp|gif)$", f[0], re.I)]
    text = (p.get("text") or "").strip()
    if not text and not imgs:
        raise ToolError("Type watermark text or add an image.")
    tile = p.get("layout") == "tile"
    for i in sel:
        page = doc[i]
        r = page.rect
        if imgs:
            from PIL import Image
            im = Image.open(io.BytesIO(imgs[0][1])).convert("RGBA")
            a = im.getchannel("A").point(lambda v: int(v * opacity))
            im.putalpha(a)
            buf = io.BytesIO()
            im.save(buf, "PNG")
            w = r.width * num(p, "scale", 40, 5, 100) / 100
            h = w * im.height / im.width
            box = fitz.Rect((r.width - w) / 2, (r.height - h) / 2, (r.width + w) / 2, (r.height + h) / 2)
            page.insert_image(box, stream=buf.getvalue(), overlay=True)
        if text:
            size = num(p, "size", 60, 6, 300)
            rgb = color(p.get("color"), (0.6, 0.6, 0.6))
            tw = fitz.Font("hebo").text_length(text, fontsize=size)
            centers = ([fitz.Point(x, y) for y in range(int(r.height * 0.15), int(r.height), int(max(size * 4, 120)))
                        for x in range(int(r.width * 0.2), int(r.width), int(max(tw * 0.9, 160)))]
                       if tile else [r.tl + (r.br - r.tl) / 2])
            for c in centers:
                page.insert_text(fitz.Point(c.x - tw / 2, c.y + size * 0.35), text, fontname="hebo",
                                 fontsize=size, color=rgb, fill_opacity=opacity, overlay=True,
                                 morph=(c, fitz.Matrix(-angle)))
    return Pdf(save(doc), f"Watermarked {len(sel)} page(s).")


def t_crop(doc, p, files, ctx):
    sel = pages_from(p.get("pages"), doc.page_count)
    mm = 72 / 25.4
    auto = p.get("auto")
    for i in sel:
        page = doc[i]
        if page.rotation:
            page.remove_rotation()
        if auto:
            pix = page.get_pixmap(dpi=50, colorspace=fitz.csGRAY, alpha=False)
            k = page.rect.width / pix.width
            rows = [y for y in range(pix.height) if any(pix.samples[y * pix.width + x] < 235 for x in range(pix.width))]
            cols = [x for x in range(pix.width) if any(pix.samples[y * pix.width + x] < 235 for y in range(pix.height))]
            if not rows:
                continue
            pad = num(p, "pad", 5, 0, 100) * mm
            box = fitz.Rect(cols[0] * k - pad, rows[0] * k - pad, (cols[-1] + 1) * k + pad, (rows[-1] + 1) * k + pad)
            box = box & page.rect
        else:
            t, r, b, l = (num(p, k, 0, 0, 500) * mm for k in ("top", "right", "bottom", "left"))
            box = fitz.Rect(l, t, page.rect.width - r, page.rect.height - b)
            if box.is_empty:
                raise ToolError("The margins are larger than the page.")
        page.set_cropbox(box)
    return Pdf(save(doc), f"Cropped {len(sel)} page(s).")


def t_background(doc, p, files, ctx):
    rgb = color(p.get("color"), (1, 1, 0.94))
    sel = pages_from(p.get("pages"), doc.page_count)
    for i in sel:
        doc[i].draw_rect(doc[i].rect, color=None, fill=rgb, overlay=False)
    return Pdf(save(doc), f"Background set on {len(sel)} page(s).")


def t_invert(doc, p, files, ctx):
    sel = pages_from(p.get("pages"), doc.page_count)
    for i in sel:
        _blend_overlay(doc, doc[i], "Difference", (1, 1, 1))
    return Pdf(save(doc), f"Inverted {len(sel)} page(s). Text stays selectable.")


def t_greyscale(doc, p, files, ctx):
    sel = pages_from(p.get("pages"), doc.page_count)
    for i in sel:
        _blend_overlay(doc, doc[i], "Saturation", (0.5, 0.5, 0.5))
    return Pdf(save(doc), f"{len(sel)} page(s) in greyscale. Text stays selectable.")


def t_place(doc, p, files, ctx):
    """Internal: drop a signature/stamp image, or a redaction box, on a page."""
    page = doc[int(p["page"])]
    r = fitz.Rect(*p["rect"])
    if p.get("kind") == "redact":
        page.add_redact_annot(r, fill=color(p.get("color"), (0, 0, 0)))
        page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_PIXELS)
        return Pdf(save(doc), "Area permanently blacked out.")
    if not files:
        raise ToolError("No image to place.")
    page.insert_image(r, stream=files[0][1], overlay=True, keep_proportion=True)
    return Pdf(save(doc), "Placed on the page.")


def t_flatten(doc, p, files, ctx):
    doc.bake(annots=True, widgets=True)
    return Pdf(save(doc), "Forms and annotations are now part of the page.")


def t_remove_annots(doc, p, files, ctx):
    n = 0
    keep_links = p.get("keep_links", True)
    for page in doc:
        for a in list(page.annots() or []):
            page.delete_annot(a)
            n += 1
        if not keep_links:
            for l in page.get_links():
                page.delete_link(l)
                n += 1
    return Pdf(save(doc), f"Removed {n} annotation(s).")


def t_metadata(doc, p, files, ctx):
    md = dict(doc.metadata or {})
    for k in ("title", "author", "subject", "keywords", "creator", "producer"):
        if k in p:
            md[k] = p[k]
    doc.set_metadata(md)
    return Pdf(save(doc), "Document properties saved.")


def t_text_color(doc, p, files, ctx):
    """Recolour every text fill (rg/g/k operators inside BT...ET)."""
    rgb = color(p.get("color"), (0, 0, 0))
    sel = pages_from(p.get("pages"), doc.page_count)
    new = f"{rgb[0]:.3f} {rgb[1]:.3f} {rgb[2]:.3f} rg".encode()
    pat = re.compile(rb"(BT.*?ET)", re.S)
    op = re.compile(rb"(?<![\w.])(-?[\d.]+\s+){3}rg\b|(?<![\w.])(-?[\d.]+\s+)g\b|(?<![\w.])(-?[\d.]+\s+){4}k\b")
    for i in sel:
        page = doc[i]
        page.clean_contents()
        for x in page.get_contents():
            s = doc.xref_stream(x)
            s = pat.sub(lambda m: b"BT " + new + b" " + op.sub(new, m.group(1)[2:]), s)
            doc.update_stream(x, s)
    return Pdf(save(doc), f"Text recoloured on {len(sel)} page(s).")

# ================================================================== CONVERT


def t_images_to_pdf(doc, p, files, ctx):
    from PIL import Image
    imgs = [f for f in files if not f[0].lower().endswith(".pdf")]
    if not imgs:
        raise ToolError("Add one or more images.")
    size = p.get("size", "fit")
    margin = num(p, "margin", 0, 0, 200)
    out = fitz.open() if (doc is None or not p.get("append")) else doc
    for name, data in imgs:
        try:
            im = Image.open(io.BytesIO(data))
            im.load()
        except Exception:
            raise ToolError(f"{name} is not an image this tool can read.")
        frames = []
        try:
            for k in range(getattr(im, "n_frames", 1)):  # multi-page TIFF
                im.seek(k)
                frames.append(im.convert("RGBA" if im.mode in ("RGBA", "LA", "P") else "RGB").copy())
        except EOFError:
            pass
        for fr in frames:
            buf = io.BytesIO()
            fr.save(buf, "PNG" if fr.mode == "RGBA" else "JPEG", quality=92)
            if size == "fit":
                W, H = fr.width * 0.75 + 2 * margin, fr.height * 0.75 + 2 * margin
            else:
                W, H = PAPER[size]
                if (fr.width > fr.height) != (W > H):
                    W, H = H, W
            page = out.new_page(width=W, height=H)
            page.insert_image(fitz.Rect(margin, margin, W - margin, H - margin), stream=buf.getvalue(),
                              keep_proportion=True)
    return Pdf(save(out), f"{len(imgs)} image(s) made into {out.page_count} page(s).")


def t_to_images(doc, p, files, ctx):
    fmt = p.get("format", "png")
    dpi = int(num(p, "dpi", 150, 36, 600))
    sel = pages_from(p.get("pages"), doc.page_count)
    base = stem(ctx.get("name"))
    items = []
    for i in sel:
        pix = doc[i].get_pixmap(dpi=dpi, alpha=False)
        data = pix.tobytes("jpeg", jpg_quality=90) if fmt == "jpg" else pix.tobytes("png")
        items.append((f"{base}-page{i + 1:03d}.{fmt}", data))
    if len(items) == 1:
        return Download(items[0][0], items[0][1], "image/" + ("jpeg" if fmt == "jpg" else "png"))
    return Download(f"{base}-images.zip", zip_bytes(items), "application/zip", f"{len(items)} images in a ZIP.")


def t_to_text(doc, p, files, ctx):
    parts = []
    ocr_text = ctx.get("ocr_text") or {}
    for i, page in enumerate(doc):
        t = page.get_text("text", sort=True).strip() or ocr_text.get(i, "")
        parts.append(f"--- Page {i + 1} ---\n{t}")
    return Download(f"{stem(ctx.get('name'))}.txt", "\n\n".join(parts).encode("utf-8"), "text/plain; charset=utf-8")


def t_extract_images(doc, p, files, ctx):
    items, seen = [], set()
    for i, page in enumerate(doc):
        for img in page.get_images(full=True):
            xref = img[0]
            if xref in seen:
                continue
            seen.add(xref)
            try:
                info = doc.extract_image(xref)
            except Exception:
                continue
            if info and info.get("width", 0) * info.get("height", 0) >= int(num(p, "min", 32, 1)) ** 2:
                items.append((f"page{i + 1:03d}-img{xref}.{info['ext']}", info["image"]))
    if not items:
        return Info("Extract images", [["Result"], ["No embedded images in this PDF."]])
    return Download(f"{stem(ctx.get('name'))}-images.zip", zip_bytes(items), "application/zip", f"{len(items)} image(s).")


def t_searchable(doc, p, files, ctx):
    """OCR PDF: an invisible text layer over pages that were read with OCR."""
    spans = ctx.get("ocr_spans") or []
    if not spans:
        return Info("Make searchable", [["Result"], ["This PDF already has real text; nothing to add."]])
    for sp in spans:
        page = doc[sp["page"]]
        m = sp["matches"][0]
        # the matched font gives the hidden text the same widths as the visible letters,
        # so selections line up with what you see
        name = "O" + re.sub(r"\W", "", m["label"])[:20]
        page.insert_font(fontname=name, fontfile=m["path"])
        font = fitz.Font(fontfile=m["path"])
        x, y = m["origin"]
        for word in sp["text"].split(" "):  # word by word: no U+00A0 spaces in copied text
            if word:
                page.insert_text(fitz.Point(x, y), word, fontname=name, fontsize=m["size"],
                                 render_mode=3, overlay=True)
            x += font.text_length(word + " ", fontsize=m["size"])
    return Pdf(save(doc), f"Added a searchable text layer ({len(spans)} lines). Ctrl+F now works in any viewer.")

# ===================================================== SECURE & OPTIMIZE


def t_compress(doc, p, files, ctx):
    level = p.get("level", "medium")
    before = len(ctx.get("bytes") or save(doc))
    target, quality = {"light": (200, 85), "medium": (150, 75), "strong": (96, 60)}[level]
    try:
        doc.rewrite_images(dpi_threshold=target + 20, dpi_target=target, quality=quality)
    except Exception:
        pass
    try:
        doc.subset_fonts()
    except Exception:
        pass
    data = save(doc, garbage=4, deflate=True, deflate_images=True, deflate_fonts=True, clean=True, use_objstms=1)
    if len(data) >= before:
        return Info("Compress", [["Before", "After"], [f"{before / 1024:.0f} KB", f"{len(data) / 1024:.0f} KB"]],
                    "Already as small as this level can make it; nothing changed.")
    return Pdf(data, f"{before / 1024:.0f} KB → {len(data) / 1024:.0f} KB ({100 - 100 * len(data) / before:.0f}% smaller).")


def t_encrypt(doc, p, files, ctx):
    user = p.get("password") or ""
    owner = p.get("owner") or user
    if not user and not owner:
        raise ToolError("Set a password.")
    perm = fitz.PDF_PERM_ACCESSIBILITY
    for key, bit in (("print", fitz.PDF_PERM_PRINT | fitz.PDF_PERM_PRINT_HQ), ("copy", fitz.PDF_PERM_COPY),
                     ("modify", fitz.PDF_PERM_MODIFY | fitz.PDF_PERM_ASSEMBLE),
                     ("annotate", fitz.PDF_PERM_ANNOTATE | fitz.PDF_PERM_FORM)):
        if p.get(key, True):
            perm |= bit
    data = save(doc, encryption=fitz.PDF_ENCRYPT_AES_256, user_pw=user, owner_pw=owner, permissions=perm)
    return Download(f"{stem(ctx.get('name'))}-protected.pdf", data, "application/pdf",
                    "Saved a password-protected copy. The open document stays unlocked.")


def t_decrypt(doc, p, files, ctx):
    return Download(f"{stem(ctx.get('name'))}-unlocked.pdf", save(doc, encryption=fitz.PDF_ENCRYPT_NONE),
                    "application/pdf", "Saved a copy without a password.")


def t_sanitize(doc, p, files, ctx):
    doc.scrub(attached_files=True, clean_pages=True, embedded_files=True, hidden_text=True,
              javascript=True, metadata=True, redactions=True, redact_images=0, remove_links=bool(p.get("links")),
              reset_fields=False, reset_responses=True, thumbnails=True, xml_metadata=True)
    return Pdf(save(doc, garbage=4), "Removed metadata, scripts, attachments, hidden text and thumbnails.")


def t_remove_metadata(doc, p, files, ctx):
    doc.set_metadata({})
    doc.del_xml_metadata()
    return Pdf(save(doc), "Metadata removed.")


def t_repair(doc, p, files, ctx):
    raw = ctx.get("bytes") or b""
    fixed = fitz.open("pdf", raw) if raw else doc
    was = fixed.is_repaired
    data = save(fixed, garbage=4, clean=True)
    return Pdf(data, "File structure was damaged and has been rebuilt." if was else "File checked and rewritten cleanly.")


def t_page_info(doc, p, files, ctx):
    rows = [["Page", "Size (pt)", "Size (mm)", "Paper", "Orientation", "Rotation"]]
    for i, page in enumerate(doc):
        r = page.rect
        w, h = r.width, r.height
        paper = next((k for k, (a, b) in PAPER.items() if {round(a), round(b)} == {round(w), round(h)}), "custom")
        rows.append([i + 1, f"{w:.0f} × {h:.0f}", f"{w * 25.4 / 72:.0f} × {h * 25.4 / 72:.0f}", paper,
                     "landscape" if w > h else "portrait", f"{page.rotation}°"])
    return Info("Page dimensions", rows)


def t_fix_size(doc, p, files, ctx):
    W, H = PAPER[p.get("size", "A4")]
    out = fitz.open()
    for i, pg in enumerate(doc):
        w, h = (H, W) if pg.rect.width > pg.rect.height else (W, H)
        page = out.new_page(width=w, height=h)
        page.show_pdf_page(page.rect, doc, i, keep_proportion=True)
    return Pdf(save(out), f"Every page is now {p.get('size', 'A4')}.")


def t_attach(doc, p, files, ctx):
    if not files:
        raise ToolError("Add the files to attach.")
    for name, data in files:
        doc.embfile_add(name, data, filename=name)
    return Pdf(save(doc), f"Attached {len(files)} file(s).")


def t_extract_attachments(doc, p, files, ctx):
    names = doc.embfile_names()
    if not names:
        return Info("Attachments", [["Result"], ["This PDF has no attached files."]])
    items = [(doc.embfile_info(n).get("filename") or n, doc.embfile_get(n)) for n in names]
    return Download(f"{stem(ctx.get('name'))}-attachments.zip", zip_bytes(items), "application/zip",
                    f"{len(items)} attachment(s).")


def t_compare(doc, p, files, ctx):
    import difflib
    import numpy as np
    if not files:
        raise ToolError("Add the PDF to compare with.")
    other = open_pdf(*files[0])
    out = fitz.open()
    summary = []
    for i in range(max(doc.page_count, other.page_count)):
        a = doc[i] if i < doc.page_count else None
        b = other[i] if i < other.page_count else None
        if a is None or b is None:
            summary.append(f"Page {i + 1}: only in {'the open file' if b is None else files[0][0]}")
            src = a or b
            pg = out.new_page(width=src.rect.width, height=src.rect.height)
            pg.show_pdf_page(pg.rect, src.parent, src.number)
            continue
        pa = a.get_pixmap(dpi=100, alpha=False)
        pb = b.get_pixmap(matrix=fitz.Matrix(pa.width / b.rect.width, pa.height / b.rect.height), alpha=False)
        A = np.frombuffer(pa.samples, np.uint8).reshape(pa.height, pa.width, 3).astype(np.int16)
        B = np.frombuffer(pb.samples, np.uint8).reshape(pb.height, pb.width, 3).astype(np.int16)
        h, w = min(A.shape[0], B.shape[0]), min(A.shape[1], B.shape[1])
        diff = np.abs(A[:h, :w] - B[:h, :w]).max(axis=2) > 40
        base = (A[:h, :w] * 0.35 + 255 * 0.65).astype(np.uint8)
        base[diff] = [230, 30, 30]
        pct = diff.mean() * 100
        ta, tb = a.get_text().split(), b.get_text().split()
        changes = [f"{'−' if op[0] == '-' else '+'} {op[2:]}" for op in difflib.ndiff(ta, tb) if op[0] in "+-"]
        summary.append(f"Page {i + 1}: {'identical' if pct == 0 else f'{pct:.2f}% of the page differs'}"
                       + (f"; words changed: {'  '.join(changes[:30])}" if changes else ""))
        pix = fitz.Pixmap(fitz.csRGB, w, h, base.tobytes(), False)
        pg = out.new_page(width=a.rect.width, height=a.rect.height)
        pg.insert_image(pg.rect, pixmap=pix)
    cover = out.new_page(pno=0, width=595, height=842)
    cover.insert_htmlbox(fitz.Rect(48, 48, 547, 800),
                         "<h2 style='font-family:sans-serif'>Comparison</h2>"
                         f"<p style='font-family:sans-serif;font-size:10px'>{ctx.get('name')} vs {files[0][0]}. "
                         "Red marks where the pages differ.</p>"
                         + "".join(f"<p style='font-family:sans-serif;font-size:9px'>{s}</p>" for s in summary))
    return Download(f"compare-{stem(ctx.get('name'))}.pdf", save(out), "application/pdf",
                    " · ".join(s.split(";")[0] for s in summary[:6]))


# ================================================================ finding text (redaction)
# Matches are found in the text layer character by character, and in text read by
# OCR (scans), so a pattern like an email address can be removed from a scan too.

PATTERNS = {
    "emails": (r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", re.I),
    "phones": (r"(?<![\w/.-])\+?\(?\d[\d ().-]{7,}\d(?![\w/-])", 0),
    "cards": (r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)", 0),
    "ibans": (r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,3})?\b", 0),
    "ssn": (r"(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)", 0),
    "dates": (r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+\d{1,2},?\s+\d{2,4}\b"
              r"|\b\d{1,2}\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?,?\s+\d{2,4}\b"
              r"|\b\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}\b|\b\d{4}-\d{2}-\d{2}\b", re.I),
}
PATTERN_LABEL = {"emails": "email", "phones": "phone", "cards": "card number", "ibans": "IBAN",
                 "ssn": "ID number", "dates": "date", "terms": "word", "custom": "pattern"}


def _luhn(digits):
    total, alt = 0, False
    for d in reversed(digits):
        d = int(d) * (2 if alt else 1)
        total += d - 9 if d > 9 else d
        alt = not alt
    return total % 10 == 0


def _keep(kind, text):
    digits = re.sub(r"\D", "", text)
    if kind == "cards":
        return 13 <= len(digits) <= 19 and _luhn(digits)
    if kind == "phones":
        return 9 <= len(digits) <= 15 and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text.strip())
    return True


def search_rules(p):
    rules = []
    terms = [t.strip() for t in re.split(r"[\n,]+", p.get("terms") or "") if t.strip()]
    for t in terms:
        rules.append(("terms", re.compile(re.escape(t), re.I)))
    for k, (rx, fl) in PATTERNS.items():
        if p.get(k):
            rules.append((k, re.compile(rx, fl)))
    if (p.get("custom") or "").strip():
        try:
            rules.append(("custom", re.compile(p["custom"].strip())))
        except re.error as ex:
            raise ToolError(f"The custom pattern isn't valid: {ex}")
    if not rules:
        raise ToolError("Type words to find, or tick at least one kind of information.")
    return rules


def find_matches(doc, rules, ctx, pages=None):
    """[(page, rect, text, kind)] for every rule, in the text layer and in OCR text."""
    out = []
    for page in doc:
        if pages is not None and page.number not in pages:
            continue
        for b in page.get_text("rawdict")["blocks"]:
            for line in b.get("lines", []):
                chars = [c for s in line["spans"] for c in s["chars"]]
                text = "".join(c["c"] for c in chars)
                for kind, rx in rules:
                    for m in rx.finditer(text):
                        if m.end() <= m.start() or not _keep(kind, m.group()):
                            continue
                        r = fitz.Rect()
                        for c in chars[m.start():m.end()]:
                            r |= fitz.Rect(c["bbox"])
                        if not r.is_empty:
                            out.append((page.number, r, m.group(), kind))
    for sp in ctx.get("ocr_spans") or []:
        if pages is not None and sp["page"] not in pages:
            continue
        text = sp["text"]
        x0, y0, x1, y1 = sp["bbox"]
        for kind, rx in rules:
            for m in rx.finditer(text):
                if m.end() <= m.start() or not _keep(kind, m.group()):
                    continue
                w = (x1 - x0) / max(1, len(text))
                out.append((sp["page"], fitz.Rect(x0 + w * m.start() - 1, y0, x0 + w * m.end() + 1, y1), m.group(), kind))
    # One stretch of text is one match: an IBAN's digits are not also a phone number.
    kept = []
    for hit in sorted(out, key=lambda h: -len(h[2])):
        if not any(k[0] == hit[0] and (k[1] & hit[1]).get_area() > 0.5 * hit[1].get_area() for k in kept):
            kept.append(hit)
    return sorted(kept, key=lambda h: (h[0], h[1].y0, h[1].x0))


def t_redact_text(doc, p, files, ctx):
    rules = search_rules(p)
    hits = find_matches(doc, rules, ctx)
    if not hits:
        return Info("Redact", [["Result"], ["Nothing matched. Text in scans is searched too, as read by OCR."]])
    if p.get("action", "preview") == "preview":
        rows = [["Page", "Kind", "Found"]] + [[str(pno + 1), PATTERN_LABEL.get(k, k), t] for pno, _, t, k in hits[:300]]
        return Info("Will be removed", rows, f"{len(hits)} match(es). Check them, then choose "
                                             "'Remove them for good' and run again.")
    rgb = color(p.get("color"), (0, 0, 0))
    by_page = {}
    for pno, r, _, _ in hits:
        by_page.setdefault(pno, []).append(r)
    for pno, rects in by_page.items():
        page = doc[pno]
        for r in rects:
            page.add_redact_annot(r, fill=rgb)
        page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_PIXELS)
    return Pdf(save(doc), f"Permanently removed {len(hits)} match(es) on {len(by_page)} page(s).")

# ================================================================ Bates numbering


def t_bates(doc, p, files, ctx):
    start = int(num(p, "start", 1, 0))
    digits = int(num(p, "digits", 6, 1, 12))
    prefix, suffix = p.get("prefix") or "", p.get("suffix") or ""
    size = num(p, "size", 9, 4, 48)
    rgb = color(p.get("color"), (0, 0, 0))
    where = p.get("position", "bottom-right")
    sel = pages_from(p.get("pages"), doc.page_count)
    n = start
    for i in sel:
        text_at(doc[i], f"{prefix}{n:0{digits}d}{suffix}", where, size, rgb, num(p, "margin", 20, 0, 200))
        n += 1
    first, last = f"{prefix}{start:0{digits}d}{suffix}", f"{prefix}{n - 1:0{digits}d}{suffix}"
    return Pdf(save(doc), f"Bates numbered {first} to {last}. The next file starts at {n}.")

# ================================================================ bookmarks


def toc_text(doc):
    """The outline as editable text: two spaces per level, then 'Title | page'."""
    return "\n".join("  " * (lvl - 1) + f"{title} | {page}" for lvl, title, page, *_ in doc.get_toc(simple=True))


def _headings(doc):
    sizes, spans = {}, []
    for page in doc:
        for b in page.get_text("dict")["blocks"]:
            for line in b.get("lines", []):
                text = "".join(s["text"] for s in line["spans"]).strip()
                if not text:
                    continue
                size = round(max(s["size"] for s in line["spans"]), 1)
                sizes[size] = sizes.get(size, 0) + len(text)
                bold = any(s["flags"] & 16 or "bold" in s["font"].lower() for s in line["spans"])
                spans.append((page.number, size, bold, text, line["bbox"][1]))
    if not sizes:
        return []
    body = max(sizes, key=sizes.get)
    big = sorted({s for s in sizes if s >= body * 1.15}, reverse=True)[:3]
    # Text repeated on most pages is a running header or letterhead, not a heading.
    pages_of = {}
    for pno, _, _, text, _ in spans:
        pages_of.setdefault(text, set()).add(pno)
    running = {t for t, ps in pages_of.items() if len(ps) >= 2 and len(ps) > doc.page_count / 2}
    toc, last = [], None
    for pno, size, bold, text, y in spans:
        if text in running:
            last = None
            continue
        if size in big and (bold or size >= body * 1.3) and 2 <= len(text) <= 120 and not re.fullmatch(r"[\d\W]+", text):
            lvl = big.index(size) + 1
            if (toc and last and last[0] == pno and toc[-1][0] == lvl and 0 < y - last[1] < size * 1.6
                    and len(toc[-1][1]) + len(text) < 120):
                toc[-1][1] += " " + text  # a heading wrapped over two lines
                last = (pno, y)
                continue
            toc.append([lvl, text, pno + 1])
            last = (pno, y)
        else:
            last = None
    # levels must start at 1 and never jump down by more than one
    out, prev = [], 0
    for lvl, text, page in toc:
        lvl = min(lvl, prev + 1)
        out.append([lvl, text, page])
        prev = lvl
    return out


def t_bookmarks(doc, p, files, ctx):
    mode = p.get("mode", "list")
    if mode == "clear":
        doc.set_toc([])
        return Pdf(save(doc), "Bookmarks removed.")
    if mode == "headings":
        toc = _headings(doc)
        if not toc:
            raise ToolError("No headings stood out (text larger than the body text).")
        doc.set_toc(toc)
        return Pdf(save(doc), f"Made {len(toc)} bookmark(s) from the headings. Edit them here any time.")
    toc, prev = [], 0
    for raw in (p.get("toc") or "").splitlines():
        if not raw.strip():
            continue
        indent = len(raw) - len(raw.lstrip(" \t"))
        lvl = min(prev + 1, indent // 2 + 1)
        m = re.fullmatch(r"\s*(.+?)\s*(?:\|\s*|\.{2,}\s*|\s)(\d+)\s*", raw)
        if not m:
            raise ToolError(f"Give each line a page number, like 'Introduction | 3' (line: {raw.strip()[:40]}).")
        page = int(m.group(2))
        if not 1 <= page <= doc.page_count:
            raise ToolError(f"Page {page} doesn't exist (line: {m.group(1)[:40]}).")
        toc.append([lvl, m.group(1), page])
        prev = lvl
    doc.set_toc(toc)
    return Pdf(save(doc), f"Saved {len(toc)} bookmark(s)." if toc else "Bookmarks removed.")

# ================================================================ web page / HTML to PDF


def _browser():
    import os
    import shutil
    for path in [os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
                 os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
                 os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
                 os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe")]:
        if os.path.isfile(path):
            return path
    return shutil.which("msedge") or shutil.which("chrome") or shutil.which("chromium")


def t_html_to_pdf(doc, p, files, ctx):
    """Print a web page or an HTML file to PDF with the browser already on this PC."""
    import os
    import subprocess
    import tempfile
    from urllib.parse import urlparse
    exe = _browser()
    if not exe:
        raise ToolError("This needs Microsoft Edge or Google Chrome installed.")
    url = (p.get("url") or "").strip()
    pages = [f for f in files if re.search(r"\.(html?|mhtml|svg|txt)$", f[0], re.I)]
    tmp = tempfile.mkdtemp(prefix="pica-html-")
    if pages:
        name, data = pages[0]
        src = os.path.join(tmp, re.sub(r"[^\w.-]", "_", name))
        with open(src, "wb") as f:
            f.write(data)
        url, title = "file:///" + src.replace("\\", "/"), stem(re.sub(r"\.\w+$", "", name))
    elif url:
        if not re.match(r"^[a-z]+://", url, re.I):
            url = "https://" + url
        if urlparse(url).scheme not in ("http", "https"):
            raise ToolError("Give a web address starting with http:// or https://")
        title = re.sub(r"[^\w.-]+", "-", urlparse(url).netloc + urlparse(url).path).strip("-") or "web-page"
    else:
        raise ToolError("Type a web address or add an HTML file.")
    out = os.path.join(tmp, "page.pdf")
    args = [exe, "--headless=new", "--disable-gpu", "--no-first-run", "--disable-extensions",
            f"--user-data-dir={os.path.join(tmp, 'profile')}", f"--print-to-pdf={out}"]
    if not p.get("header"):
        args.append("--no-pdf-header-footer")
    args.append(url)
    try:
        subprocess.run(args, timeout=90, capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        raise ToolError("The page took too long to load.")
    if not os.path.isfile(out) or os.path.getsize(out) < 200:
        raise ToolError("The browser could not print that page. Check the address and try again.")
    with open(out, "rb") as f:
        data = f.read()
    import shutil
    shutil.rmtree(tmp, ignore_errors=True)
    n = fitz.open("pdf", data).page_count
    return Pdf(data, f"Saved the page as a {n}-page PDF.", new_name=title[:80] + ".pdf")

# ================================================================ markup (annotations)


def _text_rects(page, rect, ctx):
    """Line rectangles of the words inside rect (text layer, else OCR text, else rect)."""
    lines = {}
    for x0, y0, x1, y1, w, b, l, _ in page.get_text("words"):
        r = fitz.Rect(x0, y0, x1, y1)
        c = fitz.Point((x0 + x1) / 2, (y0 + y1) / 2)
        if c in rect:
            lines.setdefault((b, l), fitz.Rect())
            lines[(b, l)] |= r
    if lines:
        return sorted(lines.values(), key=lambda r: (r.y0, r.x0))
    out = []
    for sp in ctx.get("ocr_spans") or []:
        r = fitz.Rect(sp["bbox"])
        if sp["page"] == page.number and r.intersects(rect):
            out.append(r & rect if (r & rect).width > 4 else r)
    return out or [rect]


def t_annotate(doc, p, files, ctx):
    """Internal: one piece of markup from the Markup toolbar."""
    page = doc[int(p["page"])]
    kind = p.get("kind")
    rgb = color(p.get("color"), (1, 0.85, 0))
    width = num(p, "width", 2, 0.5, 20)
    opacity = num(p, "opacity", 100, 5, 100) / 100
    if kind in ("highlight", "underline", "strike", "squiggly"):
        rects = _text_rects(page, fitz.Rect(*p["rect"]), ctx)
        add = {"highlight": page.add_highlight_annot, "underline": page.add_underline_annot,
               "strike": page.add_strikeout_annot, "squiggly": page.add_squiggly_annot}[kind]
        a = add(quads=[r.quad for r in rects])
        note = f"{kind.capitalize()} added to {len(rects)} line(s)."
    elif kind == "note":
        x, y = p["point"]
        a = page.add_text_annot(fitz.Point(x, y), p.get("text") or "", icon="Comment")
        a.set_info(title=p.get("author") or "Pica")
        note = "Note added."
    elif kind == "ink":
        strokes = [[(float(x), float(y)) for x, y in s] for s in p.get("strokes") or [] if len(s) > 1]
        if not strokes:
            raise ToolError("Draw on the page first.")
        a = page.add_ink_annot(strokes)
        a.set_border(width=width)
        note = "Drawing added."
    elif kind in ("rect", "ellipse"):
        r = fitz.Rect(*p["rect"])
        a = page.add_rect_annot(r) if kind == "rect" else page.add_circle_annot(r)
        a.set_border(width=width)
        note = "Shape added."
    elif kind in ("line", "arrow"):
        x0, y0, x1, y1 = p["rect"]
        a = page.add_line_annot(fitz.Point(x0, y0), fitz.Point(x1, y1))
        a.set_border(width=width)
        if kind == "arrow":
            a.set_line_ends(fitz.PDF_ANNOT_LE_NONE, fitz.PDF_ANNOT_LE_OPEN_ARROW)
        note = "Arrow added." if kind == "arrow" else "Line added."
    else:
        raise ToolError("Unknown markup.")
    a.set_colors(stroke=rgb)
    a.set_opacity(opacity)
    a.update()
    return Pdf(save(doc), note)


def annot_list(doc):
    """Markup on the pages, so the UI can offer to remove it."""
    out = []
    for page in doc:
        for a in page.annots() or []:
            if a.type[0] in (fitz.PDF_ANNOT_LINK, fitz.PDF_ANNOT_WIDGET, fitz.PDF_ANNOT_POPUP):
                continue
            r = a.rect
            out.append({"page": page.number, "xref": a.xref, "type": a.type[1], "rect": [r.x0, r.y0, r.x1, r.y1],
                        "text": (a.info or {}).get("content", "")[:200]})
    return out


def t_annot_move(doc, p, files, ctx):
    """Internal: drag a note, drawing, box, circle or arrow somewhere else, or give it a
    new rectangle ("rect", from its resize handles): points are scaled into the new box."""
    page = doc[int(p["page"])]
    for a in page.annots() or []:
        if a.xref != int(p["xref"]):
            continue
        old = a.rect
        if p.get("rect"):
            new = fitz.Rect(*[float(v) for v in p["rect"]]).normalize()
            if new.width < 2 or new.height < 2:
                raise ToolError("That is too small.")
            if a.type[0] == fitz.PDF_ANNOT_TEXT:
                raise ToolError("Notes keep their size. Drag to move them.")
        else:
            dx, dy = float(p.get("dx", 0)), float(p.get("dy", 0))
            new = fitz.Rect(old.x0 + dx, old.y0 + dy, old.x1 + dx, old.y1 + dy)
        sx = new.width / old.width if old.width else 1
        sy = new.height / old.height if old.height else 1

        def at(x, y):
            return new.x0 + (x - old.x0) * sx, new.y0 + (y - old.y0) * sy
        kind = a.type[0]
        if kind in (fitz.PDF_ANNOT_LINE, fitz.PDF_ANNOT_INK, fitz.PDF_ANNOT_POLY_LINE, fitz.PDF_ANNOT_POLYGON):
            # These are drawn from their points: shift every point.
            info, rgb, width, opacity = a.info, a.colors.get("stroke"), a.border.get("width", 2), a.opacity
            ends = a.line_ends if kind == fitz.PDF_ANNOT_LINE else None
            verts = a.vertices
            if p.get("rect"):
                # scale the points' own box, so the stroke's padding stays the same
                flat = [pt for st in verts for pt in st] if verts and isinstance(verts[0][0], (list, tuple)) else list(verts)
                xs, ys = [x for x, _ in flat], [y for _, y in flat]
                pb = fitz.Rect(min(xs), min(ys), max(xs), max(ys))
                nb = fitz.Rect(new.x0 + pb.x0 - old.x0, new.y0 + pb.y0 - old.y0, new.x1 - (old.x1 - pb.x1), new.y1 - (old.y1 - pb.y1))
                old, new = pb, nb
                sx = new.width / old.width if old.width else 1
                sy = new.height / old.height if old.height else 1
            page.delete_annot(a)
            if kind == fitz.PDF_ANNOT_LINE:
                (x0, y0), (x1, y1) = verts[:2]
                b = page.add_line_annot(fitz.Point(*at(x0, y0)), fitz.Point(*at(x1, y1)))
                if ends:
                    b.set_line_ends(*ends)
            else:
                strokes = verts if verts and isinstance(verts[0], (list, tuple)) and verts[0] and isinstance(verts[0][0], (list, tuple)) else [verts]
                b = page.add_ink_annot([[at(x, y) for x, y in st] for st in strokes])
            b.set_border(width=width or 2)
            if rgb:
                b.set_colors(stroke=rgb)
            if opacity is not None and opacity >= 0:
                b.set_opacity(opacity)
            b.set_info(info)
            b.update()
        elif kind in (fitz.PDF_ANNOT_HIGHLIGHT, fitz.PDF_ANNOT_UNDERLINE, fitz.PDF_ANNOT_STRIKE_OUT, fitz.PDF_ANNOT_SQUIGGLY):
            raise ToolError("Highlights stay on their text. Remove it and mark the new text instead.")
        else:
            a.set_rect(new)
            a.update()
        return Pdf(save(doc), "Markup resized." if p.get("rect") else "Markup moved.")
    raise ToolError("That markup is already gone.")


def t_annot_delete(doc, p, files, ctx):
    page = doc[int(p["page"])]
    for a in page.annots() or []:
        if a.xref == int(p["xref"]):
            page.delete_annot(a)
            return Pdf(save(doc), "Markup removed.")
    raise ToolError("That markup is already gone.")

# ================================================================ forms

WTYPES = {fitz.PDF_WIDGET_TYPE_TEXT: "text", fitz.PDF_WIDGET_TYPE_CHECKBOX: "checkbox",
          fitz.PDF_WIDGET_TYPE_RADIOBUTTON: "radio", fitz.PDF_WIDGET_TYPE_COMBOBOX: "combo",
          fitz.PDF_WIDGET_TYPE_LISTBOX: "list", fitz.PDF_WIDGET_TYPE_SIGNATURE: "signature",
          fitz.PDF_WIDGET_TYPE_BUTTON: "button"}


def field_list(doc):
    out = []
    for page in doc:
        for w in page.widgets() or []:
            r = w.rect
            kind = WTYPES.get(w.field_type, "other")
            on = None
            if kind in ("checkbox", "radio"):
                try:
                    on = w.on_state()
                except Exception:
                    on = "Yes"
            out.append({"page": page.number, "xref": w.xref, "name": w.field_name or "", "type": kind,
                        "label": w.field_label or "", "value": w.field_value if w.field_value is not None else "",
                        "on": on if on not in (None, False, True) else ("Yes" if on else None),
                        "options": list(w.choice_values or []), "rect": [r.x0, r.y0, r.x1, r.y1],
                        "readonly": bool(w.field_flags & 1),
                        "multiline": bool(kind == "text" and w.field_flags & fitz.PDF_TX_FIELD_IS_MULTILINE)})
    return out


def t_fill(doc, p, files, ctx):
    """Internal: set form field values [{page, xref, value}]."""
    n = 0
    for item in p.get("values") or []:
        page = doc[int(item["page"])]
        for w in page.widgets() or []:
            if w.xref != int(item["xref"]):
                continue
            v = item.get("value")
            if w.field_type == fitz.PDF_WIDGET_TYPE_CHECKBOX:
                w.field_value = w.on_state() if v else "Off"
            elif w.field_type == fitz.PDF_WIDGET_TYPE_RADIOBUTTON:
                w.field_value = True if v else False
            else:
                w.field_value = "" if v is None else str(v)
            w.update()
            n += 1
    if not n:
        raise ToolError("That form field is no longer there.")
    return Pdf(save(doc), "Form updated.")


def _unique_name(doc, base):
    taken = {w.field_name for page in doc for w in page.widgets() or []}
    base = re.sub(r"[^\w .-]", "", base).strip()[:40] or "Field"
    name, n = base, 2
    while name in taken:
        name, n = f"{base} {n}", n + 1
    return name


def _new_widget(page, kind, rect, name, options=None, group=None):
    w = fitz.Widget()
    w.field_type = {"text": fitz.PDF_WIDGET_TYPE_TEXT, "multiline": fitz.PDF_WIDGET_TYPE_TEXT,
                    "checkbox": fitz.PDF_WIDGET_TYPE_CHECKBOX, "radio": fitz.PDF_WIDGET_TYPE_RADIOBUTTON,
                    "combo": fitz.PDF_WIDGET_TYPE_COMBOBOX, "list": fitz.PDF_WIDGET_TYPE_LISTBOX}[kind]
    w.rect = rect
    w.field_name = group if kind == "radio" and group else name
    w.border_color = (0.55, 0.55, 0.55)
    w.border_width = 0.6
    w.fill_color = None
    w.text_font = "Helv"
    w.text_fontsize = 0 if kind in ("text", "multiline") else 10
    if kind == "multiline":
        w.field_flags |= fitz.PDF_TX_FIELD_IS_MULTILINE
        w.text_fontsize = 10
    if kind in ("combo", "list"):
        w.choice_values = options or ["Option 1", "Option 2"]
        w.field_value = w.choice_values[0]
    if kind == "radio":
        w.button_caption = name
    page.add_widget(w)
    return w


def t_add_field(doc, p, files, ctx):
    """Internal: a form field drawn on the page."""
    page = doc[int(p["page"])]
    kind = p.get("kind", "text")
    rect = fitz.Rect(*p["rect"])
    if kind == "radio":
        raise ToolError("Make choices with tick boxes or a dropdown; new radio buttons aren't supported.")
    if kind == "checkbox":
        s = max(9, min(rect.width, rect.height, 18))
        rect = fitz.Rect(rect.x0, rect.y0, rect.x0 + s, rect.y0 + s)
    opts = [o.strip() for o in re.split(r"[\n,]+", p.get("options") or "") if o.strip()]
    name = _unique_name(doc, p.get("name") or {"text": "Text", "multiline": "Text", "checkbox": "Check",
                                                "radio": "Choice", "combo": "Dropdown", "list": "List"}.get(kind, "Field"))
    _new_widget(page, kind, rect, name, opts, group=(p.get("group") or "").strip() or None)
    return Pdf(save(doc), f"Added the field '{name}'.")


def t_field_delete(doc, p, files, ctx):
    page = doc[int(p["page"])]
    for w in page.widgets() or []:
        if w.xref == int(p["xref"]):
            page.delete_widget(w)
            return Pdf(save(doc), "Field removed.")
    raise ToolError("That field is already gone.")


def t_field_edit(doc, p, files, ctx):
    """Internal: rename a field or change its choices."""
    page = doc[int(p["page"])]
    for w in page.widgets() or []:
        if w.xref == int(p["xref"]):
            if p.get("rect"):
                w.rect = fitz.Rect(*p["rect"])
            if p.get("name"):
                w.field_name = p["name"].strip()[:60]
            if p.get("options") is not None and w.field_type in (fitz.PDF_WIDGET_TYPE_COMBOBOX, fitz.PDF_WIDGET_TYPE_LISTBOX):
                w.choice_values = [o.strip() for o in re.split(r"[\n,]+", p["options"]) if o.strip()] or ["Option 1"]
                if w.field_value not in w.choice_values:
                    w.field_value = w.choice_values[0]
            w.update()
            return Pdf(save(doc), "Field updated.")
    raise ToolError("That field is no longer there.")


def _label_left(lines, rect):
    """The text just left of (or above) a blank, used as the field's name."""
    best, dist = None, 1e9
    for r, text in lines:
        same_row = abs((r.y0 + r.y1) / 2 - (rect.y0 + rect.y1) / 2) < max(6, rect.height)
        if same_row and r.x1 <= rect.x0 + 2 and rect.x0 - r.x1 < dist and rect.x0 - r.x1 < 220:
            best, dist = text, rect.x0 - r.x1
    if best is None:
        for r, text in lines:
            if 0 <= rect.y0 - r.y1 < 16 and abs(r.x0 - rect.x0) < 40:
                best = text
                break
    if best is None:
        return None
    best = re.split(r"_{2,}|\.{3,}", best)[-1] or best
    return best.strip().rstrip(":").strip()[-40:] or None


def t_detect_fields(doc, p, files, ctx):
    """Turn blanks into fillable fields: underscores, lines to write on, and boxes to tick."""
    sel = pages_from(p.get("pages"), doc.page_count)
    added = {"text": 0, "checkbox": 0}
    for i in sel:
        page = doc[i]
        existing = [w.rect for w in page.widgets() or []]
        free = lambda r: not any(r.intersects(e) for e in existing)
        lines, blanks, boxes = [], [], []
        for b in page.get_text("rawdict")["blocks"]:
            for line in b.get("lines", []):
                chars = [c for s in line["spans"] for c in s["chars"]]
                text = "".join(c["c"] for c in chars)
                if text.strip():
                    lines.append((fitz.Rect(line["bbox"]), text.strip()))
                for m in re.finditer(r"_{4,}", text):
                    r = fitz.Rect()
                    for c in chars[m.start():m.end()]:
                        r |= fitz.Rect(c["bbox"])
                    label = re.split(r"_{2,}", text[:m.start()])[-1].strip().rstrip(":").strip()[-40:]
                    blanks.append((fitz.Rect(r.x0, r.y1 - 14, r.x1, r.y1 + 1), label or None))
                for m in re.finditer(r"[☐□▢❏]", text):
                    boxes.append(fitz.Rect(chars[m.start()]["bbox"]))
        hlines = []
        for d in page.get_drawings():
            for it in d["items"]:
                if it[0] == "l":
                    a, z = it[1], it[2]
                    if abs(a.y - z.y) < 0.8 and abs(z.x - a.x) >= 60:
                        hlines.append(fitz.Rect(min(a.x, z.x), a.y, max(a.x, z.x), a.y))
                elif it[0] == "re":
                    r = it[1]
                    if 6 <= r.width <= 20 and 6 <= r.height <= 20 and abs(r.width - r.height) < 2.5:
                        boxes.append(fitz.Rect(r))
                    elif r.height < 1.6 and r.width >= 60:
                        hlines.append(fitz.Rect(r.x0, r.y1, r.x1, r.y1))
        # Ruled tables share the same left and right ends: not blanks to write on.
        ends = {}
        for r in hlines:
            ends[(round(r.x0), round(r.x1))] = ends.get((round(r.x0), round(r.x1)), 0) + 1
        for r in hlines:
            if ends[(round(r.x0), round(r.x1))] > 5:
                continue
            above = fitz.Rect(r.x0, r.y0 - 14, r.x1, r.y0 + 1)
            if any(above.intersects(t) and (t & above).height > 4 for t, _ in lines):
                continue  # text already written on it, or it underlines text
            blanks.append((above, None))
        for r, label in blanks:
            if free(r):
                name = _unique_name(doc, label or _label_left(lines, r) or "Text")
                _new_widget(page, "text", r, name)
                existing.append(r)
                added["text"] += 1
        for r in boxes:
            if free(r):
                name = _unique_name(doc, _label_left([(t, s) for t, s in lines if t.x0 >= r.x1 - 1], fitz.Rect(r.x1 + 200, r.y0, r.x1 + 200, r.y1))
                                    or "Check")
                _new_widget(page, "checkbox", fitz.Rect(r), name)
                existing.append(r)
                added["checkbox"] += 1
    total = added["text"] + added["checkbox"]
    if not total:
        return Info("Find form fields", [["Result"], ["No blanks found: no underscores, writing lines or tick boxes "
                                                      "without a field. Draw fields yourself with Form fields."]])
    return Pdf(save(doc), f"Added {added['text']} text field(s) and {added['checkbox']} tick box(es). "
                          "Check their names with Form fields; Undo removes them all.")

# ================================================================ text blocks and letterheads


def draw_text_block(page, r, lines, size=11, rgb=(0.04, 0.04, 0.04), bold_first=True, align="left"):
    """Lines of text fitted into the rectangle r (shrunk until every line fits)."""
    lines = [l for l in lines if l is not None]
    if not any(l.strip() for l in lines):
        return
    a = {"left": 0, "center": 1, "right": 2}.get(align, 0)
    size = float(size)
    while size > 4:
        need_h = size * 1.25 * len(lines)
        need_w = max(fitz.Font("hebo" if (bold_first and i == 0) else "helv").text_length(l, fontsize=size)
                     for i, l in enumerate(lines))
        if need_h <= r.height + 0.5 and need_w <= r.width + 0.5:
            break
        size -= 0.5
    y = r.y0 + size
    for i, line in enumerate(lines):
        f = "hebo" if (bold_first and i == 0) else "helv"
        w = fitz.Font(f).text_length(line, fontsize=size)
        x = r.x0 + (0 if a == 0 else (r.width - w) / (2 if a == 1 else 1))
        page.insert_text((x, y), line, fontname=f, fontsize=size, color=rgb, overlay=True)
        y += size * 1.25


def t_place_text(doc, p, files, ctx):
    """Internal: a saved text block (name, title, address...) placed in a box."""
    lines = [l for l in (p.get("lines") or []) if l is not None]
    if not any(l.strip() for l in lines):
        raise ToolError("The text block is empty.")
    draw_text_block(doc[int(p["page"])], fitz.Rect(*p["rect"]), lines, num(p, "size", 11, 4, 72),
                    color(p.get("color"), (0.04, 0.04, 0.04)), p.get("bold_first", True), p.get("align", "left"))
    return Pdf(save(doc), "Text placed.")


def t_letterhead(doc, p, files, ctx):
    """Internal: a saved letterhead (logo and lines) across the top of the chosen pages."""
    lines = [l for l in (p.get("lines") or []) if l.strip()]
    logo = files[0][1] if files else None
    if not lines and not logo:
        raise ToolError("This letterhead has no logo or text.")
    sel = [0] if p.get("pages", "first") == "first" else list(range(doc.page_count))
    rgb = color(p.get("color"), (0.04, 0.04, 0.04))
    size = num(p, "size", 11, 6, 36)
    align = p.get("align", "left")
    margin = num(p, "margin", 36, 0, 144)
    rule = p.get("rule")
    for i in sel:
        page = doc[i]
        W = page.rect.width
        top = margin * 0.7
        logo_h = size * 1.25 * max(2, len(lines)) if lines else size * 4
        logo_w = 0
        if logo:
            from PIL import Image
            im = Image.open(io.BytesIO(logo))
            logo_w = logo_h * im.width / im.height
        block_w = max([fitz.Font("hebo" if j == 0 else "helv").text_length(l, fontsize=size * (1.25 if j == 0 else 1))
                       for j, l in enumerate(lines)] or [0])
        total = logo_w + (12 if logo_w and lines else 0) + block_w
        x = {"left": margin, "center": (W - total) / 2, "right": W - margin - total}.get(align, margin)
        if logo:
            page.insert_image(fitz.Rect(x, top, x + logo_w, top + logo_h), stream=logo, overlay=True)
            x += logo_w + 12
        y = top + size * 1.25
        for j, l in enumerate(lines):
            s = size * (1.25 if j == 0 else 1)
            page.insert_text((x, y), l, fontname="hebo" if j == 0 else "helv", fontsize=s, color=rgb, overlay=True)
            y += s * 1.3
        if rule:
            bottom = max(top + logo_h, y - size) + 6
            page.draw_line(fitz.Point(margin, bottom), fitz.Point(W - margin, bottom), color=rgb, width=0.6, overlay=True)
    return Pdf(save(doc), f"Letterhead added to {'the first page' if len(sel) == 1 else f'{len(sel)} pages'}.")

# ==================================================================== registry


def F(name, label, kind="text", **kw):
    return dict(name=name, label=label, type=kind, **kw)


PAGES = F("pages", "Pages", placeholder="all  (e.g. 1-3, 5, 8-, odd)")
PDFS = dict(accept=".pdf,application/pdf")
IMAGES = dict(accept="image/*,.tif,.tiff")
POS = ["bottom-center", "bottom-right", "bottom-left", "top-center", "top-right", "top-left"]

TOOLS = [
    # ---- Organize
    dict(id="merge", group="Organize", title="Merge PDFs", desc="Add other PDFs to this one, or combine several into a new file.",
         fn=t_merge, needs_doc=False, fields=[F("files", "PDFs to add", "files", multiple=True, **PDFS),
                                              F("where", "Put them", "select", options=[["end", "After this document"], ["start", "Before this document"]])]),
    dict(id="alternate", group="Organize", title="Alternate & mix", desc="Interleave pages with a second PDF (e.g. scanned fronts and backs).",
         fn=t_alternate, fields=[F("files", "Second PDF", "files", **PDFS), F("reverse", "Second PDF is in reverse order", "checkbox")]),
    dict(id="split", group="Organize", title="Split PDF", desc="Into single pages, every N pages, or custom ranges. Downloads a ZIP.",
         fn=t_split, fields=[F("mode", "Split", "select", options=[["each", "Every page into its own file"], ["every", "Every N pages"], ["ranges", "Custom ranges"]]),
                             F("every", "N", "number", value=2, show="mode=every"),
                             F("ranges", "Ranges", placeholder="1-3; 4-6; 7-", show="mode=ranges")]),
    dict(id="extract", group="Organize", title="Extract pages", desc="Save some pages as a new PDF.",
         fn=t_extract, fields=[F("pages", "Pages", placeholder="e.g. 2-4, 7"), F("replace", "Keep only these pages in the open document instead", "checkbox")]),
    dict(id="delete", group="Organize", title="Delete pages", desc="Remove pages by number.",
         fn=t_delete, fields=[F("pages", "Pages to delete", placeholder="e.g. 1, 4-5, even")]),
    dict(id="rotate", group="Organize", title="Rotate", desc="90/180/270°, or any angle.",
         fn=t_rotate, fields=[PAGES, F("angle", "Angle", "select", options=[["90", "90° clockwise"], ["270", "90° counter-clockwise"], ["180", "180°"], ["custom", "Custom angle"]]),
                              F("degrees", "Degrees", "number", value=15, show="angle=custom")]),
    dict(id="reverse", group="Organize", title="Reverse pages", desc="Last page first.", fn=t_reverse, fields=[]),
    dict(id="blank", group="Organize", title="Add blank pages", desc="Insert empty pages anywhere.",
         fn=t_blank, fields=[F("after", "After page (0 = at the start)", "number", value=1), F("count", "How many", "number", value=1)]),
    dict(id="nup", group="Organize", title="N-up", desc="Several pages per sheet, for printing handouts.",
         fn=t_nup, fields=[F("per", "Pages per sheet", "select", options=[["2", "2"], ["4", "4"], ["6", "6"], ["9", "9"], ["16", "16"]]),
                           F("sheet", "Sheet", "select", options=[["same", "Same as the pages"], ["A4", "A4"], ["Letter", "Letter"], ["A3", "A3"]]),
                           F("border", "Gap and thin border around each page", "checkbox", value=True)]),
    dict(id="divide", group="Organize", title="Divide pages", desc="Cut each page in half (e.g. two-page scans).",
         fn=t_divide, fields=[F("direction", "Cut", "select", options=[["vertical", "Left | right"], ["horizontal", "Top / bottom"]])]),
    dict(id="single", group="Organize", title="Combine to one page", desc="Stitch every page into one long scroll.",
         fn=t_single, fields=[F("gap", "Gap between pages (pt)", "number", value=0)]),
    dict(id="remove_blank", group="Organize", title="Remove blank pages", desc="Find and drop empty pages.",
         fn=t_remove_blank, fields=[F("sensitivity", "How white a page must be (%)", "number", value=99.5)]),
    # ---- Edit
    dict(id="sign", group="Edit", title="Sign & letterheads",
         desc="Signatures, initials, text blocks and letterheads, saved on this computer for next time.",
         fn=None, special="sign", fields=[]),
    dict(id="stamp", group="Edit", title="Add image or stamp", desc="Upload an image (logo, stamp), then click where it goes.",
         fn=None, special="stamp", fields=[]),
    dict(id="redact_area", group="Edit", title="Redact an area", desc="Drag a box over anything on a page; it is removed for good.",
         fn=None, special="redact", fields=[]),
    dict(id="redact_text", group="Edit", title="Redact words & patterns",
         desc="Find words, emails, phone and card numbers, dates… in text and scans, then remove them for good.",
         fn=t_redact_text, fields=[F("terms", "Words or phrases", "textarea", placeholder="one per line, or comma-separated"),
                                   F("emails", "Email addresses", "checkbox"), F("phones", "Phone numbers", "checkbox"),
                                   F("cards", "Card numbers", "checkbox"), F("ibans", "Bank account numbers (IBAN)", "checkbox"),
                                   F("ssn", "ID numbers like 123-45-6789", "checkbox"), F("dates", "Dates", "checkbox"),
                                   F("custom", "Custom pattern (regular expression)", placeholder="e.g. INV-\\d+"),
                                   F("action", "What to do", "select", value="preview",
                                     options=[["preview", "Show what will be removed"], ["apply", "Remove them for good"]]),
                                   F("color", "Box colour", "color", value="#000000")],
         hint="Run it once to see every match, then choose Remove them for good. Text read by OCR on scans is searched too."),
    dict(id="bates", group="Edit", title="Bates numbering", desc="Legal page stamps like ABC000123, continuing across files.",
         fn=t_bates, fields=[F("prefix", "Prefix", placeholder="e.g. SMITH-"), F("start", "Start at", "number", value=1),
                             F("digits", "Digits", "number", value=6), F("suffix", "Suffix"),
                             F("position", "Position", "select", value="bottom-right", options=[[x, x.replace("-", " ")] for x in POS]),
                             F("size", "Size", "number", value=9), PAGES, F("color", "Colour", "color", value="#000000")]),
    dict(id="bookmarks", group="Edit", title="Bookmarks", desc="Edit the outline readers use to jump around, or build it from headings.",
         fn=t_bookmarks, fields=[F("mode", "How", "select", value="list",
                                   options=[["list", "Use the list below"], ["headings", "Make them from the headings"],
                                            ["clear", "Remove all bookmarks"]]),
                                 F("toc", "Bookmarks", "textarea", prefill="toc", show="mode=list",
                                   placeholder="Introduction | 1\n  Background | 2\nResults | 5",
                                   hint="One per line: title | page. Indent with two spaces to nest under the line above.")]),
    dict(id="page_numbers", group="Edit", title="Page numbers", desc="Number every page, in any format and position.",
         fn=t_page_numbers, fields=[F("position", "Position", "select", options=[[p, p.replace("-", " ")] for p in POS]),
                                    F("format", "Format", value="{n}", hint="{n} = number, {total} = page count. e.g. Page {n} of {total}"),
                                    F("start", "Start at", "number", value=1), F("size", "Size (pt)", "number", value=10),
                                    F("margin", "Distance from edge (pt)", "number", value=28),
                                    F("color", "Colour", "color", value="#333333"), F("skip_first", "Skip the first page (cover)", "checkbox")]),
    dict(id="header_footer", group="Edit", title="Header & footer", desc="Text at the top and bottom of pages.",
         fn=t_header_footer, fields=[F("hl", "Header left"), F("hc", "Header centre"), F("hr", "Header right"),
                                     F("fl", "Footer left"), F("fc", "Footer centre"), F("fr", "Footer right", value="Page {n} of {total}"),
                                     F("size", "Size (pt)", "number", value=9), F("color", "Colour", "color", value="#595959"),
                                     PAGES], hint="Use {n}, {total}, {date}, {title}, {filename}."),
    dict(id="watermark", group="Edit", title="Watermark", desc="Text or image across your pages.",
         fn=t_watermark, fields=[F("text", "Text", value="CONFIDENTIAL"), F("size", "Size (pt)", "number", value=60),
                                 F("color", "Colour", "color", value="#999999"), F("opacity", "Opacity (%)", "number", value=20),
                                 F("angle", "Angle (°)", "number", value=45),
                                 F("layout", "Layout", "select", options=[["center", "Once, centred"], ["tile", "Tiled across the page"]]),
                                 F("files", "Or an image", "files", **IMAGES), F("scale", "Image width (% of page)", "number", value=40), PAGES]),
    dict(id="crop", group="Edit", title="Crop", desc="Trim margins by hand, or cut away white space automatically.",
         fn=t_crop, fields=[F("auto", "Trim white margins automatically", "checkbox", value=True),
                            F("pad", "Keep this much space (mm)", "number", value=5, show="auto=true"),
                            F("top", "Top (mm)", "number", value=10, show="auto=false"), F("right", "Right (mm)", "number", value=10, show="auto=false"),
                            F("bottom", "Bottom (mm)", "number", value=10, show="auto=false"), F("left", "Left (mm)", "number", value=10, show="auto=false"),
                            PAGES]),
    dict(id="background", group="Edit", title="Background colour", desc="Tint the page behind the content.",
         fn=t_background, fields=[F("color", "Colour", "color", value="#fffbea"), PAGES]),
    dict(id="text_color", group="Edit", title="Change text colour", desc="Recolour all text on the pages.",
         fn=t_text_color, fields=[F("color", "Colour", "color", value="#1d3557"), PAGES]),
    dict(id="invert", group="Edit", title="Invert colours", desc="A dark version for night reading.", fn=t_invert, fields=[PAGES]),
    dict(id="greyscale", group="Edit", title="Greyscale", desc="Black and white, text stays real text.", fn=t_greyscale, fields=[PAGES]),
    dict(id="flatten", group="Edit", title="Flatten", desc="Bake form fields and annotations into the page.", fn=t_flatten, fields=[]),
    dict(id="remove_annots", group="Edit", title="Remove annotations", desc="Delete comments, highlights and sticky notes.",
         fn=t_remove_annots, fields=[F("keep_links", "Keep links", "checkbox", value=True)]),
    dict(id="metadata", group="Edit", title="Edit properties", desc="Title, author, subject, keywords.",
         fn=t_metadata, fields=[F("title", "Title", prefill="title"), F("author", "Author", prefill="author"),
                                F("subject", "Subject", prefill="subject"), F("keywords", "Keywords", prefill="keywords"),
                                F("creator", "Created with", prefill="creator"), F("producer", "Producer", prefill="producer")]),
    # ---- Convert
    dict(id="html_to_pdf", group="Convert", title="Web page to PDF",
         desc="A web address or an HTML file, printed by the browser on this PC.",
         fn=t_html_to_pdf, needs_doc=False, fields=[F("url", "Web address", placeholder="https://example.com"),
                                                   F("files", "…or an HTML file", "files", accept=".html,.htm,.mhtml,.svg,.txt"),
                                                   F("header", "Print the date and address on each page", "checkbox")],
         hint="Opens as a new file. Uses Microsoft Edge (or Chrome) in the background; nothing is uploaded."),
    dict(id="images_to_pdf", group="Convert", title="Images to PDF", desc="JPG, PNG, WebP, TIFF, BMP, GIF into one PDF.",
         fn=t_images_to_pdf, needs_doc=False,
         fields=[F("files", "Images", "files", multiple=True, **IMAGES),
                 F("size", "Page size", "select", options=[["fit", "Same as each image"], ["A4", "A4"], ["Letter", "Letter"]]),
                 F("margin", "Margin (pt)", "number", value=0), F("append", "Add to the end of the open document", "checkbox")]),
    dict(id="to_images", group="Convert", title="PDF to images", desc="Each page as PNG or JPG.",
         fn=t_to_images, fields=[F("format", "Format", "select", options=[["png", "PNG"], ["jpg", "JPG"]]),
                                 F("dpi", "Resolution (dpi)", "number", value=150), PAGES]),
    dict(id="to_text", group="Convert", title="PDF to text", desc="All the text as a .txt file (scans included).", fn=t_to_text, fields=[]),
    dict(id="extract_images", group="Convert", title="Extract images", desc="Every picture inside the PDF, as files.",
         fn=t_extract_images, fields=[F("min", "Skip images smaller than (px)", "number", value=32)]),
    dict(id="searchable", group="Convert", title="Make searchable (OCR)", desc="Add hidden text to scans so you can search and copy.",
         fn=t_searchable, fields=[]),
    # ---- Secure & optimize
    dict(id="detect_fields", group="Forms", title="Find form fields",
         desc="Turn blanks, writing lines and tick boxes into fillable fields.", fn=t_detect_fields, fields=[PAGES],
         hint="Names come from the label beside each blank. Draw or change fields with Form fields in the Edit view."),
    dict(id="compress", group="Secure & optimize", title="Compress", desc="Make the file smaller.",
         fn=t_compress, fields=[F("level", "Strength", "select", options=[["light", "Light (best quality)"], ["medium", "Medium"], ["strong", "Strong (smallest)"]])]),
    dict(id="encrypt", group="Secure & optimize", title="Protect with password", desc="Download a password-protected copy.",
         fn=t_encrypt, fields=[F("password", "Password to open", "password"), F("owner", "Owner password (optional)", "password"),
                               F("print", "Allow printing", "checkbox", value=True), F("copy", "Allow copying text", "checkbox", value=True),
                               F("modify", "Allow editing", "checkbox", value=False), F("annotate", "Allow comments and forms", "checkbox", value=True)]),
    dict(id="decrypt", group="Secure & optimize", title="Remove password", desc="Open a protected PDF here, then save it unlocked.", fn=t_decrypt, fields=[]),
    dict(id="sanitize", group="Secure & optimize", title="Sanitize", desc="Strip metadata, scripts, attachments, hidden text.",
         fn=t_sanitize, fields=[F("links", "Remove links too", "checkbox")]),
    dict(id="remove_metadata", group="Secure & optimize", title="Remove metadata", desc="Author, dates, software: gone.", fn=t_remove_metadata, fields=[]),
    dict(id="repair", group="Secure & optimize", title="Repair", desc="Rebuild a damaged file.", fn=t_repair, fields=[]),
    dict(id="page_info", group="Secure & optimize", title="Page dimensions", desc="Size and orientation of every page.", fn=t_page_info, fields=[]),
    dict(id="fix_size", group="Secure & optimize", title="Fix page size", desc="Make every page the same paper size.",
         fn=t_fix_size, fields=[F("size", "Paper", "select", options=[[k, k] for k in PAPER])]),
    dict(id="attach", group="Secure & optimize", title="Add attachments", desc="Embed any files inside the PDF.",
         fn=t_attach, fields=[F("files", "Files", "files", multiple=True)]),
    dict(id="extract_attachments", group="Secure & optimize", title="Extract attachments", desc="Save the files embedded in the PDF.",
         fn=t_extract_attachments, fields=[]),
    dict(id="compare", group="Secure & optimize", title="Compare PDFs", desc="Highlight what changed between two versions.",
         fn=t_compare, fields=[F("files", "PDF to compare with", "files", **PDFS)]),
]
BY_ID = {t["id"]: t for t in TOOLS}
INTERNAL = {"place": t_place, "annotate": t_annotate, "annot_delete": t_annot_delete, "fill": t_fill,
            "add_field": t_add_field, "field_delete": t_field_delete, "field_edit": t_field_edit,
            "place_text": t_place_text, "letterhead": t_letterhead, "annot_move": t_annot_move}
INTERNAL_LABEL = {"place": "Placed", "annotate": "Markup", "annot_delete": "Markup removed", "annot_move": "Markup moved",
                  "fill": "Form filled", "add_field": "Form field added", "field_delete": "Form field removed",
                  "field_edit": "Form field changed", "place_text": "Text block", "letterhead": "Letterhead"}


def catalog():
    return [{k: v for k, v in t.items() if k != "fn"} | {"needs_doc": t.get("needs_doc", True)} for t in TOOLS]


def run(tool_id, data, params, files, ctx):
    fn = INTERNAL.get(tool_id) or (BY_ID.get(tool_id) or {}).get("fn")
    if not fn:
        raise ToolError("Unknown tool.")
    doc = fitz.open("pdf", data) if data else None
    if doc is None and BY_ID.get(tool_id, {}).get("needs_doc", True) and tool_id not in INTERNAL:
        raise ToolError("Open a PDF first.")
    ctx = dict(ctx, bytes=data)
    return fn(doc, params or {}, files or [], ctx)
