@echo off
cd /d "%~dp0"
python -c "import fitz, PIL, numpy" 2>nul || python -m pip install pymupdf pillow numpy
python server.py
pause
