# Pica

A local PDF editor: change text in a PDF's own font, rearrange pages, and run 47 page and file tools. Everything runs on this computer.

This is its own project with its own repo (`github.com/dopameaan/Pica`). Keep it separate from every other project: never copy Pica files into another repo, and never add other projects' files here.

## Run it

```
python server.py
```

Opens http://localhost:8765. `Start Pica.bat` installs the Python packages if they are missing, then starts it. Hard-refresh (Ctrl+F5) after editing `index.html`.

Needs Python 3.10+ with `pymupdf`, `pillow` and `numpy`. OCR (scanned pages, text drawn as shapes) uses the Windows built-in OCR engine through `ocr.ps1`, so it is Windows-only.

## Files

| File | What it is |
| --- | --- |
| `server.py` | HTTP server and the text editor: span extraction, font identification, rebuilding the PDF with edits |
| `ocr.py` | OCR pages: Windows OCR, font matching by letter shape, a per-page result cache, a worker-process pool |
| `ocr.ps1` | Calls Windows.Media.Ocr for one image |
| `tools.py` | The 47 tools (organize, edit, convert, forms, secure and optimize), each with a field schema the UI renders, plus internal actions for markup, form fields, placing signatures, text blocks and letterheads |
| `index.html` | The whole UI: Edit text, Pages and Tools views |
| `logo.svg` | The mark: a red square with a geometric p (its counter is a square, for the pica unit); also the favicon |

Open files live in memory (`DOCS` in `server.py`). Files the user saves go to `%LOCALAPPDATA%\Pica\library\<id>\` (`original.pdf`, `edited.pdf`, `spans.json`, `doc.json`), outside the repo; `PICA_LIBRARY` overrides the folder. Saved signatures, initials, text blocks and letterheads go to `%LOCALAPPDATA%\Pica\assets\` (`PICA_ASSETS` overrides).

Licence: AGPL-3.0 (`LICENSE`), because PyMuPDF is AGPL.

## Rules

- **Test samples:** test on third-party-style PDFs (invoices, forms, scans, files saved by other apps), not on the owner's own documents. Generate stand-ins with PyMuPDF instead of using real records.
- **Licences:** BentoPDF and PDFCraft were used as feature references only. Both are AGPL, so no code is copied from them.
- **Design:** Swiss style. Black and red by default, with a paper (white) theme behind the toggle. Square corners, one typeface (Archivo), no decorative red rules or dividers.
- **Speed:** never re-OCR a page whose content did not change (`ocr.page_key` cache), and only re-render pages an edit touched (`/api/edits` returns `changed`).
- Commit or push only when asked.
