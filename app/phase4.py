import time
from collections import defaultdict, deque
from decimal import Decimal
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from psycopg.errors import UniqueViolation
from pydantic import BaseModel, Field
from starlette.middleware.base import BaseHTTPMiddleware

from app.auth import (
    assert_pharmacy_access,
    create_access_token,
    get_current_user,
    hash_password,
    require_admin,
    verify_password,
)
from app.schemas import PriceUpsertRequest

router = APIRouter(tags=["Phase 4 — Auth, Bulk Sync & B2B Analytics"])

DEFAULT_DEMO_USERS = [
    ("admin@rxprice.local", "admin123", "ADMIN", None),
    ("arogya@rxprice.local", "merchant123", "MERCHANT", "30000000-0000-0000-0000-000000000001"),
    ("balaji@rxprice.local", "merchant123", "MERCHANT", "30000000-0000-0000-0000-000000000002"),
]


class RegisterRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=255)
    password: str = Field(..., min_length=6, max_length=128)
    pharmacy_id: Optional[UUID] = None


class LoginRequest(BaseModel):
    email: str
    password: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    role: str
    email: str
    pharmacy_id: Optional[UUID] = None


class BulkPriceUpsertRequest(BaseModel):
    items: list[PriceUpsertRequest] = Field(..., min_length=1, max_length=500)


class DemandDrugStat(BaseModel):
    drug_id: UUID
    brand_name: str
    salt_name: str
    strength: str
    demand_count: int
    current_override_price: Optional[Decimal] = None
    store_stock_status: str


class DemandAnalyticsResponse(BaseModel):
    pharmacy_id: UUID
    pharmacy_name: str
    radius_km: float
    window_days: int
    total_basket_searches: int
    split_recommended_searches: int
    split_share_pct: Decimal
    top_demanded_drugs: list[DemandDrugStat]


async def seed_demo_users(pool) -> None:
    """Idempotently seeds local admin and pilot merchant accounts if users table exists."""
    sql = """
        INSERT INTO users (email, password_hash, role, pharmacy_id)
        VALUES (%(email)s, %(password_hash)s, %(role)s, %(pharmacy_id)s)
        ON CONFLICT (email) DO NOTHING;
    """
    try:
        async with pool.connection() as conn:
            for email, raw_pw, role, pid in DEFAULT_DEMO_USERS:
                await conn.execute(
                    sql,
                    {
                        "email": email,
                        "password_hash": hash_password(raw_pw),
                        "role": role,
                        "pharmacy_id": pid,
                    },
                )
            await conn.commit()
    except Exception:
        pass


class SlidingWindowRateLimiter(BaseHTTPMiddleware):
    """Per-IP sliding window rate limiter for public discovery endpoints."""

    def __init__(self, app, max_requests: int = 120, window_seconds: int = 60):
        super().__init__(app)
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.hits: dict[str, deque[float]] = defaultdict(deque)
        self.guarded_prefixes = ("/api/v1/drugs/", "/api/v1/prices/")

    async def dispatch(self, request: Request, call_next):
        if not request.url.path.startswith(self.guarded_prefixes):
            return await call_next(request)

        client_ip = request.client.host if request.client else "unknown"
        now = time.monotonic()
        bucket = self.hits[client_ip]
        while bucket and (now - bucket[0]) > self.window_seconds:
            bucket.popleft()

        if len(bucket) >= self.max_requests:
            return JSONResponse(
                status_code=429,
                content={"detail": "Rate limit exceeded. Please retry shortly."},
                headers={"X-RateLimit-Limit": str(self.max_requests), "X-RateLimit-Remaining": "0"},
            )

        bucket.append(now)
        remaining = max(0, self.max_requests - len(bucket))
        response = await call_next(request)
        response.headers["X-RateLimit-Limit"] = str(self.max_requests)
        response.headers["X-RateLimit-Remaining"] = str(remaining)
        return response


