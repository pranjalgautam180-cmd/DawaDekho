import asyncio
import sys
import uuid
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

if sys.platform == "win32" and hasattr(asyncio, "WindowsSelectorEventLoopPolicy"):
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from app.main import app  # noqa: E402

TELMA_40_ID = "20000000-0000-0000-0000-000000000005"
GLYCOMET_SR_500_ID = "20000000-0000-0000-0000-000000000001"
ATORVA_10_ID = "20000000-0000-0000-0000-000000000003"
AROGYA_PHARMACY_ID = "30000000-0000-0000-0000-000000000001"
PILOT_LAT, PILOT_LNG = 26.8530, 81.0000


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        res = c.post("/api/v1/auth/login", json={"email": "admin@rxprice.local", "password": "admin123"})
        c.headers.update({"Authorization": f"Bearer {res.json()['access_token']}"})
        yield c


def test_typo_tolerant_drug_search(client):
    res = client.get("/api/v1/drugs/search", params={"q": "Telmsartan"})
    assert res.status_code == 200
    assert any(item["brand_name"] == "Telma 40" for item in res.json())


def test_bioequivalent_alternatives_per_unit(client):
    res = client.get(f"/api/v1/drugs/{GLYCOMET_SR_500_ID}/alternatives")
    assert res.status_code == 200
    generic = next(a for a in res.json() if a["is_generic"] is True)
    assert Decimal(str(generic["mrp_per_unit"])) == Decimal("1.1000")


def test_geospatial_price_comparison_ordering(client):
    res = client.get(
        "/api/v1/prices/compare",
        params={"drug_id": TELMA_40_ID, "lat": PILOT_LAT, "lng": PILOT_LNG, "radius_km": 5.0, "sort_by": "price"},
    )
    assert res.status_code == 200
    quotes = res.json()["quotes"]
    prices = [Decimal(str(q["effective_price"])) for q in quotes]
    assert prices == sorted(prices)
    arogya = next(q for q in quotes if q["pharmacy_id"] == AROGYA_PHARMACY_ID)
    assert Decimal(str(arogya["effective_price"])) == Decimal("193.00")


def test_pharmacy_onboarding_verification_and_override(client):
    test_lat, test_lng = 28.6139, 77.2090
    create_res = client.post(
        "/api/v1/pharmacies",
        json={
            "name": "Pytest Care Pharmacy",
            "license_number": f"DL-TEST-{uuid.uuid4().hex[:8].upper()}",
            "phone": "+91-9811001122",
            "base_discount_pct": 20.0,
            "lat": test_lat,
            "lng": test_lng,
            "address_line": "Connaught Place, New Delhi",
            "is_partner": True,
        },
    )
    assert create_res.status_code == 201
    pid = create_res.json()["id"]

    # Unverified store must stay hidden
    before = client.get(
        "/api/v1/prices/compare",
        params={"drug_id": TELMA_40_ID, "lat": test_lat, "lng": test_lng, "radius_km": 2.0},
    )
    assert all(q["pharmacy_id"] != pid for q in before.json()["quotes"])

    assert client.patch(f"/api/v1/pharmacies/{pid}/verify").status_code == 200
    assert client.put(
        f"/api/v1/pharmacies/{pid}/prices",
        json={"drug_id": TELMA_40_ID, "net_price": 175.00, "stock_status": "IN_STOCK", "data_source": "MERCHANT_PORTAL"},
    ).status_code == 200

    after = client.get(
        "/api/v1/prices/compare",
        params={"drug_id": TELMA_40_ID, "lat": test_lat, "lng": test_lng, "radius_km": 2.0},
    )
    quote = next(q for q in after.json()["quotes"] if q["pharmacy_id"] == pid)
    assert Decimal(str(quote["effective_price"])) == Decimal("175.00")


def test_ocr_parse_and_human_confirmation(client):
    parse_res = client.post(
        "/api/v1/prescriptions/parse",
        json={"raw_text": "Tab Telma 40mg x1 strip\nTab Glycomet SR 500 x2 strips\nTab Atorva 10mg x1 strip"},
    )
    assert parse_res.status_code == 201
    rx = parse_res.json()
    assert len([i for i in rx["parsed_items"] if i["matched_drug_id"]]) == 3

    confirm_res = client.patch(
        f"/api/v1/prescriptions/{rx['id']}/confirm",
        json={
            "confirmed_items": [
                {"drug_id": TELMA_40_ID, "quantity": 1},
                {"drug_id": GLYCOMET_SR_500_ID, "quantity": 2},
                {"drug_id": ATORVA_10_ID, "quantity": 1},
            ]
        },
    )
    assert confirm_res.status_code == 200
    assert confirm_res.json()["ocr_status"] == "USER_CONFIRMED"


def test_voucher_lifecycle_and_double_redemption_guard(client):
    create_res = client.post(
        "/api/v1/vouchers",
        json={"pharmacy_id": AROGYA_PHARMACY_ID, "items": [{"drug_id": TELMA_40_ID, "quantity": 2}]},
    )
    assert create_res.status_code == 201
    code = create_res.json()["voucher_code"]
    assert Decimal(str(create_res.json()["locked_total"])) == Decimal("386.00")

    assert client.get(f"/api/v1/vouchers/{code}").json()["status"] == "ACTIVE"
    assert client.post(f"/api/v1/vouchers/{code}/redeem").json()["status"] == "REDEEMED"
    assert client.post(f"/api/v1/vouchers/{code}/redeem").status_code == 409


def test_basket_optimizer_split_vs_single_threshold(client):
    items = [
        {"drug_id": TELMA_40_ID, "quantity": 1},
        {"drug_id": GLYCOMET_SR_500_ID, "quantity": 2},
        {"drug_id": ATORVA_10_ID, "quantity": 1},
    ]
    res_low = client.post(
        "/api/v1/baskets/optimize",
        json={"items": items, "lat": PILOT_LAT, "lng": PILOT_LNG, "radius_km": 5.0, "min_split_savings": 10.0},
    )
    assert res_low.status_code == 200
    assert Decimal(str(res_low.json()["total_mrp"])) == Decimal("469.00")

    res_high = client.post(
        "/api/v1/baskets/optimize",
        json={"items": items, "lat": PILOT_LAT, "lng": PILOT_LNG, "radius_km": 5.0, "min_split_savings": 500.0},
    )
    assert res_high.status_code == 200
    assert res_high.json()["recommendation"] == "SINGLE_STORE"