"""OCR mode: pages whose text is drawn as shapes, or scanned.

Such pages have no characters and no fonts, so:
  * the text is read with Windows' built-in OCR (ocr.ps1),
  * the font is identified by shape: each candidate font is rendered at the
    size that fits the original ink and compared with it, pixel for pixel,
  * an edit removes the original glyph shapes (or covers a scan with the
    sampled background colour) and draws the new text in the matched font.
"""
import copy
import hashlib
import json
import os
import subprocess
import tempfile
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, FIRST_COMPLETED, wait
from functools import lru_cache

import fitz
import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
ZOOM = 3.0  # render scale for OCR and matching (216 dpi)

FONT_DIRS = [r"C:\Windows\Fonts", os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\Windows\Fonts")]
# Families that cover most documents people make in browsers, Office and invoicing tools.
FAMILIES = [
    ("Arial", "arial.ttf", "arialbd.ttf", "ariali.ttf", "arialbi.ttf"),
    ("Calibri", "calibri.ttf", "calibrib.ttf", "calibrii.ttf", "calibriz.ttf"),
    ("Aptos", "aptos.ttf", "aptos-bold.ttf", "aptos-italic.ttf", "aptos-bold-italic.ttf"),
    ("Segoe UI", "segoeui.ttf", "segoeuib.ttf", "segoeuii.ttf", "segoeuiz.ttf"),
    ("Times New Roman", "times.ttf", "timesbd.ttf", "timesi.ttf", "timesbi.ttf"),
    ("Georgia", "georgia.ttf", "georgiab.ttf", "georgiai.ttf", "georgiaz.ttf"),
    ("Cambria", "cambria.ttc", "cambriab.ttf", "cambriai.ttf", "cambriaz.ttf"),
    ("Verdana", "verdana.ttf", "verdanab.ttf", "verdanai.ttf", "verdanaz.ttf"),
    ("Tahoma", "tahoma.ttf", "tahomabd.ttf", None, None),
    ("Trebuchet MS", "trebuc.ttf", "trebucbd.ttf", "trebucit.ttf", "trebucbi.ttf"),
    ("Century Gothic", "gothic.ttf", "gothicb.ttf", "gothici.ttf", "gothicbi.ttf"),
    ("Garamond", "gara.ttf", "garabd.ttf", "garait.ttf", None),
    ("Palatino Linotype", "pala.ttf", "palab.ttf", "palai.ttf", "palabi.ttf"),
    ("Book Antiqua", "bkant.ttf", "antquab.ttf", "antquai.ttf", "antquabi.ttf"),
    ("Candara", "candara.ttf", "candarab.ttf", "candarai.ttf", "candaraz.ttf"),
    ("Corbel", "corbel.ttf", "corbelb.ttf", "corbeli.ttf", "corbelz.ttf"),
    ("Constantia", "constan.ttf", "constanb.ttf", "constani.ttf", "constanz.ttf"),
    ("Franklin Gothic", "framd.ttf", "framdcn.ttf", "framdit.ttf", None),
    ("Microsoft Sans Serif", "micross.ttf", None, None, None),
    ("Lucida Sans", "lsans.ttf", "lsansd.ttf", "lsansi.ttf", "lsansdi.ttf"),
    ("Courier New", "cour.ttf", "courbd.ttf", "couri.ttf", "courbi.ttf"),
    ("Consolas", "consola.ttf", "consolab.ttf", "consolai.ttf", "consolaz.ttf"),
    ("Roboto", "roboto-regular.ttf", "roboto-bold.ttf", "roboto-italic.ttf", "roboto-bolditalic.ttf"),
    ("Open Sans", "opensans-regular.ttf", "opensans-bold.ttf", "opensans-italic.ttf", "opensans-bolditalic.ttf"),
]
STYLES = ["", " Bold", " Italic", " Bold Italic"]


def _find(name):
    for d in FONT_DIRS:
        if not os.path.isdir(d):
            continue
        for f in os.listdir(d):
            if f.lower() == name.lower():
                return os.path.join(d, f)
    return None


@lru_cache(maxsize=1)
def candidates():
    out = []
    for fam, *files in FAMILIES:
        for style, f in zip(STYLES, files):
            path = f and _find(f)
            if path:
                out.append((fam + style, path))
    return out


@lru_cache(maxsize=256)
def _pil_font(path, size):
    return ImageFont.truetype(path, size)


@lru_cache(maxsize=4096)
def _render(path, text):
    """Ink of `text` at 100px: (float image cropped to ink, ink w, ink h, pen x, baseline y rel. to ink)."""
    f = _pil_font(path, 100)
    l, t, r, b = f.getbbox(text, anchor="ls")
    pad = 6
    img = Image.new("L", (max(1, r - l + 2 * pad), max(1, b - t + 2 * pad)), 0)
    ImageDraw.Draw(img).text((pad - l, pad - t), text, font=f, fill=255, anchor="ls")
    a = np.asarray(img)
    ys, xs = np.nonzero(a > 100)
    if not len(xs):
        return None
    x0, x1, y0, y1 = xs.min(), xs.max() + 1, ys.min(), ys.max() + 1
    return (Image.fromarray(a[y0:y1, x0:x1]), x1 - x0, y1 - y0, (pad - l) - x0, (pad - t) - y0)


def _blur(img, size):
    return np.asarray(img.resize(size, Image.BILINEAR).filter(ImageFilter.GaussianBlur(1.2)), dtype=np.float32)


def family_of(label):
    for s in (" Bold Italic", " Bold", " Italic"):
        if label.endswith(s):
            return label[: -len(s)]
    return label


def match_text(ink_img, text):
    """OCR reads en/em dashes as hyphens; keep whichever version fits the ink better."""
    best = (match_fonts(ink_img, text, top=None), text)
    if " - " in text:
        for dash in ("–", "—"):
            alt = text.replace(" - ", f" {dash} ")
            m = match_fonts(ink_img, alt, top=None)
            if m and best[0] and m[0]["score"] > best[0][0]["score"] + 0.02:
                best = (m, alt)
    return best


def consensus(spans, keep=6, margin=0.12):
    """Documents use a handful of fonts. Long, confidently matched phrases decide
    which families are in use; every phrase then picks the best style within those
    families unless an outside font beats it clearly (short strings like '$15.00'
    look alike in Arial and its clones)."""
    weight, clear = {}, set()
    for sp in spans:
        best = sp["matches"][0]
        if len(sp["text"]) >= 8 and best["score"] >= 0.88:
            fam = family_of(best["label"])
            weight[fam] = weight.get(fam, 0) + len(sp["text"])
            other = next((m["score"] for m in sp["matches"] if family_of(m["label"]) != fam), 0)
            if best["score"] - other >= 0.05:
                clear.add(fam)
    top = max(weight.values(), default=0)
    used = {f for f, w in weight.items() if f in clear or w >= 0.25 * top}
    for sp in spans:
        ms = sp["matches"]
        inside = [m for m in ms if family_of(m["label"]) in used]
        if inside and ms[0] is not inside[0] and ms[0]["score"] - inside[0]["score"] < margin:
            ms.remove(inside[0])
            ms.insert(0, inside[0])
        sp["matches"] = ms[:keep]
        best = sp["matches"][0]
        sp["font"], sp["size"], sp["origin"] = best["label"], best["size"], best["origin"]
    return spans


def match_fonts(ink_img, text, top=6):
    """Rank candidate fonts by how well `text` in that font reproduces `ink_img`.

    ink_img: PIL 'L' image, ink bright on black, cropped to the ink box.
    Returns [{label, path, score, size_px, pen_dx, base_dy}] (offsets relative
    to the ink box's top-left, in the ink image's pixels).
    """
    text = text.strip()
    W, H = ink_img.size
    if not text or W < 3 or H < 3:
        return []
    target = _blur(ink_img, (W, H))
    tz = target - target.mean()
    tn = np.sqrt((tz * tz).sum()) or 1.0
    results = []
    for label, path in candidates():
        r = _render(path, text)
        if not r:
            continue
        img, rw, rh, pen_x, base_y = r
        s_w, s_h = 100 * W / rw, 100 * H / rh
        agree = min(s_w, s_h) / max(s_w, s_h)          # proportions of the font
        cand = _blur(img, (W, H))
        cz = cand - cand.mean()
        ncc = float((tz * cz).sum() / (tn * (np.sqrt((cz * cz).sum()) or 1.0)))  # letter shapes
        score = max(0.0, ncc) * agree ** 3
        size = (s_w + s_h) / 2
        k = size / 100
        results.append({"label": label, "path": path, "score": round(score, 4),
                        "size_px": size, "pen_dx": pen_x * k, "base_dy": base_y * k})
    results.sort(key=lambda m: -m["score"])
    return results if top is None else results[:top]


def run_ocr(png_path):
    out = png_path + ".json"
    subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                    os.path.join(HERE, "ocr.ps1"), "-Image", png_path, "-Out", out],
                   capture_output=True, timeout=120, check=True,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    with open(out, encoding="utf-8") as f:
        return json.load(f)


