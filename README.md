# OWUI PDF Text Split + CPU OCR Safety Wiring

Purpose:
- Do not let Open WebUI blindly OCR PDFs.
- Extract selectable PDF text first.
- Render only unreadable pages to images.
- Send only those images to a local CPU Tesseract OCR sidecar.
- Merge page text back into the user prompt.
- Remove the original PDF attachment before model processing.

## Files

- `ocr_sidecar_cpu_tesseract.py`
  - Local FastAPI service.
  - Accepts images only at `/ocr-image`.
  - Rejects raw PDFs.
  - Runs Tesseract CPU OCR.

- `owui_pdf_split_ocr_filter.py`
  - Open WebUI Filter Function.
  - Paste into Workspace → Functions → Create Function → Filter.

- `run_ocr_sidecar.ps1`
  - Windows launcher for the sidecar.

## Install Tesseract

Install Tesseract OCR on Windows. The common install path is:

`C:\Program Files\Tesseract-OCR\tesseract.exe`

If your path differs, edit `run_ocr_sidecar.ps1` or set:

`$env:TESSERACT_CMD="C:\Path\To\tesseract.exe"`

## Run sidecar

```powershell
cd <this-folder>
Set-ExecutionPolicy -Scope Process Bypass -Force
.\run_ocr_sidecar.ps1
```

Check health:

```powershell
Invoke-RestMethod http://127.0.0.1:8899/health
```

## Install Open WebUI Function requirements

Run this inside the same Python environment that Open WebUI uses:

```powershell
python -m pip install pymupdf requests pydantic
```

## Create Open WebUI Filter

Open WebUI:
Workspace → Functions → Create Function → Filter

Paste `owui_pdf_split_ocr_filter.py`.

Enable it and assign it globally or to the target model.

## Recommended valves for 1GB GPU / CPU-only box

```text
LOCAL_OCR_URL=http://127.0.0.1:8899/ocr-image
ENABLE_LOCAL_OCR=true
OCR_DPI=150
OCR_TIMEOUT_PER_PAGE_SECONDS=30
OCR_REQUEST_TIMEOUT_SECONDS=45
OCR_MAX_PAGES_PER_PDF=25
PDF_MAX_PAGES_PER_REQUEST=150
MIN_EMBEDDED_TEXT_CHARS_PER_PAGE=30
MIN_TOTAL_OUTPUT_CHARS=80
REMOVE_ORIGINAL_PDF=true
CACHE_BY_SHA256=true
FAIL_CLOSED=true
```

If Open WebUI is running inside Docker, use:

```text
LOCAL_OCR_URL=http://host.docker.internal:8899/ocr-image
```
