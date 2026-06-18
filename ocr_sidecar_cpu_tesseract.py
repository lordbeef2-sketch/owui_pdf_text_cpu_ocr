"""
CPU OCR Sidecar for Open WebUI PDF safety flow
- Accepts rendered page images only
- Rejects raw PDFs
- Runs Tesseract on CPU
- Returns plain text and optional TSV layout data

Run:
  python -m pip install -r requirements_sidecar.txt
  $env:TESSERACT_CMD="C:\Program Files\Tesseract-OCR\tesseract.exe"
  python .\ocr_sidecar_cpu_tesseract.py
"""

from __future__ import annotations

import csv
import io
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import JSONResponse
from PIL import Image


APP_HOST = os.getenv("OCR_HOST", "127.0.0.1")
APP_PORT = int(os.getenv("OCR_PORT", "8899"))

TESSERACT_CMD = os.getenv("TESSERACT_CMD", "tesseract")
DEFAULT_LANG = os.getenv("OCR_LANG", "eng")
DEFAULT_PSM = os.getenv("OCR_PSM", "6")
DEFAULT_TIMEOUT = int(os.getenv("OCR_TIMEOUT_SECONDS", "30"))

ALLOWED_IMAGE_TYPES = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/tiff": ".tif",
    "image/bmp": ".bmp",
    "image/webp": ".webp",
}

app = FastAPI(title="CPU Tesseract OCR Sidecar", version="0.1.0")


def _tesseract_exists() -> bool:
    if Path(TESSERACT_CMD).is_file():
        return True
    return shutil.which(TESSERACT_CMD) is not None


def _run_tesseract(
    image_path: Path,
    *,
    lang: str,
    psm: str,
    timeout_seconds: int,
    output_format: str,
) -> str:
    cmd = [
        TESSERACT_CMD,
        str(image_path),
        "stdout",
        "-l",
        lang,
        "--psm",
        str(psm),
    ]

    if output_format == "tsv":
        cmd.append("tsv")

    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout_seconds,
        check=False,
    )

    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "Tesseract failed").strip())

    return proc.stdout or ""


def _parse_tsv_confidence(tsv_text: str) -> Dict[str, Any]:
    rows: List[Dict[str, Any]] = []
    confidences: List[float] = []

    if not tsv_text.strip():
        return {"avg_confidence": None, "word_count": 0, "rows": []}

    reader = csv.DictReader(io.StringIO(tsv_text), delimiter="\t")
    for row in reader:
        text = (row.get("text") or "").strip()
        conf_raw = row.get("conf")

        if not text:
            continue

        try:
            conf = float(conf_raw) if conf_raw not in (None, "", "-1") else None
        except ValueError:
            conf = None

        if conf is not None and conf >= 0:
            confidences.append(conf)

        rows.append(
            {
                "text": text,
                "conf": conf,
                "left": _safe_int(row.get("left")),
                "top": _safe_int(row.get("top")),
                "width": _safe_int(row.get("width")),
                "height": _safe_int(row.get("height")),
                "block_num": _safe_int(row.get("block_num")),
                "par_num": _safe_int(row.get("par_num")),
                "line_num": _safe_int(row.get("line_num")),
                "word_num": _safe_int(row.get("word_num")),
            }
        )

    avg = sum(confidences) / len(confidences) if confidences else None
    return {"avg_confidence": avg, "word_count": len(rows), "rows": rows}


def _safe_int(value: Optional[str]) -> Optional[int]:
    try:
        return int(value) if value not in (None, "") else None
    except ValueError:
        return None


@app.get("/health")
def health() -> Dict[str, Any]:
    return {
        "ok": _tesseract_exists(),
        "engine": "tesseract",
        "mode": "cpu",
        "tesseract_cmd": TESSERACT_CMD,
        "lang": DEFAULT_LANG,
    }


@app.post("/ocr-image")
async def ocr_image(
    file: UploadFile = File(...),
    lang: str = Form(DEFAULT_LANG),
    psm: str = Form(DEFAULT_PSM),
    timeout_seconds: int = Form(DEFAULT_TIMEOUT),
    include_tsv: bool = Form(True),
) -> JSONResponse:
    content_type = (file.content_type or "").lower().split(";")[0].strip()

    if content_type == "application/pdf" or (file.filename or "").lower().endswith(".pdf"):
        raise HTTPException(
            status_code=415,
            detail="OCR sidecar accepts rendered page images only, not PDF.",
        )

    if content_type not in ALLOWED_IMAGE_TYPES:
        raise HTTPException(
            status_code=415,
            detail=f"Unsupported media type {content_type!r}. Send PNG/JPEG/TIFF/BMP/WEBP.",
        )

    if not _tesseract_exists():
        raise HTTPException(
            status_code=503,
            detail=f"Tesseract not found. Set TESSERACT_CMD or add tesseract to PATH. Current: {TESSERACT_CMD}",
        )

    suffix = ALLOWED_IMAGE_TYPES[content_type]

    with tempfile.TemporaryDirectory(prefix="ocr_sidecar_") as tmpdir:
        image_path = Path(tmpdir) / f"page{suffix}"
        raw = await file.read()
        image_path.write_bytes(raw)

        # Validate that the upload is actually an image.
        try:
            with Image.open(image_path) as img:
                img.verify()
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Invalid image payload: {type(e).__name__}: {e}")

        try:
            text = _run_tesseract(
                image_path,
                lang=lang,
                psm=psm,
                timeout_seconds=timeout_seconds,
                output_format="text",
            )
            tsv_text = ""
            parsed_tsv = {"avg_confidence": None, "word_count": 0, "rows": []}

            if include_tsv:
                tsv_text = _run_tesseract(
                    image_path,
                    lang=lang,
                    psm=psm,
                    timeout_seconds=timeout_seconds,
                    output_format="tsv",
                )
                parsed_tsv = _parse_tsv_confidence(tsv_text)

        except subprocess.TimeoutExpired:
            raise HTTPException(status_code=504, detail=f"Tesseract timed out after {timeout_seconds}s.")
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"OCR failed: {type(e).__name__}: {e}")

    return JSONResponse(
        {
            "ok": True,
            "engine": "tesseract",
            "mode": "cpu",
            "lang": lang,
            "psm": psm,
            "text": text.strip(),
            "avg_confidence": parsed_tsv.get("avg_confidence"),
            "word_count": parsed_tsv.get("word_count"),
            "tsv_rows": parsed_tsv.get("rows", []),
        }
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=APP_HOST, port=APP_PORT, log_level="info")