def _phrases(line):
    """Split an OCR line where the gap between words is wider than ~a letter height."""
    words = sorted(line["words"], key=lambda w: w["x"])
    groups = [[words[0]]] if words else []
    for w in words[1:]:
        prev = groups[-1][-1]
        h = max(prev["h"], w["h"])
        if w["x"] - (prev["x"] + prev["w"]) > 1.1 * h:
            groups.append([w])
        else:
            groups[-1].append(w)
    return groups


# ---------------------------------------------------------------- page jobs
# Reading a page is slow (Windows OCR + shape matching, ~1-2 s), so results are
# cached by what the page draws and pages are read in parallel. A tool run or a
# page reorder rebuilds the document, but unchanged pages are never read twice.
_CACHE = OrderedDict()
_CACHE_MAX = 400
_CACHE_LOCK = threading.Lock()
WORKERS = max(2, min(6, (os.cpu_count() or 4) - 1))


def page_key(page, has_vectors):
    """Fingerprint of everything a page draws: contents, images, forms, size, rotation."""
    doc = page.parent
    h = hashlib.sha1()
    h.update(f"{ZOOM}|{has_vectors}|{page.rotation}|{tuple(page.rect)}|{tuple(page.cropbox)}".encode())
    h.update(page.read_contents() or b"")
    seen = set()
    for x in [i[0] for i in page.get_images(full=True)] + [i[0] for i in page.get_xobjects()]:
        if x in seen:
            continue
        seen.add(x)
        try:
            h.update(doc.xref_stream_raw(x) or b"")
        except Exception:
            h.update(str(x).encode())
    return h.hexdigest()


