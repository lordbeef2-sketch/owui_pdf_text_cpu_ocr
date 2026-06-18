# CPU OCR sidecar launcher for Windows PowerShell
# Edit TESSERACT_CMD if your install path differs.

$ErrorActionPreference = "Stop"

$here = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $here

if (-not (Test-Path ".\.venv")) {
    py -3.11 -m venv .venv
}

.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r .\requirements_sidecar.txt

$defaultTess = "C:\Program Files\Tesseract-OCR\tesseract.exe"
if (Test-Path $defaultTess) {
    $env:TESSERACT_CMD = $defaultTess
}

$env:OCR_HOST = "127.0.0.1"
$env:OCR_PORT = "8899"
$env:OCR_LANG = "eng"
$env:OCR_PSM = "6"
$env:OCR_TIMEOUT_SECONDS = "30"

Write-Host "Starting CPU OCR sidecar on http://127.0.0.1:8899"
Write-Host "TESSERACT_CMD=$env:TESSERACT_CMD"

.\.venv\Scripts\python.exe .\ocr_sidecar_cpu_tesseract.py
