import asyncio
import sys
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

if sys.platform == "win32" and hasattr(asyncio, "WindowsSelectorEventLoopPolicy"):
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from app.main import app  # noqa: E402

AROGYA_ID = "30000000-0000-0000-0000-000000000001"
BALAJI_ID = "30000000-0000-0000-0000-000000000002"
TELMA_40_ID = "20000000-0000-0000-0000-000000000005"
ATORVA_10_ID = "20000000-0000-0000-0000-000000000003"


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def _login(client, email: str, password: str) -> dict:
    res = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


def test_unauthenticated_mutations_rejected(client):
    assert client.patch(f"/api/v1/pharmacies/{AROGYA_ID}/verify").status_code == 401
    assert client.put(
        f"/api/v1/pharmacies/{AROGYA_ID}/prices",
        json={"drug_id": TELMA_40_ID, "net_price": 190.0, "stock_status": "IN_STOCK", "data_source": "MERCHANT_PORTAL"},
    ).status_code == 401


def test_merchant_isolation_and_rbac(client):
    arogya_hdr = _login(client, "arogya@rxprice.local", "merchant123")
    balaji_hdr = _login(client, "balaji@rxprice.local", "merchant123")

    assert client.patch(f"/api/v1/pharmacies/{AROGYA_ID}/verify", headers=arogya_hdr).status_code == 403

    cross_store = client.put(
        f"/api/v1/pharmacies/{BALAJI_ID}/prices",
        headers=arogya_hdr,
        json={"drug_id": TELMA_40_ID, "net_price": 100.0, "stock_status": "IN_STOCK", "data_source": "MERCHANT_PORTAL"},
    )
    assert cross_store.status_code == 403

    voucher = client.post(
        "/api/v1/vouchers",
        json={"pharmacy_id": AROGYA_ID, "items": [{"drug_id": TELMA_40_ID, "quantity": 1}]},
    ).json()
    assert client.post(f"/api/v1/vouchers/{voucher['voucher_code']}/redeem", headers=balaji_hdr).status_code == 403
    assert client.post(f"/api/v1/vouchers/{voucher['voucher_code']}/redeem", headers=arogya_hdr).status_code == 200


def test_bulk_sku_price_sync_and_demand_analytics(client):
    arogya_hdr = _login(client, "arogya@rxprice.local", "merchant123")

    bulk_res = client.post(
        f"/api/v1/pharmacies/{AROGYA_ID}/prices/bulk",
        headers=arogya_hdr,
        json={
            "items": [
                {"drug_id": TELMA_40_ID, "net_price": 193.00, "stock_status": "IN_STOCK", "data_source": "POS_API"},
                {"drug_id": ATORVA_10_ID, "net_price": 79.00, "stock_status": "IN_STOCK", "data_source": "POS_API"},
            ]
        },
    )
    assert bulk_res.status_code == 200
    assert bulk_res.json()["updated_count"] == 2

    client.post(
        "/api/v1/baskets/optimize",
        json={
            "items": [{"drug_id": TELMA_40_ID, "quantity": 1}, {"drug_id": ATORVA_10_ID, "quantity": 1}],
            "lat": 26.8530,
            "lng": 81.0000,
            "radius_km": 5.0,
        },
    )

    analytics = client.get(
        "/api/v1/analytics/demand",
        headers=arogya_hdr,
        params={"pharmacy_id": AROGYA_ID, "radius_km": 5.0, "days": 30},
    )
    assert analytics.status_code == 200
    body = analytics.json()
    assert body["total_basket_searches"] >= 1
    assert len(body["top_demanded_drugs"]) >= 1
    assert Decimal(str(body["split_share_pct"])) >= Decimal("0.0")


def test_rate_limit_headers_and_admin_purge(client):
    search = client.get("/api/v1/drugs/search", params={"q": "Telma"})
    assert search.status_code == 200
    assert "x-ratelimit-remaining" in search.headers

    admin_hdr = _login(client, "admin@rxprice.local", "admin123")
    purge = client.delete("/api/v1/admin/prescriptions/purge-expired", headers=admin_hdr)
    assert purge.status_code == 200
    assert "purged_prescriptions" in purge.json()