def _prepare(page, has_vectors):
    """Main thread only (PyMuPDF objects are not thread-safe): render the page to raw pixels."""
    pix = page.get_pixmap(matrix=fitz.Matrix(ZOOM, ZOOM), alpha=False)
    return {"pno": page.number, "w": pix.width, "h": pix.height, "samples": bytes(pix.samples),
            "has_vectors": has_vectors}


def _analyze(job):
    """Worker thread: OCR the pixels and match fonts. No PyMuPDF calls in here."""
    rgb = np.frombuffer(job["samples"], dtype=np.uint8).reshape(job["h"], job["w"], 3)
    with tempfile.TemporaryDirectory() as tmp:
        img = os.path.join(tmp, "page.bmp")   # BMP: no compression, ~30x faster to write than PNG
        Image.fromarray(rgb).save(img)
        result = run_ocr(img)
    return _spans_from(rgb, result, job["pno"], job["has_vectors"])


def page_spans(page, has_vectors):
    """Read a page with OCR and return editable spans (PDF coordinates)."""
    return spans_for_pages([(page, has_vectors)])[0]


_POOL = None
_POOL_LOCK = threading.Lock()


def _pool():
    """Worker processes, started once and reused: font matching is CPU-bound Python,
    so threads would queue behind the GIL. Falls back to threads if processes fail."""
    global _POOL
    with _POOL_LOCK:
        if _POOL is None:
            try:
                from concurrent.futures import ProcessPoolExecutor
                _POOL = ProcessPoolExecutor(max_workers=WORKERS)
                _POOL.submit(_noop).result(timeout=60)
            except Exception:
                _POOL = ThreadPoolExecutor(max_workers=WORKERS)
        return _POOL