@router.post("/api/v1/auth/register", response_model=TokenResponse, status_code=status.HTTP_201_CREATED)
async def register_merchant(request: Request, payload: RegisterRequest):
    email = payload.email.strip().lower()
    sql = """
        INSERT INTO users (email, password_hash, role, pharmacy_id)
        VALUES (%(email)s, %(password_hash)s, 'MERCHANT', %(pharmacy_id)s)
        RETURNING id, email, role, pharmacy_id;
    """
    try:
        async with request.app.state.pool.connection() as conn:
            row = await (
                await conn.execute(
                    sql,
                    {
                        "email": email,
                        "password_hash": hash_password(payload.password),
                        "pharmacy_id": payload.pharmacy_id,
                    },
                )
            ).fetchone()
            await conn.commit()
    except UniqueViolation:
        raise HTTPException(status_code=409, detail="An account with this email already exists.")

    token, ttl = create_access_token(
        str(row["id"]), row["email"], row["role"], str(row["pharmacy_id"]) if row["pharmacy_id"] else None
    )
    return TokenResponse(
        access_token=token,
        expires_in=ttl,
        role=row["role"],
        email=row["email"],
        pharmacy_id=row["pharmacy_id"],
    )


@router.post("/api/v1/auth/login", response_model=TokenResponse)
async def login(request: Request, payload: LoginRequest):
    email = payload.email.strip().lower()
    async with request.app.state.pool.connection() as conn:
        user = await (
            await conn.execute(
                "SELECT id, email, password_hash, role, pharmacy_id FROM users WHERE email = %(email)s;",
                {"email": email},
            )
        ).fetchone()

    if not user or not verify_password(payload.password, user["password_hash"]):
        raise HTTPException(status_code=401, detail="Invalid email or password.")

    token, ttl = create_access_token(
        str(user["id"]), user["email"], user["role"], str(user["pharmacy_id"]) if user["pharmacy_id"] else None
    )
    return TokenResponse(
        access_token=token,
        expires_in=ttl,
        role=user["role"],
        email=user["email"],
        pharmacy_id=user["pharmacy_id"],
    )


@router.get("/api/v1/auth/me")
async def auth_me(user: dict = Depends(get_current_user)):
    return {
        "user_id": user["sub"],
        "email": user["email"],
        "role": user["role"],
        "pharmacy_id": user.get("pharmacy_id"),
    }


@router.post("/api/v1/pharmacies/{pharmacy_id}/prices/bulk")
async def bulk_upsert_pharmacy_prices(
    request: Request,
    pharmacy_id: UUID,
    payload: BulkPriceUpsertRequest,
    user: dict = Depends(get_current_user),
):
    assert_pharmacy_access(user, pharmacy_id)

    sql = """
        INSERT INTO pharmacy_prices (
            pharmacy_id, drug_id, net_price, pack_size_ref, stock_status, data_source, verified_at
        )
        SELECT
            %(pharmacy_id)s, dm.id, %(net_price)s, dm.pack_size,
            %(stock_status)s, %(data_source)s, NOW()
        FROM drugs_master dm
        WHERE dm.id = %(drug_id)s
          AND EXISTS (SELECT 1 FROM pharmacies p WHERE p.id = %(pharmacy_id)s)
        ON CONFLICT (pharmacy_id, drug_id)
        DO UPDATE SET
            net_price    = EXCLUDED.net_price,
            stock_status = EXCLUDED.stock_status,
            data_source  = EXCLUDED.data_source,
            verified_at  = NOW()
        RETURNING drug_id;
    """
    updated = 0
    skipped: list[str] = []

    async with request.app.state.pool.connection() as conn:
        for item in payload.items:
            row = await (
                await conn.execute(sql, {"pharmacy_id": pharmacy_id, **item.model_dump()})
            ).fetchone()
            if row:
                updated += 1
            else:
                skipped.append(str(item.drug_id))
        await conn.commit()

    return {"pharmacy_id": str(pharmacy_id), "updated_count": updated, "skipped_drug_ids": skipped}


