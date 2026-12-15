import psycopg
import os
import re
import secrets
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Literal
from uuid import UUID

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from psycopg.errors import UniqueViolation
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from app.ocr import extract_text_from_image
from app.auth import assert_pharmacy_access, get_current_user, require_admin
from app.phase4 import SlidingWindowRateLimiter, router as phase4_router, seed_demo_users
from app.orders import router as orders_router
from app.schemas import (
    BasketLineQuote,
    BasketOptimizeRequest,
    BasketOptimizeResponse,
    ComparisonResponse,
    DrugSearchItem,
    PharmacyOnboardRequest,
    PharmacyPriceQuote,
    PharmacyResponse,
    PrescriptionConfirmRequest,
    PrescriptionParseRequest,
    PrescriptionResponse,
    PriceUpsertRequest,
    SingleStoreBasketOption,
    SplitBasketPlan,
    SplitPharmacyStop,
    VoucherCreateRequest,
    VoucherResponse,
)

load_dotenv()
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://rxuser:rxpass@127.0.0.1:5433/rxprice")
FRONTEND_FILE = Path(__file__).resolve().parent.parent / "frontend" / "index.html"
VOUCHER_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

pool: AsyncConnectionPool | None = None


async def _ensure_cloud_schema() -> None:
    if not DATABASE_URL:
        return
    async with await psycopg.AsyncConnection.connect(DATABASE_URL, autocommit=True, prepare_threshold=None) as conn:
        cur = await conn.execute("SELECT to_regclass('public.drugs_master') AS tbl;")
        row = await cur.fetchone()
        exists = (row["tbl"] if isinstance(row, dict) else row[0]) if row else None
        if exists:
            return
        print("Initializing cloud database schema and seed data...")
        await conn.execute("CREATE EXTENSION IF NOT EXISTS postgis;")
        await conn.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm;")
        root = Path(__file__).resolve().parent.parent
        for rel_path in ["db/init.sql", "db/phase2.sql", "db/phase3.sql", "db/phase4.sql", "db/orders.sql"]:
            sql_file = root / rel_path
            if sql_file.exists():
                print(f"Applying {rel_path}...")
                await conn.execute(sql_file.read_text(encoding="utf-8"))
        print("Cloud database schema initialized.")



@asynccontextmanager
async def lifespan(app: FastAPI):
    global pool
    pool = AsyncConnectionPool(
        conninfo=DATABASE_URL,
        min_size=1,
        max_size=10,
        max_idle=240,
        check=AsyncConnectionPool.check_connection,
        kwargs={"row_factory": dict_row, "prepare_threshold": None},
        open=False,
    )
    await pool.open()
    app.state.pool = pool
    await _ensure_cloud_schema()
    await seed_demo_users(pool)
    yield
    await pool.close()