def _noop():
    candidates()
    return True


def warm():
    """Start the workers in the background so the first scanned PDF does not wait for them."""
    try:
        p = _pool()
        for f in [p.submit(_noop) for _ in range(WORKERS)]:
            f.result(timeout=60)
    except Exception:
        pass


def spans_for_pages(items):
    """items: [(page, has_vectors)] -> [spans per page], from the cache where possible."""
    global _POOL
    try:
        return _spans_for_pages(items)
    except Exception as ex:
        from concurrent.futures.process import BrokenProcessPool
        if not isinstance(ex, BrokenProcessPool):
            raise
        with _POOL_LOCK:                          # workers died: carry on with threads
            _POOL = ThreadPoolExecutor(max_workers=WORKERS)
        return _spans_for_pages(items)


def _spans_for_pages(items):
    out = [None] * len(items)
    todo, twins = [], {}
    for i, (page, hv) in enumerate(items):
        key = page_key(page, hv)
        with _CACHE_LOCK:
            hit = _CACHE.get(key)
            if hit is not None:
                _CACHE.move_to_end(key)
        if hit is not None:
            out[i] = _for_page(hit, page.number)
        elif key in twins:                       # same page twice in one file: read it once
            twins[key].append((i, page.number))
        else:
            twins[key] = []
            todo.append((i, page, hv, key))
    if todo:
        ex = _pool()
        running = {}
        for i, page, hv, key in todo:
            while len(running) >= WORKERS:      # render lazily: at most WORKERS pages in memory
                done, _ = wait(running, return_when=FIRST_COMPLETED)
                for f in done:
                    _store(*running.pop(f), f, out)
            running[ex.submit(_analyze, _prepare(page, hv))] = (i, key, page.number)
        for f in list(running):
            _store(*running.pop(f), f, out)
    for key, rest in twins.items():
        for i, pno in rest:
            with _CACHE_LOCK:
                out[i] = _for_page(_CACHE[key], pno)
    return out


def _store(i, key, pno, fut, out):
    spans = fut.result()
    with _CACHE_LOCK:
        _CACHE[key] = copy.deepcopy(spans)
        while len(_CACHE) > _CACHE_MAX:
            _CACHE.popitem(last=False)
    out[i] = spans


def _for_page(spans, pno):
    spans = copy.deepcopy(spans)
    for sp in spans:
        sp["page"] = pno
    return spans


def _spans_from(rgb, result, pno, has_vectors):
    H, W = rgb.shape[:2]
    gray = rgb.mean(axis=2)
    spans = []
    for line in result.get("lines", []):
        for words in _phrases(line):
            x0 = int(min(w["x"] for w in words)) - 2
            y0 = int(min(w["y"] for w in words)) - 2
            x1 = int(max(w["x"] + w["w"] for w in words)) + 2
            y1 = int(max(w["y"] + w["h"] for w in words)) + 2
            x0, y0 = max(0, x0), max(0, y0)
            x1, y1 = min(W, x1), min(H, y1)
            crop = gray[y0:y1, x0:x1]
            if crop.size == 0:
                continue
            # background from a ring just outside the box, ink = clearly darker (or lighter) pixels
            ring = np.concatenate([
                gray[max(0, y0 - 3):y0, x0:x1].ravel(), gray[y1:y1 + 3, x0:x1].ravel(),
                gray[y0:y1, max(0, x0 - 3):x0].ravel(), gray[y0:y1, x1:x1 + 3].ravel()])
            bg = float(np.median(ring)) if ring.size else float(np.percentile(crop, 90))
            dark_text = bg > float(np.median(crop)) - 1 or bg > 128
            diff = (bg - crop) if dark_text else (crop - bg)
            if diff.max() < 40:
                continue
            mask = diff > diff.max() * 0.45
            ys, xs = np.nonzero(mask)
            if not len(xs):
                continue
            ix0, ix1, iy0, iy1 = xs.min(), xs.max() + 1, ys.min(), ys.max() + 1
            ink = np.clip(diff[iy0:iy1, ix0:ix1] / max(diff.max(), 1) * 255, 0, 255).astype(np.uint8)
            matches, text = match_text(Image.fromarray(ink), " ".join(w["t"] for w in words))
            if not matches:
                continue
            crgb = rgb[y0:y1, x0:x1][mask]
            color = [int(v) for v in np.median(crgb, axis=0)] if len(crgb) else [0, 0, 0]
            bgc = [int(v) for v in np.median(np.concatenate([
                rgb[max(0, y0 - 3):y0, x0:x1].reshape(-1, 3), rgb[y1:y1 + 3, x0:x1].reshape(-1, 3)]), axis=0)] \
                if y0 >= 1 else [255, 255, 255]
            ax0, ay0 = (x0 + ix0) / ZOOM, (y0 + iy0) / ZOOM   # ink box, PDF units
            ax1, ay1 = (x0 + ix1) / ZOOM, (y0 + iy1) / ZOOM
            for m in matches:
                m["size"] = round(m["size_px"] / ZOOM, 2)
                m["origin"] = [round(ax0 + m["pen_dx"] / ZOOM, 2), round(ay0 + m["base_dy"] / ZOOM, 2)]
                for k in ("size_px", "pen_dx", "base_dy"):
                    m.pop(k)
            best = matches[0]
            spans.append({
                "page": pno,
                "text": text,
                "font": best["label"],
                "size": best["size"],
                "flags": 0,
                "color": (color[0] << 16) | (color[1] << 8) | color[2],
                "bbox": [round(ax0, 2), round(ay0, 2), round(ax1, 2), round(ay1, 2)],
                "origin": best["origin"],
                "redact": [ax0 - 0.6, ay0 - 0.6, ax1 + 0.6, ay1 + 0.6],
                "editable": True,
                "ocr": "outline" if has_vectors else "scan",
                "matches": matches,
                "bg": bgc,
            })
    return consensus(spans)


