import re
import secrets
from datetime import datetime
from decimal import Decimal
from typing import Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, field_validator, model_validator

from app.auth import assert_pharmacy_access, get_current_user

router = APIRouter(tags=["Reserve & Order (Click-and-Collect / COD)"])

OrderStatus = Literal[
    "PLACED",
    "PHARMACIST_APPROVED",
    "READY_FOR_PICKUP",
    "OUT_FOR_DELIVERY",
    "COMPLETED",
    "REJECTED",
]

ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "PLACED": {"PHARMACIST_APPROVED", "REJECTED"},
    "PHARMACIST_APPROVED": {"READY_FOR_PICKUP", "OUT_FOR_DELIVERY", "COMPLETED", "REJECTED"},
    "READY_FOR_PICKUP": {"COMPLETED", "REJECTED"},
    "OUT_FOR_DELIVERY": {"COMPLETED", "REJECTED"},
    "COMPLETED": set(),
    "REJECTED": set(),
}


class OrderItemInput(BaseModel):
    drug_id: UUID
    quantity: int = Field(1, ge=1, le=50)


NAME_RE = re.compile(r"^[A-Za-z][A-Za-z\s.'-]{1,119}$")
INDIAN_MOBILE_RE = re.compile(r"^[6-9]\d{9}$")


class OrderCreateRequest(BaseModel):
    pharmacy_id: UUID
    prescription_id: Optional[UUID] = None
    patient_name: str = Field(..., min_length=2, max_length=120)
    patient_phone: str = Field(..., min_length=10, max_length=20)
    fulfillment_type: Literal["PICKUP", "DELIVERY"] = "PICKUP"
    delivery_address: Optional[str] = Field(None, max_length=500)
    items: list[OrderItemInput] = Field(..., min_length=1, max_length=25)

    @field_validator("patient_name")
    @classmethod
    def validate_patient_name(cls, v: str) -> str:
        cleaned = " ".join(v.strip().split())
        if not NAME_RE.match(cleaned):
            raise ValueError("Enter a valid patient name (letters, spaces, dots, or hyphens only; no numbers).")
        return cleaned

    @field_validator("patient_phone")
    @classmethod
    def validate_patient_phone(cls, v: str) -> str:
        digits = re.sub(r"[\s\-()]+", "", v.strip())
        if digits.startswith("+91"):
            digits = digits[3:]
        elif digits.startswith("91") and len(digits) == 12:
            digits = digits[2:]
        elif digits.startswith("0") and len(digits) == 11:
            digits = digits[1:]
        if not INDIAN_MOBILE_RE.match(digits):
            raise ValueError("Enter a valid 10-digit Indian mobile number starting with 6, 7, 8, or 9.")
        return digits

    @model_validator(mode="after")
    def validate_delivery_address(self):
        addr = " ".join((self.delivery_address or "").strip().split())
        if self.fulfillment_type == "DELIVERY":
            if len(addr) < 10 or not re.search(r"[A-Za-z]", addr):
                raise ValueError("Enter a complete delivery address (at least 10 characters with street/area details).")
            self.delivery_address = addr
        else:
            self.delivery_address = addr or None
        return self


class OrderStatusUpdateRequest(BaseModel):
    status: OrderStatus
    pharmacist_note: Optional[str] = Field(None, max_length=300)


class OrderItemDetail(BaseModel):
    drug_id: UUID
    brand_name: str
    strength: str
    quantity: int
    unit_mrp: Decimal
    unit_price: Decimal
    line_total: Decimal


class OrderResponse(BaseModel):
    id: UUID
    order_code: str
    pharmacy_id: UUID
    pharmacy_name: str
    pharmacy_phone: Optional[str] = None
    prescription_id: Optional[UUID] = None
    patient_name: str
    patient_phone: str
    fulfillment_type: str
    delivery_address: Optional[str] = None
    status: str
    pharmacist_note: Optional[str] = None
    total_mrp: Decimal
    total_payable: Decimal
    total_savings: Decimal
    created_at: datetime
    updated_at: datetime
    items: list[OrderItemDetail]


async def _fetch_order_items(conn, order_id: UUID) -> list[OrderItemDetail]:
    rows = await (
        await conn.execute(
            """
            SELECT oi.drug_id, dm.brand_name, dm.strength, oi.quantity,
                   oi.unit_mrp, oi.unit_price, oi.line_total
            FROM order_items oi
            JOIN drugs_master dm ON dm.id = oi.drug_id
            WHERE oi.order_id = %(order_id)s
            ORDER BY dm.brand_name ASC;
            """,
            {"order_id": order_id},
        )
    ).fetchall()
    return [OrderItemDetail(**r) for r in rows]


