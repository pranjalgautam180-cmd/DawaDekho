import asyncio
import base64
import hashlib
import io
import os
import shutil
from pathlib import Path

import httpx
import pytesseract
from fastapi import HTTPException
from PIL import Image, ImageFilter, ImageOps, UnidentifiedImageError

MAX_IMAGE_BYTES = 5 * 1024 * 1024  # 5 MB
ALLOWED_FORMATS = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}
WINDOWS_TESSERACT_DEFAULT = Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe")

VISION_PROMPT = (
    "You are an optical character recognition engine for medical prescriptions. "
    "Transcribe ONLY the prescribed medicine lines from this image, one medicine per line, "
    "including brand or generic name, strength (e.g., 40mg, 500mg), dosage form, and strip/pack quantity if written. "
    "Output plain text lines only with no markdown, numbering, bullets, or commentary. "
    "If no medicine names are readable, return an empty string."
)


def _find_tesseract_cmd() -> str | None:
    configured = (os.getenv("TESSERACT_CMD") or "").strip()
    if configured and Path(configured).exists():
        return configured
    found = shutil.which("tesseract")
    if found:
        return found
    if WINDOWS_TESSERACT_DEFAULT.exists():
        return str(WINDOWS_TESSERACT_DEFAULT)
    return None


def validate_image_bytes(file_bytes: bytes) -> tuple[str, str]:
    """Validates size and actual image headers via Pillow. Returns (mime_type, sha256_key)."""
    if not file_bytes:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    if len(file_bytes) > MAX_IMAGE_BYTES:
        raise HTTPException(status_code=413, detail="Prescription image exceeds the 5 MB size limit.")

    try:
        with Image.open(io.BytesIO(file_bytes)) as img:
            img.verify()
            fmt = (img.format or "").upper()
    except (UnidentifiedImageError, OSError):
        raise HTTPException(
            status_code=415,
            detail="Unsupported or corrupted image file. Upload a valid PNG, JPG, or WEBP photo.",
        )

    if fmt not in ALLOWED_FORMATS:
        raise HTTPException(
            status_code=415,
            detail=f"Unsupported image format '{fmt}'. Upload PNG, JPG, or WEBP.",
        )

    digest = hashlib.sha256(file_bytes).hexdigest()[:16]
    return ALLOWED_FORMATS[fmt], f"upload-sha256://{digest}.{fmt.lower()}"


def _run_tesseract_ocr(file_bytes: bytes, tesseract_cmd: str) -> str:
    """Preprocesses image (grayscale, autocontrast, upscale, sharpen) and runs Tesseract."""
    pytesseract.pytesseract.tesseract_cmd = tesseract_cmd
    with Image.open(io.BytesIO(file_bytes)) as raw_img:
        img = ImageOps.exif_transpose(raw_img).convert("L")
        img = ImageOps.autocontrast(img)
        if img.width < 1200:
            scale = max(2, int(1200 / max(1, img.width)))
            img = img.resize((img.width * scale, img.height * scale), Image.Resampling.LANCZOS)
        img = img.filter(ImageFilter.SHARPEN)
        text = pytesseract.image_to_string(img, config="--oem 3 --psm 6")
    return text.strip()


async def _run_gemini_vision_ocr(file_bytes: bytes, mime_type: str, api_key: str) -> str:
    """Calls Gemini Vision REST API to transcribe printed or handwritten prescriptions."""
    model = os.getenv("GEMINI_OCR_MODEL", "gemini-3.5-flash-lite")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    payload = {
        "contents": [
            {
                "parts": [
                    {"text": VISION_PROMPT},
                    {
                        "inline_data": {
                            "mime_type": mime_type,
                            "data": base64.b64encode(file_bytes).decode("ascii"),
                        }
                    },
                ]
            }
        ],
        "generationConfig": {"temperature": 0.0, "maxOutputTokens": 512},
    }

    async with httpx.AsyncClient(timeout=30.0) as client:
        res = await client.post(
            url,
            headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
            json=payload,
        )

    if res.status_code != 200:
        raise HTTPException(
            status_code=502,
            detail=f"Vision OCR provider returned HTTP {res.status_code}. Check GEMINI_API_KEY and quota.",
        )

    data = res.json()
    parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
    return "\n".join(p.get("text", "") for p in parts if p.get("text")).strip()


async def extract_text_from_image(file_bytes: bytes) -> tuple[str, str, str]:
    """
    Validates uploaded prescription image and extracts text via:
      1. Gemini Vision API (if GEMINI_API_KEY is configured)
      2. Local Tesseract OCR (if tesseract binary is available)
    Returns (extracted_text, ocr_mode, safe_image_key).
    """
    mime_type, image_key = validate_image_bytes(file_bytes)

    gemini_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    if gemini_key:
        text = await _run_gemini_vision_ocr(file_bytes, mime_type, gemini_key)
        ocr_mode = "GEMINI_VISION_OCR"
    else:
        tesseract_cmd = _find_tesseract_cmd()
        if not tesseract_cmd:
            raise HTTPException(
                status_code=503,
                detail=(
                    "No real OCR engine is configured. Set GEMINI_API_KEY in .env "
                    "(recommended for handwritten Rx) or install Tesseract OCR locally."
                ),
            )
        text = await asyncio.to_thread(_run_tesseract_ocr, file_bytes, tesseract_cmd)
        ocr_mode = "TESSERACT_OCR"

    if not text.strip():
        raise HTTPException(
            status_code=422,
            detail="No readable prescription text could be extracted from the uploaded image. Try a clearer photo.",
        )

    return text.strip(), ocr_mode, image_key