def apply_edits(doc, page, jobs):
    """jobs: [(span, edit)]. Remove the old ink, then draw the new text."""
    zones = []
    for sp, e in jobs:
        r = fitz.Rect(sp["redact"])
        zones.append(r)
        if sp["ocr"] == "outline":
            page.add_redact_annot(r, fill=False, cross_out=False)
    if any(sp["ocr"] == "outline" for sp, _ in jobs):
        page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE,
                              graphics=fitz.PDF_REDACT_LINE_ART_REMOVE_IF_COVERED)
    # Whatever ink is still there (a scan, or shapes larger than the text) gets covered.
    for (sp, e), r in zip(jobs, zones):
        pix = page.get_pixmap(matrix=fitz.Matrix(2, 2), clip=r, alpha=False)
        a = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)[..., :3]
        bg = np.array(sp["bg"], dtype=np.float32)
        if (np.abs(a.astype(np.float32) - bg).max(axis=2) > 60).mean() > 0.01:
            page.draw_rect(r, color=None, fill=[v / 255 for v in sp["bg"]], overlay=True)
    for sp, e in jobs:
        text = e["text"]
        if not text:
            continue
        m = sp["matches"][min(int(e.get("match", 0)), len(sp["matches"]) - 1)]
        font = fitz.Font(fontfile=m["path"])
        fontname = "M" + "".join(ch for ch in os.path.basename(m["path"]).split(".")[0] if ch.isalnum())[:20]
        page.insert_font(fontname=fontname, fontfile=m["path"])
        size = float(e.get("size") or m["size"])
        x, y = m["origin"]
        x, y = x + float(e.get("dx") or 0), y + float(e.get("dy") or 0)  # moved by dragging
        old_w = font.text_length(sp["text"], fontsize=size)
        new_w = font.text_length(text, fontsize=size)
        align = e.get("align", sp["align"])
        if align == "right":
            x += old_w - new_w
        elif align == "center":
            x += (old_w - new_w) / 2
        rgb = e["color"] if e.get("color") is not None else sp["color"]
        color = ((rgb >> 16 & 255) / 255, (rgb >> 8 & 255) / 255, (rgb & 255) / 255)
        wx = x
        for word in text.replace("\t", " ").split(" "):
            if word:
                page.insert_text((wx, y), word, fontname=fontname, fontsize=size, color=color)
            wx += font.text_length(word + " ", fontsize=size)