@router.post("/api/v1/orders", response_model=OrderResponse, status_code=status.HTTP_201_CREATED)
async def create_order(request: Request, payload: OrderCreateRequest):
    """Reserves medicines at a verified pharmacy with server-calculated 3-tier pricing."""
    if payload.fulfillment_type == "DELIVERY" and not (payload.delivery_address or "").strip():
        raise HTTPException(status_code=400, detail="Delivery address is required for DELIVERY orders.")

    order_code = f"ORD-{secrets.token_hex(3).upper()}"

    async with request.app.state.pool.connection() as conn:
        pharmacy = await (
            await conn.execute(
                "SELECT id, name, phone AS pharmacy_phone, base_discount_pct FROM pharmacies WHERE id = %(pid)s;",
                {"pid": payload.pharmacy_id},
            )
        ).fetchone()
        if not pharmacy:
            raise HTTPException(status_code=404, detail="Pharmacy not found.")

        price_sql = """
            SELECT
                dm.id AS drug_id,
                dm.brand_name,
                dm.strength,
                dm.list_price_mrp AS unit_mrp,
                ROUND(
                    COALESCE(
                        pp.net_price,
                        dm.list_price_mrp * (1 - COALESCE(%(disc)s, 0) / 100.0)
                    ), 2
                ) AS unit_price
            FROM drugs_master dm
            LEFT JOIN pharmacy_prices pp
              ON pp.drug_id = dm.id AND pp.pharmacy_id = %(pid)s
            WHERE dm.id = %(drug_id)s;
        """

        resolved_items: list[dict] = []
        total_mrp = Decimal("0.00")
        total_payable = Decimal("0.00")

        for item in payload.items:
            row = await (
                await conn.execute(
                    price_sql,
                    {"pid": payload.pharmacy_id, "drug_id": item.drug_id, "disc": pharmacy["base_discount_pct"]},
                )
            ).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail=f"Drug {item.drug_id} not found.")

            unit_mrp = Decimal(str(row["unit_mrp"]))
            unit_price = Decimal(str(row["unit_price"]))
            line_total = (unit_price * item.quantity).quantize(Decimal("0.01"))
            total_mrp += (unit_mrp * item.quantity).quantize(Decimal("0.01"))
            total_payable += line_total

            resolved_items.append(
                {
                    "drug_id": row["drug_id"],
                    "brand_name": row["brand_name"],
                    "strength": row["strength"],
                    "quantity": item.quantity,
                    "unit_mrp": unit_mrp,
                    "unit_price": unit_price,
                    "line_total": line_total,
                }
            )

        total_savings = max(Decimal("0.00"), (total_mrp - total_payable).quantize(Decimal("0.01")))

        order_row = await (
            await conn.execute(
                """
                INSERT INTO orders (
                    order_code, pharmacy_id, prescription_id, patient_name, patient_phone,
                    fulfillment_type, delivery_address, total_mrp, total_payable, total_savings
                )
                VALUES (
                    %(order_code)s, %(pharmacy_id)s, %(prescription_id)s, %(patient_name)s, %(patient_phone)s,
                    %(fulfillment_type)s, %(delivery_address)s, %(total_mrp)s, %(total_payable)s, %(total_savings)s
                )
                RETURNING *;
                """,
                {
                    "order_code": order_code,
                    "pharmacy_id": payload.pharmacy_id,
                    "prescription_id": payload.prescription_id,
                    "patient_name": payload.patient_name.strip(),
                    "patient_phone": payload.patient_phone.strip(),
                    "fulfillment_type": payload.fulfillment_type,
                    "delivery_address": (payload.delivery_address or "").strip() or None,
                    "total_mrp": total_mrp,
                    "total_payable": total_payable,
                    "total_savings": total_savings,
                },
            )
        ).fetchone()

        for ri in resolved_items:
            await conn.execute(
                """
                INSERT INTO order_items (order_id, drug_id, quantity, unit_mrp, unit_price, line_total)
                VALUES (%(order_id)s, %(drug_id)s, %(quantity)s, %(unit_mrp)s, %(unit_price)s, %(line_total)s);
                """,
                {"order_id": order_row["id"], **ri},
            )

        await conn.commit()

    return OrderResponse(
        **order_row,
        pharmacy_name=pharmacy["name"],
        pharmacy_phone=pharmacy.get("pharmacy_phone"),
        items=[OrderItemDetail(**ri) for ri in resolved_items],
    )


def _normalize_indian_mobile(raw: str) -> str:
    digits = re.sub(r"[\s\-()]+", "", (raw or "").strip())
    if digits.startswith("+91"):
        digits = digits[3:]
    elif digits.startswith("91") and len(digits) == 12:
        digits = digits[2:]
    elif digits.startswith("0") and len(digits) == 11:
        digits = digits[1:]
    if not INDIAN_MOBILE_RE.match(digits):
        raise HTTPException(
            status_code=400,
            detail="Enter a valid 10-digit Indian mobile number starting with 6, 7, 8, or 9.",
        )
    return digits