app = FastAPI(
    title="DawaDekho API",
    version="0.4.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in os.getenv("CORS_ORIGINS", "http://localhost:3000,http://127.0.0.1:8000,http://localhost:8000,https://dawadekho.onrender.com").split(",") if o.strip()],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.add_middleware(SlidingWindowRateLimiter, max_requests=120, window_seconds=60)
app.include_router(phase4_router)
app.include_router(orders_router)


def generate_voucher_code() -> str:
    token = "".join(secrets.choice(VOUCHER_ALPHABET) for _ in range(6))
    return f"RX-{token}"


def parse_line_quantity_and_query(line: str) -> tuple[str, int]:
    qty = 1
    qty_match = re.search(r"(?:\bx\s*(\d+)|\b(\d+)\s*(?:strip|strips|pack|packs|box|boxes)\b)", line, re.I)
    if qty_match:
        raw_qty = int(qty_match.group(1) or qty_match.group(2))
        qty = max(1, min(raw_qty, 20))

    cleaned = re.sub(r"\b(tab|tablet|tablets|cap|capsule|syrup|inj|rx|od|bd|tds|hs|sos|strip|strips|pack|packs)\b", " ", line, flags=re.I)
    cleaned = re.sub(r"\b\d+\s*-\s*\d+\s*-\s*\d+\b", " ", cleaned)
    cleaned = re.sub(r"\bx\s*\d+\b", " ", cleaned, flags=re.I)
    cleaned = re.sub(r"[^a-zA-Z0-9\s\-]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or line.strip(), qty


@app.get("/", include_in_schema=False)
async def serve_frontend():
    return FileResponse(FRONTEND_FILE)


# =========================================================
# PHASE 1 ENDPOINTS
# =========================================================

@app.get("/api/v1/drugs/search", response_model=list[DrugSearchItem])
async def search_drugs(
    q: str = Query(..., min_length=2, description="Brand or active salt name"),
    limit: int = Query(15, ge=1, le=50),
):
    sql = """
        SELECT
            dm.id,
            dm.brand_name,
            s.canonical_name AS salt_name,
            dm.manufacturer,
            dm.dosage_form,
            dm.strength,
            dm.release_type,
            dm.pack_size,
            dm.unit_type,
            dm.list_price_mrp,
            ROUND(dm.list_price_mrp / NULLIF(dm.pack_size, 0), 4) AS mrp_per_unit,
            dm.is_generic
        FROM drugs_master dm
        JOIN salts s ON s.id = dm.salt_id
        WHERE
            dm.brand_name ILIKE %(ilike_q)s
            OR s.canonical_name ILIKE %(ilike_q)s
            OR similarity(dm.brand_name, %(raw_q)s) > 0.25
            OR similarity(s.canonical_name, %(raw_q)s) > 0.25
        ORDER BY
            GREATEST(
                similarity(dm.brand_name, %(raw_q)s),
                similarity(s.canonical_name, %(raw_q)s)
            ) DESC,
            dm.brand_name ASC
        LIMIT %(limit)s;
    """
    async with pool.connection() as conn:
        rows = await (
            await conn.execute(sql, {"ilike_q": f"%{q}%", "raw_q": q, "limit": limit})
        ).fetchall()
    return rows


@app.get("/api/v1/drugs/{drug_id}/alternatives", response_model=list[DrugSearchItem])
async def get_bioequivalent_alternatives(drug_id: UUID):
    sql = """
        WITH base AS (
            SELECT id, salt_id, strength, dosage_form, release_type
            FROM drugs_master
            WHERE id = %(drug_id)s
        )
        SELECT
            dm.id,
            dm.brand_name,
            s.canonical_name AS salt_name,
            dm.manufacturer,
            dm.dosage_form,
            dm.strength,
            dm.release_type,
            dm.pack_size,
            dm.unit_type,
            dm.list_price_mrp,
            ROUND(dm.list_price_mrp / NULLIF(dm.pack_size, 0), 4) AS mrp_per_unit,
            dm.is_generic
        FROM drugs_master dm
        JOIN salts s ON s.id = dm.salt_id
        JOIN base b
          ON dm.salt_id = b.salt_id
         AND dm.strength = b.strength
         AND dm.dosage_form = b.dosage_form
         AND dm.release_type = b.release_type
        WHERE dm.id <> b.id
        ORDER BY mrp_per_unit ASC;
    """
    async with pool.connection() as conn:
        rows = await (await conn.execute(sql, {"drug_id": drug_id})).fetchall()
    return rows


@app.post("/api/v1/pharmacies", response_model=PharmacyResponse, status_code=status.HTTP_201_CREATED)
async def onboard_pharmacy(payload: PharmacyOnboardRequest, user: dict = Depends(get_current_user)):
    sql = """
        INSERT INTO pharmacies (
            name, chain_name, license_number, phone,
            is_partner, is_verified, base_discount_pct, location, address_line
        )
        VALUES (
            %(name)s, %(chain_name)s, %(license_number)s, %(phone)s,
            %(is_partner)s, FALSE, %(base_discount_pct)s,
            ST_SetSRID(ST_MakePoint(%(lng)s, %(lat)s), 4326)::geography,
            %(address_line)s
        )
        RETURNING id, name, license_number, is_verified, is_partner, base_discount_pct, address_line;
    """
    try:
        async with pool.connection() as conn:
            row = await (await conn.execute(sql, payload.model_dump())).fetchone()
            await conn.commit()
    except UniqueViolation:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A pharmacy with this drug license number is already registered.",
        )
    return row


@app.patch("/api/v1/pharmacies/{pharmacy_id}/verify", response_model=PharmacyResponse)
async def verify_pharmacy_license(pharmacy_id: UUID, _admin: dict = Depends(require_admin)):
    sql = """
        UPDATE pharmacies
        SET is_verified = TRUE
        WHERE id = %(pharmacy_id)s
        RETURNING id, name, license_number, is_verified, is_partner, base_discount_pct, address_line;
    """
    async with pool.connection() as conn:
        row = await (await conn.execute(sql, {"pharmacy_id": pharmacy_id})).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Pharmacy not found.")
        await conn.commit()
    return row


@app.put("/api/v1/pharmacies/{pharmacy_id}/prices")
async def upsert_pharmacy_price(pharmacy_id: UUID, payload: PriceUpsertRequest, user: dict = Depends(get_current_user)):
    assert_pharmacy_access(user, pharmacy_id)
    sql = """
        INSERT INTO pharmacy_prices (
            pharmacy_id, drug_id, net_price, pack_size_ref, stock_status, data_source, verified_at
        )
        SELECT
            %(pharmacy_id)s,
            dm.id,
            %(net_price)s,
            dm.pack_size,
            %(stock_status)s,
            %(data_source)s,
            NOW()
        FROM drugs_master dm
        WHERE dm.id = %(drug_id)s
          AND EXISTS (SELECT 1 FROM pharmacies p WHERE p.id = %(pharmacy_id)s)
        ON CONFLICT (pharmacy_id, drug_id)
        DO UPDATE SET
            net_price    = EXCLUDED.net_price,
            stock_status = EXCLUDED.stock_status,
            data_source  = EXCLUDED.data_source,
            verified_at  = NOW()
        RETURNING id, pharmacy_id, drug_id, net_price, unit_price, stock_status, data_source, verified_at;
    """
    params = {"pharmacy_id": pharmacy_id, **payload.model_dump()}
    async with pool.connection() as conn:
        row = await (await conn.execute(sql, params)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Pharmacy or drug ID not found.")
        await conn.commit()
    return row


@app.get("/api/v1/prices/compare", response_model=ComparisonResponse)
async def compare_nearby_prices(
    drug_id: UUID,
    lat: float = Query(..., ge=-90, le=90),
    lng: float = Query(..., ge=-180, le=180),
    radius_km: float = Query(5.0, ge=0.5, le=25.0),
    sort_by: Literal["price", "distance"] = "price",
):
    drug_sql = """
        SELECT
            dm.id, dm.brand_name, s.canonical_name AS salt_name,
            dm.manufacturer, dm.dosage_form, dm.strength, dm.release_type,
            dm.pack_size, dm.unit_type, dm.list_price_mrp,
            ROUND(dm.list_price_mrp / NULLIF(dm.pack_size, 0), 4) AS mrp_per_unit,
            dm.is_generic
        FROM drugs_master dm
        JOIN salts s ON s.id = dm.salt_id
        WHERE dm.id = %(drug_id)s;
    """

    order_clause = (
        "effective_price ASC, distance_km ASC"
        if sort_by == "price"
        else "distance_km ASC, effective_price ASC"
    )

    quotes_sql = f"""
        WITH target_drug AS (
            SELECT id, list_price_mrp, pack_size
            FROM drugs_master
            WHERE id = %(drug_id)s
        ),
        computed AS (
            SELECT
                p.id AS pharmacy_id,
                p.name AS pharmacy_name,
                p.phone,
                p.address_line,
                ST_Y(p.location::geometry) AS lat,
                ST_X(p.location::geometry) AS lng,
                p.is_partner,
                p.is_verified,
                ROUND(
                    ST_Distance(
                        p.location,
                        ST_SetSRID(ST_MakePoint(%(lng)s, %(lat)s), 4326)::geography
                    )::numeric / 1000.0, 2
                ) AS distance_km,
                ROUND(
                    COALESCE(
                        pp.net_price,
                        td.list_price_mrp * (1 - (p.base_discount_pct / 100.0))
                    ), 2
                ) AS effective_price,
                ROUND(
                    COALESCE(
                        pp.unit_price,
                        (td.list_price_mrp * (1 - (p.base_discount_pct / 100.0))) / NULLIF(td.pack_size, 0)
                    ), 4
                ) AS effective_unit_price,
                td.list_price_mrp,
                COALESCE(pp.stock_status, 'CONFIRM_VIA_CALL') AS stock_status,
                CASE
                    WHEN pp.id IS NOT NULL THEN pp.data_source
                    ELSE 'ESTIMATED_STORE_DISCOUNT'
                END AS price_source,
                CASE
                    WHEN pp.id IS NOT NULL AND pp.data_source = 'CROWDSOURCED'
                        THEN pp.verified_at < NOW() - INTERVAL '14 days'
                    WHEN pp.id IS NOT NULL AND pp.data_source = 'MERCHANT_PORTAL'
                        THEN pp.verified_at < NOW() - INTERVAL '7 days'
                    ELSE FALSE
                END AS is_stale,
                COALESCE(pp.verified_at, p.created_at) AS last_verified_at
            FROM pharmacies p
            CROSS JOIN target_drug td
            LEFT JOIN pharmacy_prices pp
                ON pp.pharmacy_id = p.id
               AND pp.drug_id = td.id
            WHERE
                ST_DWithin(
                    p.location,
                    ST_SetSRID(ST_MakePoint(%(lng)s, %(lat)s), 4326)::geography,
                    %(radius_m)s
                )
                AND p.is_verified = TRUE
                AND COALESCE(pp.stock_status, 'UNKNOWN') <> 'OUT_OF_STOCK'
                AND (p.is_partner = TRUE OR pp.id IS NOT NULL)
        )
        SELECT
            pharmacy_id, pharmacy_name, phone, address_line, lat, lng,
            is_partner, is_verified, distance_km, effective_price, effective_unit_price,
            ROUND(((list_price_mrp - effective_price) / NULLIF(list_price_mrp, 0)) * 100.0, 1) AS savings_pct,
            stock_status, price_source, is_stale, last_verified_at
        FROM computed
        ORDER BY {order_clause}
        LIMIT 25;
    """

    async with pool.connection() as conn:
        drug = await (await conn.execute(drug_sql, {"drug_id": drug_id})).fetchone()
        if not drug:
            raise HTTPException(status_code=404, detail="Drug not found.")

        quotes = await (
            await conn.execute(
                quotes_sql,
                {
                    "drug_id": drug_id,
                    "lat": lat,
                    "lng": lng,
                    "radius_m": radius_km * 1000.0,
                },
            )
        ).fetchall()

    return ComparisonResponse(
        drug=DrugSearchItem(**drug),
        radius_km=radius_km,
        result_count=len(quotes),
        quotes=[PharmacyPriceQuote(**q) for q in quotes],
    )


# =========================================================
# PHASE 2 ENDPOINTS: OCR MATCHING & 24-HOUR PRICE LOCKS
# =========================================================

@app.post("/api/v1/prescriptions/parse", response_model=PrescriptionResponse, status_code=status.HTTP_201_CREATED)
async def parse_prescription(request: Request):
    """
    Accepts either:
      - multipart/form-data with an uploaded prescription image (`file`) and/or `raw_text`
      - application/json matching PrescriptionParseRequest (`raw_text`)
    Extracts medicine lines via real OCR (Gemini Vision or Tesseract) and matches against drugs_master.
    """
    content_type = (request.headers.get("content-type") or "").lower()
    raw_text = ""
    patient_ref = "guest-patient"
    ocr_mode = "TEXT_PARSE"
    image_key: str | None = None

    if content_type.startswith("multipart/form-data"):
        form = await request.form()
        patient_ref = (str(form.get("patient_ref") or "guest-patient").strip()[:100]) or "guest-patient"
        typed_text = str(form.get("raw_text") or "").strip()
        upload = form.get("file")

        extracted_text = ""
        if upload is not None and hasattr(upload, "read"):
            file_bytes = await upload.read()
            if file_bytes:
                extracted_text, ocr_mode, image_key = await extract_text_from_image(file_bytes)

        combined_parts = [part for part in (extracted_text, typed_text) if part]
        raw_text = "\n".join(combined_parts).strip()
        if not raw_text:
            raise HTTPException(
                status_code=400,
                detail="Upload a prescription image (`file`) or provide prescription text (`raw_text`).",
            )
    else:
        try:
            body = await request.json()
            payload = PrescriptionParseRequest.model_validate(body)
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"Invalid request payload: {exc}")

        patient_ref = payload.patient_ref
        raw_text = (payload.raw_text or "").strip()
        if not raw_text:
            raise HTTPException(
                status_code=400,
                detail="Provide `raw_text` in JSON or upload an image via multipart/form-data.",
            )

    lines = [ln.strip() for ln in re.split(r"[\r\n,;]+", raw_text) if ln.strip()]
    match_sql = """
        SELECT
            dm.id,
            dm.brand_name,
            s.canonical_name AS salt_name,
            dm.strength,
            dm.release_type,
            dm.pack_size,
            dm.list_price_mrp,
            GREATEST(
                word_similarity(dm.brand_name, %(q)s),
                similarity(dm.brand_name, %(q)s),
                word_similarity(s.canonical_name, %(q)s),
                similarity(dm.brand_name || ' ' || dm.strength, %(q)s)
            ) AS score
        FROM drugs_master dm
        JOIN salts s ON s.id = dm.salt_id
        ORDER BY score DESC
        LIMIT 1;
    """

    parsed_items: list[dict] = []
    async with pool.connection() as conn:
        for line in lines[:15]:
            cleaned, qty = parse_line_quantity_and_query(line)
            match = await (await conn.execute(match_sql, {"q": cleaned})).fetchone()

            if match and float(match["score"]) >= 0.30:
                confidence = round(min(float(match["score"]), 1.0), 2)
                parsed_items.append(
                    {
                        "raw_line": line,
                        "quantity": qty,
                        "matched_drug_id": str(match["id"]),
                        "brand_name": match["brand_name"],
                        "salt_name": match["salt_name"],
                        "strength": match["strength"],
                        "release_type": match["release_type"],
                        "pack_size": float(match["pack_size"]),
                        "list_price_mrp": float(match["list_price_mrp"]),
                        "confidence": confidence,
                        "needs_review": confidence < 0.75,
                    }
                )
            else:
                parsed_items.append(
                    {
                        "raw_line": line,
                        "quantity": qty,
                        "matched_drug_id": None,
                        "brand_name": None,
                        "salt_name": None,
                        "strength": None,
                        "release_type": None,
                        "pack_size": None,
                        "list_price_mrp": None,
                        "confidence": 0.0,
                        "needs_review": True,
                    }
                )

        insert_sql = """
            INSERT INTO prescriptions (
                patient_ref, encrypted_image_key, raw_ocr_text, ocr_mode, ocr_status, parsed_items
            )
            VALUES (
                %(patient_ref)s, %(image_key)s, %(raw_text)s, %(ocr_mode)s, 'PARSED', %(parsed_items)s
            )
            RETURNING id, patient_ref, ocr_mode, ocr_status, raw_ocr_text, parsed_items, created_at, expires_at;
        """
        row = await (
            await conn.execute(
                insert_sql,
                {
                    "patient_ref": patient_ref,
                    "image_key": image_key,
                    "raw_text": raw_text,
                    "ocr_mode": ocr_mode,
                    "parsed_items": Jsonb(parsed_items),
                },
            )
        ).fetchone()
        await conn.commit()

    return row


@app.patch("/api/v1/prescriptions/{prescription_id}/confirm", response_model=PrescriptionResponse)
async def confirm_prescription(prescription_id: UUID, payload: PrescriptionConfirmRequest):
    drug_lookup_sql = """
        SELECT dm.id, dm.brand_name, s.canonical_name AS salt_name,
               dm.strength, dm.release_type, dm.pack_size, dm.list_price_mrp
        FROM drugs_master dm
        JOIN salts s ON s.id = dm.salt_id
        WHERE dm.id = %(drug_id)s;
    """
    confirmed_items: list[dict] = []

    async with pool.connection() as conn:
        for item in payload.confirmed_items:
            drug = await (await conn.execute(drug_lookup_sql, {"drug_id": item.drug_id})).fetchone()
            if not drug:
                raise HTTPException(status_code=404, detail=f"Drug ID {item.drug_id} not found.")
            confirmed_items.append(
                {
                    "raw_line": f"Confirmed: {drug['brand_name']} x{item.quantity}",
                    "quantity": item.quantity,
                    "matched_drug_id": str(drug["id"]),
                    "brand_name": drug["brand_name"],
                    "salt_name": drug["salt_name"],
                    "strength": drug["strength"],
                    "release_type": drug["release_type"],
                    "pack_size": float(drug["pack_size"]),
                    "list_price_mrp": float(drug["list_price_mrp"]),
                    "confidence": 1.0,
                    "needs_review": False,
                }
            )

        update_sql = """
            UPDATE prescriptions
            SET ocr_status = 'USER_CONFIRMED',
                parsed_items = %(parsed_items)s
            WHERE id = %(prescription_id)s
            RETURNING id, patient_ref, ocr_mode, ocr_status, raw_ocr_text, parsed_items, created_at, expires_at;
        """
        row = await (
            await conn.execute(
                update_sql,
                {"prescription_id": prescription_id, "parsed_items": Jsonb(confirmed_items)},
            )
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Prescription not found.")
        await conn.commit()

    return row


@app.post("/api/v1/vouchers", response_model=VoucherResponse, status_code=status.HTTP_201_CREATED)
async def create_price_lock_voucher(payload: VoucherCreateRequest):
    pharmacy_sql = """
        SELECT id, name, phone, address_line, is_verified, is_partner, base_discount_pct
        FROM pharmacies
        WHERE id = %(pharmacy_id)s;
    """
    item_price_sql = """
        SELECT
            dm.id AS drug_id,
            dm.brand_name,
            dm.strength,
            dm.release_type,
            dm.list_price_mrp,
            pp.net_price AS override_price,
            pp.stock_status,
            pp.data_source
        FROM drugs_master dm
        LEFT JOIN pharmacy_prices pp
          ON pp.drug_id = dm.id
         AND pp.pharmacy_id = %(pharmacy_id)s
        WHERE dm.id = %(drug_id)s;
    """

    async with pool.connection() as conn:
        pharmacy = await (await conn.execute(pharmacy_sql, {"pharmacy_id": payload.pharmacy_id})).fetchone()
        if not pharmacy:
            raise HTTPException(status_code=404, detail="Pharmacy not found.")
        if not pharmacy["is_verified"] or not pharmacy["is_partner"]:
            raise HTTPException(
                status_code=400,
                detail="24-hour price locks are only available for verified partner pharmacies.",
            )

        locked_items: list[dict] = []
        locked_total = Decimal("0.00")

        for req_item in payload.items:
            row = await (
                await conn.execute(
                    item_price_sql,
                    {"pharmacy_id": payload.pharmacy_id, "drug_id": req_item.drug_id},
                )
            ).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail=f"Drug ID {req_item.drug_id} not found.")
            if row["stock_status"] == "OUT_OF_STOCK":
                raise HTTPException(
                    status_code=409,
                    detail=f"{row['brand_name']} is currently marked OUT_OF_STOCK at {pharmacy['name']}.",
                )

            if row["override_price"] is not None:
                unit_pack_price = Decimal(row["override_price"]).quantize(Decimal("0.01"))
                price_source = row["data_source"]
            else:
                discount_factor = Decimal("1") - (Decimal(pharmacy["base_discount_pct"]) / Decimal("100"))
                unit_pack_price = (Decimal(row["list_price_mrp"]) * discount_factor).quantize(Decimal("0.01"))
                price_source = "ESTIMATED_STORE_DISCOUNT"

            line_total = (unit_pack_price * req_item.quantity).quantize(Decimal("0.01"))
            locked_total += line_total

            locked_items.append(
                {
                    "drug_id": str(row["drug_id"]),
                    "brand_name": row["brand_name"],
                    "strength": row["strength"],
                    "release_type": row["release_type"],
                    "quantity": req_item.quantity,
                    "unit_pack_price": float(unit_pack_price),
                    "line_total": float(line_total),
                    "price_source": price_source,
                }
            )

        voucher_code = generate_voucher_code()
        insert_sql = """
            INSERT INTO price_lock_vouchers (
                voucher_code, patient_ref, pharmacy_id, prescription_id, locked_items, locked_total, status
            )
            VALUES (
                %(voucher_code)s, %(patient_ref)s, %(pharmacy_id)s, %(prescription_id)s,
                %(locked_items)s, %(locked_total)s, 'ACTIVE'
            )
            RETURNING id, voucher_code, patient_ref, pharmacy_id, prescription_id,
                      locked_items, locked_total, status, created_at, expires_at, redeemed_at;
        """
        voucher = await (
            await conn.execute(
                insert_sql,
                {
                    "voucher_code": voucher_code,
                    "patient_ref": payload.patient_ref,
                    "pharmacy_id": payload.pharmacy_id,
                    "prescription_id": payload.prescription_id,
                    "locked_items": Jsonb(locked_items),
                    "locked_total": locked_total,
                },
            )
        ).fetchone()
        await conn.commit()

    return {
        **voucher,
        "pharmacy_name": pharmacy["name"],
        "pharmacy_phone": pharmacy["phone"],
        "pharmacy_address": pharmacy["address_line"],
    }


@app.get("/api/v1/vouchers/{voucher_code}", response_model=VoucherResponse)
async def get_voucher(voucher_code: str):
    code = voucher_code.strip().upper()
    sql = """
        SELECT
            v.id, v.voucher_code, v.patient_ref, v.pharmacy_id,
            p.name AS pharmacy_name, p.phone AS pharmacy_phone, p.address_line AS pharmacy_address,
            v.prescription_id, v.locked_items, v.locked_total, v.status,
            v.created_at, v.expires_at, v.redeemed_at
        FROM price_lock_vouchers v
        JOIN pharmacies p ON p.id = v.pharmacy_id
        WHERE v.voucher_code = %(code)s;
    """
    async with pool.connection() as conn:
        row = await (await conn.execute(sql, {"code": code})).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Voucher code not found.")

        if row["status"] == "ACTIVE" and row["expires_at"] < datetime.now(timezone.utc):
            await conn.execute(
                "UPDATE price_lock_vouchers SET status = 'EXPIRED' WHERE id = %(id)s;",
                {"id": row["id"]},
            )
            await conn.commit()
            row["status"] = "EXPIRED"

    return row


@app.post("/api/v1/vouchers/{voucher_code}/redeem", response_model=VoucherResponse)
async def redeem_voucher(voucher_code: str, user: dict = Depends(get_current_user)):
    code = voucher_code.strip().upper()
    async with pool.connection() as conn:
        check = await (
            await conn.execute(
                "SELECT id, pharmacy_id, status, expires_at FROM price_lock_vouchers WHERE voucher_code = %(code)s;",
                {"code": code},
            )
        ).fetchone()

        if not check:
            raise HTTPException(status_code=404, detail="Voucher code not found.")
        assert_pharmacy_access(user, check["pharmacy_id"])
        if check["status"] == "REDEEMED":
            raise HTTPException(status_code=409, detail="This voucher has already been redeemed.")
        if check["status"] == "EXPIRED" or check["expires_at"] < datetime.now(timezone.utc):
            await conn.execute(
                "UPDATE price_lock_vouchers SET status = 'EXPIRED' WHERE id = %(id)s;",
                {"id": check["id"]},
            )
            await conn.commit()
            raise HTTPException(status_code=410, detail="This voucher has expired (24-hour window elapsed).")

        redeem_sql = """
            UPDATE price_lock_vouchers v
            SET status = 'REDEEMED', redeemed_at = NOW()
            FROM pharmacies p
            WHERE v.pharmacy_id = p.id
              AND v.voucher_code = %(code)s
              AND v.status = 'ACTIVE'
              AND v.expires_at > NOW()
            RETURNING
                v.id, v.voucher_code, v.patient_ref, v.pharmacy_id,
                p.name AS pharmacy_name, p.phone AS pharmacy_phone, p.address_line AS pharmacy_address,
                v.prescription_id, v.locked_items, v.locked_total, v.status,
                v.created_at, v.expires_at, v.redeemed_at;
        """
        row = await (await conn.execute(redeem_sql, {"code": code})).fetchone()
        if not row:
            raise HTTPException(status_code=409, detail="Voucher could not be redeemed.")
        await conn.commit()

    return row


# =========================================================
# PHASE 3 ENDPOINT: MULTI-DRUG BASKET OPTIMIZER
# =========================================================

@app.post("/api/v1/baskets/optimize", response_model=BasketOptimizeResponse)
async def optimize_multi_drug_basket(payload: BasketOptimizeRequest):
    """
    Compares the lowest single-pharmacy bill against the optimal split-pharmacy
    combination across all requested or confirmed prescription drugs within radius_km.
    """
    qty_by_drug: dict[UUID, int] = {}

    async with pool.connection() as conn:
        if payload.items:
            for item in payload.items:
                qty_by_drug[item.drug_id] = min(20, qty_by_drug.get(item.drug_id, 0) + item.quantity)
        elif payload.prescription_id:
            rx = await (
                await conn.execute(
                    "SELECT parsed_items FROM prescriptions WHERE id = %(rx_id)s;",
                    {"rx_id": payload.prescription_id},
                )
            ).fetchone()
            if not rx:
                raise HTTPException(status_code=404, detail="Prescription not found.")
            for p_item in rx["parsed_items"] or []:
                if p_item.get("matched_drug_id"):
                    d_uuid = UUID(str(p_item["matched_drug_id"]))
                    qty_by_drug[d_uuid] = min(20, qty_by_drug.get(d_uuid, 0) + int(p_item.get("quantity", 1)))

        if not qty_by_drug:
            raise HTTPException(
                status_code=400,
                detail="Provide at least one medicine item or a prescription_id with matched drugs.",
            )

        drug_ids = list(qty_by_drug.keys())

        # Verify all requested drugs exist and calculate baseline total MRP
        drugs_rows = await (
            await conn.execute(
                """
                SELECT id, brand_name, strength, release_type, list_price_mrp
                FROM drugs_master
                WHERE id = ANY(%(drug_ids)s::uuid[]);
                """,
                {"drug_ids": drug_ids},
            )
        ).fetchall()

        drugs_map = {r["id"]: r for r in drugs_rows}
        missing_ids = [d for d in drug_ids if d not in drugs_map]
        if missing_ids:
            raise HTTPException(status_code=404, detail=f"Unknown drug_id(s): {[str(x) for x in missing_ids]}")

        total_mrp = sum(
            (Decimal(drugs_map[d]["list_price_mrp"]) * qty_by_drug[d] for d in drug_ids),
            Decimal("0.00"),
        ).quantize(Decimal("0.01"))

        # Single geospatial matrix query: all valid (pharmacy, drug) quotes in radius
        matrix_sql = """
            WITH nearby_pharmacies AS (
                SELECT
                    p.id,
                    p.name,
                    p.phone,
                    p.address_line,
                    ST_Y(p.location::geometry) AS lat,
                    ST_X(p.location::geometry) AS lng,
                    p.is_partner,
                    p.base_discount_pct,
                    ROUND(
                        ST_Distance(
                            p.location,
                            ST_SetSRID(ST_MakePoint(%(lng)s, %(lat)s), 4326)::geography
                        )::numeric / 1000.0, 2
                    ) AS distance_km
                FROM pharmacies p
                WHERE
                    ST_DWithin(
                        p.location,
                        ST_SetSRID(ST_MakePoint(%(lng)s, %(lat)s), 4326)::geography,
                        %(radius_m)s
                    )
                    AND p.is_verified = TRUE
            )
            SELECT
                np.id AS pharmacy_id,
                np.name AS pharmacy_name,
                np.phone,
                np.address_line,
                np.lat,
                np.lng,
                np.is_partner,
                np.distance_km,
                dm.id AS drug_id,
                dm.brand_name,
                dm.strength,
                dm.release_type,
                dm.list_price_mrp,
                ROUND(
                    COALESCE(
                        pp.net_price,
                        dm.list_price_mrp * (1 - (np.base_discount_pct / 100.0))
                    ), 2
                ) AS effective_pack_price,
                COALESCE(pp.stock_status, 'CONFIRM_VIA_CALL') AS stock_status,
                CASE
                    WHEN pp.id IS NOT NULL THEN pp.data_source
                    ELSE 'ESTIMATED_STORE_DISCOUNT'
                END AS price_source
            FROM nearby_pharmacies np
            CROSS JOIN drugs_master dm
            LEFT JOIN pharmacy_prices pp
                ON pp.pharmacy_id = np.id
               AND pp.drug_id = dm.id
            WHERE
                dm.id = ANY(%(drug_ids)s::uuid[])
                AND COALESCE(pp.stock_status, 'UNKNOWN') <> 'OUT_OF_STOCK'
                AND (np.is_partner = TRUE OR pp.id IS NOT NULL);
        """

        matrix_rows = await (
            await conn.execute(
                matrix_sql,
                {
                    "drug_ids": drug_ids,
                    "lat": payload.lat,
                    "lng": payload.lng,
                    "radius_m": payload.radius_km * 1000.0,
                },
            )
        ).fetchall()

        pharmacy_meta: dict[UUID, dict] = {}
        quotes_by_pharmacy: dict[UUID, dict[UUID, BasketLineQuote]] = defaultdict(dict)
        quotes_by_drug: dict[UUID, list[tuple[dict, BasketLineQuote]]] = defaultdict(list)

        for r in matrix_rows:
            pid = r["pharmacy_id"]
            did = r["drug_id"]
            qty = qty_by_drug[did]
            eff_pack = Decimal(r["effective_pack_price"]).quantize(Decimal("0.01"))
            line_total = (eff_pack * qty).quantize(Decimal("0.01"))

            if pid not in pharmacy_meta:
                pharmacy_meta[pid] = {
                    "pharmacy_id": pid,
                    "pharmacy_name": r["pharmacy_name"],
                    "phone": r["phone"],
                    "address_line": r["address_line"],
                    "lat": r["lat"],
                    "lng": r["lng"],
                    "is_partner": r["is_partner"],
                    "distance_km": Decimal(r["distance_km"]).quantize(Decimal("0.01")),
                }

            line_quote = BasketLineQuote(
                drug_id=did,
                brand_name=r["brand_name"],
                strength=r["strength"],
                release_type=r["release_type"],
                quantity=qty,
                mrp_pack_price=Decimal(r["list_price_mrp"]).quantize(Decimal("0.01")),
                effective_pack_price=eff_pack,
                line_total=line_total,
                stock_status=r["stock_status"],
                price_source=r["price_source"],
            )
            quotes_by_pharmacy[pid][did] = line_quote
            quotes_by_drug[did].append((pharmacy_meta[pid], line_quote))

        unavailable_drug_ids = [d for d in drug_ids if d not in quotes_by_drug]

        # 1. Single-Store Options (pharmacies covering 100% of requested drugs)
        all_single_stores: list[SingleStoreBasketOption] = []
        if not unavailable_drug_ids:
            for pid, items_dict in quotes_by_pharmacy.items():
                if len(items_dict) == len(drug_ids):
                    ordered_items = [items_dict[d] for d in drug_ids]
                    store_total = sum((i.line_total for i in ordered_items), Decimal("0.00")).quantize(Decimal("0.01"))
                    savings = (total_mrp - store_total).quantize(Decimal("0.01"))
                    savings_pct = (
                        ((savings / total_mrp) * Decimal("100")).quantize(Decimal("0.1"))
                        if total_mrp > 0
                        else Decimal("0.0")
                    )
                    meta = pharmacy_meta[pid]
                    all_single_stores.append(
                        SingleStoreBasketOption(
                            **meta,
                            total_price=store_total,
                            savings_vs_mrp=savings,
                            savings_pct=savings_pct,
                            items=ordered_items,
                        )
                    )
            all_single_stores.sort(key=lambda s: (s.total_price, s.distance_km))

        best_single = all_single_stores[0] if all_single_stores else None

        # 2. Optimal Split-Pharmacy Plan (cheapest store per medicine, grouped by pharmacy)
        split_plan: SplitBasketPlan | None = None
        if not unavailable_drug_ids:
            grouped_stops: dict[UUID, list[BasketLineQuote]] = defaultdict(list)
            for d in drug_ids:
                candidates = quotes_by_drug[d]
                # Lowest line_total, tie-break by shortest distance and partner status
                best_meta, best_line = min(
                    candidates,
                    key=lambda pair: (pair[1].line_total, pair[0]["distance_km"], not pair[0]["is_partner"]),
                )
                grouped_stops[best_meta["pharmacy_id"]].append(best_line)

            stops: list[SplitPharmacyStop] = []
            for pid, stop_items in grouped_stops.items():
                subtotal = sum((i.line_total for i in stop_items), Decimal("0.00")).quantize(Decimal("0.01"))
                stops.append(
                    SplitPharmacyStop(
                        **pharmacy_meta[pid],
                        stop_subtotal=subtotal,
                        items=stop_items,
                    )
                )
            stops.sort(key=lambda st: (st.distance_km, st.stop_subtotal))

            split_total = sum((st.stop_subtotal for st in stops), Decimal("0.00")).quantize(Decimal("0.01"))
            split_savings_mrp = (total_mrp - split_total).quantize(Decimal("0.01"))
            split_savings_pct = (
                ((split_savings_mrp / total_mrp) * Decimal("100")).quantize(Decimal("0.1"))
                if total_mrp > 0
                else Decimal("0.0")
            )
            extra_vs_single = (
                (best_single.total_price - split_total).quantize(Decimal("0.01"))
                if best_single
                else Decimal("0.00")
            )
            split_plan = SplitBasketPlan(
                store_count=len(stops),
                total_price=split_total,
                savings_vs_mrp=split_savings_mrp,
                savings_pct=split_savings_pct,
                extra_savings_vs_single=extra_vs_single,
                stops=stops,
            )

        # 3. Decision Recommendation
        if unavailable_drug_ids or split_plan is None:
            recommendation: Literal["SINGLE_STORE", "SPLIT_PHARMACY", "SPLIT_ONLY", "UNAVAILABLE"] = "UNAVAILABLE"
            reason = f"{len(unavailable_drug_ids)} medicine(s) have no verified local quotes within {payload.radius_km} km."
        elif best_single is None:
            recommendation = "SPLIT_ONLY"
            reason = f"No single pharmacy stocks every item; splitting across {split_plan.store_count} nearby stores fulfills the full prescription."
        elif split_plan.store_count <= 1 or split_plan.extra_savings_vs_single <= 0:
            recommendation = "SINGLE_STORE"
            reason = f"{best_single.pharmacy_name} offers the lowest combined bill (₹{best_single.total_price}) in a single trip."
        elif split_plan.extra_savings_vs_single >= payload.min_split_savings:
            recommendation = "SPLIT_PHARMACY"
            reason = (
                f"Splitting across {split_plan.store_count} nearby pharmacies saves an extra "
                f"₹{split_plan.extra_savings_vs_single} over the cheapest single store "
                f"(₹{split_plan.total_price} vs ₹{best_single.total_price})."
            )
        else:
            recommendation = "SINGLE_STORE"
            reason = (
                f"Splitting saves only ₹{split_plan.extra_savings_vs_single} (below your ₹{payload.min_split_savings} threshold). "
                f"Buy everything in one stop at {best_single.pharmacy_name} for ₹{best_single.total_price}."
            )

        # 4. Log anonymized local demand for Phase 3 B2B analytics (fail-safe if table absent)
        try:
            await conn.execute(
                """
                INSERT INTO local_demand_logs (
                    drug_ids, item_count, search_location, radius_km,
                    best_single_total, best_split_total, recommendation
                )
                VALUES (
                    %(drug_ids)s::uuid[], %(item_count)s,
                    ST_SetSRID(ST_MakePoint(%(lng)s, %(lat)s), 4326)::geography,
                    %(radius_km)s, %(best_single_total)s, %(best_split_total)s, %(recommendation)s
                );
                """,
                {
                    "drug_ids": drug_ids,
                    "item_count": len(drug_ids),
                    "lng": payload.lng,
                    "lat": payload.lat,
                    "radius_km": payload.radius_km,
                    "best_single_total": best_single.total_price if best_single else None,
                    "best_split_total": split_plan.total_price if split_plan else None,
                    "recommendation": recommendation,
                },
            )
            await conn.commit()
        except Exception:
            await conn.rollback()

    return BasketOptimizeResponse(
        prescription_id=payload.prescription_id,
        radius_km=payload.radius_km,
        requested_item_count=len(drug_ids),
        total_mrp=total_mrp,
        unavailable_drug_ids=unavailable_drug_ids,
        recommendation=recommendation,
        recommendation_reason=reason,
        best_single_store=best_single,
        all_single_stores=all_single_stores,
        split_plan=split_plan,
    )


@app.get("/health")
async def health_check():
    return {"status": "ok", "service": "DawaDekho"}


@app.get("/", include_in_schema=False)
async def serve_frontend():
    return FileResponse(FRONTEND_FILE)


# =========================================================
# PHASE 3 AI/ML GROUNDED MATCHING + PRICING & BASKET SUMMARY
# =========================================================
from pydantic import BaseModel as _BaseModel, Field as _Field
from app.ai_assistant import (
    ExtractedMedicine,
    apply_dosage_strip_math,
    is_gemini_configured,
    parse_prescription_text,
    score_medicine_match,
)


class AiMatchRequest(_BaseModel):
    text: str = _Field(..., min_length=2, max_length=4000)
    limit_per_item: int = _Field(default=3, ge=1, le=10)
    language: str = _Field(default="en", pattern="^(en|hi)$")
    lat: float | None = _Field(default=None, ge=-90, le=90)
    lng: float | None = _Field(default=None, ge=-180, le=180)
    radius_km: float = _Field(default=15.0, gt=0, le=100)
    sort_by: Literal["price", "distance"] = _Field(default="price")


_SYMPTOM_HINTS = (
    "fever", "bukhar", "headache", "sar dard", "cough", "khansi",
    "cold", "jukam", "pain", "dard", "vomit", "ulti", "acidity",
    "?????", "??? ????", "?????", "?????", "????",
)


def _looks_like_symptom_only(raw_text: str) -> bool:
    low = raw_text.lower()
    return any(w in low for w in _SYMPTOM_HINTS)


def _fallback_extract_lines(raw_text: str) -> list[ExtractedMedicine]:
    chunks = []
    for line in raw_text.replace(",", "\n").splitlines():
        cleaned = " ".join(line.strip().lstrip("-*0123456789. ").split())
        if len(cleaned) >= 2:
            chunks.append(ExtractedMedicine(medicine_query=cleaned, strength=None, quantity=1))
    return chunks[:10]


@app.post("/api/v1/ai/match-items")
async def ai_match_items(payload: AiMatchRequest):
    ai_used = False
    fallback_used = False
    intent = "medicine_list"
    summary = ""
    reply_text = ""

    if is_gemini_configured():
        try:
            parsed = await parse_prescription_text(payload.text, language=payload.language)
            intent = parsed.intent
            extracted = parsed.items if intent == "medicine_list" else []
            if intent == "medicine_list" and not extracted:
                extracted = _fallback_extract_lines(payload.text)
            summary = parsed.summary
            reply_text = parsed.reply_in_user_language
            ai_used = True
        except Exception as exc:
            fallback_used = True
            if _looks_like_symptom_only(payload.text):
                intent = "symptom_query"
                extracted = []
            else:
                extracted = _fallback_extract_lines(payload.text)
            summary = f"Fallback parser used ({exc})"
    else:
        fallback_used = True
        if _looks_like_symptom_only(payload.text):
            intent = "symptom_query"
            extracted = []
        else:
            extracted = _fallback_extract_lines(payload.text)
        summary = "GEMINI_API_KEY not set; used local text splitter."

    if intent == "symptom_query":
        if not reply_text:
            reply_text = (
                "हम लक्षणों के आधार पर सीधे दवा नहीं सुझाते। कृपया डॉक्टर या नीचे दी गई नज़दीकी सत्यापित फ़ार्मेसी के फ़ार्मासिस्ट से सलाह लें।"
                if payload.language == "hi"
                else "We do not prescribe medicines from symptoms alone. Please consult a doctor or speak with a pharmacist at one of the verified pharmacies below."
            )
        nearby_sql = """
            SELECT id, name, phone, address_line, is_partner, base_discount_pct
            FROM pharmacies
            WHERE is_verified = TRUE
            ORDER BY is_partner DESC, name ASC
            LIMIT 5;
        """
        async with pool.connection() as conn:
            prows = await (await conn.execute(nearby_sql)).fetchall()
        nearby = [
            {
                "pharmacy_id": str(r["id"]),
                "pharmacy_name": r["name"],
                "pharmacy_phone": r["phone"],
                "pharmacy_address": r["address_line"],
                "base_discount_pct": float(r["base_discount_pct"] or 0),
            }
            for r in prows
        ]
        return {
            "intent": "symptom_query",
            "ai_used": ai_used,
            "fallback_used": fallback_used,
            "summary": summary,
            "reply_in_user_language": reply_text,
            "items": [],
            "basket_summary": None,
            "nearby_pharmacies": nearby,
        }

    catalog_sql = """
        SELECT
            dm.id,
            dm.brand_name,
            s.canonical_name AS salt_name,
            dm.manufacturer,
            dm.dosage_form,
            dm.strength,
            dm.release_type,
            dm.pack_size,
            dm.unit_type,
            dm.list_price_mrp,
            dm.is_generic
        FROM drugs_master dm
        JOIN salts s ON s.id = dm.salt_id;
    """

    async with pool.connection() as conn:
        catalog_rows = await (await conn.execute(catalog_sql)).fetchall()

        matched_items = []
        matched_drug_ids = set()

        for item in extracted:
            scored = []
            for row in catalog_rows:
                r = dict(row)
                score = score_medicine_match(
                    item.medicine_query,
                    str(r.get("brand_name") or ""),
                    str(r.get("salt_name") or ""),
                )
                if score >= 0.35:
                    scored.append((score, r))

            scored.sort(key=lambda pair: pair[0], reverse=True)
            top = scored[: payload.limit_per_item]
            for _, r in top:
                matched_drug_ids.add(r["id"])

            matched_items.append((item, top))

        quotes_by_drug: dict[str, list[dict]] = {}
        if matched_drug_ids:
            geo_filter = ""
            params: dict = {"drug_ids": list(matched_drug_ids)}
            distance_expr = "NULL::numeric AS distance_km"
            order_expr = "net_price ASC"
            if payload.lat is not None and payload.lng is not None:
                geo_filter = """
                    AND ST_DWithin(
                        p.location,
                        ST_SetSRID(ST_MakePoint(%(lng)s, %(lat)s), 4326)::geography,
                        %(radius_m)s
                    )
                """
                distance_expr = """
                    ROUND(
                        ST_Distance(
                            p.location,
                            ST_SetSRID(ST_MakePoint(%(lng)s, %(lat)s), 4326)::geography
                        )::numeric / 1000.0, 2
                    ) AS distance_km
                """
                order_expr = (
                    "distance_km ASC NULLS LAST, net_price ASC"
                    if payload.sort_by == "distance"
                    else "net_price ASC, distance_km ASC NULLS LAST"
                )
                params["lat"] = payload.lat
                params["lng"] = payload.lng
                params["radius_m"] = payload.radius_km * 1000.0

            quotes_sql = f"""
                SELECT
                    dm.id AS drug_id,
                    dm.list_price_mrp,
                    p.id AS pharmacy_id,
                    p.name AS pharmacy_name,
                    p.phone AS pharmacy_phone,
                    p.address_line AS pharmacy_address,
                    ST_Y(p.location::geometry) AS lat,
                    ST_X(p.location::geometry) AS lng,
                    {distance_expr},
                    ROUND(
                        COALESCE(
                            pp.net_price,
                            dm.list_price_mrp * (1.0 - COALESCE(p.base_discount_pct, 0) / 100.0)
                        )::numeric,
                        2
                    ) AS effective_price,
                    COALESCE(pp.stock_status, 'IN_STOCK') AS stock_status,
                    COALESCE(pp.data_source, 'PARTNER_DISCOUNT') AS data_source
                FROM pharmacies p
                CROSS JOIN drugs_master dm
                LEFT JOIN pharmacy_prices pp
                    ON pp.pharmacy_id = p.id
                   AND pp.drug_id = dm.id
                WHERE
                    dm.id = ANY(%(drug_ids)s::uuid[])
                    AND p.is_verified = TRUE
                    AND COALESCE(pp.stock_status, 'UNKNOWN') <> 'OUT_OF_STOCK'
                    AND (p.is_partner = TRUE OR pp.id IS NOT NULL)
                    {geo_filter}
                ORDER BY dm.id, effective_price ASC;
            """
            quote_rows = await (await conn.execute(quotes_sql, params)).fetchall()
            for qr in quote_rows:
                d_id = str(qr["drug_id"])
                mrp = float(qr["list_price_mrp"])
                price = float(qr["effective_price"])
                savings = round(max(0.0, mrp - price), 2)
                savings_pct = round((savings / mrp * 100.0), 1) if mrp > 0 else 0.0
                quotes_by_drug.setdefault(d_id, []).append({
                    "pharmacy_id": str(qr["pharmacy_id"]),
                    "pharmacy_name": qr["pharmacy_name"],
                    "pharmacy_phone": qr["pharmacy_phone"],
                    "pharmacy_address": qr["pharmacy_address"],
                    "net_price": price,
                    "mrp": mrp,
                    "savings_amount": savings,
                    "savings_pct": savings_pct,
                    "stock_status": qr["stock_status"],
                    "distance_km": float(qr["distance_km"]) if qr.get("distance_km") is not None else None,
                    "lat": float(qr["lat"]) if qr.get("lat") is not None else None,
                    "lng": float(qr["lng"]) if qr.get("lng") is not None else None,
                    "data_source": qr["data_source"],
                })

    results = []
    primary_selections = []

    for item, top in matched_items:
        formatted_matches = []
        for score, r in top:
            d_id = str(r["id"])
            quotes = quotes_by_drug.get(d_id, [])
            formatted_matches.append({
                "match_score": score,
                "drug": r,
                "best_price": quotes[0]["net_price"] if quotes else None,
                "pharmacy_quotes": quotes[:3],
            })

        if formatted_matches:
            top_drug = formatted_matches[0]["drug"]
            apply_dosage_strip_math(
                item,
                pack_size=top_drug.get("pack_size"),
                unit_type=top_drug.get("unit_type"),
            )
            primary_selections.append((item, formatted_matches[0]))

        results.append({
            "extracted": item.model_dump(),
            "matches": formatted_matches,
        })

    mrp_total = 0.0
    split_total = 0.0
    split_items = []
    split_pharmacies = set()
    pharmacy_coverage: dict[str, dict] = {}

    for item, primary in primary_selections:
        drug = primary["drug"]
        d_id = str(drug["id"])
        qty = item.quantity
        mrp_total += float(drug["list_price_mrp"]) * qty
        quotes = quotes_by_drug.get(d_id, [])

        if quotes:
            cheapest = quotes[0]
            line_total = round(cheapest["net_price"] * qty, 2)
            split_total += line_total
            split_pharmacies.add(cheapest["pharmacy_id"])
            split_items.append({
                "drug_id": d_id,
                "brand_name": drug["brand_name"],
                "quantity": qty,
                "pharmacy_id": cheapest["pharmacy_id"],
                "pharmacy_name": cheapest["pharmacy_name"],
                "unit_pack_price": cheapest["net_price"],
                "line_total": line_total,
            })

            for q in quotes:
                pid = q["pharmacy_id"]
                entry = pharmacy_coverage.setdefault(
                    pid,
                    {
                        "pharmacy_id": pid,
                        "pharmacy_name": q["pharmacy_name"],
                        "covered_count": 0,
                        "total_price": 0.0,
                    },
                )
                entry["covered_count"] += 1
                entry["total_price"] = round(entry["total_price"] + q["net_price"] * qty, 2)

    full_single_options = [
        p for p in pharmacy_coverage.values()
        if p["covered_count"] == len(primary_selections) and len(primary_selections) > 0
    ]
    full_single_options.sort(key=lambda p: p["total_price"])
    best_single = full_single_options[0] if full_single_options else None

    mrp_total = round(mrp_total, 2)
    split_total = round(split_total, 2)

    if best_single:
        best_single["savings_vs_mrp"] = round(max(0.0, mrp_total - best_single["total_price"]), 2)

    basket_summary = {
        "matched_item_count": len(primary_selections),
        "mrp_total": mrp_total,
        "best_single_pharmacy": best_single,
        "best_split_basket": {
            "total_price": split_total,
            "savings_vs_mrp": round(max(0.0, mrp_total - split_total), 2),
            "pharmacy_count": len(split_pharmacies),
            "items": split_items,
        } if split_items else None,
        "split_savings_vs_single": (
            round(max(0.0, best_single["total_price"] - split_total), 2)
            if best_single and len(primary_selections) >= 2
            else 0.0
        ),
    }

    return {
        "intent": "medicine_list",
        "ai_used": ai_used,
        "fallback_used": fallback_used,
        "summary": summary,
        "reply_in_user_language": reply_text,
        "items": results,
        "basket_summary": basket_summary,
        "nearby_pharmacies": [],
    }
