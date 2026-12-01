# Pica
PDF Editor with over 43 tools and features running local on your machine, Skip all those scammy pdf editors online and Download PICA

## Run it

On Windows, double-click **Start Pica.bat**. It installs what Pica needs the first time (Python packages `pymupdf`, `pillow`, `numpy`) and opens Pica in your browser at http://localhost:8765.

Or from a terminal:

```
pip install pymupdf pillow numpy
python server.py
```

You need Python 3.10 or newer. Reading scanned pages uses the OCR engine built into Windows 10 and 11.

## What it does

- **Edit text** in the PDF's own font. Pica finds the font the file was set in, or the closest match by letter shape for scans and text saved as shapes.
- **Pages:** reorder, rotate, duplicate, delete, insert blank pages, and add more PDFs or images.
- **43 tools:** merge, split, compress, sign, redact, watermark, page numbers, OCR, password protect and more.
- Your files never leave your computer.
