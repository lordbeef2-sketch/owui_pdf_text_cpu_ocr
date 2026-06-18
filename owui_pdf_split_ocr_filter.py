"""
title: PDF Text Split + CPU OCR Safety Filter
author: Ray + Elysia
version: 0.4.0
description: Splits PDF pages into readable text pages and unreadable image pages. Extracts embedded text first. OCRs only unreadable pages through a local CPU Tesseract sidecar. Removes the original PDF before model processing.
requirements: pymupdf, requests, pydantic
"""

from __future__ import annotations

from pydantic import BaseModel, Field
from typing import Any, Dict, List, Optional, Tuple
from pathlib import Path
from urllib.parse import quote
import hashlib
import io
import json
import re
import time

import fitz
import requests


class Filter:
    class Valves(BaseModel):
        OPEN_WEBUI_BASE_URL: str = Field(
            default="http://127.0.0.1:8080",
            description="Base URL of this Open WebUI instance.",
        )
        OPEN_WEBUI_API_KEY: str = Field(
            default="",
            description="Optional fallback API key if request auth/local path is unavailable.",
        )

        LOCAL_OCR_URL: str = Field(
            default="http://127.0.0.1:8899/ocr-image",
            description="Local CPU OCR sidecar endpoint. Must accept rendered page images, not PDFs.",
        )
        ENABLE_LOCAL_OCR: bool = Field(
            default=True,
            description="If true, unreadable PDF pages are rendered and sent to local CPU OCR.",
        )

        MIN_EMBEDDED_TEXT_CHARS_PER_PAGE: int = Field(
            default=30,
            description="Page text below this is considered unreadable/scanned.",
        )
        MIN_TOTAL_OUTPUT_CHARS: int = Field(
            default=80,
            description="If merged output is below this after OCR, stop.",
        )

        OCR_DPI: int = Field(default=150, description="Rendering DPI for OCR pages. Use 150 on small machines.")
        OCR_LANG: str = Field(default="eng", description="Tesseract language code.")
        OCR_PSM: str = Field(default="6", description="Tesseract page segmentation mode.")
        OCR_TIMEOUT_PER_PAGE_SECONDS: int = Field(default=30)
        OCR_REQUEST_TIMEOUT_SECONDS: int = Field(default=45)

        OCR_MAX_PAGES_PER_PDF: int = Field(
            default=25,
            description="Max unreadable pages to OCR per PDF. Prevents CPU death spirals.",
        )
        PDF_MAX_PAGES_PER_REQUEST: int = Field(
            default=150,
            description="Hard page cap per PDF request.",
        )
        MAX_INJECT_CHARS: int = Field(default=200000)

        INCLUDE_PAGE_MARKERS: bool = Field(default=True)
        INCLUDE_SOURCE_MARKERS: bool = Field(default=True)
        INCLUDE_TSV_FROM_OCR: bool = Field(
            default=False,
            description="If true, OCR sidecar returns layout rows. Usually keep false to avoid huge prompts.",
        )
        MIN_OCR_CONFIDENCE: float = Field(
            default=0.0,
            description="If > 0, OCR pages with lower avg confidence are treated as failed.",
        )

        REMOVE_ORIGINAL_PDF: bool = Field(
            default=True,
            description="Critical: removes PDF attachments after text injection so OWUI does not run its own OCR.",
        )
        CACHE_BY_SHA256: bool = Field(default=True)
        CACHE_DIR: str = Field(default="./cache/pdf_text_ocr")
        FAIL_CLOSED: bool = Field(
            default=True,
            description="If true, stop if extraction/OCR fails. If false, pass through on inspection failure.",
        )

    def __init__(self):
        self.valves = self.Valves()
        self.toggle = False

    async def inlet(
        self,
        body: dict,
        __request__=None,
        __event_emitter__=None,
        __user__: Optional[dict] = None,
        __metadata__: Optional[dict] = None,
        __model__: Optional[dict] = None,
    ) -> dict:
        pdfs = self._dedupe_candidates(
            self._find_pdf_candidates(body)
            + (self._find_pdf_candidates(__metadata__) if __metadata__ else [])
        )

        if not pdfs:
            return body

        merged_blocks: List[str] = []

        for pdf in pdfs:
            name = pdf.get("name") or pdf.get("filename") or pdf.get("path") or pdf.get("id") or "attached.pdf"

            try:
                await self._emit(__event_emitter__, f"PDF safety filter inspecting {name}...")
                pdf_bytes = self._get_pdf_bytes(pdf, __request__)
                block = self._process_pdf(pdf_bytes, name=name, __event_emitter__=__event_emitter__)
                merged_blocks.append(block)
                await self._emit(__event_emitter__, f"PDF safety filter finished {name}.")
            except Exception as e:
                if self.valves.FAIL_CLOSED:
                    raise Exception(
                        "\n".join(
                            [
                                "PDF TEXT/OCR SAFETY FILTER STOPPED THIS REQUEST",
                                "",
                                f"File: {name}",
                                f"Reason: {type(e).__name__}: {e}",
                                "",
                                "The original PDF was not allowed to continue into OWUI's default document/OCR path.",
                            ]
                        )
                    )
                await self._emit(__event_emitter__, f"PDF safety filter could not inspect {name}; passing through.")
                return body

        if merged_blocks:
            self._inject_into_last_user_message(body, "\n\n".join(merged_blocks))

            if self.valves.REMOVE_ORIGINAL_PDF:
                self._remove_pdf_attachments(body)

        return body

    def _process_pdf(self, pdf_bytes: bytes, *, name: str, __event_emitter__=None) -> str:
        cache_key = self._cache_key(pdf_bytes, name)
        cached = self._cache_read(cache_key)
        if cached:
            return cached

        doc = fitz.open(stream=pdf_bytes, filetype="pdf")

        if doc.needs_pass:
            raise RuntimeError("PDF is encrypted/password-protected.")

        if doc.page_count > self.valves.PDF_MAX_PAGES_PER_REQUEST:
            raise RuntimeError(
                f"PDF has {doc.page_count} pages; cap is {self.valves.PDF_MAX_PAGES_PER_REQUEST}."
            )

        page_blocks: List[str] = []
        embedded_pages = 0
        ocr_pages = 0
        skipped_ocr_pages = 0

        for index, page in enumerate(doc, start=1):
            raw_text = page.get_text("text", sort=True) or ""
            clean_text = self._clean_text(raw_text)

            if len(clean_text.strip()) >= self.valves.MIN_EMBEDDED_TEXT_CHARS_PER_PAGE:
                embedded_pages += 1
                page_blocks.append(self._format_page(index, "embedded_text", clean_text))
                continue

            if not self.valves.ENABLE_LOCAL_OCR:
                skipped_ocr_pages += 1
                page_blocks.append(self._format_page(index, "unreadable_no_ocr", ""))
                continue

            if ocr_pages >= self.valves.OCR_MAX_PAGES_PER_PDF:
                raise RuntimeError(
                    f"OCR page cap hit. OCR pages needed exceed {self.valves.OCR_MAX_PAGES_PER_PDF}."
                )

            rendered_png = self._render_page_png(page, dpi=self.valves.OCR_DPI)
            ocr_result = self._send_to_ocr_sidecar(rendered_png, page_num=index)
            ocr_text = self._clean_text(ocr_result.get("text") or "")

            if self.valves.MIN_OCR_CONFIDENCE > 0:
                avg_conf = ocr_result.get("avg_confidence")
                if avg_conf is None or float(avg_conf) < self.valves.MIN_OCR_CONFIDENCE:
                    raise RuntimeError(
                        f"OCR confidence too low on page {index}: {avg_conf}"
                    )

            if not ocr_text:
                raise RuntimeError(f"OCR returned empty text for unreadable page {index}.")

            ocr_pages += 1
            page_blocks.append(self._format_page(index, "local_cpu_ocr", ocr_text))

        merged_text = "\n\n".join(p for p in page_blocks if p.strip()).strip()

        if len(merged_text) < self.valves.MIN_TOTAL_OUTPUT_CHARS:
            raise RuntimeError(
                f"Merged PDF text too small: {len(merged_text)} chars; minimum is {self.valves.MIN_TOTAL_OUTPUT_CHARS}."
            )

        if len(merged_text) > self.valves.MAX_INJECT_CHARS:
            merged_text = merged_text[: self.valves.MAX_INJECT_CHARS] + "\n\n[TRUNCATED: MAX_INJECT_CHARS reached]"

        header = (
            "[PDF TEXT/OCR SAFETY FILTER OUTPUT]\n"
            f"File: {name}\n"
            f"Pages: {doc.page_count}\n"
            f"Embedded-text pages: {embedded_pages}\n"
            f"Local CPU OCR pages: {ocr_pages}\n"
            f"Unreadable pages skipped because OCR disabled: {skipped_ocr_pages}\n"
            f"Original PDF passed to OWUI document processor: no\n"
            f"OCR mode: local CPU Tesseract sidecar only\n"
        )

        output = f"{header}\n{merged_text}".strip()
        self._cache_write(cache_key, output)
        return output

    def _render_page_png(self, page: fitz.Page, *, dpi: int) -> bytes:
        zoom = dpi / 72.0
        mat = fitz.Matrix(zoom, zoom)
        pix = page.get_pixmap(matrix=mat, alpha=False, colorspace=fitz.csGRAY)
        return pix.tobytes("png")

    def _send_to_ocr_sidecar(self, png_bytes: bytes, *, page_num: int) -> Dict[str, Any]:
        files = {"file": (f"page_{page_num}.png", png_bytes, "image/png")}
        data = {
            "lang": self.valves.OCR_LANG,
            "psm": self.valves.OCR_PSM,
            "timeout_seconds": str(self.valves.OCR_TIMEOUT_PER_PAGE_SECONDS),
            "include_tsv": "true" if self.valves.INCLUDE_TSV_FROM_OCR else "false",
        }

        r = requests.post(
            self.valves.LOCAL_OCR_URL,
            files=files,
            data=data,
            timeout=self.valves.OCR_REQUEST_TIMEOUT_SECONDS,
        )

        if r.status_code != 200:
            raise RuntimeError(f"OCR sidecar HTTP {r.status_code}: {r.text[:500]}")

        payload = r.json()
        if not payload.get("ok"):
            raise RuntimeError(f"OCR sidecar returned not-ok: {payload}")

        return payload

    def _format_page(self, page_num: int, source: str, text: str) -> str:
        if not text.strip():
            return ""

        if self.valves.INCLUDE_PAGE_MARKERS and self.valves.INCLUDE_SOURCE_MARKERS:
            return f"--- PAGE {page_num} | SOURCE: {source} ---\n{text.strip()}"

        if self.valves.INCLUDE_PAGE_MARKERS:
            return f"--- PAGE {page_num} ---\n{text.strip()}"

        return text.strip()

    def _get_pdf_bytes(self, cand: Dict[str, Any], __request__=None) -> bytes:
        path = cand.get("path") or cand.get("file_path")

        if path:
            p = Path(path)
            if p.is_file():
                return p.read_bytes()

        file_id = cand.get("id") or cand.get("file_id")

        if not file_id:
            raise RuntimeError("PDF candidate had no local path and no file ID.")

        name = cand.get("name") or cand.get("filename") or "file.pdf"
        base = self.valves.OPEN_WEBUI_BASE_URL.rstrip("/")

        headers = {}
        if __request__ is not None:
            try:
                auth = __request__.headers.get("authorization")
            except Exception:
                auth = None
            if auth:
                headers["Authorization"] = auth

        if "Authorization" not in headers and self.valves.OPEN_WEBUI_API_KEY:
            headers["Authorization"] = f"Bearer {self.valves.OPEN_WEBUI_API_KEY}"

        urls = [
            f"{base}/api/v1/files/{file_id}/content/{quote(name)}",
            f"{base}/api/v1/files/{file_id}/content",
        ]

        last_error = None

        for url in urls:
            try:
                r = requests.get(url, headers=headers, timeout=60)
                if r.status_code == 200 and r.content:
                    return r.content
                last_error = f"HTTP {r.status_code}: {r.text[:300]}"
            except Exception as e:
                last_error = str(e)

        raise RuntimeError(f"Could not download PDF bytes from Open WebUI. Last error: {last_error}")

    def _inject_into_last_user_message(self, body: dict, text: str) -> None:
        messages = body.get("messages")

        if isinstance(messages, list) and messages:
            for msg in reversed(messages):
                if isinstance(msg, dict) and msg.get("role") == "user":
                    old = msg.get("content") or ""
                    msg["content"] = f"{old}\n\n{text}".strip()
                    return

        old = body.get("prompt") or body.get("content") or ""
        body["prompt"] = f"{old}\n\n{text}".strip()

    def _remove_pdf_attachments(self, obj: Any) -> None:
        if isinstance(obj, dict):
            for key in list(obj.keys()):
                value = obj[key]

                if isinstance(value, list):
                    new_items = []
                    for item in value:
                        if isinstance(item, dict) and self._looks_like_pdf(item):
                            continue
                        self._remove_pdf_attachments(item)
                        new_items.append(item)
                    obj[key] = new_items

                elif isinstance(value, dict):
                    # Common OWUI nested file field.
                    if key in ("file", "document", "attachment") and self._looks_like_pdf(value):
                        obj[key] = {}
                    else:
                        self._remove_pdf_attachments(value)

        elif isinstance(obj, list):
            for item in obj:
                self._remove_pdf_attachments(item)

    def _find_pdf_candidates(self, obj: Any) -> List[Dict[str, Any]]:
        found: List[Dict[str, Any]] = []

        for d in self._walk_dicts(obj):
            if not isinstance(d, dict):
                continue

            nested_file = d.get("file")
            if isinstance(nested_file, dict):
                merged = dict(nested_file)
                for key in (
                    "id", "file_id", "name", "filename", "file_name",
                    "mime_type", "content_type", "type", "path", "file_path"
                ):
                    if key not in merged and key in d:
                        merged[key] = d[key]

                if self._looks_like_pdf(merged):
                    found.append(self._normalize_candidate(merged))

            if self._looks_like_pdf(d):
                found.append(self._normalize_candidate(d))

        return found

    def _normalize_candidate(self, d: Dict[str, Any]) -> Dict[str, Any]:
        meta = d.get("meta") if isinstance(d.get("meta"), dict) else {}

        return {
            "id": d.get("id") or d.get("file_id") or meta.get("id"),
            "file_id": d.get("file_id") or d.get("id") or meta.get("file_id"),
            "name": d.get("name") or d.get("filename") or d.get("file_name") or meta.get("name"),
            "filename": d.get("filename") or d.get("name") or d.get("file_name") or meta.get("name"),
            "path": d.get("path") or d.get("file_path") or meta.get("path"),
            "file_path": d.get("file_path") or d.get("path") or meta.get("file_path"),
            "mime_type": d.get("mime_type") or d.get("content_type") or d.get("type") or meta.get("mime_type"),
        }

    def _looks_like_pdf(self, d: Dict[str, Any]) -> bool:
        name = str(
            d.get("name")
            or d.get("filename")
            or d.get("file_name")
            or d.get("path")
            or d.get("file_path")
            or ""
        ).lower()

        mime = str(
            d.get("mime_type")
            or d.get("content_type")
            or d.get("type")
            or ""
        ).lower()

        return name.endswith(".pdf") or "application/pdf" in mime or mime == "pdf"

    def _walk_dicts(self, obj: Any):
        if isinstance(obj, dict):
            yield obj
            for value in obj.values():
                yield from self._walk_dicts(value)
        elif isinstance(obj, list):
            for item in obj:
                yield from self._walk_dicts(item)

    def _dedupe_candidates(self, candidates: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        seen = set()

        for c in candidates:
            key = (
                c.get("id"),
                c.get("file_id"),
                c.get("path"),
                c.get("filename"),
                c.get("name"),
            )

            if key in seen:
                continue

            seen.add(key)
            out.append(c)

        return out

    def _clean_text(self, text: str) -> str:
        text = text.replace("\x00", "")
        text = re.sub(r"[ \t]+", " ", text)
        text = re.sub(r"\n{4,}", "\n\n\n", text)
        return text.strip()

    def _cache_key(self, pdf_bytes: bytes, name: str) -> str:
        h = hashlib.sha256()
        h.update(pdf_bytes)
        h.update(str(self.valves.OCR_DPI).encode())
        h.update(str(self.valves.MIN_EMBEDDED_TEXT_CHARS_PER_PAGE).encode())
        h.update(str(self.valves.OCR_LANG).encode())
        h.update(str(self.valves.OCR_PSM).encode())
        h.update(name.encode(errors="ignore"))
        return h.hexdigest()

    def _cache_path(self, key: str) -> Path:
        return Path(self.valves.CACHE_DIR) / f"{key}.txt"

    def _cache_read(self, key: str) -> Optional[str]:
        if not self.valves.CACHE_BY_SHA256:
            return None

        p = self._cache_path(key)
        if p.is_file():
            return p.read_text(encoding="utf-8", errors="replace")
        return None

    def _cache_write(self, key: str, text: str) -> None:
        if not self.valves.CACHE_BY_SHA256:
            return

        p = self._cache_path(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    async def _emit(self, emitter, description: str) -> None:
        if not emitter:
            return
        try:
            await emitter(
                {
                    "type": "status",
                    "data": {
                        "description": description,
                        "done": False,
                        "hidden": False,
                    },
                }
            )
        except Exception:
            pass