@router.get("/api/v1/orders/by-phone/{phone}", response_model=list[OrderResponse])
async def get_recent_orders_by_phone(request: Request, phone: str):
    """Returns up to 3 most recent orders for a 10-digit mobile number for guest 1-tap reorder."""
    digits = _normalize_indian_mobile(phone)
    async with request.app.state.pool.connection() as conn:
        rows = await (
            await conn.execute(
                """
                SELECT o.*, p.name AS pharmacy_name, p.phone AS pharmacy_phone
                FROM orders o
                JOIN pharmacies p ON p.id = o.pharmacy_id
                WHERE o.patient_phone = %(phone)s
                ORDER BY o.created_at DESC
                LIMIT 3;
                """,
                {"phone": digits},
            )
        ).fetchall()
        results = [OrderResponse(**r, items=await _fetch_order_items(conn, r["id"])) for r in rows]
    return results


@router.get("/api/v1/orders/{order_code}", response_model=OrderResponse)
async def get_order_status(request: Request, order_code: str):
    """Public order tracker by ORD-XXXXXX code."""
    async with request.app.state.pool.connection() as conn:
        row = await (
            await conn.execute(
                """
                SELECT o.*, p.name AS pharmacy_name, p.phone AS pharmacy_phone
                FROM orders o
                JOIN pharmacies p ON p.id = o.pharmacy_id
                WHERE o.order_code = %(code)s;
                """,
                {"code": order_code.strip().upper()},
            )
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Order not found.")
        items = await _fetch_order_items(conn, row["id"])

    return OrderResponse(**row, items=items)


@router.get("/api/v1/pharmacies/{pharmacy_id}/orders", response_model=list[OrderResponse])
async def list_pharmacy_orders(
    request: Request,
    pharmacy_id: UUID,
    status_filter: Optional[OrderStatus] = Query(None, alias="status"),
    user: dict = Depends(get_current_user),
):
    """Merchant/Admin incoming order queue for a specific pharmacy."""
    assert_pharmacy_access(user, pharmacy_id)

    sql = """
        SELECT o.*, p.name AS pharmacy_name, p.phone AS pharmacy_phone
        FROM orders o
        JOIN pharmacies p ON p.id = o.pharmacy_id
        WHERE o.pharmacy_id = %(pid)s
          AND (%(status)s::text IS NULL OR o.status = %(status)s)
        ORDER BY o.created_at DESC
        LIMIT 50;
    """
    async with request.app.state.pool.connection() as conn:
        rows = await (await conn.execute(sql, {"pid": pharmacy_id, "status": status_filter})).fetchall()
        results = [OrderResponse(**r, items=await _fetch_order_items(conn, r["id"])) for r in rows]

    return results


@router.patch("/api/v1/orders/{order_code}/status", response_model=OrderResponse)
async def update_order_status(
    request: Request,
    order_code: str,
    payload: OrderStatusUpdateRequest,
    user: dict = Depends(get_current_user),
):
    """Pharmacist/Admin transitions an order (Approve, Mark Ready, Out for Delivery, Complete, Reject)."""
    code = order_code.strip().upper()
    async with request.app.state.pool.connection() as conn:
        existing = await (
            await conn.execute(
                """
                SELECT o.*, p.name AS pharmacy_name, p.phone AS pharmacy_phone
                FROM orders o
                JOIN pharmacies p ON p.id = o.pharmacy_id
                WHERE o.order_code = %(code)s;
                """,
                {"code": code},
            )
        ).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Order not found.")

        assert_pharmacy_access(user, existing["pharmacy_id"])

        current_status = existing["status"]
        if payload.status not in ALLOWED_TRANSITIONS.get(current_status, set()):
            raise HTTPException(
                status_code=409,
                detail=f"Cannot transition order from {current_status} to {payload.status}.",
            )

        updated = await (
            await conn.execute(
                """
                UPDATE orders
                SET status = %(status)s,
                    pharmacist_note = COALESCE(%(note)s, pharmacist_note),
                    updated_at = NOW()
                WHERE id = %(id)s
                RETURNING *;
                """,
                {"status": payload.status, "note": payload.pharmacist_note, "id": existing["id"]},
            )
        ).fetchone()
        await conn.commit()
        items = await _fetch_order_items(conn, updated["id"])

    return OrderResponse(
        **updated,
        pharmacy_name=existing["pharmacy_name"],
        pharmacy_phone=existing.get("pharmacy_phone"),
        items=items,
    )