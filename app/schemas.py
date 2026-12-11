from datetime import datetime
from decimal import Decimal
from typing import Literal, Optional
from uuid import UUID
from pydantic import BaseModel, Field


class DrugSearchItem(BaseModel):
    id: UUID
    brand_name: str
    salt_name: str
    manufacturer: str
    dosage_form: str
    strength: str
    release_type: str
    pack_size: Decimal
    unit_type: str
    list_price_mrp: Decimal
    mrp_per_unit: Decimal
    is_generic: bool


class PharmacyOnboardRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=255)
    chain_name: Optional[str] = Field(None, max_length=150)
    license_number: str = Field(..., min_length=5, max_length=100)
    phone: str = Field(..., min_length=8, max_length=25)
    base_discount_pct: Decimal = Field(default=Decimal("0.00"), ge=0, le=90)
    lat: float = Field(..., ge=-90, le=90)
    lng: float = Field(..., ge=-180, le=180)
    address_line: str = Field(..., min_length=5)
    is_partner: bool = True


class PharmacyResponse(BaseModel):
    id: UUID
    name: str
    license_number: str
    is_verified: bool
    is_partner: bool
    base_discount_pct: Decimal
    address_line: str


class PriceUpsertRequest(BaseModel):
    drug_id: UUID
    net_price: Decimal = Field(..., gt=0)
    stock_status: Literal["IN_STOCK", "LOW_STOCK", "OUT_OF_STOCK", "UNKNOWN"] = "IN_STOCK"
    data_source: Literal["POS_API", "MERCHANT_PORTAL", "CROWDSOURCED"] = "MERCHANT_PORTAL"


class PharmacyPriceQuote(BaseModel):
    pharmacy_id: UUID
    pharmacy_name: str
    phone: str
    address_line: str
    lat: float
    lng: float
    is_partner: bool
    is_verified: bool
    distance_km: Decimal
    effective_price: Decimal
    effective_unit_price: Decimal
    savings_pct: Decimal
    stock_status: str
    price_source: str
    is_stale: bool
    last_verified_at: datetime


class ComparisonResponse(BaseModel):
    drug: DrugSearchItem
    radius_km: float
    result_count: int
    quotes: list[PharmacyPriceQuote]


# ---------------- Phase 2 Schemas ----------------

class PrescriptionParseRequest(BaseModel):
    raw_text: Optional[str] = Field(None, description="Pasted prescription lines or OCR text")
    image_filename: Optional[str] = Field(None, description="Uploaded prescription filename for OCR hook")
    patient_ref: str = Field(default="guest-patient", max_length=100)


class ParsedPrescriptionItem(BaseModel):
    raw_line: str
    quantity: int = Field(default=1, ge=1, le=20)
    matched_drug_id: Optional[UUID] = None
    brand_name: Optional[str] = None
    salt_name: Optional[str] = None
    strength: Optional[str] = None
    release_type: Optional[str] = None
    pack_size: Optional[float] = None
    list_price_mrp: Optional[float] = None
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    needs_review: bool = True


class PrescriptionResponse(BaseModel):
    id: UUID
    patient_ref: str
    ocr_mode: str
    ocr_status: str
    raw_ocr_text: str
    parsed_items: list[ParsedPrescriptionItem]
    created_at: datetime
    expires_at: datetime


class ConfirmedItemInput(BaseModel):
    drug_id: UUID
    quantity: int = Field(default=1, ge=1, le=20)


class PrescriptionConfirmRequest(BaseModel):
    confirmed_items: list[ConfirmedItemInput] = Field(..., min_length=1)


class VoucherItemInput(BaseModel):
    drug_id: UUID
    quantity: int = Field(default=1, ge=1, le=20)


class VoucherCreateRequest(BaseModel):
    pharmacy_id: UUID
    items: list[VoucherItemInput] = Field(..., min_length=1)
    prescription_id: Optional[UUID] = None
    patient_ref: str = Field(default="guest-patient", max_length=100)


class LockedVoucherItem(BaseModel):
    drug_id: str
    brand_name: str
    strength: str
    release_type: str
    quantity: int
    unit_pack_price: float
    line_total: float
    price_source: str


class VoucherResponse(BaseModel):
    id: UUID
    voucher_code: str
    patient_ref: str
    pharmacy_id: UUID
    pharmacy_name: str
    pharmacy_phone: str
    pharmacy_address: str
    prescription_id: Optional[UUID] = None
    locked_items: list[LockedVoucherItem]
    locked_total: Decimal
    status: str
    created_at: datetime
    expires_at: datetime
    redeemed_at: Optional[datetime] = None


# ---------------- Phase 3 Basket Optimizer Schemas ----------------

class BasketOptimizeRequest(BaseModel):
    items: list[VoucherItemInput] = Field(default_factory=list)
    prescription_id: Optional[UUID] = Field(
        None,
        description="Optional confirmed prescription ID; loads items automatically if items list is empty",
    )
    lat: float = Field(..., ge=-90, le=90)
    lng: float = Field(..., ge=-180, le=180)
    radius_km: float = Field(default=5.0, ge=0.5, le=25.0)
    min_split_savings: Decimal = Field(
        default=Decimal("15.00"),
        ge=0,
        description="Minimum extra savings (INR) required before recommending a multi-store split",
    )


class BasketLineQuote(BaseModel):
    drug_id: UUID
    brand_name: str
    strength: str
    release_type: str
    quantity: int
    mrp_pack_price: Decimal
    effective_pack_price: Decimal
    line_total: Decimal
    stock_status: str
    price_source: str


class SingleStoreBasketOption(BaseModel):
    pharmacy_id: UUID
    pharmacy_name: str
    phone: str
    address_line: str
    lat: float
    lng: float
    is_partner: bool
    distance_km: Decimal
    total_price: Decimal
    savings_vs_mrp: Decimal
    savings_pct: Decimal
    items: list[BasketLineQuote]


class SplitPharmacyStop(BaseModel):
    pharmacy_id: UUID
    pharmacy_name: str
    phone: str
    address_line: str
    lat: float
    lng: float
    is_partner: bool
    distance_km: Decimal
    stop_subtotal: Decimal
    items: list[BasketLineQuote]


class SplitBasketPlan(BaseModel):
    store_count: int
    total_price: Decimal
    savings_vs_mrp: Decimal
    savings_pct: Decimal
    extra_savings_vs_single: Decimal
    stops: list[SplitPharmacyStop]


class BasketOptimizeResponse(BaseModel):
    prescription_id: Optional[UUID] = None
    radius_km: float
    requested_item_count: int
    total_mrp: Decimal
    unavailable_drug_ids: list[UUID]
    recommendation: Literal["SINGLE_STORE", "SPLIT_PHARMACY", "SPLIT_ONLY", "UNAVAILABLE"]
    recommendation_reason: str
    best_single_store: Optional[SingleStoreBasketOption] = None
    all_single_stores: list[SingleStoreBasketOption]
    split_plan: Optional[SplitBasketPlan] = None