@router.get("/api/v1/analytics/demand", response_model=DemandAnalyticsResponse)
async def get_local_demand_analytics(
    request: Request,
    pharmacy_id: UUID,
    radius_km: float = Query(5.0, ge=0.5, le=25.0),
    days: int = Query(30, ge=1, le=365),
    user: dict = Depends(get_current_user),
):
    assert_pharmacy_access(user, pharmacy_id)

    summary_sql = """
        WITH tp AS (
            SELECT id, name, location FROM pharmacies WHERE id = %(pharmacy_id)s
        ),
        nearby_logs AS (
            SELECT l.recommendation
            FROM local_demand_logs l
            CROSS JOIN tp
            WHERE ST_DWithin(l.search_location, tp.location, %(radius_m)s)
              AND l.created_at >= NOW() - MAKE_INTERVAL(days => %(days)s)
        )
        SELECT
            tp.name AS pharmacy_name,
            (SELECT COUNT(*)::int FROM nearby_logs) AS total_searches,
            (SELECT COUNT(*)::int FROM nearby_logs WHERE recommendation IN ('SPLIT_PHARMACY', 'SPLIT_ONLY')) AS split_searches
        FROM tp;
    """

    top_drugs_sql = """
        WITH tp AS (
            SELECT id, location FROM pharmacies WHERE id = %(pharmacy_id)s
        ),
        nearby_drugs AS (
            SELECT unnest(l.drug_ids) AS drug_id
            FROM local_demand_logs l
            CROSS JOIN tp
            WHERE ST_DWithin(l.search_location, tp.location, %(radius_m)s)
              AND l.created_at >= NOW() - MAKE_INTERVAL(days => %(days)s)
        )
        SELECT
            dm.id AS drug_id,
            dm.brand_name,
            s.canonical_name AS salt_name,
            dm.strength,
            COUNT(*)::int AS demand_count,
            pp.net_price AS current_override_price,
            COALESCE(pp.stock_status, 'NO_SKU_OVERRIDE') AS store_stock_status
        FROM nearby_drugs nd
        JOIN drugs_master dm ON dm.id = nd.drug_id
        JOIN salts s ON s.id = dm.salt_id
        LEFT JOIN pharmacy_prices pp
          ON pp.drug_id = dm.id AND pp.pharmacy_id = %(pharmacy_id)s
        GROUP BY dm.id, dm.brand_name, s.canonical_name, dm.strength, pp.net_price, pp.stock_status
        ORDER BY demand_count DESC, dm.brand_name ASC
        LIMIT 10;
    """

    params = {"pharmacy_id": pharmacy_id, "radius_m": radius_km * 1000.0, "days": days}
    async with request.app.state.pool.connection() as conn:
        summary = await (await conn.execute(summary_sql, params)).fetchone()
        if not summary:
            raise HTTPException(status_code=404, detail="Pharmacy not found.")
        drugs = await (await conn.execute(top_drugs_sql, params)).fetchall()

    total = summary["total_searches"]
    splits = summary["split_searches"]
    split_pct = (Decimal(splits) * Decimal("100") / Decimal(total)).quantize(Decimal("0.1")) if total else Decimal("0.0")

    return DemandAnalyticsResponse(
        pharmacy_id=pharmacy_id,
        pharmacy_name=summary["pharmacy_name"],
        radius_km=radius_km,
        window_days=days,
        total_basket_searches=total,
        split_recommended_searches=splits,
        split_share_pct=split_pct,
        top_demanded_drugs=[DemandDrugStat(**d) for d in drugs],
    )


@router.delete("/api/v1/admin/prescriptions/purge-expired")
async def purge_expired_prescriptions(request: Request, _admin: dict = Depends(require_admin)):
    """Deletes expired prescription records past their 30-day retention window."""
    async with request.app.state.pool.connection() as conn:
        cur = await conn.execute("DELETE FROM prescriptions WHERE expires_at < NOW();")
        deleted = cur.rowcount
        await conn.commit()
    return {"purged_prescriptions": deleted}