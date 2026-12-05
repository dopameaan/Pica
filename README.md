<img src="logo.svg" alt="Pica" width="64" />

# Pica
PDF Editor with over 47 tools and features running local on your machine, Skip all those scammy pdf editors online and Download PICA

## Run it

On Windows, double-click **Start Pica.bat**. It installs what Pica needs the first time (Python packages `pymupdf`, `pillow`, `numpy`) and opens Pica in your browser at http://localhost:8765.

Or from a terminal:

```
pip install pymupdf pillow numpy
python server.py
```

You need Python 3.10 or newer. Reading scanned pages uses the OCR engine built into Windows 10 and 11.

## What it does

- **Edit text** in the PDF's own font. Pica finds the font the file was set in, or the closest match by letter shape for scans and text saved as shapes. Change size, bold, italic and colour, or add new text anywhere in the look of the nearest line. Click any block of text and type in place, as in Acrobat: words wrap live within the block, indents and alignment (justified too) stay, and bold, italic or coloured words inside it keep their own font.
- **Move and resize** anything on the page, as in Acrobat: drag to move, drag a handle to resize. A text block's side handles change its width and the words wrap again at the same size. Signatures and images scale from their corners and keep their shape; added text grows or shrinks from its corners; form fields and markup (boxes, circles, lines, drawings) stretch from any handle, and Shift keeps their shape.
- **Forms:** fill in form fields, draw new ones (text, multi-line, tick box, dropdown, list), or let Pica find the blanks and turn them into fields.
- **Markup:** highlight, underline, strike out, notes, pen, boxes, circles and arrows.
- **Sign:** signatures, initials, text blocks (name, title, address) and letterheads, saved on this computer for next time.
- **Pages:** reorder, rotate, duplicate, delete, insert blank pages, and add more PDFs or images.
- **Files:** keep several PDFs open and switch between them, each with its own edits and undo history. Save the ones you want to keep after Pica closes; delete the rest.
- **47 tools:** merge, split, compress, redact words and patterns (emails, phone and card numbers, also on scans), Bates numbering, bookmarks, web page to PDF, watermark, page numbers, OCR, password protect and more.
- Your files never leave your computer.

## Licence

Pica is free software under the [GNU Affero General Public License v3.0](LICENSE) (AGPL-3.0), the same licence as PyMuPDF, which it is built on.
