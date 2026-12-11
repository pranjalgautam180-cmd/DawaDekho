import asyncio
import io
import sys

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw, ImageFont

if sys.platform == "win32" and hasattr(asyncio, "WindowsSelectorEventLoopPolicy"):
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from app import ocr as ocr_module  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def _make_rx_png_bytes(lines: list[str]) -> bytes:
    img = Image.new("RGB", (900, 320), color="white")
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.load_default(size=42)
    except TypeError:
        font = ImageFont.load_default()
    y = 40
    for line in lines:
        draw.text((40, y), line, fill="black", font=font)
        y += 85
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_multipart_rejects_non_image_file(client):
    res = client.post(
        "/api/v1/prescriptions/parse",
        files={"file": ("notes.txt", b"not a real image", "text/plain")},
    )
    assert res.status_code == 415


def test_multipart_rejects_oversized_upload(client):
    oversized = b"\x00" * (ocr_module.MAX_IMAGE_BYTES + 1024)
    res = client.post(
        "/api/v1/prescriptions/parse",
        files={"file": ("huge.png", oversized, "image/png")},
    )
    assert res.status_code == 413


def test_multipart_real_image_upload_and_matching(client, monkeypatch):
    png_bytes = _make_rx_png_bytes(["Tab Telma 40mg x1 strip", "Tab Atorva 10mg x1 strip"])

    # Use real Tesseract when installed (e.g., GitHub Actions CI or local Windows install).
    # Otherwise exercise the full multipart + Pillow validation + PostGIS matching flow via a clean hook.
    has_real_tesseract = ocr_module._find_tesseract_cmd() is not None
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    if not has_real_tesseract:
        monkeypatch.setattr(ocr_module, "_find_tesseract_cmd", lambda: "mock-tesseract")
        monkeypatch.setattr(
            ocr_module,
            "_run_tesseract_ocr",
            lambda raw_bytes, cmd: "Tab Telma 40mg x1 strip\nTab Atorva 10mg x1 strip",
        )

    res = client.post(
        "/api/v1/prescriptions/parse",
        files={"file": ("rx.png", png_bytes, "image/png")},
        data={"patient_ref": "ocr-test-patient"},
    )
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["ocr_mode"] == "TESSERACT_OCR"
    assert body["ocr_status"] == "PARSED"
    matched_brands = {i["brand_name"] for i in body["parsed_items"] if i["matched_drug_id"]}
    assert "Telma 40" in matched_brands
    assert "Atorva 10" in matched_brands