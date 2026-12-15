import asyncio
import sys
import pytest
from fastapi.testclient import TestClient

if sys.platform == "win32" and hasattr(asyncio, "WindowsSelectorEventLoopPolicy"):
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from app.main import app  # noqa: E402

AROGYA_ID = "30000000-0000-0000-0000-000000000001"
TELMA_40_ID = "20000000-0000-0000-0000-000000000005"


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def test_delivery_order_requires_address(client):
    res = client.post(
        "/api/v1/orders",
        json={
            "pharmacy_id": AROGYA_ID,
            "patient_name": "Custom Tester",
            "patient_phone": "9999999999",
            "fulfillment_type": "DELIVERY",
            "delivery_address": "",
            "items": [{"drug_id": TELMA_40_ID, "quantity": 1}],
        },
    )
    assert res.status_code == 422


def test_unknown_order_code_returns_404(client):
    res = client.get("/api/v1/orders/ORD-000000")
    assert res.status_code == 404